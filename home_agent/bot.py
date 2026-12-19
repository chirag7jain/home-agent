"""Telegram front end. Only your Telegram user id is served; every other sender is ignored."""

from __future__ import annotations

import asyncio
import io
import itertools
import logging
import time
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.constants import ChatAction
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .agent import Agent
from .approvals import AllowStore, Broker
from .audit import audit, init_audit
from .browser import BrowserHost
from .config import load_settings
from .memory import forget_memory_file, list_memory, read_memory_file, seed_memory
from .reminders import ReminderStore

log = logging.getLogger("home_agent")


def normalize_site(arg: str) -> str:
    """'amazon' -> https://amazon.com, 'amazon.com' -> https://amazon.com, full URLs unchanged."""
    arg = arg.strip()
    if arg.lower().startswith(("http://", "https://")):
        return arg
    host, slash, rest = arg.partition("/")
    if "." not in host:
        host += ".com"
    return f"https://{host}{slash}{rest}"

from .bot_commands import COMMANDS, commands_text  # noqa: E402


HELP = """Send me a task in plain words, e.g.
• "Two tickets for Dune 3 at AMC Metreon Saturday evening, IMAX if possible"
• "Reorder the coffee beans I bought on Amazon last month"
• "What's on my calendar tomorrow? Add dentist Tue 3pm"
• "Check every 30 min for Saturday IMAX tickets until Friday"
• "Remind me to renew the passport photos on Monday 9am"

""" + commands_text()


@dataclass
class RunningTask:
    no: int
    chat_id: int
    title: str
    task: asyncio.Task
    broker: Broker
    started: float


class TelegramTransport:
    def __init__(self, app: Application, chat_id: int, tag: str = ""):
        self.app, self.chat_id, self.tag = app, chat_id, tag  # tag: "#3 · " so parallel tasks are told apart

    async def send_text(self, text: str) -> None:
        text = self.tag + text
        for i in range(0, len(text), 3900):
            await self.app.bot.send_message(self.chat_id, text[i : i + 3900])

    async def send_approval(self, request_id: str, text: str, image_png: bytes | None, remember: bool = False) -> None:
        text = self.tag + text
        rows = [[InlineKeyboardButton("✅ Approve", callback_data=f"ok:{request_id}"),
                 InlineKeyboardButton("❌ Decline", callback_data=f"no:{request_id}")]]
        if remember:  # low-risk actions only
            rows.append([InlineKeyboardButton("✅ For this session", callback_data=f"oks:{request_id}"),
                         InlineKeyboardButton("✅ Always here", callback_data=f"oka:{request_id}")])
        kb = InlineKeyboardMarkup(rows)
        if image_png:
            await self.app.bot.send_photo(self.chat_id, io.BytesIO(image_png), caption=text[:1000], reply_markup=kb)
        else:
            await self.app.bot.send_message(self.chat_id, text, reply_markup=kb)

    async def send_capture(self, capture_id: str, text: str) -> None:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("💾 Save", callback_data=f"cap:save:{capture_id}"),
                                    InlineKeyboardButton("Not now", callback_data=f"cap:skip:{capture_id}"),
                                    InlineKeyboardButton("Never here", callback_data=f"cap:never:{capture_id}")]])
        if text.startswith("💾 Saved"):
            kb = None
        await self.app.bot.send_message(self.chat_id, text, reply_markup=kb)

    async def send_draft(self, draft_id: str, text: str) -> None:
        text = self.tag + text
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data=f"dok:{draft_id}"),
                                    InlineKeyboardButton("🗑 Discard", callback_data=f"dno:{draft_id}")]])
        await self.app.bot.send_message(self.chat_id, text[:3900], reply_markup=kb)

    async def send_question(self, text: str, options: list[str] | None, image_png: bytes | None = None) -> int:
        markup = (ReplyKeyboardMarkup([[o] for o in options[:6]], one_time_keyboard=True, resize_keyboard=True)
                  if options else ReplyKeyboardRemove())
        text = self.tag + "❓ " + text
        if image_png:
            m = await self.app.bot.send_photo(self.chat_id, io.BytesIO(image_png), caption=text[:1000],
                                              reply_markup=markup)
        else:
            m = await self.app.bot.send_message(self.chat_id, text, reply_markup=markup)
        return m.message_id


