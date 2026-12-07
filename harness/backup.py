"""
Whole-instance backup and restore for ARTEX-NX. Stdlib only.

One `.tar.gz` holds everything an instance needs to come back on this or
another host:

  manifest.json                 format, app version, time, component list
  database/artexnx.db           consistent SQLite snapshot (online backup API)
  files/<component>[/...]       each instance component (see `components()`)
  system/etc/...                root-only system files (opt-in, CLI as root)

Components are LOGICAL names resolved against the instance they are written to
(honouring every ARTEXNX_* path override), so a backup taken from
/opt/artexnx restores cleanly into /srv/artexnx. Absolute paths stored in the
data (target / org logos) are rewritten to the new locations.

Restore is "replace everything": the live database content is swapped through
the SQLite backup API (safe while the WebUI holds connections), files are
staged first and then moved into place, and a `pre-restore` safety backup of
the current instance is taken before anything changes. Restore refuses while a
task is running or queued, and refuses a backup made by a NEWER ARTEX-NX
version. Tasks that were running when the backup was taken come back as
`interrupted` and are NOT auto-resumed (a restored instance must never start
sending traffic to targets on its own).

Deliberately NOT included: the Claude Code CLI login (~/.claude, per OS user;
run `claude` once on the new host), the scanner toolchain, the code itself
(install the same or a newer version first), and the generated logrotate.conf.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from dataclasses import dataclass

import branding
import logkit
import playbooks
import reports
import storage
import uisettings
import webauth
from version import get_version

FORMAT = 1
NAME_RE = re.compile(r"^artexnx-backup-\d{8}-\d{6}(?:-[A-Za-z0-9_-]{1,40})?\.tar\.gz$")
BACKUPS_DIRNAME = "backups"
UPDATE_DIRNAME = "update"        # WebUI updater request dir (data/update) — never backed up

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# Root-owned files written by install.sh (only readable/restorable as root).
SYSTEM_FILES = (
    "/etc/artexnx-agent.env",
    "/etc/artexnx-update.conf",
    "/etc/systemd/system/artexnx-agent.service",
    "/etc/systemd/system/artexnx-web.service",
    "/etc/systemd/system/artexnx-update.service",
    "/etc/systemd/system/artexnx-update.path",
    "/etc/systemd/system/artexnx-update.timer",
    "/etc/systemd/system/artexnx-logrotate.service",
    "/etc/systemd/system/artexnx-logrotate.timer",
)

# Files shipped inside a code directory that are NOT operator data.
_SHIPPED_SKIP = {"custom_importers": {"README.md", "_example.py"}}


class BackupError(Exception):
    """A user-facing backup/restore failure (message is safe to show)."""


@dataclass
class Component:
    name: str           # logical name (archive path files/<name>)
    path: str           # resolved absolute path on THIS instance
    kind: str           # "file" | "dir"
    mode: str = "replace"   # replace | add-missing (code-tree additions)
    optional: bool = False  # only included when asked (logs)
    desc: str = ""


# --------------------------------------------------------------------------- #
#  Paths
# --------------------------------------------------------------------------- #
def config_path() -> str:
    return os.path.abspath(os.environ.get("ARTEXNX_CONFIG", "config.json"))


def bounty_config_path(cfg: dict) -> str:
    return (os.environ.get("ARTEXNX_BOUNTY_CONFIG")
            or os.path.join(os.path.dirname(uisettings.settings_path(cfg)),
                            "bounty_importers.json"))


def bounty_export_root() -> str:
    return os.path.abspath(os.environ.get("ARTEXNX_BOUNTY_EXPORT")
                           or os.path.join(ROOT, "bounty-export"))


def backups_dir(cfg: dict) -> str:
    return os.environ.get("ARTEXNX_BACKUP_DIR") or os.path.join(
        storage.data_root(cfg), BACKUPS_DIRNAME)


def components(cfg: dict) -> list[Component]:
    """Every piece of instance state, resolved for this instance."""
    data = storage.data_root(cfg)
    comps = [
        Component("config", config_path(), "file",
                  desc="config.json (tool-agent + model-server connection and reasoner kept "
                       "from this host unless asked)"),
        Component("ui_settings", os.path.abspath(uisettings.settings_path(cfg)), "file",
                  desc="Settings: org name/logo, logging, auto-resume, playbook defaults"),
        Component("web_auth", os.path.abspath(webauth.auth_file_path(cfg)), "file",
                  desc="WebUI login (password hash)"),
        Component("bounty_config", os.path.abspath(bounty_config_path(cfg)), "file",
                  desc="Bounty importer settings (API tokens)"),
        Component("uploads", os.path.abspath(branding.uploads_dir(cfg)), "dir",
                  desc="Uploaded images (org logo)"),
        Component("targets", os.path.abspath(storage.targets_root(cfg)), "dir",
                  desc="Per-target files: scans, evidence, reports, uploads, exports"),
        Component("playbooks", os.path.abspath(playbooks.packs_dir(cfg)), "dir",
                  desc="Playbook packs (default, edited, learned)"),
        Component("bounty_exports", bounty_export_root(), "dir",
                  desc="Bounty import export files"),
        Component("report_templates", reports.TEMPLATE_DIR, "dir", mode="add-missing",
                  desc="Custom report templates (same-name files keep this install's copy)"),
        Component("themes", os.path.join(ROOT, "webui", "themes"), "dir", mode="add-missing",
                  desc="Custom WebUI themes (same-name files keep this install's copy)"),
        Component("custom_importers",
                  os.path.join(ROOT, "scripts", "bounty_importers", "custom"), "dir",
                  mode="add-missing", desc="Custom bounty importers"),
        Component("logs", os.path.abspath(logkit.log_dir(cfg)), "dir", optional=True,
                  mode="add-missing",   # the live log file is held open; never swap the dir
                  desc="Application logs (optional; old files are added back)"),
    ]
    # Anything else that lives next to the database is instance data too.
    known = {os.path.abspath(c.path) for c in comps}
    skip = {os.path.basename(os.path.abspath(cfg.get("db_path", "data/artexnx.db")))}
    skip |= {s + suf for s in list(skip) for suf in ("-wal", "-shm", "-journal")}
    skip |= {BACKUPS_DIRNAME, UPDATE_DIRNAME, ".restore-staging"}
    if os.path.isdir(data):
        for name in sorted(os.listdir(data)):
            p = os.path.join(data, name)
            if name in skip or p in known or name.startswith(".restore-"):
                continue
            comps.append(Component(f"data_extra/{name}", p,
                                   "dir" if os.path.isdir(p) else "file",
                                   desc="Other data-directory content"))
    # Legacy install-root dirs created by the installer, when they hold anything.
    iroot = logkit.install_root(cfg)
    for name in ("reports", "uploads", "playbooks"):
        p = os.path.join(iroot, name)
        if p not in known and os.path.isdir(p) and os.listdir(p):
            comps.append(Component(f"install_extra/{name}", p, "dir",
                                   desc="Legacy install-root folder"))
    return comps


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _vtuple(v: str) -> tuple:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(n) for n in nums[:3]) + (0,) * (3 - min(3, len(nums)))


def _now_name(label: str = "") -> str:
    label = re.sub(r"[^A-Za-z0-9_-]+", "-", (label or "").strip()).strip("-")[:40]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"artexnx-backup-{stamp}{'-' + label if label else ''}.tar.gz"


def valid_name(name: str) -> bool:
    return bool(NAME_RE.match(name or ""))


def backup_path(cfg: dict, name: str) -> str:
    if not valid_name(name):
        raise BackupError("Invalid backup name.")
    p = os.path.join(backups_dir(cfg), name)
    if not os.path.isfile(p):
        raise BackupError("No such backup.")
    return p


def _snapshot_db(db_path: str, dest: str) -> None:
    src = sqlite3.connect(db_path, timeout=30)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")   # single self-contained file
        finally:
            dst.close()
    finally:
        src.close()


def _add_tree(tar: tarfile.TarFile, path: str, arcbase: str, skip: set[str],
              drop=None) -> int:
    """Add regular files and dirs under `path` (symlinks and specials skipped).
    `drop(name)` -> True leaves a file out (packet captures, 0.48.0)."""
    n = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__"
                             and not os.path.islink(os.path.join(dirpath, d)))
        rel = os.path.relpath(dirpath, path)
        for f in sorted(filenames):
            if (rel == "." and f in skip) or (drop is not None and drop(f)):
                continue
            full = os.path.join(dirpath, f)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            arc = arcbase + "/" + (f if rel == "." else f"{rel}/{f}").replace(os.sep, "/")
            tar.add(full, arcname=arc, recursive=False)
            n += 1
    return n


def _tasks_busy(db_path: str) -> int:
    if not os.path.exists(db_path):
        return 0
    c = sqlite3.connect(db_path, timeout=30)
    try:
        return c.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0]
    except sqlite3.Error:
        return 0
    finally:
        c.close()


def _chown_like(path: str, ref: str) -> None:
    """When running as root (CLI via sudo), give restored files to the owner of
    `ref` (the instance's data dir) so the unprivileged services can use them."""
    if os.geteuid() != 0 or not os.path.exists(ref):
        return
    st = os.stat(ref)
    for dirpath, dirnames, filenames in os.walk(path) if os.path.isdir(path) else [
            (os.path.dirname(path), [], [os.path.basename(path)])]:
        for n in [dirpath] + [os.path.join(dirpath, x) for x in dirnames + filenames]:
            try:
                os.chown(n, st.st_uid, st.st_gid)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
#  Create / list / delete
# --------------------------------------------------------------------------- #
def create_backup(cfg: dict, *, include_logs: bool = False, include_system: bool = False,
                  label: str = "", out_dir: str | None = None,
                  include_captures: bool = False) -> dict:
    """Write a backup archive; returns its info dict (see `info_for`). Packet
    captures under targets/ (pcap, TLS keys) are left out unless include_captures."""
    out_dir = out_dir or backups_dir(cfg)
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    if include_system:
        unreadable = [p for p in SYSTEM_FILES if os.path.exists(p) and not os.access(p, os.R_OK)]
        if unreadable:
            raise BackupError("System files need root to read (run the CLI with sudo): "
                              + ", ".join(unreadable))
    db_path = os.path.abspath(cfg.get("db_path", "data/artexnx.db"))
    name = _now_name(label)
    final, n = os.path.join(out_dir, name), 1
    while os.path.exists(final):           # same second + same label: never overwrite
        n += 1
        name = _now_name(f"{label or 'b'}-{n}")
        final = os.path.join(out_dir, name)
    tmp_fd, tmp_tar = tempfile.mkstemp(prefix=".partial-", suffix=".tar.gz", dir=out_dir)
    os.close(tmp_fd)
    manifest = {
        "format": FORMAT, "app": "ARTEX-NX", "app_version": get_version(),
        "created_at": int(time.time()), "label": label or "",
        "data_root": storage.data_root(cfg), "components": {},
        "include_logs": bool(include_logs), "include_system": False,
        "include_captures": bool(include_captures),
    }
    try:
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=".snap-") as td, \
                tarfile.open(tmp_tar, "w:gz") as tar:
            snap = os.path.join(td, "artexnx.db")
            if os.path.exists(db_path):
                _snapshot_db(db_path, snap)
                tar.add(snap, arcname="database/artexnx.db", recursive=False)
                manifest["database"] = {"present": True, "bytes": os.path.getsize(snap)}
            else:
                manifest["database"] = {"present": False}
            for c in components(cfg):
                if c.optional and not include_logs:
                    continue
                entry = {"path": c.path, "kind": c.kind, "mode": c.mode, "present": False}
                arc = f"files/{c.name}"
                if c.kind == "file" and os.path.isfile(c.path):
                    tar.add(c.path, arcname=arc, recursive=False)
                    entry.update(present=True, files=1)
                elif c.kind == "dir" and os.path.isdir(c.path):
                    skip = _SHIPPED_SKIP.get(c.name, set())
                    if os.path.abspath(c.path) == os.path.abspath(out_dir):
                        continue
                    drop = (storage.is_capture_file
                            if c.name == "targets" and not include_captures else None)
                    entry.update(present=True, files=_add_tree(tar, c.path, arc, skip, drop))
                manifest["components"][c.name] = entry
            if include_system:
                sysfiles = []
                for p in SYSTEM_FILES:
                    if os.path.isfile(p):
                        tar.add(p, arcname="system" + p, recursive=False)
                        sysfiles.append(p)
                manifest["include_system"] = True
                manifest["system_files"] = sysfiles
            raw = json.dumps(manifest, indent=2).encode()
            ti = tarfile.TarInfo("manifest.json")
            ti.size, ti.mtime, ti.mode = len(raw), int(time.time()), 0o600
            tar.addfile(ti, io.BytesIO(raw))
        os.chmod(tmp_tar, 0o600)     # holds password hashes and tokens
        os.replace(tmp_tar, final)
    except BackupError:
        raise
    except Exception as e:
        try:
            os.remove(tmp_tar)
        except OSError:
            pass
        raise BackupError(f"Backup failed: {e}") from e
    return info_for(final)


