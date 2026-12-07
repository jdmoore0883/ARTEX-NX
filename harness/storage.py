"""
Per-target / per-task storage for ARTEX-NX.

Layout, modelled on AutoRecon's results tree but one folder per TASK:

  targets/<cid>/
    uploads/                 client logo (target-level)
    export/                  export bundles (target-level)
    tasks/<task_id>/
      scans/
        _commands.log        every command run for this task (ts · tool · exit · ms · argv · out-file)
        _errors.log          commands that failed (only if any)
        NNN_<tool>_<slug>.txt   the raw output of each command
      evidence/
        <traffic_id>.txt     a captured request/response exchange
      reports/
        <template>-<stamp>.{md,html,pdf}   generated reports

Everything for a target lives only under that target's folder; export/import act
on it as a navigable folder/file archive (see export_bundle / read_bundle).
Stdlib only.
"""

from __future__ import annotations

import datetime as _dt
import io as _io
import json
import os
import re
import shutil
import tarfile as _tarfile
import tempfile as _tempfile


# ---------------- paths ----------------
def data_root(cfg: dict) -> str:
    return os.path.dirname(os.path.abspath(cfg.get("db_path", "data/artexnx.db"))) or "."


def targets_root(cfg: dict) -> str:
    return os.path.join(data_root(cfg), "targets")


def target_dir(cfg: dict, cid: str) -> str:
    return os.path.join(targets_root(cfg), cid)


def target_uploads(cfg: dict, cid: str) -> str:
    return os.path.join(target_dir(cfg, cid), "uploads")


def export_dir(cfg: dict, cid: str) -> str:
    return os.path.join(target_dir(cfg, cid), "export")


def task_dir(cfg: dict, cid: str, task_id: str) -> str:
    return os.path.join(target_dir(cfg, cid), "tasks", task_id)


def scans_dir(cfg, cid, task_id): return os.path.join(task_dir(cfg, cid, task_id), "scans")
def evidence_dir(cfg, cid, task_id): return os.path.join(task_dir(cfg, cid, task_id), "evidence")
def reports_dir(cfg, cid, task_id): return os.path.join(task_dir(cfg, cid, task_id), "reports")


def ensure_target(cfg: dict, cid: str) -> str:
    d = target_dir(cfg, cid)
    for s in ("uploads", "export", "tasks"):
        os.makedirs(os.path.join(d, s), exist_ok=True)
    return d


def ensure_task(cfg: dict, cid: str, task_id: str) -> str:
    for s in (scans_dir, evidence_dir, reports_dir):
        os.makedirs(s(cfg, cid, task_id), exist_ok=True)
    return task_dir(cfg, cid, task_id)


# keep the old name used elsewhere
def ensure(cfg: dict, cid: str) -> str:
    return ensure_target(cfg, cid)


def remove(cfg: dict, cid: str) -> None:
    d = target_dir(cfg, cid)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def slug(s: str, maxlen: int = 40) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", (s or "").strip()).strip("-_")
    return (s or "x")[:maxlen]


def stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


# ---------------- scan command outputs ----------------
def next_scan_seq(cfg: dict, cid: str, task_id: str) -> int:
    d = scans_dir(cfg, cid, task_id)
    if not os.path.isdir(d):
        return 1
    n = sum(1 for f in os.listdir(d) if f.endswith(".txt") and f[:3].isdigit())
    return n + 1


