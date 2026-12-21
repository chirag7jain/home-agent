#!/bin/bash
# One-time setup for home-agent on macOS or Linux (Linux Mint / Ubuntu / Debian). Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"
OS=$(uname -s)

# ---- Python: exactly 3.14, on every system ----
PY=""
for c in python3.14 /opt/homebrew/bin/python3.14 /usr/local/bin/python3.14 \
         /Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14 "$HOME/.local/bin/python3.14"; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 14) else 1)'; then
    PY=$(command -v "$c"); break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.14 not found. Install it, then re-run ./setup.sh:"
  if [ "$OS" = "Darwin" ]; then
    echo "    brew install python@3.14"
  else
    echo "    sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt update"
    echo "    sudo apt install python3.14 python3.14-venv python3.14-tk python3.14-dev"
  fi
  exit 1
fi
PYVER=3.14
echo "==> Using $PY ($("$PY" --version))"

# ---- Linux: system packages the Python packages need ----
if [ "$OS" = "Linux" ]; then
  MISSING=""
  "$PY" -c 'import venv, ensurepip' 2>/dev/null || MISSING="$MISSING python3.14-venv"
  "$PY" -c 'import tkinter' 2>/dev/null || MISSING="$MISSING python3.14-tk"
  command -v gnome-keyring-daemon >/dev/null 2>&1 || MISSING="$MISSING gnome-keyring"
  command -v bwrap >/dev/null 2>&1 || MISSING="$MISSING bubblewrap"
  command -v git >/dev/null 2>&1 || MISSING="$MISSING git"
  if [ -n "$MISSING" ]; then
    echo "==> Missing system packages. Run this, then re-run ./setup.sh:"
    echo "    sudo apt install$MISSING python3.14-dev libsecret-1-0"
    case "$MISSING" in *venv*|*git*) exit 1 ;; esac   # can't continue without these two
    echo "    (continuing without them for now)"
  fi
fi

# ---- Virtual environment (rebuilt if it was made with another Python version) ----
if [ -x .venv/bin/python ] && [ "$(.venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])')" != "$PYVER" ]; then
  echo "==> Existing .venv uses another Python version; rebuilding it"
  mv .venv ".venv.old.$(date +%s)"
fi
[ -d .venv ] || "$PY" -m venv .venv
echo "==> Installing packages (a minute or two)"
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

mkdir -p ~/.home-agent && chmod 700 ~/.home-agent
[ -f ~/.home-agent/.env ] || { cp .env.example ~/.home-agent/.env; chmod 600 ~/.home-agent/.env; }
[ -f ~/.home-agent/config.yaml ] || cp config.example.yaml ~/.home-agent/config.yaml
chmod +x run.sh githooks/pre-commit 2>/dev/null || true

# ---- Chrome ----
CHROME=""
if [ "$OS" = "Darwin" ]; then
  [ -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ] && CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
else
  for c in google-chrome google-chrome-stable chromium chromium-browser brave-browser; do
    if command -v "$c" >/dev/null 2>&1; then CHROME=$(command -v "$c"); break; fi
  done
fi
if [ -n "$CHROME" ]; then
  echo "==> Browser found: $CHROME"
else
  echo "==> No Chrome or Chromium found."
  if [ "$OS" = "Linux" ]; then echo "    Install one: sudo apt install chromium   (or Google Chrome from google.com/chrome)"
  else echo "    Install Google Chrome from google.com/chrome"; fi
  echo "    Then re-run ./setup.sh. (The tests that need a browser are skipped for now.)"
fi

echo "==> Running tests"
HOME_AGENT_TEST_CHROME="$CHROME" .venv/bin/python -m pytest -q tests || echo "!! Some tests failed (see above)"

echo
echo "==> Setup done. Next: fill in ~/.home-agent/.env (opening it now), then run ./run.sh doctor and ./run.sh"
if [ "$OS" = "Darwin" ]; then open -e ~/.home-agent/.env
elif command -v xdg-open >/dev/null 2>&1 && [ -n "${DISPLAY:-}" ]; then xdg-open ~/.home-agent/.env >/dev/null 2>&1 &
else echo "    Edit it with: nano ~/.home-agent/.env"; fi