def read_manifest(path: str) -> dict:
    try:
        with tarfile.open(path, "r:gz") as tar:
            m = tar.extractfile("manifest.json")
            if m is None:
                raise KeyError
            return json.loads(m.read())
    except (KeyError, tarfile.TarError, OSError, ValueError) as e:
        raise BackupError("Not an ARTEX-NX instance backup (no readable manifest).") from e


def info_for(path: str) -> dict:
    m = read_manifest(path)
    return {"name": os.path.basename(path), "bytes": os.path.getsize(path),
            "created_at": m.get("created_at"), "app_version": m.get("app_version", ""),
            "label": m.get("label", ""), "include_logs": m.get("include_logs", False),
            "include_captures": m.get("include_captures", False),
            "include_system": m.get("include_system", False),
            "components": sorted(k for k, v in m.get("components", {}).items()
                                 if v.get("present"))}


def list_backups(cfg: dict) -> list[dict]:
    d = backups_dir(cfg)
    out = []
    if os.path.isdir(d):
        for n in sorted(os.listdir(d), reverse=True):
            if valid_name(n):
                try:
                    out.append(info_for(os.path.join(d, n)))
                except BackupError:
                    out.append({"name": n, "bytes": os.path.getsize(os.path.join(d, n)),
                                "error": "unreadable"})
    return out


