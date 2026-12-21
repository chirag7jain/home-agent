"""`./run.sh doctor` and /doctor: check everything the agent depends on and say how to fix what's missing."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

OK, WARN, BAD = "✅", "⚠️", "❌"
REQUIRED_PYTHON = (3, 14)
Check = tuple[str, str, str]  # (status, name, detail)


def _git(repo: Path, *args) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=15)
        return r.returncode, r.stdout.strip()
    except Exception:
        return 1, ""


async def browser_check(settings, url: str = "https://example.com") -> list[Check]:
    """Actually start (or attach to) the agent's Chrome, open a page and read it; report the step that fails."""
    from .browser import BrowserHost, _profile_chromes

    out: list[Check] = []
    profile = str(settings.browser_profile_dir)
    was_running = bool(_profile_chromes(profile)) if settings.browser_mode == "attach" else False
    host = BrowserHost(settings)
    step = "start Chrome"
    try:
        await asyncio.wait_for(host.start(), 60)
        how = "attached to the one already running" if was_running else "started"
        out.append((OK, "Browser: start", how))
        step = "open a tab"
        page = await host.ctx.new_page()
        out.append((OK, "Browser: open a tab", "ok"))
        step = f"load {url}"
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        title = await page.title()
        out.append((OK, "Browser: load a page", f"“{title[:60]}”"))
        step = "take a screenshot"
        await page.screenshot(type="png", scale="css")
        out.append((OK, "Browser: screenshot", "ok"))
        await page.close()
    except Exception as e:
        first = str(e).splitlines()[0][:220] if str(e) else type(e).__name__
        out.append((BAD, f"Browser: {step}", first))
    finally:
        try:
            if not was_running and settings.browser_mode == "attach":
                await host.shutdown_chrome()  # the check started it, so the check closes it
            await host.close()
        except Exception:
            pass
    return out


