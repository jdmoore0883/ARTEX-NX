"""
Logging for ARTEX-NX.

Goals:
  * One local log file the WebUI can show and offer for download.
  * Three operator-selectable levels: none / error / debug.
  * Messages rich enough that a future Claude (or human) can diagnose a problem
    and its fix from the log alone: ISO timestamps, level, component, and
    key=value context (task, intent, tool, argv, exit_code, duration), with full
    tracebacks on errors.
  * Rotation is handled by system logrotate (daily + compress), NOT Python — the
    file handler uses copytruncate-friendly plain append, and logkit can write
    the logrotate conf the installer / WebUI use.

Stdlib only. Both the WebUI and the CLI call setup_logging() once; everything
else calls get_logger().
"""

from __future__ import annotations

import glob
import gzip
import logging
import os
from typing import Optional

LOGGER_NAME = "artexnx"

# "none" uses a threshold above CRITICAL so nothing is emitted.
LEVELS = {
    "none": 100,
    "error": logging.WARNING,   # errors + warnings
    "debug": logging.DEBUG,     # everything
}
VALID_LEVELS = list(LEVELS)

_FMT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"

_configured = False


# ---------- paths ----------
def install_root(cfg: dict) -> str:
    """Install/app root: the parent of the data dir (…/<root>/data/artexnx.db)."""
    db = os.path.abspath(cfg.get("db_path", "data/artexnx.db"))
    return os.path.dirname(os.path.dirname(db))


def log_dir(cfg: dict) -> str:
    return os.environ.get("ARTEXNX_LOG_DIR") or os.path.join(install_root(cfg), "logs")


def log_file(cfg: dict) -> str:
    return os.path.join(log_dir(cfg), "artexnx.log")


def logrotate_conf_path(cfg: dict) -> str:
    return (os.environ.get("ARTEXNX_LOGROTATE_CONF")
            or os.path.join(install_root(cfg), "logrotate.conf"))


def logrotate_state_path(cfg: dict) -> str:
    return os.path.join(log_dir(cfg), ".logrotate.state")


# ---------- setup ----------
def setup_logging(cfg: dict, level_name: str = "error") -> logging.Logger:
    global _configured
    logger = logging.getLogger(LOGGER_NAME)
    d = log_dir(cfg)
    os.makedirs(d, exist_ok=True)

    if not _configured:
        # file handler (append; logrotate uses copytruncate so the handle stays valid)
        fh = logging.FileHandler(log_file(cfg), encoding="utf-8")
        fh.setLevel(0)
        fh.setFormatter(logging.Formatter(_FMT, datefmt=_DATEFMT))
        logger.addHandler(fh)
        # also echo to stderr (journald captures it for the service)
        sh = logging.StreamHandler()
        sh.setLevel(0)
        sh.setFormatter(logging.Formatter(_FMT, datefmt=_DATEFMT))
        logger.addHandler(sh)
        logger.propagate = False
        _configured = True

    set_level(level_name)
    return logger


def set_level(level_name: str) -> None:
    logging.getLogger(LOGGER_NAME).setLevel(LEVELS.get(level_name, logging.WARNING))


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def kv(**pairs) -> str:
    """Render context as compact key=value pairs for grep-friendly logs."""
    out = []
    for k, v in pairs.items():
        if v is None:
            continue
        s = str(v)
        if " " in s or "=" in s:
            s = '"' + s.replace('"', "'") + '"'
        out.append(f"{k}={s}")
    return " ".join(out)


# ---------- reading logs for the WebUI ----------
def list_log_files(cfg: dict) -> list[dict]:
    """All log files (current + rotated), newest first, with size + name."""
    d = log_dir(cfg)
    if not os.path.isdir(d):
        return []
    paths = []
    for pat in ("artexnx.log", "artexnx.log.*"):
        paths += glob.glob(os.path.join(d, pat))
    files = []
    for p in sorted(set(paths)):
        try:
            st = os.stat(p)
            files.append({"name": os.path.basename(p), "size": st.st_size,
                          "mtime": st.st_mtime})
        except OSError:
            pass
    files.sort(key=lambda f: f["mtime"], reverse=True)
    return files