def delete_backup(cfg: dict, name: str) -> None:
    os.remove(backup_path(cfg, name))


def store_upload(cfg: dict, stream_save, filename: str = "") -> dict:
    """Save an uploaded archive into the backups dir after validating it.
    `stream_save(path)` writes the upload to `path` (e.g. werkzeug FileStorage.save)."""
    d = backups_dir(cfg)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".upload-", suffix=".tar.gz", dir=d)
    os.close(fd)
    try:
        stream_save(tmp)
        verify(tmp)
        name = os.path.basename(filename or "")
        if not valid_name(name) or os.path.exists(os.path.join(d, name)):
            name = _now_name("uploaded")
        os.chmod(tmp, 0o600)
        os.replace(tmp, os.path.join(d, name))
        return info_for(os.path.join(d, name))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# --------------------------------------------------------------------------- #
#  Verify / restore
# --------------------------------------------------------------------------- #
def _safe_members(tar: tarfile.TarFile) -> list[tarfile.TarInfo]:
    out = []
    for m in tar.getmembers():
        n = m.name
        parts = n.split("/")
        if (n.startswith("/") or "\\" in n or any(p in ("", ".", "..") for p in parts)
                or not (m.isfile() or m.isdir())):
            raise BackupError(f"Unsafe entry in backup: {n!r}")
        if parts[0] not in ("manifest.json", "database", "files", "system"):
            raise BackupError(f"Unexpected entry in backup: {n!r}")
        out.append(m)
    return out