def run_checks(online: bool = True, browser: bool | None = None) -> list[Check]:
    """browser: also start Chrome and load a page (defaults to the same as `online`)."""
    from . import config

    out: list[Check] = []
    add = lambda status, name, detail="": out.append((status, name, detail))  # noqa: E731
    repo = Path(__file__).resolve().parent.parent
    home = config.HOME_DIR

    v = sys.version_info
    add(OK if v[:2] == REQUIRED_PYTHON else BAD, "Python", f"{v.major}.{v.minor}.{v.micro}" + (
        "" if v[:2] == REQUIRED_PYTHON else " (3.14 is required: install it and re-run ./setup.sh)"))
    missing = []
    for mod in ("anthropic", "playwright", "telegram", "yaml", "keyring", "mss", "pyautogui", "PIL"):
        try:  # installed? (importing pyautogui needs a display, so don't import here)
            if importlib.util.find_spec(mod) is None:
                missing.append(mod)
        except Exception:
            missing.append(mod)
    add(BAD if missing else OK, "Packages", f"missing: {', '.join(missing)}. Run ./setup.sh" if missing else "installed")

    settings = None
    try:
        settings = config.load_settings()
        add(OK, "Settings", f"{home}/.env and config.yaml load")
    except SystemExit as e:
        add(BAD, "Settings", str(e))
    except Exception as e:
        add(BAD, "Settings", f"{type(e).__name__}: {e}")

    env_file = home / ".env"
    if env_file.exists() and env_file.stat().st_mode & 0o077:
        add(WARN, ".env permissions", f"readable by others. Run: chmod 600 {env_file}")

    if settings:
        if settings.browser_mode == "attach":
            ok = Path(settings.chrome_path).exists()
            add(OK if ok else BAD, "Google Chrome", settings.chrome_path if ok else
                f"not found at {settings.chrome_path}. Install Chrome or set chrome_path in config.yaml")
        if online:
            try:
                import httpx

                r = httpx.get(f"https://api.telegram.org/bot{settings.telegram_bot_token}/getMe", timeout=10).json()
                add(OK if r.get("ok") else BAD, "Telegram bot token",
                    f"@{r['result']['username']}" if r.get("ok") else "rejected by Telegram. Check TELEGRAM_BOT_TOKEN")
            except Exception as e:
                add(WARN, "Telegram bot token", f"couldn't reach Telegram ({type(e).__name__})")
            try:
                import anthropic

                anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=15).models.list(limit=1)
                add(OK, "Anthropic API key", "accepted")
            except Exception as e:
                bad = "Authentication" in type(e).__name__ or "PermissionDenied" in type(e).__name__
                add(BAD if bad else WARN, "Anthropic API key",
                    "rejected. Check ANTHROPIC_API_KEY" if bad else f"couldn't verify ({type(e).__name__})")

    if settings and (online if browser is None else browser):
        try:
            out.extend(asyncio.run(browser_check(settings)))
        except Exception as e:
            add(BAD, "Browser check", f"{type(e).__name__}: {e}")

    try:
        import keyring

        name = type(keyring.get_keyring()).__module__
        good = "macOS" in name if sys.platform == "darwin" else "fail" not in name and "null" not in name
        add(OK if good else BAD, "Keyring (vault)", name if good else
            f"{name}: no usable keyring. On Linux Mint: sudo apt install gnome-keyring libsecret-1-0, then log in again")
    except Exception as e:
        add(WARN, "Keyring (vault)", f"{type(e).__name__}")

    if sys.platform.startswith("linux"):
        session = os.environ.get("XDG_SESSION_TYPE", "")
        if not os.environ.get("DISPLAY"):
            add(WARN, "Desktop session", "no DISPLAY: Chrome needs a desktop session (start the agent from your "
                "desktop, not over plain ssh)")
        elif session == "wayland":
            add(WARN, "Desktop session", "Wayland: desktop control needs X11. On Mint, pick “Cinnamon” (not Wayland) "
                "at the login screen. The browser works either way")
        else:
            try:
                from .desktop import front_window_linux

                front = front_window_linux()
                add(OK if front else WARN, "Desktop control (X11)", "can see the focused window" if front else
                    "can't read the focused window; desktop screenshots will be refused")
            except Exception as e:
                add(WARN, "Desktop control (X11)", f"{type(e).__name__}. Try: sudo apt install python3-tk python3-dev")
        add(OK if shutil.which("bwrap") else WARN, "Sandbox for fixer tests",
            "bubblewrap available" if shutil.which("bwrap") else "not found: sudo apt install bubblewrap")

    if sys.platform == "darwin":
        try:
            r = subprocess.run(["osascript", "-e", 'tell application "System Events" to name of first application '
                                'process whose frontmost is true'], capture_output=True, text=True, timeout=10)
            add(OK if r.returncode == 0 else BAD, "Accessibility permission", "granted" if r.returncode == 0 else
                "missing. System Settings → Privacy & Security → Accessibility: add the app that runs the agent")
        except Exception:
            add(WARN, "Accessibility permission", "couldn't check")
        try:
            import ctypes

            cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
            ok = bool(cg.CGPreflightScreenCaptureAccess())
            add(OK if ok else BAD, "Screen Recording permission", "granted" if ok else
                "missing. System Settings → Privacy & Security → Screen & System Audio Recording")
        except Exception:
            add(WARN, "Screen Recording permission", "couldn't check")
        add(OK if shutil.which("sandbox-exec") else WARN, "Sandbox for fixer tests",
            "available" if shutil.which("sandbox-exec") else "sandbox-exec not found; fixer tests run unsandboxed")

    code, _ = _git(repo, "rev-parse", "HEAD")
    if code != 0:
        add(WARN, "Git repo", "no repo or no commit yet; the self-fixer and /build need one")
    else:
        _, dirty = _git(repo, "status", "--porcelain", "--untracked-files=no")
        add(WARN if dirty else OK, "Git repo", "uncommitted changes: fixes can't be applied until you commit"
            if dirty else "clean")
        _, hooks = _git(repo, "config", "core.hooksPath")
        add(OK if hooks == "githooks" else WARN, "Secret check before commits",
            "on" if hooks == "githooks" else "off. Run: git config core.hooksPath githooks")
    claude = shutil.which(settings.fixer_claude if settings else "claude")
    add(OK if claude else WARN, "Claude Code (self-fixer, /build)", claude or
        "not installed: npm install -g @anthropic-ai/claude-code, then run `claude` once to sign in")

    ready = home / "run" / "ready.json"
    try:
        pid = json.loads(ready.read_text())["pid"]
        os.kill(pid, 0)
        add(OK, "Bot process", f"running (pid {pid})")
    except Exception:
        add(WARN, "Bot process", "not running. Start it with ./run.sh")
    token = home / "google_token.json"
    add(OK if token.exists() else WARN, "Google Calendar", "connected" if token.exists() else
        "not connected (optional): ./run.sh google-auth")
    return out


def format_checks(checks: list[Check]) -> str:
    bad = sum(1 for s, _, _ in checks if s == BAD)
    warn = sum(1 for s, _, _ in checks if s == WARN)
    head = "All good." if not bad and not warn else f"{bad} problem(s), {warn} warning(s)."
    return head + "\n" + "\n".join(f"{s} {name}: {detail}" for s, name, detail in checks)


def main() -> None:
    checks = run_checks()
    print(format_checks(checks))
    sys.exit(1 if any(s == BAD for s, _, _ in checks) else 0)
