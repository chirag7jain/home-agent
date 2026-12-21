"""Settings, loaded from environment variables (.env) and config.yaml."""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

HOME_DIR = Path(os.environ.get("HOME_AGENT_DIR", Path.home() / ".home-agent")).expanduser()


def _read_dotenv(path: Path) -> dict[str, str]:
    """Parse a .env file. Values are returned, never put into os.environ, so child processes don't inherit them."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return out


_SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)


def clean_env() -> dict[str, str]:
    """The environment for helper processes (Chrome, osascript): everything except secret-looking variables."""
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}


def default_chrome_path() -> str:
    """Where Chrome (or Chromium) lives on this system."""
    if sys.platform == "darwin":
        return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser"):
        found = shutil.which(name)
        if found:
            return found
    return "/usr/bin/google-chrome"


def keystore_name() -> str:
    """What the OS calls the place `keyring` stores secrets, for messages."""
    return "Keychain" if sys.platform == "darwin" else "system keyring"


@dataclass
class Settings:
    anthropic_api_key: str = field(repr=False)
    telegram_bot_token: str = field(repr=False)
    telegram_user_id: int
    model: str = "claude-opus-5-5"
    classifier_model: str = "claude-haiku-5-5"
    learner_model: str = "claude-sonnet-5-5"  # the observer's reviews of each run
    watch_model: str = "claude-sonnet-5-5"    # recurring checks (watches): cheaper, they run often
    watch_min_interval: int = 5               # minutes; be gentle with sites
    max_tokens: int = 8192
    max_iterations: int = 80

    # Spending guardrails (USD). Anything above hard_max is refused outright.
    hard_max_purchase: float = 500.0

    # Browser
    # attach: start Chrome normally (own profile) and attach over its local DevTools port. launch: Playwright starts it.
    browser_mode: str = "attach"
    chrome_path: str = field(default_factory=default_chrome_path)
    cdp_port_start: int = 18800  # the agent's Chrome uses the first free port from here (not 9222: others use it)
    chrome_idle_close_min: float = 15  # quit the agent's Chrome after this long unused (0 = keep it open)
    chrome_args: list[str] = field(default_factory=list)
    browser_profile_dir: Path = HOME_DIR / "browser-profile"
    browser_channel: str | None = "chrome"  # use installed Google Chrome; None = bundled Chromium
    browser_executable: str | None = None
    headless: bool = False
    viewport: tuple[int, int] = (1280, 860)
    blocked_domains: list[str] = field(default_factory=list)
    allow_local_urls: bool = False  # only for tests / your own dev servers

    # Desktop control (computer use)
    enable_desktop: bool = True

    # Memory, reminders, logs
    memory_dir: Path = HOME_DIR / "memory"
    db_path: Path = HOME_DIR / "home_agent.db"
    audit_log: Path = HOME_DIR / "audit.jsonl"
    apple_reminders: bool = True  # macOS only: also add reminders to Apple Reminders (syncs to iPhone)

    # Remote MCP servers (APIs first): passed to the Messages API mcp_servers parameter
    mcp_servers: list[dict] = field(default_factory=list)

    approval_timeout_s: int = 900
    intent_check: bool = True       # after reading outside content, compare actions with what you asked
    compact_after_steps: int = 30   # long tasks: summarize older steps every N tool steps (0 = off)
    max_parallel_tasks: int = 3  # tasks (and watch checks) running at the same time; more wait in a queue
    # Other people who may use the bot, by numeric Telegram id -> name. They get full access: your Chrome
    # sign-ins, vault, calendar and memory. You get an FYI whenever they approve or decline something.
    shared_users: dict = field(default_factory=dict)
    owner_name: str = "Chirag"
    # Logins and cards you type yourself in the agent's Chrome: ask (Telegram Save / Not now / Never), auto, or off.
    capture_mode: str = "ask"
    # Supervisor / self-fixer: watches errors.log and builds changes you ask for, via Claude Code on a git branch.
    # Every fix/change is sent to you on Telegram and applied only when you tap Apply & restart.
    self_fix: bool = True
    fixer_claude: str = "claude"        # Claude Code command
    fixer_max_per_day: int = 5          # automatic fix attempts per day (your /build requests don't count)
    fixer_use_api_key: bool = False     # False: Claude Code uses its own login; True: bill your ANTHROPIC_API_KEY
    timezone: str = "America/Los_Angeles"


def load_settings(config_path: Path | None = None) -> Settings:
    root = Path(__file__).resolve().parent.parent
    env: dict[str, str] = {}
    for dotenv in (root / ".env", HOME_DIR / ".env"):
        for k, v in _read_dotenv(dotenv).items():
            env.setdefault(k, v)

    def get(key: str) -> str | None:
        return os.environ.get(key) or env.get(key)

    cfg: dict = {}
    for candidate in [config_path, HOME_DIR / "config.yaml", root / "config.yaml"]:
        if candidate and Path(candidate).exists():
            cfg = yaml.safe_load(Path(candidate).read_text()) or {}
            break

    missing = [k for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID") if not get(k)]
    if missing:
        raise SystemExit(f"Missing settings in .env: {', '.join(missing)} (see .env.example)")

    s = Settings(
        anthropic_api_key=get("ANTHROPIC_API_KEY"),
        telegram_bot_token=get("TELEGRAM_BOT_TOKEN"),
        telegram_user_id=int(get("TELEGRAM_USER_ID")),
    )
    for key, value in cfg.items():
        if not hasattr(s, key):
            raise SystemExit(f"Unknown key in config.yaml: {key}")
        current = getattr(s, key)
        if isinstance(current, Path):
            value = Path(value).expanduser()
        elif isinstance(current, tuple):
            value = tuple(value)
        setattr(s, key, value)

    s.shared_users = {int(k): str(v) for k, v in (s.shared_users or {}).items()}
    for d in (HOME_DIR, s.memory_dir, s.browser_profile_dir):
        Path(d).mkdir(parents=True, exist_ok=True)
    return s
