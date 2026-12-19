"""The agent loop: one Claude run per request, using the SDK tool runner."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from anthropic import AsyncAnthropic, beta_async_tool

from . import gcal
from .approvals import Broker
from .audit import audit
from .browser import BrowserHost, HomeBrowser
from .click_check import make_click_check
from .intent import IntentGuard
from .memory import GuardedMemoryTool
from .observer import Observer, record, start_trace
from .prompts import system_prompt
from .reminders import ReminderStore, add_apple_reminder
from .remote import HELP as REMOTE_HELP
from .remote import RemoteControl, RemoteError
from .secure_fill import SecureFiller
from .vault import Vault
from .desktop_ctx import desktop_approver
from .watches import NOTIFY_MODES, WATCH_PROMPT, Watch, WatchStore

Notify = Callable[[str], Awaitable[None]]


class HistoryStore:
    """Recent conversation (text only) per chat, in SQLite, so follow-ups still make sense after a restart."""

    def __init__(self, db_path, keep: int = 20):
        self.keep = keep
        self.db = sqlite3.connect(str(db_path), check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, chat_id INTEGER, role TEXT,"
                        " content TEXT)")
        # Everything said, searchable (full-text), kept for `archive_days`.
        self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS archive USING fts5(content, chat_id UNINDEXED,"
                        " role UNINDEXED, ts UNINDEXED)")
        self.db.commit()
        self.archive_days = 365

    def search(self, chat_id: int, query: str, limit: int = 8) -> list[dict]:
        """Past messages matching the words in `query` (all words first, then any word), newest first."""
        words = re.findall(r"\w{2,}", query.lower())[:8]
        if not words:
            return []
        rows: list = []
        for joiner in (" AND ", " OR "):
            match = joiner.join(f'"{w}"*' for w in words)
            rows = self.db.execute(
                "SELECT ts, role, snippet(archive, 0, '', '', ' … ', 40) FROM archive WHERE archive MATCH ? "
                "AND chat_id = ? ORDER BY ts DESC LIMIT ?", (match, chat_id, limit)).fetchall()
            if rows:
                break
        return [{"when": time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts))), "who": role, "text": text}
                for ts, role, text in rows]

    def load(self, chat_id: int) -> list[dict]:
        rows = self.db.execute("SELECT role, content FROM history WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                               (chat_id, self.keep)).fetchall()
        return [{"role": r, "content": c} for r, c in reversed(rows)]

    def add(self, chat_id: int, user: str, assistant: str) -> None:
        self.db.executemany("INSERT INTO history (chat_id, role, content) VALUES (?, ?, ?)",
                            [(chat_id, "user", user), (chat_id, "assistant", assistant)])
        self.db.execute("DELETE FROM history WHERE chat_id=? AND id NOT IN (SELECT id FROM history WHERE chat_id=?"
                        " ORDER BY id DESC LIMIT ?)", (chat_id, chat_id, self.keep))
        now = time.time()
        self.db.executemany("INSERT INTO archive (content, chat_id, role, ts) VALUES (?, ?, ?, ?)",
                            [(user, chat_id, "you", now), (assistant, chat_id, "assistant", now + 0.001)])
        self.db.execute("DELETE FROM archive WHERE CAST(ts AS REAL) < ?", (now - self.archive_days * 86400,))
        self.db.commit()

    def clear(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM history WHERE chat_id=?", (chat_id,))
        self.db.commit()


class Agent:
    def __init__(self, settings, host: BrowserHost, desktop, reminders: ReminderStore,
                 watches: WatchStore | None = None, changes=None):
        self.s = settings
        self.client = AsyncAnthropic(api_key=settings.anthropic_api_key)
        self.host = host  # shared Chrome; each run gets its own lane (tabs)
        self.desktop = desktop
        self.reminders = reminders
        self.watches = watches
        self.changes = changes  # queue for code changes built by the supervisor
        self.memory = GuardedMemoryTool(settings.memory_dir)
        self.calendar = gcal.Calendar(settings.timezone) if gcal.available() else None
        self.history = HistoryStore(settings.db_path)  # survives restarts
        if host.click_check is None:
            host.click_check = make_click_check(self.client, settings.classifier_model)
        self.vault = Vault()
        self.observer = Observer(settings, self.client)
        self._learning: set[asyncio.Task] = set()
        if desktop is not None:
            desktop.before_capture = host.mask_all

    def reset(self, chat_id: int) -> None:
        self.history.clear(chat_id)

    def _function_tools(self, chat_id: int, broker: Broker, browser: HomeBrowser) -> list:
        store, s = self.reminders, self.s

        @beta_async_tool
        async def ask_user(question: str, options: list[str] | None = None) -> str:
            """Ask Chirag a question on his phone and wait for the answer. Use for choices that are his to make
            (pick a flight, seat, product), or when he must do something on the laptop (log in, 2FA, CAPTCHA).

            Args:
                question: The question, short and specific.
                options: Optional 2-4 answer choices shown as buttons; he can also type a free answer.
            """
            audit("ask_user", question=question)
            answer = await broker.ask(question, options)
            if browser.intent is not None:
                browser.intent.note(f"Asked: {question[:200]} / He answered: {answer[:200]}")
            return answer

        @beta_async_tool
        async def set_reminder(when: str, text: str) -> str:
            """Set a reminder that pings Chirag on Telegram at the given time (and adds it to Apple Reminders).

            Args:
                when: ISO 8601 date-time, e.g. 2026-12-20T09:00 (local time if no offset).
                text: What to remind him about.
            """
            try:
                rid, due = store.add(chat_id, when, text)
            except ValueError as e:
                return f"Error: {e}"
            extra = add_apple_reminder(text, due) if s.apple_reminders else ""
            audit("reminder_set", id=rid, due=due.isoformat())
            return f"Reminder #{rid} set for {due.strftime('%a %b %d, %I:%M %p')}. {extra}"

        @beta_async_tool
        async def list_reminders() -> str:
            """List Chirag's upcoming reminders."""
            rows = store.upcoming(chat_id)
            return "\n".join(f"#{r} {d}: {t}" for r, d, t in rows) or "No upcoming reminders."

        @beta_async_tool
        async def cancel_reminder(reminder_id: int) -> str:
            """Cancel an upcoming reminder by its number.

            Args:
                reminder_id: The number shown by list_reminders.
            """
            return "Cancelled." if store.cancel(chat_id, reminder_id) else "No such upcoming reminder."

        @beta_async_tool
        async def human_handoff(reason: str) -> str:
            """Hand the browser to Chirag for a step only a person should do: a CAPTCHA or "verify you're human"
            check, or an unusual security prompt. He solves it himself from his phone (he sees the screen and
            tells the system where to click or what to type) or at the laptop, then says done. You don't see what
            he does. Never try to solve, click or work around these checks yourself; call this right away.

            Args:
                reason: What he needs to do, e.g. "Solve the CAPTCHA on fandango.com".
            """
            page = browser.active_page()
            audit("handoff", reason=reason, url=page.url)
            rc = RemoteControl(page)
            png = await rc.shot()
            prompt = (f"{reason}\nPage: {page.url[:150]}\n\nSolve it from here: {REMOTE_HELP}\n"
                      "(Or do it in the agent's Chrome on the laptop, then reply done.)")
            reply, steps = "", 0
            for _ in range(60):  # Chirag drives; his replies go to the page, never to Claude
                reply = (await broker.ask(prompt, ["done", "shot", "skip"], png, secret=True)).strip()
                word = reply.lower()
                if word.startswith(("done", "skip")) or word.startswith("("):
                    break
                try:
                    line = await rc.run(reply)
                    steps += 1
                    await asyncio.sleep(0.8)
                except RemoteError as e:
                    line = f"⚠️ {e}"
                except Exception as e:
                    line = f"⚠️ That didn't work ({type(e).__name__}). Try again."
                png = await rc.shot()
                prompt = f"{line}. Next? (done when finished)"
            audit("handoff_end", url=page.url, remote_steps=steps)
            if reply.lower().startswith("skip") or reply.startswith("("):
                return "Chirag skipped this step (or didn't answer). Stop and tell him where things stand."
            if await browser.captcha_present():
                return "He said done, but a human check still shows. Take a screenshot; hand off again if needed."
            return "Chirag finished that step. Take a screenshot to see the current state and continue."

        @beta_async_tool
        async def request_otp(purpose: str) -> str:
            """Ask Chirag for a one-time verification code (SMS / email / authenticator) and type it into the
            focused field of the current page. You never see the code. Click the code field first.

            Args:
                purpose: Why the site wants it, e.g. "Sign in to united.com" or "Confirm card payment on amazon.com".
            """
            page = browser.active_page()
            host = (urlsplit(page.url).hostname or "").lower()
            focus = await browser.focused_field()
            if not focus or focus.get("tag") not in ("input", "textarea"):
                return "Click the code field first, then call request_otp again."
            audit("otp_requested", host=host, purpose=purpose)
            reply = (await broker.ask(
                f"🔐 {host} is asking for a one-time code.\nAgent says it's for: {purpose}\n\n"
                "Only reply with the code if you started this and the site is right. Reply 'no' to refuse.",
                None, await page.screenshot(type="png", scale="css"), secret=True,
            )).strip()
            if not re.fullmatch(r"[A-Za-z0-9-]{4,12}", reply) or reply.lower() == "no":
                audit("otp_refused", host=host)
                return "Chirag did not provide a code. Stop and ask what he wants to do."
            result = await browser.type_secret(host, reply)
            audit("otp_entered" if result.startswith("Code entered") else "otp_not_entered", host=host)
            return result + " Now submit the form if that is the next step."

        filler = SecureFiller(browser, self.vault, broker, self.s.allow_local_urls)

        @beta_async_tool
        async def secure_fill(kind: str, purpose: str) -> str:
            """Fill sign-in, payment-card or address fields on the current page without you seeing the values.
            The system finds the fields (including inside payment iframes), gets the values from Chirag's Keychain
            vault with his approval or by asking him on Telegram, fills them, and for logins submits the form.
            Use it whenever a page asks for a username/password, card details or a billing/shipping address.

            Args:
                kind: "login", "card" or "address".
                purpose: What this is for, shown to Chirag, e.g. "Sign in to fandango.com to buy tickets".
            """
            return await filler.fill(kind.strip().lower(), purpose)

        tools = [ask_user, human_handoff, request_otp, secure_fill, set_reminder, list_reminders, cancel_reminder]
        tools += self._watch_tools(chat_id)
        history_store = self.history

        @beta_async_tool
        async def search_history(query: str) -> str:
            """Search Chirag's past conversations with you (his requests and your final replies) by keywords.
            Use it when he refers to something from before that isn't in the current conversation.

            Args:
                query: A few keywords, e.g. "sushi restaurant reservation".
            """
            hits = history_store.search(chat_id, query)
            return "\n".join(f"[{h['when']}] {h['who']}: {h['text']}" for h in hits) or "Nothing found."

        tools.append(search_history)
        if self.changes is not None and chat_id == self.s.telegram_user_id:  # owner only
            changes = self.changes

            @beta_async_tool
            async def request_change(description: str) -> str:
                """Ask for a change to this assistant's own code: a new capability, command or behaviour change.
                Use it when Chirag asks you to add or change what you can do. It's built on a separate branch with
                tests, and he gets the diff on Telegram to approve before anything goes live.

                Args:
                    description: The change, in detail: what it should do, how he'll use it, any limits.
                """
                rid = changes.request_build(description)
                audit("change_requested", id=rid)
                return (f"Queued change #{rid}. Tell Chirag it's being built and he'll get the diff with "
                        "Apply & restart / Discard when it's ready.")

            tools.append(request_change)
        cal = self.calendar
        if cal is None:
            return tools

        @beta_async_tool
        async def list_events(start: str, end: str, query: str | None = None) -> str:
            """List events on Chirag's Google Calendar between two times.

            Args:
                start: ISO 8601 start, e.g. 2026-12-19T00:00
                end: ISO 8601 end.
                query: Optional text to match in event titles or details.
            """
            return await cal.list_events(start, end, query=query)

        @beta_async_tool
        async def free_slots(start: str, end: str, min_minutes: int = 30) -> str:
            """Find free time on Chirag's primary calendar.

            Args:
                start: ISO 8601 start of the window.
                end: ISO 8601 end of the window.
                min_minutes: Shortest slot worth listing.
            """
            return await cal.free_slots(start, end, min_minutes)

        @beta_async_tool
        async def create_event(summary: str, start: str, end: str, location: str | None = None,
                               description: str | None = None, attendees: list[str] | None = None) -> str:
            """Add an event to Chirag's Google Calendar. Inviting attendees emails them, so that asks him first.

            Args:
                summary: Event title.
                start: ISO 8601 start.
                end: ISO 8601 end.
                location: Optional place or address.
                description: Optional notes (confirmation numbers, links).
                attendees: Optional guest emails to invite.
            """
            if attendees:
                ok = await broker.approve("Send calendar invites",
                                          f"“{summary}” {start} → {end}\nInvites to: {', '.join(attendees)}", None)
                if not ok:
                    return "The user declined sending invites. Ask whether to add it without guests."
            audit("calendar_create", summary=summary, start=start, attendees=attendees)
            return await cal.create_event(summary, start, end, location, description, attendees)

        @beta_async_tool
        async def delete_event(event_id: str, summary: str) -> str:
            """Delete an event from Chirag's calendar (asks him first).

            Args:
                event_id: The id shown by list_events.
                summary: The event's title, shown to him in the approval.
            """
            if not await broker.approve("Delete calendar event", f"“{summary}” [id {event_id}]", None):
                return "The user declined. The event was kept."
            return await cal.delete_event(event_id)

        return tools + [list_events, free_slots, create_event, delete_event]

    def _watch_tools(self, chat_id: int) -> list:
        store, s = self.watches, self.s
        if store is None:
            return []

        @beta_async_tool
        async def create_watch(title: str, check: str, interval_minutes: int | None = None,
                               daily_at: list[str] | None = None, active_hours: str | None = None,
                               until: str | None = None, notify: str = "found") -> str:
            """Set up a recurring check, e.g. ticket or stock availability, a price drop, a booking slot. Each check
            is a short read-only run (it can't buy or submit); Chirag is alerted on Telegram and can tell you to act.
            Confirm the schedule with him if he didn't give one. Do a first check yourself now if it's quick.

            Args:
                title: Short name, e.g. "Dune IMAX at AMC Metreon, Sat evening".
                check: Exactly what to check and what counts as found, with sites, dates, formats, max price.
                interval_minutes: Check every N minutes (minimum set in config, usually 5).
                daily_at: And/or check at these local times each day, e.g. ["09:00", "18:00"].
                active_hours: For interval checks, local window like "07:00-23:30" (default).
                until: End date or date-time (ISO), e.g. "2026-12-26". Recommended.
                notify: "found" (when it's available and different from the last alert), "change" (any change),
                    or "every" (after every check).
            """
            if not interval_minutes and not daily_at:
                return "Give interval_minutes and/or daily_at."
            if interval_minutes and interval_minutes < s.watch_min_interval:
                return f"interval_minutes must be at least {s.watch_min_interval}."
            if notify not in NOTIFY_MODES:
                return f"notify must be one of {NOTIFY_MODES}."
            frm, _, to = (active_hours or "07:00-23:30").partition("-")
            w = store.add(Watch(None, chat_id, title, check, interval_minutes, daily_at or [], frm.strip() or "07:00",
                                to.strip() or "23:30", until, notify))
            per_day = (len(daily_at or []) + ((960 // interval_minutes) if interval_minutes else 0))
            audit("watch_created", id=w.id, title=title)
            return (f"Watch #{w.id} created: {w.describe(store.tz)}. About {per_day} checks a day. "
                    "He can manage it with /watches.")

        @beta_async_tool
        async def list_watches() -> str:
            """List Chirag's watches (recurring checks) and their last results."""
            ws = store.all(chat_id)
            return "\n".join(f"{w.describe(store.tz)}\n   last: {w.last_summary[:200] or '-'}" for w in ws) or "No watches."

        @beta_async_tool
        async def update_watch(watch_id: int, action: str) -> str:
            """Pause, resume or stop a watch.

            Args:
                watch_id: The watch number.
                action: "pause", "resume" or "stop".
            """
            w = store.get(watch_id)
            if not w or w.chat_id != chat_id:
                return "No such watch."
            w.status = {"pause": "paused", "resume": "active", "stop": "done"}.get(action, w.status)
            store.save(w)
            return f"Watch #{w.id} is now {w.status}."

        return [create_watch, list_watches, update_watch]

    async def run_check(self, w: Watch) -> dict:
        """One scheduled, read-only check for a watch. Returns the verdict from report_check."""
        async def refuse(title, detail, png):
            return False  # nobody to ask: anything that commits is refused

        browser = self.host.new_lane(refuse)  # its own tab, closed afterwards
        verdict: dict = {}

        @beta_async_tool
        async def report_check(found: bool, summary: str, fingerprint: str, url: str | None = None) -> str:
            """Report the result of this check. Call exactly once, at the end.

            Args:
                found: Whether what Chirag is waiting for is available / true now.
                summary: 1-3 short lines with the specifics.
                fingerprint: Short stable description of what's available, for de-duplicating alerts.
                url: Page to act on, if any.
            """
            verdict.update(found=found, summary=summary, fingerprint=fingerprint, url=url)
            return "Recorded. You're done."

        previous = f"\nLast check said: {w.last_summary}" if w.last_summary else ""
        task = f"Watch #{w.id}: {w.title}\nCheck: {w.check}{previous}"
        slugs = await self.observer.select(task)
        system = (system_prompt(self.s.timezone, False, self.calendar is not None) + WATCH_PROMPT
                  + ("\n\n# What you've learned before\n" + self.observer.context_block(slugs) if slugs else ""))
        try:
            runner = self.client.beta.messages.tool_runner(
                model=self.s.watch_model, max_tokens=4096, max_iterations=30, system=system,
                tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 4},
                       browser, report_check],
                messages=[{"role": "user", "content": task}],
            )
            async for _ in runner:
                if verdict:
                    break
        finally:
            await self._close_lane(browser, keep_tab=False)
        return verdict or {"error": "the check ended without reporting a result"}

    async def run(self, chat_id: int, text: str, broker: Broker, notify: Notify, speaker: str | None = None) -> str:
        browser = self.host.new_lane(broker.approve)  # this task's own tabs; Chrome opens on first use
        try:
            return await self._run(chat_id, text, broker, notify, speaker, browser)
        finally:  # always release the lane, however the task ends
            await self._close_lane(browser, keep_tab=True)

    async def _run(self, chat_id: int, text: str, broker: Broker, notify: Notify, speaker: str | None,
                   browser: HomeBrowser) -> str:
        # Intent check: once outside content has been read, actions are compared with this request.
        guard = IntentGuard(self.client, self.s.classifier_model, text) if self.s.intent_check else None
        browser.intent = guard
        if guard is not None:
            broker.vet = guard.vet
        if self.desktop is not None:
            desktop_approver.set(broker.approve)  # desktop clicks in this task ask this task's chat

        tools: list = [
            {"type": "web_search_20250305", "name": "web_search", "max_uses": 8,
             "user_location": {"type": "approximate", "city": "San Francisco", "region": "California",
                               "country": "US", "timezone": self.s.timezone}},
            self.memory,
            browser,
            *self._function_tools(chat_id, broker, browser),
        ]
        if self.desktop is not None:
            tools.append(self.desktop)

        extra = {}
        if self.s.mcp_servers:
            extra["mcp_servers"] = self.s.mcp_servers
            extra["betas"] = ["mcp-client-2025-11-20"]
            tools += [{"type": "mcp_toolset", "mcp_server_name": m["name"]} for m in self.s.mcp_servers]

        history = self.history.load(chat_id)
        messages = history + [{"role": "user", "content": text}]
        audit("task_start", chat=chat_id, text=text)

        # Observer: start recording, and feed in approved rules + playbooks that match this task.
        trace = start_trace(text, history[-2:], self.host.secrets)
        trace.playbooks_used = await self.observer.select(text)
        learned = self.observer.context_block(trace.playbooks_used)
        system = system_prompt(self.s.timezone, self.desktop is not None, self.calendar is not None, speaker)
        if learned:
            system += "\n\n# What you've learned before\n" + learned
            if guard is not None:
                guard.context = learned
        betas = list(extra.pop("betas", []))
        if self.s.compact_after_steps:
            betas.append("compact-2026-09-04")
        if betas:
            extra["betas"] = betas

        runner = self.client.beta.messages.tool_runner(
            model=self.s.model,
            max_tokens=self.s.max_tokens,
            max_iterations=self.s.max_iterations,
            system=system,
            tools=tools,
            messages=messages,
            cache_control={"type": "ephemeral"},  # reuse the prompt, tools and earlier steps between turns
            **extra,
        )
        final_text, last_note, steps = "", 0.0, 0
        try:
            async for message in runner:
                if message.stop_reason == "compaction":
                    audit("context_compacted", steps=steps)
                    continue
                texts = [b.text for b in message.content if b.type == "text" and b.text.strip()]
                calls = [f"{getattr(b, 'toolset_name', None) or ''}:{b.name}" for b in message.content
                         if b.type in ("tool_use", "server_tool_use")]
                if calls:
                    audit("model_calls", calls=calls)
                for b in message.content:  # browser/computer calls are recorded by the drivers themselves
                    if b.type == "server_tool_use":
                        record("search", tool=b.name, input=b.input)
                        if guard is not None:
                            guard.taint()  # search results are outside content too
                    elif b.type == "tool_use" and not getattr(b, "toolset_name", None):
                        record("tool", tool=b.name, input=b.input if b.name != "memory" else
                               {"command": b.input.get("command"), "path": b.input.get("path")})
                if texts:
                    record("thought", text=texts[-1][:300])
                if message.stop_reason == "tool_use":
                    steps += 1
                    if self.s.compact_after_steps and steps % self.s.compact_after_steps == 0:
                        try:  # long task: have the older steps (and their screenshots) summarized
                            runner.compact_before_next_turn()
                        except Exception as e:
                            audit("compaction_unavailable", error=repr(e)[:200])
                    if texts and time.monotonic() - last_note > 20:  # occasional progress, not a stream
                        await notify("… " + texts[-1][:300])
                        last_note = time.monotonic()
                else:
                    final_text = "\n".join(texts)
        except asyncio.CancelledError:
            trace.add("correction", text="Chirag stopped the task with /stop before it finished.")
            self._learn_later(trace, "(stopped by Chirag)", broker)
            raise

        final_text = final_text or "Done."
        self._learn_later(trace, final_text, broker)
        # Keep text-only history so follow-ups ("the 7pm one") work without carrying old screenshots.
        self.history.add(chat_id, text, final_text)
        audit("task_end", chat=chat_id, reply=final_text[:500])
        return final_text

    @staticmethod
    async def _close_lane(browser: HomeBrowser, keep_tab: bool) -> None:
        if not keep_tab:
            for page in list(browser._tabs.values()):
                try:
                    await page.close()
                except Exception:
                    pass
        try:
            await browser.close()
        except Exception:
            pass

    def _learn_later(self, trace, final_text: str, broker: Broker) -> None:
        """Learn in the background, after the reply, then send any draft for approval."""

        async def go():
            draft = await self.observer.learn(trace, final_text)
            if draft and hasattr(broker.transport, "send_draft"):
                await broker.transport.send_draft(draft["id"], self.observer.describe(draft))

        task = asyncio.create_task(go())
        self._learning.add(task)
        task.add_done_callback(self._learning.discard)
