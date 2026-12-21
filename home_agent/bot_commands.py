"""The command list shown in Telegram's menu, /help, and the agent's prompt."""

# One list drives the Telegram "/" menu, /help, and what the agent says when asked about commands.
COMMANDS = [
    ("help", "", "Show this list of commands"),
    ("new", "", "Start a fresh conversation (memory files stay)"),
    ("tasks", "", "Running tasks, with a Stop button for each"),
    ("stop", "[n|all]", "Stop task #n (or the only one running, or all)"),
    ("task", "<request>", "Start a new task even while another task is waiting for your answer"),
    ("watches", "", "Recurring checks (tickets, prices…): check now, pause, stop"),
    ("reminders", "", "Upcoming reminders"),
    ("drafts", "", "Playbooks and rules the observer learned, waiting for Save / Discard"),
    ("memory", "[file]", "List memory files, or show one, e.g. /memory preferences.md"),
    ("forget", "<file>", "Delete a memory file, e.g. /forget playbooks/amc.md"),
    ("search", "<words>", "Search your past conversations with the agent"),
    ("allowed", "[clear]", "Actions you chose to always allow; 'clear' forgets them"),
    ("doctor", "", "Check the agent's setup: permissions, keys, Chrome, git, Claude Code"),
    ("build", "<change>", "Ask for a new capability or change; you approve the diff before it goes live"),
    ("fixes", "", "Fixes and changes waiting for Apply / Discard"),
    ("login", "<site>", "Open a site in the agent's Chrome to sign in at the laptop, e.g. /login amazon"),
]

LAPTOP_COMMANDS = [
    ("./run.sh", "start the agent (with the supervisor and self-fixer)"),
    ("./run.sh run", "start just the bot, without the supervisor"),
    ("./run.sh doctor", "check the setup and say what to fix"),
    ("./run.sh vault add-login <site>", "save a login to the Keychain / system keyring"),
    ("./run.sh vault add-card", "save a card (CVC is never stored)"),
    ("./run.sh vault add-address <label>", "save an address"),
    ("./run.sh vault list / remove <key>", "see or remove saved items"),
    ("./run.sh google-auth", "connect Google Calendar"),
]


def commands_text() -> str:
    lines = ["Commands"] + [f"/{c}{' ' + a if a else ''} – {d}" for c, a, d in COMMANDS]
    lines += ["", "At the laptop (in ~/projects/home-agent)"] + [f"{c} – {d}" for c, d in LAPTOP_COMMANDS]
    return "\n".join(lines)
