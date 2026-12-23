# codex-token-sync

Keep Codex tokens for a few accounts in sync with one canonical host (5090 for our setup), without creating new logins/refresh-token families on other machines.

## How it works

- **5090 (canonical token host)**: owns the usable refresh tokens. Nothing is installed or left on 5090. The local script streams the broker script to `ssh -T 5090 python3 - ...` over stdin.
- **Local machines (74 / mac / dsw)**: scan Orca managed `codex-accounts/*/home/auth.json` (macOS `~/Library/Application Support/orca`, Linux `~/.config/orca` / `~/.orca` / `$ORCA_USER_DATA_PATH`) and `~/.codex/auth.json`.
- Only accounts whose `id_token` email is in `TARGET_EMAILS` are touched (default: `suixuan1128@gmail.com`, `wenjiawen0707@gmail.com`, `senzai2613@gmail.com`). `hanjiecai.c@gmail.com` and other accounts are never touched.
- Local `refresh_token` is replaced with the fixed, unusable placeholder `disabled` by default (`STRIP_REFRESH_TOKEN=1`), immediately on install (`--sanitize-only`, no SSH) and re-checked every run, so local Orca/Codex can never self-refresh/rotate the shared refresh token.

### Default sync: hourly, fetch all, no auto-refresh, alert on near expiry/expiry

- Hourly timer (launchd / systemd user timer / cron) runs `codex-token-sync.py --once`. There is no codex pre-exec hook.
- Every managed account found locally is fetched (latest token from 5090, no refresh is ever automatic).
- Reminders are raised for managed accounts whose access token is expired or has less than 3 days left (`ALERT_BEFORE_SECONDS`, default 259200):
  - writes `~/.local/state/codex-token-sync/alert.json` and `alert.txt` (no OS/desktop notifications);
  - dedupes per account/status for 24h (`ALERT_COOLDOWN_SECONDS`, default 86400);
  - the `codex` wrapper (`orca-codex-follow`) prints `alert.txt` to stderr whenever it launches codex;
  - `refresh list` marks accounts as `EXPIRING` / `EXPIRED` and marks the current Orca account.
- The currently enabled Orca account is only used for marking `(CURRENT)`; there is **no fallback to system `~/.codex`**.

### Explicit refresh command

```bash
refresh list         # list managed local accounts and mark the current Orca account
refresh <email>      # refresh the specified managed account on 5090 (email is required)
```

- `refresh` requires an explicit account email; running it without arguments prints usage.
- `refresh list` shows each managed local account's expiry/refresh-stripped state and which one is the current Orca account.
- When refreshing one account, other managed accounts are fetch-only (they just pull whatever their latest token on 5090 is).
- If the currently enabled account is not one of the managed accounts (e.g. `hanjiecai`), refresh is skipped for it.

### Cleanup on 5090

- After each SSH call, a second SSH stdin script removes only specific command-history lines containing `codex-token-sync-ephemeral` / `codex-token-broker` from `~/.bash_history` and `~/.zsh_history` (other lines untouched), and removes stale `.codex-token-sync-tmp-*` files.
- All SSH calls use `-T` and `HISTFILE=/dev/null`, so non-interactive shells do not write history in the first place.
- Broker lock dirs are removed on exit; no broker file, PATH change, or persistent config is left on 5090.
- Only verified/rotated tokens are written back to 5090's own mirror snapshot / `~/.codex/auth.json` when an explicit refresh is actually performed.

## Install on 74 / mac (nothing to install on 5090)

Prereqs: Mac and 74 can reach `dmdsw`, where the existing `Host 5090` SSH entry reaches the canonical token host.

```bash
git clone https://github.com/caihanjie/codex-token-sync.git
cd codex-token-sync
./install-sync.sh --ssh-target 5090 --ssh-via dmdsw
```

This installs:

- `~/.local/codex-token-sync/codex-token-sync.py`, `codex-token-broker.py`, `refresh`, `config`
- per-account timestamps `~/.local/state/codex-token-sync/account-times.json` (`last_sync_at`, `last_refresh_at`)
- `~/.local/bin/refresh`
- a hourly timer (launchd on macOS, systemd user timer or crontab on Linux)
- replaces existing local `refresh_token` values with `disabled` for the 3 managed accounts (local only, no SSH)

Verify:

```bash
python3 ~/.local/codex-token-sync/codex-token-sync.py --status
python3 ~/.local/codex-token-sync/codex-token-sync.py --once
refresh suixuan1128@gmail.com   # explicit refresh on 5090
```

## Options / config

Config lives at `~/.local/codex-token-sync/config`:

- `SSH_TARGET` (default `5090`)
- `SSH_VIA` (optional jump host, e.g. `dmdsw`: runs the `ssh <SSH_TARGET>` command on that host so the final host only sees the jump host's login; `./install-sync.sh --ssh-via dmdsw`)
- `SSH_OPTIONS` (default `-T -o BatchMode=yes -o ConnectTimeout=10`)
- `BROKER_SCRIPT` (local path to `codex-token-broker.py`, streamed over SSH stdin)
- `BROKER_CMD` (optional explicit remote command; empty = stream `BROKER_SCRIPT` via stdin)
- `TARGET_EMAILS` (comma-separated)
- `ALERT_BEFORE_SECONDS` (default `259200` = 3 days; alert threshold)
- `ALERT_COOLDOWN_SECONDS` (default `86400`; per-account/status notification dedupe window)
- `STRIP_REFRESH_TOKEN` (`1`/`0`)
- `CLEAN_HISTORY` (`1`/`0`)
- `REFRESH_ACCOUNT` (optional default account for `refresh` without argument)
- `EXTRA_AUTH_GLOBS` (colon-separated extra auth.json globs)

CLI:

```bash
codex-token-sync.py --status
codex-token-sync.py --once              # fetch all managed accounts; alert if expiring/expired
codex-token-sync.py --refresh list      # list managed accounts + current Orca account
codex-token-sync.py --refresh EMAIL     # force-refresh EMAIL + fetch others
codex-token-sync.py --sanitize-only     # replace local refresh_token with placeholder only; no SSH
```

## Safety notes

- Never copy `auth.json` from another machine as a new login; this tool only mirrors tokens from 5090, and only 5090 holds a usable refresh token.
- If 5090 is unreachable when a local token expires, local Codex cannot self-refresh (refresh token is an unusable placeholder) and fails cleanly instead of rotating/revoking the shared token family.
- The DSW jump host may also run the local synchronizer using its existing `Host 5090` SSH configuration.

## Uninstall

```bash
./uninstall-sync.sh
```