def verify(path: str) -> dict:
    """Validate structure + version; returns the manifest."""
    m = read_manifest(path)
    if m.get("app") != "ARTEX-NX" or m.get("format") != FORMAT:
        raise BackupError("Unsupported backup format.")
    if _vtuple(m.get("app_version", "")) > _vtuple(get_version()):
        raise BackupError(f"This backup was made by ARTEX-NX {m.get('app_version')}, newer "
                          f"than this install ({get_version()}). Update first, then restore.")
    try:
        with tarfile.open(path, "r:gz") as tar:
            _safe_members(tar)
    except tarfile.TarError as e:
        raise BackupError(f"Corrupt backup archive: {e}") from e
    return m


def _extract(path: str, dest: str) -> None:
    with tarfile.open(path, "r:gz") as tar:
        for m in _safe_members(tar):
            target = os.path.join(dest, *m.name.split("/"))
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tar.extractfile(m)
            with open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, m.mode & 0o777 or 0o600)


def _replace_path(src: str | None, dst: str, kind: str, trash: str) -> None:
    """Move `src` into place at `dst`, parking the current `dst` in `trash`.
    src None = the component was absent in the backup -> remove the current one."""
    if os.path.lexists(dst):
        os.makedirs(trash, exist_ok=True)
        shutil.move(dst, os.path.join(trash, f"{len(os.listdir(trash))}-{os.path.basename(dst)}"))
    if src is None:
        return
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    shutil.move(src, dst)


