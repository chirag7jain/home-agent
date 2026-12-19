"""Browser driver: the SDK's browser toolset, backed by Playwright driving your own Chrome profile.

Claude gets the standard `browser_toolset_20260801` members (navigate, read_page, find, left_click,
type, form_input, ...). Every click, Enter key and form value passes through checks in this file first:

* a click on anything that places an order, pays, books, submits or sends needs your approval on Telegram,
  with a screenshot of the page;
* typing a card number, or into a password / card / CVV field, is refused (you enter those yourself);
* an order total above `hard_max_purchase` is refused outright;
* navigation to non-http(s) schemes, local and private addresses, and blocked domains is refused.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from typing import Any
from urllib.parse import urlsplit

from anthropic.tools import ToolError
from anthropic.tools.browser import (
    BetaAsyncAbstractBrowserToolset20260801,
    BetaBrowserNavigateResult,
    BetaBrowserState,
    BetaNavigationRefused,
    BetaScreenshotResult,
    BetaToolsetCallContext,
    BetaURLContext,
)
from anthropic.types.beta import BetaBrowserStateTabEntryParam

from .approvals import ApproveFn
from .intent import base_domain
from .observer import record
from .secure_fill import _JS_MASK, SecretRegistry
from .audit import audit
from .guards import (
    contains_card_number,
    is_commit_click,
    is_commit_enter,
    largest_total,
    looks_sensitive_field,
    shown,
    url_allowed,
)

log = logging.getLogger("home_agent.browser")

_KNOWN_MEMBERS = (
    "navigate screenshot zoom left_click right_click middle_click double_click triple_click hover left_click_drag "
    "left_mouse_down left_mouse_up mouse_move scroll scroll_to type key hold_key form_input read_page find "
    "get_page_text wait file_upload read_console read_network javascript_exec new_tab list_tabs switch_tab close_tab"
).split()
HIGH_RISK_LABEL = re.compile(r"pay|buy|order|purchas|book|reserv|donat|transfer|subscri|delet|remov|tip|checkout|"
                             r"confirm|send|post|publish|cancel|refund|agree|accept|sign.?up|register|apply|trial",
                             re.IGNORECASE)
CHECKOUT_URL = re.compile(r"cart|checkout|payment|billing|purchase|order|booking|/pay\b|/buy\b", re.IGNORECASE)

DECLINED = "The user declined this action. Do not retry it unless the user asks you to."
SENSITIVE = (
    "Refused: that is a password, payment-card or one-time-code field, and you never type those. Use secure_fill "
    "(kind='login' or 'card') or request_otp: the system fills the values without showing them to you."
)

# ---- page-side JavaScript ------------------------------------------------------------------------

_JS_HELPERS = r"""
window.__ha = window.__ha || {n: 0};
const ha = window.__ha;
ha.visible = (el) => {
  const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
};
ha.inViewport = (el) => { const r = el.getBoundingClientRect();
  return r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth; };
