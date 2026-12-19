"""Long-term memory: Claude's memory tool (memory_20250818) over local Markdown files.

Layout under memory_dir/memories/:
  preferences.md          standing preferences (seats, airlines, theaters, budgets, brands, addresses by label)
  playbooks/<task>.md     reusable instructions learned from tasks that worked ("book AMC tickets", "reorder on Amazon")
  notes/…                 anything else worth keeping

The model reads these at the start of each task and updates them after a task succeeds. You can read and edit the
files yourself, or use /memory in Telegram. Secrets are refused here: card numbers, passwords, codes.
"""

from __future__ import annotations

import re
from pathlib import Path

from anthropic.tools import BetaAsyncLocalFilesystemMemoryTool, ToolError

from .audit import audit
from .guards import contains_card_number

_SECRET = re.compile(r"(password|passcode|cvv|cvc|security code|one-time code|otp|ssn|social security)\s*[:=]",
                     re.IGNORECASE)

SEED_PREFERENCES = """# Preferences

Standing preferences that apply across tasks. Edit freely.

## About me
- Name: Chirag Jain
- Home: San Francisco (home airport SFO)
- Time zone: America/Los_Angeles

## Travel
- (e.g. preferred airlines, seat: aisle/window, loyalty programs by name only, never numbers you'd mind leaking)

## Movies
- (e.g. preferred theaters, formats like IMAX / Dolby, seat rows)

## Shopping
- (e.g. Amazon: use the saved default card and home address; price ceilings by category)

## Approvals
- Always ask before paying or submitting anything (enforced in code as well).
"""

SEED_PLAYBOOK_README = """# Playbooks

One file per repeatable task, written after a task succeeds. Each playbook has:
- When to use it
- Steps that worked (sites, menus, what to click, where things hide)
- Gotchas (pop-ups, sign-in walls, CAPTCHAs, seat-map quirks)
- Last used: date
"""


class GuardedMemoryTool(BetaAsyncLocalFilesystemMemoryTool):
    def __init__(self, base_path: Path):
        super().__init__(base_path=str(base_path))
        self.base = Path(base_path)

    def _check(self, text: str | None) -> None:
        if text and (contains_card_number(text) or _SECRET.search(text)):
            audit("memory_refused_secret")
            raise ToolError("Refused: memory must not hold card numbers, passwords or codes. Save it without them.")

    async def create(self, command):
        self._check(command.file_text)
        audit("memory_write", path=command.path)
        return await super().create(command)

    async def str_replace(self, command):
        self._check(command.new_str)
        audit("memory_write", path=command.path)
        return await super().str_replace(command)

    async def insert(self, command):
        self._check(command.insert_text)
        audit("memory_write", path=command.path)
        return await super().insert(command)


def memories_root(memory_dir: Path) -> Path:
    return Path(memory_dir) / "memories"


def seed_memory(memory_dir: Path) -> None:
    root = memories_root(memory_dir)
    (root / "playbooks").mkdir(parents=True, exist_ok=True)
    (root / "notes").mkdir(parents=True, exist_ok=True)
    if not (root / "preferences.md").exists():
        (root / "preferences.md").write_text(SEED_PREFERENCES)
    if not (root / "playbooks" / "README.md").exists():
        (root / "playbooks" / "README.md").write_text(SEED_PLAYBOOK_README)


def list_memory(memory_dir: Path) -> str:
    root = memories_root(memory_dir)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    if not files:
        return "Memory is empty."
    return "\n".join(f"• {p.relative_to(root)} ({p.stat().st_size} B)" for p in files)


def read_memory_file(memory_dir: Path, rel: str) -> str | None:
    root = memories_root(memory_dir).resolve()
    p = (root / rel).resolve()
    if root not in p.parents or not p.is_file():
        return None
    return p.read_text()


def forget_memory_file(memory_dir: Path, rel: str) -> bool:
    root = memories_root(memory_dir).resolve()
    p = (root / rel).resolve()
    if root not in p.parents or not p.is_file():
        return False
    p.unlink()
    audit("memory_forget", path=rel)
    return True
