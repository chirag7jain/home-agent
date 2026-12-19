"""Watches: recurring checks ("tell me when Saturday IMAX tickets show up"), every X minutes or at set times a day.

Each check is a short, read-only agent run in its own browser tab: approvals are switched off, so it can look but
can't buy, sign in, submit or change anything. It ends by reporting `found`, a summary, a link and a fingerprint of
what it saw. You're notified when the condition is met and the fingerprint differs from what you were last told
(notify="found"), whenever the result changes ("change"), or after every check ("every"). Buttons on the alert:
act on it (a normal task, with the usual approvals), pause, stop.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from .audit import audit

NOTIFY_MODES = ("found", "change", "every")


@dataclass
class Watch:
    id: int | None
    chat_id: int
    title: str
    check: str                       # what to check and what counts as "found", in plain words
    interval_min: int | None = None  # every N minutes ...
    daily_at: list[str] = field(default_factory=list)  # ... and/or at these local times ("09:00")
    active_from: str = "07:00"       # only between these local times (interval watches)
    active_to: str = "23:30"
    until: str | None = None         # ISO date/time; the watch ends after it
    notify: str = "found"
    status: str = "active"           # active | paused | done
    last_run: float | None = None
    last_fingerprint: str | None = None   # what the last check saw
    notified_fingerprint: str | None = None  # what Chirag was last told about
    last_summary: str = ""
    runs: int = 0
    failures: int = 0
    retry_after: float | None = None  # circuit breaker: no checks before this time after repeated failures
    created: float = field(default_factory=time.time)

    def describe(self, tz: ZoneInfo) -> str:
        when = []
        if self.interval_min:
            when.append(f"every {self.interval_min} min ({self.active_from}–{self.active_to})")
        if self.daily_at:
            when.append("daily at " + ", ".join(self.daily_at))
        until = f", until {self.until}" if self.until else ""
        last = (f"; last check {datetime.fromtimestamp(self.last_run, tz):%a %H:%M}" if self.last_run else "")
        return f"#{self.id} [{self.status}] {self.title}: {' + '.join(when)}{until}{last}"


def _hm(s: str) -> tuple[int, int]:
    h, _, m = s.strip().partition(":")
    return int(h), int(m or 0)


class WatchStore:
    def __init__(self, db_path: Path, tz: str):
        self.tz = ZoneInfo(tz)
        self.db = sqlite3.connect(str(db_path), check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS watches (id INTEGER PRIMARY KEY, data TEXT)")
        self.db.commit()

    def add(self, w: Watch) -> Watch:
        cur = self.db.execute("INSERT INTO watches (data) VALUES (?)", ("{}",))
        w.id = cur.lastrowid
        self.save(w)
        return w

    def save(self, w: Watch) -> None:
        self.db.execute("UPDATE watches SET data=? WHERE id=?", (json.dumps(asdict(w)), w.id))
        self.db.commit()

    def get(self, wid: int) -> Watch | None:
        row = self.db.execute("SELECT data FROM watches WHERE id=?", (wid,)).fetchone()
        return Watch(**json.loads(row[0])) if row else None

    def all(self, chat_id: int | None = None, include_done: bool = False) -> list[Watch]:
        ws = [Watch(**json.loads(r[0])) for r in self.db.execute("SELECT data FROM watches ORDER BY id")]
        return [w for w in ws if (chat_id is None or w.chat_id == chat_id) and (include_done or w.status != "done")]

    # ---- scheduling --------------------------------------------------------------------------------
    def expired(self, w: Watch, now: datetime) -> bool:
        if not w.until:
            return False
        end = datetime.fromisoformat(w.until)
        if end.tzinfo is None:
            end = end.replace(tzinfo=self.tz)
            if len(w.until) <= 10:  # a date: watch through the end of that day
                end += timedelta(days=1)
        return now >= end

    def is_due(self, w: Watch, now: datetime) -> bool:
        if w.status != "active":
            return False
        if w.retry_after and now.timestamp() < w.retry_after:
            return False  # paused after repeated failures; one probe when the cool-down ends
        last = datetime.fromtimestamp(w.last_run, self.tz) if w.last_run else None
        for t in w.daily_at:
            h, m = _hm(t)
            slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if slot <= now and (last is None or last < slot) and now - slot < timedelta(hours=2):
                return True
        if w.interval_min:
            fh, fm = _hm(w.active_from)
            th, tm = _hm(w.active_to)
            start = now.replace(hour=fh, minute=fm, second=0, microsecond=0)
            end = now.replace(hour=th, minute=tm, second=0, microsecond=0)
            in_window = start <= now <= end if start <= end else (now >= start or now <= end)  # e.g. 22:00–02:00
            if in_window and (last is None or (now - last) >= timedelta(minutes=w.interval_min)):
                return True
        return False


BREAKER_AFTER, BREAKER_BASE_S, BREAKER_MAX_S = 3, 30 * 60, 6 * 3600

Verdict = dict  # {"found": bool, "summary": str, "fingerprint": str, "url": str | None} or {"error": str}


def decide(w: Watch, verdict: Verdict, now_ts: float | None = None) -> str | None:
    """Update the watch from one check's verdict; return the alert text to send, or None."""
    w.runs += 1
    w.last_run = now_ts if now_ts is not None else time.time()
    if "error" in verdict:
        w.failures += 1
        if w.failures < BREAKER_AFTER:
            return None
        # Circuit open: stop hammering a broken site. Cool-down doubles each time the probe fails again.
        cooldown = min(BREAKER_BASE_S * 2 ** (w.failures - BREAKER_AFTER), BREAKER_MAX_S)
        w.retry_after = w.last_run + cooldown
        if w.failures > BREAKER_AFTER:
            return None  # already told you; stay quiet until it recovers
        return (f"⚠️ Watch #{w.id} ({w.title}) failed 3 checks in a row: {verdict['error'][:200]}\n"
                f"I've paused it for {cooldown // 60:.0f} min and will then try once; the pause doubles while it "
                "keeps failing (up to 6 h). “Check now” tries right away.")
    recovered = w.failures >= BREAKER_AFTER
    w.failures, w.retry_after = 0, None
    fp = (verdict.get("fingerprint") or verdict.get("summary") or "").strip()[:500]
    changed = fp != (w.last_fingerprint or "")
    w.last_fingerprint, w.last_summary = fp, verdict.get("summary", "")[:1000]
    found = bool(verdict.get("found"))
    send = (w.notify == "every" or (w.notify == "change" and changed)
            or (w.notify == "found" and found and fp != (w.notified_fingerprint or "")))
    if not send:
        return f"✅ Watch #{w.id} ({w.title}) is working again. Latest: {w.last_summary[:300]}" if recovered else None
    w.notified_fingerprint = fp
    head = "🎯" if found else "🔎"
    url = f"\n{verdict['url']}" if verdict.get("url") else ""
    return f"{head} Watch #{w.id}: {w.title}\n{w.last_summary}{url}"


