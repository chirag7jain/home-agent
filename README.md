# home-agent

A Claude assistant that runs on your Mac at home and that you message from your phone on Telegram. It searches the
web, uses your own Chrome profile to book tickets, shop and fill in forms, controls desktop apps, manages your
Google Calendar and sets reminders. It remembers your preferences and the steps that worked last time. Before
anything pays, orders, books, submits, sends or deletes, it asks you on your phone, with a screenshot.

```
Phone (Telegram) ──► bot.py ──► agent.py ── Claude (tool runner)
                                   ├─ web_search            (server tool)
                                   ├─ browser   HomeBrowser (browser_toolset_20260801 → Playwright, your Chrome profile)
                                   ├─ computer  HomeDesktop (computer_toolset_20260801 → mss + pyautogui)
                                   ├─ memory    /memories/preferences.md, /memories/playbooks/*.md
                                   ├─ calendar  Google Calendar API
                                   └─ ask_user · human_handoff · request_otp · reminders
         ◄── approvals / questions / screenshots ── approvals.py (Broker)
```

## Setup (about 15 minutes)

1. **Install** (requires Python 3.14: `brew install python@3.14`)
   ```bash
   cd home-agent
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   python -m playwright install chromium     # only needed if you set browser_channel: null
   mkdir -p ~/.home-agent && cp .env.example ~/.home-agent/.env && cp config.example.yaml ~/.home-agent/config.yaml
   ```
2. **Telegram bot**: message @BotFather → `/newbot` → put the token in `.env`. Message @userinfobot for your
   numeric id → `TELEGRAM_USER_ID`. Only that id is ever served.
3. **Anthropic key** in `.env` (`ANTHROPIC_API_KEY`). Web search must be enabled for the org in the Console.
4. **macOS permissions** (for desktop control): System Settings → Privacy & Security → give the terminal (or the
   Python binary launchd runs) **Accessibility** and **Screen Recording**. Allow **Reminders** when prompted.
5. **Google Calendar** (optional): in Google Cloud Console create a project → enable *Google Calendar API* →
   OAuth consent screen (External, add yourself as a test user) → Credentials → *OAuth client ID* → *Desktop app*
   → download JSON to `~/.home-agent/google_client_secret.json`. Then run `python -m home_agent google-auth`.
