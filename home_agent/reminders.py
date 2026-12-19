"""Reminders: stored in SQLite, delivered to Telegram, and optionally added to macOS Reminders (syncs to iPhone)."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo


class ReminderStore:
    def __init__(self, db_path: Path, tz: str):
        self.tz = ZoneInfo(tz)
        self.db = sqlite3.connect(str(db_path), check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY, chat_id INTEGER, due TEXT, text TEXT,"
            " fired INTEGER DEFAULT 0)"
        )
        self.db.commit()

    def parse(self, when: str) -> datetime:
        dt = datetime.fromisoformat(when)
        return dt if dt.tzinfo else dt.replace(tzinfo=self.tz)

    def add(self, chat_id: int, when: str, text: str) -> tuple[int, datetime]:
        due = self.parse(when)
        if due <= datetime.now(self.tz):
            raise ValueError("That time is in the past.")
        cur = self.db.execute("INSERT INTO reminders (chat_id, due, text) VALUES (?, ?, ?)",
                              (chat_id, due.isoformat(), text))
        self.db.commit()
        return cur.lastrowid, due

    def upcoming(self, chat_id: int) -> list[tuple[int, str, str]]:
        return self.db.execute(
            "SELECT id, due, text FROM reminders WHERE chat_id=? AND fired=0 ORDER BY due", (chat_id,)
        ).fetchall()

    def cancel(self, chat_id: int, rid: int) -> bool:
        cur = self.db.execute("DELETE FROM reminders WHERE id=? AND chat_id=? AND fired=0", (rid, chat_id))
        self.db.commit()
        return cur.rowcount > 0

    def due_now(self) -> list[tuple[int, int, str]]:
        now = datetime.now(self.tz)
        rows = self.db.execute("SELECT id, chat_id, due, text FROM reminders WHERE fired=0").fetchall()
        out = [(rid, chat, text) for rid, chat, due, text in rows if datetime.fromisoformat(due) <= now]
        for rid, _, _ in out:
            self.db.execute("UPDATE reminders SET fired=1 WHERE id=?", (rid,))
        self.db.commit()
        return out

    async def run_loop(self, send: Callable[[int, str], Awaitable[None]]) -> None:
        while True:
            for _, chat_id, text in self.due_now():
                try:
                    await send(chat_id, f"⏰ Reminder: {text}")
                except Exception:
                    pass
            await asyncio.sleep(30)


def add_apple_reminder(text: str, due: datetime) -> str:
    """Add to the default list in macOS Reminders. Returns a status line; never raises."""
    if sys.platform != "darwin":
        return "Apple Reminders skipped (not macOS)."
    local = due.astimezone()
    safe = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''
    set d to current date
    set year of d to {local.year}
    set day of d to 1
    set month of d to {local.month}
    set day of d to {local.day}
    set hours of d to {local.hour}
    set minutes of d to {local.minute}
    set seconds of d to 0
    tell application "Reminders" to make new reminder with properties {{name:"{safe}", remind me date:d}}
    '''
    try:
        from .config import clean_env

        subprocess.run(["osascript", "-e", script], check=True, capture_output=True, timeout=20, env=clean_env())
        return "Also added to Apple Reminders."
    except Exception as e:  # permission prompt not yet granted, etc.
        return f"Apple Reminders failed ({type(e).__name__}); the Telegram reminder is still set."