class Bot:
    def __init__(self):
        self.s = load_settings()
        init_audit(self.s.audit_log)
        seed_memory(self.s.memory_dir)
        self.reminders = ReminderStore(self.s.db_path, self.s.timezone)
        self.host = BrowserHost(self.s)  # one Chrome; each task gets its own tabs
        self.desktop = None
        if self.s.enable_desktop:
            try:
                from .desktop import HomeDesktop

                self.desktop = HomeDesktop(self.s)
            except Exception as e:  # no display / permissions not granted yet
                log.warning("Desktop control disabled: %s", e)
        from .watches import WatchRunner, WatchStore

        self.watches = WatchStore(self.s.db_path, self.s.timezone)
        from .changes import Changes
        from .config import HOME_DIR as _HOME

        self.changes = Changes(_HOME)
        self.agent = Agent(self.s, self.host, self.desktop, self.reminders, self.watches, self.changes)
        from .capture import CaptureManager
        from .config import HOME_DIR

        self.capture = CaptureManager(self.agent.vault, self.s.capture_mode, HOME_DIR / "capture_never.json",
                                      self.host.secrets, self.s.allow_local_urls)
        self.host.capture = self.capture
        self.app = (Application.builder().token(self.s.telegram_bot_token).concurrent_updates(True)
                    .post_init(self._post_init).post_shutdown(self._post_shutdown).build())
        self.brokers: dict[int, Broker] = {}
        self.allow = AllowStore(_HOME / "always_allow.json")
        self.running: dict[int, RunningTask] = {}  # task number -> task
        self._task_no = itertools.count(1)
        self.slots = asyncio.Semaphore(max(1, self.s.max_parallel_tasks))
        self._checks = 0

        async def counted_check(w):
            self._checks += 1
            self._report_load()
            try:
                return await self.agent.run_check(w)
            finally:
                self._checks -= 1
                self._report_load()

        self.watch_runner = WatchRunner(self.watches, counted_check, self._watch_alert, self.slots)

        self.allowed = {self.s.telegram_user_id, *self.s.shared_users}
        owner = filters.User(user_id=sorted(self.allowed))  # "owner" filter = everyone allowed to use the bot
        a = self.app.add_handler
        a(CommandHandler(["start", "help", "commands"], self.cmd_help, filters=owner))
        a(CommandHandler("new", self.cmd_new, filters=owner))
        a(CommandHandler("stop", self.cmd_stop, filters=owner))
        a(CommandHandler("tasks", self.cmd_tasks, filters=owner))
        a(CommandHandler("task", self.cmd_task, filters=owner))
        a(CommandHandler("build", self.cmd_build, filters=filters.User(user_id=self.s.telegram_user_id)))
        a(CommandHandler("fixes", self.cmd_fixes, filters=owner))
        a(CommandHandler("search", self.cmd_search, filters=owner))
        a(CommandHandler("allowed", self.cmd_allowed, filters=owner))
        a(CommandHandler("doctor", self.cmd_doctor, filters=filters.User(user_id=self.s.telegram_user_id)))
        a(CommandHandler("memory", self.cmd_memory, filters=owner))
        a(CommandHandler("forget", self.cmd_forget, filters=owner))
        a(CommandHandler("reminders", self.cmd_reminders, filters=owner))
        a(CommandHandler("drafts", self.cmd_drafts, filters=owner))
        a(CommandHandler("watches", self.cmd_watches, filters=owner))
        a(CommandHandler("login", self.cmd_login, filters=owner))
        a(CallbackQueryHandler(self.on_button))
        self.app.add_error_handler(self.on_error)
        a(MessageHandler(owner & filters.COMMAND, self.cmd_unknown))
        a(MessageHandler(owner & filters.TEXT & ~filters.COMMAND, self.on_text))

    # ---- lifecycle -------------------------------------------------------------------------------
    async def _post_init(self, app: Application) -> None:
        async def send(chat_id: int, text: str):
            await app.bot.send_message(chat_id, text)

        # A private chat's id is the user's id, so capture prompts can go out even before the first message.
        self.capture.notify = self.broker(self.s.telegram_user_id).transport.send_capture

        self._reminder_task = asyncio.create_task(self.reminders.run_loop(send))
        self._watch_task = asyncio.create_task(self.watch_runner.run_forever())
        self.changes.status(0)
        self.changes.ready()  # tells the supervisor this start went fine
        await app.bot.set_my_commands([(c, d[:256]) for c, _, d in COMMANDS])

    async def _post_shutdown(self, app: Application) -> None:
        self._reminder_task.cancel()
        self._watch_task.cancel()
        await self.host.close()

    def _make_broker(self, chat_id: int, tag: str = "", prefix: str = "") -> Broker:
        b = Broker(TelegramTransport(self.app, chat_id, tag), self.s.approval_timeout_s, prefix, self.allow)
        name = self.s.shared_users.get(chat_id)
        if name:  # a friend's chat: tell the owner about every approval they answer
            async def fyi(text: str, name=name) -> None:
                await self.app.bot.send_message(self.s.telegram_user_id, f"ℹ️ {name} {text}")
            b.fyi = fyi
        return b

    def broker(self, chat_id: int) -> Broker:
        """The chat's own broker, for things outside tasks (capture prompts, drafts)."""
        if chat_id not in self.brokers:
            self.brokers[chat_id] = self._make_broker(chat_id)
        return self.brokers[chat_id]

    def _report_load(self) -> None:
        """Tell the supervisor how much is running, so it only restarts when nothing is."""
        self.changes.status(len(self.running) + getattr(self, "_checks", 0))

    def speaker(self, chat_id: int) -> str | None:
        return self.s.shared_users.get(chat_id)

    # ---- messages --------------------------------------------------------------------------------
    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.message
        chat_id, text = update.effective_chat.id, msg.text
        mine = [r for r in self.running.values() if r.chat_id == chat_id]
        target = None
        if msg.reply_to_message is not None:  # a swipe-reply to a specific question
            rid = msg.reply_to_message.message_id
            target = next((r for r in mine if r.broker.question_message_id == rid and r.broker.has_open_question()), None)
        if target is None:
            waiting = [r for r in mine if r.broker.has_open_question()]
            if len(waiting) > 1:
                nums = ", ".join(f"#{r.no}" for r in waiting)
                await msg.reply_text(f"Tasks {nums} are each waiting for an answer. Reply to (swipe left on) the "
                                     "question you're answering. To start something new, use /task <request>.")
                return
            target = waiting[0] if waiting else None
        if target is not None:
            secret = target.broker.question_is_secret
            if target.broker.answer(text):
                if secret:  # don't leave a code or password sitting in the chat
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                await self.app.bot.send_message(chat_id, f"#{target.no} · 👍 Got it.", reply_markup=ReplyKeyboardRemove())
                return
        await self.start_task(chat_id, text)

    async def start_task(self, chat_id: int, text: str) -> None:
        no = next(self._task_no)
        broker = self._make_broker(chat_id, tag=f"#{no} · ", prefix=f"t{no}")
        title = " ".join(text.split())[:50]
        task = asyncio.create_task(self._run(no, chat_id, text, broker))
        self.running[no] = RunningTask(no, chat_id, title, task, broker, time.time())
        self._report_load()

        def finished(t: asyncio.Task, no=no) -> None:
            self.running.pop(no, None)
            self._report_load()
            if t.cancelled():  # stopped before it got going: _run never ran, so say so here
                asyncio.ensure_future(broker.transport.send_text("Stopped."))

        task.add_done_callback(finished)

    async def _run(self, no: int, chat_id: int, text: str, broker: Broker) -> None:
        try:
            if self.slots.locked():
                await broker.transport.send_text(f"⏳ Queued: {self.s.max_parallel_tasks} tasks are running. "
                                                 "Starts when one finishes (/tasks).")
            async with self.slots:
                await self.app.bot.send_chat_action(chat_id, ChatAction.TYPING)
                reply = await self.agent.run(chat_id, text, broker, broker.transport.send_text, self.speaker(chat_id))
                await broker.transport.send_text(reply)
        except asyncio.CancelledError:
            await broker.transport.send_text("Stopped.")
        except Exception as e:
            log.exception("task failed")
            audit("task_error", error=repr(e))
            await broker.transport.send_text(f"Something went wrong: {type(e).__name__}: {str(e)[:300]}")
        finally:
            self.running.pop(no, None)

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q.from_user.id not in self.allowed:
            await q.answer()
            return
        verb, _, request_id = (q.data or "").partition(":")
        if verb == "w":
            await self._watch_button(q, request_id)
            return
        if verb == "fix":
            action, _, pid = request_id.partition(":")
            if q.from_user.id != self.s.telegram_user_id:
                await q.answer("Only the owner can apply code changes.")
                return
            ok = self.changes.decide(pid, action)
            await q.answer(("Applying… I'll message you when it's back." if action == "apply" else "Discarding.")
                           if ok else "That one isn't waiting any more.")
            if ok:
                try:
                    await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton(
                        "⏳ applying" if action == "apply" else "🗑 discarded", callback_data="x")]]))
                except Exception:
                    pass
            return
        if verb == "tstop":
            r = self.running.get(int(request_id)) if request_id.isdigit() else None
            if r and r.chat_id == q.message.chat.id:
                r.broker.cancel_all()
                r.task.cancel()
            await q.answer("Stopping." if r else "Already finished.")
            return
        if verb == "cap":
            choice, _, cid = request_id.partition(":")
            msg = self.capture.answer(cid, choice)
            await q.answer(msg[:180])
            try:
                await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton(msg[:60], callback_data="x")]]))
            except Exception:
                pass
            return
        if verb in ("dok", "dno"):  # observer drafts: no waiting task, so they never expire
            obs = self.agent.observer
            msg = obs.apply(request_id) if verb == "dok" else obs.discard(request_id)
            await q.answer(msg[:180])
            try:
                await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton(msg[:60], callback_data="x")]]))
            except Exception:
                pass
            return
        yes = verb in ("ok", "oks", "oka")
        scope = {"oks": "session", "oka": "always"}.get(verb)
        ok = any(r.broker.resolve_approval(request_id, yes, scope) for r in list(self.running.values()))
        ok = ok or self.broker(q.message.chat.id).resolve_approval(request_id, yes, scope)
        await q.answer("Approved" if yes else "Declined")
        how = {"session": " for this session", "always": ", always here"}.get(scope, "")
        label = (f"✅ Approved{how}" if yes else "❌ Declined") if ok else "(expired)"
        try:
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data="x")]]))
        except Exception:
            pass

    # ---- commands --------------------------------------------------------------------------------
    async def on_error(self, update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Error while handling a Telegram update", exc_info=ctx.error)
        audit("handler_error", error=repr(ctx.error)[:300])

    async def cmd_unknown(self, update: Update, ctx) -> None:
        await update.message.reply_text("I don't know that command.\n\n" + commands_text())

    async def cmd_help(self, update: Update, ctx) -> None:
        await update.message.reply_text(HELP)

    async def cmd_new(self, update: Update, ctx) -> None:
        self.agent.reset(update.effective_chat.id)
        await update.message.reply_text("Fresh start. Memory files are kept.")

    async def cmd_stop(self, update: Update, ctx) -> None:
        chat_id = update.effective_chat.id
        mine = sorted((r for r in self.running.values() if r.chat_id == chat_id), key=lambda r: r.no)
        arg = (ctx.args[0].lstrip("#") if ctx.args else "").lower()
        if arg == "all":
            targets = mine
        elif arg.isdigit():
            targets = [r for r in mine if r.no == int(arg)]
        elif len(mine) == 1:
            targets = mine
        elif not mine:
            await update.message.reply_text("Nothing is running.")
            return
        else:
            await update.message.reply_text("Which one? " + ", ".join(f"/stop {r.no} ({r.title})" for r in mine)
                                            + " — or /stop all.")
            return
        if not targets:
            await update.message.reply_text("No such running task. /tasks lists them.")
        for r in targets:
            r.broker.cancel_all()
            r.task.cancel()

    async def cmd_tasks(self, update: Update, ctx) -> None:
        mine = sorted((r for r in self.running.values() if r.chat_id == update.effective_chat.id), key=lambda r: r.no)
        if not mine:
            await update.message.reply_text("Nothing is running.")
            return
        for r in mine:
            mins = int((time.time() - r.started) // 60)
            state = "waiting for your answer" if r.broker.has_open_question() else f"running {mins} min"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🛑 Stop #{r.no}", callback_data=f"tstop:{r.no}")]])
            await update.message.reply_text(f"#{r.no} · {r.title} ({state})", reply_markup=kb)

    async def cmd_search(self, update: Update, ctx) -> None:
        query = " ".join(ctx.args)
        if not query:
            await update.message.reply_text("Usage: /search <words>, e.g. /search sushi reservation")
            return
        hits = self.agent.history.search(update.effective_chat.id, query)
        text = "\n\n".join(f"{h['when']} · {h['who']}\n{h['text']}" for h in hits) or "Nothing found."
        await update.message.reply_text(text[:3900])

    async def cmd_allowed(self, update: Update, ctx) -> None:
        if ctx.args and ctx.args[0].lower() == "clear":
            await update.message.reply_text(f"Forgot {self.allow.clear()} remembered approval(s).")
            return
        items = [f"• always: {k.replace('|', ' · ')}" for k in self.allow.always()]
        items += [f"• this session: {k.replace('|', ' · ')}" for k in sorted(self.allow.session)]
        await update.message.reply_text("\n".join(items)[:3900] or "Nothing is remembered; every gated action asks.")

    async def cmd_doctor(self, update: Update, ctx) -> None:
        from .doctor import format_checks, run_checks

        await update.message.reply_text("Checking…")
        checks = await asyncio.to_thread(run_checks)
        await update.message.reply_text(format_checks(checks)[:3900])

    async def cmd_build(self, update: Update, ctx) -> None:
        text = " ".join(ctx.args)
        if not text:
            await update.message.reply_text("Usage: /build <the capability or change you want>, e.g. "
                                            "/build add a /orders command that lists my recent Amazon orders")
            return
        rid = self.changes.request_build(text)
        await update.message.reply_text(f"🏗 Queued change #{rid}. Claude Code will build it on a separate branch "
                                        "and run the tests; you'll get the diff with Apply & restart / Discard.")

    async def cmd_fixes(self, update: Update, ctx) -> None:
        items = self.changes.pending()
        if not items:
            await update.message.reply_text("No fixes or changes waiting.")
            return
        for d in items:
            if d["status"] == "queued":
                await update.message.reply_text(f"#{d['id']} queued: {d['summary'][:300]}")
                continue
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Apply & restart", callback_data=f"fix:apply:{d['id']}"),
                                        InlineKeyboardButton("🗑 Discard", callback_data=f"fix:discard:{d['id']}")]])
            tests = "✅ tests pass" if d.get("tests_ok") else "❌ tests fail"
            await update.message.reply_text(f"#{d['id']} ({tests}, risk {d.get('risk')}): {d.get('summary', '')[:600]}\n"
                                            f"Files: {', '.join(d.get('files', []))}", reply_markup=kb)

    async def cmd_task(self, update: Update, ctx) -> None:
        text = " ".join(ctx.args)
        if not text:
            await update.message.reply_text("Usage: /task <what you want done>")
            return
        await self.start_task(update.effective_chat.id, text)

    async def cmd_memory(self, update: Update, ctx) -> None:
        if ctx.args:
            body = read_memory_file(self.s.memory_dir, " ".join(ctx.args))
            await update.message.reply_text((body or "No such file.")[:3900])
        else:
            await update.message.reply_text(list_memory(self.s.memory_dir))

    async def cmd_forget(self, update: Update, ctx) -> None:
        rel = " ".join(ctx.args)
        ok = rel and forget_memory_file(self.s.memory_dir, rel)
        await update.message.reply_text("Deleted." if ok else "Usage: /forget playbooks/name.md")

    # ---- watches -----------------------------------------------------------------------------------
    def _watch_kb(self, w, alert: bool) -> InlineKeyboardMarkup:
        row = [InlineKeyboardButton("🎟 Act on it", callback_data=f"w:act:{w.id}")] if alert else \
              [InlineKeyboardButton("🔎 Check now", callback_data=f"w:now:{w.id}")]
        row.append(InlineKeyboardButton("▶️ Resume" if w.status == "paused" else "⏸ Pause",
                                        callback_data=f"w:{'resume' if w.status == 'paused' else 'pause'}:{w.id}"))
        row.append(InlineKeyboardButton("🛑 Stop", callback_data=f"w:stop:{w.id}"))
        return InlineKeyboardMarkup([row])

    async def _watch_alert(self, w, text: str) -> None:
        kb = self._watch_kb(w, alert=w.status == "active" and not text.startswith(("⚠️", "⏹")))
        await self.app.bot.send_message(w.chat_id, text[:3900], reply_markup=kb if w.status != "done" else None)

    async def _watch_button(self, q, data: str) -> None:
        action, _, wid = data.partition(":")
        w = self.watches.get(int(wid)) if wid.isdigit() else None
        if not w:
            await q.answer("That watch is gone.")
            return
        if action in ("pause", "resume", "stop"):
            w.status = {"pause": "paused", "resume": "active", "stop": "done"}[action]
            self.watches.save(w)
            await q.answer(f"Watch #{w.id} {w.status}.")
            try:
                await q.edit_message_reply_markup(None if w.status == "done" else self._watch_kb(w, alert=False))
            except Exception:
                pass
        elif action == "now":
            await q.answer("Checking…")
            asyncio.create_task(self.watch_runner.tick(force_id=w.id))
        elif action == "act":
            await q.answer("On it.")
            text = (f"Act on watch #{w.id} ({w.title}). What the check found: {w.last_summary}\n"
                    f"The original request: {w.check}\nDo it now (the usual approvals apply), "
                    "then ask me whether to stop the watch.")
            await self.start_task(w.chat_id, text)

    async def cmd_watches(self, update: Update, ctx) -> None:
        ws = self.watches.all(update.effective_chat.id)
        if not ws:
            await update.message.reply_text("No watches. Ask me, e.g. “check every 30 min for Saturday IMAX tickets "
                                            "at AMC Metreon until Friday”.")
            return
        for w in ws:
            last = f"\nLast: {w.last_summary[:300]}" if w.last_summary else ""
            await update.message.reply_text(w.describe(self.watches.tz) + last, reply_markup=self._watch_kb(w, False))

    async def cmd_drafts(self, update: Update, ctx) -> None:
        drafts = self.agent.observer.pending()
        if not drafts:
            await update.message.reply_text("No drafts waiting.")
            return
        t = self.broker(update.effective_chat.id).transport
        for d in drafts[-5:]:
            await t.send_draft(d["id"], self.agent.observer.describe(d))

    async def cmd_reminders(self, update: Update, ctx) -> None:
        rows = self.reminders.upcoming(update.effective_chat.id)
        await update.message.reply_text("\n".join(f"#{r} {d[:16]}: {t}" for r, d, t in rows) or "None.")

    async def cmd_login(self, update: Update, ctx) -> None:
        if not ctx.args:
            await update.message.reply_text("Usage: /login amazon.com")
            return
        url = normalize_site(ctx.args[0])
        from .guards import url_allowed

        ok, why = url_allowed(url, self.s.blocked_domains, self.s.allow_local_urls)
        if not ok:
            await update.message.reply_text(f"Blocked: {why}")
            return
        await self.host.start()
        self.host.touch()
        page = await self.host.ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            first = str(e).splitlines()[0]
            hint = " Check the address (e.g. /login amazon.com)." if "NAME_NOT_RESOLVED" in first else ""
            await update.message.reply_text(f"Couldn't open {url}: {first[:200]}.{hint}")
            return
        await update.message.reply_text(
            f"Opened {page.url} in the agent's Chrome on the laptop. Sign in there (tick 'keep me signed in'); "
            "the session is remembered for future tasks."
        )

    def run(self) -> None:
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)


def main() -> None:
    from .config import HOME_DIR
    from .logging_setup import setup_logging

    flt = setup_logging(HOME_DIR / "logs")
    try:
        bot = Bot()
    except SystemExit:
        raise
    except Exception:
        log.exception("Startup failed")
        raise
    flt.redact = bot.host.secrets.redact  # also strip anything filled or captured this session
    log.info("home-agent started; logs in %s", HOME_DIR / "logs")
    bot.run()
