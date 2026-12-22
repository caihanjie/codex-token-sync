#!/usr/bin/env bash
set -euo pipefail

SRC_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
INSTALL_DIR="${CODEX_TOKEN_SYNC_DIR:-$HOME/.local/codex-token-sync}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/codex-token-sync"
SSH_TARGET="${CODEX_TOKEN_SYNC_SSH_TARGET:-5090}"
SSH_OPTIONS="${CODEX_TOKEN_SYNC_SSH_OPTIONS:--T -o BatchMode=yes -o ConnectTimeout=10}"
BROKER_CMD="${CODEX_TOKEN_SYNC_BROKER_CMD:-}"
TARGET_EMAILS="${CODEX_TOKEN_SYNC_EMAILS:-suixuan1128@gmail.com,wenjiawen0707@gmail.com,senzai2613@gmail.com}"
SYNC_GATE_SECONDS="${CODEX_TOKEN_SYNC_GATE_SECONDS:-259200}"
STRIP_REFRESH_TOKEN="${CODEX_TOKEN_SYNC_STRIP_REFRESH_TOKEN:-1}"
EXTRA_GLOBS="${CODEX_TOKEN_SYNC_EXTRA_GLOBS:-}"
INSTALL_TIMER=1
INSTALL_HOOK=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --ssh-target) shift; SSH_TARGET="$1" ;;
    --ssh-options) shift; SSH_OPTIONS="$1" ;;
    --broker-cmd) shift; BROKER_CMD="$1" ;;
    --emails) shift; TARGET_EMAILS="$1" ;;
    --gate-seconds) shift; SYNC_GATE_SECONDS="$1" ;;
    --extra-globs) shift; EXTRA_GLOBS="$1" ;;
    --keep-refresh-token) STRIP_REFRESH_TOKEN=0 ;;
    --no-timer) INSTALL_TIMER=0 ;;
    --no-hook) INSTALL_HOOK=0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

PYTHON=$(command -v python3 || true)
if [ -z "$PYTHON" ]; then
  echo "python3 is required" >&2
  exit 1
fi

mkdir -p "$INSTALL_DIR" "$STATE_DIR"
cp "$SRC_DIR/sync/codex-token-sync.py" "$INSTALL_DIR/codex-token-sync.py"
cp "$SRC_DIR/broker/codex-token-broker.py" "$INSTALL_DIR/codex-token-broker.py"
chmod +x "$INSTALL_DIR/codex-token-sync.py" "$INSTALL_DIR/codex-token-broker.py"
cat > "$INSTALL_DIR/refresh" <<EOF
#!/usr/bin/env bash
exec "$PYTHON" "$INSTALL_DIR/codex-token-sync.py" --refresh "\$@"
EOF
chmod +x "$INSTALL_DIR/refresh"
mkdir -p "$HOME/.local/bin"
ln -sf "$INSTALL_DIR/refresh" "$HOME/.local/bin/refresh"
echo "Installed command: $HOME/.local/bin/refresh"

cat > "$INSTALL_DIR/config" <<EOF
SSH_TARGET=$SSH_TARGET
SSH_OPTIONS=$SSH_OPTIONS
BROKER_CMD=$BROKER_CMD
BROKER_SCRIPT=$INSTALL_DIR/codex-token-broker.py
CLEAN_HISTORY=1
TARGET_EMAILS=$TARGET_EMAILS
SYNC_GATE_SECONDS=$SYNC_GATE_SECONDS
STRIP_REFRESH_TOKEN=$STRIP_REFRESH_TOKEN
EXTRA_AUTH_GLOBS=$EXTRA_GLOBS
EOF

echo "Installed: $INSTALL_DIR/codex-token-sync.py"
echo "Config:    $INSTALL_DIR/config"

if [ "$INSTALL_HOOK" -eq 1 ]; then
  for follow_dir in \
    "${ORCA_CODEX_FOLLOW_DIR:-}" \
    "$HOME/.local/orca-codex-follow" \
    "/mnt/data/hj/opt/orca-codex-follow"; do
    [ -n "$follow_dir" ] || continue
    if [ -d "$follow_dir/bin" ]; then
      cat > "$follow_dir/pre-exec-hook" <<EOF
#!/usr/bin/env bash
"$PYTHON" "$INSTALL_DIR/codex-token-sync.py" --once --quiet >/dev/null 2>&1 || true
EOF
      chmod +x "$follow_dir/pre-exec-hook"
      echo "Installed pre-exec hook: $follow_dir/pre-exec-hook"
    fi
  done
