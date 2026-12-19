#!/bin/bash
# One-time setup for home-agent on macOS. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"

PY=""
for c in python3.14 /opt/homebrew/bin/python3.14 /usr/local/bin/python3.14 \
         /Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 14) else 1)'; then
    PY=$(command -v "$c"); break
  fi
done
if [ -z "$PY" ]; then echo "Python 3.14 not found. Install it with: brew install python@3.14  (then re-run)"; exit 1; fi
echo "==> Using $PY ($("$PY" --version))"

# Rebuild the venv if it was made with another Python version.
if [ -x .venv/bin/python ] && ! .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 14) else 1)'; then
  echo "==> Existing .venv is not Python 3.14; rebuilding it"
  mv .venv ".venv.old.$(date +%s)"
fi
[ -d .venv ] || "$PY" -m venv .venv
echo "==> Installing packages (a minute or two)"
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

mkdir -p ~/.home-agent && chmod 700 ~/.home-agent
[ -f ~/.home-agent/.env ] || { cp .env.example ~/.home-agent/.env; chmod 600 ~/.home-agent/.env; }
[ -f ~/.home-agent/config.yaml ] || cp config.example.yaml ~/.home-agent/config.yaml

CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
if [ -x "$CHROME" ]; then
  echo "==> Google Chrome found"
else
  echo "==> Chrome not found: installing Playwright's Chromium instead"
  .venv/bin/python -m playwright install chromium
  sed -i '' 's/^browser_channel: chrome/browser_channel: null/' ~/.home-agent/config.yaml
fi

echo "==> Running tests"
HOME_AGENT_TEST_CHROME="$CHROME" .venv/bin/python -m pytest -q tests || echo "!! Some tests failed (see above)"

echo
echo "==> Setup done. Next: fill in ~/.home-agent/.env (opening it now), then run ./run.sh"
open -e ~/.home-agent/.env