6. **Run**: `python -m home_agent`. Send `/start` to your bot.
7. **Sign in once** to the sites you'll use: `/login amazon.com`, `/login fandango.com`, … These open in the agent's
   Chrome on the laptop. Sign in there and tick "keep me signed in". The profile lives in `~/.home-agent/browser-profile`.

   **About the agent's Chrome:** it's your installed Google Chrome, started as a normal app with its own profile
   (separate from your everyday one), and the agent attaches to it over Chrome's DevTools port on 127.0.0.1:9222.
   Chrome isn't in automation mode, so sites like Google let you sign in normally. It opens only when a task
   actually uses the browser (calendar, reminders and search-only questions never open it) and quits after
   `chrome_idle_close_min` (default 15) minutes unused; your own browsing in it counts as use. Sign-ins saved with
   "keep me signed in" survive. If an older agent Chrome is still open, the agent takes it over (or closes it if
   it can't), and it never touches your everyday Chrome. Other programs on your Mac could also reach that local port while it's open, so
   only run software you trust on this laptop. (`browser_mode: launch` in config.yaml brings back the old way.)
8. **Keep it running**: edit and load `deploy/com.chirag.homeagent.plist` (launchd). Stop the Mac from sleeping
   while it's plugged in (System Settings → Battery → Options → "Prevent automatic sleeping…").

## Logins, cards and addresses (never shown to Claude)

When a page needs a sign-in, card or address, the agent calls `secure_fill`. The code finds the fields (in every
frame, including payment iframes like Stripe), gets the values, fills them, masks them on screen, hides them in
`read_page`, and strips them from any page text the model reads. Claude only ever gets "filled username, password".

- **Logins**: from your Keychain vault (you approve each use on Telegram), or the bot asks you on Telegram. Your
  replies are deleted, and you can save the login to the Keychain. A saved login only fills on its own domain.
- **Cards**: only from the vault, so card numbers never travel over Telegram. The CVC is asked at checkout and never
  stored. The final "Place order" click still needs its own approval.
- **Addresses**: from the vault, with approval.

- **Captured as you type**: when you sign in or pay yourself in the agent's Chrome, the bot offers
  "💾 Save … to your Keychain?" with Save / Not now / Never for this site. It works with two-step sign-ins and
  card fields inside payment iframes. CVCs are never captured, nothing is saved without your tap
  (`capture_mode: auto` saves and tells you; `off` disables it), and the values go straight from the page into the
  Keychain, never to Claude.

Add entries at the laptop (macOS may ask once to allow Keychain access; choose "Always Allow"):
```bash
./run.sh vault add-login amazon.com
./run.sh vault add-card
./run.sh vault add-address home
./run.sh vault list
./run.sh vault remove card:visa-1111
```
Telegram bot chats aren't end-to-end encrypted, so for important accounts add the login with `vault add-login`
rather than sending it in the chat.

## Linux Mint (and other Debian/Ubuntu desktops)

```bash
sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt update     # Python 3.14 (required)
sudo apt install git python3.14 python3.14-venv python3.14-tk python3.14-dev gnome-keyring libsecret-1-0 bubblewrap chromium
git clone <your repo> && cd home-agent
./setup.sh            # requires Python 3.14; fill in ~/.home-agent/.env when it opens
./run.sh doctor
./run.sh
deploy/install-autostart-linux.sh    # optional: start at login
```
What differs from macOS:
- **Browser**: Google Chrome or Chromium, found automatically (`chrome_path` in config.yaml overrides).
- **Vault**: the system keyring (GNOME Keyring, unlocked when you log in) instead of the Keychain. View it with
  "Passwords and Keys".
- **Desktop control**: needs an X11 session, which is Mint's default. On Wayland the browser still works but
  desktop control doesn't.
- **Reminders**: Telegram only; there's no Apple Reminders copy.
- **Fixer sandbox**: bubblewrap instead of macOS's sandbox. If it can't run on your system the supervisor falls
  back to the empty-environment runner and says so in its log.
- **Start at login**: a desktop autostart entry, because the agent needs your desktop session for Chrome and the
  keyring. Run it from the desktop, not over plain ssh.

## Using it

Just describe the task: *"2 tickets for the 7pm Dune show at AMC Metreon Saturday, IMAX if it's within $10"*,
*"Reorder my usual coffee beans on Amazon"*, *"What's on my calendar Tuesday? Add dentist 3–4pm"*,
*"Remind me Monday 9am to book passport photos"*.

Commands: `/new` (fresh conversation), `/stop`, `/memory`, `/memory playbooks/amc.md`, `/forget <file>`,
`/reminders`, `/login <site>`.

## Parallel tasks

Send several requests and they run at the same time (up to `max_parallel_tasks`, default 3; more wait in a queue):
- Each task gets **its own tabs** in the same Chrome, so they don't interfere; pop-ups (checkout, sign-in windows)
  belong to the task that opened them. Desktop actions take turns, since there's one mouse.
- Every message is labelled with its task: `#2 · …`. When one task asks a question, just answer. When several
  are waiting, **swipe-reply** to the question you're answering. `/task <request>` starts a new task even while
  a question is open.
- `/tasks` shows what's running (with Stop buttons); `/stop 2` stops one, `/stop all` stops everything.
- Watch checks use a free slot only, so they never hold up your own tasks.
- When a task ends, its last tab stays open in Chrome so you can see where it finished.

## Watches (recurring checks)

Ask in plain words: *"Check AMC Metreon every 30 min for Saturday evening Dune IMAX tickets until Friday"*,
*"Every day at 9am, check if the Patagonia jacket is under $150"*. The agent sets up a watch:
- **Schedule**: every N minutes (minimum `watch_min_interval`, default 5) within active hours (default 07:00–23:30),
  and/or at fixed times each day, with an optional end date.
- **Each check** is a short run on `watch_model` (Sonnet by default) in its own tab. It's read-only: approvals are
  off, so it can't buy, sign in, submit or change anything. It uses matching playbooks to go straight to the
  right page, and checks only run when you don't have a task running.
- **Alerts**: 🎯 when what you're waiting for appears, and not again for the same result (`notify: change` or
  `every` if you prefer). Buttons: **🎟 Act on it** (a normal task with the usual approvals), **⏸ Pause**, **🛑 Stop**.
  You're also told if a watch fails 3 times in a row, and when it ends.
- `/watches` lists them with **Check now / Pause / Stop**.

Cost: every check is one model run, so a 30-minute watch is ~32 runs a day. Prefer daily times or longer intervals
where that's enough, and give watches an end date.

## Sharing the bot with someone

Add them in `~/.home-agent/config.yaml` and restart:
```yaml
shared_users:
  123456789: Rahul      # their numeric Telegram id (they can get it from @userinfobot)
```
They open your bot in Telegram (search its @username) and press Start. They get full access: your Chrome sign-ins,
saved cards and logins, calendar and memory, billed to your API key. They approve their own tasks, and you get an
"ℹ️ Rahul ✅ approved: …" message for every approval they answer. The agent knows who it's talking to and asks
them about their own preferences. Watches, reminders and conversations are per person; one task runs at a time.
Remove the line and restart to revoke access.

