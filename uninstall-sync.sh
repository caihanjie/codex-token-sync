#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${CODEX_TOKEN_SYNC_DIR:-$HOME/.local/codex-token-sync}"

if [ "$(uname -s)" = "Darwin" ]; then
  PLIST="$HOME/Library/LaunchAgents/com.caihanjie.codex-token-sync.plist"
  launchctl bootout "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 || true
  rm -f "$PLIST"
  echo "Removed launchd agent"
else
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    systemctl --user disable --now codex-token-sync.timer >/dev/null 2>&1 || true
    rm -f "$HOME/.config/systemd/user/codex-token-sync.service" "$HOME/.config/systemd/user/codex-token-sync.timer"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    echo "Removed systemd user timer"
  elif command -v crontab >/dev/null 2>&1; then
    TMP=$(mktemp)
    (crontab -l 2>/dev/null | grep -v '# codex-token-sync' || true) > "$TMP"
    crontab "$TMP"
    rm -f "$TMP"
    echo "Removed crontab entry"
  fi
fi

for follow_dir in \
  "${ORCA_CODEX_FOLLOW_DIR:-}" \
  "$HOME/.local/orca-codex-follow" \
  "/mnt/data/hj/opt/orca-codex-follow"; do
  [ -n "$follow_dir" ] || continue
  rm -f "$follow_dir/pre-exec-hook"
done

rm -f "$HOME/.local/bin/refresh"
for rc in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile"; do
  [ -f "$rc" ] || continue
  if grep -qF "# >>> codex-token-sync-path >>>" "$rc"; then
    TMP=$(mktemp)
    awk -v start="# >>> codex-token-sync-path >>>" -v end="# <<< codex-token-sync-path <<<" '
      $0 == start { skip=1; next }
      $0 == end { skip=0; next }
      skip != 1 { print }
    ' "$rc" > "$TMP"
    cat "$TMP" > "$rc"
    rm -f "$TMP"
  fi
done
rm -rf "$INSTALL_DIR"
echo "Removed $INSTALL_DIR"
