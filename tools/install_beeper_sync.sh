#!/bin/bash
# Sets up the Beeper ↔ productseeding.app helper on this Mac.
#
#   bash tools/install_beeper_sync.sh            install + configure (asks for your Beeper token)
#   bash tools/install_beeper_sync.sh --enable   start syncing every 2 minutes (after the check passes)
#   bash tools/install_beeper_sync.sh --disable  stop the schedule
#   bash tools/install_beeper_sync.sh --enable-history   nightly 3:30am check of old @gravel DMs on the USB phone
#   bash tools/install_beeper_sync.sh --disable-history
#
# Secrets stay on this Mac in ~/.config/productseeding/beeper.env (readable only by you).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOME_DIR="$HOME/.local/share/productseeding-beeper"
CONF_DIR="$HOME/.config/productseeding"
ENV_FILE="$CONF_DIR/beeper.env"
LABEL="app.productseeding.beeper-sync"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/productseeding-beeper.log"
PY="$HOME_DIR/venv/bin/python"

HLABEL="app.productseeding.phone-history"
HPLIST="$HOME/Library/LaunchAgents/$HLABEL.plist"
HLOG="$HOME/Library/Logs/productseeding-phone-history.log"

if [[ "${1:-}" == "--enable-history" ]]; then
  # Nightly at 3:30am: check @gravel's past DMs on the USB phone for newly added creators.
  [[ -x "$PY" ]] || { echo "Run without arguments first."; exit 1; }
  cp "$HERE/phone_history.py" "$HOME_DIR/phone_history.py"
  cat > "$HPLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$HLABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$HOME_DIR/phone_history.py</string></array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>30</integer></dict>
  <key>StandardOutPath</key><string>$HLOG</string>
  <key>StandardErrorPath</key><string>$HLOG</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/$HLABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$HPLIST"
  echo "Nightly phone history check on (3:30am). Log: $HLOG"
  exit 0
fi

if [[ "${1:-}" == "--disable-history" ]]; then
  launchctl bootout "gui/$(id -u)/$HLABEL" 2>/dev/null || true
  rm -f "$HPLIST"
  echo "Nightly phone history check off."
  exit 0
fi

if [[ "${1:-}" == "--disable" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Stopped. (Config kept in $ENV_FILE)"
  exit 0
fi

if [[ "${1:-}" == "--enable" ]]; then
  [[ -x "$PY" ]] || { echo "Run without --enable first."; exit 1; }
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>$HOME_DIR/beeper_sync.py</string>
  </array>
  <key>StartInterval</key><integer>120</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "Syncing every 2 minutes. Log: $LOG"
  exit 0
fi

echo "== Installing helper to $HOME_DIR"
mkdir -p "$HOME_DIR" "$CONF_DIR"
chmod 700 "$CONF_DIR"
cp "$HERE/beeper_sync.py" "$HOME_DIR/beeper_sync.py"
cp "$HERE/shipping_digest.py" "$HOME_DIR/shipping_digest.py"
if command -v uv >/dev/null; then
  [[ -x "$PY" ]] || uv venv -q -p 3.12 "$HOME_DIR/venv"
  uv pip install -q -p "$PY" "beeper_desktop_api>=6,<7"
else
  [[ -x "$PY" ]] || python3 -m venv "$HOME_DIR/venv"
  "$PY" -m pip install -q "beeper_desktop_api>=6,<7"
fi

if [[ -f "$ENV_FILE" ]] && grep -q '^BEEPER_ACCESS_TOKEN=.\+' "$ENV_FILE"; then
  echo "== Config already exists at $ENV_FILE (delete it to start over)."
else
  echo
  echo "== Beeper access token"
  echo "   In Beeper Desktop: Settings → Integrations → Approved connections → +"
  echo "   Give it read AND write access, then copy the token."
  read -r -s -p "   Paste the token here (input is hidden), then press Enter: " TOKEN
  echo
  [[ -n "$TOKEN" ]] || { echo "No token entered."; exit 1; }
  SECRET="$(openssl rand -hex 32)"
  umask 077
  printf 'BEEPER_ACCESS_TOKEN=%s\nSYNC_SECRET=%s\nAPP_URL=https://www.productseeding.app\n' "$TOKEN" "$SECRET" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  printf '%s' "$SECRET" | pbcopy
  unset TOKEN SECRET
  echo
  echo "== Sync key generated and COPIED TO YOUR CLIPBOARD."
  echo "   Now in Railway → your web service → Variables → New Variable:"
  echo "     name:  SYNC_SECRET"
  echo "     value: paste (Cmd+V)"
  echo "   Railway redeploys automatically (about a minute)."
fi
echo
echo "Then test with:   $PY $HOME_DIR/beeper_sync.py --check"
