# codex-token-sync

Keep Codex tokens for a few accounts in sync with one canonical host (5090), without creating new logins/refresh-token families on other machines.

## How it works

- **5090 (broker)**: owns the refresh tokens. It reads `~/.ai_deck/accounts/codex/accounts/*.json` (and `~/.codex/auth.json` if current), refreshes via `https://auth.openai.com/oauth/token` when the access token has less than about 3 days left (broker skew defaults to 3 days + 1 hour, client gate 3 days), writes the new tokens back to the mirror snapshot and `~/.codex/auth.json`, and returns the fresh tokens as JSON.
- **Local machines (74 / mac)**: a periodic job and the `codex` pre-exec hook scan Orca managed `codex-accounts/*/home/auth.json` (macOS `~/Library/Application Support/orca`, Linux `~/.config/orca` / `~/.orca` / `$ORCA_USER_DATA_PATH`) and `~/.codex/auth.json`. Orca managed accounts are the primary target because `orca-codex-follow` points terminal `codex` at Orca's active managed home. If the account email is one of the managed accounts and its access token is within 3 days of expiry, they call the broker on 5090 over SSH and atomically update the local `auth.json`.
- Local `refresh_token` is emptied by default (`STRIP_REFRESH_TOKEN=1`). This is done immediately on install (`--sanitize-only`, no SSH) and re-checked on every run, so local Codex can never consume/rotate the shared refresh token. Only 5090 refreshes.
- Accounts not in the managed list (e.g. `hanjiecai.c@gmail.com`) are never touched.

Managed emails by default:
`suixuan1128@gmail.com`, `wenjiawen0707@gmail.com`, `senzai2613@gmail.com`

## Install on 74 / mac (nothing to install on 5090)

Prereqs: SSH can reach 5090 as `5090` (`ssh 5090 true`) or pass `--ssh-target user@host`.

```bash
git clone https://github.com/caihanjie/codex-token-sync.git
cd codex-token-sync
./install-sync.sh --ssh-target 5090
```

This installs:

- `~/.local/codex-token-sync/codex-token-sync.py` and `config`
- a pre-exec hook for `orca-codex-follow` if installed (`~/orca-codex-follow/pre-exec-hook` or `~/.local/orca-codex-follow/pre-exec-hook`)
- a 15-minute timer (launchd on macOS, systemd user timer or crontab on Linux)

Verify:

```bash
python3 ~/.local/codex-token-sync/codex-token-sync.py --status
python3 ~/.local/codex-token-sync/codex-token-sync.py --once
```

No broker file is installed on 5090; `~/.local/codex-token-sync/codex-token-broker.py` lives locally and is sent over SSH stdin only when a sync is needed.

## Options / config

Config lives at `~/.local/codex-token-sync/config`:

- `SSH_TARGET` (default `5090`)
- `SSH_OPTIONS`
- `BROKER_SCRIPT` (local path to `codex-token-broker.py`, streamed over SSH stdin)
- `BROKER_CMD` (optional explicit remote command; empty = stream `BROKER_SCRIPT` via stdin)
- `CLEAN_HISTORY` (default `1`: clean only matching history lines and temp files on the remote host after each fetch)
- `TARGET_EMAILS` (comma-separated)
- `SYNC_GATE_SECONDS` (default `259200` = 3 days)
- `STRIP_REFRESH_TOKEN` (`1`/`0`)
- `EXTRA_AUTH_GLOBS` (colon-separated extra auth.json globs)

CLI:

```bash
codex-token-sync.py --status
codex-token-sync.py --once
codex-token-sync.py --once --force   # ask broker to refresh even if not near expiry
codex-token-sync.py --sanitize-only  # empty local refresh_token only; no SSH
```

## Safety notes

- Never copy `auth.json` from another machine as a new login; this tool only mirrors tokens from 5090, and only 5090 holds a usable refresh token.
- If 5090 is unreachable when a local token expires, local Codex cannot self-refresh (refresh token is empty) and will fail cleanly instead of rotating/revoking the shared token family.
- `dmdsw` is intentionally not managed by this tool.

## Uninstall

```bash
./uninstall-sync.sh
```
