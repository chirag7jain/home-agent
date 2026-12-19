"""Local vault for logins, payment cards and addresses, kept in the macOS Keychain (via `keyring`).

Values are filled into pages by code (secure_fill.py) and never sent to Claude. Add entries at the laptop:

    ./run.sh vault add-login amazon.com
    ./run.sh vault add-card
    ./run.sh vault add-address home
    ./run.sh vault list
    ./run.sh vault remove card:visa-1111

CVC codes are never stored: you're asked for them at checkout.
"""

from __future__ import annotations

import getpass
import json
import sys
from dataclasses import dataclass

SERVICE = "home-agent"
INDEX = "__index__"


class KeyringStore:
    def __init__(self):
        import keyring

        self.k = keyring

    def get(self, key: str) -> str | None:
        return self.k.get_password(SERVICE, key)

    def set(self, key: str, value: str) -> None:
        self.k.set_password(SERVICE, key, value)

    def delete(self, key: str) -> None:
        try:
            self.k.delete_password(SERVICE, key)
        except Exception:
            pass


class MemoryStore(dict):
    """For tests."""

    def set(self, key, value):
        self[key] = value

    def delete(self, key):
        self.pop(key, None)


@dataclass
class Entry:
    key: str     # e.g. "login:amazon.com", "card:visa-1111", "address:home"
    kind: str    # login | card | address
    label: str   # safe to show anyone: "Visa ••1111 exp 12/28", "chirag@… on amazon.com"
    domain: str = ""


def card_brand(number: str) -> str:
    n = "".join(c for c in number if c.isdigit())
    if n.startswith("4"):
        return "Visa"
    if n[:2] in {"34", "37"}:
        return "Amex"
    if n[:2] in {str(i) for i in range(51, 56)} or 2221 <= int(n[:4] or 0) <= 2720:
        return "Mastercard"
    if n.startswith(("6011", "65")):
        return "Discover"
    return "Card"


def mask_user(u: str) -> str:
    if "@" in u:
        name, _, dom = u.partition("@")
        return f"{name[:2]}…@{dom}"
    return u[:2] + "…" if len(u) > 2 else "…"


class Vault:
    def __init__(self, store=None):
        self.store = store if store is not None else KeyringStore()

    # ---- index (labels only, no secrets) ------------------------------------------------------------
    def entries(self, kind: str | None = None) -> list[Entry]:
        raw = self.store.get(INDEX)
        items = [Entry(**e) for e in json.loads(raw)] if raw else []
        return [e for e in items if kind is None or e.kind == kind]

    def _save_index(self, items: list[Entry]) -> None:
        self.store.set(INDEX, json.dumps([e.__dict__ for e in items]))

    def _put(self, entry: Entry, data: dict) -> None:
        self.store.set(entry.key, json.dumps(data))
        items = [e for e in self.entries() if e.key != entry.key] + [entry]
        self._save_index(items)

    def get(self, key: str) -> dict | None:
        raw = self.store.get(key)
        return json.loads(raw) if raw else None

    def remove(self, key: str) -> bool:
        items = self.entries()
        if not any(e.key == key for e in items):
            return False
        self.store.delete(key)
        self._save_index([e for e in items if e.key != key])
        return True

    # ---- adders ------------------------------------------------------------------------------------
    def add_login(self, domain: str, username: str, password: str) -> Entry:
        domain = domain.lower().strip().removeprefix("https://").removeprefix("http://").split("/")[0]
        domain = domain.removeprefix("www.")
        e = Entry(key=f"login:{domain}", kind="login", label=f"{mask_user(username)} on {domain}", domain=domain)
        self._put(e, {"username": username, "password": password})
        return e

    def add_card(self, name: str, number: str, exp_month: int, exp_year: int, postal: str = "") -> Entry:
        digits = "".join(c for c in number if c.isdigit())
        brand = card_brand(digits)
        yy = exp_year % 100
        e = Entry(key=f"card:{brand.lower()}-{digits[-4:]}", kind="card",
                  label=f"{brand} ••{digits[-4:]} exp {exp_month:02d}/{yy:02d}")
        self._put(e, {"cc-name": name, "cc-number": digits, "cc-exp-month": exp_month,
                      "cc-exp-year": 2000 + yy if exp_year < 100 else exp_year, "postal-code": postal})
        return e

    def add_address(self, label: str, fields: dict) -> Entry:
        e = Entry(key=f"address:{label.lower()}", kind="address",
                  label=f"{label}: {fields.get('address-line1', '')[:3]}…, {fields.get('city', '')}")
        self._put(e, fields)
        return e

    def login_for(self, host: str) -> Entry | None:
        host = host.lower()
        best = None
        for e in self.entries("login"):
            if host == e.domain or host.endswith("." + e.domain):
                if best is None or len(e.domain) > len(best.domain):
                    best = e
        return best


# ---- CLI -------------------------------------------------------------------------------------------
def _ask(prompt: str, secret: bool = False, required: bool = True) -> str:
    while True:
        v = (getpass.getpass(prompt) if secret else input(prompt)).strip()
        if v or not required:
            return v


def cli(argv: list[str]) -> None:
    from .guards import luhn_ok

    v = Vault()
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        for e in v.entries():
            print(f"{e.key:32} {e.label}")
        if not v.entries():
            print("Vault is empty.")
    elif cmd == "add-login":
        domain = argv[1] if len(argv) > 1 else _ask("Site (e.g. amazon.com): ")
        e = v.add_login(domain, _ask("Username / email: "), _ask("Password (hidden): ", secret=True))
        print(f"Saved {e.key}: {e.label}")
    elif cmd == "add-card":
        name = _ask("Name on card: ")
        while not luhn_ok(number := _ask("Card number (hidden): ", secret=True)):
            print("That doesn't look like a valid card number; try again.")
        exp = _ask("Expiry MM/YY: ")
        mm, _, yy = exp.partition("/")
        postal = _ask("Billing ZIP (optional): ", required=False)
        e = v.add_card(name, number, int(mm), int(yy), postal)
        print(f"Saved {e.key}: {e.label}  (CVC is never stored; you'll be asked at checkout)")
    elif cmd == "add-address":
        label = argv[1] if len(argv) > 1 else _ask("Label (e.g. home): ")
        f = {"name": _ask("Full name: "), "address-line1": _ask("Address line 1: "),
             "address-line2": _ask("Address line 2 (optional): ", required=False), "city": _ask("City: "),
             "state": _ask("State (e.g. CA): "), "postal-code": _ask("ZIP: "),
             "country": _ask("Country [US]: ", required=False) or "US",
             "tel": _ask("Phone (optional): ", required=False), "email": _ask("Email (optional): ", required=False)}
        e = v.add_address(label, f)
        print(f"Saved {e.key}: {e.label}")
    elif cmd == "remove" and len(argv) > 1:
        print("Removed." if v.remove(argv[1]) else "No such entry.")
    else:
        print(__doc__)
        sys.exit(1)
