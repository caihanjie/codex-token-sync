#!/usr/bin/env python3
"""Fetch Codex tokens for managed accounts from the canonical host (5090).

Default behavior (daily timer + pre-exec hook):
- Fetch-only: never refreshes/rotates tokens on 5090.
- Scans Orca managed codex-accounts/*/home/auth.json and ~/.codex/auth.json.
- Only accounts whose id_token email is in TARGET_EMAILS are touched.
- When a local access token has <= SYNC_GATE_SECONDS left, streams the broker
  script over `ssh -T <target> python3 -` (fetch-only), writes the latest
  tokens locally atomically, and replaces local refresh_token with a non-credential placeholder.

Explicit refresh command (`refresh [email]` / `--refresh [email]`):
- Refreshes only the specified account, or the currently active/enabled account
  if none is given, on the canonical host.
- Other managed accounts only fetch their latest tokens (no refresh).
- Automatic cleanup removes specific command-history lines and temp files on
  the remote host; all SSH calls use -T and HISTFILE=/dev/null.
"""
import argparse
import base64
import datetime
import fcntl
import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_EMAILS = "suixuan1128@gmail.com,wenjiawen0707@gmail.com,senzai2613@gmail.com"
DEFAULT_SSH_TARGET = "5090"
DEFAULT_SSH_OPTIONS = "-T -o BatchMode=yes -o ConnectTimeout=10"
DEFAULT_BROKER_CMD = ""
DEFAULT_SYNC_GATE_SECONDS = 3 * 24 * 3600
REFRESH_TOKEN_PLACEHOLDER = "disabled"
EPHEMERAL_MARKER = "codex-token-sync-ephemeral"
DEFAULT_BROKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex-token-broker.py")


def load_config():
    config = {
        "SSH_TARGET": os.environ.get("CODEX_TOKEN_SYNC_SSH_TARGET", DEFAULT_SSH_TARGET),
        "SSH_OPTIONS": os.environ.get("CODEX_TOKEN_SYNC_SSH_OPTIONS", DEFAULT_SSH_OPTIONS),
        "SSH_VIA": os.environ.get("CODEX_TOKEN_SYNC_SSH_VIA", ""),
        "SSH_INNER_OPTIONS": os.environ.get(
            "CODEX_TOKEN_SYNC_SSH_INNER_OPTIONS", "-T -o BatchMode=yes -o ConnectTimeout=10"),
        "BROKER_CMD": os.environ.get("CODEX_TOKEN_SYNC_BROKER_CMD", DEFAULT_BROKER_CMD),
        "BROKER_SCRIPT": os.environ.get("CODEX_TOKEN_SYNC_BROKER_SCRIPT", DEFAULT_BROKER_SCRIPT),
        "CLEAN_HISTORY": os.environ.get("CODEX_TOKEN_SYNC_CLEAN_HISTORY", "1"),
        "TARGET_EMAILS": os.environ.get("CODEX_TOKEN_SYNC_EMAILS", DEFAULT_EMAILS),
        "ALERT_BEFORE_SECONDS": os.environ.get(
            "CODEX_TOKEN_SYNC_ALERT_BEFORE_SECONDS",
            os.environ.get("CODEX_TOKEN_SYNC_GATE_SECONDS", str(DEFAULT_SYNC_GATE_SECONDS))),
        "ALERT_COOLDOWN_SECONDS": os.environ.get("CODEX_TOKEN_SYNC_ALERT_COOLDOWN_SECONDS", "86400"),
        "STRIP_REFRESH_TOKEN": os.environ.get("CODEX_TOKEN_SYNC_STRIP_REFRESH_TOKEN", "1"),
        "EXTRA_AUTH_GLOBS": os.environ.get("CODEX_TOKEN_SYNC_EXTRA_GLOBS", ""),
        "REFRESH_ACCOUNT": os.environ.get("CODEX_TOKEN_SYNC_REFRESH_ACCOUNT", ""),
    }
    config_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(config_dir, "config")
    if os.path.isfile(config_path):
        with open(config_path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key in config and os.environ.get("CODEX_TOKEN_SYNC_" + key) is None:
                    config[key] = value
    config["emails"] = {e.strip().lower() for e in config["TARGET_EMAILS"].split(",") if e.strip()}
    config["sync_gate"] = int(float(config["ALERT_BEFORE_SECONDS"]))
    config["alert_cooldown"] = int(float(config["ALERT_COOLDOWN_SECONDS"]))
    config["strip_refresh"] = config["STRIP_REFRESH_TOKEN"].strip() not in ("0", "false", "False", "no")
    config["clean_history"] = config["CLEAN_HISTORY"].strip() not in ("0", "false", "False", "no")
    config["broker_script"] = os.path.expanduser(config["BROKER_SCRIPT"])
    config["refresh_account"] = config["REFRESH_ACCOUNT"].strip().lower()
    return config


def decode_jwt(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part.encode()))
    except Exception:
        return {}


