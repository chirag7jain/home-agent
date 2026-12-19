"""Supervisor end-to-end in a throwaway git repo, with a stand-in for Claude Code and a tiny app as the bot."""

import asyncio
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from home_agent.changes import Changes
from home_agent.supervisor import ErrorEvent, LogTail, Supervisor, parse_errors

PY = sys.executable

APP = textwrap.dedent("""
    import json, os, pathlib, sys, time
    home = pathlib.Path(sys.argv[1])
    if pathlib.Path("VERSION").read_text().strip() == "broken":
        sys.exit(1)
    (home / "run").mkdir(parents=True, exist_ok=True)
    (home / "run" / "ready.json").write_text(json.dumps({"pid": os.getpid()}))
    time.sleep(600)
""")

# Stand-in for `claude -p`: applies the edit named in FAKE_EDIT ("path=content"), prints a summary.
FAKE_CLAUDE = textwrap.dedent("""
    import os, pathlib, sys
    path, _, content = os.environ["FAKE_EDIT"].partition("=")
    if path:
        p = pathlib.Path(path); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(content)
    print("Looked at the error.\\nSUMMARY: changed " + (path or "nothing") + "\\nRISK: low")
""")


class FakeTG:
    def __init__(self):
        self.msgs, self.files = [], []

    async def send(self, text, buttons=None):
        self.msgs.append((text, buttons))

    async def send_file(self, name, content, caption=""):
        self.files.append((name, content))


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                   capture_output=True)


@pytest.fixture
def setup(tmp_path):
    repo, home = tmp_path / "proj", tmp_path / "home"
    repo.mkdir()
    (repo / "app.py").write_text(APP)
    (repo / "VERSION").write_text("v1\n")
    (repo / "home_agent").mkdir()
    (repo / "home_agent" / "supervisor.py").write_text("# fixer\n")
    tool = tmp_path / "fake_claude.py"
    tool.write_text(FAKE_CLAUDE)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")

    def make(edit: str):
        env = {"PATH": "/usr/bin:/bin", "FAKE_EDIT": edit}
        tg = FakeTG()
        sup = Supervisor(repo, home, [PY, "app.py", str(home)],
                         [PY, "-c", "import sys; sys.exit(open('VERSION').read().strip() == 'bad-tests')"],
                         [PY, str(tool)], tg=tg, ready_timeout=6, idle_timeout=1, claude_env=env)
        return sup, tg

    return repo, home, make


ERROR = """2026-12-18 15:57:01,123 ERROR home_agent.bot: task failed
Traceback (most recent call last):
  File "/Users/cj/projects/home-agent/home_agent/browser.py", line 306, in _attach
    self._browser = await self._pw.chromium.connect_over_cdp(endpoint)
playwright._impl._errors.Error: Browser context management is not supported."""


def test_parse_errors_skips_network_blips():
    text = ERROR + "\n2026-12-18 15:58:00,000 ERROR telegram.ext: x\nTraceback...\ntelegram.error.NetworkError: Bad Gateway"
    events = parse_errors(text, Path("/x"))
    assert len(events) == 1 and events[0].signature == "playwright._impl._errors.Error@home_agent/browser.py:306"


def test_log_tail_survives_rotation(tmp_path):
    log = tmp_path / "errors.log"
    log.write_text("old\n")
    t = LogTail(log)
    assert t.read() == ""
    with log.open("a") as f:
        f.write("new 1\n")
    assert t.read() == "new 1\n"
    log.rename(tmp_path / "errors.log.1")
    log.write_text("after rotation\n")
    assert t.read() == "after rotation\n"


def test_fix_proposed_applied_and_restarted(setup):
    repo, home, make = setup
    sup, tg = make("VERSION=v2\n")

    async def go():
        await sup.start_child()
        assert await sup.healthy()
        p = await sup.propose(ErrorEvent(ERROR, "Error@home_agent/browser.py:306"))
        assert p.status == "proposed" and p.tests_ok and p.files == ["VERSION"] and Path(p.worktree).exists()
        text, buttons = tg.msgs[-1]
        assert "Fix #" in text and "tests pass" in text and buttons[0][1] == f"fix:apply:{p.id}"
        assert tg.files and "+v2" in tg.files[0][1]
        assert (repo / "VERSION").read_text() == "v1\n"  # nothing live until approved
        old_pid = sup.child.pid
        Changes(home).decide(p.id, "apply")  # the bot writes this when you tap Apply
        await sup.handle_decisions()
        assert "applied and the bot restarted fine" in tg.msgs[-1][0]
        assert (repo / "VERSION").read_text() == "v2\n" and sup.child.pid != old_pid
        assert not Path(p.worktree).exists() and sup.proposal(p.id).status == "applied"
        await sup.stop_child()

    asyncio.run(go())


def test_fix_that_breaks_startup_is_rolled_back(setup):
    repo, home, make = setup
    sup, tg = make("VERSION=broken\n")

    async def go():
        await sup.start_child()
        assert await sup.healthy()
        p = await sup.propose(ErrorEvent(ERROR, "sig-broken"))
        msg = await sup.apply(p.id)
        assert "rolled it back" in msg and "previous version is running again" in msg
        assert (repo / "VERSION").read_text() == "v1\n" and sup.proposal(p.id).status == "rolled_back"
        await sup.stop_child()

    asyncio.run(go())


def test_fixer_cannot_edit_itself(setup):
    repo, home, make = setup
    sup, tg = make("home_agent/supervisor.py=# disabled\n")

    async def go():
        p = await sup.propose(ErrorEvent(ERROR, "sig-self"))
        assert p.status == "failed" and "rejected" in tg.msgs[-1][0]
        assert (repo / "home_agent" / "supervisor.py").read_text() == "# fixer\n"

    asyncio.run(go())


def test_failing_tests_are_reported_and_discard_cleans_up(setup):
    repo, home, make = setup
    sup, tg = make("VERSION=bad-tests\n")

    async def go():
        p = await sup.propose(ErrorEvent(ERROR, "sig-tests"))
        assert not p.tests_ok and "tests FAIL" in tg.msgs[-1][0]
        assert "Discarded" in await sup.discard(p.id)
        assert not Path(p.worktree).exists()
        # Same error again: not retried during the cool-down.
        assert not sup.should_fix("sig-tests")

    asyncio.run(go())


def test_build_request_from_telegram(setup):
    repo, home, make = setup
    sup, tg = make("FEATURE.md=orders command\n")

    async def go():
        rid = Changes(home).request_build("add an /orders command")
        await sup.step()
        for _ in range(100):
            await asyncio.sleep(0.1)
            if sup.proposal(rid) and sup.proposal(rid).status != "in progress":
                break
        p = sup.proposal(rid)
        assert p and p.status == "proposed" and p.files == ["FEATURE.md"]
        assert any("Building #" in m for m, _ in tg.msgs) and "Change #" in tg.msgs[-1][0]
        assert Changes(home).pending()[0]["id"] == rid

    asyncio.run(go())
