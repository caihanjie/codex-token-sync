# codex-token-sync

Keep Codex tokens for a few accounts in sync with one canonical host (5090 for our setup), without creating new logins/refresh-token families on other machines.

## How it works

- **5090 (canonical token host)**: owns the usable refresh tokens. Nothing is installed or left on 5090. The local script streams the broker script to `ssh -T 5090 python3 - ...` over stdin.
- **Local machines (74 / mac)**: scan Orca managed `codex-accounts/*/home/auth.json` (macOS `~/Library/Application Support/orca`, Linux `~/.config/orca` / `~/.orca` / `$ORCA_USER_DATA_PATH`) and `~/.codex/auth.json`.
- Only accounts whose `id_token` email is in `TARGET_EMAILS` are touched (default: `suixuan1128@gmail.com`, `wenjiawen0707@gmail.com`, `senzai2613@gmail.com`). `hanjiecai.c@gmail.com` and other accounts are never touched.
- Local `refresh_token` is emptied by default (`STRIP_REFRESH_TOKEN=1`), immediately on install (`--sanitize-only`, no SSH) and re-checked every run, so local Orca/Codex can never self-refresh/rotate the shared refresh token.

### Default sync: hourly, fetch all + auto-refresh only the active account

- Hourly timer (launchd / systemd user timer / cron) runs `codex-token-sync.py --once`. There is no codex pre-exec hook.
- Every managed account found locally is fetched (latest token from 5090, no refresh).
- Only the currently enabled/active account (from Orca `orca account list --json` active Codex account; falls back to system `~/.codex`) is auto-refreshed when its token has less than 3 days left (broker `--refresh-if-needed --skew-seconds 259200`).
- Other managed accounts remain fetch-only; non-managed accounts such as `hanjiecai` are untouched.

### Explicit refresh command

```bash
refresh              # refresh the currently enabled Orca Codex account on 5090
refresh <email>      # refresh a specific managed account on 5090
```

- `refresh` without an argument determines the currently enabled account from Orca (`orca account list --json` active Codex account; falls back to system `~/.codex`), and only refreshes that account on 5090.
- Other managed accounts are fetch-only (they just pull whatever their latest token on 5090 is).
- If the currently enabled account is not one of the managed accounts (e.g. `hanjiecai`), refresh is skipped for it.

### Cleanup on 5090

- After each SSH call, a second SSH stdin script removes only specific command-history lines containing `codex-token-sync-ephemeral` / `codex-token-broker` from `~/.bash_history` and `~/.zsh_history` (other lines untouched), and removes stale `.codex-token-sync-tmp-*` files.
- All SSH calls use `-T` and `HISTFILE=/dev/null`, so non-interactive shells do not write history in the first place.
- Broker lock dirs are removed on exit; no broker file, PATH change, or persistent config is left on 5090.
- Only verified/rotated tokens are written back to 5090's own mirror snapshot / `~/.codex/auth.json` when an explicit refresh is actually performed.

## Install on 74 / mac (nothing to install on 5090)

Prereqs: SSH can reach 5090 as `5090` (`ssh 5090 true`) or pass `--ssh-target user@host`.

```bash
git clone https://github.com/caihanjie/codex-token-sync.git
cd codex-token-sync
./install-sync.sh --ssh-target 5090
```

This installs:

- `~/.local/codex-token-sync/codex-token-sync.py`, `codex-token-broker.py`, `refresh`, `config`
- `~/.local/bin/refresh`
- a hourly timer (launchd on macOS, systemd user timer or crontab on Linux)
- empties existing local `refresh_token` values for the 3 managed accounts (local only, no SSH)

Verify:

```bash
python3 ~/.local/codex-token-sync/codex-token-sync.py --status
python3 ~/.local/codex-token-sync/codex-token-sync.py --once
refresh suixuan1128@gmail.com   # explicit refresh on 5090
```

## Options / config

Config lives at `~/.local/codex-token-sync/config`:

- `SSH_TARGET` (default `5090`)
- `SSH_OPTIONS` (default `-T -o BatchMode=yes -o ConnectTimeout=10`)
- `BROKER_SCRIPT` (local path to `codex-token-broker.py`, streamed over SSH stdin)
- `BROKER_CMD` (optional explicit remote command; empty = stream `BROKER_SCRIPT` via stdin)
- `TARGET_EMAILS` (comma-separated)
- `SYNC_GATE_SECONDS` (default `259200` = 3 days; auto-refresh threshold for the active account)
- `STRIP_REFRESH_TOKEN` (`1`/`0`)
- `CLEAN_HISTORY` (`1`/`0`)
- `REFRESH_ACCOUNT` (optional default account for `refresh` without argument)
- `EXTRA_AUTH_GLOBS` (colon-separated extra auth.json globs)

CLI:

```bash
codex-token-sync.py --status
codex-token-sync.py --once              # fetch all managed accounts; auto-refresh active one if <3d
codex-token-sync.py --refresh           # force-refresh active account + fetch others
codex-token-sync.py --refresh EMAIL     # force-refresh EMAIL + fetch others
codex-token-sync.py --sanitize-only     # empty local refresh_token only; no SSH
```

## Safety notes

- Never copy `auth.json` from another machine as a new login; this tool only mirrors tokens from 5090, and only 5090 holds a usable refresh token.
- If 5090 is unreachable when a local token expires, local Codex cannot self-refresh (refresh token is empty) and fails cleanly instead of rotating/revoking the shared token family.
- `dmdsw` is intentionally not managed by this tool.

## Uninstall

```bash
./uninstall-sync.sh
```
