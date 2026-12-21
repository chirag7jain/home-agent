"""Capture logins and cards you enter yourself in the agent's Chrome, and offer to save them to the Keychain vault.

Like a password manager's "save password?" prompt:
  * a small script in every page and frame watches for you submitting a sign-in or payment form (submit, Enter,
    or a "Sign in / Continue / Pay / Place order" click). Card fields in payment iframes report on blur and are
    combined with the page's submit;
  * the values go straight to this process through a Playwright binding: never to Claude, the trace or the logs;
  * you get a Telegram prompt: Save / Not now / Never for this site (capture_mode: ask), or it's saved and you're
    told (capture_mode: auto). CVCs are never captured; fields the agent itself filled are skipped.
"""

from __future__ import annotations

import itertools
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from .audit import audit
from .config import keystore_name
from .guards import luhn_ok
from .vault import Vault, card_brand, mask_user

CAPTURE_JS = r"""
(() => {
  if (window.__haCapInstalled) return; window.__haCapInstalled = true;
  const send = (kind, data) => { try { if (window.__haCapture) window.__haCapture(kind, data); } catch (e) {} };
  const ac = (el) => (el.getAttribute('autocomplete') || '').toLowerCase();
  const hint = (el) => [el.name, el.id, el.placeholder, el.getAttribute('aria-label'), ac(el)].join(' ').toLowerCase();
  const role = (el) => {
    if (!el || el.getAttribute('data-ha-secret')) return null;        // filled by the agent: already known
    const t = (el.type || '').toLowerCase(), h = hint(el), a = ac(el);
    if (['hidden','checkbox','radio','submit','button','search','file'].includes(t)) return null;
    if (/cc-csc|cvc|cvv|\bcsc\b|security.?code|card.?code/.test(h)) return null;   // never captured
    if (t === 'password') return 'password';
    if (/cc-number|card.?num|cardnumber|credit.?card/.test(h)) return 'cc-number';
    if (/cc-exp-month/.test(a) || /exp.*month/.test(h)) return 'cc-exp-month';
    if (/cc-exp-year/.test(a) || /exp.*year/.test(h)) return 'cc-exp-year';
    if (/cc-exp|expir|exp.?date|mm\s*\/\s*yy/.test(h)) return 'cc-exp';
    if (/cc-name|name.?on.?card|card.?holder/.test(h)) return 'cc-name';
    if (/postal|zip/.test(h)) return 'postal-code';
    if (t === 'email' || /username|e-?mail|login|user.?id|phone|mobile/.test(h)) return 'username';
    return null;
  };
  const collect = (root) => {
    const out = {};
    for (const el of (root || document).querySelectorAll('input, select')) {
      const r = role(el);
      if (r && el.value && !(r in out)) out[r] = String(el.value).slice(0, 200);
    }
    return out;
  };
  let last = 0;
  const submit = (root) => {
    const now = Date.now(); if (now - last < 800) return; last = now;
    send('submit', collect(root));
  };
  document.addEventListener('submit', (e) => submit(e.target), true);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target && e.target.tagName === 'INPUT') submit(e.target.form || document);
  }, true);
  document.addEventListener('click', (e) => {
    const b = e.target && e.target.closest && e.target.closest('button, input[type=submit], [role=button], a');
    if (!b) return;
    const txt = (b.innerText || b.value || b.getAttribute('aria-label') || '').toLowerCase();
    if (/sign.?in|log.?in|continue|next|submit|pay|place.*order|save|confirm|buy|purchase|book|checkout/.test(txt))
      submit(b.closest('form') || document);
  }, true);
  const stage = (e) => {
    const el = e.target, r = el && el.matches && el.matches('input, select') ? role(el) : null;
    if (r && el.value && (r.startsWith('cc-') || r === 'username' || r === 'postal-code'))
      send('stage', {[r]: String(el.value).slice(0, 200)});
  };
  document.addEventListener('change', stage, true);
  document.addEventListener('focusout', stage, true);
})();
"""

Notify = Callable[[str, str], Awaitable[None]]  # (capture_id, text)


@dataclass
class Candidate:
    id: str
    kind: str          # login | card
    domain: str
    data: dict
    label: str
    update: bool       # replaces an existing entry
    expires: float


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _parse_exp(v: dict) -> tuple[int, int] | None:
    if v.get("cc-exp-month") and v.get("cc-exp-year"):
        try:
            return int(v["cc-exp-month"]), int(re.sub(r"\D", "", v["cc-exp-year"]))
        except ValueError:
            return None
    digits = re.sub(r"\D", "", v.get("cc-exp", ""))
    if len(digits) == 4:
        return int(digits[:2]), int(digits[2:])
    if len(digits) == 6:
        return int(digits[:2]), int(digits[2:])
    return None