def safe_log_path(cfg: dict, name: str) -> Optional[str]:
    """Resolve a log file name to a path inside log_dir, or None if invalid."""
    if "/" in name or "\\" in name or name.startswith("."):
        return None
    valid = {f["name"] for f in list_log_files(cfg)}
    if name not in valid:
        return None
    return os.path.join(log_dir(cfg), name)


def tail(cfg: dict, lines: int = 300) -> str:
    """Last N lines of the current log file."""
    path = log_file(cfg)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = 8192
            data = b""
            while size > 0 and data.count(b"\n") <= lines:
                step = min(block, size)
                size -= step
                f.seek(size)
                data = f.read(step) + data
        text = data.decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except OSError as e:  # noqa: BLE001
        return f"(could not read log: {e})"


def read_log_bytes(path: str) -> bytes:
    """Read a (possibly .gz) rotated log for download/preview."""
    if path.endswith(".gz"):
        with gzip.open(path, "rb") as f:
            return f.read()
    with open(path, "rb") as f:
        return f.read()


# ---------- logrotate conf ----------
def logrotate_conf_text(cfg: dict, retention_days: int, run_user: str = "",
                        run_group: str = "", last_rotation: str = "") -> str:
    import datetime as _d
    f = log_file(cfg)
    su = f"    su {run_user} {run_group or run_user}\n" if run_user else ""
    header = (f"# ARTEX-NX logrotate config\n"
              f"# generated: {_d.datetime.now().strftime('%Y-%m-%d %H:%M:%S %z').strip()}\n")
    if last_rotation:
        header += f"# last forced rotation: {last_rotation}\n"
    return (
        header +
        f"{f} {{\n"
        f"    daily\n"
        f"    rotate {int(retention_days)}\n"
        f"    compress\n"
        f"    delaycompress\n"
        f"    missingok\n"
        f"    notifempty\n"
        f"    copytruncate\n"
        f"{su}"
        f"}}\n"
    )


def write_logrotate_conf(cfg: dict, retention_days: int, run_user: str = "",
                         path: Optional[str] = None, last_rotation: str = "") -> str:
    path = path or logrotate_conf_path(cfg)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(logrotate_conf_text(cfg, retention_days, run_user,
                                     last_rotation=last_rotation))
    return path


def force_rotate(cfg: dict, retention_days: int = 14, run_user: str = "") -> str:
    """Force a log rotation now. Uses the system logrotate against ARTEX-NX's conf
    when available; otherwise does an equivalent rotation in Python. Records the
    timestamp in the conf header and returns it (ISO)."""
    import datetime as _d
    import gzip as _gzip
    import shutil as _shutil
    import subprocess as _sp

    ts_iso = _d.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conf = logrotate_conf_path(cfg)
    lf = log_file(cfg)

    used = "python"
    if _shutil.which("logrotate") and os.path.exists(conf):
        try:
            _sp.run(["logrotate", "-f", "-s", logrotate_state_path(cfg), conf],
                    check=False, capture_output=True, timeout=120)
            used = "logrotate"
        except Exception:  # noqa: BLE001
            used = "python"

    if used == "python":
        _manual_rotate(cfg, retention_days)

    # refresh the conf header with the last-rotation stamp
    try:
        write_logrotate_conf(cfg, retention_days, run_user=run_user, last_rotation=ts_iso)
    except OSError:
        pass
    get_logger().info("log rotation forced — engine=%s at=%s", used, ts_iso)
    return ts_iso


def _manual_rotate(cfg: dict, retention_days: int) -> None:
    """copytruncate-style rotation without logrotate: gzip the current log to a
    timestamped file, truncate it, and prune to the retention count."""
    import datetime as _d
    import glob as _glob
    import gzip as _gzip
    lf = log_file(cfg)
    if not os.path.exists(lf) or os.path.getsize(lf) == 0:
        return
    stamp = _d.datetime.now().strftime("%Y%m%d-%H%M%S")
    gzp = f"{lf}.{stamp}.gz"
    with open(lf, "rb") as src, _gzip.open(gzp, "wb") as dst:
        dst.writelines(src)
    open(lf, "w").close()  # truncate in place (keeps any open handle valid)
    # prune oldest rotated files beyond retention
    rotated = sorted(_glob.glob(f"{lf}.*"), key=os.path.getmtime, reverse=True)
    for old in rotated[max(0, int(retention_days)):]:
        try:
            os.remove(old)
        except OSError:
            pass
