"""Attaching only to the agent's own Chrome, and log rotation/redaction."""

import asyncio
import json
import logging
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from home_agent import audit as audit_mod
from home_agent.browser import BrowserHost, _devtools_up
from home_agent.logging_setup import setup_logging

from .test_secure_fill import CHROME, settings


class FakeElectron(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"Browser": "Chrome/120.0", "User-Agent": "Mozilla/5.0 Electron/28.0.0",
                           "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/x"}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_port_taken_by_another_app_is_skipped(tmp_path):
    port = free_port()
    squatter = ThreadingHTTPServer(("127.0.0.1", port), FakeElectron)
    threading.Thread(target=squatter.serve_forever, daemon=True).start()
    assert not _devtools_up(port)  # an Electron app isn't mistaken for Chrome
    s = settings(tmp_path)
    s.browser_mode, s.chrome_path, s.cdp_port, s.chrome_args = "attach", CHROME, port, ["--headless=new"]

    async def go():
        host = BrowserHost(s)
        lane = host.new_lane()
        await lane.start()
        state = json.loads((tmp_path / "chrome.json").read_text())
        assert state["port"] != port and _devtools_up(state["port"])
        await host.close()
        # Restart: re-attaches to the same Chrome it started (same pid), not a new one.
        host2 = BrowserHost(s)
        lane2 = host2.new_lane()
        await lane2.start()
        assert json.loads((tmp_path / "chrome.json").read_text()) == state
        await host2.close()
        return state

    try:
        state = asyncio.run(go())
    finally:
        squatter.shutdown()
        subprocess.run(["pkill", "-f", f"user-data-dir={s.browser_profile_dir}"])
    assert state


def test_logs_rotate_and_redact(tmp_path):
    flt = setup_logging(tmp_path / "logs", max_bytes=2000, backups=2)
    flt.redact = lambda t: t.replace("Hunter2-secret", "[hidden]")
    log = logging.getLogger("home_agent.test")
    try:
        raise ValueError("card 4111 1111 1111 1111 and Hunter2-secret and sk-ant-api03-abcdefghijklmnop")
    except ValueError:
        log.exception("task failed")
    for i in range(200):
        log.info("filler line %d %s", i, "x" * 40)
    logs = tmp_path / "logs"
    files = sorted(p.name for p in logs.iterdir())
    assert "home-agent.log.1" in files and "home-agent.log.2" in files and "home-agent.log.3" not in files
    errors = (logs / "errors.log").read_text()
    assert "task failed" in errors and "ValueError" in errors
    for secret in ("4111", "Hunter2-secret", "abcdefghijklmnop"):
        assert secret not in errors
    for h in list(logging.getLogger().handlers):
        logging.getLogger().removeHandler(h)


def test_audit_rotates(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_mod, "MAX_BYTES", 500)
    audit_mod.init_audit(tmp_path / "audit.jsonl")
    for i in range(100):
        audit_mod.audit("event", n=i, pad="y" * 50)
    names = {p.name for p in tmp_path.iterdir()}
    assert {"audit.jsonl", "audit.jsonl.1", "audit.jsonl.5"} <= names and "audit.jsonl.6" not in names
    audit_mod._path = None
