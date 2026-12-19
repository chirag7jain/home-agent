"""secure_fill: values reach the page but never anything the model reads."""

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
from home_agent.secure_fill import SecureFiller
from home_agent.vault import MemoryStore, Vault

CHROME = os.environ.get("HOME_AGENT_TEST_CHROME") or shutil.which("google-chrome") or shutil.which("chromium")
pytestmark = pytest.mark.skipif(not CHROME, reason="no Chrome available")

USER, PASSWORD = "chirag@example.com", "S3cret-Passw0rd!"
CARD, CVC = "4111111111111111", "737"

LOGIN = """<!doctype html><title>Sign in</title><body><h1>Sign in</h1>
<form onsubmit="event.preventDefault(); document.getElementById('out').innerText='Welcome ' + this.email.value">
 <label for="e">Email</label><input id="e" name="email" type="email" autocomplete="username">
 <label for="p">Password</label><input id="p" name="pw" type="password" autocomplete="current-password">
 <button type="button" id="show" onclick="document.getElementById('p').type='text'">Show password</button>
 <button type="submit">Sign in</button>
</form><p id="out"></p></body>"""

CARD_FRAME = """<!doctype html><body>
<input name="cardnumber" autocomplete="cc-number" placeholder="Card number">
<input name="exp-date" autocomplete="cc-exp" placeholder="MM / YY">
<input name="cvc" autocomplete="cc-csc" placeholder="CVC">
<input name="postal" autocomplete="postal-code" placeholder="ZIP">
</body>"""