ha.role = (el) => {
  const explicit = el.getAttribute('role'); if (explicit) return explicit;
  const t = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
  if (t === 'a' && el.hasAttribute('href')) return 'link';
  if (t === 'button' || (t === 'input' && ['submit','button','reset','image'].includes(type))) return 'button';
  if (t === 'input' && type === 'checkbox') return 'checkbox';
  if (t === 'input' && type === 'radio') return 'radio';
  if (t === 'input' && type === 'search') return 'searchbox';
  if (t === 'input' || t === 'textarea') return 'textbox';
  if (t === 'select') return 'combobox';
  if (t === 'option') return 'option';
  if (/^h[1-6]$/.test(t)) return 'heading';
  if (t === 'img') return 'img';
  if (t === 'nav') return 'navigation';
  if (t === 'main') return 'main';
  if (t === 'form') return 'form';
  if (t === 'dialog') return 'dialog';
  if (t === 'li') return 'listitem';
  if (t === 'table') return 'table';
  if (t === 'tr') return 'row';
  if (t === 'label') return 'label';
  return null;
};
ha.interactive = (el) => {
  const r = ha.role(el);
  return ['link','button','checkbox','radio','searchbox','textbox','combobox','option','menuitem','tab','switch',
          'slider','spinbutton'].includes(r) || el.isContentEditable || el.hasAttribute('onclick') ||
          (el.tabIndex >= 0 && el.tagName !== 'DIV' && el.tagName !== 'SPAN');
};
ha.name = (el) => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 100);
  const by = el.getAttribute('aria-labelledby');
  if (by) { const t = by.split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
            if (clean(t)) return clean(t); }
  for (const a of ['aria-label', 'alt', 'title']) if (clean(el.getAttribute(a))) return clean(el.getAttribute(a));
  if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return clean(l.innerText); }
  const t = el.tagName.toLowerCase();
  if (t === 'input' || t === 'textarea' || t === 'select') {
    const wrap = el.closest('label'); if (wrap) return clean(wrap.innerText);
    return clean(el.getAttribute('placeholder') || el.getAttribute('name'));
  }
  return clean(el.innerText || el.textContent);
};
ha.ref = (el) => { if (!el.dataset.haRef) el.dataset.haRef = 'ref_' + (++ha.n); return el.dataset.haRef; };
ha.describe = (el) => {
  if (!el) return null;
  const clickable = el.closest('button, a, input, [role=button], [role=link], [role=menuitem], label, select, textarea') || el;
  const form = clickable.closest('form');
  const g = (a) => clickable.getAttribute(a) || '';
  return {
    tag: clickable.tagName.toLowerCase(), type: g('type').toLowerCase(), role: ha.role(clickable) || '',
    text: (clickable.innerText || clickable.value || '').replace(/\s+/g, ' ').trim().slice(0, 120),
    aria: g('aria-label'), title: g('title'), value: clickable.tagName === 'INPUT' ? '' : '',
    name: g('name'), id: clickable.id || '', autocomplete: g('autocomplete'), placeholder: g('placeholder'),
    label: ha.name(clickable), inForm: !!form, secret: !!clickable.getAttribute('data-ha-secret'),
    frameSrc: clickable.tagName === 'IFRAME' ? (clickable.src || '') : '',
    formHint: form ? ((form.getAttribute('role') || '') + ' ' + (form.getAttribute('action') || '') + ' ' +
                      (form.getAttribute('name') || '') + ' ' + (form.id || '')) : '',
  };
};
"""

_JS_READ_PAGE = _JS_HELPERS + r"""
const [rootRef, maxDepth, filter] = args;
const root = rootRef ? document.querySelector(`[data-ha-ref="${rootRef}"]`) : document.body;
if (!root) return '__STALE__';
const out = [];
const walk = (el, depth, indent) => {
  if (depth > maxDepth || out.length > 4000) return;
  if (!(el instanceof Element)) return;
  const tag = el.tagName.toLowerCase();
  if (['script','style','noscript','template','svg','head'].includes(tag)) return;
  if (!ha.visible(el) && tag !== 'option') return;
  if (filter !== 'all' && !ha.inViewport(el) && el.children.length === 0) return;
  const role = ha.role(el); const inter = ha.interactive(el);
  let printed = false;
  if (filter === 'interactive' ? inter : (role || inter)) {
    let line = `${'  '.repeat(indent)}${role || tag} "${ha.name(el)}" [${ha.ref(el)}]`;
    const secret = el.getAttribute('data-ha-secret');
    if (tag === 'input' || tag === 'textarea') {
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      line += ` type=${type}`;
      if (type === 'checkbox' || type === 'radio') line += el.checked ? ' checked' : '';
      else if (secret && el.value) line += ' value="(filled, hidden)"';
      else if (type !== 'password' && el.value) line += ` value="${el.value.slice(0, 60)}"`;
    }
    if (tag === 'select') line += secret ? ' value="(filled, hidden)"' : ` value="${el.options[el.selectedIndex]?.text || ''}"`;
    if (tag === 'a' && el.getAttribute('href')) line += ` href="${el.getAttribute('href').slice(0, 120)}"`;
    if (el.disabled) line += ' disabled';
    out.push(line); printed = true;
  } else if (filter !== 'interactive' && el.children.length === 0) {
    const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
    if (t) out.push(`${'  '.repeat(indent)}text "${t.slice(0, 200)}"`);
  }
  if (tag === 'select' || tag === 'button' || (role === 'link' && el.children.length <= 1)) return;
  for (const c of el.children) walk(c, depth + 1, printed ? indent + 1 : indent);
  if (el.shadowRoot) for (const c of el.shadowRoot.children) walk(c, depth + 1, indent + 1);
};
walk(root, 0, 0);
return `${document.title} — ${location.href}\n` + out.join('\n');
"""

_JS_FIND_CANDIDATES = _JS_HELPERS + r"""
const res = [];
for (const el of document.querySelectorAll('*')) {
  if (res.length > 1500) break;
  if (!ha.interactive(el) || !ha.visible(el)) continue;
  res.push({ref: ha.ref(el), role: ha.role(el) || el.tagName.toLowerCase(), name: ha.name(el),
            extra: [el.getAttribute('placeholder'), el.getAttribute('name'), el.id, el.getAttribute('type')].join(' ')});
}
return res;
"""

_JS_DESCRIBE_REF = _JS_HELPERS + "const el = document.querySelector(`[data-ha-ref=\"${args[0]}\"]`); return ha.describe(el);"
_JS_DESCRIBE_POINT = _JS_HELPERS + "return ha.describe(document.elementFromPoint(args[0], args[1]));"
_JS_DESCRIBE_FOCUS = _JS_HELPERS + "const a = document.activeElement; return (a && a !== document.body) ? ha.describe(a) : null;"


_JS_CAPTCHA = r"""
const srcs = [...document.querySelectorAll('iframe')].map(f => f.src || '').join(' ');
const text = (document.body?.innerText || '').slice(0, 20000);
return /recaptcha|hcaptcha|challenges\.cloudflare|turnstile|arkoselabs|funcaptcha|geo\.captcha-delivery|perimeterx|px-captcha/i.test(srcs)
  || !!document.querySelector('.g-recaptcha, .h-captcha, .cf-turnstile, #px-captcha, [data-sitekey]')
  || /verify (that )?you('| a)re (a )?human|i'?m not a robot|press (and|&) hold|enter the characters you see|solve this puzzle/i.test(text);
"""

CAPTCHA_FRAME = re.compile(r"recaptcha|hcaptcha|challenges\.cloudflare|turnstile|arkoselabs|funcaptcha|captcha", re.I)
CAPTCHA_NOTE = ("A CAPTCHA / human check is showing on this page. Don't try to solve it: call human_handoff so "
                "Chrome's owner can complete it, then continue.")


def _wrap(js: str) -> str:
    return f"(args) => {{ {js} }}"


_KEYS = {
    "return": "Enter", "enter": "Enter", "tab": "Tab", "escape": "Escape", "esc": "Escape", "backspace": "Backspace",
    "delete": "Delete", "space": " ", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
    "pageup": "PageUp", "pagedown": "PageDown", "home": "Home", "end": "End", "ctrl": "Control", "control": "Control",
    "alt": "Alt", "option": "Alt", "shift": "Shift", "cmd": "Meta", "command": "Meta", "super": "Meta", "meta": "Meta",
}


def _pw_key(chord: str) -> str:
    return "+".join(_KEYS.get(p.lower(), p) for p in chord.split("+"))


def _devtools_info(port: int) -> dict | None:
    """What answers DevTools on this local port, if anything."""
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as r:
            return json.loads(r.read().decode() or "{}")
    except Exception:
        return None


async def _quiet(awaitable) -> None:
    try:
        await awaitable
    except Exception:
        pass


def _profile_chromes(profile: str) -> list[tuple[int, int | None]]:
    """Main Chrome processes started with this --user-data-dir: [(pid, devtools port or None)]."""
    import subprocess

    try:
        out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    flag = re.compile(rf"--user-data-dir={re.escape(profile)}(\s|$)")
    found = []
    for line in out.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if not pid_s.isdigit() or not flag.search(cmd) or "--type=" in cmd:  # --type= marks helper processes
            continue
        m = re.search(r"--remote-debugging-port=(\d+)", cmd)
        found.append((int(pid_s), int(m.group(1)) if m else None))
    return found


def _clear_stale_locks(profile: str) -> list[str]:
    """After a crash or force-quit, Chrome leaves Singleton* files in the profile that make the next Chrome think
    the profile is in use and exit at once. Remove them, but only when the process they name is gone (or isn't a
    Chrome on this profile). Returns the names removed."""
    from pathlib import Path

    folder = Path(profile)
    lock = folder / "SingletonLock"
    if not (lock.is_symlink() or lock.exists()):
        return []
    try:
        owner = int(os.readlink(lock).rsplit("-", 1)[-1])  # the link target is "<hostname>-<pid>"
    except (OSError, ValueError):
        owner = None
    if owner is not None and owner in [pid for pid, _ in _profile_chromes(profile)]:
        return []  # a live agent Chrome really owns the profile
    removed = []
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        f = folder / name
        try:
            if f.is_symlink() or f.exists():
                f.unlink()
                removed.append(name)
        except OSError:
            pass
    return removed


def _stop_process(pid: int, timeout: float = 10) -> None:
    import signal
    import time as _time

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        _time.sleep(0.25)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class BrowserHost:
    """The one Chrome shared by all tasks: connection, request guard, capture hook, secrets registry.

    Each task drives its own tabs through a HomeBrowser "lane" (host.new_lane()), so tasks can run in parallel
    without stepping on each other. Pop-ups (checkout, sign-in windows) join the lane whose tab opened them.
    """

    def __init__(self, settings):
        self.settings = settings
        self._pw = None
        self._browser = None
        self._ctx = None
        self.secrets = SecretRegistry()
        self.capture = None  # CaptureManager: offers to save logins/cards you type yourself
        self.click_check = None  # async (png, label) -> bool: "would this click pay / order / submit?"
        self.lanes: list["HomeBrowser"] = []
        self._start_lock = asyncio.Lock()
        self.last_used = 0.0
        self._idle_task: asyncio.Task | None = None
        self._idle_check_s = 60.0

    @property
    def ctx(self):
        return self._ctx

    def new_lane(self, approve: ApproveFn | None = None) -> "HomeBrowser":
        return HomeBrowser(self, approve)

    # ---- lifecycle -------------------------------------------------------------------------------
    async def start(self) -> None:
        async with self._start_lock:
            if self._ctx is not None and self._browser is not None and not self._browser.is_connected():
                self._on_disconnect()
            if self._ctx is not None:
                return
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            if self.settings.browser_mode == "attach":
                await self._attach()
            else:
                await self._launch()
            await self._ctx.route("**/*", self._guard)
            if self.capture is not None:
                await self._install_capture()
            self._ctx.on("page", self._on_page)
            for page in self._ctx.pages:
                page.on("framenavigated", lambda *_: self.touch())
            self.touch()
            if self.settings.chrome_idle_close_min > 0 and self._idle_task is None:
                self._idle_task = asyncio.create_task(self._close_when_idle())

    def touch(self) -> None:
        import time as _time

        self.last_used = _time.time()

    async def _close_when_idle(self) -> None:
        """Quit Chrome once no task has used it for chrome_idle_close_min minutes; it reopens when needed."""
        import time as _time

        try:
            while self._ctx is not None:
                await asyncio.sleep(self._idle_check_s)
                idle = _time.time() - self.last_used
                if not self.lanes and idle >= self.settings.chrome_idle_close_min * 60:
                    log.info("Chrome idle for %.0f min; closing it until it's needed again", idle / 60)
                    await self.shutdown_chrome()
                    return
        finally:
            self._idle_task = None

    async def shutdown_chrome(self) -> None:
        """Quit the agent's Chrome (attach mode) or close the launched browser, and drop the connection."""
        async with self._start_lock:
            if self._ctx is None:
                return
            ctx, browser = self._ctx, self._browser
            self._ctx = None
            self._browser = None
            for lane in self.lanes:
                lane._tabs.clear()
                lane._active = None
            try:
                if self.settings.browser_mode == "attach" and browser is not None:
                    cdp = await browser.new_browser_cdp_session()
                    await cdp.send("Browser.close")
                else:
                    await ctx.close()
            except Exception:
                pass
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
                self._pw = None

    async def _install_capture(self) -> None:
        from .capture import CAPTURE_JS

        async def on_capture(source, kind, data):
            try:
                await self.capture.on_event(source["page"].url, source["frame"].url, kind, data)
            except Exception as e:
                audit("capture_error", error=type(e).__name__)

        try:
            await self._ctx.expose_binding("__haCapture", on_capture)
        except Exception:
            pass  # already exposed on this Chrome by an earlier run of the agent
        await self._ctx.add_init_script(CAPTURE_JS)
        for page in self._ctx.pages:  # pages that were already open
            for frame in page.frames:
                try:
                    await frame.evaluate(CAPTURE_JS)
                except Exception:
                    pass

    async def _attach(self) -> None:
        """Use a normally started Chrome (its own profile) and attach to it over DevTools.

        Chrome runs as a regular app: no automation mode, no "controlled by automated test software" banner, and it
        keeps running across agent restarts. You can use the window yourself, e.g. to sign in.

        Chrome picks its own free port (--remote-debugging-port=0) and writes it to `DevToolsActivePort` inside the
        profile folder. The agent reads the address from that file, so it can only ever attach to the Chrome that
        owns the agent's profile, whatever else on the Mac is listening on a debugging port.
        """
        import socket
        import subprocess

        profile = str(self.settings.browser_profile_dir)

        async def connect(port: int, pids: set[int]):
            """Connect to DevTools on this port, and keep the connection only if the browser on the other end is
            one of these processes (asked over DevTools itself). Anything else listening there is refused."""
            if not await asyncio.to_thread(_devtools_info, port):
                return None
            browser = None
            try:
                browser = await self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                cdp = await browser.new_browser_cdp_session()
                info = await cdp.send("SystemInfo.getProcessInfo")
                await cdp.detach()
                if any(p.get("type") == "browser" and p.get("id") in pids for p in info.get("processInfo", [])):
                    return browser
                log.warning("Port %s is answered by a different browser, not the agent's Chrome; ignoring it", port)
            except Exception as e:
                log.warning("Port %s isn't the agent's Chrome (%s)", port, str(e).splitlines()[0][:120])
            if browser is not None:
                await _quiet(browser.close())  # only drops this connection
            return None

        def free(port: int) -> bool:
            with socket.socket() as sock:
                try:
                    sock.bind(("127.0.0.1", port))
                    return True
                except OSError:
                    return False

        self._browser = None
        leftovers = await asyncio.to_thread(_profile_chromes, profile)
        for pid, port in leftovers:  # an agent Chrome that's already running: use it if it really answers
            if port:
                self._browser = await connect(port, {pid})
                if self._browser is not None:
                    log.info("Attached to the agent's Chrome that's already running (pid %s)", pid)
                    break
        if self._browser is None:
            for pid, _ in leftovers:  # one we can't talk to is holding the profile: close it
                log.warning("Closing a leftover agent Chrome (pid %s) that can't be attached to", pid)
                await asyncio.to_thread(_stop_process, pid)
            from .config import clean_env

            w, h = self.settings.viewport
            last = "no free port"
            cleared = await asyncio.to_thread(_clear_stale_locks, profile)
            if cleared:
                log.info("Removed stale Chrome lock files left by a crash: %s", ", ".join(cleared))
            first = self.settings.cdp_port_start  # well away from 9222, which other tools commonly use
            for port in [p for p in range(first, first + 100) if free(p)][:3]:
                args = [self.settings.chrome_path, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                        "--no-first-run", "--no-default-browser-check", f"--window-size={w},{h}",
                        *self.settings.chrome_args, "about:blank"]
                try:  # own session, so Chrome outlives agent restarts; no API key or bot token in its environment
                    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            start_new_session=True, env=clean_env())
                except FileNotFoundError:
                    raise RuntimeError(f"Chrome not found at {self.settings.chrome_path}. Install Google Chrome or "
                                       "set chrome_path in config.yaml.") from None
                for _ in range(80):
                    self._browser = await connect(port, {proc.pid})
                    if self._browser is not None or proc.poll() is not None:
                        break
                    await asyncio.sleep(0.5)
                if self._browser is not None:
                    log.info("Started the agent's Chrome (pid %s, port %s)", proc.pid, port)
                    break
                last = (f"Chrome exited right away (code {proc.returncode})" if proc.poll() is not None
                        else f"Chrome didn't answer on port {port} within 40s")
                if proc.poll() is None:
                    await asyncio.to_thread(_stop_process, proc.pid)
            if self._browser is None:
                raise RuntimeError(f"Couldn't start the agent's Chrome: {last}. Run ./run.sh doctor.")

        self._browser.on("disconnected", lambda *_: self._on_disconnect())
        self._ctx = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()

    def _on_disconnect(self) -> None:
        """Chrome was quit, crashed or closed for idleness: forget it, so the next browser call starts a new one."""
        if self._ctx is None:
            return
        log.info("The agent's Chrome went away; it will be reopened when next needed")
        self._ctx = None
        self._browser = None
        for lane in self.lanes:
            lane._tabs.clear()
            lane._active = None
        pw, self._pw = self._pw, None
        if pw is not None:
            asyncio.ensure_future(_quiet(pw.stop()))

    async def _launch(self) -> None:
        """Playwright-launched browser (used by the tests, and if you set browser_mode: launch)."""
        w, h = self.settings.viewport
        kwargs: dict[str, Any] = dict(
            user_data_dir=str(self.settings.browser_profile_dir),
            headless=self.settings.headless,
            viewport={"width": w, "height": h},
            device_scale_factor=1,
            accept_downloads=False,
            service_workers="block",
            args=["--disable-features=Translate"],
        )
        if self.settings.browser_executable:
            kwargs["executable_path"] = self.settings.browser_executable
        elif self.settings.browser_channel:
            kwargs["channel"] = self.settings.browser_channel
        self._ctx = await self._pw.chromium.launch_persistent_context(**kwargs)

    async def close(self) -> None:
        for lane in list(self.lanes):
            await lane.close()
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        if self._ctx is not None:
            if self.settings.browser_mode == "attach":
                try:
                    await self._ctx.unroute("**/*")
                except Exception:
                    pass
            else:
                await self._ctx.close()  # attached Chrome is left running; only the connection goes
            self._ctx = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None

    # ---- routing ---------------------------------------------------------------------------------
    def owner(self, page) -> "HomeBrowser | None":
        for lane in self.lanes:
            if page in lane._tabs.values():
                return lane
        return None

    async def _guard(self, route) -> None:
        url = route.request.url
        if url.startswith(("data:", "blob:")):
            return await route.continue_()
        ok, _ = url_allowed(url.replace("wss://", "https://").replace("ws://", "http://"),
                            self.settings.blocked_domains, self.settings.allow_local_urls)
        if ok:
            return await route.continue_()
        if route.request.is_navigation_request():
            try:
                lane = self.owner(route.request.frame.page)
            except Exception:
                lane = None
            if lane is not None:
                lane._changes.append(BetaNavigationRefused())
        await route.abort("blockedbyclient")

    def _on_page(self, page) -> None:
        self.touch()
        page.on("framenavigated", lambda *_: self.touch())  # your own browsing there counts as use too
        asyncio.ensure_future(self._adopt(page))

    async def _adopt(self, page) -> None:
        """A new tab: if a lane's tab opened it (pop-up, target=_blank), it belongs to that lane."""
        try:
            opener = await page.opener()
        except Exception:
            opener = None
        lane = self.owner(opener) if opener is not None else None
        if lane is not None and page not in lane._tabs.values():
            lane._active = lane._register(page)  # pop-ups usually carry the flow (checkout, OAuth)

    async def mask_all(self) -> None:
        """Mask filled secrets in every tab (used before desktop screenshots, which can show any tab)."""
        if self._ctx is None:
            return
        hashes = self.secrets.hashes()
        for page in self._ctx.pages:
            for frame in page.frames:
                try:
                    await frame.evaluate(_JS_MASK, hashes)
                except Exception:
                    pass


