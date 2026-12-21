"""Fill logins, payment cards and addresses into a page without Claude ever seeing the values.

Flow (all in code; the model only calls `secure_fill(kind, purpose)` and gets a values-free summary back):
  1. Find the right fields on the current page, in every frame (card fields usually live in a payment
     provider's iframe), by autocomplete attributes, then names, labels and placeholders.
  2. Get the values: from the Keychain vault after Chirag approves on Telegram, or by asking him on Telegram
     (his replies are deleted). Card numbers come only from the vault, never over Telegram. CVC is asked each time.
  3. Fill them only if the page is still on the same site, mask them on screen, hide them from read_page,
     and strip them from any page text the model reads.
"""

from __future__ import annotations

import hashlib
import re
import time
from urllib.parse import urlsplit

from .audit import audit
from .config import keystore_name
from .vault import Vault

ROLES = {
    "login": ["username", "password"],
    "card": ["cc-name", "cc-number", "cc-exp", "cc-exp-month", "cc-exp-year", "cc-csc", "postal-code"],
    "address": ["name", "address-line1", "address-line2", "city", "state", "postal-code", "country", "tel", "email"],
}
# Values worth stripping from page text the model reads (short or common ones like "CA" would break reading).
REDACT_ROLES = {"username", "password", "cc-name", "cc-number", "cc-csc", "name", "address-line1", "address-line2",
                "tel", "email"}

_JS_DETECT = r"""
([kind, wanted]) => {
  document.querySelectorAll('[data-ha-fill]').forEach(e => e.removeAttribute('data-ha-fill'));
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const labelOf = (el) => {
    let t = el.getAttribute('aria-label') || '';
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t += ' ' + l.innerText; }
    const w = el.closest('label'); if (w) t += ' ' + w.innerText;
    return t;
  };
  const classify = (el) => {
    const t = (el.getAttribute('type') || '').toLowerCase();
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase().replace(/^(section-\S+|shipping|billing)\s+/g, '');
    const h = [el.name, el.id, el.placeholder, labelOf(el), el.getAttribute('data-elements-stable-field-name')]
      .join(' ').toLowerCase();
    if (t === 'password' || /password/.test(ac)) return 'password';
    const acMap = {'cc-name': 'cc-name', 'cc-number': 'cc-number', 'cc-exp': 'cc-exp', 'cc-exp-month': 'cc-exp-month',
      'cc-exp-year': 'cc-exp-year', 'cc-csc': 'cc-csc', 'name': 'name', 'street-address': 'address-line1',
      'address-line1': 'address-line1', 'address-line2': 'address-line2', 'address-level2': 'city',
      'address-level1': 'state', 'postal-code': 'postal-code', 'country': 'country', 'country-name': 'country',
      'tel': 'tel', 'email': kind === 'login' ? 'username' : 'email', 'username': 'username'};
    if (acMap[ac]) return acMap[ac];
    if (/card.?num|cardnumber|cc.?num|credit.?card/.test(h)) return 'cc-number';
    if (/cvc|cvv|csc|security.?code|card.?code/.test(h)) return 'cc-csc';
    if (/(exp|expir).*(month|mm\b)|^\s*mm\s*$/.test(h)) return 'cc-exp-month';
    if (/(exp|expir).*(year|yy)/.test(h)) return 'cc-exp-year';
    if (/expir|exp.?date|mm\s*\/\s*yy/.test(h)) return 'cc-exp';
    if (/name.?on.?card|card.?holder|cardholder/.test(h)) return 'cc-name';
    if (kind === 'login') {
      if (t === 'email' || /user|email|login|phone|mobile|account/.test(h)) return 'username';
      return null;
    }
    if (/zip|postal/.test(h)) return 'postal-code';
    if (kind !== 'address') return null;
    if (/address.?(line)?.?2|apt|suite|unit/.test(h)) return 'address-line2';
    if (/address|street/.test(h)) return 'address-line1';
    if (/city|town/.test(h)) return 'city';
    if (/state|province|region/.test(h)) return 'state';
    if (/country/.test(h)) return 'country';
    if (t === 'tel' || /phone|mobile|\btel\b/.test(h)) return 'tel';
    if (t === 'email' || /e.?mail/.test(h)) return 'email';
    if (/full.?name|^\s*name\b|first.?and.?last/.test(h)) return 'name';
    return null;
  };
  const found = [];
  for (const el of document.querySelectorAll('input, select')) {
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (['hidden','submit','button','checkbox','radio','image','file','search'].includes(t)) continue;
    if (!vis(el) || el.disabled || el.readOnly) continue;
    const role = classify(el);
    if (!role || !wanted.includes(role) || found.includes(role)) continue;
    el.setAttribute('data-ha-fill', role);
    found.push(role);
  }
  return found;
}
"""

