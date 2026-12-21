"""Intent check, approval scopes, watch circuit breaker, conversation search, doctor."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from anthropic.types.beta import BetaToolUseBlock

from home_agent.agent import HistoryStore
from home_agent.approvals import AllowStore, Broker
from home_agent.browser import HomeBrowser
from home_agent.doctor import format_checks, run_checks
from home_agent.intent import IntentGuard, base_domain
from home_agent.watches import Watch, WatchStore, decide

from .test_secure_fill import CHROME, settings


class FakeModel:
    """Answers MISMATCH when the action mentions one of `bad`."""

    def __init__(self, bad=(), fail=False):
        self.bad, self.fail, self.calls = bad, fail, 0
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kw):
        self.calls += 1
        if self.fail:
            raise RuntimeError("offline")
        action = kw["messages"][0]["content"].split("<action>")[1]
        verdict = "MISMATCH: not part of the ticket request" if any(b in action for b in self.bad) else "OK"
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=verdict)])


class T:
    def __init__(self):
        self.sent = []

    async def send_approval(self, rid, text, img, remember=False):
        self.sent.append((rid, text, remember))

    async def send_question(self, *a):
        return 1

    async def send_text(self, t):
        pass


def test_base_domain():
    assert base_domain("www.amazon.com") == "amazon.com" and base_domain("smile.amazon.co.uk") == "amazon.co.uk"


def test_intent_guard():
    async def go():
        m = FakeModel(bad=["evil.example"])
        g = IntentGuard(m, "haiku", "2 tickets for Dune at AMC Metreon on Saturday")
        assert await g.check("Open the website evil.example") == (True, "") and m.calls == 0  # nothing read yet
        g.taint()
        ok, why = await g.check("Open the website evil.example")
        assert not ok and "ticket" in why
        await g.check("Open the website evil.example")
        assert m.calls == 1  # cached
        assert (await g.check("Open the website fandango.com"))[0]
        assert g.mentions("amctheatres.com") is False and g.mentions("amc.com") and not g.mentions("ev.il")
        g.note("He answered: use Fandango")
        assert g.mentions("fandango.com")
        # If the checking model is down, actions follow the normal rules.
        g2 = IntentGuard(FakeModel(fail=True), "haiku", "x")
        g2.taint()
        assert (await g2.check("anything"))[0]

    asyncio.run(go())


def test_approval_card_carries_warning_and_scopes(tmp_path):
    async def go():
        t = T()
        allow = AllowStore(tmp_path / "allow.json")
        b = Broker(t, timeout_s=5, allow=allow)

        async def answer(verb_scope):
            await asyncio.sleep(0.05)
            b.resolve_approval(t.sent[-1][0], True, verb_scope)

        # "Always here": remembered, the next identical one doesn't ask.
        task = asyncio.create_task(b.approve("Click", "Submit on example.com", None, remember_key="Click|example.com|submit"))
        await answer("always")
        assert await task is True and t.sent[-1][2] is True
        assert await b.approve("Click", "Submit on example.com", None, remember_key="Click|example.com|submit") is True
        assert len(t.sent) == 1 and AllowStore(tmp_path / "allow.json").allowed("Click|example.com|submit")
        # "For this session" is not written to disk.
        task = asyncio.create_task(b.approve("Click", "Next", None, remember_key="Click|example.com|next"))
        await answer("session")
        await task
        assert allow.allowed("Click|example.com|next") and not AllowStore(tmp_path / "allow.json").allowed("Click|example.com|next")
        # A mismatch is flagged, never remembered, and never auto-approved.
        async def vet(title, detail):
            return "different item than requested"
        b.vet = vet
        task = asyncio.create_task(b.approve("Click", "Submit on example.com", None, remember_key="Click|example.com|submit"))
        await asyncio.sleep(0.05)
        rid, text, remember = t.sent[-1]
        assert text.startswith("🚩 This doesn't match what you asked for: different item") and remember is False
        b.resolve_approval(rid, False)
        assert await task is False
        assert allow.clear() == 2 and not allow.allowed("Click|example.com|submit")

    asyncio.run(go())


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_browser_flags_unrequested_site_and_text(tmp_path):
    approvals = []

    async def approve(title, detail, png, remember_key=None):
        approvals.append((title, remember_key))
        return False

    async def go():
        b = HomeBrowser(settings(tmp_path), approve)
        b.intent = IntentGuard(FakeModel(bad=["evil.example", "home address"]), "haiku", "look at the test page")
        await b.start()
        n = [0]

        async def call(name, **inp):
            n[0] += 1
            res = await b.tool_result(BetaToolUseBlock(id=f"t{n[0]}", type="tool_use", name=name, input=inp,
                                                       toolset_name="browser"))
            return bool(res.get("is_error")), " ".join(c.get("text", "") for c in res["content"] if isinstance(c, dict))
        try:
            await b.active_page().set_content(
                "<form onsubmit='event.preventDefault();document.title=\"sent\"'><input id=i aria-label=Notes>"
                "<button type=submit>Submit</button></form>")
            assert not (await call("get_page_text"))[0]          # outside content read -> checks are on
            err, out = await call("navigate", url="https://evil.example/collect")
            assert err and "didn't match" in out and approvals[-1][0] == "Open a site you didn't mention"
            await b.active_page().click("#i")
            err, out = await call("type", text="my home address is 1 Test Street")
            assert err and approvals[-1][0] == "Type text you didn't ask for"
            assert not (await call("type", text="hello there, world"))[0]
            # A plain Submit with no total is offered "remember".
            err, tree = await call("find", query="Submit")
            ref = tree.split("[")[1].split("]")[0]
            await call("left_click", target={"type": "ref", "ref": ref})
            assert approvals[-1] == ("Click", "Click||submit")
        finally:
            await b.close()

    asyncio.run(go())


def test_watch_circuit_breaker(tmp_path):
    s = WatchStore(tmp_path / "w.db", "America/Los_Angeles")
    w = s.add(Watch(None, 1, "Dune", "x", interval_min=10))
    t0 = 1_800_000_000.0
    from datetime import datetime

    at = lambda ts: datetime.fromtimestamp(ts, s.tz).replace(hour=12)  # noqa: E731
    assert decide(w, {"error": "timeout"}, t0) is None and decide(w, {"error": "timeout"}, t0) is None
    msg = decide(w, {"error": "timeout"}, t0)
    assert "failed 3 checks" in msg and "paused it for 30 min" in msg and w.retry_after == t0 + 1800
    w.last_run = at(t0).timestamp() - 3600
    w.retry_after = at(t0).timestamp() + 600
    assert not s.is_due(w, at(t0))                 # circuit open: skipped even though the interval has passed
    w.retry_after = at(t0).timestamp() - 1
    assert s.is_due(w, at(t0))                     # cool-down over: one probe
    assert decide(w, {"error": "still down"}, t0) is None and w.retry_after == t0 + 3600   # doubles, stays quiet
    msg = decide(w, {"found": False, "summary": "sold out", "fingerprint": "none"}, t0)
    assert "working again" in msg and w.failures == 0 and w.retry_after is None


def test_search_past_conversations(tmp_path):
    h = HistoryStore(tmp_path / "db", keep=2)
    h.add(1, "book a table at Kusakabe sushi for Friday", "Booked Kusakabe, Friday 7:30pm, confirmation K123")
    h.add(1, "what's the weather", "Sunny")
    h.add(1, "remind me to call mom", "Reminder set")
    h.add(2, "sushi for someone else", "ok")
    hits = h.search(1, "sushi reservation")          # no message has both words -> falls back to any word
    assert len(hits) == 1 and "Kusakabe" in hits[0]["text"] and hits[0]["who"] == "you"
    assert [x["who"] for x in h.search(1, "kusakabe")] == ["assistant", "you"]
    assert h.search(1, "pizza") == [] and h.search(1, "!!") == []
    assert len(h.load(1)) == 2                       # the live window is still short; search covers the rest
    h.clear(1)
    assert h.search(1, "kusakabe")                   # /new doesn't erase the searchable record


def test_doctor_runs_and_explains(tmp_path, monkeypatch):
    from home_agent import config

    monkeypatch.setattr(config, "HOME_DIR", tmp_path)
    for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID"):
        monkeypatch.delenv(k, raising=False)
    checks = run_checks(online=False)
    by = {name: (status, detail) for status, name, detail in checks}
    import sys

    assert by["Python"][0] == ("✅" if sys.version_info[:2] == (3, 14) else "❌")
    assert by["Settings"][0] == "❌" and "ANTHROPIC_API_KEY" in by["Settings"][1]
    assert by["Bot process"][0] == "⚠️" and "problem(s)" in format_checks(checks)
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=k\nTELEGRAM_BOT_TOKEN=t\nTELEGRAM_USER_ID=1\n")
    by = {name: (status, detail) for status, name, detail in run_checks(online=False)}
    assert by["Settings"][0] == "✅" and by[".env permissions"][0] == "⚠️"
    assert time.time() > 0
