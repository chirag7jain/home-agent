"""Hand-off between the bot and the supervisor (separate processes) through small files in ~/.home-agent."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path


class Changes:
    def __init__(self, home: Path):
        self.fix_dir = Path(home) / "fixes"
        self.run_dir = Path(home) / "run"
        for d in (self.fix_dir, self.run_dir):
            d.mkdir(parents=True, exist_ok=True)

    def request_build(self, text: str) -> str:
        """Queue a change request for the supervisor; returns its id."""
        rid = uuid.uuid4().hex[:6]
        tmp = self.fix_dir / f".{rid}.tmp"
        tmp.write_text(json.dumps({"id": rid, "text": text, "time": time.time()}))
        tmp.replace(self.fix_dir / f"{rid}.request")  # atomic: the supervisor never sees half a file
        return rid

    def decide(self, pid: str, action: str) -> bool:
        if action not in ("apply", "discard") or not (self.fix_dir / f"{pid}.json").exists():
            return False
        (self.fix_dir / f"{pid}.decision").write_text(action)
        return True

    def pending(self) -> list[dict]:
        out = []
        for p in sorted(self.fix_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
            if p.name == "history.json":
                continue
            d = json.loads(p.read_text())
            if d.get("status") == "proposed":
                out.append(d)
        queued = [json.loads(p.read_text()) for p in self.fix_dir.glob("*.request")]
        return out + [{"id": q["id"], "status": "queued", "summary": q["text"]} for q in queued]

    def ready(self) -> None:
        (self.run_dir / "ready.json").write_text(json.dumps({"pid": os.getpid(), "time": time.time()}))

    def status(self, running: int) -> None:
        (self.run_dir / "status.json").write_text(json.dumps({"running": running, "time": time.time()}))