_JS_MASK = r"""
(hashes) => {
  const mask = (el) => {
    el.setAttribute('data-ha-secret', '1');
    if (el.tagName !== 'SELECT') el.style.setProperty('-webkit-text-security', 'disc', 'important');
    if (el.getAttribute('data-ha-was-password') && el.type !== 'password') el.type = 'password';
  };
  document.querySelectorAll('[data-ha-secret]').forEach(mask);
  if (!hashes.length || !crypto.subtle) return;
  return Promise.all([...document.querySelectorAll('input')].filter(e => e.value && e.value.length >= 4).map(async (e) => {
    const d = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(e.value));
    const hex = [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, '0')).join('');
    if (hashes.includes(hex)) mask(e);
  }));
}
"""


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class SecretRegistry:
    """Values filled this session: stripped from page text, masked on screen. Never logged or returned."""

    def __init__(self):
        self._values: dict[str, float] = {}  # value -> expiry

    def add(self, value: str, ttl_s: float = 6 * 3600) -> None:
        if value and len(value) >= 4:
            self._values[value] = time.time() + ttl_s

    def _live(self) -> list[str]:
        now = time.time()
        self._values = {v: t for v, t in self._values.items() if t > now}
        return list(self._values)

    def hashes(self) -> list[str]:
        return [_sha(v) for v in self._live()]

    def redact(self, text: str) -> str:
        for v in self._live():
            digits = re.sub(r"\D", "", v)
            if len(digits) >= 12 and len(digits) == len(re.sub(r"[\s-]", "", v)):
                pattern = r"[\s-]?".join(digits)  # card numbers in any spacing
            else:
                pattern = re.escape(v)
            text = re.sub(pattern, "[hidden]", text, flags=re.IGNORECASE)
        return text