def save_scan(cfg: dict, cid: str, task_id: str, tool: str, target: str,
              argv: list, stdout: str, stderr: str, exit_code: int,
              duration_ms: int, error: str = "", args: dict | None = None) -> str:
    """Save one command's output as its own file and append to _commands.log.
    `args` is the tool call as requested; it is recorded so a call refused
    before an argv was built (empty argv) still shows what was attempted.
    Returns the output filename (relative to scans/)."""
    try:
        ensure_task(cfg, cid, task_id)
        d = scans_dir(cfg, cid, task_id)
        seq = next_scan_seq(cfg, cid, task_id)
        host = slug(_host(target)) or "cmd"
        fname = f"{seq:03d}_{slug(tool)}_{host}.txt"
        args_s = json.dumps(args, sort_keys=True, ensure_ascii=False,
                            default=str) if args else ""
        if argv:
            cmdline = " ".join(argv)
        else:   # never built (refused by the dispatcher or the tool agent)
            cmdline = f"{tool} {args_s or target}".rstrip() + "   [not executed]"
        with open(os.path.join(d, fname), "w", encoding="utf-8") as f:
            f.write(f"# command : {cmdline}\n")
            f.write(f"# tool    : {tool}\n# target  : {target}\n")
            if args_s:
                f.write(f"# args    : {args_s}\n")
            f.write(f"# exit    : {exit_code}   duration: {duration_ms} ms\n")
            f.write(f"# time    : {_dt.datetime.now().isoformat(timespec='seconds')}\n")
            if error:
                f.write(f"# error   : {error}\n")
            f.write("# " + "-" * 60 + "\n\n")
            f.write(stdout or "")
            if stderr:
                f.write("\n\n# ---- stderr ----\n" + stderr)
        with open(os.path.join(d, "_commands.log"), "a", encoding="utf-8") as cl:
            cl.write(f"{_dt.datetime.now().isoformat(timespec='seconds')}  "
                     f"[exit={exit_code} {duration_ms}ms] -> {fname}  $ {cmdline}\n")
        if error or (exit_code not in (0, None)):
            with open(os.path.join(d, "_errors.log"), "a", encoding="utf-8") as el:
                el.write(f"{_dt.datetime.now().isoformat(timespec='seconds')}  "
                         f"{fname}  exit={exit_code}  {error or stderr[:200]}\n")
        return fname
    except OSError:
        return ""


CAPTURE_EXTS = (".pcap", ".pcapng", ".keys")
CAPTURE_NAMES = {"capture.pcap": ".pcap", "tls-keys.log": ".keys",
                 "capture-keys.pcapng": ".dsb.pcapng"}


def is_capture_file(name: str) -> bool:
    """Packet-capture artefacts (pcap, TLS keys, keys-embedded pcapng): left out
    of exports and backups unless captures are asked for."""
    return name.lower().endswith(CAPTURE_EXTS)


def save_capture(cfg: dict, cid: str, task_id: str, trace_id: str,
                 files: dict) -> dict:
    """Move received capture files ({bundle name: temp path}) into the task's
    scans/ as <trace_id>.pcap / .keys / .dsb.pcapng (mode 600; the keys decrypt
    the TLS traffic). Returns {"pcap_file", "keys_file", "dsb_file"} names."""
    out = {"pcap_file": "", "keys_file": "", "dsb_file": ""}
    col = {"capture.pcap": "pcap_file", "tls-keys.log": "keys_file",
           "capture-keys.pcapng": "dsb_file"}
    try:
        ensure_task(cfg, cid, task_id)
        d = scans_dir(cfg, cid, task_id)
        for name, src in files.items():
            if name not in CAPTURE_NAMES:
                continue
            fname = f"{trace_id}{CAPTURE_NAMES[name]}"
            dst = os.path.join(d, fname)
            shutil.move(src, dst)
            os.chmod(dst, 0o600)
            out[col[name]] = fname
    except OSError:
        pass
    return out


def write_evidence(cfg: dict, cid: str, task_id: str, traffic_id: str,
                   exchange: dict) -> None:
    try:
        ensure_task(cfg, cid, task_id)
        path = os.path.join(evidence_dir(cfg, cid, task_id), f"{traffic_id}.txt")
        lines = [
            f"{exchange.get('method','')} {exchange.get('url','')}",
            f"-> {exchange.get('status_code','')}", "",
            "# request headers", json.dumps(exchange.get("req_headers", {}), indent=2), "",
            "# request body", str(exchange.get("req_body", "")), "",
            "# response headers", json.dumps(exchange.get("resp_headers", {}), indent=2), "",
            "# response body", str(exchange.get("resp_body", "")),
        ]
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except OSError:
        pass


def save_report(cfg: dict, cid: str, task_id: str, filename: str, data: bytes) -> str:
    ensure_task(cfg, cid, task_id)
    path = os.path.join(reports_dir(cfg, cid, task_id), filename)
    with open(path, "wb") as f:
        f.write(data)
    return path


def list_task_reports(cfg: dict, cid: str, task_id: str) -> list[dict]:
    d = reports_dir(cfg, cid, task_id)
    if not os.path.isdir(d):
        return []
    out = []
    for fn in sorted(os.listdir(d)):
        fp = os.path.join(d, fn)
        if os.path.isfile(fp):
            out.append({"name": fn, "size": os.path.getsize(fp),
                        "mtime": os.path.getmtime(fp)})
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def safe_report_path(cfg: dict, cid: str, task_id: str, name: str) -> str | None:
    if "/" in name or "\\" in name or name.startswith("."):
        return None
    p = os.path.join(reports_dir(cfg, cid, task_id), name)
    if os.path.isfile(p):
        return p
    return None