fi

if [ "$INSTALL_TIMER" -eq 1 ]; then
  if [ "$(uname -s)" = "Darwin" ]; then
    xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
    PLIST="$HOME/Library/LaunchAgents/com.caihanjie.codex-token-sync.plist"
    mkdir -p "$(dirname "$PLIST")"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.caihanjie.codex-token-sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml_escape "$PYTHON")</string>
    <string>$(xml_escape "$INSTALL_DIR/codex-token-sync.py")</string>
    <string>--once</string>
    <string>--quiet</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>86400</integer>
  <key>StandardOutPath</key><string>$(xml_escape "$STATE_DIR/launchd.out.log")</string>
  <key>StandardErrorPath</key><string>$(xml_escape "$STATE_DIR/launchd.err.log")</string>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "Installed launchd agent: $PLIST (daily)"
  else
    if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
      UNIT_DIR="$HOME/.config/systemd/user"
      mkdir -p "$UNIT_DIR"
      cat > "$UNIT_DIR/codex-token-sync.service" <<EOF
[Unit]
Description=Sync managed Codex tokens from 5090

[Service]
Type=oneshot
ExecStart=$PYTHON $INSTALL_DIR/codex-token-sync.py --once --quiet
EOF
      cat > "$UNIT_DIR/codex-token-sync.timer" <<EOF
[Unit]
Description=Periodic Codex token sync

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
EOF
      systemctl --user daemon-reload
      systemctl --user enable --now codex-token-sync.timer
      echo "Installed systemd user timer: codex-token-sync.timer (daily)"
    elif command -v crontab >/dev/null 2>&1; then
      LINE="0 4 * * * $PYTHON $INSTALL_DIR/codex-token-sync.py --once --quiet >> $STATE_DIR/cron.log 2>&1 # codex-token-sync"
      TMP=$(mktemp)
      (crontab -l 2>/dev/null | grep -v '# codex-token-sync' || true) > "$TMP"
      echo "$LINE" >> "$TMP"
      crontab "$TMP"
      rm -f "$TMP"
      echo "Installed crontab entry (daily 04:00)"
    else
      echo "Warning: no systemd --user or crontab found; relying on pre-exec hook only" >&2
    fi
  fi
fi

"$PYTHON" "$INSTALL_DIR/codex-token-sync.py" --sanitize-only --quiet >/dev/null 2>&1 || true
echo "Local refresh_token values for managed accounts (if any) were emptied without contacting $SSH_TARGET."

ensure_local_bin_in_path() {
  local rc candidate existing
  for candidate in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile"; do
    if [ -f "$candidate" ] && grep -q '\.local/bin' "$candidate" 2>/dev/null; then
      existing=1
      break
    fi
  done
  [ "${existing:-0}" = "1" ] && return 0
  case "$(basename "${SHELL:-bash}")" in
    zsh) rc="$HOME/.zshrc" ;;
    *) rc="$HOME/.bashrc"; if [ "$(uname -s)" = "Darwin" ] && [ -f "$HOME/.bash_profile" ]; then rc="$HOME/.bash_profile"; fi ;;
  esac
  [ -e "$rc" ] || touch "$rc"
  if ! grep -qF "# >>> codex-token-sync-path >>>" "$rc" 2>/dev/null; then
    printf '\n# >>> codex-token-sync-path >>>\nexport PATH="$HOME/.local/bin:$PATH"\n# <<< codex-token-sync-path <<<\n' >> "$rc"
    echo "Added ~/.local/bin to PATH in $rc"
  fi
}
ensure_local_bin_in_path

echo
echo "Checking SSH to $SSH_TARGET (read-only; nothing is installed on the remote host)..."
if ssh $SSH_OPTIONS "$SSH_TARGET" true >/dev/null 2>&1; then
  echo "SSH reachable. Broker script will be streamed over stdin on demand and nothing is left on $SSH_TARGET."
else
  echo "Warning: SSH check failed. Fix SSH access before local tokens near expiry." >&2
fi
echo "Commands:"
echo "  refresh             # refresh the currently enabled Orca account on 5090"
echo "  refresh <email>     # refresh a specific managed account on 5090"
echo "  $PYTHON $INSTALL_DIR/codex-token-sync.py --status"
echo "  $PYTHON $INSTALL_DIR/codex-token-sync.py --once --quiet   # fetch-only sync (daily timer)"