def token_email(tokens, fallback=None):
    claims = decode_jwt(tokens.get("id_token", ""))
    return (claims.get("email") or fallback or "").lower()


def token_exp(token):
    claims = decode_jwt(token or "")
    exp = claims.get("exp")
    return float(exp) if isinstance(exp, (int, float)) else 0.0


def iso_from_epoch(ts):
    if not ts:
        return None
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def write_json_atomic(path, data, mode=0o600):
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".codex-token-sync-tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def account_times_path():
    return os.path.join(os.path.expanduser("~/.local/state/codex-token-sync"), "account-times.json")


def load_account_times():
    try:
        with open(account_times_path()) as fh:
            data = json.load(fh)
        accounts = data.get("accounts") if isinstance(data, dict) else None
        return accounts if isinstance(accounts, dict) else {}
    except Exception:
        return {}


def record_account_time(email, sync=False, refresh=False):
    if not email:
        return
    email = email.lower()
    accounts = load_account_times()
    record = dict(accounts.get(email) or {}) if isinstance(accounts.get(email), dict) else {}
    stamp = now_iso()
    if sync:
        record["last_sync_at"] = stamp
    if refresh:
        record["last_refresh_at"] = stamp
    accounts[email] = record
    try:
        os.makedirs(os.path.dirname(account_times_path()), exist_ok=True)
        write_json_atomic(account_times_path(), {"accounts": accounts}, 0o600)
    except Exception:
        pass


def discover_auth_paths(config):
    home = os.path.expanduser("~")
    candidates = []
    roots = []
    if os.environ.get("ORCA_USER_DATA_PATH"):
        roots.append(os.environ["ORCA_USER_DATA_PATH"])
    if sys.platform == "darwin":
        roots.append(os.path.join(home, "Library", "Application Support", "orca"))
        roots.append(os.path.join(home, "Library", "Application Support", "Orca"))
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    roots.extend([os.path.join(xdg, "orca"), os.path.join(home, ".orca")])
    for root in roots:
        if not root:
            continue
        for path in sorted(glob.glob(os.path.join(root, "codex-accounts", "*", "home", "auth.json"))):
            candidates.append((path, "orca-managed"))
    candidates.append((os.path.join(home, ".codex", "auth.json"), "system"))
    for pattern in config["EXTRA_AUTH_GLOBS"].split(":"):
        pattern = pattern.strip()
        if pattern:
            for path in sorted(glob.glob(os.path.expanduser(pattern))):
                candidates.append((path, "extra"))
    results = []
    seen = set()
    for path, label in candidates:
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(path):
            continue
        seen.add(real)
        results.append((path, label))
    return results


