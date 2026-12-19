"""Deterministic safety checks that run in code, independent of what the model decides.

These are the backstop: the model is told the rules too, but a page can try to talk it out of them,
so anything that moves money or submits something is caught here as well.
"""

from __future__ import annotations

import ipaddress
import json
import re
from urllib.parse import urlsplit

# Words on a button or link that mean "this click commits something".
COMMIT_WORDS = re.compile(
    r"\b(place (your )?order|buy now|buy|purchase|pay( now)?|checkout|check out|complete (order|purchase|booking)"
    r"|confirm( (and|&) pay| booking| purchase| order)?|book( now| tickets?)?|reserve|submit|send|post|publish"
    r"|subscribe|start (my )?(free )?trial|donate|transfer|delete|remove account|cancel (order|subscription)"
    r"|i agree|accept|sign up|register|apply|request refund|tip)\b",
    re.IGNORECASE,
)

SEARCH_HINT = re.compile(r"search|query|\bq\b|find|filter|zip|location", re.IGNORECASE)

SENSITIVE_FIELD = re.compile(
    r"cc-|card.?num|cardnumber|credit|cvv|cvc|csc|security.?code|expir|password|passcode|ssn|social.?security"
    r"|routing|account.?num|iban|\bpin\b|one-time-code|otp",
    re.IGNORECASE,
)

_DIGITS_RUN = re.compile(r"(?:\d[ -]?){13,19}")
_AMOUNT = re.compile(r"(?:US\s*)?\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)")
_TOTAL_LINE = re.compile(r"(order total|grand total|total due|amount due|you pay|total\b|charged)", re.IGNORECASE)


def luhn_ok(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def contains_card_number(text: str) -> bool:
    return any(luhn_ok(m.group(0)) for m in _DIGITS_RUN.finditer(text or ""))


def looks_sensitive_field(desc: dict) -> bool:
    """desc: element description from the page (tag, type, name, id, autocomplete, label, placeholder)."""
    if (desc.get("type") or "").lower() == "password":
        return True
    blob = " ".join(str(desc.get(k) or "") for k in ("autocomplete", "name", "id", "label", "placeholder", "aria"))
    return bool(SENSITIVE_FIELD.search(blob))


def is_commit_click(desc: dict) -> bool:
    """Would clicking this element place an order, pay, submit or send?"""
    if not desc:
        return False
    text = " ".join(str(desc.get(k) or "") for k in ("text", "aria", "value", "title")).strip()
    if COMMIT_WORDS.search(text):
        return True
    is_submit = (desc.get("tag") == "button" and (desc.get("type") or "submit") == "submit" and desc.get("inForm")) or (
        desc.get("tag") == "input" and (desc.get("type") or "") in ("submit", "image")
    )
    if is_submit and not SEARCH_HINT.search(text + " " + str(desc.get("formHint") or "")):
        return True
    return False


def is_commit_enter(desc: dict) -> bool:
    """Pressing Enter in this focused field would submit a (non-search) form."""
    if not desc or not desc.get("inForm"):
        return False
    if desc.get("tag") == "textarea":
        return False
    hint = " ".join(str(desc.get(k) or "") for k in ("type", "name", "id", "aria", "placeholder", "formHint", "role"))
    return not SEARCH_HINT.search(hint)


def largest_total(page_text: str) -> float | None:
    """Best-effort: the largest dollar amount on a line that mentions a total."""
    best = None
    for line in (page_text or "").splitlines():
        if not _TOTAL_LINE.search(line):
            continue
        for m in _AMOUNT.finditer(line):
            try:
                v = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            best = v if best is None else max(best, v)
    return best


def url_allowed(url: str, blocked_domains: list[str], allow_local: bool = False) -> tuple[bool, str]:
    if url.lower() == "about:blank":
        return True, ""
    with_scheme = url if re.match(r"[a-z][a-z0-9+.-]*:", url, re.I) else f"https://{url}"
    try:
        parts = urlsplit(with_scheme.replace("\\", "/"))
    except ValueError:
        return False, "unparseable URL"
    if parts.scheme not in ("http", "https"):
        return False, f"scheme {parts.scheme!r} is not allowed"
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False, "no host"
    if not allow_local:
        if host in ("localhost",) or host.endswith((".local", ".localhost", ".internal", ".lan")):
            return False, "local addresses are not allowed"
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False, "private network addresses are not allowed"
        except ValueError:
            pass
    for d in blocked_domains:
        d = d.lower().lstrip(".")
        if host == d or host.endswith("." + d):
            return False, f"{d} is on your blocked list"
    return True, ""


def shown(value: object, limit: int = 600) -> str:
    """Escape non-ASCII (page text can carry look-alike characters) and bound the length for display."""
    s = json.dumps(value, ensure_ascii=True) if not isinstance(value, str) else value.encode("ascii", "backslashreplace").decode()
    return s if len(s) <= limit else s[: limit - 1] + "…"
