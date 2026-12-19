import asyncio
import json
import os
import shutil
from types import SimpleNamespace

import pytest
from anthropic.types.beta import BetaToolUseBlock

from home_agent.approvals import Broker
from home_agent.browser import HomeBrowser
from home_agent.config import Settings
from home_agent.observer import Observer, start_trace
from home_agent.secure_fill import SecretRegistry

CHROME = os.environ.get("HOME_AGENT_TEST_CHROME") or shutil.which("google-chrome") or shutil.which("chromium")


def settings(tmp_path, **kw):
    s = Settings(anthropic_api_key="x", telegram_bot_token="x", telegram_user_id=1, memory_dir=tmp_path / "mem",
                 browser_profile_dir=tmp_path / "profile", browser_mode="launch", browser_channel=None, browser_executable=CHROME,
                 headless=True, allow_local_urls=True, **kw)
    s.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    return s


class FakeClient:
    """Stands in for AsyncAnthropic: returns a forced tool call with the given input."""

    def __init__(self, tool_input=None, fail=False):
        self.tool_input, self.fail, self.calls = tool_input, fail, []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise RuntimeError("offline")
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=self.tool_input)])


LEARNING = {
    "outcome": "success",
    "summary": "Learned how to book AMC tickets.",
    "playbook": {"slug": "amc-book-tickets", "title": "Book movie tickets on AMC",
                 "when_to_use": "Buying movie tickets at AMC theatres", "sites": ["amctheatres.com"],
                 "steps": ["Open the theatre page", "Pick the showtime", "Choose seats in the seat map"],
                 "gotchas": ["Seat map loads in an iframe; wait 2s before clicking"],
                 "ask_user_about": ["showtime", "seats"]},
    "rules": ["For movie bookings, prefer Dolby Cinema over IMAX"],
}


def test_trace_sanitizes_and_detects_signal():
    secrets = SecretRegistry()
    secrets.add("S3cret-Passw0rd!")
    t = start_trace("book tickets", [], secrets)
    t.add("tool", tool="ask_user", input={"q": "pay with 4111 1111 1111 1111?"})
    t.add("browser", action="type", input={"text": "my pw is S3cret-Passw0rd!"}, ok=True)
    dump = json.dumps(t.events)
    assert "4111" not in dump and "S3cret" not in dump and "[hidden]" in dump
    assert t.has_signal()
    assert not start_trace("what's 2+2", [], None).has_signal()


def test_learn_draft_apply_and_feed(tmp_path):
    async def go():
        s = settings(tmp_path)
        obs = Observer(s, FakeClient(LEARNING))
        t = start_trace("2 tickets for Dune at AMC Metreon", [], SecretRegistry())
        t.add("browser", action="navigate", input={"url": "amctheatres.com"}, ok=True)
        t.add("approval", title="Click", detail="Purchase", approved=False)
        draft = await obs.learn(t, "Booked.")
        assert draft and obs.pending() and "New playbook: amc-book-tickets" in obs.describe(draft)
        # Not used before approval.
        assert not (obs.playbooks / "amc-book-tickets.md").exists()
        assert "Saved playbook amc-book-tickets, 1 rule(s)." == obs.apply(draft["id"])
        md = (obs.playbooks / "amc-book-tickets.md").read_text()
        assert "## Gotchas" in md and "iframe" in md
        assert "Dolby" in obs.rules.read_text()
        # Feed: picked by the small model, put into the prompt with the rules.
        obs.client = FakeClient({"slugs": ["amc-book-tickets", "made-up"]})
        picked = await obs.select("get me movie tickets tonight")
        assert picked == ["amc-book-tickets"]
        block = obs.context_block(picked)
        assert "Standing rules" in block and "Book movie tickets on AMC" in block
        # Keyword fallback when the model call fails.
        obs.client = FakeClient(fail=True)
        assert await obs.select("book tickets at amc") == ["amc-book-tickets"]
        # Updating keeps the old version in history; duplicate rules aren't added twice.
        obs.client = FakeClient(LEARNING)
        t2 = start_trace("AMC again", [], None)
        t2.playbooks_used = ["amc-book-tickets"]
        t2.add("browser", action="left_click", input={}, ok=False, error="stale ref")
        d2 = await obs.learn(t2, "Booked.")
        assert "Update playbook" in obs.describe(d2)
        assert obs.apply(d2["id"]) == "Saved playbook amc-book-tickets."
        assert list(obs.history.glob("amc-book-tickets.*.md"))
        assert json.loads(obs.stats_path.read_text())["amc-book-tickets"]["uses"] == 1
        # Discard.
        d3 = await obs.learn(t2, "x")
        assert obs.discard(d3["id"]) == "Discarded." and not obs.pending()

    asyncio.run(go())


def test_learning_with_a_secret_is_dropped(tmp_path):
    async def go():
        leaky = json.loads(json.dumps(LEARNING))
        leaky["playbook"]["steps"].append("Sign in with S3cret-Passw0rd!")
        obs = Observer(settings(tmp_path), FakeClient(leaky))
        secrets = SecretRegistry()
        secrets.add("S3cret-Passw0rd!")
        t = start_trace("sign in", [], secrets)
        t.add("browser", action="navigate", input={}, ok=True)
        assert await obs.learn(t, "ok") is None and not obs.pending()

    asyncio.run(go())


def test_no_learning_call_for_trivial_tasks(tmp_path):
    async def go():
        client = FakeClient(LEARNING)
        obs = Observer(settings(tmp_path), client)
        assert await obs.learn(start_trace("what time is it", [], None), "3pm") is None
        assert client.calls == []

    asyncio.run(go())


class T:
    def __init__(self):
        self.sent = []

    async def send_approval(self, rid, text, img):
        self.sent.append(rid)

    async def send_question(self, *a):
        pass

    async def send_text(self, t):
        pass


def test_corrections_are_recorded():
    async def go():
        t = start_trace("buy", [], None)
        tr = T()
        b = Broker(tr, timeout_s=5)
        task = asyncio.create_task(b.approve("Click", "Place your order $45", None))
        await asyncio.sleep(0.05)
        b.resolve_approval(tr.sent[0], False)
        await task
        q = asyncio.create_task(b.ask("Which?", ["7pm", "9pm"]))
        await asyncio.sleep(0.05)
        b.answer("neither, find a Dolby show")
        await q
        kinds = [(e["kind"], e.get("approved"), e.get("answer")) for e in t.events]
        assert ("approval", False, None) in kinds and ("question", None, "neither, find a Dolby show") in kinds

    asyncio.run(go())


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_browser_actions_are_recorded(tmp_path):
    async def go():
        b = HomeBrowser(settings(tmp_path))
        cfg = b.to_dict().get("configs") or {}
        assert cfg.get("hold_key", {}).get("enabled") is False and "left_click" not in cfg
        await b.start()
        t = start_trace("look at a page", [], b.secrets)
        try:
            for i, (name, inp) in enumerate([("navigate", {"url": "about:blank"}),
                                             ("left_click", {"target": {"type": "ref", "ref": "ref_999"}}),
                                             ("hold_key", {"text": "a", "duration": 1})]):
                await b.tool_result(BetaToolUseBlock(id=f"t{i}", type="tool_use", name=name, input=inp,
                                                     toolset_name="browser"))
        finally:
            await b.close()
        ev = [(e["action"], e["ok"]) for e in t.events if e["kind"] == "browser"]
        assert ("navigate", True) in ev and ("left_click", False) in ev
        assert all(a != "hold_key" for a, _ in ev)  # disabled member: refused by the SDK before running

    asyncio.run(go())