def _add_missing(src: str, dst: str, skip: set[str]) -> int:
    n = 0
    for dirpath, _dirs, files in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        for f in files:
            if rel == "." and f in skip:
                continue
            target = os.path.join(dst, f) if rel == "." else os.path.join(dst, rel, f)
            if not os.path.exists(target):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(os.path.join(dirpath, f), target)
                n += 1
    return n


def _merge_config(restored: str, current: str, keep_connection: bool) -> dict:
    with open(restored) as f:
        new = json.load(f)
    cur = {}
    if os.path.exists(current):
        try:
            with open(current) as f:
                cur = json.load(f)
        except (OSError, ValueError):
            cur = {}
    keep = ["db_path", "web_auth_file"] + (list(CONNECTION_KEYS) if keep_connection else [])
    for k in keep:
        if k in cur:
            new[k] = cur[k]
        elif k == "db_path":
            new.pop(k, None)     # never carry the old host's path; defaults apply
    return new


# Host-specific connection settings: kept from THIS host on restore unless the
# operator asks for the backup's (restore_connection). The reasoner + model server
# belong here too: they describe what is installed on this host (a backup from a
# Claude host must not point a local-model host at Claude, or vice versa).
CONNECTION_KEYS = ("agent_url", "agent_token", "kali_url", "kali_token",
                   "reasoner", "llm_url", "llm_token", "llm_model")