class CaptureManager:
    def __init__(self, vault: Vault, mode: str = "ask", never_path: Path | None = None, secrets=None,
                 allow_local: bool = False):
        self.vault, self.mode, self.secrets, self.allow_local = vault, mode, secrets, allow_local
        self.never_path = never_path
        self.notify: Notify | None = None
        self._staged: dict[str, tuple[float, dict]] = {}   # page host -> (time, fields)
        self._usernames: dict[str, tuple[float, str]] = {}  # host -> (time, username), for two-step sign-ins
        self.pending: dict[str, Candidate] = {}
        self._recent: dict[str, float] = {}
        self._ids = itertools.count(1)

    # ---- never-save list (non-secret: just site names) --------------------------------------------
    def _never(self) -> set[str]:
        if self.never_path and self.never_path.exists():
            return set(json.loads(self.never_path.read_text()))
        return set()

    def _add_never(self, domain: str) -> None:
        if self.never_path:
            self.never_path.write_text(json.dumps(sorted(self._never() | {domain})))

    # ---- events from the page ---------------------------------------------------------------------
    async def on_event(self, page_url: str, frame_url: str, kind: str, data: dict) -> None:
        if self.mode == "off" or not isinstance(data, dict):
            return
        if not page_url.startswith("https://") and not self.allow_local:
            return
        page_host, frame_host = _host(page_url), _host(frame_url) or _host(page_url)
        if not page_host:
            return
        data = {k: str(v) for k, v in data.items() if isinstance(v, (str, int, float)) and str(v).strip()}
        now = time.time()
        if self.secrets is not None:
            for k, v in data.items():
                if k in ("password", "username", "cc-number", "cc-name"):  # not ZIPs or expiry dates
                    self.secrets.add(v)
        t, staged = self._staged.get(page_host, (now, {}))
        if now - t > 300:
            staged = {}
        if kind == "stage":
            staged.update(data)
            self._staged[page_host] = (now, staged)
            if "username" in data:
                self._usernames[frame_host] = (now, data["username"])
            return
        if kind != "submit":
            return
        merged = {**staged, **data}
        if "username" in data:
            self._usernames[frame_host] = (now, data["username"])
        if "password" in merged:
            # the site that owns the password field (an SSO frame, or the page itself)
            domain = frame_host if "password" in data else page_host
            user = merged.get("username") or self._recent_username(domain, now)
            if user:
                await self._offer_login(domain, user, merged["password"])
        number = re.sub(r"\D", "", merged.get("cc-number", ""))
        if number and luhn_ok(number):
            exp = _parse_exp(merged)
            if exp and 1 <= exp[0] <= 12:
                await self._offer_card(page_host, merged.get("cc-name", ""), number, exp, merged.get("postal-code", ""))
            self._staged.pop(page_host, None)

    def _recent_username(self, host: str, now: float) -> str | None:
        t, user = self._usernames.get(host, (0, None))
        return user if now - t < 600 else None

    # ---- candidates ---------------------------------------------------------------------------------
    async def _offer_login(self, domain: str, user: str, password: str) -> None:
        if domain in self._never():
            return
        existing = self.vault.login_for(domain)
        if existing:
            cur = self.vault.get(existing.key) or {}
            if cur.get("username") == user and cur.get("password") == password:
                return
        label = f"{mask_user(user)} on {domain}"
        await self._offer("login", domain, {"username": user, "password": password}, label,
                          update=bool(existing and (self.vault.get(existing.key) or {}).get("username") == user))

    async def _offer_card(self, domain: str, name: str, number: str, exp: tuple[int, int], postal: str) -> None:
        if domain in self._never():
            return
        if any(e.key == f"card:{card_brand(number).lower()}-{number[-4:]}" for e in self.vault.entries("card")):
            return
        mm, yy = exp
        label = f"{card_brand(number)} ••{number[-4:]} exp {mm:02d}/{yy % 100:02d}"
        await self._offer("card", domain, {"name": name, "number": number, "mm": mm, "yy": yy, "postal": postal},
                          label, update=False)

    async def _offer(self, kind: str, domain: str, data: dict, label: str, update: bool) -> None:
        fingerprint = f"{kind}|{domain}|{label}"
        now = time.time()
        if now - self._recent.get(fingerprint, 0) < 120:  # one prompt per submit burst
            return
        self._recent[fingerprint] = now
        cid = f"c{next(self._ids)}"
        cand = Candidate(cid, kind, domain, data, label, update, now + 1800)
        audit("capture_offered", kind=kind, domain=domain)
        if self.mode == "auto":
            self._save(cand)
            if self.notify:
                await self.notify(cid, f"💾 Saved {label} to your {keystore_name()} (captured from what you typed).")
            return
        self.pending[cid] = cand
        if self.notify:
            verb = "Update the saved password for" if update else "Save"
            what = label if kind == "card" else label
            await self.notify(cid, f"💾 {verb} {what} to your {keystore_name()}?\nYou typed it in the agent's Chrome on {domain}.")

    def _save(self, c: Candidate) -> None:
        if c.kind == "login":
            self.vault.add_login(c.domain, c.data["username"], c.data["password"])
        else:
            d = c.data
            self.vault.add_card(d["name"], d["number"], d["mm"], d["yy"], d["postal"])
        audit("capture_saved", kind=c.kind, domain=c.domain)

    def answer(self, cid: str, choice: str) -> str:
        c = self.pending.pop(cid, None)
        if c is None or c.expires < time.time():
            return "That prompt expired."
        if choice == "save":
            self._save(c)
            return f"Saved {c.label}."
        if choice == "never":
            self._add_never(c.domain)
            return f"Won't offer to save for {c.domain} again."
        return "Not saved."
