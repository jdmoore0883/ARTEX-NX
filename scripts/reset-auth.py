#!/usr/bin/env python3
"""
Set or update the ARTEX-NX WebUI username/password.

One-liner (flags):
    python3 scripts/reset-auth.py --user operator --password 's3cret'

Interactive (no password flag -> prompts, hidden input, confirmation):
    python3 scripts/reset-auth.py
    python3 scripts/reset-auth.py --user alice

Other:
    python3 scripts/reset-auth.py --show        # print current username + file path
    python3 scripts/reset-auth.py --config /opt/artexnx/config.json ...

Writes the credentials file the WebUI reads (salted PBKDF2 hash; the plaintext
password is never stored). Restarting the WebUI is NOT required — it reads the
file on each request. If auth was previously only via env vars, this file now
takes precedence.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

from config import load_config          # noqa: E402
import webauth                           # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="reset-auth",
        description="Set or update the ARTEX-NX WebUI username and password.")
    ap.add_argument("--user", "-u", help="new username (default: keep current)")
    ap.add_argument("--password", "-p", help="new password (omit to be prompted)")
    ap.add_argument("--config", "-c", help="path to config.json (locates the creds file)")
    ap.add_argument("--auth-file", help="explicit credentials file path (overrides default)")
    ap.add_argument("--show", action="store_true", help="show current username + file, then exit")
    args = ap.parse_args()

    cfg = load_config(args.config)
    path = args.auth_file or webauth.auth_file_path(cfg)
    env_user = os.environ.get("ARTEXNX_WEB_USER", "operator")

    if args.show:
        creds = webauth.load_creds(path)
        print(f"credentials file : {path}")
        print(f"file exists      : {bool(creds)}")
        print(f"current username : {webauth.current_user(path, env_user)}"
              f"{'' if creds else '  (from env / default; no file yet)'}")
        return 0

    # username
    user = args.user or webauth.current_user(path, env_user)
    if not args.user and sys.stdin.isatty():
        entered = input(f"Username [{user}]: ").strip()
        if entered:
            user = entered
    if not user:
        print("error: username cannot be empty", file=sys.stderr)
        return 2

    # password
    password = args.password
    if password is None:
        if not sys.stdin.isatty():
            print("error: no --password given and not running interactively", file=sys.stderr)
            return 2
        while True:
            password = getpass.getpass("New password: ")
            if not password:
                print("  password cannot be empty; try again.")
                continue
            confirm = getpass.getpass("Confirm password: ")
            if password != confirm:
                print("  passwords did not match; try again.")
                continue
            break

    webauth.save_creds(path, user, password)
    print(f"Updated WebUI credentials for user '{user}'.")
    print(f"Stored at: {path} (mode 600). No WebUI restart needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
