#!/usr/bin/env python3
"""Refresh a Codex account's tokens on the canonical host and return fresh tokens.

Designed to run on the host that owns the refresh tokens (5090 here).
Reads the account token snapshot from ~/.ai_deck/accounts/codex/accounts/*.json,
refreshes via https://auth.openai.com/oauth/token when the access token is close
to expiry, updates the mirror snapshot and ~/.codex/auth.json (if it is the
current account), and prints the fresh tokens as JSON.

Never prints tokens to stderr/logs.
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
TOKEN_ENDPOINT = "https://auth.openai.com/oauth/token"
DEFAULT_EMAILS = "suixuan1128@gmail.com,wenjiawen0707@gmail.com,senzai2613@gmail.com"
DEFAULT_REFRESH_SKEW_SECONDS = 3 * 24 * 3600


def target_emails():
    raw = os.environ.get("CODEX_TOKEN_SYNC_EMAILS", DEFAULT_EMAILS)
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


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


def token_iat(token):
    claims = decode_jwt(token or "")
    iat = claims.get("iat")
    return float(iat) if isinstance(iat, (int, float)) else 0.0


def iso_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso_from_epoch(ts):
    if not ts:
        return iso_now()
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


class DirectoryLock:
    """Minimal proper-lockfile-compatible lock (mkdir + stale mtime check)."""

    def __init__(self, target_path, timeout=30.0, stale=60.0):
        self.lock_path = target_path + ".lock"
        self.timeout = timeout
        self.stale = stale
        self.acquired = False

    def __enter__(self):
        deadline = time.time() + self.timeout
        parent = os.path.dirname(self.lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True, mode=0o700)
        while True:
            try:
                os.mkdir(self.lock_path)
                self.acquired = True
                return self
            except FileExistsError:
                try:
                    mtime = os.path.getmtime(self.lock_path)
                    if time.time() - mtime > self.stale:
                        shutil.rmtree(self.lock_path, ignore_errors=True)
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    raise TimeoutError(f"lock timeout: {self.lock_path}")
                time.sleep(0.2)

    def __exit__(self, exc_type, exc, tb):
        if self.acquired:
            shutil.rmtree(self.lock_path, ignore_errors=True)
        return False


def lock_target(directory, key):
    return os.path.join(directory, hashlib.sha256(key.encode()).hexdigest())


def find_account(email):
    root = os.path.expanduser("~/.ai_deck/accounts/codex/accounts")
    matches = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(root, name)
            try:
                with open(path) as fh:
                    data = json.load(fh)
            except Exception:
                continue
            tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
            if token_email(tokens, data.get("email")) == email.lower():
                matches.append((path, data, name[:-5]))
    if len(matches) == 1:
        path, data, stem = matches[0]
        return {"path": path, "data": data, "stem": stem, "mirror": True}
    if len(matches) > 1:
        raise RuntimeError(f"multiple mirror entries for {email}")
    auth_path = os.path.expanduser("~/.codex/auth.json")
    if os.path.isfile(auth_path):
        with open(auth_path) as fh:
            data = json.load(fh)
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        if token_email(tokens, data.get("email")) == email.lower():
            return {"path": auth_path, "data": data, "stem": None, "mirror": False}
    raise RuntimeError(f"no account found for {email}")


def refresh_tokens(refresh_token, current_id_token):
    body = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": CLIENT_ID,
    }).encode()
    req = urllib.request.Request(
        TOKEN_ENDPOINT,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode()[:300]
        except Exception:
            pass
        raise RuntimeError(f"token endpoint HTTP {exc.code}: {detail}")
    access = payload.get("access_token")
    if not access:
        raise RuntimeError("token endpoint response missing access_token")
    id_token = payload.get("id_token") or current_id_token
    if not id_token:
        raise RuntimeError("token endpoint response missing id_token and no local fallback")
    refresh = payload.get("refresh_token") or refresh_token
    return id_token, access, refresh


def update_auth_json(tokens, refresh_time):
    auth_path = os.path.expanduser("~/.codex/auth.json")
    if not os.path.isfile(auth_path):
        return False
    try:
        with open(auth_path) as fh:
            data = json.load(fh)
    except Exception:
        return False
    existing = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    if token_email(existing, data.get("email")) != token_email(tokens):
        return False
    data["tokens"] = {
        "id_token": tokens["id_token"],
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "account_id": tokens.get("account_id") or existing.get("account_id"),
    }
    data["last_refresh"] = refresh_time
    if not data.get("OPENAI_API_KEY"):
        data["OPENAI_API_KEY"] = None
    write_json_atomic(auth_path, data, 0o600)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", help="Account email to fetch/refresh")
    parser.add_argument("--refresh", "--force", dest="refresh", action="store_true",
                        help="Explicitly refresh this account using the stored refresh_token")
    parser.add_argument("--refresh-if-needed", action="store_true",
                        help="Refresh only when the access token has less than --skew-seconds left")
    parser.add_argument("--status", action="store_true", help="List accounts and expiries")
    parser.add_argument("--skew-seconds", type=int,
                        default=int(os.environ.get("CODEX_TOKEN_REFRESH_SKEW", str(DEFAULT_REFRESH_SKEW_SECONDS))))
    parser.add_argument("--ephemeral-marker", default="codex-token-sync-ephemeral",
                        help="Marker embedded in the remote command line so it can be cleaned from shell history")
    args = parser.parse_args()

    if args.status:
        emails = target_emails()
        out = []
        root = os.path.expanduser("~/.ai_deck/accounts/codex/accounts")
        for name in (sorted(os.listdir(root)) if os.path.isdir(root) else []):
            if not name.endswith(".json"):
                continue
            try:
                data = json.load(open(os.path.join(root, name)))
            except Exception:
                continue
            tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
            email = token_email(tokens, data.get("email"))
            exp = token_exp(tokens.get("access_token", ""))
            out.append({
                "email": email,
                "managed": email in emails,
                "access_exp": iso_from_epoch(exp) if exp else None,
                "remaining_seconds": int(exp - time.time()) if exp else None,
            })
        auth_path = os.path.expanduser("~/.codex/auth.json")
        if os.path.isfile(auth_path):
            data = json.load(open(auth_path))
            tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
            exp = token_exp(tokens.get("access_token", ""))
            out.append({
                "email": token_email(tokens, data.get("email")),
                "managed": token_email(tokens, data.get("email")) in emails,
                "source": "~/.codex/auth.json",
                "access_exp": iso_from_epoch(exp) if exp else None,
                "remaining_seconds": int(exp - time.time()) if exp else None,
            })
        print(json.dumps({"ok": True, "accounts": out}, indent=2))
        return 0

    if not args.email:
        parser.error("--email is required unless --status is used")

    email = args.email.lower()
    if email not in target_emails():
        print(json.dumps({"ok": False, "error": f"email not managed by this broker: {email}"}))
        return 2

    try:
        entry = find_account(email)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    stem = entry["stem"]
    lock_dirs = []
    if stem:
        cred_dir = os.path.expanduser(
            "~/.vscode-server/data/User/globalStorage/wannanbigpig.codex-accounts-manager/credential-locks")
        lock_dirs.append(lock_target(cred_dir, f"refresh:{stem}"))
        mirror_dir = os.path.expanduser("~/.ai_deck/accounts/codex/.codex-accounts-locks")
        lock_dirs.append(lock_target(mirror_dir, f"{stem}.json"))

    from contextlib import ExitStack
    try:
        with ExitStack() as stack:
            for target in lock_dirs:
                stack.enter_context(DirectoryLock(target))
            try:
                entry = find_account(email)
            except Exception as exc:
                print(json.dumps({"ok": False, "error": str(exc)}))
                return 1
            data = entry["data"]
            tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
            if not tokens.get("id_token") or not tokens.get("access_token"):
                print(json.dumps({"ok": False, "error": "stored tokens incomplete"}))
                return 1
            exp = token_exp(tokens.get("access_token", ""))
            remaining = exp - time.time() if exp else -1
            refreshed = False
            refresh_time = None
            if args.refresh or (args.refresh_if_needed and remaining <= args.skew_seconds):
                refresh_token = tokens.get("refresh_token") or ""
                if not refresh_token:
                    print(json.dumps({"ok": False, "error": "refresh_token missing on canonical host"}))
                    return 1
                try:
                    id_token, access_token, new_refresh = refresh_tokens(
                        refresh_token, tokens.get("id_token"))
                except Exception as exc:
                    print(json.dumps({"ok": False, "error": str(exc)}))
                    return 1
                new_claims = decode_jwt(id_token)
                new_email = (new_claims.get("email") or "").lower()
                if new_email and new_email != email:
                    print(json.dumps({"ok": False, "error": f"refreshed token email mismatch: {new_email}"}))
                    return 1
                new_tokens = {
                    "id_token": id_token,
                    "access_token": access_token,
                    "refresh_token": new_refresh,
                    "account_id": tokens.get("account_id") or decode_jwt(id_token).get("account_id"),
                }
                refresh_time = iso_now()
                if entry["mirror"]:
                    data["tokens"] = new_tokens
                    if "updated_at" in data:
                        data["updated_at"] = int(time.time() * 1000)
                    write_json_atomic(entry["path"], data, 0o600)
                updated_auth = update_auth_json(new_tokens, refresh_time)
                tokens = new_tokens
                refreshed = True
            else:
                refresh_time = iso_from_epoch(token_iat(tokens.get("access_token", "")))
            if refresh_time is None:
                refresh_time = iso_now()
            result = {
                "ok": True,
                "email": email,
                "account_id": tokens.get("account_id"),
                "refreshed": refreshed,
                "needs_refresh": token_exp(tokens.get("access_token", "")) <= time.time(),
                "last_refresh": refresh_time,
                "access_exp_epoch": token_exp(tokens.get("access_token", "")),
                "tokens": {
                    "id_token": tokens["id_token"],
                    "access_token": tokens["access_token"],
                    "refresh_token": tokens.get("refresh_token", ""),
                    "account_id": tokens.get("account_id"),
                },
            }
            print(json.dumps(result))
            return 0
    except TimeoutError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
