import asyncio

from home_agent.approvals import Broker
from home_agent.prompts import system_prompt


class T:
    def __init__(self):
        self.sent = []

    async def send_approval(self, rid, text, img):
        self.sent.append(rid)

    async def send_question(self, *a):
        pass

    async def send_text(self, t):
        pass


def test_owner_gets_fyi_for_friend_approvals():
    async def go():
        fyis = []

        async def fyi(text):
            fyis.append(text)

        t = T()
        b = Broker(t, timeout_s=5)
        b.fyi = fyi
        task = asyncio.create_task(b.approve("Click", "Place your order\nTotal shown on page: $45.99", None))
        await asyncio.sleep(0.05)
        b.resolve_approval(t.sent[0], True)
        assert await task is True
        assert fyis and fyis[0].startswith("✅ approved: Click") and "$45.99" in fyis[0]

    asyncio.run(go())


def test_prompt_knows_who_is_talking():
    p = system_prompt("America/Los_Angeles", False, False, "Rahul")
    assert "conversation is with Rahul" in p and "preferences.md are Chirag's" in p
    assert "Who you're talking to" not in system_prompt("America/Los_Angeles", False, False)


def test_shared_users_from_config(tmp_path, monkeypatch):
    from home_agent import config

    (tmp_path / "config.yaml").write_text("shared_users:\n  123456789: Rahul\n")
    for k, v in {"ANTHROPIC_API_KEY": "x", "TELEGRAM_BOT_TOKEN": "y", "TELEGRAM_USER_ID": "42"}.items():
        monkeypatch.setenv(k, v)
    s = config.load_settings(tmp_path / "config.yaml")
    assert s.shared_users == {123456789: "Rahul"}