CHECKOUT = """<!doctype html><title>Checkout</title><body><h1>Payment</h1>
<iframe id="pay" src="{frame}" width="400" height="200"></iframe>
<form><label for="n">Full name</label><input id="n" name="fullname" autocomplete="name">
<label for="a1">Address</label><input id="a1" name="address1" autocomplete="address-line1">
<label for="c">City</label><input id="c" name="city" autocomplete="address-level2">
<label for="s">State</label><select id="s" name="state" autocomplete="address-level1">
  <option value="">--</option><option value="CA">California</option><option value="NY">New York</option></select>
<label for="z">ZIP</label><input id="z" name="zip" autocomplete="postal-code">
</form><p>Order total: $45.99</p></body>"""


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    port = httpd.server_address[1]
    (root / "login.html").write_text(LOGIN)
    (root / "card.html").write_text(CARD_FRAME)
    # The card form is served from another origin (localhost vs 127.0.0.1), like a payment provider's iframe.
    (root / "checkout.html").write_text(CHECKOUT.format(frame=f"http://localhost:{port}/card.html"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


class FakeBroker:
    def __init__(self, answers):
        self.answers = list(answers)
        self.asked, self.approvals = [], []

    async def ask(self, question, options=None, image_png=None, secret=False):
        self.asked.append((question, secret))
        return self.answers.pop(0)

    async def approve(self, title, detail, png):
        self.approvals.append((title, detail))
        return True


def settings(tmp_path):
    s = Settings(anthropic_api_key="x", telegram_bot_token="x", telegram_user_id=1,
                 browser_profile_dir=tmp_path / "profile", browser_mode="launch", browser_channel=None, browser_executable=CHROME,
                 headless=True, allow_local_urls=True)
    s.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    return s


async def model_view(b, n=[0]):
    """Everything the model could read through the toolset."""
    out = []
    for name, inp in [("read_page", {}), ("read_page", {"filter": "all"}), ("get_page_text", {}),
                      ("find", {"query": "email password card number"})]:
        n[0] += 1
        res = await b.tool_result(BetaToolUseBlock(id=f"t{n[0]}", type="tool_use", name=name, input=inp,
                                                   toolset_name="browser"))
        out += [c.get("text", "") for c in res["content"] if isinstance(c, dict)]
    return "\n".join(out)


def assert_hidden(text, *values):
    for v in values:
        assert v not in text, f"leaked {v!r}"


def test_login_via_telegram_then_vault(tmp_path, site):
    async def go():
        b = HomeBrowser(settings(tmp_path))
        await b.start()
        vault = Vault(MemoryStore())
        try:
            await b.active_page().goto(f"{site}/login.html")
            broker = FakeBroker([USER, PASSWORD, "yes"])
            msg = await SecureFiller(b, vault, broker, allow_local=True).fill("login", "Sign in to test")
            assert_hidden(msg, USER, PASSWORD)
            assert "Submitted" in msg
            assert [s for _, s in broker.asked] == [True, True, False]  # user & password asked as secrets
            page = b.active_page()
            assert await page.input_value("#p") == PASSWORD
            # The page echoes the username, and a "show password" toggle exposes the password as text.
            await page.click("#show")
            assert await page.get_attribute("#p", "type") == "text"
            view = await model_view(b)
            assert_hidden(view, USER, PASSWORD)
            assert "[hidden]" in view and "(filled, hidden)" in view
            assert await page.get_attribute("#p", "type") == "password"  # re-masked before the model looked
            # Saved to the vault on "yes"; the next sign-in uses it after an approval, with no questions.
            assert vault.login_for("127.0.0.1")
            await page.goto(f"{site}/login.html")
            broker2 = FakeBroker([])
            msg = await SecureFiller(b, vault, broker2, allow_local=True).fill("login", "Sign in again")
            assert broker2.approvals and not broker2.asked
            assert await page.input_value("#p") == PASSWORD
            assert_hidden(msg + await model_view(b), USER, PASSWORD)
        finally:
            await b.close()

    asyncio.run(go())


def test_card_in_cross_origin_iframe_and_address(tmp_path, site):
    async def go():
        b = HomeBrowser(settings(tmp_path))
        await b.start()
        vault = Vault(MemoryStore())
        vault.add_card("Chirag Jain", CARD, 12, 28, "94107")
        vault.add_address("home", {"name": "Chirag Jain", "address-line1": "1 Test Street", "city": "San Francisco",
                                   "state": "CA", "postal-code": "94107", "country": "US"})
        try:
            await b.active_page().goto(f"{site}/checkout.html")
            await asyncio.sleep(0.5)
            broker = FakeBroker([CVC])
            msg = await SecureFiller(b, vault, broker, allow_local=True).fill("card", "Pay for order")
            assert_hidden(msg, CARD, CVC)
            assert broker.approvals and "••1111" in broker.approvals[0][1] and "localhost" in broker.approvals[0][1]
            frame = next(f for f in b.active_page().frames if "card.html" in f.url)
            assert await frame.input_value("[name=cardnumber]") == CARD
            assert await frame.input_value("[name=exp-date]") == "12/28"
            assert await frame.input_value("[name=cvc]") == CVC
            masked = await frame.evaluate(
                "getComputedStyle(document.querySelector('[name=cardnumber]')).webkitTextSecurity")
            assert masked == "disc"

            msg = await SecureFiller(b, vault, FakeBroker([]), allow_local=True).fill("address", "Billing address")
            page = b.active_page()
            assert await page.input_value("#a1") == "1 Test Street"
            assert await page.input_value("#s") == "CA"
            view = await model_view(b)
            assert_hidden(view + msg, CARD, "4111 1111", CVC, "1 Test Street")

            # The model can't type into a filled field.
            await page.click("#a1")
            res = await b.tool_result(BetaToolUseBlock(id="x1", type="tool_use", name="type", input={"text": "abc"},
                                                       toolset_name="browser"))
            assert res.get("is_error")
        finally:
            await b.close()

    asyncio.run(go())


def test_no_card_means_no_telegram_card_entry(tmp_path, site):
    async def go():
        b = HomeBrowser(settings(tmp_path))
        await b.start()
        try:
            await b.active_page().goto(f"{site}/checkout.html")
            await asyncio.sleep(0.5)
            broker = FakeBroker([])
            msg = await SecureFiller(b, Vault(MemoryStore()), broker, allow_local=True).fill("card", "Pay")
            assert "vault add-card" in msg and not broker.asked
        finally:
            await b.close()

    asyncio.run(go())


def test_vault_roundtrip():
    v = Vault(MemoryStore())
    e = v.add_login("https://www.Amazon.com/ap/signin", "chirag@example.com", "pw")
    assert e.domain == "amazon.com" and v.login_for("www.amazon.com") and not v.login_for("amazon.com.evil.io")
    c = v.add_card("C J", "4111 1111 1111 1111", 3, 2029)
    assert c.label == "Visa ••1111 exp 03/29" and v.get(c.key)["cc-number"] == CARD
    assert all(CARD not in x.label for x in v.entries())
    assert v.remove(c.key) and not v.entries("card")
