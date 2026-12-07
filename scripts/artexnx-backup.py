#!/usr/bin/env python3
"""
ARTEX-NX whole-instance backup / restore (CLI). Same code as the WebUI
(Settings -> Backup & restore) and the API (/api/v1/backups).

Examples:
  python3 scripts/artexnx-backup.py create                    # -> data/backups/
  python3 scripts/artexnx-backup.py create --logs --label before-upgrade
  sudo python3 scripts/artexnx-backup.py create --system      # + /etc service files & agent token
  python3 scripts/artexnx-backup.py list
  python3 scripts/artexnx-backup.py verify artexnx-backup-20261129-101500.tar.gz
  python3 scripts/artexnx-backup.py restore /path/to/artexnx-backup-....tar.gz --yes
  sudo python3 scripts/artexnx-backup.py restore FILE --yes --system --restore-connection

Restore REPLACES this instance's data (a 'pre-restore' backup is taken first).
Stop running tasks first; restart artexnx-web afterwards. Use --config (or
ARTEXNX_CONFIG) to point at an installed instance, e.g. /opt/artexnx/config.json.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ARTEX-NX whole-instance backup / restore")
    ap.add_argument("--config", help="path to the instance's config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="write a backup into the backups dir")
    c.add_argument("--logs", action="store_true", help="include application logs")
    c.add_argument("--captures", action="store_true",
                   help="include packet captures (pcap + TLS keys) under targets/")
    c.add_argument("--system", action="store_true",
                   help="include root-only files: /etc/artexnx-*.env/conf + systemd units (root)")
    c.add_argument("--label", default="", help="short label added to the file name")
    c.add_argument("--out", help="write the archive to this directory instead")
    sub.add_parser("list", help="list backups in the backups dir")
    v = sub.add_parser("verify", help="check an archive (name in the backups dir, or a path)")
    v.add_argument("backup")
    r = sub.add_parser("restore", help="REPLACE this instance with a backup")
    r.add_argument("backup", help="name in the backups dir, or a path to an archive")
    r.add_argument("--yes", action="store_true", help="confirm: replace all current data")
    r.add_argument("--restore-connection", action="store_true",
                   help="also restore the tool-agent URL/token from the backup")
    r.add_argument("--system", action="store_true",
                   help="also restore the /etc files + systemd units (root)")
    r.add_argument("--no-safety-backup", action="store_true",
                   help="skip the automatic 'pre-restore' backup")
    d = sub.add_parser("delete", help="delete a backup from the backups dir")
    d.add_argument("name")
    a = ap.parse_args(argv)

    if a.config:
        os.environ["ARTEXNX_CONFIG"] = os.path.abspath(a.config)
    import backup
    from config import load_config
    cfg = load_config()

    def resolve(ref: str) -> str:
        return os.path.abspath(ref) if os.path.isfile(ref) else backup.backup_path(cfg, ref)

    try:
        if a.cmd == "create":
            info = backup.create_backup(cfg, include_logs=a.logs, include_system=a.system,
                                        label=a.label, out_dir=a.out,
                                        include_captures=a.captures)
            where = os.path.join(a.out or backup.backups_dir(cfg), info["name"])
            print(f"Backup written: {where} ({_human(info['bytes'])})")
            print("It contains password hashes and tokens: store it somewhere safe.")
        elif a.cmd == "list":
            rows = backup.list_backups(cfg)
            if not rows:
                print(f"No backups in {backup.backups_dir(cfg)}")
            for b in rows:
                extra = " +logs" if b.get("include_logs") else ""
                extra += " +system" if b.get("include_system") else ""
                print(f"{b['name']}  {_human(b['bytes'])}  v{b.get('app_version', '?')}{extra}"
                      + (f"  [{b['error']}]" if b.get("error") else ""))
        elif a.cmd == "verify":
            m = backup.verify(resolve(a.backup))
            present = [k for k, e in m.get("components", {}).items() if e.get("present")]
            print(f"OK: ARTEX-NX {m.get('app_version')} backup; components: {', '.join(present)}"
                  + ("; includes system files" if m.get("include_system") else ""))
        elif a.cmd == "restore":
            if not a.yes:
                print("Restore replaces ALL data on this instance. Re-run with --yes.",
                      file=sys.stderr)
                return 2
            rep = backup.restore_backup(cfg, resolve(a.backup),
                                        restore_connection=a.restore_connection,
                                        include_system=a.system,
                                        safety_backup=not a.no_safety_backup)
            print(json.dumps(rep, indent=2))
        elif a.cmd == "delete":
            backup.delete_backup(cfg, a.name)
            print(f"Deleted {a.name}")
    except backup.BackupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
