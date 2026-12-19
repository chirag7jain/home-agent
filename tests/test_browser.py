"""Drives the real browser toolset (through the SDK's own dispatch) against a local checkout page.

Needs Chrome or Chromium. Set HOME_AGENT_TEST_CHROME to its path if it isn't /usr/bin/google-chrome.
"""

import asyncio
import os
import shutil
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from anthropic.types.beta import BetaToolUseBlock

from home_agent.browser import HomeBrowser
from home_agent.config import Settings

CHROME = os.environ.get("HOME_AGENT_TEST_CHROME") or shutil.which("google-chrome") or shutil.which("chromium")
pytestmark = pytest.mark.skipif(not CHROME, reason="no Chrome available")

PAGE = """<!doctype html><html><head><title>Test Shop</title></head><body>
<main>
 <h1>Checkout</h1>
 <form id="search" role="search" onsubmit="event.preventDefault(); document.getElementById('log').innerText='searched'">
   <input type="search" name="q" aria-label="Search products"><button type="submit">Search</button>
 </form>
 <form id="checkout" onsubmit="event.preventDefault(); document.getElementById('log').innerText='ORDER PLACED'">
   <label for="name">Full name</label><input id="name" name="name">
   <label for="cc">Card number</label><input id="cc" name="cardnumber" autocomplete="cc-number">
   <select name="ship" aria-label="Shipping"><option value="std">Standard</option><option value="fast">Next day</option></select>
   <p>Order total: $45.99</p>
   <button type="submit">Place your order</button>
 </form>
 <p id="log"></p>
</main></body></html>"""


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    (root / "index.html").write_text(PAGE)
    (root / "captcha.html").write_text(CAPTCHA_PAGE)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
    httpd.shutdown()


def settings(tmp_path, **kw):
    s = Settings(anthropic_api_key="x", telegram_bot_token="x", telegram_user_id=1,
                 browser_profile_dir=tmp_path / "profile", browser_mode="launch", browser_channel=None, browser_executable=CHROME,
                 headless=True, allow_local_urls=True, **kw)
    s.browser_profile_dir.mkdir(parents=True)
    return s


class Calls:
    def __init__(self, browser):
        self.b, self.n = browser, 0

    async def __call__(self, name, **input):
        self.n += 1
        block = BetaToolUseBlock(id=f"toolu_{self.n}", type="tool_use", name=name, input=input, toolset_name="browser")
        res = await self.b.tool_result(block)
        content = res["content"]
        text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text") \
            if isinstance(content, list) else str(content)
        return bool(res.get("is_error")), text


def test_checkout_flow(tmp_path, server):
    approvals = []

    async def approve(title, detail, png):
        approvals.append((title, detail, png is not None))
        return approvals_answer[0]

    approvals_answer = [False]

    async def go():
        b = HomeBrowser(settings(tmp_path), approve)
        await b.start()
        call = Calls(b)
        try:
            err, out = await call("navigate", url=server)
            assert not err and "Test Shop" in out

            err, tree = await call("read_page", filter="interactive")
            assert not err and "Place your order" in tree and "[ref_" in tree
            ref = lambda label: next(l for l in tree.splitlines() if label in l).split("[")[1].split("]")[0]

            # A search submit is not gated.
            await call("left_click", target={"type": "ref", "ref": ref("Search products")})
            await call("type", text="coffee")
            err, _ = await call("key", text="Return")
            assert not err and not approvals

            # Card number field: refused, whatever the text.
            await call("left_click", target={"type": "ref", "ref": ref("Card number")})
            err, out = await call("type", text="hello")
            assert err and "Refused" in out
            err, out = await call("form_input", target={"type": "ref", "ref": ref("Card number")}, value="4111111111111111")
            assert err and "Refused" in out

            err, _ = await call("form_input", target={"type": "ref", "ref": ref("Full name")}, value="Chirag Jain")
            assert not err
            err, _ = await call("form_input", target={"type": "ref", "ref": ref("Shipping")}, value="Next day")
            assert not err

            # Place order: gated; declined first, then approved.
            err, out = await call("left_click", target={"type": "ref", "ref": ref("Place your order")})
            assert err and "declined" in out
            assert approvals[-1][0] == "Click" and "$45.99" in approvals[-1][1] and approvals[-1][2]
            err, text = await call("get_page_text")
            assert "ORDER PLACED" not in text

            approvals_answer[0] = True
            err, _ = await call("left_click", target={"type": "ref", "ref": ref("Place your order")})
            assert not err
            err, text = await call("get_page_text")
            assert "ORDER PLACED" in text

            err, found = await call("find", query="place order button")
            assert not err and "Place your order" in found

            err, _ = await call("screenshot")
            assert not err
        finally:
            await b.close()

    asyncio.run(go())


