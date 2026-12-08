"""
WebUI side of the self-updater (stdlib only).

The WebUI runs as an unprivileged user, but an update needs root (it rewrites
systemd units, may apt-install packages, and restarts services). So the WebUI
never updates anything itself. It only:

  * checks GitHub for the repo's branches and the VERSION on each one,
  * writes a small request file ({"ref": ..., "run_at": ...}) into REQUEST_DIR,
  * reads the status file the root updater writes.

The root side is `scripts/artexnx-updater.py`, installed by install.sh as
/usr/local/sbin/artexnx-updater and run by the root-owned
`artexnx-update.service` — started by `artexnx-update.path` the moment the
request file changes ("apply now") and by `artexnx-update.timer` every minute
(scheduled requests). That updater downloads the requested branch of the repo
named in /etc/artexnx-update.conf and runs its `install.sh --update`, which
restarts the services.

Both sides read /etc/artexnx-update.conf (written by install.sh). With no conf
file (a dev checkout / run-all.sh), the version check still works but applying
an update is unavailable.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

DEFAULT_REPO = "jdmoore0883/ARTEX-NX"
CONF_PATH = os.environ.get("ARTEXNX_UPDATE_CONF", "/etc/artexnx-update.conf")
DEFAULT_STATUS_FILE = "/var/lib/artexnx-update/status.json"
REQUEST_NAME = "request.json"
# Branch names we accept (and the root updater re-validates the same way).
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
# Branches shown first, in this order; any others follow alphabetically, so a
# new alpha/beta/release branch appears automatically.
PREFERRED_ORDER = ("main", "dev")
CACHE_SECONDS = 300
HTTP_TIMEOUT = 10
USER_AGENT = "artexnx-updater"

_cache: dict = {"at": 0.0, "repo": "", "data": None}
_cache_lock = threading.Lock()


class UpdateError(Exception):
    pass


def valid_ref(ref: str) -> bool:
    return bool(ref and REF_RE.match(ref) and ".." not in ref and "//" not in ref
                and not ref.endswith((".lock", "/", ".")))


def load_conf(path: str | None = None) -> dict:
    """KEY=VALUE lines from /etc/artexnx-update.conf ({} if absent/unreadable)."""
    out: dict = {}
    try:
        with open(path or CONF_PATH) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    except OSError:
        return {}
    return out


def repo(conf: dict | None = None) -> str:
    r = (conf if conf is not None else load_conf()).get("REPO", "") or DEFAULT_REPO
    return r if REPO_RE.match(r) else DEFAULT_REPO


def installed_ref(conf: dict | None = None) -> str:
    r = (conf if conf is not None else load_conf()).get("REF", "")
    return r if valid_ref(r) else ""


def status_file(conf: dict | None = None) -> str:
    return (conf if conf is not None else load_conf()).get("STATUS_FILE") or DEFAULT_STATUS_FILE


def request_path(conf: dict | None = None) -> str:
    d = (conf if conf is not None else load_conf()).get("REQUEST_DIR", "")
    return os.path.join(d, REQUEST_NAME) if d else ""


# --------------------------------------------------------------------------- #
#  Versions
# --------------------------------------------------------------------------- #
def parse_version(v: str) -> tuple:
    """'0.26.2' -> (0, 26, 2). Non-numeric parts sort as -1 (unknown)."""
    parts = []
    for p in re.split(r"[.+-]", (v or "").strip().lstrip("vV"))[:3]:
        parts.append(int(p) if p.isdigit() else -1)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def compare_versions(a: str, b: str) -> int:
    """-1 if a < b, 0 if equal, 1 if a > b."""
    pa, pb = parse_version(a), parse_version(b)
    return (pa > pb) - (pa < pb)


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return r.read(2_000_000)


def _sort_branches(names: list[str]) -> list[str]:
    pref = [b for b in PREFERRED_ORDER if b in names]
    return pref + sorted(n for n in names if n not in PREFERRED_ORDER)


def fetch_branches(repo_name: str) -> list[dict]:
    """Every branch of the repo with the VERSION file on it. Raises UpdateError
    if the branch list can't be fetched; a branch whose VERSION can't be read
    is still listed, with `error` set."""
    names: list[str] = []
    page = 1
    while page <= 5:   # 500 branches is plenty
        url = f"https://api.github.com/repos/{repo_name}/branches?per_page=100&page={page}"
        try:
            batch = json.loads(_get(url))
        except urllib.error.HTTPError as e:
            hint = (" (GitHub API rate limit — try again later)" if e.code in (403, 429)
                    else "")
            raise UpdateError(f"GitHub returned HTTP {e.code} listing branches{hint}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise UpdateError(f"could not reach GitHub: {getattr(e, 'reason', e)}") from e
        if not isinstance(batch, list):
            raise UpdateError("unexpected reply from GitHub listing branches")
        names += [b.get("name", "") for b in batch if isinstance(b, dict)]
        if len(batch) < 100:
            break
        page += 1
    out = []
    for name in _sort_branches([n for n in names if valid_ref(n)]):
        item = {"name": name, "version": "", "error": ""}
        try:
            raw = _get(f"https://raw.githubusercontent.com/{repo_name}/{name}/VERSION")
            item["version"] = raw.decode("utf-8", "replace").strip()[:40]
        except (urllib.error.URLError, OSError) as e:
            item["error"] = f"no VERSION file ({getattr(e, 'code', '') or getattr(e, 'reason', e)})"
        out.append(item)
    return out


def cached() -> dict | None:
    """The last check result, however old (never touches the network)."""
    with _cache_lock:
        return _cache["data"]


def check(force: bool = False, conf: dict | None = None) -> dict:
    """Cached branch/version lookup: {"repo", "checked_at", "branches", "error"}."""
    conf = conf if conf is not None else load_conf()
    r = repo(conf)
    with _cache_lock:
        fresh = (_cache["data"] is not None and _cache["repo"] == r
                 and time.time() - _cache["at"] < CACHE_SECONDS)
        if fresh and not force:
            return _cache["data"]
    try:
        data = {"repo": r, "checked_at": int(time.time()), "branches": fetch_branches(r),
                "error": ""}
    except UpdateError as e:
        data = {"repo": r, "checked_at": int(time.time()), "branches": [], "error": str(e)}
    with _cache_lock:
        _cache.update(at=time.time(), repo=r, data=data)
    return data


def newer_branches(data: dict | None, running: str, installed_ref: str = "") -> list[dict]:
    """Branches from a check result whose VERSION is newer than `running`.
    With a known installed branch only that branch counts (a dev install is not
    told about main and vice versa); otherwise any branch does."""
    out = [b for b in (data or {}).get("branches", [])
           if b.get("version") and compare_versions(b["version"], running) > 0]
    if installed_ref:
        out = [b for b in out if b.get("name") == installed_ref]
    return out


# --------------------------------------------------------------------------- #
#  Automatic (scheduled) checks — CHECK only, never apply
# --------------------------------------------------------------------------- #
CHECK_SCHEDULES = ("off", "hourly", "daily", "weekly")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")   # datetime.weekday() order
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def last_slot(schedule: str, at_time: str, weekday: str, now: float) -> float | None:
    """Epoch of the most recent scheduled check slot at or before `now` (server
    local time), or None when the schedule is off. hourly has no fixed slot: it
    returns now - 3600, i.e. "due once the last check is an hour old"."""
    from datetime import datetime, timedelta
    if schedule == "hourly":
        return now - 3600
    if schedule not in ("daily", "weekly"):
        return None
    m = TIME_RE.match(at_time or "") or TIME_RE.match("03:00")
    dt = datetime.fromtimestamp(now).replace(hour=int(m.group(1)), minute=int(m.group(2)),
                                             second=0, microsecond=0)
    if schedule == "daily":
        if dt.timestamp() > now:
            dt -= timedelta(days=1)
    else:
        wd = WEEKDAYS.index(weekday) if weekday in WEEKDAYS else 0
        dt -= timedelta(days=(dt.weekday() - wd) % 7)
        if dt.timestamp() > now:
            dt -= timedelta(days=7)
    return dt.timestamp()


def check_due(schedule: str, at_time: str, weekday: str, last_check: float,
              now: float) -> bool:
    """True when a scheduled check should run now: the most recent slot has
    passed since the last check (manual checks count). A slot missed while the
    WebUI was down is caught up once, not once per missed slot."""
    slot = last_slot(schedule, at_time, weekday, now)
    return slot is not None and (last_check or 0) < slot


def next_check_at(schedule: str, at_time: str, weekday: str, last_check: float,
                  now: float) -> float | None:
    """When the next scheduled check will run (for display), or None if off."""
    if schedule == "off" or schedule not in CHECK_SCHEDULES:
        return None
    if check_due(schedule, at_time, weekday, last_check, now):
        return now
    if schedule == "hourly":
        return (last_check or now) + 3600
    step = 86400 if schedule == "daily" else 7 * 86400
    # The slot after the current one; DST shifts are within the minute-loop slack.
    return last_slot(schedule, at_time, weekday, now + step)


# --------------------------------------------------------------------------- #
#  Request / status files
# --------------------------------------------------------------------------- #
def availability(conf: dict | None = None) -> dict:
    """Can this install apply updates from the WebUI? {"can_apply", "reason"}."""
    conf = conf if conf is not None else load_conf()
    if not conf:
        return {"can_apply": False, "reason": (
            "The root updater is not installed (no /etc/artexnx-update.conf). It is "
            "set up by install.sh; re-run the installer once to enable WebUI updates.")}
    rp = request_path(conf)
    if not rp:
        return {"can_apply": False, "reason": "REQUEST_DIR missing from the updater config."}
    d = os.path.dirname(rp)
    if not os.path.isdir(d) or not os.access(d, os.W_OK):
        return {"can_apply": False, "reason": (
            f"The update request directory {d} is missing or not writable by the "
            "WebUI user. Re-run install.sh to repair it.")}
    return {"can_apply": True, "reason": ""}


def read_status(conf: dict | None = None) -> dict:
    """The root updater's status file ({} if none yet)."""
    try:
        with open(status_file(conf)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_request(conf: dict | None = None) -> dict:
    """The pending (not yet picked up) request, or {}."""
    rp = request_path(conf)
    if not rp:
        return {}
    try:
        with open(rp) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


LLM_MODELS = ("test", "bimo")
LLM_QUANTS = ("Q4_0", "Q4_K_M", "Q5_K_M", "Q8_0")   # Bimo sizes; "" = auto
# "" = install / switch; download / delete touch one model file, nothing else.
LLM_ACTIONS = ("download", "delete")


def write_request(ref: str, run_at: int, requested_by: str, from_version: str,
                  conf: dict | None = None, llm_model: str = "",
                  llm_quant: str = "", llm_action: str = "") -> dict:
    """Atomically write the request file (replaces any pending request).
    `llm_model` ("test" | "bimo") also installs/switches the local model;
    `llm_quant` (one of LLM_QUANTS, bimo only; "" = auto) picks Bimo's size.
    `llm_action` ("download" | "delete") only downloads / deletes that model
    file instead (bimo needs an explicit size)."""
    conf = conf if conf is not None else load_conf()
    avail = availability(conf)
    if not avail["can_apply"]:
        raise UpdateError(avail["reason"])
    if not valid_ref(ref):
        raise UpdateError(f"invalid branch name: {ref!r}")
    if llm_model and llm_model not in LLM_MODELS:
        raise UpdateError(f"invalid local model: {llm_model!r}")
    if llm_quant and (llm_quant not in LLM_QUANTS or llm_model != "bimo"):
        raise UpdateError(f"invalid model size: {llm_quant!r}")
    if llm_action and (llm_action not in LLM_ACTIONS or not (
            llm_model == "test" or (llm_model == "bimo" and llm_quant))):
        raise UpdateError(f"invalid model action: {llm_action!r}")
    req = {"ref": ref, "run_at": int(run_at), "requested_at": int(time.time()),
           "requested_by": (requested_by or "")[:64], "from_version": from_version[:40]}
    if llm_model:
        req["llm_model"] = llm_model
    if llm_quant:
        req["llm_quant"] = llm_quant
    if llm_action:
        req["llm_action"] = llm_action
    rp = request_path(conf)
    tmp = f"{rp}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(req, f)
    os.replace(tmp, rp)
    return req


def cancel_request(conf: dict | None = None) -> bool:
    rp = request_path(conf)
    if not rp:
        return False
    try:
        os.unlink(rp)
        return True
    except FileNotFoundError:
        return False