def acquire_local_lock():
    lock_dir = os.path.expanduser("~/.local/state/codex-token-sync")
    os.makedirs(lock_dir, exist_ok=True)
    fh = open(os.path.join(lock_dir, "sync.lock"), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def run_ssh(config, remote_cmd, input_text=None, timeout=60):
    via = (config.get("SSH_VIA") or "").strip()
    if not via:
        cmd = ["ssh"] + shlex.split(config["SSH_OPTIONS"]) + [config["SSH_TARGET"], remote_cmd]
    else:
        # Chain through the jump host so the final host only ever sees the jump
        # host's SSH client/login. The remote command is streamed on stdin.
        inner = ["ssh"] + shlex.split(config["SSH_INNER_OPTIONS"]) + [config["SSH_TARGET"], remote_cmd]
        inner_cmd = " ".join(shlex.quote(part) for part in inner)
        cmd = ["ssh"] + shlex.split(config["SSH_OPTIONS"]) + [via, inner_cmd]
    return subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)


CLEANUP_SCRIPT = r"""
import os, time
markers = ("codex-token-sync-ephemeral", "codex-token-broker.py", "codex-token-broker")
home = os.path.expanduser("~")
for name in (".bash_history", ".zsh_history"):
    path = os.path.join(home, name)
    if not os.path.isfile(path):
        continue
    try:
        with open(path, "r", errors="replace") as fh:
            lines = fh.readlines()
        kept = [ln for ln in lines if not any(m in ln for m in markers)]
        if len(kept) != len(lines):
            tmp = path + ".codex-token-sync-clean"
            with open(tmp, "w") as fh:
                fh.writelines(kept)
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
            os.replace(tmp, path)
    except Exception:
        pass
cutoff = time.time() - 300
for directory in (
    os.path.join(home, ".ai_deck", "accounts", "codex", "accounts"),
    os.path.join(home, ".codex"),
):
    try:
        for name in os.listdir(directory):
            if name.startswith(".codex-token-sync-tmp-"):
                path = os.path.join(directory, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.unlink(path)
                except OSError:
                    pass
    except OSError:
        pass
"""


def cleanup_remote(config):
    if not config["clean_history"]:
        return
    try:
        run_ssh(config, "HISTFILE=/dev/null python3 -", input_text=CLEANUP_SCRIPT, timeout=20)
    except Exception:
        pass


def ask_broker(config, email, mode="fetch"):
    """mode: fetch (no refresh), refresh (force), auto (refresh if near expiry)."""
    try:
        extra = ""
        if mode == "refresh":
            extra = " --refresh"
        elif mode == "auto":
            extra = " --refresh-if-needed --skew-seconds " + str(int(config["sync_gate"]))
        if config["BROKER_CMD"].strip():
            remote = "HISTFILE=/dev/null " + config["BROKER_CMD"] + " --email " + shlex.quote(email) + extra
            proc = run_ssh(config, remote, timeout=60)
        else:
            script_path = config["broker_script"]
            if not os.path.isfile(script_path):
                raise RuntimeError(f"broker script not found locally: {script_path}")
            with open(script_path) as fh:
                source = fh.read()
            remote = ("HISTFILE=/dev/null python3 - --ephemeral-marker " + EPHEMERAL_MARKER +
                      " --email " + shlex.quote(email) + extra)
            proc = run_ssh(config, remote, input_text=source, timeout=60)
        stdout = proc.stdout.strip()
        if not stdout:
            raise RuntimeError(f"broker returned no output (exit {proc.returncode}): {proc.stderr.strip()[:200]}")
        try:
            payload = json.loads(stdout.splitlines()[-1])
        except Exception:
            raise RuntimeError(f"invalid broker response: {stdout[:200]}")
        if not payload.get("ok"):
            raise RuntimeError(payload.get("error") or "broker error")
        return payload
    finally:
        cleanup_remote(config)


def log(config, message):
    try:
        log_dir = os.path.expanduser("~/.local/state/codex-token-sync")
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(log_dir, "sync.log"), "a") as fh:
            fh.write(f"{stamp} {message}\n")
    except Exception:
        pass


