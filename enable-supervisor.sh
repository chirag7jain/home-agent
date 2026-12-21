#!/bin/bash
# One-time switch-on for the supervisor + self-fixer. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"

# 1. Claude Code (writes the fixes)
if ! command -v claude >/dev/null 2>&1; then
  if ! command -v npm >/dev/null 2>&1; then
    echo "Claude Code needs Node.js first: brew install node (macOS) or sudo apt install nodejs npm (Linux), then re-run"; exit 1
  fi
  echo "==> Installing Claude Code"
  npm install -g @anthropic-ai/claude-code
fi
echo "==> Claude Code $(claude --version 2>/dev/null | head -1)"
if ! claude -p "Reply with just: ok" --max-turns 1 >/dev/null 2>&1; then
  echo "==> Sign in to Claude Code: follow the prompts (a browser window opens). When you're signed in, type /exit."
  claude
fi

# 2. Git: fixes are applied as git commits
[ -d .git ] || git init -q -b main
git config core.hooksPath githooks               # secret check before every commit
NAME_OPTS=()
git config user.email >/dev/null 2>&1 || NAME_OPTS=(-c "user.name=$(id -F 2>/dev/null || whoami)" -c "user.email=$(whoami)@localhost")
git add -A
if git diff --cached --quiet; then
  echo "==> Code already committed"
else
  git ${NAME_OPTS[@]+"${NAME_OPTS[@]}"} commit -q -m "home-agent: supervisor and self-fixer"
  echo "==> Committed the current code"
fi
git check-ignore -q .env && echo "==> .env is ignored (not committed)"

# 3. Stop a bot that's still running the old way
if pgrep -f "python.* -m home_agent" >/dev/null 2>&1; then
  echo "==> Stopping the running bot"
  pkill -f "python.* -m home_agent" || true
  sleep 3
fi

# 4. Start the supervisor (it starts the bot)
echo "==> Starting. Logs: ~/.home-agent/logs/   Stop with Ctrl-C."
exec ./run.sh