def _host(target: str) -> str:
    t = (target or "").strip()
    if "://" in t:
        from urllib.parse import urlparse
        return (urlparse(t).hostname or "").lower()
    return t.split("/")[0].split(":")[0].lower()


# ---------------- export / import (navigable folder archive) ----------------
def _add_json(tar: _tarfile.TarFile, arcname: str, obj) -> None:
    blob = json.dumps(obj, indent=2, default=str).encode("utf-8")
    info = _tarfile.TarInfo(arcname)
    info.size = len(blob)
    info.mtime = int(_dt.datetime.now().timestamp())
    tar.addfile(info, _io.BytesIO(blob))


def _add_text(tar, arcname, text):
    _add_json  # noqa
    blob = text.encode("utf-8")
    info = _tarfile.TarInfo(arcname)
    info.size = len(blob)
    info.mtime = int(_dt.datetime.now().timestamp())
    tar.addfile(info, _io.BytesIO(blob))


def export_bundle(cfg: dict, data: dict, cid: str, include_captures: bool = False) -> str:
    """Write a navigable .tar.gz: a top folder named after the target, with
    target.json, one folder per task (task.json + scans/evidence/reports), and
    uploads/. Packet captures (is_capture_file) only with include_captures.
    Returns the archive path."""
    ensure_target(cfg, cid)
    comp = data["company"]
    root = slug(comp.get("name", "target"))
    path = os.path.join(export_dir(cfg, cid), f"{root}-export-{stamp()}.tar.gz")

    with _tarfile.open(path, "w:gz") as tar:
        _add_text(tar, f"{root}/README.txt",
                  "ARTEX-NX target export\n\n"
                  "target.json         — company, scope, assets, contacts\n"
                  "tasks/<task>/task.json — task + intents/facts/findings/traffic/traces\n"
                  "tasks/<task>/scans/    — raw command outputs + _commands.log\n"
                  "tasks/<task>/evidence/ — captured request/response files\n"
                  "tasks/<task>/reports/  — generated reports\n"
                  "uploads/            — client logo\n\n"
                  "Re-import this whole .tar.gz on the Targets page.\n")
        _add_json(tar, f"{root}/target.json", {
            "format": "artexnx-target", "version": 2,
            "company": comp,
            "scopes": data.get("scopes", []),
            "assets": data.get("assets", []),
            "contacts": data.get("contacts", []),
            "contact_methods": data.get("contact_methods", []),
        })

        def by_task(key, tid):
            return [x for x in data.get(key, []) if x.get("task_id") == tid]

        for t in data.get("tasks", []):
            tid = t["id"]
            tslug = f"{slug(t.get('title','task'))}-{tid[:8]}"
            findings = by_task("findings", tid)
            fids = {f["id"] for f in findings}
            nodes = {x["id"] for x in by_task("intents", tid) + by_task("facts", tid) + findings}
            _add_json(tar, f"{root}/tasks/{tslug}/task.json", {
                "task": t,
                "intents": by_task("intents", tid),
                "facts": by_task("facts", tid),
                "findings": findings,
                "traffic": by_task("traffic", tid),
                "traces": by_task("traces", tid),
                "llm_calls": by_task("llm_calls", tid),
                "pcap_captures": by_task("pcap_captures", tid),
                "retests": [r for r in data.get("retests", []) if r["finding_id"] in fids],
                "anchors": [a for a in data.get("anchors", []) if a["node_id"] in nodes],
            })
            tfs = task_dir(cfg, cid, tid)
            for sd in ("scans", "evidence", "reports"):
                src = os.path.join(tfs, sd)
                if os.path.isdir(src):
                    for r, _d, files in os.walk(src):
                        for fn in files:
                            if not include_captures and is_capture_file(fn):
                                continue
                            fp = os.path.join(r, fn)
                            tar.add(fp, arcname=f"{root}/tasks/{tslug}/{os.path.relpath(fp, tfs)}")
        up = target_uploads(cfg, cid)
        if os.path.isdir(up):
            for fn in os.listdir(up):
                fp = os.path.join(up, fn)
                if os.path.isfile(fp):
                    tar.add(fp, arcname=f"{root}/uploads/{fn}")
    return path


