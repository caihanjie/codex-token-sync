#!/usr/bin/env bash
set -euo pipefail

SRC_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TARGET="${HOME}/.local/bin/codex-token-broker.py"

mkdir -p "$(dirname "$TARGET")"
cp "$SRC_DIR/broker/codex-token-broker.py" "$TARGET"
chmod +x "$TARGET"
echo "Installed broker: $TARGET"
echo "Status:"
"$TARGET" --status
