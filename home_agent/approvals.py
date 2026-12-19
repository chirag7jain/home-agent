"""Human-in-the-loop: approval requests and questions, answered from your phone.

The transport (Telegram) is injected, so this module can be tested without it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from pathlib import Path
from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol

from .audit import audit
from .observer import record


class Transport(Protocol):
    async def send_approval(self, request_id: str, text: str, image_png: bytes | None) -> None: ...
    async def send_question(self, text: str, options: list[str] | None, image_png: bytes | None = None) -> None: ...
    async def send_text(self, text: str) -> None: ...


class AllowStore:
    """Approvals you chose to remember: "for this session" (until restart) or "always" (saved to a file).
    Only low-risk actions are ever offered these choices; purchases and the like always ask."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.session: set[str] = set()

    def always(self) -> list[str]:
        if self.path and self.path.exists():
            return sorted(json.loads(self.path.read_text()))
        return []

    def allowed(self, key: str) -> bool:
        return key in self.session or key in self.always()

    def add(self, key: str, scope: str) -> None:
        if scope == "always" and self.path:
            self.path.write_text(json.dumps(sorted(set(self.always()) | {key}), indent=1))
        else:
            self.session.add(key)

    def clear(self) -> int:
        n = len(self.always()) + len(self.session)
        self.session.clear()
        if self.path and self.path.exists():
            self.path.unlink()
        return n


@dataclass
class _Pending:
    future: asyncio.Future
    text: str


class Broker:
    """One per chat. Holds pending approvals and the one open question."""

    def __init__(self, transport: Transport, timeout_s: int = 900, prefix: str = "", allow: AllowStore | None = None):
        self.transport = transport
        self.timeout_s = timeout_s
        self.prefix = prefix  # keeps approval ids unique across parallel tasks
        self.question_message_id = None  # the Telegram message that asked the open question
        self.allow = allow
        self.vet = None  # async (title, detail) -> warning | None: the intent check for this task
        self._approvals: dict[str, _Pending] = {}
        self._question: asyncio.Future | None = None
        self._ids = itertools.count(1)
        self.fyi = None  # async (text) -> None: tells the owner about approvals given by someone else

    # ---- approvals -------------------------------------------------------------------------------
    async def approve(self, title: str, detail: str, image_png: bytes | None = None,
                      remember_key: str | None = None) -> bool:
        """remember_key: set only for low-risk actions; offers "for this session" / "always here"."""
        warning = None
        if self.vet is not None:
            try:
                warning = await self.vet(title, detail)
            except Exception:
                warning = None
        if warning or self.allow is None:
            remember_key = None  # never remembered when it doesn't match the request
        if remember_key and self.allow.allowed(remember_key):
            audit("approval_remembered", key=remember_key)
            record("approval", title=title, detail=detail, approved=True, remembered=True)
            return True
        request_id = f"{self.prefix}a{next(self._ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        flag = f"🚩 This doesn't match what you asked for: {warning}\n\n" if warning else ""
        text = f"{flag}⚠️ Approval needed: {title}\n\n{detail}\n\nApprove only if this is exactly what you want."
        self._approvals[request_id] = _Pending(fut, text)
        audit("approval_requested", id=request_id, title=title, detail=detail, mismatch=warning)
        if remember_key:
            await self.transport.send_approval(request_id, text, image_png, remember=True)
        else:
            await self.transport.send_approval(request_id, text, image_png)
        try:
            answer = await asyncio.wait_for(fut, self.timeout_s)
            ok = bool(answer)
            if remember_key and answer in ("session", "always"):
                self.allow.add(remember_key, answer)
                audit("approval_scope_saved", key=remember_key, scope=answer)
        except asyncio.TimeoutError:
            ok = False
            await self.transport.send_text("⏱️ No answer, so I treated that as declined.")
        finally:
            self._approvals.pop(request_id, None)
        audit("approval_answered", id=request_id, approved=ok)
        record("approval", title=title, detail=detail, approved=ok)
        if self.fyi is not None:
            try:
                await self.fyi(f"{'✅ approved' if ok else '❌ declined'}: {title}\n{detail[:500]}")
            except Exception:
                pass
        return ok

    def resolve_approval(self, request_id: str, approved: bool, scope: str | None = None) -> bool:
        pending = self._approvals.get(request_id)
        if not pending or pending.future.done():
            return False
        pending.future.set_result((scope or True) if approved else False)
        return True

    # ---- questions -------------------------------------------------------------------------------
    async def ask(self, question: str, options: list[str] | None = None, image_png: bytes | None = None,
                  secret: bool = False) -> str:
        """secret=True: the reply is a one-time code. The bot deletes the user's message after reading it."""
        if self._question and not self._question.done():
            self._question.cancel()
        self._question = asyncio.get_running_loop().create_future()
        self.question_is_secret = secret
        self.question_message_id = await self.transport.send_question(question, options, image_png)
        try:
            answer = await asyncio.wait_for(self._question, self.timeout_s)
            record("question", question=question, options=options, answer="[secret]" if secret else answer)
            return answer
        except asyncio.TimeoutError:
            record("question", question=question, answer="(no answer)")
            return "(no answer from the user; stop and summarize where things stand)"
        finally:
            self._question = None
            self.question_is_secret = False

    question_is_secret = False

    def has_open_question(self) -> bool:
        return self._question is not None and not self._question.done()

    def answer(self, text: str) -> bool:
        if self.has_open_question():
            self._question.set_result(text)
            return True
        return False

    def cancel_all(self) -> None:
        for p in self._approvals.values():
            if not p.future.done():
                p.future.set_result(False)
        if self.has_open_question():
            self._question.set_result("(the user stopped the task)")


ApproveFn = Callable[[str, str, "bytes | None"], Awaitable[bool]]
