"""Append-only JSONL log of every tool call, approval and refusal."""

from __future__ import annotations

import json
import time
from pathlib import Path

from .guards import contains_card_number

_path: Path | None = None


def init_audit(path: Path) -> None:
    global _path
    _path = Path(path)
    _path.parent.mkdir(parents=True, exist_ok=True)


MAX_BYTES, BACKUPS = 10_000_000, 5


def _rotate() -> None:
    """audit.jsonl -> audit.jsonl.1 -> … -> audit.jsonl.5 (oldest dropped) once it passes MAX_BYTES."""
    if not _path.exists() or _path.stat().st_size < MAX_BYTES:
        return
    for i in range(BACKUPS - 1, 0, -1):
        older = _path.with_name(f"{_path.name}.{i}")
        if older.exists():
            older.replace(_path.with_name(f"{_path.name}.{i + 1}"))
    _path.replace(_path.with_name(f"{_path.name}.1"))


def audit(event: str, **fields) -> None:
    if _path is None:
        return
    _rotate()
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
    line = json.dumps(record, default=str, ensure_ascii=False)
    if contains_card_number(line):
        line = json.dumps({"ts": record["ts"], "event": event, "redacted": True})
    with _path.open("a") as f:
        f.write(line + "\n")
