"""Capturing logins/cards a person types in the agent's Chrome, and offering to save them."""

import asyncio
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from home_agent.browser import HomeBrowser
from home_agent.capture import CaptureManager
from home_agent.secure_fill import SecureFiller
from home_agent.vault import MemoryStore, Vault

from .test_secure_fill import CHROME, LOGIN, FakeBroker, assert_hidden, model_view, settings

pytestmark = pytest.mark.skipif(not CHROME, reason="no Chrome available")

TWO_STEP_1 = """<!doctype html><title>Step 1</title><form action="step2.html">
<label for="u">Email</label><input id="u" name="email" type="email"><button type="submit">Next</button></form>"""
TWO_STEP_2 = """<!doctype html><title>Step 2</title><form onsubmit="event.preventDefault()">
<label for="p">Password</label><input id="p" type="password"><button type="submit">Sign in</button></form>"""
CARD_FRAME = """<!doctype html><body>
<input name="cardnumber" autocomplete="cc-number"><input name="exp" autocomplete="cc-exp">
<input name="cvc" autocomplete="cc-csc"><input name="zip" autocomplete="postal-code"></body>"""
SHOP = """<!doctype html><title>Shop</title><body><iframe id="pay" src="{frame}" width="400" height="150"></iframe>
<button type="button" onclick="document.body.dataset.done=1">Place order</button></body>"""


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("capsite")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    port = httpd.server_address[1]
    for name, body in {"login.html": LOGIN, "step1.html": TWO_STEP_1, "step2.html": TWO_STEP_2,
                       "card.html": CARD_FRAME, "shop.html": SHOP.format(frame=f"http://localhost:{port}/card.html")}.items():
        (root / name).write_text(body)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


def setup(tmp_path, mode="ask"):
    b = HomeBrowser(settings(tmp_path))
    vault = Vault(MemoryStore())
    cap = CaptureManager(vault, mode, tmp_path / "never.json", b.secrets, allow_local=True)
    sent = []

    async def notify(cid, text):
        sent.append((cid, text))

    cap.notify = notify
    b.capture = cap
    return b, vault, cap, sent


async def settle():
    await asyncio.sleep(0.6)


def test_login_typed_by_person_is_offered_then_saved(tmp_path, site):
    async def go():
        b, vault, cap, sent = setup(tmp_path)
        await b.start()
        try:
            page = b.active_page()
            await page.goto(f"{site}/login.html")
            await page.fill("#e", "chirag@example.com")
            await page.fill("#p", "Typed-Pa55!")
            await page.click("button[type=submit]")
            await settle()
            assert len(sent) == 1 and "ch…@example.com on 127.0.0.1" in sent[0][1]
            assert "Typed-Pa55" not in sent[0][1]
            assert not vault.entries()  # nothing saved until he says so
            assert cap.answer(sent[0][0], "save").startswith("Saved")
            assert vault.get(vault.login_for("127.0.0.1").key) == {"username": "chirag@example.com",
                                                                   "password": "Typed-Pa55!"}
            # Same login again: no prompt. The model never sees it.
            await page.click("button[type=submit]")
            await settle()
            assert len(sent) == 1
            assert_hidden(await model_view(b), "Typed-Pa55!", "chirag@example.com")
        finally:
            await b.close()

    asyncio.run(go())


def test_two_step_signin_and_never(tmp_path, site):
    async def go():
        b, vault, cap, sent = setup(tmp_path)
        await b.start()
        try:
            page = b.active_page()
            await page.goto(f"{site}/step1.html")
            await page.fill("#u", "chirag@example.com")
            await page.click("button[type=submit]")
            await page.wait_for_url("**/step2.html*")
            await page.fill("#p", "Step-Pa55!")
            await page.click("button[type=submit]")
            await settle()
            assert len(sent) == 1 and "ch…@example.com" in sent[0][1]
            assert cap.answer(sent[0][0], "never").startswith("Won't")
            await page.fill("#p", "Other-Pa55!")
            await page.click("button[type=submit]")
            await settle()
            assert len(sent) == 1 and not vault.entries()
        finally:
            await b.close()

    asyncio.run(go())


def test_card_in_payment_iframe_without_cvc(tmp_path, site):
    async def go():
        b, vault, cap, sent = setup(tmp_path, mode="auto")
        await b.start()
        try:
            page = b.active_page()
            await page.goto(f"{site}/shop.html")
            await asyncio.sleep(0.5)
            frame = next(f for f in page.frames if "card.html" in f.url)
            for sel, val in [("[name=cardnumber]", "4242 4242 4242 4242"), ("[name=exp]", "11 / 29"),
                             ("[name=cvc]", "123"), ("[name=zip]", "94107")]:
                await frame.fill(sel, val)
                await frame.press(sel, "Tab")
            await page.click("text=Place order")
            await settle()
            assert sent and "Saved Visa ••4242 exp 11/29" in sent[0][1]
            card = vault.get(vault.entries("card")[0].key)
            assert card["cc-number"] == "4242424242424242" and card["postal-code"] == "94107"
            assert "123" not in str(card)  # CVC never captured
            assert b.secrets.redact("ship to 94107") == "ship to 94107"  # a ZIP isn't hidden from page text
            assert "4242" not in b.secrets.redact("card 4242 4242 4242 4242")
        finally:
            await b.close()

    asyncio.run(go())


def test_agent_filled_values_are_not_captured(tmp_path, site):
    async def go():
        b, vault, cap, sent = setup(tmp_path)
        vault.add_login("127.0.0.1", "chirag@example.com", "Vault-Pa55!")
        await b.start()
        try:
            await b.active_page().goto(f"{site}/login.html")
            await SecureFiller(b, vault, FakeBroker([]), allow_local=True).fill("login", "test")
            await settle()
            assert sent == []
        finally:
            await b.close()

    asyncio.run(go())


def test_capture_works_in_attach_mode_across_restarts(tmp_path, site):
    import subprocess

    profile = str(tmp_path / "profile")

    async def go():
        for attempt, pw in enumerate(["First-Pa55!", "Second-Pa55!"]):
            b, vault, cap, sent = setup(tmp_path)
            b.settings.browser_mode, b.settings.chrome_path = "attach", CHROME
            b.settings.chrome_args = ["--headless=new"]
            await b.start()
            try:
                page = await b._ctx.new_page()
                await page.goto(f"{site}/login.html")
                await page.fill("#e", "chirag@example.com")
                await page.fill("#p", pw)
                await page.click("button[type=submit]")
                await settle()
                assert len(sent) == 1, f"run {attempt}: {sent}"
            finally:
                await b.close()

    try:
        asyncio.run(go())
    finally:
        subprocess.run(["pkill", "-f", f"user-data-dir={profile}"])
