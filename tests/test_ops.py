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
from home_agent.browser import BrowserHost
from home_agent.logging_setup import setup_logging

from .test_secure_fill import CHROME, settings


class FakeDevTools(BaseHTTPRequestHandler):
    """Another program answering DevTools on a port, looking just like a Chrome."""

    def do_GET(self):
        body = json.dumps({"Browser": "Chrome/140.0", "User-Agent": "Mozilla/5.0 Chrome/140.0",
                           "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/not-ours"}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def attach_settings(tmp_path):
    s = settings(tmp_path)
    s.browser_mode, s.chrome_path, s.chrome_args = "attach", CHROME, ["--headless=new"]
    return s, str(s.browser_profile_dir)


def wait_for(cond, seconds=15):
    import time as _time

    end = _time.time() + seconds
    while _time.time() < end:
        if cond():
            return True
        _time.sleep(0.25)
    return False


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_never_attaches_to_another_programs_debug_port(tmp_path):
    """What happened on the Mac: an older agent Chrome asked for port 9222, but another program already had it.
    That Chrome runs with the port on its command line while the port answers for someone else."""
    from home_agent.browser import _profile_chromes

    port = free_port()
    squatter = ThreadingHTTPServer(("127.0.0.1", port), FakeDevTools)
    threading.Thread(target=squatter.serve_forever, daemon=True).start()
    s, profile = attach_settings(tmp_path)
    subprocess.Popen([CHROME, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                      "--no-first-run", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    assert wait_for(lambda: _profile_chromes(profile))
    old_pid = _profile_chromes(profile)[0][0]

    async def go():
        host = BrowserHost(s)
        lane = host.new_lane()
        await lane.start()  # must not talk to the squatter: closes the stuck Chrome and starts its own
        await lane.active_page().goto("about:blank")
        now = _profile_chromes(profile)
        assert now and old_pid not in [p for p, _ in now] and all(prt != port for _, prt in now)
        await host.close()

    try:
        asyncio.run(go())
    finally:
        squatter.shutdown()
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_running_agent_chrome_is_adopted(tmp_path):
    """An agent Chrome that's already running and reachable (any port) is attached to, not replaced."""
    from home_agent.browser import _profile_chromes

    s, profile = attach_settings(tmp_path)
    subprocess.Popen([CHROME, "--headless=new", f"--remote-debugging-port={free_port()}", f"--user-data-dir={profile}",
                      "--no-first-run", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    assert wait_for(lambda: _profile_chromes(profile)) and wait_for(lambda: True, 2) is True
    before = _profile_chromes(profile)

    async def go():
        host = BrowserHost(s)
        lane = host.new_lane()
        await lane.start()
        assert _profile_chromes(profile) == before  # same Chrome, nothing new started
        await host.close()

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_leftover_agent_chrome_without_debugging_is_replaced(tmp_path):
    from home_agent.browser import _profile_chromes

    s, profile = attach_settings(tmp_path)
    subprocess.Popen([CHROME, "--headless=new", f"--user-data-dir={profile}", "--no-first-run", "about:blank"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    assert wait_for(lambda: _profile_chromes(profile))
    old = _profile_chromes(profile)[0][0]

    async def go():
        host = BrowserHost(s)
        lane = host.new_lane()
        await lane.start()
        assert old not in [p for p, _ in _profile_chromes(profile)]
        await host.close()

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_recovers_when_chrome_is_quit_between_and_during_tasks(tmp_path):
    from anthropic.types.beta import BetaToolUseBlock

    from home_agent.browser import _profile_chromes

    s, profile = attach_settings(tmp_path)
    n = [0]

    async def call(lane, name, **inp):
        n[0] += 1
        res = await lane.tool_result(BetaToolUseBlock(id=f"t{n[0]}", type="tool_use", name=name, input=inp,
                                                      toolset_name="browser"))
        return bool(res.get("is_error")), " ".join(c.get("text", "") for c in res["content"] if isinstance(c, dict))

    async def quit_chrome():
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])  # like pressing Cmd-Q
        for _ in range(40):
            if not _profile_chromes(profile):
                return
            await asyncio.sleep(0.25)

    async def go():
        host = BrowserHost(s)
        lane = host.new_lane()
        assert not (await call(lane, "navigate", url="about:blank"))[0]
        await lane.close()
        await quit_chrome()                                   # quit between tasks
        lane2 = host.new_lane()
        err, out = await call(lane2, "navigate", url="about:blank")
        assert not err, out                                   # the next task just gets a new Chrome
        await quit_chrome()                                   # quit in the middle of a task
        err, out = await call(lane2, "get_page_text")
        if err:                                               # at most one clear, retryable error
            assert "reopens automatically" in out or "No page is open" in out
        err, out = await call(lane2, "navigate", url="about:blank")
        assert not err, out
        await host.close()

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])


def test_logs_rotate_and_redact(tmp_path):
    flt = setup_logging(tmp_path / "logs", max_bytes=2000, backups=2)
    flt.redact = lambda t: t.replace("Hunter2-secret", "[hidden]")
    log = logging.getLogger("home_agent.test")
    try:
        raise ValueError("card 4111 1111 1111 1111 and Hunter2-secret and sk-ant-api03-abcdef")
    except ValueError:
        log.exception("task failed")
    for i in range(200):
        log.info("filler line %d %s", i, "x" * 40)
    logs = tmp_path / "logs"
    files = sorted(p.name for p in logs.iterdir())
    assert "home-agent.log.1" in files and "home-agent.log.2" in files and "home-agent.log.3" not in files
    errors = (logs / "errors.log").read_text()
    assert "task failed" in errors and "ValueError" in errors
    for secret in ("4111", "Hunter2-secret", "api03-abcdef"):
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


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_chrome_opens_only_when_used_and_closes_when_idle(tmp_path, monkeypatch):
    import time as _time

    from anthropic.types.beta import BetaToolUseBlock

    from home_agent.browser import _profile_chromes

    s, profile = attach_settings(tmp_path)
    s.chrome_idle_close_min = 0.02  # ~1 second, for the test

    async def call(lane, name, **inp):
        return await lane.tool_result(BetaToolUseBlock(id=f"t{_time.time()}", type="tool_use", name=name,
                                                       input=inp, toolset_name="browser"))

    async def go():
        host = BrowserHost(s)
        host._idle_check_s = 0.2
        lane = host.new_lane()
        # A task that never touches the browser: no Chrome.
        await lane.close()
        assert host.ctx is None and not _profile_chromes(profile)
        # A refused navigation doesn't open Chrome either.
        lane = host.new_lane()
        res = await call(lane, "navigate", url="file:///etc/passwd")
        assert res.get("is_error") and host.ctx is None and not _profile_chromes(profile)
        # The first real browser call opens it.
        res = await call(lane, "navigate", url="about:blank")
        assert not res.get("is_error") and host.ctx is not None and _profile_chromes(profile)
        await lane.close()
        # Idle (no task using it) -> Chrome quits; the next task reopens it.
        for _ in range(60):
            await asyncio.sleep(0.2)
            if host.ctx is None and not _profile_chromes(profile):
                break
        assert host.ctx is None and not _profile_chromes(profile)
        lane2 = host.new_lane()
        res = await call(lane2, "navigate", url="about:blank")
        assert not res.get("is_error") and _profile_chromes(profile)
        await host.close()

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_uses_its_own_port_range_and_clears_stale_locks(tmp_path):
    import os

    from home_agent.browser import _clear_stale_locks, _profile_chromes

    s, profile = attach_settings(tmp_path)
    s.cdp_port_start = free_port()
    # Lock files left behind by a Chrome that died (pid that no longer exists).
    os.symlink("somehost-999999", tmp_path / "profile" / "SingletonLock")
    (tmp_path / "profile" / "SingletonCookie").write_text("x")

    async def go():
        host = BrowserHost(s)
        lane = host.new_lane()
        await lane.start()
        chromes = _profile_chromes(profile)
        assert chromes and s.cdp_port_start <= chromes[0][1] < s.cdp_port_start + 100
        # Chrome made its own, live lock; a live owner's files are never removed.
        assert _clear_stale_locks(profile) == []
        await host.close()

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-9", "-f", f"user-data-dir={profile}"])
    assert wait_for(lambda: not _profile_chromes(profile))
    if os.path.lexists(tmp_path / "profile" / "SingletonLock"):   # killed Chrome leaves its lock: that is stale now
        assert "SingletonLock" in _clear_stale_locks(profile)
    assert _clear_stale_locks(profile) == []


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_doctor_browser_check(tmp_path):
    from home_agent.browser import _profile_chromes
    from home_agent.doctor import browser_check

    s, profile = attach_settings(tmp_path)
    s.cdp_port_start = free_port()
    (tmp_path / "page.html").write_text("<title>Doctor page</title>hello")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), __import__("functools").partial(
        __import__("http.server").server.SimpleHTTPRequestHandler, directory=str(tmp_path)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        checks = asyncio.run(browser_check(s, f"http://127.0.0.1:{httpd.server_address[1]}/page.html"))
        assert [c[0] for c in checks] == ["✅"] * 4 and "Doctor page" in checks[2][2]
        assert wait_for(lambda: not _profile_chromes(profile))      # it started Chrome, so it closed it
        s.chrome_path = "/nonexistent/chrome"
        bad = asyncio.run(browser_check(s))
        assert bad[-1][0] == "❌" and "start Chrome" in bad[-1][1] and "not found" in bad[-1][2]
    finally:
        httpd.shutdown()
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])
