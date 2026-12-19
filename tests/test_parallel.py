"""Parallel tasks: separate tabs per task in one Chrome, and the bot's task routing."""

import asyncio
import itertools
from types import SimpleNamespace

import pytest
from anthropic.types.beta import BetaToolUseBlock

from home_agent.bot import Bot
from home_agent.browser import BrowserHost
from home_agent.config import Settings

from .test_secure_fill import CHROME, settings
from .test_secure_fill import site  # noqa: F401,F811  (fixture)


async def call(b, n, name, **inp):
    res = await b.tool_result(BetaToolUseBlock(id=f"t{n}", type="tool_use", name=name, input=inp,
                                               toolset_name="browser"))
    text = "\n".join(c.get("text", "") for c in res["content"] if isinstance(c, dict))
    return bool(res.get("is_error")), text


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_two_tasks_share_chrome_with_separate_tabs(tmp_path, site):  # noqa: F811
    async def go():
        host = BrowserHost(settings(tmp_path))
        a, b = host.new_lane(), host.new_lane()
        await asyncio.gather(a.start(), b.start())
        try:
            # Both navigate at the same time, each in its own tab.
            (ea, oa), (eb, ob) = await asyncio.gather(call(a, 1, "navigate", url=f"{site}/login.html"),
                                                      call(b, 2, "navigate", url=f"{site}/checkout.html"))
            assert not ea and not eb and "Sign in" in oa and "Checkout" in ob
            assert a.active_page() is not b.active_page()
            assert "Sign in" in (await call(a, 3, "get_page_text"))[1]
            assert "Payment" in (await call(b, 4, "get_page_text"))[1]
            # A pop-up opened from lane A's tab joins lane A, not B.
            pa = a.active_page()
            await pa.evaluate("window.open(location.origin + '/checkout.html')")
            for _ in range(40):
                if len(a._tabs) == 2:
                    break
                await asyncio.sleep(0.1)
            assert len(a._tabs) == 2 and len(b._tabs) == 1 and "checkout" in a.active_page().url
            # Closing one lane leaves the other working.
            await a.close()
            assert (await call(b, 5, "screenshot"))[0] is False
        finally:
            await host.close()

    asyncio.run(go())


# ---- bot routing, with fake Telegram and a fake agent ----------------------------------------------

class FakeTG:
    def __init__(self):
        self.sent, self._ids = [], itertools.count(100)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append(text)
        return SimpleNamespace(message_id=next(self._ids))

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None):
        return await self.send_message(chat_id, caption)

    async def send_chat_action(self, *a, **k):
        pass


class FakeAgent:
    def __init__(self):
        self.active = self.peak = 0

    async def run(self, chat_id, text, broker, notify, speaker=None):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if text.startswith("ask"):
                answer = await broker.ask(f"Question from {text}?", ["a", "b"])
                return f"{text} got {answer}"
            await asyncio.sleep(0.3)
            return f"done {text}"
        finally:
            self.active -= 1


def make_bot(max_parallel=2):
    bot = object.__new__(Bot)
    bot.s = Settings(anthropic_api_key="x", telegram_bot_token="x", telegram_user_id=1,
                     max_parallel_tasks=max_parallel)
    bot.app = SimpleNamespace(bot=FakeTG())
    bot.agent = FakeAgent()
    bot.brokers, bot.running = {}, {}
    bot._task_no = itertools.count(1)
    bot.slots = asyncio.Semaphore(max_parallel)
    bot.changes = SimpleNamespace(status=lambda n: None)  # supervisor hand-off, not needed here
    bot.allow = None
    return bot


def update(text, reply_to=None):
    replies = []

    async def reply_text(t, reply_markup=None):
        replies.append(t)

    async def delete():
        replies.append("<deleted>")

    msg = SimpleNamespace(text=text, reply_to_message=SimpleNamespace(message_id=reply_to) if reply_to else None,
                          reply_text=reply_text, delete=delete)
    return SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=1)), replies


def test_tasks_run_in_parallel_up_to_the_limit_and_queue():
    async def go():
        bot = make_bot(max_parallel=2)
        for t in ["one", "two", "three"]:
            await bot.on_text(update(t)[0], None)
        await asyncio.sleep(0.05)
        assert any("#3 · ⏳ Queued" in m for m in bot.app.bot.sent)
        await asyncio.wait([r.task for r in list(bot.running.values())])
        assert bot.agent.peak == 2 and not bot.running
        for n, t in [(1, "one"), (2, "two"), (3, "three")]:
            assert f"#{n} · done {t}" in bot.app.bot.sent

    asyncio.run(go())


def test_answers_go_to_the_right_task():
    async def go():
        bot = make_bot(max_parallel=3)
        await bot.on_text(update("ask-A")[0], None)
        await asyncio.sleep(0.05)
        # One question open: a plain message answers it.
        await bot.on_text(update("a")[0], None)
        await asyncio.sleep(0.05)
        assert "#1 · ask-A got a" in bot.app.bot.sent
        # Two questions open: a plain message is refused, swipe-replies route by message.
        await bot.on_text(update("ask-B")[0], None)
        await bot.on_text(update("ask-C")[0], None)
        await asyncio.sleep(0.05)
        u, replies = update("b")
        await bot.on_text(u, None)
        assert replies and "each waiting for an answer" in replies[0]
        rB = next(r for r in bot.running.values() if r.title == "ask-B")
        rC = next(r for r in bot.running.values() if r.title == "ask-C")
        await bot.on_text(update("b", reply_to=rC.broker.question_message_id)[0], None)
        await bot.on_text(update("a", reply_to=rB.broker.question_message_id)[0], None)
        await asyncio.sleep(0.05)
        assert f"#{rC.no} · ask-C got b" in bot.app.bot.sent and f"#{rB.no} · ask-B got a" in bot.app.bot.sent

    asyncio.run(go())


def test_stop_one_task():
    async def go():
        bot = make_bot(max_parallel=3)
        await bot.on_text(update("one")[0], None)
        await bot.on_text(update("two")[0], None)
        u, replies = update("/stop")
        await bot.cmd_stop(u, SimpleNamespace(args=[]))
        assert replies and "Which one?" in replies[0]
        await bot.cmd_stop(update("/stop 1")[0], SimpleNamespace(args=["1"]))
        await asyncio.sleep(0.5)
        assert "#1 · Stopped." in bot.app.bot.sent and "#2 · done two" in bot.app.bot.sent

    asyncio.run(go())
