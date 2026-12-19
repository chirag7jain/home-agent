import asyncio

import pytest
from anthropic.tools import ToolError
from anthropic.types.beta import BetaMemoryTool20250818CreateCommand as Create

from home_agent.approvals import Broker
from home_agent.guards import (
    contains_card_number,
    is_commit_click,
    is_commit_enter,
    largest_total,
    looks_sensitive_field,
    url_allowed,
)
from home_agent.memory import GuardedMemoryTool, seed_memory


def test_card_numbers():
    assert contains_card_number("my card 4111 1111 1111 1111 thanks")
    assert contains_card_number("4242-4242-4242-4242")
    assert not contains_card_number("order 112-4567890-1234567")  # Amazon order id, fails Luhn
    assert not contains_card_number("call 415 555 0100")


def test_commit_clicks():
    assert is_commit_click({"tag": "input", "type": "submit", "text": "Place your order"})
    assert is_commit_click({"tag": "button", "text": "Buy Now"})
    assert is_commit_click({"tag": "a", "text": "Complete booking"})
    assert is_commit_click({"tag": "button", "type": "submit", "text": "Continue", "inForm": True})
    assert not is_commit_click({"tag": "button", "type": "submit", "text": "Search", "inForm": True})
    assert not is_commit_click({"tag": "a", "text": "Showtimes"})
    assert not is_commit_click({"tag": "button", "type": "button", "text": "Add to cart"})


def test_enter_and_sensitive_fields():
    assert is_commit_enter({"tag": "input", "type": "text", "name": "address1", "inForm": True})
    assert not is_commit_enter({"tag": "input", "type": "search", "name": "q", "inForm": True})
    assert not is_commit_enter({"tag": "input", "type": "text", "name": "notes", "inForm": False})
    assert looks_sensitive_field({"type": "password"})
    assert looks_sensitive_field({"autocomplete": "cc-number"})
    assert looks_sensitive_field({"name": "cvv"})
    assert not looks_sensitive_field({"name": "email", "type": "email"})


def test_totals():
    page = "Items: $40.00\nShipping: $5.99\nOrder total: $45.99\nGift card balance $100.00"
    assert largest_total(page) == 45.99
    assert largest_total("no prices") is None


@pytest.mark.parametrize("url,ok", [
    ("amazon.com", True), ("https://www.fandango.com/x", True), ("about:blank", True),
    ("file:///etc/passwd", False), ("javascript:alert(1)", False), ("http://localhost:8080", False),
    ("http://169.254.169.254/latest", False), ("http://192.168.1.1", False), ("https://router.local", False),
    ("https://evil.example", False),
])
def test_urls(url, ok):
    assert url_allowed(url, ["evil.example"])[0] is ok


def test_memory_refuses_secrets(tmp_path):
    seed_memory(tmp_path)
    mem = GuardedMemoryTool(tmp_path)

    async def go():
        await mem.create(Create(command="create", path="/memories/playbooks/amc.md", file_text="Use row G"))
        with pytest.raises(ToolError):
            await mem.create(Create(command="create", path="/memories/x.md", file_text="card 4111111111111111"))
        with pytest.raises(ToolError):
            await mem.create(Create(command="create", path="/memories/x.md", file_text="password: hunter2"))

    asyncio.run(go())
    assert (tmp_path / "memories" / "playbooks" / "amc.md").read_text() == "Use row G"
    assert (tmp_path / "memories" / "preferences.md").exists()


class FakeTransport:
    def __init__(self):
        self.sent = []

    async def send_approval(self, rid, text, img):
        self.sent.append(("approval", rid))

    async def send_question(self, text, options, image_png=None):
        self.sent.append(("question", text))

    async def send_text(self, text):
        self.sent.append(("text", text))


def test_broker_approve_and_timeout():
    async def go():
        t = FakeTransport()
        b = Broker(t, timeout_s=1)
        task = asyncio.create_task(b.approve("Pay", "$10", None))
        await asyncio.sleep(0.05)
        assert b.resolve_approval(t.sent[0][1], True)
        assert await task is True
        assert await b.approve("Pay", "$10", None) is False  # times out -> declined

        q = asyncio.create_task(b.ask("Which showtime?", ["7pm", "9pm"]))
        await asyncio.sleep(0.05)
        assert b.answer("9pm")
        assert await q == "9pm"

    asyncio.run(go())


def test_settings_repr_hides_secrets():
    from home_agent.config import Settings

    s = Settings(anthropic_api_key="sk-ant-test-key", telegram_bot_token="123:abc", telegram_user_id=1)
    assert "sk-ant-test-key" not in repr(s) and "123:abc" not in repr(s)