RunCheck = Callable[[Watch], Awaitable[Verdict]]
Alert = Callable[[Watch, str], Awaitable[None]]


class WatchRunner:
    """Runs due watches one at a time, only while no task of yours is running."""

    def __init__(self, store: WatchStore, run_check: RunCheck, alert: Alert, busy: asyncio.Lock):
        self.store, self.run_check, self.alert, self.busy = store, run_check, alert, busy

    async def tick(self, now: datetime | None = None, force_id: int | None = None) -> None:
        """Run due watches. force_id runs that one watch now, whatever its schedule (the "Check now" button)."""
        now = now or datetime.now(self.store.tz)
        for w in self.store.all():
            if force_id is not None and w.id != force_id:
                continue
            if w.status == "active" and self.store.expired(w, now):
                w.status = "done"
                self.store.save(w)
                await self.alert(w, f"⏹ Watch #{w.id} ({w.title}) ended at its end date. Last seen: {w.last_summary[:300]}")
                continue
            if force_id is None and not self.store.is_due(w, now):
                continue
            if force_id is not None and w.status != "active":
                continue
            if self.busy.locked():
                if force_id is not None:
                    await self.alert(w, f"I'm busy with a task; watch #{w.id} will check right after.")
                    w.last_run = None
                    self.store.save(w)
                return  # a task of yours is running; try again on the next tick
            async with self.busy:
                try:
                    verdict = await self.run_check(w)
                except Exception as e:
                    verdict = {"error": f"{type(e).__name__}: {e}"}
            fresh = self.store.get(w.id)  # it may have been paused/stopped while running
            if fresh and fresh.status != "active":
                w.status = fresh.status
            msg = decide(w, verdict, now.timestamp())
            self.store.save(w)
            audit("watch_checked", id=w.id, found=verdict.get("found"), error=verdict.get("error"))
            if msg:
                await self.alert(w, msg)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as e:
                audit("watch_loop_error", error=repr(e))
            await asyncio.sleep(30)


WATCH_PROMPT = """
# Scheduled check (nobody is watching right now)
You are running a recurring check that Chirag set up. Look only: don't add to cart, sign in, fill forms, buy,
book, submit or change anything (approvals are switched off, so those actions are refused anyway). Don't ask
questions. Use web_search and the browser to check, quickly: this runs repeatedly, so go straight to the right page
(use any matching playbook) and stop once you know.

Then call report_check exactly once:
- found: whether what he's waiting for is available / true right now.
- summary: 1-3 short lines with the specifics he'd act on (dates, showtimes, prices, seats, stock).
- fingerprint: a short stable string of what's available (e.g. sorted showtimes + formats), so an unchanged result
  isn't reported twice. Leave out things that change every check (timestamps, "X people viewing").
- url: the page to act on, if any.
"""