class HomeBrowser(BetaAsyncAbstractBrowserToolset20260801):
    """The browser toolset for one task: its own tabs in the shared Chrome.

    HomeBrowser(settings) makes a private BrowserHost (handy for tests and one-off use);
    host.new_lane(approve) gives a lane on a shared host.
    """

    def __init__(self, host, approve: ApproveFn | None = None):
        if isinstance(host, BrowserHost):
            self.host, self._own_host = host, False
        else:
            self.host, self._own_host = BrowserHost(host), True
        settings = self.settings = self.host.settings
        self._approve = approve
        self._tabs: dict[str, Any] = {}
        self._active: str | None = None
        self._counter = 0
        self._changes: list = []
        self._lock = asyncio.Lock()
        self.intent = None  # IntentGuard for this task (set by the agent)
        self.host.lanes.append(self)

        async def url_policy(context: BetaURLContext, url: str) -> None:
            ok, why = url_allowed(url, settings.blocked_domains, settings.allow_local_urls)
            if not ok:
                audit("url_refused", url=url, reason=why)
                raise ToolError(f"Blocked: {why}.")

        # Overriding `execute` (below) makes the SDK treat every member as implemented, so switch off the ones
        # this driver doesn't serve.
        try:
            from anthropic._data.browser_toolset_members import BROWSER_TOOLSET_MEMBERS
        except Exception:  # SDK-internal module: fall back to the known member list if it moves
            BROWSER_TOOLSET_MEMBERS = _KNOWN_MEMBERS

        base = BetaAsyncAbstractBrowserToolset20260801
        off = {m: {"enabled": False} for m in BROWSER_TOOLSET_MEMBERS
               if getattr(type(self), m, None) is getattr(base, m, None)}
        super().__init__(url_policy=url_policy, configs=off)

    # Shared pieces live on the host.
    @property
    def secrets(self):
        return self.host.secrets

    @property
    def capture(self):
        return self.host.capture

    @capture.setter
    def capture(self, value):
        self.host.capture = value

    @property
    def _ctx(self):
        return self.host.ctx

    async def execute(self, context, name, input):
        """Observer hook: every member call, with the page it ran on and how it ended."""
        args = input.model_dump(exclude_none=True) if hasattr(input, "model_dump") else dict(input or {})
        try:
            await self.start()  # Chrome opens only when a task actually uses the browser
        except Exception as e:
            log.warning("Couldn't open Chrome for %s: %s", name, str(e)[:300])
            record("browser", action=name, input=args, ok=False, error=str(e)[:240])
            raise ToolError(f"The browser couldn't be opened: {str(e)[:300]} Try once more; if it fails again, tell "
                            "the user to run /doctor.") from e
        self.host.touch()
        url = self._tabs[self._active].url if self._active in self._tabs else ""
        try:
            result = await super().execute(context, name, input)
        except Exception as e:
            record("browser", action=name, input=args, url=url, ok=False, error=str(e)[:240])
            if not isinstance(e, ToolError) and (self.host.ctx is None or "has been closed" in str(e)):
                log.warning("Chrome closed during %s; it reopens on the next call", name)
                self.host._on_disconnect()
                raise ToolError("Chrome was closed in the middle of that. It reopens automatically: start again "
                                "from navigate.") from e
            raise
        if self.intent is not None and name in ("navigate", "read_page", "get_page_text", "find", "screenshot", "zoom"):
            self.intent.taint()  # outside content has now been read
        note = result if isinstance(result, str) and len(result) < 240 and name not in (
            "read_page", "get_page_text", "find") else None
        after = self._tabs[self._active].url if self._active in self._tabs else ""
        record("browser", action=name, input=args, url=url, ok=True, **({"note": note} if note else {}),
               **({"now_at": after} if after != url else {}))
        return result

    def set_approver(self, approve: ApproveFn | None) -> None:
        self._approve = approve

    # ---- lifecycle -------------------------------------------------------------------------------
    @property
    def started(self) -> bool:
        return bool(self._tabs) and self.host.ctx is not None

    async def start(self) -> None:
        if self.started:
            return
        if self._tabs and self.host.ctx is None:  # Chrome was closed while idle: this lane's old tabs are gone
            self._tabs.clear()
            self._active = None
        await self.host.start()
        if self._tabs:
            return
        # Reuse a blank tab nobody owns (Chrome's first tab), else open one.
        spare = next((p for p in self._ctx.pages if p.url == "about:blank" and self.host.owner(p) is None), None)
        self._register(spare or await self._ctx.new_page())

    async def close(self) -> None:
        """End this lane. In attach mode the last tab stays open, so you can see where a task ended."""
        await super().close()
        keep = self._tabs.get(self._active) if self.settings.browser_mode == "attach" else None
        for page in list(self._tabs.values()):
            if page is not keep:
                try:
                    await page.close()
                except Exception:
                    pass
        self._tabs.clear()
        if self in self.host.lanes:
            self.host.lanes.remove(self)
        if self._own_host:
            await self.host.close()

    def _register(self, page) -> str:
        self._counter += 1
        tid = f"tab_{self._counter}"
        self._tabs[tid] = page
        self._active = self._active or tid
        page.on("close", lambda *_: self._forget(tid))
        page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
        return tid

    def _forget(self, tid: str) -> None:
        self._tabs.pop(tid, None)
        if self._active == tid:
            self._active = next(iter(self._tabs), None)

    def _page(self, tab_id: str | None):
        if not self._tabs:
            raise ToolError("No page is open yet in this task. Use navigate first.")
        tid = tab_id or self._active
        if tid not in self._tabs:
            raise ToolError(f"No tab {tid!r}. Use list_tabs.")
        return self._tabs[tid]

    async def _browser_state(self, context: BetaToolsetCallContext) -> BetaBrowserState:
        tabs = []
        if not self.started:  # e.g. a navigate refused by the URL policy: don't open Chrome just to report that
            changes, self._changes = self._changes, []
            return BetaBrowserState(tabs=[], state_changes=changes)
        for tid, page in list(self._tabs.items()):
            try:
                title = await page.title()
            except Exception:
                title = ""
            tabs.append(BetaBrowserStateTabEntryParam(tab_id=tid, title=self.secrets.redact(title), url=page.url,
                                                      active=tid == self._active))
        changes, self._changes = self._changes, []
        return BetaBrowserState(tabs=tabs, state_changes=changes)

    # ---- checks ----------------------------------------------------------------------------------
    async def _js(self, page, js: str, *args):
        return await page.evaluate(_wrap(js), list(args))

    async def _describe_target(self, page, target) -> dict | None:
        if getattr(target, "type", None) == "ref":
            desc = await self._js(page, _JS_DESCRIBE_REF, target.ref)
            if desc is None:
                raise ToolError(f"{target.ref} is stale or unknown. Call read_page or find again.")
            return desc
        return await self._js(page, _JS_DESCRIBE_POINT, target.x, target.y)

    async def _gate(self, page, what: str, desc: dict | None) -> None:
        text = ""
        try:
            text = await page.inner_text("body", timeout=3000)
        except Exception:
            pass
        total = largest_total(text)
        if total is not None and total > self.settings.hard_max_purchase:
            audit("refused_over_limit", url=page.url, total=total)
            raise ToolError(
                f"Refused: the page shows a total of ${total:,.2f}, above the ${self.settings.hard_max_purchase:,.0f} "
                "hard limit in config.yaml. Tell the user; they can complete it themselves."
            )
        if self._approve is None:
            raise ToolError("Refused: no approver is connected, so nothing can be submitted.")
        label = (desc or {}).get("text") or (desc or {}).get("aria") or (desc or {}).get("label") or "?"
        detail = f"Action: {what} “{shown(label, 120)}”\nPage: {shown(page.url, 200)}"
        if total is not None:
            detail += f"\nTotal shown on page: ${total:,.2f}"
        png = None
        try:
            png = await page.screenshot(type="png", scale="css")
        except Exception:
            pass
        # Low-risk gated actions (a plain "Submit"/"Next"/Enter, no total on the page) can be remembered.
        key = None
        host = (urlsplit(page.url).hostname or "").lower()
        if total is None and not CHECKOUT_URL.search(page.url) and not HIGH_RISK_LABEL.search(label):
            key = f"{what}|{host}|{' '.join(str(label).lower().split())[:60]}"
        if not await self._approve(what, detail, png, **({"remember_key": key} if key else {})):
            raise ToolError(DECLINED)

    async def _intent_gate(self, action: str, title: str, detail: str) -> None:
        """After outside content was read: an action that doesn't fit the request needs your OK."""
        if self.intent is None:
            return
        ok, reason = await self.intent.check(action)
        if ok:
            return
        if self._approve is None or not await self._approve(title, f"{detail}\nWhy flagged: {reason}", None):
            raise ToolError("The user declined this: it didn't match what they asked for. Don't retry it; "
                            "go back to the original request.")

    async def _click(self, input, button: str = "left", count: int = 1) -> None:
        page = self._page(input.tab_id)
        desc = await self._describe_target(page, input.target)
        audit("click", url=page.url, target=input.target.model_dump(), desc=desc)
        if CAPTCHA_FRAME.search((desc or {}).get("frameSrc", "")):
            raise ToolError("Refused: that is a CAPTCHA. " + CAPTCHA_NOTE)
        if is_commit_click(desc or {}) or await self._unclear_commit(page, input.target, desc or {}):
            await self._gate(page, "Click", desc)
        mods = [_KEYS.get(m.lower(), m) for m in (getattr(input, "modifiers", None) or "").split("+") if m]
        for m in mods:
            await page.keyboard.down(m)
        try:
            if input.target.type == "ref":
                loc = page.locator(f'[data-ha-ref="{input.target.ref}"]').first
                await loc.click(button=button, click_count=count, timeout=8000)
            else:
                await page.mouse.click(input.target.x, input.target.y, button=button, click_count=count)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"Click failed: {type(e).__name__}. Take a screenshot or read_page and try another target.")
        finally:
            for m in reversed(mods):
                await page.keyboard.up(m)
        await self._settle(page)
        return await self._captcha_line(page)

    async def _unclear_commit(self, page, target, desc: dict) -> bool:
        """On a checkout-like page, a button or link whose label didn't match the commit words (an icon, "Continue",
        another language) gets a second opinion from a small model that sees a crop around it. Unsure = ask."""
        check = self.host.click_check
        clickable = (desc.get("tag") in ("button", "a") or desc.get("role") in ("button", "link", "menuitem")
                     or (desc.get("tag") == "input" and desc.get("type") in ("submit", "button", "image")))
        if check is None or not clickable:
            return False
        if not CHECKOUT_URL.search(page.url):
            try:
                if largest_total(await page.inner_text("body", timeout=3000)) is None:
                    return False
            except Exception:
                return False
        try:
            if target.type == "ref":
                box = await page.locator(f'[data-ha-ref="{target.ref}"]').first.bounding_box(timeout=3000)
                x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            else:
                x, y = target.x, target.y
            w, h = await page.evaluate("[innerWidth, innerHeight]")
            x0, y0 = max(0, min(x - 250, w - 500)), max(0, min(y - 130, h - 260))
            await self.mask_secrets()
            png = await page.screenshot(type="png", scale="css",
                                        clip={"x": x0, "y": y0, "width": min(500, w), "height": min(260, h)})
            label = desc.get("text") or desc.get("aria") or desc.get("title") or ""
            commit = bool(await check(png, label[:120]))
        except Exception as e:
            log.debug("click check failed (%s); asking for approval", type(e).__name__)
            commit = True
        audit("click_check", url=page.url, commit=commit)
        return commit

    async def _captcha_line(self, page) -> str | None:
        try:
            if await self._js(page, _JS_CAPTCHA):
                audit("captcha_seen", url=page.url)
                return CAPTCHA_NOTE
        except Exception:
            pass
        return None

    async def mask_secrets(self) -> None:
        """Mask filled secrets on screen in every tab and frame. Runs before anything the model can see."""
        hashes = self.secrets.hashes()
        for page in list(self._tabs.values()):
            for frame in page.frames:
                try:
                    await frame.evaluate(_JS_MASK, hashes)
                except Exception:
                    pass

    # ---- helpers for the hand-off and one-time-code tools ------------------------------------------
    def active_page(self):
        return self._page(None)

    async def captcha_present(self) -> bool:
        return bool(await self._captcha_line(self.active_page()))

    async def focused_field(self) -> dict | None:
        return await self._js(self.active_page(), _JS_DESCRIBE_FOCUS)

    async def type_secret(self, expected_host: str, value: str) -> str:
        """Type a one-time code the user sent into the focused field, only on the site that asked for it.
        The value never goes to the model or the audit log."""
        page = self.active_page()
        host = (urlsplit(page.url).hostname or "").lower()
        if host != expected_host:
            return f"Not entered: the page moved to {host} after the code was requested."
        focus = await self.focused_field()
        if not focus or focus.get("tag") not in ("input", "textarea"):
            return "Not entered: no text field is focused. Click the code field first, then request the code again."
        if (focus.get("type") or "") == "password":
            return "Not entered: that is a password field. Passwords are entered by the user directly (/login)."
        self.secrets.add(value, ttl_s=1800)
        await page.keyboard.type(value, delay=40)
        await self.mask_secrets()
        return "Code entered into the focused field."

    async def _settle(self, page) -> None:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        await asyncio.sleep(0.4)

    # ---- members ---------------------------------------------------------------------------------
    async def navigate(self, context, input) -> BetaBrowserNavigateResult:
        await self.start()
        page = self._page(input.tab_id)
        target = input.url.strip()
        try:
            if target.lower() == "back":
                resp = await page.go_back(timeout=30000)
            elif target.lower() == "forward":
                resp = await page.go_forward(timeout=30000)
            elif target.lower() == "reload":
                resp = await page.reload(timeout=30000)
            else:
                if not target.lower().startswith(("http://", "https://", "about:")):
                    target = "https://" + target
                if self.intent is not None and self.intent.tainted and not target.startswith("about:"):
                    dom = base_domain(urlsplit(target).hostname or "")
                    here = base_domain(urlsplit(page.url).hostname or "")
                    if dom and dom != here and dom not in self.intent.ok_domains and not self.intent.mentions(dom):
                        await self._intent_gate(f"Open the website {dom} (address: {target[:200]})",
                                                "Open a site you didn't mention", f"Site: {shown(target, 200)}")
                    self.intent.ok_domains.add(dom)
                resp = await page.goto(target, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            raise ToolError(f"Navigation failed: {type(e).__name__}: {str(e).splitlines()[0][:200]}")
        await self._settle(page)
        audit("navigate", url=page.url)
        return BetaBrowserNavigateResult(url=page.url, status=resp.status if resp else None, title=await page.title())

    async def screenshot(self, context, input) -> BetaScreenshotResult:
        page = self._page(input.tab_id)
        await self.mask_secrets()
        data = await page.screenshot(type="png", scale="css")
        return BetaScreenshotResult(data=base64.b64encode(data).decode(), media_type="image/png")

    async def zoom(self, context, input) -> BetaScreenshotResult:
        page = self._page(input.tab_id)
        x0, y0, x1, y1 = input.region
        if x1 <= x0 or y1 <= y0:
            raise ToolError("region must be [x0, y0, x1, y1] with x1 > x0 and y1 > y0")
        await self.mask_secrets()
        data = await page.screenshot(type="png", scale="css", clip={"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
        return BetaScreenshotResult(data=base64.b64encode(data).decode(), media_type="image/png")

    async def left_click(self, context, input):
        return await self._click(input)

    async def right_click(self, context, input):
        return await self._click(input, button="right")

    async def double_click(self, context, input):
        return await self._click(input, count=2)

    async def triple_click(self, context, input):
        return await self._click(input, count=3)

    async def hover(self, context, input):
        page = self._page(input.tab_id)
        if input.target.type == "ref":
            await page.locator(f'[data-ha-ref="{input.target.ref}"]').first.hover(timeout=8000)
        else:
            await page.mouse.move(input.target.x, input.target.y)

    async def scroll(self, context, input):
        page = self._page(input.tab_id)
        amount = max(1, min(input.scroll_amount or 3, 10)) * 120
        dx, dy = {"up": (0, -amount), "down": (0, amount), "left": (-amount, 0), "right": (amount, 0)}[
            input.scroll_direction
        ]
        await page.mouse.move(input.target.x, input.target.y)
        await page.mouse.wheel(dx, dy)
        await asyncio.sleep(0.3)

    async def scroll_to(self, context, input):
        page = self._page(input.tab_id)
        try:
            await page.locator(f'[data-ha-ref="{input.target.ref}"]').first.scroll_into_view_if_needed(timeout=5000)
        except Exception:
            raise ToolError(f"{input.target.ref} is stale or unknown. Call read_page or find again.")

    async def type(self, context, input):
        page = self._page(input.tab_id)
        focus = await self._js(page, _JS_DESCRIBE_FOCUS)
        if contains_card_number(input.text) or (focus and (looks_sensitive_field(focus) or focus.get("secret"))):
            audit("refused_sensitive_type", url=page.url)
            raise ToolError(SENSITIVE)
        text = input.text
        if len(text) >= 12:
            await self._intent_gate(f"Type this into a field on {urlsplit(page.url).hostname}: {text[:300]!r}",
                                    "Type text you didn't ask for", f"Text: {shown(text, 200)}\nPage: {shown(page.url, 150)}")
        if "\n" in text and is_commit_enter(focus or {}):
            await self._gate(page, "Submit form (Enter)", focus)
        await page.keyboard.type(text, delay=15)

    async def key(self, context, input):
        page = self._page(input.tab_id)
        for _ in range(max(1, min(input.repeat or 1, 50))):
            for chord in input.text.split():
                k = _pw_key(chord)
                if k.split("+")[-1] == "Enter":
                    focus = await self._js(page, _JS_DESCRIBE_FOCUS)
                    if is_commit_enter(focus or {}):
                        await self._gate(page, "Submit form (Enter)", focus)
                await page.keyboard.press(k)
        await self._settle(page)
        return await self._captcha_line(page)

    async def form_input(self, context, input):
        page = self._page(input.tab_id)
        desc = await self._js(page, _JS_DESCRIBE_REF, input.target.ref)
        if desc is None:
            raise ToolError(f"{input.target.ref} is stale or unknown. Call read_page or find again.")
        value = input.value
        if looks_sensitive_field(desc) or desc.get("secret") or (isinstance(value, str) and contains_card_number(value)):
            audit("refused_sensitive_form_input", url=page.url)
            raise ToolError(SENSITIVE)
        if isinstance(value, str) and len(value) >= 12:
            await self._intent_gate(f"Enter this into the field {desc.get('label', '')!r} on "
                                    f"{urlsplit(page.url).hostname}: {value[:300]!r}", "Enter text you didn't ask for",
                                    f"Text: {shown(value, 200)}\nPage: {shown(page.url, 150)}")
        loc = page.locator(f'[data-ha-ref="{input.target.ref}"]').first
        try:
            if desc["tag"] == "select":
                try:
                    await loc.select_option(value=str(value), timeout=5000)
                except Exception:
                    await loc.select_option(label=str(value), timeout=5000)
            elif desc.get("type") in ("checkbox", "radio") or isinstance(value, bool):
                await loc.set_checked(bool(value), timeout=5000)
            else:
                await loc.fill(str(value), timeout=5000)
        except Exception as e:
            raise ToolError(f"Could not set the value: {type(e).__name__}")

    async def read_page(self, context, input) -> str:
        page = self._page(input.tab_id)
        await self.mask_secrets()
        out = await self._js(page, _JS_READ_PAGE, input.ref, input.depth or 15, input.filter or "")
        if out == "__STALE__":
            raise ToolError(f"{input.ref} is stale or unknown.")
        note = await self._captcha_line(page)
        if note:
            out = f"[{note}]\n" + out
        if len(out) > 50000:
            out = out[:50000] + "\n… (truncated: narrow with ref, depth or filter='interactive')"
        return self.secrets.redact(out)

    async def find(self, context, input) -> str:
        page = self._page(input.tab_id)
        cands = await self._js(page, _JS_FIND_CANDIDATES)
        words = [w for w in input.query.lower().replace("-", " ").split() if w not in ("the", "a", "an", "button", "field")]
        role_words = {"button", "link", "box", "input", "field", "checkbox", "dropdown"}

        def score(c):
            hay = f"{c['name']} {c['extra']}".lower()
            s = sum(2 for w in words if w in hay)
            s += sum(1 for w in input.query.lower().split() if w in role_words and w[:4] in c["role"])
            return s

        ranked = sorted((c for c in cands if score(c) > 0), key=score, reverse=True)[:20]
        if not ranked:
            return "No matching elements. Try read_page with filter='interactive', or a screenshot."
        return self.secrets.redact("\n".join(f'{c["role"]} "{c["name"]}" [{c["ref"]}]' for c in ranked))

    async def get_page_text(self, context, input) -> str:
        page = self._page(input.tab_id)
        try:
            main = page.locator("main, article, [role=main]").first
            text = await (main.inner_text(timeout=2000) if await main.count() else page.inner_text("body", timeout=5000))
        except Exception:
            text = await page.inner_text("body", timeout=5000)
        note = await self._captcha_line(page)
        return self.secrets.redact((f"[{note}]\n" if note else "") + text[:50000])

    async def wait(self, context, input):
        await asyncio.sleep(max(0.0, min(float(input.duration), 30.0)))

    async def new_tab(self, context, input) -> BetaBrowserStateTabEntryParam:
        page = await self._ctx.new_page()
        tid = next((t for t, p in self._tabs.items() if p is page), None) or self._register(page)
        self._active = tid
        return BetaBrowserStateTabEntryParam(tab_id=tid, title="", url=page.url, active=True)

    async def list_tabs(self, context, input):
        return [
            BetaBrowserStateTabEntryParam(tab_id=t, title=await p.title(), url=p.url, active=t == self._active)
            for t, p in self._tabs.items()
        ]

    async def switch_tab(self, context, input):
        page = self._page(input.tab_id)
        self._active = input.tab_id
        await page.bring_to_front()
        return BetaBrowserStateTabEntryParam(tab_id=input.tab_id, title=await page.title(), url=page.url, active=True)

    async def close_tab(self, context, input) -> None:
        page = self._page(input.tab_id)
        if len(self._tabs) == 1:
            await page.goto("about:blank")
            return
        await page.close()