def test_url_policy_and_spend_limit(tmp_path, server):
    async def go():
        s = settings(tmp_path, hard_max_purchase=20.0)
        s.allow_local_urls = True
        b = HomeBrowser(s, lambda *a: asyncio.sleep(0, result=True))
        await b.start()
        call = Calls(b)
        try:
            err, out = await call("navigate", url="file:///etc/passwd")
            assert err and "Blocked" in out
            err, out = await call("navigate", url="javascript:alert(1)")
            assert err
            await call("navigate", url=server)
            err, tree = await call("find", query="Place your order")
            r = tree.split("[")[1].split("]")[0]
            err, out = await call("left_click", target={"type": "ref", "ref": r})
            assert err and "hard limit" in out
        finally:
            await b.close()

    asyncio.run(go())


CAPTCHA_PAGE = """<!doctype html><title>Verify</title><body><h1>Verify you are human</h1>
<iframe src="https://www.google.com/recaptcha/api2/anchor?k=x" width="300" height="80" style="border:1px solid"></iframe>
<form><label for="code">Verification code</label><input id="code" name="otp" autocomplete="one-time-code">
<button type="submit">Verify</button></form></body>"""


def test_captcha_and_otp(tmp_path, server):
    captcha_url = server.replace("index.html", "captcha.html")

    async def go():
        b = HomeBrowser(settings(tmp_path), lambda *a: asyncio.sleep(0, result=True))
        await b.start()
        call = Calls(b)
        try:
            await call("navigate", url=captcha_url)
            err, text = await call("get_page_text")
            assert "human_handoff" in text
            assert await b.captcha_present()
            # Clicking the CAPTCHA frame is refused.
            err, out = await call("left_click", target={"type": "coordinate", "x": 60, "y": 120})
            assert err and "CAPTCHA" in out
            # The model can't type into the code field itself...
            err, tree = await call("find", query="verification code")
            r = tree.split("[")[1].split("]")[0]
            await call("left_click", target={"type": "ref", "ref": r})
            err, out = await call("type", text="123456")
            assert err and "Refused" in out
            # ...but the user's code goes in through type_secret, on the same host only.
            assert (await b.type_secret("127.0.0.1", "654321")).startswith("Code entered")
            assert await b.active_page().input_value("#code") == "654321"
            assert (await b.type_secret("evil.example", "111111")).startswith("Not entered")
        finally:
            await b.close()

    asyncio.run(go())


def test_attach_to_normally_started_chrome(tmp_path, server):
    """attach mode: Chrome is started as a normal app, the agent attaches, and Chrome outlives the agent."""
    import socket
    import subprocess
    import urllib.request

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    s = settings(tmp_path)
    s.browser_mode, s.chrome_path, s.cdp_port, s.chrome_args = "attach", CHROME, port, ["--headless=new"]

    async def go():
        b = HomeBrowser(s, lambda *a: asyncio.sleep(0, result=True))
        await b.start()
        call = Calls(b)
        try:
            err, out = await call("navigate", url=server)
            assert not err and "Test Shop" in out
            err, tree = await call("find", query="Place your order")
            assert not err and "ref_" in tree
            err, _ = await call("screenshot")
            assert not err
            automated = await b.active_page().evaluate("navigator.webdriver")
            assert automated is False  # a normal Chrome, not one started in automation mode
        finally:
            await b.close()
        # Chrome is still running after the agent disconnects; a new agent attaches to the same one.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            assert r.status == 200
        b2 = HomeBrowser(s, None)
        await b2.start()
        urls = [p.url for p in b2._ctx.pages]  # the earlier tab is still open in the shared Chrome
        await b2.close()
        assert any("index.html" in u for u in urls)

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-f", f"remote-debugging-port={port}"])