## Supervisor, self-fixing and /build

`./run.sh` starts a **supervisor** that runs the bot and restarts it if it crashes (`./run.sh run` starts just the bot).
- **Self-fixing**: when a new error lands in `~/.home-agent/logs/errors.log`, it makes a git worktree on a
  `fix/…` branch next to the project, runs **Claude Code** headless there (read/edit code and run the tests only:
  no web access, no bot token or other secrets in its environment), re-runs the tests itself, and sends you the
  summary, risk, files, test result and the diff on Telegram with **✅ Apply & restart / 🗑 Discard**.
- **/build**: `/build add an /orders command that lists my recent Amazon orders`, or just ask the agent for a new
  capability. Same pipeline: built on a branch, tested, sent for your OK. Only you (not shared users) can do this.
- **Applying**: waits until no task is running, merges the branch, reinstalls packages if `requirements.txt`
  changed, restarts the bot and checks it starts healthy. If not, it **rolls the code back** and restarts the
  previous version, and tells you.
- **Guard rails**: nothing is applied without your tap. A change can't edit the fixer itself, `githooks/`,
  `.gitignore` or `.env` (such changes are rejected). Changes to safety code (approvals, limits, masking, the
  browser gates…) are flagged ⚠️ so you read the diff. Network blips aren't treated as bugs. At most
  `fixer_max_per_day` automatic attempts a day, and the same error isn't retried for a while.
- **When the bot is crash-looping**, the supervisor stops restarting it, tries a fix, and answers the
  Apply/Discard buttons itself; send `/restart` to try again without a fix.
- `/fixes` re-sends anything waiting.

Setup: install Claude Code (`npm install -g @anthropic-ai/claude-code`) and run `claude` once to sign in
(or set `fixer_use_api_key: true` to bill your API key). The project must be a git repo with a first commit, and
applying needs no uncommitted edits to tracked files, so commit after you change code yourself.

## Intent check, remembered approvals, long tasks, search, doctor

- **Intent check** (`intent_check`): once a task has read outside content (a web page, search results), what the
  agent then tries is compared with what you asked. Opening a site you didn't mention, typing longer text, and
  every approval card are checked by a small model; a mismatch becomes an approval marked 🚩 with the reason. It
  is never applied silently and never remembered. If the checking model is unreachable, the normal rules apply.
- **Remembered approvals**: low-risk gated actions (a plain Submit / Next / Enter on a page with no total) offer
  **For this session** and **Always here** next to Approve / Decline. Anything with a total, on a checkout page,
  or labelled pay / buy / book / send / delete… always asks. `/allowed` lists them; `/allowed clear` forgets them.
- **Long tasks** (`compact_after_steps`, default 30): older steps and screenshots are summarized by the API so the
  task stays affordable and under the image limit.
- **Search**: every request and final reply is kept for a year in a full-text index (plain text, in
  `~/.home-agent/home_agent.db`). `/search sushi reservation`, or just ask ("what was that restaurant?").
- **Watch circuit breaker**: after 3 failed checks a watch pauses for 30 min, tries once, and doubles the pause
  (up to 6 h) while it keeps failing. You're told when it pauses and when it works again.
- **Doctor**: `./run.sh doctor` or `/doctor` checks Python and packages, settings, keys, Chrome, the Keychain,
  macOS permissions, git state, Claude Code, the bot process and Calendar, and says how to fix what's wrong.

## Safety model: checks in code, not just in the prompt

| What | How it's enforced |
|---|---|
| Pay / order / book / submit / send / delete in the browser | Before the click runs, the driver reads the element under it (button text, submit type, form). Commit actions need **your approval on Telegram**, with a screenshot and the order total read from the page. Enter in a non-search form is gated the same way. |
| Same, on the desktop | A separate small model call sees only a crop around the click point and answers COMMIT or SAFE. If the answer is COMMIT or unclear, you approve it. Enter/Return always needs approval. |
| Spending ceiling | A page total above `hard_max_purchase` is refused before you're even asked. |
| Card numbers, CVV, passwords | Typing a Luhn-valid card number, or into a password, card, CVV or code field, is refused. Pay with methods already saved on the site. |
| One-time codes | `request_otp`: you reply with the code. The bot deletes your message, and the code is typed straight into the focused field, only if the page is still on the same site. Claude never sees it and it's never logged. |
| CAPTCHAs | Not solved or bypassed by the agent. It spots them, refuses to click them, and calls `human_handoff`: you get a screenshot with a lettered grid on Telegram and solve it yourself by replying `click C4 D4`, `click C4/7` (finer spot), `type xk7p2`, `key enter`, `hold D6 5`, `drag B7 G7`, `shot`, then `done`. The code does exactly what you say and sends a fresh screenshot each step. Your replies are deleted and never reach Claude. You can also solve it at the laptop. |
| Prompt injection from pages | Page content is treated as data (system prompt), and the checks above hold even if the model is fooled. |
| Where it can browse | http(s) only; no `file:`/`javascript:`, localhost, private IPs or `.local`; plus your `blocked_domains`. This is checked on every request, not only `navigate`. |
| Calendar | Adding events to your own calendar runs freely. Inviting guests (it emails them) or deleting needs approval. |
| Memory | Refuses to store card numbers, passwords or codes. Plain Markdown you can read and edit. |
| Audit | Every navigation, click, approval, refusal and memory write is in `~/.home-agent/audit.jsonl` (codes are never written). |