def restore_backup(cfg: dict, path: str, *, restore_connection: bool = False,
                   include_system: bool = False, safety_backup: bool = True) -> dict:
    """Replace this instance's state with the backup at `path`. Returns a report."""
    m = verify(path)
    db_path = os.path.abspath(cfg.get("db_path", "data/artexnx.db"))
    busy = _tasks_busy(db_path)
    if busy:
        raise BackupError(f"{busy} task(s) are running. Stop them (or wait) before restoring.")
    if include_system:
        if not m.get("include_system"):
            raise BackupError("This backup has no system files.")
        if os.geteuid() != 0:
            raise BackupError("Restoring system files needs root (run the CLI with sudo).")

    report: dict = {"backup": os.path.basename(path), "from_version": m.get("app_version"),
                    "restored": [], "removed": [], "added_missing": {}, "safety_backup": None,
                    "notes": []}
    if safety_backup and os.path.exists(db_path):
        report["safety_backup"] = create_backup(cfg, label="pre-restore")["name"]

    data_root = storage.data_root(cfg)
    os.makedirs(data_root, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".restore-staging-", dir=data_root)
    trash = os.path.join(stage, "_replaced")
    try:
        _extract(path, os.path.join(stage, "x"))
        x = os.path.join(stage, "x")

        # 1) database — swap content through the backup API (live-connection safe)
        snap = os.path.join(x, "database", "artexnx.db")
        if os.path.exists(snap):
            src = sqlite3.connect(snap)
            try:
                ok = src.execute("PRAGMA integrity_check").fetchone()[0]
                if ok != "ok":
                    raise BackupError(f"Database in backup failed integrity check: {ok}")
                os.makedirs(os.path.dirname(db_path), exist_ok=True)
                dst = sqlite3.connect(db_path, timeout=30)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            report["restored"].append("database")

        # 2) files, per component of THIS instance
        comps = {c.name: c for c in components(cfg)}
        mcomps = m.get("components", {})
        old_to_new: list[tuple[str, str]] = []
        cfg_file = None
        for name, entry in mcomps.items():
            if name.startswith(("data_extra/", "install_extra/")) and name not in comps:
                base = (data_root if name.startswith("data_extra/")
                        else logkit.install_root(cfg))
                comps[name] = Component(name, os.path.join(base, name.split("/", 1)[1]),
                                        entry.get("kind", "file"))
            c = comps.get(name)
            if c is None:
                report["notes"].append(f"skipped unknown component {name}")
                continue
            if entry.get("path") and entry["path"] != c.path:
                old_to_new.append((entry["path"], c.path))
            src = os.path.join(x, "files", *name.split("/"))
            if c.mode == "add-missing":
                if os.path.isdir(src):
                    n = _add_missing(src, c.path, _SHIPPED_SKIP.get(name, set()))
                    report["added_missing"][name] = n
                continue
            if name == "config":
                if os.path.isfile(src):
                    cfg_file = src
                continue
            if not entry.get("present"):
                if os.path.lexists(c.path):
                    _replace_path(None, c.path, c.kind, trash)
                    report["removed"].append(name)
                continue
            if not os.path.exists(src):
                if c.kind == "dir":
                    os.makedirs(src, exist_ok=True)    # an empty dir in the backup
                else:
                    continue
            _replace_path(src, c.path, c.kind, trash)
            _chown_like(c.path, data_root)
            report["restored"].append(name)

        # 3) components present here but absent from the backup's instance
        for name, c in comps.items():
            if (name.startswith("data_extra/") and name not in mcomps
                    and os.path.lexists(c.path)):
                _replace_path(None, c.path, c.kind, trash)
                report["removed"].append(name)

        # 4) config.json — merged so this host's db path (and agent link) survive
        if cfg_file:
            cur = config_path()
            merged = _merge_config(cfg_file, cur, keep_connection=not restore_connection)
            tmp = cur + ".restore-tmp"
            with open(tmp, "w") as f:
                json.dump(merged, f, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, cur)
            _chown_like(cur, data_root)
            report["restored"].append("config")
            report["notes"].append("Restart artexnx-web to load the restored config.json.")

        # 5) system files (root only)
        if include_system:
            for p in m.get("system_files", []):
                if p not in SYSTEM_FILES:
                    continue
                src = os.path.join(x, "system", *p.strip("/").split("/"))
                if os.path.isfile(src):
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    shutil.copy2(src, p)
                    os.chmod(p, 0o600 if p.endswith((".env", "-web.service")) else 0o644)
                    report["restored"].append(p)
            report["notes"].append("Run: systemctl daemon-reload && systemctl restart "
                                   "artexnx-agent artexnx-web")

        # 6) post-fixups in the restored database / settings
        _post_restore(cfg, db_path, old_to_new, report)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return report


def _remap(p: str, pairs: list[tuple[str, str]]) -> str:
    for old, new in sorted(pairs, key=lambda t: -len(t[0])):
        if p == old or p.startswith(old.rstrip("/") + "/"):
            return new + p[len(old):]
    return p


def _post_restore(cfg: dict, db_path: str, pairs: list[tuple[str, str]], report: dict) -> None:
    from graph import Graph
    Graph(db_path)          # applies schema migrations for an older backup
    c = sqlite3.connect(db_path, timeout=30)
    try:
        with c:
            n = c.execute("UPDATE tasks SET status='interrupted' WHERE status='running'").rowcount
            c.execute("UPDATE tasks SET resume_pending=0, resume_rank=0")
            if n:
                report["notes"].append(f"{n} task(s) that were running at backup time are "
                                       "marked interrupted; restart them manually.")
            if pairs:
                for cid, lp in c.execute("SELECT id, logo_path FROM companies").fetchall():
                    if lp and _remap(lp, pairs) != lp:
                        c.execute("UPDATE companies SET logo_path=? WHERE id=?",
                                  (_remap(lp, pairs), cid))
    finally:
        c.close()
    if pairs:
        s = uisettings.load_settings(cfg)
        lp = s.get("org_logo_path", "")
        if lp and _remap(lp, pairs) != lp:
            uisettings.save_settings(cfg, {"org_logo_path": _remap(lp, pairs)})