def format_remaining(seconds):
    if seconds <= 0:
        return "expired"
    days, rem = divmod(int(seconds), 86400)
    hours = rem // 3600
    if days > 0:
        return f"{days}d{hours}h"
    minutes = (rem % 3600) // 60
    return f"{hours}h{minutes}m"


def update_alerts(config, entries, quiet):
    state_dir = os.path.expanduser("~/.local/state/codex-token-sync")
    try:
        os.makedirs(state_dir, exist_ok=True)
    except Exception:
        return
    threshold = config["sync_gate"]
    now = time.time()
    latest = {}
    for e in entries:
        if e["email"] not in config["emails"]:
            continue
        cur = latest.get(e["email"])
        if cur is None or e["remaining"] < cur["remaining"]:
            latest[e["email"]] = e
    active_email = detect_active_email(config)
    alerts = []
    for email, e in sorted(latest.items()):
        if e["remaining"] <= threshold:
            status = "expired" if e["remaining"] <= 0 else "expiring"
            is_current = bool(active_email and email == active_email)
            if status == "expired":
                text = f"{email} token expired; run: refresh {email}"
            else:
                text = f"{email} token expires in {format_remaining(e['remaining'])}; run: refresh {email}"
            if is_current:
                text += " (current Orca account)"
            alerts.append({
                "email": email,
                "status": status,
                "remaining_seconds": e["remaining"],
                "exp": iso_from_epoch(e["exp"]),
                "current": is_current,
                "message": text,
            })
    state_path = os.path.join(state_dir, "alert-notify-state.json")
    try:
        with open(state_path) as fh:
            notify_state = json.load(fh)
    except Exception:
        notify_state = {}
    active_emails = set()
    for a in alerts:
        email = a["email"]
        active_emails.add(email)
        prev = notify_state.get(email, {})
        changed = prev.get("status") != a["status"]
        last = float(prev.get("last_notified", 0) or 0)
        if changed or (now - last) >= config["alert_cooldown"]:
            notify_state[email] = {
                "status": a["status"],
                "last_notified": now,
            }
            log(config, f"ALERT {a['status']} {email}")
            if not quiet:
                print(f"ALERT: {a['message']}", file=sys.stderr)
    for email in list(notify_state.keys()):
        if email not in active_emails:
            del notify_state[email]
    try:
        write_json_atomic(state_path, notify_state, 0o600)
    except Exception:
        pass
    try:
        write_json_atomic(os.path.join(state_dir, "alert.json"),
                          {"updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                           "alerts": alerts}, 0o600)
    except Exception:
        pass
    try:
        alert_txt = os.path.join(state_dir, "alert.txt")
        with open(alert_txt, "w") as fh:
            for a in alerts:
                fh.write(f"[codex-token-sync] {a['message']}\n")
        os.chmod(alert_txt, 0o600)
    except Exception:
        pass


def load_entries(config, discovered, now):
    entries = []
    for path, source_label in discovered:
        try:
            with open(path) as fh:
                data = json.load(fh)
        except Exception:
            continue
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        email = token_email(tokens, data.get("email"))
        exp = token_exp(tokens.get("access_token", ""))
        entries.append({
            "path": path,
            "source": source_label,
            "data": data,
            "tokens": tokens,
            "email": email,
            "exp": exp,
            "remaining": int(exp - now) if exp else -1,
        })
    return entries


def sanitize_entry(config, entry, quiet):
    if not config["strip_refresh"]:
        return
    if entry["tokens"].get("refresh_token") == REFRESH_TOKEN_PLACEHOLDER:
        return
    stripped = dict(entry["data"])
    stripped_tokens = dict(entry["tokens"])
    stripped_tokens["refresh_token"] = REFRESH_TOKEN_PLACEHOLDER
    stripped["tokens"] = stripped_tokens
    write_json_atomic(entry["path"], stripped, 0o600)
    log(config, f"stripped local refresh_token {entry['path']} email={entry['email']}")
    if not quiet:
        print(f"{entry['path']}: {entry['email']} local refresh_token replaced with placeholder")
    entry["data"] = stripped
    entry["tokens"] = stripped_tokens


def apply_payload(config, entry, payload):
    tokens = entry["tokens"]
    email = entry["email"]
    if (payload.get("email") or "").lower() != email:
        raise RuntimeError(f"broker returned email mismatch: {payload.get('email')}")
    new_tokens = payload["tokens"]
    new_email = token_email(new_tokens)
    if new_email and new_email != email:
        raise RuntimeError(f"returned token email mismatch: {new_email}")
    existing_account_id = tokens.get("account_id")
    new_account_id = new_tokens.get("account_id")
    if existing_account_id and new_account_id and existing_account_id != new_account_id:
        raise RuntimeError("returned token account_id mismatch")
    updated = dict(entry["data"])
    updated_tokens = {
        "id_token": new_tokens["id_token"],
        "access_token": new_tokens["access_token"],
        "refresh_token": REFRESH_TOKEN_PLACEHOLDER if config["strip_refresh"] else new_tokens.get("refresh_token", ""),
        "account_id": new_account_id or existing_account_id,
    }
    updated["tokens"] = updated_tokens
    updated["last_refresh"] = payload.get("last_refresh") or entry["data"].get("last_refresh")
    if updated.get("tokens") == entry["data"].get("tokens") and updated.get("last_refresh") == entry["data"].get("last_refresh"):
        return False
    write_json_atomic(entry["path"], updated, 0o600)
    entry["data"] = updated
    entry["tokens"] = updated_tokens
    return True


def find_orca_cli():
    candidates = []
    if os.environ.get("ORCA_CLI_BIN"):
        candidates.append(os.environ["ORCA_CLI_BIN"])
    home = os.path.expanduser("~")
    candidates.extend([
        os.path.join(home, ".orca", "cli", "bin", "orca"),
        "/Applications/Orca.app/Contents/Resources/bin/orca",
    ])
    which = shutil.which("orca")
    if which:
        candidates.append(which)
    for c in candidates:
        if c and os.access(c, os.X_OK):
            return c
    return None


def detect_active_email(config):
    """Return the email of Orca's active Codex account, or "" if unavailable/not managed.
    Never falls back to the system ~/.codex account."""
    if config["refresh_account"]:
        return config["refresh_account"]
    cli = find_orca_cli()
    if not cli:
        return ""
    try:
        proc = subprocess.run([cli, "account", "list", "--json"],
                              capture_output=True, text=True, timeout=8)
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        codex = data.get("result", {}).get("codex", {}) or data.get("codex", {}) or {}
        active_id = codex.get("activeAccountId")
        if not active_id:
            return ""
        for account in codex.get("accounts", []):
            if account.get("id") == active_id:
                return (account.get("email") or "").lower()
    except Exception:
        pass
    return ""


def print_list(config, entries):
    active_email = detect_active_email(config)
    times = load_account_times()
    print(f"Current Orca account: {active_email or '<none/managed unavailable>'}")
    seen = set()
    for e in entries:
        if e["email"] not in config["emails"]:
            continue
        key = (e["email"], e["path"])
        if key in seen:
            continue
        seen.add(key)
        marker = " (CURRENT)" if active_email and e["email"] == active_email else ""
        if e["remaining"] <= 0:
            alert_status = "EXPIRED"
        elif e["remaining"] <= config["sync_gate"]:
            alert_status = "EXPIRING"
        else:
            alert_status = "ok"
        record = times.get(e["email"]) if isinstance(times.get(e["email"]), dict) else {}
        print(f"{e['email']}{marker} [{alert_status}, {format_remaining(e['remaining'])}]: "
              f"source={e['source']} exp={iso_from_epoch(e['exp'])} "
              f"refresh_stripped={e['tokens'].get('refresh_token') in (None, '', REFRESH_TOKEN_PLACEHOLDER)} "
              f"last_sync={record.get('last_sync_at') or '-'} "
              f"last_refresh={record.get('last_refresh_at') or '-'} path={e['path']}")
    if not seen:
        print("No managed local auth.json found.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Fetch-only sync once (default)")
    parser.add_argument("--fetch-all", action="store_true", help="Fetch-only sync bypassing the 3-day gate")
    parser.add_argument("--refresh", default=None, metavar="EMAIL",
                        help="Refresh the specified account (EMAIL), or use 'list' to show accounts and the current account")
    parser.add_argument("--refresh-account", default=None, metavar="EMAIL",
                        help="Explicitly refresh only this managed account on the canonical host")
    parser.add_argument("--fetch-account", "--fetch", dest="fetch_account", default=None, metavar="EMAIL",
                        help="Fetch-only sync of the latest token for only this managed account (no refresh)")
    parser.add_argument("--status", action="store_true", help="Show discovered auth files without contacting remote")
    parser.add_argument("--sanitize-only", action="store_true",
                        help="Only replace refresh_token with a placeholder in matching local auth files; never contacts the remote host")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    config = load_config()
    discovered = discover_auth_paths(config)
    now = time.time()
    entries = load_entries(config, discovered, now)

    if args.status:
        for e in entries:
            if e["email"] not in config["emails"]:
                print(f"{e['path']}: source={e['source']} email={e['email'] or '<unknown>'} skipped (not managed)")
                continue
            print(f"{e['path']}: source={e['source']} email={e['email']} remaining={e['remaining']}s "
                  f"exp={iso_from_epoch(e['exp'])} refresh_stripped={e['tokens'].get('refresh_token') in (None, '', REFRESH_TOKEN_PLACEHOLDER)} "
                  f"near_expiry={'yes' if e['remaining'] <= config['sync_gate'] else 'no'}")
        return 0

    if args.refresh is not None and args.refresh.strip().lower() == "list":
        print_list(config, entries)
        return 0

    if args.refresh is not None and not args.refresh.strip():
        if not args.quiet:
            print("Usage: refresh list | refresh <email>", file=sys.stderr)
        return 2

    if sum(1 for value in (args.refresh, args.refresh_account, args.fetch_account) if value is not None) > 1:
        if not args.quiet:
            print("Use only one of --refresh, --refresh-account, --fetch-account", file=sys.stderr)
        return 2

    lock_handle = acquire_local_lock()
    if lock_handle is None:
        return 0

    exit_code = 0
    try:
        for e in entries:
            if e["email"] in config["emails"]:
                sanitize_entry(config, e, args.quiet)

        if args.sanitize_only:
            return 0

        managed = [e for e in entries if e["email"] in config["emails"]]
        by_email = {}
        for e in managed:
            by_email.setdefault(e["email"], []).append(e)

        if args.fetch_account is not None or args.refresh_account is not None:
            explicit = args.refresh_account is not None
            target = ((args.refresh_account if explicit else args.fetch_account) or "").strip().lower()
            if not target:
                if not args.quiet:
                    print("Usage: --refresh-account <email> | --fetch-account <email>", file=sys.stderr)
                return 2
            if target not in config["emails"]:
                if not args.quiet:
                    print(f"Account {target} is not managed; refusing. Use: refresh list", file=sys.stderr)
                return 1
            mode = "refresh" if explicit else "fetch"
            action = "refreshed" if explicit else "fetched"
            try:
                payload = ask_broker(config, target, mode=mode)
                changed_any = False
                for e in by_email.get(target, []):
                    if apply_payload(config, e, payload):
                        changed_any = True
                record_account_time(target, sync=True, refresh=explicit)
                log(config, f"{action} {target} mode={mode} single=true local_changed={changed_any}")
                if not args.quiet:
                    exp = iso_from_epoch(payload.get("access_exp_epoch"))
                    extra = "" if by_email.get(target) else " (no local auth.json for this account)"
                    print(f"{target}: {action} on 5090 (mode={mode}), access_exp={exp}{extra}")
                    if payload.get("access_exp_epoch") and payload["access_exp_epoch"] <= time.time():
                        print(f"Warning: {target} is still expired; run: refresh {target}", file=sys.stderr)
            except Exception as exc:
                exit_code = 1
                log(config, f"ERROR {action} {target}: {exc}")
                if not args.quiet:
                    print(f"{target}: request failed: {exc}", file=sys.stderr)
            update_alerts(config, entries, args.quiet)
            return exit_code

        if args.refresh is not None:
            target = (args.refresh or "").strip().lower()
            if not target:
                if not args.quiet:
                    print("Usage: refresh list | refresh <email>", file=sys.stderr)
                return 2
            emails_to_call = set(by_email.keys())
            emails_to_call.add(target)
            if target not in config["emails"]:
                if not args.quiet:
                    print(f"Account {target} is not managed; refusing to refresh. Use: refresh list", file=sys.stderr)
                exit_code = 1
            for email in sorted(emails_to_call):
                if email not in config["emails"]:
                    continue
                do_refresh = (email == target)
                action = "refreshed" if do_refresh else "fetched"
                try:
                    payload = ask_broker(config, email, mode=("refresh" if do_refresh else "fetch"))
                    changed_any = False
                    for e in by_email.get(email, []):
                        if apply_payload(config, e, payload):
                            changed_any = True
                    record_account_time(email, sync=True, refresh=do_refresh)
                    log(config, f"{action} {email} broker_refreshed={payload.get('refreshed')} local_changed={changed_any}")
                    if not args.quiet:
                        exp = iso_from_epoch(payload.get("access_exp_epoch"))
                        extra = "" if by_email.get(email) else " (no local auth.json for this account)"
                        print(f"{email}: {action} on 5090, access_exp={exp}{extra}")
                        if payload.get("access_exp_epoch") and payload["access_exp_epoch"] <= time.time():
                            print(f"Warning: {email} is still expired; run: refresh {email}", file=sys.stderr)
                except Exception as exc:
                    exit_code = 1
                    log(config, f"ERROR {action} {email}: {exc}")
                    if not args.quiet:
                        print(f"{email}: request failed: {exc}", file=sys.stderr)
            update_alerts(config, entries, args.quiet)
            return exit_code

        # Default scheduled sync: fetch latest token for every managed account.
        # Only the currently enabled/active account is auto-refreshed when its token
        # has less than SYNC_GATE_SECONDS left; other accounts are fetch-only.
        emails_to_call = sorted(by_email.keys())
        for email in emails_to_call:
            mode = "fetch"
            try:
                payload = ask_broker(config, email, mode=mode)
                changed_any = False
                for e in by_email.get(email, []):
                    if apply_payload(config, e, payload):
                        changed_any = True
                record_account_time(email, sync=True)
                action = "refreshed" if payload.get("refreshed") else "fetched"
                log(config, f"{action} {email} mode={mode} local_changed={changed_any}")
                if not args.quiet:
                    exp = iso_from_epoch(payload.get("access_exp_epoch"))
                    print(f"{email}: {action} latest token (mode={mode}), access_exp={exp}")
                    if payload.get("access_exp_epoch") and payload["access_exp_epoch"] <= time.time():
                        print(f"Warning: {email} token is expired; run: refresh {email}", file=sys.stderr)
            except Exception as exc:
                exit_code = 1
                log(config, f"ERROR {mode} {email}: {exc}")
                if not args.quiet:
                    print(f"{email}: request failed: {exc}", file=sys.stderr)
        update_alerts(config, entries, args.quiet)
        if not args.quiet and not emails_to_call:
            print("No managed auth.json found locally.")
        return exit_code
    finally:
        try:
            lock_handle.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