class SecureFiller:
    def __init__(self, browser, vault: Vault, broker, allow_local: bool = False):
        self.b, self.vault, self.broker, self.allow_local = browser, vault, broker, allow_local
        self._login_cache: dict[str, tuple[float, str | None, str | None]] = {}  # host -> (expiry, user, pass)

    async def _detect(self, kind: str) -> list[tuple[object, str]]:
        """[(frame, role)] across all frames, first match per role wins."""
        page = self.b.active_page()
        out, seen = [], set()
        for frame in page.frames:
            try:
                roles = await frame.evaluate(_JS_DETECT, [kind, ROLES[kind]])
            except Exception:
                continue
            for r in roles:
                if r not in seen:
                    seen.add(r)
                    out.append((frame, r))
        return out

    async def _fill_one(self, frame, role: str, value: str) -> bool:
        loc = frame.locator(f'[data-ha-fill="{role}"]').first
        try:
            tag = await loc.evaluate("e => e.tagName")
            if tag == "SELECT":
                for cand in _select_candidates(role, value):
                    try:
                        await loc.select_option(value=cand, timeout=2000)
                        break
                    except Exception:
                        try:
                            await loc.select_option(label=cand, timeout=2000)
                            break
                        except Exception:
                            continue
                else:
                    return False
            else:
                await loc.evaluate("e => { if (e.type === 'password') e.setAttribute('data-ha-was-password', '1'); }")
                await loc.fill("", timeout=4000)
                if role.startswith("cc-"):
                    await loc.press_sequentially(value, delay=35, timeout=15000)  # payment iframes format as you type
                else:
                    await loc.fill(value, timeout=4000)
            await loc.evaluate("e => e.setAttribute('data-ha-secret', '1')")
            return True
        except Exception:
            return False

    async def fill(self, kind: str, purpose: str) -> str:
        if kind not in ROLES:
            return "kind must be one of: login, card, address."
        page = self.b.active_page()
        parts = urlsplit(page.url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" and not self.allow_local:
            return "Refused: the page is not https."
        fields = await self._detect(kind)
        roles = [r for _, r in fields]
        if not fields:
            return f"No {kind} fields found on this page. Open the sign-in / payment / address form first (or use human_handoff)."
        frame_hosts = sorted({(urlsplit(f.url).hostname or host) for f, _ in fields} - {host})
        where = host + (f" (fields served by {', '.join(frame_hosts)})" if frame_hosts else "")

        values, summary, submit = await self._values(kind, host, where, roles, purpose)
        if values is None:
            return summary

        filled, missed = [], []
        for frame, role in fields:
            v = _value_for(role, values, frame)
            if v is None:
                continue
            if (urlsplit(self.b.active_page().url).hostname or "").lower() != host:
                return "Stopped: the page changed to another site while filling."
            (filled if await self._fill_one(frame, role, v) else missed).append(role)
            if role in REDACT_ROLES:
                self.b.secrets.add(v)
        await self.b.mask_secrets()
        audit("secure_fill", kind=kind, host=host, filled=filled, missed=missed)

        msg = f"Filled {', '.join(filled) or 'nothing'} ({summary}). The values are hidden from you; don't try to read them."
        if missed:
            msg += f" Couldn't fill: {', '.join(missed)} (use human_handoff for those)."
        if submit and filled:
            last_frame, last_role = next(((f, r) for f, r in reversed(fields) if r in filled), (None, None))
            try:
                await last_frame.locator(f'[data-ha-fill="{last_role}"]').first.press("Enter", timeout=4000)
                await self.b._settle(self.b.active_page())
                msg += " Submitted. Take a screenshot: a password step, 2FA (request_otp) or CAPTCHA (human_handoff) may follow."
            except Exception:
                msg += " Click the sign-in / continue button next."
        return msg

    async def _values(self, kind, host, where, roles, purpose):
        """-> (values dict | None, summary or refusal message, submit?)"""
        b = self.broker
        if kind == "login":
            entry = self.vault.login_for(host)
            if entry:
                if not await b.approve("Sign in with saved login", f"{entry.label}\nOn: {where}\nFor: {purpose}", None):
                    return None, "Chirag declined the saved login. Ask him how to proceed.", False
                return self.vault.get(entry.key), entry.label, True
            cached = self._login_cache.get(host)
            user = pw = None
            if cached and cached[0] > time.time():
                _, user, pw = cached
            warn = (f"🔑 Sign-in requested on {where}\nAgent says: {purpose}\n\nCheck the address is exactly the site "
                    "you expect. Reply 'no' to refuse. Your reply is deleted and never shown to Claude.")
            if "username" in roles and not user:
                user = (await b.ask(warn + "\n\nYour username / email:", None, None, secret=True)).strip()
                if user.lower() in ("no", "") or user.startswith("("):
                    return None, "Chirag didn't provide a login. Ask him how to proceed.", False
            if "password" in roles and not pw:
                pw = (await b.ask(warn + "\n\nYour password:", None, None, secret=True)).strip()
                if pw.lower() == "no" or not pw or pw.startswith("("):
                    return None, "Chirag didn't provide a password. Ask him how to proceed.", False
            self._login_cache[host] = (time.time() + 600, user, pw)
            if user and pw:
                save = await b.ask(f"Save this login for {host.removeprefix('www.')} in your {keystore_name()} for next time?",
                                   ["yes", "no"])
                if save.strip().lower().startswith("y"):
                    self.vault.add_login(host, user, pw)
            return {"username": user, "password": pw}, "login you sent", True

        if kind == "card":
            cards = self.vault.entries("card")
            if not cards:
                return None, ("No saved card. Ask Chirag to add one at the laptop with `./run.sh vault add-card` "
                              "(card numbers are never sent over Telegram), or use a card already saved on the site."), False
            entry = cards[0]
            if len(cards) > 1:
                pick = await b.ask("Which card?", [c.label for c in cards])
                entry = next((c for c in cards if c.label == pick.strip()), None)
                if entry is None:
                    return None, f"Chirag answered {pick!r}, which isn't a saved card. Ask him again.", False
            if not await b.approve("Fill payment card", f"{entry.label}\nOn: {where}\nFor: {purpose}", None):
                return None, "Chirag declined filling the card. Ask him how to proceed.", False
            values = dict(self.vault.get(entry.key) or {})
            if "cc-csc" in roles:
                cvc = (await b.ask(f"CVC for {entry.label}? (deleted after reading; never stored)", None, None,
                                   secret=True)).strip()
                if not re.fullmatch(r"\d{3,4}", cvc):
                    return None, "No valid CVC provided. Ask Chirag how to proceed.", False
                values["cc-csc"] = cvc
                self.b.secrets.add(cvc, ttl_s=3600)
            return values, entry.label, False

        addrs = self.vault.entries("address")
        if not addrs:
            return None, "No saved address. Ask Chirag to add one at the laptop with `./run.sh vault add-address home`.", False
        entry = addrs[0]
        if len(addrs) > 1:
            pick = await b.ask("Which address?", [a.label for a in addrs])
            entry = next((a for a in addrs if a.label == pick.strip()), None)
            if entry is None:
                return None, f"Chirag answered {pick!r}, which isn't a saved address. Ask him again.", False
        if not await b.approve("Fill address", f"{entry.label}\nOn: {where}\nFor: {purpose}", None):
            return None, "Chirag declined filling the address. Ask him how to proceed.", False
        return self.vault.get(entry.key), entry.label, False


def _value_for(role: str, v: dict, frame) -> str | None:
    if role == "cc-exp" and "cc-exp-month" in v:
        return f"{int(v['cc-exp-month']):02d}/{int(v['cc-exp-year']) % 100:02d}"
    if role in ("cc-exp-month",) and role in v:
        return f"{int(v[role]):02d}"
    if role in ("cc-exp-year",) and role in v:
        return str(v[role])
    val = v.get(role)
    return str(val) if val not in (None, "") else None


def _select_candidates(role: str, value: str) -> list[str]:
    c = [value]
    if role == "cc-exp-month":
        m = int(value)
        import calendar

        c += [str(m), f"{m:02d}", calendar.month_name[m], calendar.month_abbr[m]]
    elif role == "cc-exp-year":
        c += [value[-2:]]
    elif role == "state":
        c += [value.upper(), _US_STATES.get(value.upper(), value)]
    elif role == "country" and value.upper() in ("US", "USA"):
        c += ["US", "USA", "United States", "United States of America"]
    return c


_US_STATES = {"CA": "California", "NY": "New York", "WA": "Washington", "TX": "Texas", "OR": "Oregon",
              "NV": "Nevada", "AZ": "Arizona", "MA": "Massachusetts", "IL": "Illinois", "FL": "Florida",
              "NJ": "New Jersey", "CO": "Colorado", "HI": "Hawaii"}
