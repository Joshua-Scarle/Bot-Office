#!/usr/bin/env python3
"""Owner sign-in for Bot Office on its public hostname: the password (0.12.53) and passkeys (0.12.52).
Run this ON THE HOST only.

    passkey.py password-link --days 1 [--out FILE]           one-time link where the owner chooses (or
                                                             resets) the password; older unused ones expire
    passkey.py password-clear                                remove the password (its sessions end)
    passkey.py enroll --days 1 [--name phone] [--out FILE]   one-time passkey enrollment link (single use)
    passkey.py list                                          password state, passkeys, sessions, recent links
    passkey.py revoke pk_xxxxxxxxxxxx | --all                remove passkeys (their sessions end too)
    passkey.py logout s_xxxxxxxxxxxx | --all                 end sign-in sessions (server-side)
    passkey.py cancel-codes                                  expire every unused link (both kinds)

A link is printed (or written to --out, mode 0600, and not printed). It works once, until --days runs out
(at most 7). Only the code's SHA-256 is stored; no password is ever made, printed or stored here (the owner
types it on the page; only its argon2id hash is kept). Setting the password through a link signs out every
session. Changes take effect within 5 seconds; no restart is needed.

The data directory and hostname come from --data-dir / --host, else the environment (BOT_OFFICE_PRIVATE_DIR,
BOT_OFFICE_DATA_DIR, BOT_OFFICE_PUBLIC_HOST), else the running bot-office user service's environment.
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from botoffice import passkey


def service_env() -> dict:
    try:
        out = subprocess.run(["systemctl", "--user", "show", "bot-office", "-p", "Environment", "--value"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    env = {}
    for item in out.split():
        name, _, value = item.partition("=")
        env[name] = value
    return env


def control_dir(args, env: dict) -> Path:
    if args.data_dir:
        return args.data_dir
    for source in (os.environ, env):
        for name in ("BOT_OFFICE_PRIVATE_DIR", "BOT_OFFICE_DATA_DIR", "BOT_OFFICE_DATA"):
            if source.get(name):
                return Path(source[name])
    return Path.home() / "bot-office" / "data"


def public_host(args, env: dict) -> str:
    raw = args.host or os.environ.get(passkey.HOST_ENV) or env.get(passkey.HOST_ENV) or ""
    os.environ[passkey.HOST_ENV] = raw
    host = passkey.public_host()   # validates
    if not host:
        sys.exit(f"no public hostname: pass --host or set {passkey.HOST_ENV} for the bot-office service")
    return host


def when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "-"


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".enroll.", suffix=".txt")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(text + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["password-link", "password-clear", "enroll", "list", "revoke", "logout",
                                       "cancel-codes"])
    ap.add_argument("target", nargs="?", help="pk_... for revoke, s_... for logout")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--days", type=float, default=1.0, help="enrollment link lifetime in days (default 1, max 7)")
    ap.add_argument("--name", default="passkey", help="suggested name for the new passkey")
    ap.add_argument("--out", type=Path, help="write the link to this file (0600) instead of printing it")
    ap.add_argument("--data-dir", type=Path)
    ap.add_argument("--host")
    args = ap.parse_args()
    needs_host = args.action in ("enroll", "password-link")
    env = service_env() if not (args.data_dir and (args.host or not needs_host)) else {}
    store = passkey.PasskeyStore(passkey.store_path(control_dir(args, env)))

    if needs_host:
        host = public_host(args, env)
        kind = "password" if args.action == "password-link" else "passkey"
        try:
            code, expires = store.new_enroll_code(host, args.days, args.name if kind == "passkey" else "password",
                                                  kind=kind)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        page = "set-password" if kind == "password" else "enroll"
        link = f"https://{host}/auth/{page}#code={code}"
        if args.out:
            write_private(args.out, link)
            print(f"{kind} link written to {args.out} (0600), single use, expires {when(expires)}")
        else:
            print(link)
            print(f"single use, expires {when(expires)}")
        return 0
    if args.action == "password-clear":
        print("password removed; its sessions ended" if store.clear_password() else "no password was set")
        return 0
    if args.action == "list":
        info = store.password_info()
        print(f"password: {'set ' + when(info['set_at']) + ' (' + info['set_by'] + ')' if info else 'not set'}")
        print("passkeys:")
        for item in store.list_credentials():
            print(f"  {item['id']}  {item['name']!r}  host {item['rp_id']}  added {when(item['created_at'])}  "
                  f"last used {when(item['last_used_at'])}  sessions {item['sessions']}")
        print("sessions:")
        for item in store.list_sessions():
            print(f"  {item['id']}  via {item['passkey']!r}  last seen {when(item['last_seen'])}  "
                  f"ends {when(item['expires_at'])}  ip {item['ip']}")
        print("links (newest 50):")
        now = time.time()
        for item in store.list_enroll_codes():
            state = "used" if item["used_at"] else "expired" if item["expires_at"] <= now else "open"
            print(f"  sha256:{item['ref']}...  {item['kind']:8}  {state}  made {when(item['created_at'])}  expires {when(item['expires_at'])}")
        return 0
    if args.action == "cancel-codes":
        print(f"{store.cancel_enroll_codes()} unused enrollment link(s) expired")
        return 0
    if args.action == "revoke":
        targets = [c["id"] for c in store.list_credentials()] if args.all else [args.target]
        if not targets or targets == [None]:
            print("give a passkey id (pk_...) or --all", file=sys.stderr)
            return 2
        for target in targets:
            print(f"{target}: {'revoked' if store.revoke_credential(target) else 'not found'}")
        return 0
    if args.all:
        print(f"{store.revoke_all_sessions()} session(s) ended")
        return 0
    if not args.target:
        print("give a session id (s_...) or --all", file=sys.stderr)
        return 2
    print(f"{args.target}: {'ended' if store.revoke_session(args.target) else 'not found'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
