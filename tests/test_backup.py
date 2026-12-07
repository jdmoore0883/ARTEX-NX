"""Regression tests: whole-instance backup and restore (harness/backup.py).

Run:  python3 -m unittest discover -s tests

Two throw-away instances (A and B) with DIFFERENT layouts live in a temp dir;
A is backed up and restored into B. Code-tree components (report templates,
themes, custom importers) are redirected into the temp dir too, so the repo is
never written.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from contextlib import contextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import backup  # noqa: E402
import reports  # noqa: E402
import uisettings  # noqa: E402
from graph import Graph  # noqa: E402

_ENV_KEYS = ("ARTEXNX_CONFIG", "ARTEXNX_DB", "ARTEXNX_UI_SETTINGS", "ARTEXNX_LOG_DIR",
             "ARTEXNX_UPLOADS", "ARTEXNX_PLAYBOOKS_DIR", "ARTEXNX_WEB_AUTH_FILE",
             "ARTEXNX_BOUNTY_CONFIG", "ARTEXNX_BOUNTY_EXPORT", "ARTEXNX_BACKUP_DIR")


class Instance:
    """A fake install: <root>/config.json, <root>/data/..., fake code tree."""

    def __init__(self, base: str, name: str):
        self.root = os.path.join(base, name)
        self.data = os.path.join(self.root, "data")
        self.code = os.path.join(self.root, "code")
        for d in (self.data, os.path.join(self.code, "webui", "themes"),
                  os.path.join(self.code, "scripts", "bounty_importers", "custom"),
                  os.path.join(self.code, "harness", "report_templates")):
            os.makedirs(d, exist_ok=True)
        self.cfg = {"db_path": os.path.join(self.data, "artexnx.db")}
        with open(os.path.join(self.root, "config.json"), "w") as f:
            json.dump({"db_path": self.cfg["db_path"], "agent_url": f"http://{name}.example:8799",
                       "agent_token": f"token-{name}", "model": f"model-{name}",
                       "reasoner": "claude" if name == "a" else "local",
                       "llm_url": f"http://{name}.example:8798", "llm_token": f"llm-{name}"}, f)

    @contextmanager
    def active(self):
        old = {k: os.environ.get(k) for k in _ENV_KEYS}
        old_root, old_tpl = backup.ROOT, reports.TEMPLATE_DIR
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["ARTEXNX_CONFIG"] = os.path.join(self.root, "config.json")
        os.environ["ARTEXNX_LOG_DIR"] = os.path.join(self.root, "logs")
        os.environ["ARTEXNX_BOUNTY_EXPORT"] = os.path.join(self.root, "bounty-export")
        backup.ROOT = self.code
        reports.TEMPLATE_DIR = os.path.join(self.code, "harness", "report_templates")
        try:
            yield self.cfg
        finally:
            backup.ROOT, reports.TEMPLATE_DIR = old_root, old_tpl
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class BackupRestoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="artexnx-backup-test-")
        self.a = Instance(self.tmp, "a")
        self.b = Instance(self.tmp, "b")

    def _populate_a(self):
        with self.a.active() as cfg:
            g = Graph(cfg["db_path"])
            cid = g.create_company("Acme")
            logo = os.path.join(self.a.data, "uploads", "org.png")
            _write(logo, "png")
            uisettings.save_settings(cfg, {"org_name": "Acme Testing", "org_logo_path": logo})
            with g.tx() as c:
                c.execute("UPDATE companies SET logo_path=? WHERE id=?",
                          (os.path.join(self.a.data, "targets", cid, "uploads", "logo.png"), cid))
            self.tid = g.create_task(cid, "T", "G")
            g.set_task_status(self.tid, "running")
            _write(os.path.join(self.a.data, "targets", cid, "tasks", self.tid, "scans",
                                "001_nmap_acme.test.txt"), "scan output")
            _write(os.path.join(self.a.data, "web_auth.json"), '{"user":"jane"}')
            _write(os.path.join(self.a.data, "bounty_importers.json"), "{}")
            _write(os.path.join(self.a.data, "notes.txt"), "extra data file")
            _write(os.path.join(self.a.data, "update", "request.json"), "{}")
            _write(os.path.join(self.a.root, "bounty-export", "h1", "x.json"), "[]")
            tpl = os.path.join(self.a.code, "harness", "report_templates")
            _write(os.path.join(tpl, "technical.md"), "EDITED shipped template")
            _write(os.path.join(tpl, "custom-acme.md"), "# custom")
            _write(os.path.join(self.a.code, "webui", "themes", "neon.css"), ":root{}")
            _write(os.path.join(self.a.root, "logs", "artexnx.log"), "old log")
            return cid

    def test_captures_left_out_unless_asked(self):
        """0.48.0: pcap / TLS key files under targets/ are big and sensitive;
        a backup skips them unless include_captures."""
        cid = self._populate_a()
        scans = os.path.join(self.a.data, "targets", cid, "tasks", self.tid, "scans")
        for n in ("abc.pcap", "abc.keys", "abc.dsb.pcapng"):
            _write(os.path.join(scans, n), "capture")
        with self.a.active() as cfg:
            for inc in (False, True):
                info = backup.create_backup(cfg, label=f"cap{int(inc)}", include_captures=inc)
                with tarfile.open(os.path.join(backup.backups_dir(cfg), info["name"])) as t:
                    names = t.getnames()
                caps = [n for n in names if n.endswith((".pcap", ".keys", ".pcapng"))]
                self.assertEqual(len(caps), 3 if inc else 0, caps)
                self.assertTrue(any(n.endswith("001_nmap_acme.test.txt") for n in names))
                self.assertEqual(info.get("include_captures"), inc)

    def test_roundtrip_into_other_instance(self):
        cid = self._populate_a()
        with self.a.active() as cfg:
            info = backup.create_backup(cfg, include_logs=True, label="move")
            src = os.path.join(backup.backups_dir(cfg), info["name"])
            self.assertTrue(backup.valid_name(info["name"]))
            self.assertEqual(os.stat(src).st_mode & 0o777, 0o600)
            with tarfile.open(src) as t:
                names = t.getnames()
            self.assertNotIn("files/data_extra/update/request.json", names)
            self.assertFalse(any(n.startswith("files/data_extra/backups") for n in names))

        with self.b.active() as cfg:
            Graph(cfg["db_path"]).create_company("Old B target")
            _write(os.path.join(self.b.data, "stale.txt"), "only in B")
            tpl_b = os.path.join(self.b.code, "harness", "report_templates")
            _write(os.path.join(tpl_b, "technical.md"), "B shipped template")
            rep = backup.restore_backup(cfg, src)

            g = Graph(cfg["db_path"])
            names = [c["name"] for c in g.list_companies()]
            self.assertEqual(names, ["Acme"])
            t = g.get_task(self.tid)
            self.assertEqual(t["status"], "interrupted")
            self.assertEqual(t["resume_pending"], 0)
            # files
            self.assertTrue(os.path.exists(os.path.join(
                self.b.data, "targets", cid, "tasks", self.tid, "scans", "001_nmap_acme.test.txt")))
            self.assertTrue(os.path.exists(os.path.join(self.b.data, "notes.txt")))
            self.assertFalse(os.path.exists(os.path.join(self.b.data, "stale.txt")))
            self.assertTrue(os.path.exists(os.path.join(self.b.root, "bounty-export", "h1", "x.json")))
            # code-tree additions: missing added, same name kept
            with open(os.path.join(tpl_b, "technical.md")) as f:
                self.assertEqual(f.read(), "B shipped template")
            self.assertTrue(os.path.exists(os.path.join(tpl_b, "custom-acme.md")))
            self.assertTrue(os.path.exists(os.path.join(self.b.code, "webui", "themes", "neon.css")))
            self.assertTrue(os.path.exists(os.path.join(self.b.root, "logs", "artexnx.log")))
            # absolute paths remapped to B
            s = uisettings.load_settings(cfg)
            self.assertEqual(s["org_name"], "Acme Testing")
            self.assertTrue(s["org_logo_path"].startswith(self.b.data))
            self.assertTrue(g.get_company(cid)["logo_path"].startswith(self.b.data))
            # config: settings restored, B's db path + agent link kept
            with open(os.path.join(self.b.root, "config.json")) as f:
                conf = json.load(f)
            self.assertEqual(conf["model"], "model-a")
            self.assertEqual(conf["agent_token"], "token-b")
            # the reasoner + model-server link describe THIS host: kept too
            self.assertEqual(conf["reasoner"], "local")
            self.assertEqual(conf["llm_token"], "llm-b")
            self.assertEqual(conf["db_path"], self.b.cfg["db_path"])
            # safety backup of B taken first
            self.assertTrue(rep["safety_backup"])
            self.assertIn(rep["safety_backup"],
                          [b["name"] for b in backup.list_backups(cfg)])

    def test_restore_connection_option(self):
        self._populate_a()
        with self.a.active() as cfg:
            src = os.path.join(backup.backups_dir(cfg), backup.create_backup(cfg)["name"])
        with self.b.active() as cfg:
            backup.restore_backup(cfg, src, restore_connection=True, safety_backup=False)
            with open(os.path.join(self.b.root, "config.json")) as f:
                conf = json.load(f)
                self.assertEqual(conf["agent_token"], "token-a")
                self.assertEqual(conf["llm_token"], "llm-a")
                self.assertEqual(conf["reasoner"], "claude")

    def test_refuses_while_task_running(self):
        self._populate_a()
        with self.a.active() as cfg:
            src = os.path.join(backup.backups_dir(cfg), backup.create_backup(cfg)["name"])
            with self.assertRaises(backup.BackupError):
                backup.restore_backup(cfg, src)      # A still has task t1 'running'

    def test_refuses_newer_version_and_unsafe_members(self):
        bad = os.path.join(self.tmp, "artexnx-backup-20990101-000000.tar.gz")

        def make(manifest: dict, extra: str | None = None):
            with tarfile.open(bad, "w:gz") as t:
                raw = json.dumps(manifest).encode()
                ti = tarfile.TarInfo("manifest.json")
                ti.size = len(raw)
                t.addfile(ti, io.BytesIO(raw))
                if extra:
                    ti = tarfile.TarInfo(extra)
                    ti.size = 1
                    t.addfile(ti, io.BytesIO(b"x"))

        make({"app": "ARTEX-NX", "format": backup.FORMAT, "app_version": "999.0.0"})
        with self.assertRaisesRegex(backup.BackupError, "newer"):
            backup.verify(bad)
        make({"app": "ARTEX-NX", "format": backup.FORMAT, "app_version": "0.0.1"},
             "files/../../evil")
        with self.assertRaisesRegex(backup.BackupError, "Unsafe"):
            backup.verify(bad)
        _write(bad, "not a tarball")
        with self.assertRaises(backup.BackupError):
            backup.verify(bad)

    def test_upload_and_delete(self):
        self._populate_a()
        with self.a.active() as cfg:
            src = os.path.join(backup.backups_dir(cfg), backup.create_backup(cfg)["name"])
        with self.b.active() as cfg:
            with open(src, "rb") as f:
                blob = f.read()

            def saver(p):
                with open(p, "wb") as out:
                    out.write(blob)
            info = backup.store_upload(cfg, saver, os.path.basename(src))
            self.assertEqual(info["name"], os.path.basename(src))
            with self.assertRaises(backup.BackupError):
                backup.store_upload(cfg, lambda p: _write(p, "junk"), "x.tar.gz")
            backup.delete_backup(cfg, info["name"])
            self.assertEqual(backup.list_backups(cfg), [])
            with self.assertRaises(backup.BackupError):
                backup.backup_path(cfg, "../config.json")

    def test_db_snapshot_is_consistent_with_wal(self):
        with self.a.active() as cfg:
            g = Graph(cfg["db_path"])
            g.create_company("Acme WAL")
            # a second open connection must not block / corrupt the snapshot
            held = sqlite3.connect(cfg["db_path"])
            try:
                src = os.path.join(backup.backups_dir(cfg), backup.create_backup(cfg)["name"])
            finally:
                held.close()
            with tarfile.open(src) as t:
                t.extract("database/artexnx.db", self.tmp, filter="data")
            c = sqlite3.connect(os.path.join(self.tmp, "database", "artexnx.db"))
            self.assertEqual(c.execute("SELECT name FROM companies").fetchone()[0], "Acme WAL")
            c.close()


if __name__ == "__main__":
    unittest.main()
