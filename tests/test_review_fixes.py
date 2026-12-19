"""Fixes from the code review."""

import asyncio
import os
import sys

import pytest
from anthropic.types.beta import BetaToolUseBlock

from home_agent import config
from home_agent.agent import Agent, HistoryStore
from home_agent.browser import BrowserHost, HomeBrowser
from home_agent.reminders import ReminderStore
from home_agent.supervisor import write_test_runner

from .test_secure_fill import CHROME, settings


def test_dotenv_secrets_stay_out_of_the_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME_DIR", tmp_path)
    for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-file-key\nTELEGRAM_BOT_TOKEN=1:tok\nTELEGRAM_USER_ID=7\n")
    s = config.load_settings()
    assert s.anthropic_api_key == "sk-file-key" and s.telegram_user_id == 7
    assert "ANTHROPIC_API_KEY" not in os.environ and "TELEGRAM_BOT_TOKEN" not in os.environ
    monkeypatch.setenv("MY_API_KEY", "x")
    monkeypatch.setenv("SOME_TOKEN", "y")
    env = config.clean_env()
    assert "MY_API_KEY" not in env and "SOME_TOKEN" not in env and "PATH" in env


def test_history_survives_restart(tmp_path):
    h = HistoryStore(tmp_path / "db", keep=4)
    h.add(1, "tickets for Dune?", "7pm or 9pm")
    h.add(2, "other chat", "ok")
    again = HistoryStore(tmp_path / "db", keep=4)  # "restart"
    assert again.load(1) == [{"role": "user", "content": "tickets for Dune?"},
                             {"role": "assistant", "content": "7pm or 9pm"}]
    for i in range(5):
        again.add(1, f"q{i}", f"a{i}")
    assert [m["content"] for m in again.load(1)] == ["q3", "a3", "q4", "a4"]
    again.clear(1)
    assert again.load(1) == [] and len(again.load(2)) == 2


def test_lane_is_released_when_a_task_dies_early(tmp_path):
    s = settings(tmp_path)
    s.memory_dir, s.db_path = tmp_path / "mem", tmp_path / "db"
    host = BrowserHost(s)
    agent = Agent(s, host, None, ReminderStore(s.db_path, s.timezone))

    async def boom(text):
        raise RuntimeError("selection failed")

    agent.observer.select = boom
    broker = type("B", (), {"approve": None, "transport": None})()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.run(1, "hi", broker, None))
    assert host.lanes == []  # nothing left holding Chrome open


def test_fixer_test_runner_has_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-leak")
    runner = tmp_path / "run-tests"
    write_test_runner(runner, sys.executable, sandbox=False)
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "test_env.py").write_text(
        "import os\ndef test_env():\n    assert 'ANTHROPIC_API_KEY' not in os.environ\n"
        "    assert os.environ['HOME_AGENT_DIR'].endswith('home-agent')\n")
    import subprocess

    r = subprocess.run([str(runner), str(tmp_path / "t")], capture_output=True, text=True, cwd=tmp_path / "t")
    assert r.returncode == 0, r.stdout + r.stderr


SHOP = """<!doctype html><title>Checkout</title><body><h1>Review</h1><p>Order total: $45.99</p>
<a href="#" id="details">Product details</a>
<button type="button" id="go" aria-label="" onclick="document.body.dataset.bought=1">➜</button></body>"""


@pytest.mark.skipif(not CHROME, reason="no Chrome available")
def test_unlabelled_button_on_checkout_page_gets_second_check(tmp_path):
    asked, approvals = [], []

    async def check(png, label):
        asked.append(label)
        return label != "Product details"  # the fake model: the arrow button commits, the link doesn't

    async def approve(title, detail, png):
        approvals.append(title)
        return False

    async def go():
        b = HomeBrowser(settings(tmp_path), approve)
        b.host.click_check = check
        await b.start()
        try:
            page = b.active_page()
            await page.set_content(SHOP)
            await page.evaluate("document.querySelectorAll('a,button').forEach((e,i)=>e.dataset.haRef='ref_'+(i+1))")

            async def click(ref):
                return await b.tool_result(BetaToolUseBlock(id=ref, type="tool_use", name="left_click",
                                                            input={"target": {"type": "ref", "ref": ref}},
                                                            toolset_name="browser"))
            assert not (await click("ref_1")).get("is_error") and not approvals   # link: checked, judged safe
            res = await click("ref_2")                                             # arrow button: needs approval
            assert res.get("is_error") and approvals == ["Click"]
            assert await page.evaluate("document.body.dataset.bought") is None
            assert asked == ["Product details", "➜"]
        finally:
            await b.close()

    asyncio.run(go())
