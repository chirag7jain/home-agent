#!/bin/bash
# Linux: start home-agent automatically when you log in to your desktop (it needs the desktop session for Chrome
# and the keyring, so this uses desktop autostart, not a system service). Remove with:
#   rm ~/.config/autostart/home-agent.desktop
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p ~/.config/autostart
cat > ~/.config/autostart/home-agent.desktop <<DESKTOP
[Desktop Entry]
Type=Application
Name=home-agent
Comment=Personal Claude assistant (Telegram)
Exec=/bin/sh -c 'sleep 15; exec "$DIR/run.sh" >> "\$HOME/.home-agent/autostart.log" 2>&1'
X-GNOME-Autostart-enabled=true
NoDisplay=true
DESKTOP
echo "Installed ~/.config/autostart/home-agent.desktop. It starts at your next login."
echo "Log: ~/.home-agent/autostart.log    Stop it now with: pkill -f 'python.* -m home_agent'"