Approvals time out after 15 minutes and count as declined. `/stop` declines everything pending.

## Memory and the observer (learning new scenarios)

`~/.home-agent/memory/memories/`:
- `preferences.md`: standing preferences you state ("aisle seats", "Dolby over IMAX"). Fill in the template.
- `playbooks/<scenario>.md` and `rules.md`: written by the **observer**, used only after you approve them.

How the observer works:
1. **Records** every action in a run: each browser and desktop action, with the page it was on and whether it
   worked, each search and tool call, every approval you gave or declined, and every answer. Secrets, filled
   values and card numbers are stripped as it records.
2. **Learns** after the task, in the background: a separate Claude call reviews the trace and drafts a new or
   updated playbook for the scenario (steps that worked, what failed and how it recovered, which choices are
   yours), plus rules taken only from your corrections: declined approvals, redirects, "no, I meant…", /stop.
3. **Asks you**: the draft arrives on Telegram with ✅ Save / 🗑 Discard. Nothing is used until you save it.
   `/drafts` re-sends any you skipped. The previous version of an updated playbook is kept in `memory/history/`.
4. **Feeds** the next run: at the start of each task, a small model picks the approved playbooks that fit
   (up to 3), and they go into the system prompt with your rules. Claude follows them but adapts when a site changes.

Traces of the last 100 runs are in `memory/traces/` (handy for debugging); per-playbook use and success counts are in
`memory/playbook_stats.json`. Trivial tasks with no actions or corrections aren't reviewed, so they cost nothing.

## A note on sites that restrict automation

The agent drives a normal, visible Chrome with your own sign-ins, at human speed, and hands CAPTCHAs to you.
It does not spoof fingerprints or evade bot detection. Some sites' terms (Amazon's among them) restrict
automated access, so automating your account there is at your own risk. Where a site offers an API or an MCP
server, prefer that (`mcp_servers` in config.yaml).

## Tests

`python -m pytest -q`. The browser tests drive a real headless Chrome through the SDK's toolset dispatch against
a local checkout page and a CAPTCHA page. Set `HOME_AGENT_TEST_CHROME` if Chrome isn't on your PATH
(e.g. `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"`).

## Files

```
home_agent/
  bot.py        Telegram front end, commands, approval buttons
  agent.py      Claude tool runner, custom tools (ask_user, human_handoff, request_otp, reminders, calendar)
  browser.py    shared Chrome (BrowserHost) + per-task tab lanes (browser toolset) + click/type/Enter gates
  desktop.py    computer toolset driver (mss/pyautogui) + click classifier gate
  guards.py     the deterministic checks (commit words, card numbers, sensitive fields, totals, URLs)
  approvals.py  approvals and questions over Telegram
  memory.py     memory tool with secret filter, seed files
  supervisor.py runs the bot, restarts it, self-fixes errors and builds /build requests (Claude Code, your OK)
  changes.py    hand-off files between the bot and the supervisor
  remote.py     phone remote control for steps you do yourself (CAPTCHAs): grid screenshots, your clicks/typing
  watches.py    recurring checks: schedule, read-only check runs, de-duplicated alerts
  intent.py     compares actions with your request once outside content was read
  doctor.py     setup checks for ./run.sh doctor and /doctor
  click_check.py second opinion for clicks on checkout pages
  capture.py    offers to save logins/cards you type yourself in the agent's Chrome
  observer.py   records each run, drafts playbooks/rules for approval, feeds approved ones into later runs
  secure_fill.py / vault.py   logins, cards, addresses filled without Claude seeing them (Keychain vault)
  gcal.py       Google Calendar
  reminders.py  SQLite reminders + Apple Reminders
  prompts.py    system prompt
```
