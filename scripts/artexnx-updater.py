#!/usr/bin/env python3
"""
ARTEX-NX root updater — runs pending update requests made from the WebUI.

Installed by install.sh as /usr/local/sbin/artexnx-updater (root:root 0755) and
run ONLY by the root-owned `artexnx-update.service`, which is started by:

  * artexnx-update.path   — when REQUEST_DIR/request.json changes ("apply now")
  * artexnx-update.timer  — every minute (picks up scheduled requests when due)

Each run:
  1. reads /etc/artexnx-update.conf (root-owned; written by install.sh). The repo
     to download from comes from HERE, never from the request.
  2. reads REQUEST_DIR/request.json. That directory belongs to the unprivileged
     WebUI user, so the file is UNTRUSTED: opened with O_NOFOLLOW, size-capped,
     and only `ref` (strict branch-name regex) and `run_at` are acted on.
  3. if the request is due: deletes it, downloads
     github.com/<REPO>/archive/refs/heads/<ref>.tar.gz into a root-only temp
     dir, and runs that tree's `install.sh --update --yes --source <tree>`.
     install.sh replaces the code and restarts the services.
  4. writes the result to STATUS_FILE (root-owned, world-readable, no secrets)
     and the full installer output to LOG_FILE (root-only: the installer's
     banner prints the WebUI password and agent token).

Nothing is ever executed from the install prefix, which the WebUI user can
write to — only from the freshly downloaded, root-owned tree.

Testing: `artexnx-updater --conf FILE [--no-install]` (--no-install downloads
and validates the tree but doesn't run install.sh).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

CONF_PATH = "/etc/artexnx-update.conf"
DEFAULT_STATUS_FILE = "/var/lib/artexnx-update/status.json"
DEFAULT_LOG_FILE = "/var/log/artexnx-update.log"
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
MAX_REQUEST_BYTES = 4096
MAX_DOWNLOAD_BYTES = 200_000_000
HISTORY_KEEP = 20
INSTALL_TIMEOUT = 40 * 60


# A WebUI request may also switch the local model. The request is untrusted, so
# it can only name one of these keys; the installer flags are fixed HERE.
LLM_MODEL_FLAGS = {
    "": [],
    "test": ["--reasoner", "local", "--llm-model", "test"],
    "bimo": ["--reasoner", "local", "--llm-model", "bimo"],
}
# ...and, with llm_model "bimo", its size. "" = auto (largest that fits the host).
LLM_QUANT_FLAGS = {
    "": [],
    "Q4_0": ["--llm-quant", "Q4_0"],
    "Q4_K_M": ["--llm-quant", "Q4_K_M"],
    "Q5_K_M": ["--llm-quant", "Q5_K_M"],
    "Q8_0": ["--llm-quant", "Q8_0"],
}
# ...and what to do with that model. "" = install / switch (the full installer,
# services restart). download / delete touch ONE model file and change nothing
# else: install.sh returns before any other step (no code update, no restarts).
LLM_ACTION_FLAGS = {
    "": [],
    "download": ["--llm-fetch-only"],
    "delete": ["--llm-delete-model"],
}


def valid_ref(ref) -> bool:
    return (isinstance(ref, str) and bool(REF_RE.match(ref)) and ".." not in ref
            and "//" not in ref and not ref.endswith((".lock", "/", ".")))


def load_conf(path: str) -> dict:
    out = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    return out


def now_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts or time.time()))


# --------------------------------------------------------------------------- #
#  status (root-owned, world-readable)
# --------------------------------------------------------------------------- #
def read_status(path: str) -> dict:
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(path: str, **fields) -> dict:
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    st = read_status(path)
    st.update(fields)
    st["updated_at"] = int(time.time())
    if fields.get("state") in ("success", "failed"):
        hist = st.get("history") if isinstance(st.get("history"), list) else []
        hist.insert(0, {k: st.get(k) for k in (
            "state", "ref", "from_version", "to_version", "requested_by",
            "started_at", "finished_at", "message")})
        st["history"] = hist[:HISTORY_KEEP]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".status.")
    with os.fdopen(fd, "w") as f:
        json.dump(st, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return st


def log(log_file: str, msg: str) -> None:
    line = f"[{now_iso()}] {msg}"
    print(line, flush=True)          # -> journal (no secrets in these lines)
    fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(line + "\n")


# --------------------------------------------------------------------------- #
#  request (UNTRUSTED: lives in a directory the WebUI user owns)
# --------------------------------------------------------------------------- #
def read_request(path: str) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ValueError(f"cannot open request file safely ({e.strerror})") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("request file is not a regular file")
        if st.st_size > MAX_REQUEST_BYTES:
            raise ValueError("request file too large")
        raw = os.read(fd, MAX_REQUEST_BYTES + 1)
    finally:
        os.close(fd)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("request is not a JSON object")
    ref = data.get("ref")
    if not valid_ref(ref):
        raise ValueError("invalid branch name in request")
    try:
        run_at = int(data.get("run_at", 0))
    except (TypeError, ValueError) as e:
        raise ValueError("invalid run_at in request") from e
    who = str(data.get("requested_by") or "")
    who = re.sub(r"[^A-Za-z0-9._@ -]", "", who)[:64]
    llm_model = data.get("llm_model") or ""
    if not isinstance(llm_model, str) or llm_model not in LLM_MODEL_FLAGS:
        raise ValueError("invalid llm_model in request")
    llm_quant = data.get("llm_quant") or ""
    if not isinstance(llm_quant, str) or llm_quant not in LLM_QUANT_FLAGS:
        raise ValueError("invalid llm_quant in request")
    if llm_quant and llm_model != "bimo":
        raise ValueError("llm_quant needs llm_model bimo")
    llm_action = data.get("llm_action") or ""
    if not isinstance(llm_action, str) or llm_action not in LLM_ACTION_FLAGS:
        raise ValueError("invalid llm_action in request")
    if llm_action and not (llm_model == "test" or (llm_model == "bimo" and llm_quant)):
        raise ValueError("llm_action needs llm_model test, or bimo with llm_quant")
    return {"ref": ref, "run_at": run_at, "requested_by": who, "llm_model": llm_model,
            "llm_quant": llm_quant, "llm_action": llm_action}


# --------------------------------------------------------------------------- #
#  download + install
# --------------------------------------------------------------------------- #
def download_tree(repo: str, ref: str, workdir: str) -> str:
    url = f"https://github.com/{repo}/archive/refs/heads/{ref}.tar.gz"
    tgz = os.path.join(workdir, "src.tar.gz")
    req = urllib.request.Request(url, headers={"User-Agent": "artexnx-updater"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tgz, "wb") as out:
        total = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise ValueError("download too large")
            out.write(chunk)
    dest = os.path.join(workdir, "src")
    os.mkdir(dest, 0o700)
    with tarfile.open(tgz, "r:gz") as tf:
        members = []
        for m in tf.getmembers():
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue
            m.name = parts[1]                         # strip "<repo>-<ref>/"
            members.append(m)
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, members=members, filter="data")
        else:                                         # older Python: validate by hand
            for m in members:
                if (m.name.startswith("/") or ".." in m.name.split("/")
                        or not (m.isfile() or m.isdir())):
                    raise ValueError(f"unsafe archive member: {m.name!r}")
            tf.extractall(dest, members=members)  # members validated above
    for need in ("VERSION", "install.sh", "harness", "webui",
                 "tool-agent/agent_server.py", "scripts/ensure-claude.sh"):
        if not os.path.exists(os.path.join(dest, need)):
            raise ValueError(f"downloaded tree is not ARTEX-NX (missing {need})")
    return dest


def read_version(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()[:40] or "unknown"
    except OSError:
        return "unknown"


def run_install(src: str, repo: str, ref: str, log_file: str, llm_model: str = "",
                llm_quant: str = "", llm_action: str = "") -> int:
    model_flags = LLM_MODEL_FLAGS[llm_model]
    if llm_action:   # one model file only: the model, never --reasoner
        model_flags = [*LLM_ACTION_FLAGS[llm_action], *model_flags[2:]]
    cmd = ["bash", os.path.join(src, "install.sh"), "--update", "--yes",
           "--source", src, "--ref", ref, "--repo", repo, *model_flags,
           *(LLM_QUANT_FLAGS[llm_quant] if llm_model == "bimo" else [])]
    fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lf:
        lf.write(f"[{now_iso()}] $ {' '.join(cmd)}\n")
        lf.flush()
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=lf,
                               stderr=subprocess.STDOUT, cwd=src, timeout=INSTALL_TIMEOUT,
                               check=False)
        except subprocess.TimeoutExpired:
            lf.write(f"[{now_iso()}] install.sh timed out after {INSTALL_TIMEOUT}s\n")
            return 124
    return p.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--conf", default=CONF_PATH)
    ap.add_argument("--no-install", action="store_true",
                    help="download and validate only (testing)")
    a = ap.parse_args()

    try:
        conf = load_conf(a.conf)
    except OSError as e:
        print(f"artexnx-updater: no config {a.conf} ({e.strerror}); re-run install.sh",
              file=sys.stderr)
        return 1
    repo = conf.get("REPO", "")
    prefix = conf.get("PREFIX", "")
    req_dir = conf.get("REQUEST_DIR", "")
    status_file = conf.get("STATUS_FILE") or DEFAULT_STATUS_FILE
    log_file = conf.get("LOG_FILE") or DEFAULT_LOG_FILE
    if not REPO_RE.match(repo) or not prefix or not req_dir:
        print(f"artexnx-updater: {a.conf} needs REPO, PREFIX and REQUEST_DIR", file=sys.stderr)
        return 1
    req_path = os.path.join(req_dir, "request.json")

    try:
        req = read_request(req_path)
    except (ValueError, UnicodeDecodeError) as e:
        log(log_file, f"rejected update request: {e}")
        try:
            os.unlink(req_path)
        except OSError:
            pass
        write_status(status_file, state="failed", message=f"request rejected: {e}",
                     finished_at=int(time.time()))
        return 1
    if req is None or req["run_at"] > time.time():
        return 0                                   # nothing due

    os.unlink(req_path)                            # consume it (unlinks a link, never follows)
    from_v = read_version(os.path.join(prefix, "VERSION"))
    ref = req["ref"]
    action = req["llm_action"]
    model = " ".join(x for x in (req["llm_model"], req["llm_quant"]) if x)
    write_status(status_file, state="running", phase="downloading", ref=ref, repo=repo,
                 from_version=from_v, to_version="", requested_by=req["requested_by"],
                 started_at=int(time.time()), finished_at=0, message="", log_file=log_file,
                 llm_model=req["llm_model"], llm_quant=req["llm_quant"], llm_action=action)
    log(log_file, f"{'model ' + action if action else 'update'} starting: {repo}@{ref} "
                  f"(installed {from_v}) requested_by={req['requested_by'] or '-'}"
                  + (f" llm_model={req['llm_model']}" if req["llm_model"] else "")
                  + (f" llm_quant={req['llm_quant']}" if req["llm_quant"] else ""))

    work = tempfile.mkdtemp(prefix="artexnx-update.")   # root-only, 0700
    try:
        try:
            src = download_tree(repo, ref, work)
        except Exception as e:  # noqa: BLE001
            msg = f"download failed: {e}"
            log(log_file, msg + " — check network access to github.com and that the branch exists")
            write_status(status_file, state="failed", phase="", message=msg,
                         finished_at=int(time.time()))
            return 1
        # a model download / delete installs no code: the version stays
        new_v = from_v if action else read_version(os.path.join(src, "VERSION"))
        write_status(status_file, phase="model" if action else "installing", to_version=new_v)
        if a.no_install:
            log(log_file, f"downloaded {repo}@{ref} ({new_v}); --no-install, stopping")
            write_status(status_file, state="success", phase="", finished_at=int(time.time()),
                         message="download validated (--no-install; nothing changed)")
            return 0
        log(log_file, f"downloaded {repo}@{ref} ({new_v}); running install.sh --update")
        rc = run_install(src, repo, ref, log_file, req["llm_model"], req["llm_quant"],
                         action)
        installed = read_version(os.path.join(prefix, "VERSION"))
        if rc == 0:
            if action:
                msg = (f"local model {model} downloaded and verified (not switched; "
                       "nothing restarted)" if action == "download"
                       else f"local model {model} deleted")
            else:
                msg = f"updated {from_v} -> {installed}; services restarted" + (
                    f"; local model: {model}" if model else "")
            log(log_file, msg)
            write_status(status_file, state="success", phase="", to_version=installed,
                         message=msg, finished_at=int(time.time()))
            return 0
        msg = f"install.sh exited {rc}; see {log_file} (root-only) for the output"
        log(log_file, msg)
        write_status(status_file, state="failed", phase="", to_version=installed,
                     message=msg, finished_at=int(time.time()))
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
