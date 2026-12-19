"""Human-in-the-loop: approval requests and questions, answered from your phone.

The transport (Telegram) is injected, so this module can be tested without it.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol

from .audit import audit
from .observer import record


class Transport(Protocol):
    async def send_approval(self, request_id: str, text: str, image_png: bytes | None) -> None: ...
    async def send_question(self, text: str, options: list[str] | None, image_png: bytes | None = None) -> None: ...
    async def send_text(self, text: str) -> None: ...


@dataclass
class _Pending:
    future: asyncio.Future
    text: str


class Broker:
    """One per chat. Holds pending approvals and the one open question."""

    def __init__(self, transport: Transport, timeout_s: int = 900, prefix: str = ""):
        self.transport = transport
        self.timeout_s = timeout_s
        self.prefix = prefix  # keeps approval ids unique across parallel tasks
        self.question_message_id = None  # the Telegram message that asked the open question
        self._approvals: dict[str, _Pending] = {}
        self._question: asyncio.Future | None = None
        self._ids = itertools.count(1)
        self.fyi = None  # async (text) -> None: tells the owner about approvals given by someone else

    # ---- approvals -------------------------------------------------------------------------------
    async def approve(self, title: str, detail: str, image_png: bytes | None = None) -> bool:
        request_id = f"{self.prefix}a{next(self._ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        text = f"⚠️ Approval needed: {title}\n\n{detail}\n\nApprove only if this is exactly what you want."
        self._approvals[request_id] = _Pending(fut, text)
        audit("approval_requested", id=request_id, title=title, detail=detail)
        await self.transport.send_approval(request_id, text, image_png)
        try:
            ok = bool(await asyncio.wait_for(fut, self.timeout_s))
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

    def resolve_approval(self, request_id: str, approved: bool) -> bool:
        pending = self._approvals.get(request_id)
        if not pending or pending.future.done():
            return False
        pending.future.set_result(approved)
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