def _safe_extract(tar: _tarfile.TarFile, dest: str) -> None:
    dest_abs = os.path.abspath(dest)
    for m in tar.getmembers():
        if not m.isfile():
            continue
        tp = os.path.abspath(os.path.join(dest, m.name))
        if tp == dest_abs or tp.startswith(dest_abs + os.sep):
            tar.extract(m, dest)


def read_bundle(raw: bytes) -> tuple[dict, str, dict]:
    """Parse an uploaded export. Supports the structured archive (v2) and the old
    flat bundle / bare data.json (v1). Returns:
        (data, extract_root, task_folders)
    where data is a combined dict for graph.import_target, extract_root holds the
    extracted files, and task_folders maps each OLD task id -> its folder path
    (so per-task files can be copied after id remap)."""
    extract = _tempfile.mkdtemp(prefix="artexnx-import-")
    stripped = raw.lstrip()
    if stripped[:1] in (b"{", b"["):          # bare JSON (v1)
        return json.loads(raw.decode("utf-8")), extract, {}

    with _tarfile.open(fileobj=_io.BytesIO(raw), mode="r:*") as tar:
        _safe_extract(tar, extract)

    # find a structured target.json
    target_json = None
    root = None
    for r, _d, files in os.walk(extract):
        if "target.json" in files:
            target_json = os.path.join(r, "target.json")
            root = r
            break
    if target_json:
        with open(target_json) as f:
            tj = json.load(f)
        data = {
            "format": "artexnx-target", "version": tj.get("version", 2),
            "company": tj["company"], "scopes": tj.get("scopes", []),
            "assets": tj.get("assets", []), "contacts": tj.get("contacts", []),
            "contact_methods": tj.get("contact_methods", []),
            "tasks": [], "intents": [], "facts": [], "findings": [],
            "traffic": [], "traces": [], "llm_calls": [], "retests": [], "anchors": [],
            "pcap_captures": [],
        }
        task_folders: dict[str, str] = {}
        tasks_root = os.path.join(root, "tasks")
        if os.path.isdir(tasks_root):
            for tslug in sorted(os.listdir(tasks_root)):
                tjpath = os.path.join(tasks_root, tslug, "task.json")
                if not os.path.isfile(tjpath):
                    continue
                with open(tjpath) as f:
                    tj2 = json.load(f)
                data["tasks"].append(tj2["task"])
                for k in ("intents", "facts", "findings", "traffic", "traces",
                          "llm_calls", "retests", "anchors", "pcap_captures"):
                    data[k].extend(tj2.get(k, []))
                task_folders[tj2["task"]["id"]] = os.path.join(tasks_root, tslug)
        # stash uploads path for the caller
        data["_uploads_dir"] = os.path.join(root, "uploads")
        return data, extract, task_folders

    # fallback: old flat bundle with data.json at the archive root
    for r, _d, files in os.walk(extract):
        if "data.json" in files:
            with open(os.path.join(r, "data.json")) as f:
                return json.load(f), extract, {}
    raise ValueError("no target.json or data.json found in the archive")


def install_task_files(cfg: dict, cid: str, old_to_new_task: dict,
                       task_folders: dict) -> None:
    """Copy each task's scans/evidence/reports from the extracted bundle into the
    new target's task folders (keyed by the remapped task id)."""
    for old_tid, folder in task_folders.items():
        new_tid = old_to_new_task.get(old_tid)
        if not new_tid:
            continue
        ensure_task(cfg, cid, new_tid)
        for sd in ("scans", "evidence", "reports"):
            src = os.path.join(folder, sd)
            if os.path.isdir(src):
                dst = os.path.join(task_dir(cfg, cid, new_tid), sd)
                os.makedirs(dst, exist_ok=True)
                for fn in os.listdir(src):
                    fp = os.path.join(src, fn)
                    if os.path.isfile(fp):
                        try:
                            shutil.copy2(fp, os.path.join(dst, fn))
                        except OSError:
                            pass


def install_uploads(cfg: dict, cid: str, uploads_src: str) -> str | None:
    """Copy a bundle's uploads (logo) into the new target. Returns the logo path."""
    if not uploads_src or not os.path.isdir(uploads_src):
        return None
    ensure_target(cfg, cid)
    dst = target_uploads(cfg, cid)
    logo = None
    for fn in os.listdir(uploads_src):
        fp = os.path.join(uploads_src, fn)
        if os.path.isfile(fp):
            try:
                shutil.copy2(fp, os.path.join(dst, fn))
                if fn.startswith("logo."):
                    logo = os.path.join(dst, fn)
            except OSError:
                pass
    return logo
