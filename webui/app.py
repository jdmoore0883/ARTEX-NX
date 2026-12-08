#!/usr/bin/env python3
"""
ARTEX-NX stripped-down WebUI.

Covers:
  * Target (engagement) creation, editing, selection
  * Scope include/exclude rules + seed assets
  * Task creation + running any time; concurrent runs are queued (serialized
    through one background worker thread)
  * Findings and task state views that update LIVE (JSON polling, no full reload)
  * Reports, tooltips + a Help page, a Settings page to change the login, and
    themes

Single-file Flask app. It reads/writes the same SQLite dual-graph the harness
uses, and launches the engine in-process so "Run" works from the browser.

  pip install flask
  ARTEXNX_DB=../data/artexnx.db \
  ARTEXNX_AGENT_URL=http://<host>:8799 ARTEXNX_AGENT_TOKEN=... \
  python app.py        # -> http://127.0.0.1:8787
"""

from __future__ import annotations

import html as _html
import json
import os
import queue
import re
import sys
import threading

from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_file,
    url_for,
)


def _html_escape(s: str) -> str:
    return _html.escape(s or "")


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import backup  # noqa: E402
import branding  # noqa: E402
import config  # noqa: E402
import evidence  # noqa: E402
import learning  # noqa: E402
import logkit  # noqa: E402
import playbooks  # noqa: E402
import reports  # noqa: E402
import uisettings  # noqa: E402
import updater  # noqa: E402
import webauth  # noqa: E402
from config import load_config  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402
from version import get_version  # noqa: E402

CFG = load_config()
_ui = uisettings.load_settings(CFG)
logkit.setup_logging(CFG, _ui["log_level"])
LOG = logkit.get_logger()
app = Flask(__name__)
app.secret_key = os.environ.get("ARTEXNX_SECRET", os.urandom(16).hex())


@app.errorhandler(Exception)
def _log_errors(e):
    # Log any unhandled error with a full traceback for diagnosis, then re-raise
    # so Flask's normal handling (and HTTP status) still applies.
    from werkzeug.exceptions import HTTPException
    if not isinstance(e, HTTPException):
        LOG.error("unhandled WebUI error — %s", logkit.kv(
            path=request.path, method=request.method, error=str(e)), exc_info=e)
    return e

# ---- Authentication (HTTP Basic) --------------------------------------------
# The UI can launch live offensive tasks, so it gates on a username + password.
# Credentials resolve from (1) the creds file managed by Settings / reset-auth.py,
# then (2) ARTEXNX_WEB_USER / ARTEXNX_WEB_PASSWORD env vars. On loopback with
# neither, auth is off (dev convenience). Off loopback with neither, the app
# refuses to start (see __main__).

WEB_USER = os.environ.get("ARTEXNX_WEB_USER", "operator")
WEB_PASSWORD = os.environ.get("ARTEXNX_WEB_PASSWORD", "")
AUTH_FILE = webauth.auth_file_path(CFG)
_BIND = os.environ.get("ARTEXNX_WEB_BIND", "127.0.0.1")
_LOOPBACK = _BIND in ("127.0.0.1", "::1", "localhost")


def _auth_required() -> bool:
    # Required when any credential source exists, or when listening off loopback.
    return webauth.auth_is_configured(AUTH_FILE, WEB_PASSWORD) or not _LOOPBACK


def _display_user() -> str:
    return webauth.current_user(AUTH_FILE, WEB_USER)


@app.before_request
def _check_auth():
    if not _auth_required():
        return None
    auth = request.authorization
    ok = (auth is not None and auth.type == "basic"
          and webauth.verify(AUTH_FILE, auth.username or "", auth.password or "",
                             env_user=WEB_USER, env_password=WEB_PASSWORD))
    if not ok:
        if request.path.startswith("/api/"):
            return Response(json.dumps({"error": "Authentication required."}), 401,
                            {"WWW-Authenticate": 'Basic realm="ARTEX-NX"',
                             "Content-Type": "application/json"})
        return Response(
            "Authentication required.", 401,
            {"WWW-Authenticate": 'Basic realm="ARTEX-NX"'})
    return None


# ---- Task run queue ---------------------------------------------------------
# Tasks can be created and started at any time. To avoid two engine runs
# competing for the single tool agent, runs are SERIALIZED: a start enqueues the
# task and one background worker thread processes the queue in order. RUN_STATE
# tracks LIVE status only (queued|running) and is in-memory; the DB task status
# is the source of truth for everything else (done/capped/failed/interrupted).
# Queue entries are strings: a task id, or "retest:<retest_id>" (0.50.0) for a
# finding retest. Both share the one worker so they never compete for the agent.
RUN_STATE: dict[str, str] = {}          # entry -> queued|running
_RUN_QUEUE: queue.Queue[str] = queue.Queue()
_QUEUED: list[str] = []                  # ordered list of queued task_ids
_QLOCK = threading.Lock()
_worker_started = False
_SHUTTING_DOWN = threading.Event()       # set by the SIGTERM handler


RETEST_PREFIX = "retest:"


def _is_retest(entry: str) -> bool:
    return entry.startswith(RETEST_PREFIX)


def _task_entries(entries) -> list[str]:
    """Only the task ids of a list of queue entries."""
    return [e for e in entries if not _is_retest(e)]


def g() -> Graph:
    return Graph(CFG["db_path"])


def _engine() -> Engine:
    return Engine(EngineConfig.from_cfg(CFG))


def _queue_position(task_id: str) -> int:
    """1-based position in the queue, or 0 if running/not queued."""
    with _QLOCK:
        return (_QUEUED.index(task_id) + 1) if task_id in _QUEUED else 0


def reorder_queue(order: list) -> list:
    """Set the queued-task order to `order` (task ids). Only ids currently queued
    are honoured; any queued id missing from `order` keeps its relative place at
    the end. Returns the new queue order."""
    with _QLOCK:
        current = set(_QUEUED)
        newq = [t for t in order if t in current]
        newq += [t for t in _QUEUED if t not in newq]
        _QUEUED[:] = newq
        return list(_QUEUED)


def enqueue_task(task_id: str) -> str:
    """Enqueue a run. Returns the resulting state for this task."""
    with _QLOCK:
        if RUN_STATE.get(task_id) in ("queued", "running"):
            return RUN_STATE[task_id]
        RUN_STATE[task_id] = "queued"
        _QUEUED.append(task_id)
    _RUN_QUEUE.put(task_id)
    return "queued"


_FINAL_DB_STATES = ("done", "capped", "failed", "stopped", "interrupted")


def _run_one(task_id: str) -> None:
    """Run one task to completion. Afterwards the task leaves RUN_STATE so its
    displayed status comes from the DB (the engine's final status), never from
    an in-memory guess that a restart would lose."""
    try:
        LOG.info("task run starting — %s", logkit.kv(task=task_id[:8]))
        _engine().run_task(task_id)
        final = (g().get_task(task_id) or {}).get("status")
        if final not in _FINAL_DB_STATES and not _SHUTTING_DOWN.is_set():
            LOG.error("task run ended without a final status — %s", logkit.kv(
                task=task_id[:8], status=final,
                hint="engine returned but left a non-final DB status; marked failed. "
                     "This is a bug in orchestrator.run_task's exit paths"))
            g().set_task_status(task_id, "failed")
            final = "failed"
        LOG.info("task run finished — %s", logkit.kv(task=task_id[:8], status=final))
    except Exception as e:  # a crashing run must not kill the worker thread
        if _SHUTTING_DOWN.is_set():
            LOG.warning("task run stopped by shutdown — %s", logkit.kv(
                task=task_id[:8], error=str(e)))
        else:
            LOG.error("task run crashed — %s", logkit.kv(
                task=task_id[:8], error=str(e),
                hint="see the traceback; the task is marked failed and can be "
                     "restarted to continue"), exc_info=True)
            try:
                g().set_task_status(task_id, "failed")
            except Exception as e2:
                LOG.error("could not mark crashed task failed — %s", logkit.kv(
                    task=task_id[:8], error=str(e2), hint="check DB access/permissions"),
                    exc_info=True)
    finally:
        with _QLOCK:
            if RUN_STATE.get(task_id) == "running":
                RUN_STATE.pop(task_id, None)
        _stall_warned.discard(task_id)


def enqueue_retest(retest_id: str) -> str:
    _ensure_worker()
    return enqueue_task(RETEST_PREFIX + retest_id)


def _run_retest(entry: str) -> None:
    """Run one queued retest job (Engine.run_retester never raises for model
    errors; anything else marks the job failed)."""
    rid = entry[len(RETEST_PREFIX):]
    try:
        r = g().get_retest(rid)
        if not r or r.get("status") not in ("queued", "running"):
            return                      # cancelled / already handled
        LOG.info("retest starting — %s", logkit.kv(retest=rid[:8], finding=r["finding_id"][:8]))
        out = _engine().run_retester(r["finding_id"], r.get("fix_note") or "", retest_id=rid)
        LOG.info("retest done — %s", logkit.kv(retest=rid[:8], status=out.get("status"),
                                                result=out.get("result")))
    except Exception as e:
        if _SHUTTING_DOWN.is_set():
            return
        LOG.error("retest crashed — %s", logkit.kv(
            retest=rid[:8], error=str(e),
            hint="see the traceback; the retest is marked failed — retest again"),
            exc_info=True)
        try:
            g().set_retest_status(rid, "failed", f"{type(e).__name__}: {e}")
        except Exception as e2:
            LOG.error("could not mark crashed retest failed — %s", logkit.kv(
                retest=rid[:8], error=str(e2), hint="check DB access/permissions"),
                exc_info=True)
    finally:
        with _QLOCK:
            if RUN_STATE.get(entry) == "running":
                RUN_STATE.pop(entry, None)


def _run_worker_loop():
    while True:
        _RUN_QUEUE.get()   # a token signals there is work; the actual next task is
        # taken from the HEAD of _QUEUED so drag-and-drop reordering takes effect.
        with _QLOCK:
            if not _QUEUED or _SHUTTING_DOWN.is_set():
                _RUN_QUEUE.task_done()
                continue
            task_id = _QUEUED.pop(0)
            RUN_STATE[task_id] = "running"
        try:
            if _is_retest(task_id):
                _run_retest(task_id)
            else:
                _run_one(task_id)
        finally:
            _RUN_QUEUE.task_done()


def _ensure_worker():
    global _worker_started
    if not _worker_started:
        _worker_started = True
        threading.Thread(target=_run_worker_loop, daemon=True).start()


def _start_or_queue_new(tid: str) -> tuple[bool, int]:
    """Auto-start a freshly created task: if nothing is running it begins
    immediately, otherwise it's queued (runs are serialized through one worker).
    Returns (started_immediately, queue_position)."""
    _ensure_worker(); _ensure_watchdog()
    other_running = any(k != tid and v == "running" for k, v in RUN_STATE.items())   # incl. retests
    enqueue_task(tid)
    pos = _queue_position(tid)
    return (not other_running and pos <= 1), pos


def _flash_new_task(started: bool, pos: int) -> None:
    if started:
        flash("Task created and started.")
    else:
        flash(f"Task created and queued (position {pos}); it starts when the "
              f"current run finishes.")


# ---- Shared actions ----------------------------------------------------------
# Every state-changing WebUI action is implemented ONCE here as a plain function
# (no flash/redirect). The HTML form routes and the JSON API (webui/api.py) both
# call these, which is what keeps the two at feature parity. Failures raise
# ServiceError(message, http_status).
class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _need_company(db, cid: str) -> dict:
    comp = db.get_company(cid)
    if not comp:
        raise ServiceError("No such target.", 404)
    return comp


def _need_task(db, tid: str) -> dict:
    t = db.get_task(tid)
    if not t:
        raise ServiceError("No such task.", 404)
    return t


def svc_create_target(name: str) -> str:
    import storage
    name = (name or "").strip()
    if not name:
        raise ServiceError("Target name is required.")
    cid = g().create_company(name)
    storage.ensure(CFG, cid)
    return cid


def svc_rename_target(cid: str, name: str) -> None:
    db = g()
    _need_company(db, cid)
    name = (name or "").strip()
    if not name:
        raise ServiceError("Target name is required.")
    with db.tx() as c:
        c.execute("UPDATE companies SET name=? WHERE id=?", (name, cid))


def svc_export_target(cid: str, include_captures: bool = False) -> tuple[str, bytes]:
    """Build the export bundle; returns (download_filename, gzip_bytes). Packet
    captures (pcap + TLS keys) only with include_captures."""
    import storage
    db = g()
    _need_company(db, cid)
    try:
        data = db.export_target(cid)
        path = storage.export_bundle(CFG, data, cid, include_captures=include_captures)
        with open(path, "rb") as f:
            blob = f.read()
    except Exception as e:
        LOG.error("target export failed — %s", logkit.kv(
            target=cid[:8], error=str(e), hint="check disk space/permissions under targets/"),
            exc_info=True)
        raise ServiceError(f"Export failed: {e}", 500)
    name = f"{data['company'].get('name','target')}-{os.path.basename(path)}"
    name = "".join(c if c.isalnum() or c in "-._" else "_" for c in name)
    LOG.info("target exported — %s", logkit.kv(target=cid[:8], bytes=len(blob)))
    return name, blob


def svc_import_target(raw: bytes) -> str:
    """Import an export bundle as a NEW target; returns the new target id."""
    import shutil as _sh

    import storage
    if not raw:
        raise ServiceError("No file selected.")
    try:
        data, extracted, task_folders = storage.read_bundle(raw)
        uploads_src = data.pop("_uploads_dir", "")
        db = g()
        new_cid, idmap = db.import_target(data)
        # copy per-task scans/evidence/reports into the new target's task folders
        old_to_new_task = {old: idmap.get(old) for old in task_folders}
        storage.install_task_files(CFG, new_cid, old_to_new_task, task_folders)
        logo = storage.install_uploads(CFG, new_cid, uploads_src)
        if logo:
            mime = branding.MIME.get(os.path.splitext(logo)[1].lower(), "")
            db.set_company_details(new_cid, logo_path=logo, logo_mime=mime)
        _sh.rmtree(extracted, ignore_errors=True)
        return new_cid
    except Exception as e:
        LOG.error("target import failed — %s", logkit.kv(
            error=str(e), hint="is the file an ARTEX-NX export (.tar.gz or data.json)?"),
            exc_info=True)
        raise ServiceError(f"Import failed: {e}")


def svc_delete_target(cid: str) -> dict:
    import storage
    db = g()
    comp = _need_company(db, cid)
    db.delete_company(cid)
    storage.remove(CFG, cid)
    LOG.warning("target deleted — %s", logkit.kv(target=cid[:8], name=comp["name"]))
    return comp


def svc_set_target_logo(cid: str, filename: str, data: bytes) -> None:
    import storage
    db = g()
    _need_company(db, cid)
    if not filename:
        raise ServiceError("No file selected.")
    try:
        path, mime = branding.save_image_to(storage.target_uploads(CFG, cid),
                                             "logo", filename, data)
    except ValueError as e:
        raise ServiceError(f"Logo rejected: {e}")
    db.set_company_details(cid, logo_path=path, logo_mime=mime)


def svc_set_org_logo(filename: str, data: bytes) -> None:
    if not filename:
        raise ServiceError("No file selected.")
    try:
        path, mime = branding.save_image(CFG, "org_logo", filename, data)
    except ValueError as e:
        raise ServiceError(f"Logo rejected: {e}")
    uisettings.save_settings(CFG, {"org_logo_path": path, "org_logo_mime": mime})


def svc_import_scope(cid: str, text: str, default_kind: str) -> dict:
    """Bulk-add scope rules from list text. Returns counts + a summary message."""
    db = g()
    _need_company(db, cid)
    default_kind = "exclude" if default_kind == "exclude" else "include"
    entries = _parse_scope_list(text, default_kind)
    if not entries:
        raise ServiceError("No scope entries found in the file.")
    existing = {(r["kind"], r["value"]) for r in db.list_scope(cid)}
    added = skipped = 0
    for kind, value in entries[:5000]:        # sane upper bound
        if (kind, value) in existing:
            skipped += 1
            continue
        db.add_scope(cid, kind, value)
        existing.add((kind, value))
        added += 1
    msg = f"Imported {added} scope rule{'s' if added != 1 else ''}"
    if skipped:
        msg += f" ({skipped} duplicate{'s' if skipped != 1 else ''} skipped)"
    if len(entries) > 5000:
        msg += f"; stopped at 5000 of {len(entries)} entries"
    return {"added": added, "skipped": skipped, "total": len(entries),
            "truncated": len(entries) > 5000, "message": msg + "."}


def svc_create_task(cid: str, title: str, goal: str, budget_turns) -> dict:
    """Create a task and auto-start (or queue) it, exactly like the WebUI."""
    db = g()
    _need_company(db, cid)
    try:
        bt = int(budget_turns if budget_turns not in (None, "") else 40)
    except (TypeError, ValueError):
        bt = 40
    tid = db.create_task(cid, (title or "task").strip() or "task",
                         (goal or "explore").strip() or "explore", budget_turns=bt)
    started, pos = _start_or_queue_new(tid)
    return {"id": tid, "started": started, "queue_position": pos}


def svc_run_task(tid: str) -> dict:
    """Start (enqueue) a task. Returns {state, queue_position, changed}."""
    _need_task(g(), tid)
    _ensure_worker(); _ensure_watchdog()
    state = RUN_STATE.get(tid)
    if state in ("running", "queued"):
        return {"state": state, "queue_position": _queue_position(tid), "changed": False}
    enqueue_task(tid)
    return {"state": RUN_STATE.get(tid, "queued"),
            "queue_position": _queue_position(tid), "changed": True}


def svc_restart_task(tid: str, add_turns) -> dict:
    """Continue a task where it left off (re-queue in-flight intents, top up
    the budget if asked or if exhausted). Raises 409 if already running/queued."""
    _ensure_worker(); _ensure_watchdog()
    db = g()
    _need_task(db, tid)
    if RUN_STATE.get(tid) in ("running", "queued"):
        raise ServiceError("Already running/queued.", 409)
    reset = db.reset_claimed_intents(tid)         # resume interrupted intents
    try:
        add = int(add_turns or 0)
    except (TypeError, ValueError):
        add = 0
    if add > 0:
        db.extend_budget(tid, add_turns=add)
    else:
        turns_left, _ = db.budget_left(tid)
        if turns_left <= 0:
            db.extend_budget(tid, add_turns=20)
            add = 20
    _stall_warned.discard(tid)
    enqueue_task(tid)
    LOG.info("task restarted to continue — %s", logkit.kv(
        task=tid[:8], reset_intents=reset, added_turns=add))
    return {"reset_intents": reset, "added_turns": add,
            "state": RUN_STATE.get(tid, "queued"), "queue_position": _queue_position(tid)}


REPORT_FORMATS = ("html", "pdf", "md")


def svc_render_report(tid: str, template: str, fmt: str) -> tuple[bytes, str, str, str]:
    """Render + save a report. Returns (data, mimetype, disposition, filename)."""
    import storage
    db = g()
    t = _need_task(db, tid)
    cid = t["company_id"]
    template = template or "technical"
    if template not in reports.list_templates():
        raise ServiceError(f"Unknown template '{template}'.", 404)
    if fmt not in REPORT_FORMATS:
        raise ServiceError("fmt must be one of: html, pdf, md.")
    if fmt == "pdf":
        try:
            pdf = reports.render_pdf(db, tid, template, cfg=CFG)
        except Exception as e:  # noqa: BLE001
            LOG.error("PDF report failed — %s", logkit.kv(
                task=tid[:8], error=str(e), hint="is a PDF backend (weasyprint/wkhtmltopdf) installed?"))
            raise ServiceError(f"PDF error: {e}", 500)
        storage.save_report(CFG, cid, tid, f"{template}-{storage.stamp()}.pdf", pdf)
        return pdf, "application/pdf", "attachment", f"{template}-report.pdf"
    try:
        md = reports.render_report(db, tid, template, cfg=CFG)
    except Exception as e:  # noqa: BLE001
        raise ServiceError(f"Report error: {e}", 500)
    if fmt == "md":
        storage.save_report(CFG, cid, tid, f"{template}-{storage.stamp()}.md", md.encode())
        return md.encode(), "text/markdown", "attachment", f"{template}-report.md"
    html = reports.markdown_to_html(md, title=f"{t['title']} — {template}")
    storage.save_report(CFG, cid, tid, f"{template}-{storage.stamp()}.html", html.encode())
    return html.encode(), "text/html", "inline", f"{template}-report.html"


def svc_set_finding_status(fid: str, status: str) -> None:
    db = g()
    if not db.get_finding(fid):
        raise ServiceError("No such finding.", 404)
    if status not in _FINDING_STATUSES:
        raise ServiceError(f"status must be one of: {', '.join(_FINDING_STATUSES)}.")
    db.set_finding_status(fid, status)
    LOG.info("finding status changed — %s", logkit.kv(finding=fid[:8], status=status))


def _jload(s, default):
    try:
        return json.loads(s) if s else default
    except (TypeError, ValueError):
        return default


def _trace_out(tr: dict) -> dict:
    """A traces row for the API: argv/args decoded, output kept."""
    return {"id": tr["id"], "task_id": tr["task_id"], "intent_id": tr.get("intent_id"),
            "role": tr["role"], "tool": tr["tool"], "argv": _jload(tr.get("argv"), []),
            "args": _jload(tr.get("args"), {}), "exit_code": tr.get("exit_code"),
            "duration_ms": tr.get("duration_ms"), "created_at": tr["created_at"],
            "has_scan_file": bool(tr.get("scan_file")),
            **({"stdout": tr.get("stdout") or "", "stderr": tr.get("stderr") or "",
                # the DB keeps 200 KB (graph.add_trace); the scans/ file keeps more
                "stdout_truncated": len(tr.get("stdout") or "") >= 200_000}
               if "stdout" in tr else {})}


def _traffic_out(t: dict | None) -> dict | None:
    if not t:
        return None
    return {"id": t["id"], "method": t["method"], "url": t["url"],
            "status_code": t["status_code"],
            "req_headers": _jload(t.get("req_headers"), {}), "req_body": t.get("req_body") or "",
            "resp_headers": _jload(t.get("resp_headers"), {}),
            "resp_body": t.get("resp_body") or "", "trace_id": t.get("trace_id")}


def _ranges(ev: str, tr: dict | None) -> dict:
    if not tr:
        return {"stdout": [], "stderr": []}
    return {"stdout": [list(r) for r in evidence.find_ranges(ev, tr.get("stdout") or "")],
            "stderr": [list(r) for r in evidence.find_ranges(ev, tr.get("stderr") or "")]}


def svc_get_finding(fid: str) -> dict:
    """Everything about one finding: context, the command that produced it (or a
    labelled best guess for findings recorded before 0.45.5), where the evidence
    sits in its output, the intent's other commands, traffic and retests."""
    db = g()
    f = db.get_finding(fid)
    if not f:
        raise ServiceError("No such finding.", 404)
    t = db.get_task(f["task_id"]) or {}
    comp = db.get_company(t.get("company_id", "")) or {}
    intent = db.get_intent(f["intent_id"]) if f.get("intent_id") else None

    source, reason, tr = "none", None, None
    if f.get("trace_id"):
        tr = db.get_trace(f["trace_id"])
        source = "recorded" if tr else "none"
    elif intent:
        # Best guess: only commands of this intent that ran before the finding.
        before = [x for x in db.intent_traces(intent["id"], with_output=True)
                  if x["created_at"] <= f["created_at"]]
        if before:
            newest = list(reversed(before))
            tr = evidence.pick(f["evidence"], newest,
                               lambda x: f"{x['stdout'] or ''}\n{x['stderr'] or ''}")
            reason = "evidence_match" if tr else "last_before_finding"
            tr = tr or newest[0]
            source = "best_guess"

    traffic = None
    if source == "recorded" and f.get("traffic_id"):
        traffic = db.get_traffic(f["traffic_id"])
    elif tr:
        tid = db.traffic_for_trace(tr["id"])
        traffic = db.get_traffic(tid) if tid else None

    others = db.intent_traces(intent["id"]) if intent else []
    return {
        **f,
        "company_id": t.get("company_id"), "company_name": comp.get("name"),
        "task_title": t.get("title"),
        "intent": {"id": intent["id"], "summary": intent["summary"]} if intent else None,
        "assets": [{"kind": a["kind"], "value": a["value"]} for a in db.finding_assets(fid)],
        "command_source": source,
        "best_guess_reason": reason,
        "command": ({**_trace_out(tr), "capture": svc_trace_capture(tr["id"])}
                    if tr else None),
        "evidence_ranges": _ranges(f["evidence"], tr),
        "intent_commands": [{**_trace_out(x), "is_command": bool(tr and x["id"] == tr["id"])}
                            for x in others],
        "traffic": _traffic_out(traffic),
        "retests": [_retest_out(db, r) for r in db.list_retests(fid)],
    }


RETEST_LABELS = {"still_reproducible": "Still reproducible", "fixed": "Fixed",
                 "cannot_confirm": "Inconclusive"}
RETEST_NOTE_MAX = 2000


def _retest_out(db, r: dict) -> dict:
    try:
        tids = [t for t in json.loads(r.get("trace_ids") or "[]") if isinstance(t, str)]
    except (TypeError, ValueError):
        tids = []
    cmds = []
    for t in tids:
        tr = db.get_trace(t)
        if tr:
            cmds.append({"id": tr["id"], "tool": tr["tool"], "argv": _jload(tr.get("argv"), []),
                         "exit_code": tr.get("exit_code"), "created_at": tr["created_at"]})
    return {"id": r["id"], "finding_id": r["finding_id"], "status": r.get("status") or "done",
            "result": r.get("result") or None,
            "label": RETEST_LABELS.get(r.get("result") or "", ""),
            "source": r.get("source") or "llm", "note": r.get("note") or "",
            "fix_note": r.get("fix_note") or "", "requested_by": r.get("requested_by") or "",
            "tokens": r.get("tokens") or 0, "error": r.get("error") or "",
            "regressed": bool(r.get("regressed")), "created_at": r["created_at"],
            "started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
            "commands": cmds}


def svc_list_retests(fid: str) -> list[dict]:
    db = g()
    if not db.get_finding(fid):
        raise ServiceError("No such finding.", 404)
    return [_retest_out(db, r) for r in db.list_retests(fid)]


def svc_retest_finding(fid: str, note: str = "") -> dict:
    """Queue a retest of one finding (0.50.0). 409 if one is already queued or
    running for it. It runs in the shared run queue (one job at a time)."""
    db = g()
    if not db.get_finding(fid):
        raise ServiceError("No such finding.", 404)
    note = (note or "").strip()
    if len(note) > RETEST_NOTE_MAX:
        raise ServiceError(f"note is limited to {RETEST_NOTE_MAX} characters")
    _ensure_watchdog()      # startup reconcile first, so it can't touch this new job
    with _QLOCK:   # the check + insert must not race a second click
        if db.active_retest(fid):
            raise ServiceError("A retest of this finding is already queued or running.", 409)
        rid = db.queue_retest(fid, note, _display_user())
    enqueue_retest(rid)
    LOG.info("retest queued — %s", logkit.kv(retest=rid[:8], finding=fid[:8],
                                             user=_display_user()))
    out = _retest_out(db, db.get_retest(rid))
    out["queue_position"] = _queue_position(RETEST_PREFIX + rid)
    return out


def svc_set_retest_turns(turns) -> dict:
    try:
        n = int(str(turns).strip())
    except (TypeError, ValueError):
        raise ServiceError("retest_max_turns must be a whole number")
    if not 1 <= n <= uisettings.RETEST_MAX_TURNS_MAX:
        raise ServiceError(f"retest_max_turns must be 1..{uisettings.RETEST_MAX_TURNS_MAX}")
    s = uisettings.save_settings(CFG, {"retest_max_turns": n})
    LOG.info("retest turns changed — %s", logkit.kv(turns=n, user=_display_user()))
    return {"retest_max_turns": s["retest_max_turns"]}


def svc_get_trace(trace_id: str, finding_id: str | None = None) -> dict:
    """One command with its output. With finding_id, also where that finding's
    evidence appears in it."""
    db = g()
    tr = db.get_trace(trace_id)
    if not tr:
        raise ServiceError("No such command.", 404)
    out = _trace_out(tr)
    out["capture"] = svc_trace_capture(trace_id)
    if finding_id:
        f = db.get_finding(finding_id)
        if f:
            out["evidence_ranges"] = _ranges(f["evidence"], tr)
    return out


FT_PAGE_SIZES = (10, 25, 50, 100, 250, 500)
FT_FACETS = tuple(Graph.FINDING_FACETS)          # multi-value filters
FT_TEXT = ("q", "title", "asset")                # "contains" filters
_FT_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _ft_state(args, fixed: dict | None = None) -> dict:
    """Normalised findings-table state from request args (a MultiDict or dict).
    Raises ServiceError(400) on a bad sort, direction, page or date."""
    def many(k):
        v = args.getlist(k) if hasattr(args, "getlist") else args.get(k) or []
        return [str(x) for x in ([v] if isinstance(v, str) else v) if str(x) != ""]

    def one(k):
        v = args.get(k)
        return "" if v is None else str(v).strip()

    st: dict = {k: many(k) for k in FT_FACETS}
    for k in FT_TEXT:
        st[k] = one(k)[:200]
    for k in ("from", "to"):
        v = one(k)
        if v and not _FT_DATE.match(v):
            raise ServiceError(f"{k} must be a date like 2026-12-31.")
        st[k] = v
    st["sort"] = one("sort") or "severity"
    if st["sort"] not in Graph.FINDING_SORTS:
        raise ServiceError(f"sort must be one of: {', '.join(Graph.FINDING_SORTS)}.")
    st["dir"] = one("dir") or ("desc" if st["sort"] == "found" else "asc")
    if st["dir"] not in ("asc", "desc"):
        raise ServiceError("dir must be asc or desc.")
    try:
        st["page"] = max(1, int(one("page") or 1))
        st["per_page"] = int(one("per_page") or 25)
    except ValueError:
        raise ServiceError("page and per_page must be numbers.") from None
    if st["per_page"] not in FT_PAGE_SIZES:
        raise ServiceError(f"per_page must be one of: {', '.join(map(str, FT_PAGE_SIZES))}.")
    for k, v in (fixed or {}).items():       # page context (task / target) always wins
        st[k] = list(v)
    return st


def _ft_filters(st: dict) -> dict:
    """Table state -> Graph filter dict (dates become local-midnight epochs)."""
    import datetime as _d
    flt = {k: st[k] for k in FT_FACETS if st.get(k)}
    for k in FT_TEXT:
        if st.get(k):
            flt[k] = st[k]
    if st.get("from"):
        flt["from"] = _d.datetime.strptime(st["from"], "%Y-%m-%d").timestamp()
    if st.get("to"):   # inclusive: up to the end of that day
        flt["to"] = (_d.datetime.strptime(st["to"], "%Y-%m-%d")
                     + _d.timedelta(days=1)).timestamp()
    return flt


def svc_list_findings(st: dict) -> dict:
    """One page of findings for the table / API, filtered and sorted on the
    server. `tool` / `retest` are None when there is no recorded command / no
    retest (filter for those with the value '-')."""
    rows, total = g().query_findings(_ft_filters(st), st["sort"], st["dir"] == "desc",
                                     st["per_page"], (st["page"] - 1) * st["per_page"])
    pages = max(1, -(-total // st["per_page"]))
    for r in rows:
        r["tool"] = None if r["tool"] == "-" else r["tool"]
        r["retest"] = None if r["retest"] == "-" else r["retest"]
    return {"items": rows, "total": total, "page": st["page"], "per_page": st["per_page"],
            "pages": pages, "sort": st["sort"], "dir": st["dir"]}


def svc_finding_facets(st: dict) -> dict:
    """Per filter column, the values with counts under the other filters."""
    db = g()
    facets = db.finding_facets(_ft_filters(st))
    names = {"company_id": {c["id"]: c["name"] for c in db.list_companies()},
             "task_id": {t["id"]: t["title"] for t in db.list_tasks()}}
    special = {"tool": "(not recorded)", "retest": "(none)"}
    for key, items in facets.items():
        for i in items:
            if i["value"] == "-" and key in special:
                i["label"] = special[key]
            elif key in names:
                i["label"] = names[key].get(i["value"], i["label"] or i["value"])
        order = ({s: n for n, s in enumerate(_SEV_ORDER)} if key == "severity" else
                 {s: n for n, s in enumerate(_FINDING_STATUSES)} if key == "status" else None)
        if order:
            items.sort(key=lambda i, o=order: o.get(i["value"], 99))
        else:
            items.sort(key=lambda i: (i["value"] == "-", str(i["label"] or "").lower()))
    return facets


def svc_trace_output(trace_id: str) -> tuple[bytes, str]:
    """A command's output as a text file: (data, filename). Serves the task's
    scans/ file when it exists (the full copy, up to the agent's 400 KB);
    otherwise the copy in the database (first 200 KB)."""
    db = g()
    raw = db.get_trace(trace_id)
    sf = (raw or {}).get("scan_file") or ""
    if raw and sf and os.path.basename(sf) == sf:
        import storage
        t = db.get_task(raw["task_id"]) or {}
        if t.get("company_id"):
            path = os.path.join(storage.scans_dir(CFG, t["company_id"], raw["task_id"]), sf)
            if os.path.isfile(path):
                with open(path, "rb") as fh:
                    return fh.read(), sf
    tr = svc_get_trace(trace_id)
    argv = " ".join(str(a) for a in tr["argv"]) or tr["tool"] or ""
    text = (f"$ {argv}\n(exit {tr['exit_code']}, {tr['duration_ms']} ms, "
            f"{_fmt_ts(tr['created_at'])})\n\n--- stdout ---\n{tr['stdout']}\n"
            f"--- stderr ---\n{tr['stderr']}\n")
    tool = re.sub(r"[^A-Za-z0-9_-]", "", tr["tool"] or "tool") or "tool"
    return text.encode("utf-8", "replace"), f"{tool}-{trace_id[:8]}-output.txt"


# ---- packet captures (0.49.0): stats, downloads, packet list -----------------
CAPTURE_KINDS = {   # kind -> (pcap_captures column, download suffix, mimetype)
    "pcap": ("pcap_file", ".pcap", "application/vnd.tcpdump.pcap"),
    "keys": ("keys_file", "-tls-keys.log", "text/plain"),
    "pcapng": ("dsb_file", "-with-keys.pcapng", "application/octet-stream"),
}
PACKETS_PER_PAGE = 100


def _human_bytes(n) -> str:
    n = int(n or 0)
    for unit, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} B"


def _capture_paths(row: dict) -> dict:
    """{kind: absolute path} for the capture files that exist on disk. File
    names must be bare names inside the task's scans/ (no traversal)."""
    import storage
    t = g().get_task(row["task_id"]) or {}
    if not t.get("company_id"):
        return {}
    base = os.path.realpath(storage.scans_dir(CFG, t["company_id"], row["task_id"]))
    out = {}
    for kind, (col, _sfx, _mime) in CAPTURE_KINDS.items():
        name = row.get(col) or ""
        if not name or os.path.basename(name) != name or name in (".", ".."):
            continue
        path = os.path.realpath(os.path.join(base, name))
        if path.startswith(base + os.sep) and os.path.isfile(path):
            out[kind] = path
    return out


def _capture_message(c: dict) -> str:
    st, reason = c["status"], c.get("reason") or ""
    if st == "none":
        return "No PCAP captured."
    if st == "disabled":
        return "No PCAP captured: capture was off (Settings → Tasks)."
    if st == "unavailable":
        return "No PCAP captured: the tool agent couldn't capture" + (f" ({reason})." if reason else ".")
    if st == "failed":
        return "No PCAP captured: the capture failed" + (f" ({reason})." if reason else ".")
    size = f"{_human_bytes(c['bytes_kept'])}, {c['packets_kept']:,} packets"
    if not c["files"].get("pcap"):
        return (f"Captured ({size}), but the file is not in this copy (exported or "
                "backed up without captures).")
    if c["truncated"]:
        size += (f" · truncated: kept {_human_bytes(c['bytes_kept'])} of "
                 f"{_human_bytes(c['bytes_total'])} ({c['packets_total']:,} packets)")
    return size


def svc_trace_capture(trace_id: str) -> dict:
    """A command's packet capture: status (none | captured | disabled |
    unavailable | failed), sizes, which files are on disk, and a one-line
    message for the UI."""
    db = g()
    if not db.get_trace(trace_id):
        raise ServiceError("No such command.", 404)
    row = db.get_pcap_capture(trace_id)
    if not row:
        c = {"status": "none", "reason": "", "files": {k: False for k in CAPTURE_KINDS}}
    else:
        paths = _capture_paths(row)
        c = {k: row[k] for k in ("status", "reason", "bytes_total", "packets_total",
                                 "bytes_kept", "packets_kept", "cap_bytes", "keys_bytes",
                                 "dsb_bytes", "duration_ms", "created_at")}
        c["truncated"] = bool(row["truncated"])
        c["files"] = {k: k in paths for k in CAPTURE_KINDS}
    c["message"] = _capture_message(c)
    return c


def svc_capture_file(trace_id: str, kind: str) -> tuple[str, str, str]:
    """(path, download name, mimetype) of one capture file."""
    if kind not in CAPTURE_KINDS:
        raise ServiceError("kind must be pcap, keys or pcapng", 400)
    db = g()
    tr = db.get_trace(trace_id)
    row = db.get_pcap_capture(trace_id) if tr else None
    path = _capture_paths(row).get(kind) if row else None
    if not path:
        raise ServiceError("No such capture file for this command.", 404)
    tool = re.sub(r"[^A-Za-z0-9_-]", "", tr["tool"] or "tool") or "tool"
    _col, sfx, mime = CAPTURE_KINDS[kind]
    return path, f"{tool}-{trace_id[:8]}{sfx}", mime


def svc_trace_packets(trace_id: str, page=1, per_page=PACKETS_PER_PAGE) -> dict:
    """One page of the packet list (shallow: addresses, ports, flags; no
    decoding). {items, page, per_page, total, pages, complete, error}."""
    import pcaplist
    try:
        page, per_page = int(page or 1), int(per_page or PACKETS_PER_PAGE)
    except (TypeError, ValueError):
        raise ServiceError("page and per_page must be whole numbers", 400)
    if page < 1 or not 1 <= per_page <= 1000:
        raise ServiceError("page must be ≥ 1 and per_page 1..1000", 400)
    path, _name, _mime = svc_capture_file(trace_id, "pcap")
    try:
        r = pcaplist.packet_page(path, page, per_page)
    except OSError as e:
        LOG.error("packet list failed — %s", logkit.kv(
            trace=trace_id[:8], error=str(e), hint="check the task's scans/ file permissions"),
            exc_info=True)
        raise ServiceError(f"Could not read the capture: {e}", 500)
    row = g().get_pcap_capture(trace_id) or {}
    total = r["seen"] if r["complete"] else max(r["seen"], row.get("packets_kept") or 0)
    return {"items": r["items"], "page": page, "per_page": per_page, "total": total,
            "pages": max(1, -(-total // per_page)), "complete": r["complete"],
            "error": r["error"]}


def svc_candidates_action(action: str, items: list) -> dict:
    """Promote or dismiss one or many learned-rule candidates."""
    if action not in ("promote", "dismiss"):
        raise ServiceError("bad action")
    db = g()
    promoted, count, errors = [], 0, []
    for it in items or []:
        sig = str((it or {}).get("signature", ""))
        tool = str((it or {}).get("tool", ""))
        asig = str((it or {}).get("args_sig", ""))
        if not sig or not tool:
            continue
        try:
            if action == "promote":
                promoted.append(learning.promote(CFG, db, sig, tool, asig))
            else:
                learning.dismiss(CFG, db, sig, tool, asig)
            count += 1
        except (ValueError, FileNotFoundError) as e:
            errors.append(str(e))
    return {"ok": True, "action": action, "count": count,
            "promoted": promoted, "errors": errors}


def svc_save_credentials(user: str, password: str, confirm: str) -> None:
    user = (user or "").strip()
    if not user or not password:
        raise ServiceError("Username and password are required.")
    if password != confirm:
        raise ServiceError("Passwords did not match.")
    webauth.save_creds(AUTH_FILE, user, password)
    LOG.warning("WebUI credentials changed — %s", logkit.kv(user=user))


def svc_set_auto_resume(enabled) -> bool:
    """Turn 'resume tasks after a restart' on/off. Returns the saved value."""
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    enabled = bool(enabled)
    uisettings.save_settings(CFG, {"auto_resume_tasks": enabled})
    LOG.info("auto-resume setting changed — %s", logkit.kv(enabled=enabled))
    return enabled


_REASONER_CHOICES = ("", "claude", "local")


def svc_reasoner_state(check_health: bool = True) -> dict:
    """Effective reasoner per role, where each value comes from, the local
    server's address and (optionally) health. The token is never returned."""
    from agents.local_llm import LocalLLMDriver
    from agents.routing import ROLES, reasoner_for
    s = uisettings.load_settings(CFG)
    base = {k: CFG.get(k) for k in config.LLM_KEYS}
    eff = uisettings.effective_llm_cfg(base, s)
    roles = {r: reasoner_for(r, eff) for r in ROLES}
    out = {
        "config": {k: base.get(k) or "" for k in uisettings.REASONER_KEYS},
        "overrides": {k: s.get(k, "") for k in uisettings.REASONER_KEYS},
        "effective": roles,
        "llm_unavailable_action": s["llm_unavailable_action"],
        "llm_url": eff.get("llm_url") or "",
        "llm_model": eff.get("llm_model") or "",
        "llm_format": eff.get("llm_format") or "json_schema",
        "llm_token_set": bool(CFG.get("llm_token")),
        "tool_output_chars": int(CFG.get("tool_output_chars", 16000)),
        "health": None,
    }
    if check_health and "local" in roles.values():
        out["health"] = LocalLLMDriver(out["llm_url"], CFG.get("llm_token", "")).health()
    return out


def svc_set_reasoner(updates: dict) -> dict:
    """Save runtime reasoner overrides. Keys: reasoner, reasoner_planner,
    reasoner_worker, reasoner_retester ("" = use config.json, else claude|local)
    and llm_unavailable_action (pause|fallback_claude). Applies to the next run."""
    clean = {}
    for k, v in (updates or {}).items():
        v = "" if v is None else str(v).strip().lower()
        if k in uisettings.REASONER_KEYS:
            if v not in _REASONER_CHOICES:
                raise ServiceError(f"{k} must be one of: (blank), claude, local")
            clean[k] = v
        elif k == "llm_unavailable_action":
            if v not in ("pause", "fallback_claude"):
                raise ServiceError("llm_unavailable_action must be pause or fallback_claude")
            clean[k] = v
        else:
            raise ServiceError(f"unknown reasoner setting {k!r}")
    if not clean:
        raise ServiceError("nothing to change")
    uisettings.save_settings(CFG, clean)
    LOG.info("reasoner settings changed — %s", logkit.kv(**clean))
    return svc_reasoner_state(check_health=False)


def svc_set_approval_settings(mode, timeout_minutes=None) -> dict:
    """approve_tool_calls: off | llm (model-proposed calls) | all (also playbook
    rules); approval_timeout_minutes: unanswered -> denied (0 = wait forever).
    Applies to the next tool call, including in a running task."""
    mode = (str(mode or "")).strip().lower()
    if mode not in uisettings.APPROVAL_MODES:
        raise ServiceError("approve_tool_calls must be off, llm or all")
    upd = {"approve_tool_calls": mode}
    if timeout_minutes not in (None, ""):
        try:
            tm = int(timeout_minutes)
        except (TypeError, ValueError):
            raise ServiceError("approval_timeout_minutes must be a whole number")
        if not 0 <= tm <= 10_080:
            raise ServiceError("approval_timeout_minutes must be 0..10080 (0 = no timeout)")
        upd["approval_timeout_minutes"] = tm
    s = uisettings.save_settings(CFG, upd)
    LOG.warning("tool-call approval setting changed — %s", logkit.kv(
        mode=s["approve_tool_calls"], timeout_min=s["approval_timeout_minutes"],
        user=_display_user()))
    return {k: s[k] for k in ("approve_tool_calls", "approval_timeout_minutes")}


def svc_set_repeat_window(minutes) -> dict:
    """repeat_window_minutes: within ONE task, an identical model-proposed tool
    call (or planner intent) inside this window is not repeated; 0 = off.
    Applies to the next call, including in a running task."""
    try:
        m = int(str(minutes).strip())
    except (TypeError, ValueError):
        raise ServiceError("repeat_window_minutes must be a whole number")
    if not 0 <= m <= uisettings.REPEAT_WINDOW_MAX:
        raise ServiceError(f"repeat_window_minutes must be 0..{uisettings.REPEAT_WINDOW_MAX} (0 = off)")
    s = uisettings.save_settings(CFG, {"repeat_window_minutes": m})
    LOG.info("repeat window changed — %s", logkit.kv(
        minutes=s["repeat_window_minutes"], user=_display_user()))
    return {"repeat_window_minutes": s["repeat_window_minutes"]}


def svc_capture_settings() -> dict:
    s = uisettings.load_settings(CFG)
    return {"capture_pcaps": s["capture_pcaps"], "pcap_cap_mb": s["pcap_cap_mb"]}


def svc_set_capture_settings(capture_pcaps=None, pcap_cap_mb=None) -> dict:
    """Per-command packet capture: on/off and the per-command cap in MB.
    Applies to the next tool call (each run reads Settings when it starts)."""
    upd: dict = {}
    if capture_pcaps is not None:
        if not isinstance(capture_pcaps, bool):
            raise ServiceError("capture_pcaps must be true or false")
        upd["capture_pcaps"] = capture_pcaps
    if pcap_cap_mb is not None:
        try:
            mb = int(str(pcap_cap_mb).strip())
        except (TypeError, ValueError):
            raise ServiceError("pcap_cap_mb must be a whole number")
        if not 1 <= mb <= uisettings.PCAP_CAP_MAX_MB:
            raise ServiceError(f"pcap_cap_mb must be 1..{uisettings.PCAP_CAP_MAX_MB}")
        upd["pcap_cap_mb"] = mb
    if not upd:
        raise ServiceError("nothing to change (capture_pcaps, pcap_cap_mb)")
    s = uisettings.save_settings(CFG, upd)
    LOG.info("capture settings changed — %s", logkit.kv(
        capture=s["capture_pcaps"], cap_mb=s["pcap_cap_mb"], user=_display_user()))
    return {"capture_pcaps": s["capture_pcaps"], "pcap_cap_mb": s["pcap_cap_mb"]}


def _ser_approval(a: dict) -> dict:
    try:
        args = json.loads(a.get("args") or "{}")
    except ValueError:
        args = {}
    return {"id": a["id"], "tool": a["tool"], "args": args, "source": a["source"],
            "status": a["status"], "note": a["note"], "decided_by": a["decided_by"],
            "created_at": a["created_at"], "decided_at": a["decided_at"]}


def svc_list_approvals(tid: str, status: str | None = None) -> list[dict]:
    db = g()
    if not db.get_task(tid):
        raise ServiceError("No such task.", 404)
    return [_ser_approval(a) for a in db.list_approvals(tid, status)]


def svc_decide_approval(tid: str, aid: str, decision: str, note: str = "") -> dict:
    """Approve or deny ONE pending tool call of a task."""
    decision = (decision or "").strip().lower()
    status = {"approve": "approved", "approved": "approved",
              "deny": "denied", "denied": "denied"}.get(decision)
    if not status:
        raise ServiceError("decision must be approve or deny")
    db = g()
    a = db.get_approval(aid)
    if not a or a["task_id"] != tid:
        raise ServiceError("No such approval for this task.", 404)
    if not db.decide_approval(aid, status, (note or "").strip(), _display_user()):
        raise ServiceError(f"Already {a['status']}.", 409)
    LOG.warning("tool call %s — %s", status, logkit.kv(
        task=tid[:8], approval=aid[:8], tool=a["tool"], user=_display_user(),
        note=(note or "")[:200]))
    return _ser_approval(db.get_approval(aid))


def _pending_approval_count() -> int:
    try:
        return len(g().list_approvals(status="pending"))
    except Exception:  # noqa: BLE001
        return 0


def _approvals_html(tid: str, rows: list[dict]) -> str:
    """Pending calls with Approve/Deny, then the last few decisions. Every
    model-supplied value is escaped (tool args come from the model)."""
    esc = _html_escape
    pend = [a for a in rows if a["status"] == "pending"]
    done = [a for a in rows if a["status"] != "pending"][:8]
    out = []
    for a in pend:
        args = esc(json.dumps(a["args"], sort_keys=True))
        act = url_for("task_approval", tid=tid, aid=a["id"])
        out.append(
            f"<tr><td><b>{esc(a['tool'])}</b> <span class='muted'>({esc(a['source'])})</span>"
            f"<div><code style='white-space:pre-wrap;word-break:break-all'>{args}</code></div></td>"
            f"<td><form method='post' action='{act}' class='inline'>"
            f"<input name='note' placeholder='note (optional)' style='max-width:180px'>"
            f"<button name='decision' value='approve' class='btn sm'>Approve</button>"
            f"<button name='decision' value='deny' class='btn sm ghost'>Deny</button>"
            f"</form></td></tr>")
    for a in done:
        out.append(
            f"<tr class='muted'><td>{esc(a['tool'])} "
            f"<code style='word-break:break-all'>{esc(json.dumps(a['args'], sort_keys=True)[:160])}</code></td>"
            f"<td><span class='pill'>{esc(a['status'])}</span> {esc(a['decided_by'] or '')}"
            f"{(' · ' + esc(a['note'])) if a['note'] else ''}</td></tr>")
    return "".join(out) or "<tr><td colspan=2 class='muted'>none</td></tr>"


def _llm_pins() -> dict:
    """KEY="value" pairs from scripts/llm-pins.conf (data-only file)."""
    out = {}
    try:
        with open(os.path.join(ROOT, "scripts", "llm-pins.conf")) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and k.startswith("ARTEXNX_") and not k.startswith("#"):
                    out[k] = v.split("#", 1)[0].strip().strip('"')
    except OSError:
        pass
    return out


def _pinned(v: str) -> bool:
    return bool(v) and not v.startswith("__REPLACE_ME_")


# Bimo sizes the WebUI offers (updater.LLM_QUANTS), and install.sh choose_fit's
# auto order: Q4_0 is never auto-picked. Keep in sync with install.sh.
_LLM_QUANT_NOTES = {"Q8_0": "best quality, slowest",
                    "Q5_K_M": "balanced",
                    "Q4_K_M": "faster, a little less accurate",
                    "Q4_0": "fastest on CPU, lowest quality (dev / low-end boxes)"}
_LLM_FIT_AUTO = (("Q8_0", 32768), ("Q5_K_M", 32768), ("Q4_K_M", 32768),
                 ("Q5_K_M", 16384), ("Q4_K_M", 16384), ("Q4_K_M", 8192))
LLM_UNIT = "/etc/systemd/system/artexnx-llm.service"


_HOST_MEM: dict = {}


def _llm_mem_budget_mb() -> int:
    """Memory the model may use on this host, as install.sh _mem_budget_mb:
    NVIDIA VRAM - 500 MB, else RAM - 2500 MB. Cached for the process."""
    if "budget" not in _HOST_MEM:
        ram = vram = 0
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        ram = int(line.split()[1]) // 1024
                        break
        except (OSError, ValueError, IndexError):
            pass
        import shutil as _sh
        import subprocess as _sp
        if _sh.which("nvidia-smi"):
            try:
                out = _sp.run(["nvidia-smi", "--query-gpu=memory.total",
                               "--format=csv,noheader,nounits"], capture_output=True,
                              text=True, timeout=5, stdin=_sp.DEVNULL, check=False).stdout
                vram = int("".join(c for c in out.split("\n")[0] if c.isdigit()) or 0)
            except (OSError, _sp.SubprocessError, ValueError):
                vram = 0
        _HOST_MEM["budget"] = vram - 500 if vram > 0 else ram - 2500
    return _HOST_MEM["budget"]


def _llm_unit() -> dict:
    """The local model server on THIS host, from its artexnx-llm unit: its
    directory and the model file (bare name) it loads. {} if there is none."""
    try:
        with open(LLM_UNIT) as f:
            lines = f.read().splitlines()
    except OSError:
        return {}
    out = {"dir": "", "model_file": ""}
    for line in lines:
        if line.startswith("WorkingDirectory="):
            out["dir"] = line.partition("=")[2].strip()
        elif line.startswith("ExecStart="):
            words = line.split()
            if "-m" in words[:-1]:
                out["model_file"] = os.path.basename(words[words.index("-m") + 1])
    return out


def _llm_models_dir(unit: dict | None = None) -> str:
    unit = _llm_unit() if unit is None else unit
    return os.path.join(unit.get("dir") or os.path.join(ROOT, "llm"), "models")


def _llm_installed_quant(pins: dict) -> str:
    """The Bimo size the model server runs now: the artexnx-llm unit's `-m` file
    matched against the pinned file names ("" if unknown / not Bimo)."""
    name = _llm_unit().get("model_file", "")
    return next((q for q in _LLM_QUANT_NOTES
                 if name and pins.get(f"ARTEXNX_LLM_GGUF_FILE_{q}") == name), "")


def _llm_file_state(mdir: str, name: str, mb: int) -> dict:
    """One model file in the models dir. The installer moves a download into
    place only after its SHA-256 matched, so the bare file == downloaded and
    verified; `<name>.part` is a download in progress / interrupted, and
    `<name>.part.total` its size in bytes (written by install.sh fetch_model)."""
    st = {"downloaded": False, "part_bytes": 0, "total_bytes": 0, "partial_pct": None}
    if not name or not _pinned(name) or "/" in name or name.startswith("."):
        return st
    path = os.path.join(mdir, name)
    st["downloaded"] = os.path.isfile(path)
    try:
        st["part_bytes"] = os.path.getsize(path + ".part")
    except OSError:
        return st
    total = 0
    try:
        with open(path + ".part.total") as f:
            total = int(f.read().strip() or 0)
    except (OSError, ValueError):
        pass
    st["total_bytes"] = total if total > 0 else mb * 1024 * 1024   # pins: MiB, approx.
    st["partial_pct"] = (min(100, st["part_bytes"] * 100 // st["total_bytes"])
                         if st["total_bytes"] else 0)
    return st


def _llm_options(pins: dict, quants: list, auto_quant: str, mdir: str,
                 active_file: str) -> list:
    """Every installable model + size as ONE list (the Settings select): what it
    is, whether it fits this host, and whether it is downloaded / partial / the
    one the model server runs now."""
    bname = pins.get("ARTEXNX_LLM_MODEL_NAME", "Bimo-7B-CyberAgent")
    out = []
    for q in quants:
        name = pins.get(f"ARTEXNX_LLM_GGUF_FILE_{q['id']}", "") if q["available"] else ""
        out.append({"id": f"bimo:{q['id']}", "model": "bimo", "quant": q["id"],
                    "group": bname, "name": f"{bname} {q['id']}", "note": q["note"],
                    "mb": q["mb"], "available": q["available"], "fits_ctx": q["fits_ctx"],
                    "fits": bool(q["fits_ctx"]), "recommended": q["id"] == auto_quant,
                    "file": name, "active": bool(name) and name == active_file,
                    **_llm_file_state(mdir, name, q["mb"])})
    test_ok = (_pinned(pins.get("ARTEXNX_LLM_TEST_URL", "")) and
               _pinned(pins.get("ARTEXNX_LLM_TEST_SHA256", "")))
    try:
        tmb = int(pins.get("ARTEXNX_LLM_TEST_MB") or 0)
    except ValueError:
        tmb = 0
    tname = pins.get("ARTEXNX_LLM_TEST_FILE", "") if test_ok else ""
    out.append({"id": "test", "model": "test", "quant": "", "group": "Test",
                "name": pins.get("ARTEXNX_LLM_TEST_NAME", "tiny test model"),
                "note": "TEST ONLY: exercises the whole path on small boxes",
                "mb": tmb, "available": test_ok, "fits_ctx": None, "fits": True,
                "recommended": False, "file": tname,
                "active": bool(tname) and tname == active_file,
                **_llm_file_state(mdir, tname, tmb)})
    return out


def _llm_quants(pins: dict) -> tuple[list, str]:
    """Each Bimo size: download configured?, size, the largest context that fits
    this host (0 = none). Plus the size Auto would pick here."""
    base_ok = _pinned(pins.get("ARTEXNX_LLM_GGUF_BASE_URL", ""))
    try:
        kv = int(pins.get("ARTEXNX_LLM_KV_KIB_PER_TOKEN") or 56)
    except ValueError:
        kv = 56
    budget = _llm_mem_budget_mb()

    def mb(q: str) -> int:
        try:
            return int(pins.get(f"ARTEXNX_LLM_GGUF_MB_{q}") or 0)
        except ValueError:
            return 0

    def fits(q: str, c: int) -> bool:
        return mb(q) + c * kv // 1024 + 1500 <= budget

    out = []
    for q, note in _LLM_QUANT_NOTES.items():
        ok = (base_ok and _pinned(pins.get(f"ARTEXNX_LLM_GGUF_FILE_{q}", "")) and
              _pinned(pins.get(f"ARTEXNX_LLM_GGUF_SHA256_{q}", "")))
        ctx = next((c for c in (32768, 16384, 8192) if fits(q, c)), 0) if ok else 0
        out.append({"id": q, "available": ok, "mb": mb(q), "fits_ctx": ctx, "note": note})
    avail = {x["id"] for x in out if x["available"]}
    auto = next((q for q, c in _LLM_FIT_AUTO if q in avail and fits(q, c)), "")
    return out, auto


def svc_llm_models() -> dict:
    """Which local models can be installed from the WebUI (via the root updater),
    whether each download is configured yet, the installed one, Bimo's sizes,
    every model + size as one list (`options`: downloaded / partial / active /
    fits) and the progress of a model download / switch / delete."""
    info = _llm_models_info()
    return {**info, "progress": svc_llm_progress(info)}


def _llm_models_info() -> dict:
    pins = _llm_pins()
    quants, auto_quant = _llm_quants(pins)
    bimo_ok = any(q["available"] for q in quants if q["id"] != "Q4_0")
    test_ok = (_pinned(pins.get("ARTEXNX_LLM_TEST_URL", "")) and
               _pinned(pins.get("ARTEXNX_LLM_TEST_SHA256", "")))
    llama_ok = _pinned(pins.get("ARTEXNX_LLAMACPP_TAG", ""))
    unit = _llm_unit()
    installed = ""
    try:          # the installed server's dir (the unit), else <prefix>/llm
        with open(os.path.join(_llm_models_dir(unit), ".active")) as f:
            installed = f.read().strip()
    except OSError:
        pass
    avail = updater.availability()
    return {
        "has_server": bool(unit),        # an artexnx-llm model server on THIS host
        "options": _llm_options(pins, quants, auto_quant, _llm_models_dir(unit),
                                unit.get("model_file", "")),
        "installed": installed,          # bimo | test | file | "" (none on this host)
        "installed_quant": _llm_installed_quant(pins) if installed == "bimo" else "",
        "quants": quants,                # Bimo sizes; fits_ctx 0 = too big for this host
        "auto_quant": auto_quant,        # what "auto" picks here ("" = nothing fits)
        "models": [
            {"id": "bimo", "name": pins.get("ARTEXNX_LLM_MODEL_NAME", "Bimo-7B-CyberAgent"),
             "available": bimo_ok, "note": "sized to this host's RAM/VRAM"},
            {"id": "test", "name": pins.get("ARTEXNX_LLM_TEST_NAME", "tiny test model"),
             "available": test_ok, "note": "TEST ONLY: exercises the whole path on small boxes"},
        ],
        "llama_cpp_pinned": llama_ok,
        "can_apply": bool(avail.get("can_apply")),
        "reason": "" if avail.get("can_apply") else avail.get("reason", ""),
    }


LLM_MODEL_ACTIONS = ("switch", "download", "delete")


def svc_llm_progress(info: dict | None = None) -> dict:
    """What the root updater is doing with a local model, for the progress bar.
    state: idle | queued | running. While running, `phase`: preparing (fetching
    the installer) | downloading | verifying (SHA-256) | installing (switch:
    services restart) | finishing | deleting, with bytes / total / pct while the
    `.part` file grows. idle carries `last` (the previous model job's result)."""
    info = info or _llm_models_info()
    st = updater.read_status()
    pend = updater.read_request()

    def find(model: str, quant: str) -> dict:
        if model == "bimo" and not quant:
            quant = info.get("auto_quant", "")
        oid = "test" if model == "test" else f"bimo:{quant}"
        return next((o for o in info["options"] if o["id"] == oid), {})

    if st.get("state") == "running" and st.get("llm_model"):
        action = st.get("llm_action") or "switch"
        o = find(st["llm_model"], st.get("llm_quant") or "")
        part, total = o.get("part_bytes", 0), o.get("total_bytes", 0)
        if action == "delete":
            phase = "deleting"
        elif part:
            phase = "downloading" if part < total else "verifying"
        elif o.get("downloaded"):
            phase = "finishing" if action == "download" else "installing"
        else:
            phase = "preparing"
        return {"state": "running", "action": action, "id": o.get("id", ""),
                "name": o.get("name", st["llm_model"]), "phase": phase,
                "bytes": part, "total": total,
                "pct": min(100, part * 100 // total) if part and total else None,
                "started_at": st.get("started_at") or 0}
    if pend.get("llm_model"):
        o = find(pend["llm_model"], pend.get("llm_quant") or "")
        return {"state": "queued", "action": pend.get("llm_action") or "switch",
                "id": o.get("id", ""), "name": o.get("name", pend["llm_model"])}
    last = ({k: st.get(k) for k in ("state", "message", "finished_at", "llm_action")}
            if st.get("llm_model") else {})
    return {"state": "idle", "last": last}


def svc_llm_model_request(model: str, force: bool = False, user: str = "",
                          quant: str = "", action: str = "") -> dict:
    """Switch to / download / delete a local model on THIS host. The WebUI is
    unprivileged: it asks the root updater, which maps the request to fixed,
    whitelisted installer flags.

    switch (default): re-run the installer for the installed branch with
      --reasoner local --llm-model test|bimo (and --llm-quant <size>; no size =
      the largest that fits). That restarts the services, so running/queued
      tasks block it unless force.
    download: only download + verify that model file (bimo: a size; none = the
      recommended one). Nothing restarts, so tasks keep running.
    delete: remove that downloaded (or partial) file; never the active one."""
    model = (model or "").strip().lower()
    quant = (quant or "").strip().upper()
    action = (action or "switch").strip().lower()
    if quant == "AUTO":
        quant = ""
    if action not in LLM_MODEL_ACTIONS:
        raise ServiceError("Choose switch, download or delete.")
    info = _llm_models_info()
    m = next((x for x in info["models"] if x["id"] == model), None)
    if not m:
        raise ServiceError("Choose bimo or test.")
    if quant and model != "bimo":
        raise ServiceError("The model size applies to Bimo only.")
    if action != "switch" and model == "bimo" and not quant:
        if action == "delete":
            raise ServiceError("Choose which Bimo size to delete.")
        quant = info["auto_quant"]
        if not quant:
            raise ServiceError("Choose a Bimo size to download.")
    q = next((x for x in info["quants"] if x["id"] == quant), None)
    if quant and not q:
        raise ServiceError("Choose a size: auto, " +
                           ", ".join(x["id"] for x in info["quants"]) + ".")
    if not m["available"]:
        raise ServiceError(f"The {m['name']} download is not configured yet "
                           "(scripts/llm-pins.conf).", 409)
    if q and not q["available"]:
        raise ServiceError(f"The {m['name']} {quant} download is not configured yet "
                           "(scripts/llm-pins.conf).", 409)
    opt = next((o for o in info["options"]
                if o["id"] == ("test" if model == "test" else f"bimo:{quant}")), None)
    if action != "switch":
        if not info["has_server"]:
            raise ServiceError("There is no local model server on this host yet; "
                               "use Switch to install one.", 409)
        if action == "download" and opt and opt["downloaded"]:
            raise ServiceError(f"{opt['name']} is already downloaded.", 409)
        if action == "delete" and opt:
            if opt["active"]:
                raise ServiceError(f"{opt['name']} is the model the server runs now; "
                                   "switch to another model first.", 409)
            if not opt["downloaded"] and opt["partial_pct"] is None:
                raise ServiceError(f"{opt['name']} is not downloaded.", 409)
    if not info["can_apply"]:
        raise ServiceError(f"The updater is not available here: {info['reason']}", 503)
    if updater.read_status().get("state") == "running":
        raise ServiceError("An update is already running.", 409)
    if action != "switch" and updater.read_request():
        raise ServiceError("Another update request is pending; wait for it, or cancel it "
                           "under Software updates.", 409)
    if action == "switch" and _active_runs() and not force:
        raise ServiceError(
            f"{len(_active_runs())} task(s) are running or queued; installing a model "
            "restarts the services and interrupts them. Confirm interrupting them.", 409)
    try:
        req = updater.write_request(updater.installed_ref(), int(_time.time()),
                                    user or _display_user(), RUNNING_VERSION,
                                    llm_model=model, llm_quant=quant,
                                    llm_action="" if action == "switch" else action)
    except (updater.UpdateError, OSError) as e:
        LOG.error("local model request failed — %s", logkit.kv(
            model=model, quant=quant or "auto", action=action, error=str(e),
            hint="re-run install.sh to (re)install the updater"), exc_info=True)
        raise ServiceError(f"Could not request the model {action}: {e}", 503)
    LOG.warning("local model %s requested — %s", action, logkit.kv(
        model=model, quant=quant or "auto", user=req["requested_by"], forced=bool(force)))
    return {**req, "model": model, "quant": quant, "action": action}


def svc_set_log_level(level: str) -> None:
    level = (level or "").strip()
    if level not in logkit.VALID_LEVELS:
        raise ServiceError("Invalid log level.")
    uisettings.save_settings(CFG, {"log_level": level})
    logkit.set_level(level)
    LOG.info("log level changed — %s", logkit.kv(level=level))


def svc_set_log_retention(days) -> int:
    try:
        days = max(1, min(3650, int(days)))
    except (TypeError, ValueError):
        raise ServiceError("Retention must be a number of days.")
    uisettings.save_settings(CFG, {"log_retention_days": days})
    _apply_retention(days)
    return days


def svc_rotate_logs() -> str:
    s = uisettings.load_settings(CFG)
    try:
        ts = logkit.force_rotate(CFG, retention_days=s["log_retention_days"],
                                 run_user=os.environ.get("ARTEXNX_RUN_USER", ""))
    except Exception as e:
        LOG.error("forced rotation failed — %s", logkit.kv(
            error=str(e), hint="check logrotate is installed and logs/ is writable"),
            exc_info=True)
        raise ServiceError(f"Rotation failed: {e}", 500)
    uisettings.save_settings(CFG, {"log_last_rotation": ts})
    return ts


# ---- Software updates (Settings → Updates) ----------------------------------
# The WebUI only writes a request file; the root-owned artexnx-update.service
# applies it (see harness/updater.py for the full design).
RUNNING_VERSION = get_version()   # what THIS process loaded; VERSION on disk may be newer
_UPDATE_MAX_AHEAD = 366 * 86400


def _active_runs() -> list[str]:
    return [t for t, st in RUN_STATE.items() if st in ("running", "queued")]


def svc_update_check(force: bool = False, scheduled: bool = False) -> dict:
    """Branches of the update repo with their VERSION, each compared with the
    running version. Cached ~5 min unless force. CHECK only: nothing is applied.
    Every real check (manual or scheduled) is recorded so the schedule counts it."""
    before = (updater.cached() or {}).get("checked_at")
    data = _decorate_check(updater.check(force=force), log_errors=True)
    if data.get("checked_at") != before:
        newer = [{"name": b["name"], "version": b["version"]} for b in
                 updater.newer_branches(data, RUNNING_VERSION, updater.installed_ref())]
        uisettings.save_settings(CFG, {"update_check_last": int(data["checked_at"]),
                                       "update_check_result": {
                                           "checked_at": int(data["checked_at"]),
                                           "error": data.get("error", ""),
                                           "newer": newer}})
        if scheduled and newer and not data.get("error"):
            LOG.warning("update available — %s", logkit.kv(
                running=RUNNING_VERSION,
                newer=",".join(f"{b['name']}={b['version']}" for b in newer),
                note="scheduled check only; apply it under Settings → Software updates"))
    return data


def svc_update_schedule() -> dict:
    """The automatic-check schedule, when it last ran and when it runs next."""
    s = uisettings.load_settings(CFG)
    sched, at, day, last = (s["update_check_schedule"], s["update_check_time"],
                            s["update_check_day"], s["update_check_last"])
    nxt = updater.next_check_at(sched, at, day, last, _time.time())
    return {"schedule": sched, "time": at, "day": day,
            "last_check": last or None, "next_check": int(nxt) if nxt else None}


def svc_set_update_schedule(schedule, at_time=None, day=None) -> dict:
    """schedule: off | hourly | daily | weekly; at_time HH:MM (server local time,
    daily/weekly); day mon..sun (weekly). Checks only; updates are never applied
    automatically."""
    sched = str(schedule or "").strip().lower()
    if sched not in uisettings.UPDATE_CHECK_SCHEDULES:
        raise ServiceError("schedule must be off, hourly, daily or weekly")
    upd = {"update_check_schedule": sched}
    if at_time not in (None, ""):
        at_time = str(at_time).strip()
        if not updater.TIME_RE.match(at_time):
            raise ServiceError("time must be HH:MM (24-hour, server local time)")
        hh, mm = at_time.split(":")
        upd["update_check_time"] = f"{int(hh):02d}:{mm}"
    if day not in (None, ""):
        day = str(day).strip().lower()[:3]
        if day not in uisettings.UPDATE_CHECK_DAYS:
            raise ServiceError("day must be one of: " + ", ".join(uisettings.UPDATE_CHECK_DAYS))
        upd["update_check_day"] = day
    uisettings.save_settings(CFG, upd)
    LOG.info("update check schedule changed — %s", logkit.kv(user=_display_user(), **upd))
    return svc_update_schedule()


def _update_available() -> list[dict]:
    """Newer versions found by the last check (memory, else the saved result),
    re-compared with the running version so an applied update clears it."""
    data = updater.cached()
    if data is None:
        saved = uisettings.load_settings(CFG).get("update_check_result") or {}
        data = {"branches": saved.get("newer") or []}
    return updater.newer_branches(data, RUNNING_VERSION, updater.installed_ref())


_update_check_started = False


def _update_check_loop():
    """Runs scheduled update CHECKS (never applies anything). Wakes every minute."""
    while not _SHUTTING_DOWN.wait(60):
        try:
            s = uisettings.load_settings(CFG)
            if updater.check_due(s["update_check_schedule"], s["update_check_time"],
                                 s["update_check_day"], s["update_check_last"], _time.time()):
                svc_update_check(force=True, scheduled=True)
        except Exception as e:
            LOG.warning("scheduled update check failed — %s", logkit.kv(
                error=str(e), hint="the scheduler keeps running; check settings file "
                                   "permissions and outbound HTTPS to GitHub"), exc_info=True)


def _ensure_update_checker():
    global _update_check_started
    if not _update_check_started:
        _update_check_started = True
        threading.Thread(target=_update_check_loop, daemon=True,
                         name="update-check").start()


def _decorate_check(data: dict, log_errors: bool = False) -> dict:
    if data.get("error") and log_errors:
        LOG.error("update check failed — %s", logkit.kv(
            repo=data.get("repo"), error=data["error"],
            hint="the WebUI host needs outbound HTTPS to api.github.com and "
                 "raw.githubusercontent.com; a 403 is the GitHub API rate limit"))
    out = dict(data)
    out["branches"] = []
    for b in data.get("branches", []):
        cmp = updater.compare_versions(b["version"], RUNNING_VERSION) if b["version"] else None
        out["branches"].append({**b, "compare": {1: "newer", 0: "same", -1: "older"}.get(
            cmp, "unknown")})
    return out


def svc_update_state() -> dict:
    """Everything the Updates card shows, minus the (network) branch check."""
    conf = updater.load_conf()
    disk = get_version()
    cached = updater.cached()
    return {
        "running_version": RUNNING_VERSION, "installed_version": disk,
        "restart_pending": disk != RUNNING_VERSION,
        "repo": updater.repo(conf), "installed_ref": updater.installed_ref(conf),
        "mode": conf.get("MODE", ""),
        **updater.availability(conf),
        "pending": updater.read_request(conf), "status": updater.read_status(conf),
        "active_runs": len(_active_runs()),
        "last_check": _decorate_check(cached) if cached else None,
        "check_schedule": svc_update_schedule(),
        "update_available": _update_available(),
    }


def _parse_run_at(run_at) -> int:
    """None/''/'now' -> now; int epoch; or ISO-8601 (naive = server local time)."""
    from datetime import datetime
    now = int(_time.time())
    if run_at in (None, "", "now", 0):
        return now
    if isinstance(run_at, (int, float)) and not isinstance(run_at, bool):
        ts = int(run_at)
    else:
        try:
            ts = int(datetime.fromisoformat(str(run_at).strip()).timestamp())
        except ValueError:
            raise ServiceError("run_at must be 'now', a Unix time, or an ISO-8601 date/time.")
    if ts < now - 120:
        raise ServiceError("The scheduled time is in the past.")
    if ts > now + _UPDATE_MAX_AHEAD:
        raise ServiceError("The scheduled time is more than a year ahead.")
    return max(ts, now)


def svc_update_apply(ref: str, run_at=None, force: bool = False, user: str = "") -> dict:
    """Queue an update to branch `ref`, now or at `run_at`. Running/queued tasks
    block an immediate update unless force (the restart would interrupt them)."""
    ref = (ref or "").strip()
    if not updater.valid_ref(ref):
        raise ServiceError("Choose a valid branch.")
    st = updater.read_status()
    if st.get("state") == "running":
        raise ServiceError("An update is already running.", 409)
    known = [b["name"] for b in (updater.cached() or {}).get("branches", [])]
    if known and ref not in known:
        raise ServiceError(f"Branch '{ref}' is not in the repository's branch list. "
                           "Check for updates again.", 404)
    ts = _parse_run_at(run_at)
    immediate = ts <= _time.time() + 30
    if immediate and _active_runs() and not force:
        raise ServiceError(
            f"{len(_active_runs())} task(s) are running or queued; updating restarts the "
            "WebUI and interrupts them. Schedule the update for later, or confirm "
            "interrupting them.", 409)
    try:
        req = updater.write_request(ref, ts, user or _display_user(), RUNNING_VERSION)
    except (updater.UpdateError, OSError) as e:
        LOG.error("update request failed — %s", logkit.kv(
            ref=ref, error=str(e), hint="re-run install.sh to (re)install the updater "
                                        "units and the request directory"), exc_info=True)
        raise ServiceError(f"Could not request the update: {e}", 503)
    LOG.warning("update %s — %s", "requested" if immediate else "scheduled", logkit.kv(
        ref=ref, run_at=_time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(ts)),
        from_version=RUNNING_VERSION, user=req["requested_by"], forced=bool(force)))
    return {**req, "immediate": immediate}


def svc_update_cancel() -> bool:
    """Cancel a pending (scheduled or not-yet-started) update."""
    try:
        removed = updater.cancel_request()
    except OSError as e:
        raise ServiceError(f"Could not cancel: {e}", 500)
    if removed:
        LOG.warning("scheduled update cancelled — %s", logkit.kv(user=_display_user()))
    return removed


# ---- whole-instance backup / restore (logic: harness/backup.py) -------------
def svc_backup_list() -> list[dict]:
    return backup.list_backups(CFG)


def svc_backup_create(include_logs: bool = False, label: str = "",
                      include_captures: bool = False) -> dict:
    try:
        info = backup.create_backup(CFG, include_logs=include_logs, label=label,
                                    include_captures=include_captures)
    except backup.BackupError as e:
        LOG.error("instance backup failed — %s", logkit.kv(
            error=str(e), hint="check free disk space and permissions on the backups "
                               f"dir ({backup.backups_dir(CFG)})"), exc_info=True)
        raise ServiceError(str(e), 500)
    LOG.info("instance backup created — %s", logkit.kv(
        name=info["name"], bytes=info["bytes"], user=_display_user()))
    return info


def svc_backup_path(name: str) -> str:
    try:
        return backup.backup_path(CFG, name)
    except backup.BackupError as e:
        raise ServiceError(str(e), 404)


def svc_backup_delete(name: str) -> None:
    svc_backup_path(name)
    backup.delete_backup(CFG, name)
    LOG.warning("instance backup deleted — %s", logkit.kv(name=name, user=_display_user()))


def svc_backup_upload(file_storage) -> dict:
    if not file_storage or not file_storage.filename:
        raise ServiceError("No file selected.")
    try:
        info = backup.store_upload(CFG, file_storage.save, file_storage.filename)
    except backup.BackupError as e:
        raise ServiceError(str(e))
    LOG.info("instance backup uploaded — %s", logkit.kv(name=info["name"], user=_display_user()))
    return info


def svc_backup_restore(name: str, confirm: bool, restore_connection: bool = False) -> dict:
    """Replace ALL instance data with a stored backup (pre-restore backup first)."""
    if not confirm:
        raise ServiceError("Tick the confirmation box: restore replaces ALL current data.")
    path = svc_backup_path(name)
    with _QLOCK:
        busy = [t for t, st in RUN_STATE.items() if st in ("queued", "running")]
        if busy:
            raise ServiceError(f"{len(busy)} task(s) are queued or running. Wait for them "
                               "to finish (or remove them from the queue) before restoring.", 409)
        try:
            rep = backup.restore_backup(CFG, path, restore_connection=restore_connection)
        except backup.BackupError as e:
            raise ServiceError(str(e), 409)
        except Exception as e:
            LOG.error("instance restore failed — %s", logkit.kv(
                backup=name, error=str(e),
                hint="the pre-restore safety backup in the backups dir holds the previous "
                     "state; restore it with scripts/artexnx-backup.py restore NAME --yes"),
                exc_info=True)
            raise ServiceError(f"Restore failed: {e}", 500)
    LOG.warning("instance restored from backup — %s", logkit.kv(
        backup=name, from_version=rep.get("from_version"),
        safety_backup=rep.get("safety_backup"), user=_display_user()))
    return rep


def _task_state(t: dict) -> str:
    """Status to show: the live queue state while a run is queued/running,
    otherwise the DB status (the source of truth, survives restarts)."""
    live = RUN_STATE.get(t["id"])
    return live if live in ("running", "queued") else t["status"]


import datetime as _dt  # noqa: E402

_TERMINAL_STATES = ("done", "capped", "failed", "stopped", "interrupted")
_TERMINAL_LABEL = {"done": "Completed", "capped": "Capped", "failed": "Failed",
                   "stopped": "Stopped", "interrupted": "Interrupted"}


def _finished_info(t: dict, state: str) -> tuple[bool, str]:
    """For a finished task, (True, 'Completed 2026-11-28 15:42'); else (False, '').
    The completion time is the task's last-updated timestamp (set when it finished)."""
    base = str(state).split(":", 1)[0]
    if base not in _TERMINAL_STATES:
        return False, ""
    when = t.get("updated_at") or 0
    ts = _dt.datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M") if when else "?"
    return True, f"{_TERMINAL_LABEL[base]} {ts}"


def _task_sort_key(t: dict):
    """Order tasks: running first, then queued (queue order), then everything
    else (completed/failed/…) most-recently-finished first."""
    state = _task_state(t)
    base = str(state).split(":", 1)[0]
    if base == "running":
        return (0, 0, 0)
    pos = _queue_position(t["id"])
    if pos > 0:
        return (1, pos, 0)
    return (2, 0, -(t.get("updated_at") or 0))


def _retest_entry_info(db, entry: str) -> dict | None:
    """Title + link for a "retest:<id>" queue entry."""
    r = db.get_retest(entry[len(RETEST_PREFIX):])
    f = db.get_finding(r["finding_id"]) if r else None
    if not f:
        return None
    return {"title": f"Retest: {f['title']}", "href": f"/finding/{f['id']}",
            "kind": "retest", "finding_id": f["id"]}


def _queue_items(db) -> list[dict]:
    """Running + queued tasks and retests, in run order, for the drag-and-drop
    queue card. `href` links each entry (a task page, or the finding)."""
    tasks = {t["id"]: t for t in db.list_tasks()}

    def info(e):
        if _is_retest(e):
            return _retest_entry_info(db, e)
        if e in tasks:
            return {"title": tasks[e]["title"], "href": f"/task/{e}", "kind": "task"}
        return None
    items = []
    for tid, s in list(RUN_STATE.items()):
        if s == "running" and (i := info(tid)):
            items.append({"id": tid, **i, "state": "running"})
    with _QLOCK:
        queued = list(_QUEUED)
    for n, tid in enumerate(queued, 1):
        if i := info(tid):
            items.append({"id": tid, **i, "state": "queued", "pos": n})
    return items


_STATUS_LABEL = {
    "created": "created", "queued": "● queued", "running": "● running",
    "wrapup": "wrapping up", "done": "✓ completed", "capped": "◼ capped",
    "interrupted": "⚠ interrupted",
}


def status_badge(state: str) -> str:
    """Colored status pill for a task state (handles 'failed: ...' too)."""
    base = "failed" if str(state).startswith("failed") else str(state)
    cls = {"done": "st-done", "failed": "st-failed", "running": "st-running",
           "queued": "st-queued", "wrapup": "st-wrapup", "capped": "st-capped",
           "interrupted": "st-interrupted"}.get(base, "st")
    label = _STATUS_LABEL.get(base, "✕ error" if base == "failed" else base)
    return f"<span class='st {cls}'>{label}</span>"


# ---- Task health / stall detection ------------------------------------------
import time as _time  # noqa: E402

STALL_SECONDS = int(os.environ.get("ARTEXNX_STALL_SECONDS", "300"))  # no progress -> suspect
_watch_started = False
_stall_warned: set[str] = set()


def _task_health(t: dict) -> dict:
    """Live state + activity age + whether it looks stalled."""
    state = _task_state(t)
    age = max(0, int(_time.time() - (t.get("updated_at") or 0)))
    stalled = state == "running" and age > STALL_SECONDS
    return {"state": state, "last_activity_age": age, "stalled": stalled}


RETEST_RESTART_NOTE = "the service was stopped (restart / upgrade)"


def _reconcile_retests() -> None:
    """Startup: retests a CLEAN stop marked (RETEST_RESTART_NOTE) are re-queued
    when auto-resume is on; rows still queued/running were cut off by an
    UNCLEAN stop and become interrupted (never auto-retried), like tasks."""
    try:
        db = g()
        for r in db.retests_with_status(("queued", "running")):
            if RUN_STATE.get(RETEST_PREFIX + r["id"]) in ("queued", "running"):
                continue
            db.set_retest_status(r["id"], "interrupted",
                                 "the service stopped uncleanly (crash / kill)")
            LOG.warning("recovered orphaned retest — %s", logkit.kv(
                retest=r["id"][:8], finding=r["finding_id"][:8],
                note="marked interrupted; retest again from the finding"))
        auto = _auto_resume_enabled()
        resumed = []
        for r in db.retests_with_status(("interrupted",)):
            if r.get("error") != RETEST_RESTART_NOTE:
                continue
            if not auto:
                db.set_retest_status(r["id"], "interrupted",
                                     RETEST_RESTART_NOTE + "; auto-resume is off")
                continue
            if db.active_retest(r["finding_id"]):
                continue
            db.set_retest_status(r["id"], "queued")
            enqueue_retest(r["id"])
            resumed.append(r["id"][:8])
        if resumed:
            LOG.warning("resumed retests after restart — %s", logkit.kv(
                retests=",".join(resumed)))
    except Exception as e:
        LOG.error("retest reconcile failed — %s", logkit.kv(
            error=str(e), hint="check DB access/permissions"), exc_info=True)


def _reconcile_orphans():
    """On startup, any task the DB still thinks is running/wrapup but which this
    process is not running was cut off by an UNCLEAN stop (crash, kill, OOM). A
    clean stop marks its tasks itself (_mark_active_for_resume). Mark it
    'capped' if it had used its budget, else 'interrupted' so it can be
    restarted and continued."""
    try:
        db = g()
        for t in db.tasks_by_status(["running", "wrapup"]):
            if RUN_STATE.get(t["id"]) in ("running", "queued"):
                continue
            new = "capped" if Graph.budget_spent(t) else "interrupted"
            db.set_task_status(t["id"], new)
            LOG.warning("recovered orphaned task — %s", logkit.kv(
                task=t["id"][:8], title=t["title"], status=new,
                note=f"was '{t['status']}' in DB but not active (the service stopped "
                     f"uncleanly: crash/kill); marked {new} — restart to continue "
                     f"where it left off"))
    except Exception as e:
        LOG.error("orphan reconcile failed — %s", logkit.kv(
            error=str(e), hint="check DB access/permissions"), exc_info=True)


# ---- Clean shutdown + resume after restart ----------------------------------
# On SIGTERM/SIGINT (systemd stop/restart, an upgrade, Ctrl-C) the running task is
# marked 'interrupted' and it + the queue are recorded in the DB (resume_pending,
# resume_rank: 0 = was running, 1..n = queue order). On the next start, if
# auto-resume is on, they are re-queued in that order. Only tasks a CLEAN stop
# recorded are resumed: a crash is never auto-retried (it could be the task's fault).

def _auto_resume_enabled() -> bool:
    env = os.environ.get("ARTEXNX_AUTO_RESUME", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return bool(uisettings.load_settings(CFG).get("auto_resume_tasks", True))


def _mark_active_for_resume() -> list[str]:
    """Record the running task (rank 0) and the queue (rank 1..n) for resume and
    mark the running one interrupted. Returns the recorded task ids."""
    with _QLOCK:
        running_all = [t for t, st in RUN_STATE.items() if st == "running"]
        queued_all = [t for t in _QUEUED if t not in running_all]
    db = g()
    # retests: marked interrupted with the restart marker; resumed on start
    for e in running_all + queued_all:
        if _is_retest(e):
            db.set_retest_status(e[len(RETEST_PREFIX):], "interrupted", RETEST_RESTART_NOTE)
    running, queued = _task_entries(running_all), _task_entries(queued_all)
    order = [(t, 0) for t in running] + [(t, i) for i, t in enumerate(queued, 1)]
    for tid, rank in order:
        if rank == 0:
            db.set_task_status(tid, "interrupted")
        db.mark_for_resume(tid, rank)
    if order:
        LOG.warning("service stopping; tasks recorded for resume — %s", logkit.kv(
            running=",".join(t[:8] for t in running) or "-",
            queued=",".join(t[:8] for t in queued) or "-",
            auto_resume=_auto_resume_enabled()))
    return [t for t, _ in order]


def _on_shutdown_signal(signum, _frame):
    if _SHUTTING_DOWN.is_set():
        return
    _SHUTTING_DOWN.set()
    try:
        _mark_active_for_resume()
    except Exception as e:
        LOG.error("could not record tasks on shutdown — %s", logkit.kv(
            signal=signum, error=str(e),
            hint="running tasks will be recovered as 'interrupted' on next start "
                 "but not auto-resumed; check DB access/permissions"), exc_info=True)
    raise SystemExit(0)


def _resume_after_restart() -> list[str]:
    """Re-queue tasks a clean stop recorded (if auto-resume is on). Returns the
    re-queued task ids. Markers are always cleared so nothing resumes twice."""
    try:
        db = g()
        pending = db.pending_resumes()
        if not pending:
            return []
        auto = _auto_resume_enabled()
        resumed, skipped = [], []
        for t in pending:
            tid = t["id"]
            db.clear_resume(tid)
            if t["resume_rank"] == 0:
                # Was running at the stop. If it reached a final state in the
                # instant before the stop, leave it. A 'failed' here is the stop
                # killing its LLM/tool subprocess, not a real failure.
                if t["status"] in ("done", "capped"):
                    continue
                if t["status"] != "interrupted":
                    db.set_task_status(tid, "interrupted")
            if not auto:
                skipped.append(tid)
                continue
            db.reset_claimed_intents(tid)
            enqueue_task(tid)
            resumed.append(tid)
        if resumed:
            _ensure_worker()
            LOG.warning("resumed tasks after restart — %s", logkit.kv(
                tasks=",".join(t[:8] for t in resumed),
                note="re-queued in their previous order (auto-resume is on)"))
        if skipped:
            LOG.warning("tasks not resumed after restart — %s", logkit.kv(
                tasks=",".join(t[:8] for t in skipped),
                hint="auto-resume is off (Settings or ARTEXNX_AUTO_RESUME); "
                     "use Restart / continue on each task"))
        return resumed
    except Exception as e:
        LOG.error("resume after restart failed — %s", logkit.kv(
            error=str(e), hint="check DB access/permissions; restart tasks manually"),
            exc_info=True)
        return []


def _watchdog_loop():
    while True:
        _time.sleep(60)
        try:
            db = g()
            for t in db.list_tasks():
                if RUN_STATE.get(t["id"]) == "running":
                    age = int(_time.time() - (t.get("updated_at") or 0))
                    if age > STALL_SECONDS and t["id"] not in _stall_warned:
                        _stall_warned.add(t["id"])
                        LOG.warning("task may be stalled — %s", logkit.kv(
                            task=t["id"][:8], title=t["title"], idle_seconds=age,
                            hint="no progress recently; a slow tool/LLM call or a hang. "
                                 "You can restart it to continue where it left off."))
                else:
                    _stall_warned.discard(t["id"])
        except Exception as e:
            # Never let the watchdog thread die, but don't hide why a check failed.
            LOG.warning("stall check failed — %s", logkit.kv(
                error=str(e), hint="watchdog keeps running; check DB access/permissions"),
                exc_info=True)


def _ensure_watchdog():
    global _watch_started
    if not _watch_started:
        _watch_started = True
        _reconcile_orphans()
        _resume_after_restart()
        _reconcile_retests()
        threading.Thread(target=_watchdog_loop, daemon=True).start()
        _ensure_update_checker()


# ---- Tooltip help (summaries; full detail on /help) -------------------------
TIP = {
    "reasoner": ("Claude = the claude CLI on your subscription (prompts, including "
                 "tool output from targets, go to Anthropic). Local = a model behind "
                 "llama.cpp llama-server at llm_url (data stays on your network). "
                 "Mix per role, e.g. Claude as planner with local workers."),
    "approve_tool_calls": ("When on, a task stops before each tool call and waits on its "
                           "task page for you to Approve or Deny it (a header badge shows "
                           "pending calls). Denied or timed-out calls are reported back "
                           "to the model as not run. Scope checks still apply first: "
                           "an out-of-scope call is refused without asking you."),
    "retest_turns": ("A retest first replays the finding's own command (free: if the "
                     "evidence shows up again it's still reproducible). Otherwise the "
                     "model retester gets up to this many turns, one tool call each, "
                     "before the retest is recorded as inconclusive."),
    "capture": ("The tool agent runs each command in its own network namespace "
                "(pasta) and records its traffic: a pcap, the TLS session keys and a "
                "copy with the keys built in, saved in the task's scans/ folder. Whole "
                "packets are kept up to the cap; the true size is always recorded. "
                "The agent may clamp the cap lower (ARTEXNX_PCAP_MAX_MB)."),
    "repeat_window": ("Within one task, a tool call the model repeats with exactly the "
                      "same tool and arguments inside this window is not run again: the "
                      "model gets the earlier output instead. The planner likewise can't "
                      "re-dispatch the same intent. Anything older than the window, a new "
                      "task, playbook rules and retests always run, so re-scans still "
                      "work. 0 = off."),
    "llm_model": ("Every local model and size in one list. Download only fetches "
                  "and verifies the file (nothing restarts, running tasks keep going). "
                  "Switch makes it the model the server runs: through the updater it "
                  "re-runs the installer for the installed branch, downloads the model "
                  "if needed, sets the reasoner to local and restarts the services. "
                  "Delete removes a downloaded model that is not in use. Smaller sizes "
                  "run faster, mostly on CPU, and use less memory, at some cost in "
                  "accuracy; ★ marks the largest that fits this host. A size marked "
                  "'may not fit' can still be used, but expect it to be very slow or "
                  "to swap. The test model is only for checking that everything works "
                  "on small boxes."),
    "llm_unavailable": ("If the local model server is down or busy: Pause keeps the "
                        "task resumable and sends nothing elsewhere. Fall back retries "
                        "that call on Claude and logs it, so its prompt leaves your "
                        "network."),
    "turns": ("A 'turn' is one reasoning step — a planner decision or a worker "
              "tool-and-think cycle. 'Budget turns' caps the total for the whole "
              "task so it can't run forever. Default 40 covers a few "
              "recon→test cycles; raise it for deeper engagements."),
    "budget_turns": ("Max reasoning steps (planner + workers) for this task. "
                     "The run wraps up when it's reached. Default 40."),
    "goal": ("What the task should achieve or prove, in plain language. The "
             "planner decomposes this into intents."),
    "scope": ("Rules that bound what may be tested. A host must match an INCLUDE "
              "and no EXCLUDE. No includes = nothing is tested."),
    "scope_import": ("Bulk-add scope rules from a text file — one entry per line "
                     "(domains, *.wildcards, CIDRs, IPs, or URLs), or comma/space "
                     "separated. '#' lines are comments. Prefix a line or token with "
                     "+ / include or - / exclude to override the default kind. "
                     "Duplicates are skipped."),
    "assets": ("Known starting points (domains, IPs, services, endpoints) the "
               "planner explores from. Workers add more as they discover them."),
    "intents": ("A concrete testing direction the planner dispatched. A worker "
                "claims one, runs real tools, and writes results back."),
    "facts": ("Durable observations workers recorded during the run "
              "(e.g. an open port, a discovered endpoint)."),
    "findings": ("Potential security issues. Severity = impact; status = "
                 "open/verified/fixed/false_positive; evidence = the captured proof."),
    "status": ("created → queued → running → done. 'queued' means another run is "
               "in progress; this one starts when it finishes."),
    "queue": ("Tasks run one at a time. The running task is on top; queued tasks "
              "run top-to-bottom. Drag a queued task (or tap ▲/▼ on a touch screen) to move it earlier or later."),
    "auth": ("WebUI login. Stored as a salted hash in a credentials file; "
             "changing it here takes effect immediately (no restart)."),
    "updates": ("Checks the GitHub repo this install came from for every branch and the "
                "version on each. Applying an update downloads that branch and runs its "
                "installer as root (via the artexnx-update systemd units), keeping your "
                "config, data and login, then restarts the services."),
    "update_check_schedule": ("Check GitHub for a newer version on a schedule (server local "
                              "time). It only CHECKS: a newer version shows a badge in the "
                              "header and here, and is never installed until you apply it. "
                              "Off = check only when you click Check for updates. A slot "
                              "missed while the WebUI was down is checked once on the next "
                              "start-up minute."),
    "update_branch": ("Any branch of the repo: main = production, dev = in-progress work; "
                      "other branches (e.g. alpha/beta) appear here automatically. "
                      "Switching to an older version is allowed."),
    "update_when": ("Apply now, or pick a date/time (your browser's time zone). A scheduled "
                    "update starts within a minute of that time. Running and queued tasks are "
                    "interrupted; with 'Resume tasks after a restart' on (Settings) "
                    "they are re-queued automatically once the service is back."),
    "backup": ("A whole-instance backup is one .tar.gz with everything needed to bring "
               "this ARTEX-NX back on this or another host. Restore REPLACES all current "
               "data and is refused while tasks are running or queued."),
    "auto_resume": ("When the service stops cleanly (an upgrade, a systemd restart, "
                    "Ctrl-C), the running task and the queue are remembered. With this "
                    "on, they are re-queued in the same order when the service starts "
                    "again and continue where they left off. A crash is never "
                    "auto-resumed. The ARTEXNX_AUTO_RESUME=0/1 environment variable "
                    "overrides this."),
    "auth_user": "The username required to sign in to this WebUI.",
    "auth_pass": "The new password. Stored hashed; the plaintext is never saved.",
    "report": ("Generate a shareable report of this task's findings from an "
               "editable template (technical / executive / bug-bounty)."),
    "log_level": ("none = log nothing; error = errors and warnings only; "
                  "debug = everything (planner/worker/tool activity). Takes effect "
                  "immediately. Use debug when diagnosing a problem."),
    "log_retention": ("How many daily rotated log files to keep. logrotate "
                      "compresses and rotates daily; older files past this count "
                      "are deleted. Default 14 days."),
    "logs": ("Local application log. Errors include context and a hint so a "
             "problem and its fix are easy to spot. Download any file for sharing."),
    # ----- Playbooks engine -----
    "pb_mode": ("How much authority playbook rules have over a run. "
                "off = rules disabled, pure LLM. "
                "suggest = rules only observe and propose (shadow mode); the LLM "
                "still drives everything, so you see what you'd save without "
                "changing the run. "
                "assist = a matched rule runs the tool deterministically with NO "
                "model turn (this is where tokens actually drop); the LLM handles "
                "only what no rule covers. "
                "auto = assist plus candidates self-promote within your thresholds. "
                "Default: assist."),
    "pb_packs": ("Packs are shareable files of rules in the playbooks/ folder "
                 "(TOML or JSON). Leave all enabled to also pick up future packs; "
                 "uncheck one to disable it for matched engagements."),
    "pb_candidate": ("A recurring decision the LLM made that no rule covered yet. "
                     "Promote it to turn it into a deterministic rule (added to the "
                     "editable 'learned' pack), or dismiss it. Each shows how many "
                     "tokens it would save."),
    "pb_tokens_saved": ("Estimated model tokens NOT spent because a rule handled the "
                        "decision locally instead of the LLM — the whole point of the "
                        "engine. 'Would save' is the projected saving from decisions a "
                        "rule matched while in suggest/shadow mode."),
    "pb_recurrence": ("Auto-promote (auto mode only): minimum number of times a "
                      "candidate must have been seen before it can self-promote."),
    "pb_targets": ("Auto-promote (auto mode only): minimum number of DISTINCT "
                   "engagements a candidate must appear across before it can "
                   "self-promote."),
    "pb_scope_blocks": ("Auto-promote (auto mode only): the most scope-denied runs a "
                        "candidate may have before it is disqualified (default 0 = "
                        "never denied)."),
    "pb_allowlisted": ("Auto-promote (auto mode only): only self-promote candidates "
                       "that use catalogued tools. Turning it off doesn't let unknown "
                       "tools run — the tool agent still rejects any non-allowlisted "
                       "binary at exec time — it only stops pre-filtering noisy "
                       "candidates."),
    "pb_exec_budget": ("Per-task cap on how many tools rules may run deterministically, "
                       "so a chain can't run away."),
    "pb_chain_depth": ("Per-intent cap on chained rule runs before the model gets a "
                       "turn to interpret results. Also bounds how deep a chain goes."),
    "bounty": ("Import bug-bounty program scopes as targets. Each importer is a "
               "plug-in module (built-in or scripts/bounty_importers/custom/*.py); its "
               "settings form is generated from its own options."),
    "bounty_guess": ("Also import in-scope items whose type is unknown/'other' when "
                     "they parse as a host/URL/IP. Review the result!"),
    "bounty_bare": ("Keep exact in-scope hosts bare. NB: a bare host rule also "
                    "matches every subdomain, so this widens scope."),
    "bounty_open": ("Only programs accepting submissions (unknown status is dropped)."),
    "pb_automation": ("Per-engagement automation. Inherits the global defaults "
                      "(Playbooks page) unless you override them here."),
}

HELP_BODY = f"""
<div class="card"><h2>Help &amp; glossary</h2>
<p class="muted">ARTEX-NX runs autonomous, scope-bound security tests. A
<b>planner</b> breaks your goal into <b>intents</b>; <b>workers</b> run real tools
on the tools host and record <b>facts</b> and <b>findings</b>; a <b>retester</b>
re-checks findings. Everything stays within the <b>scope</b> you define and inside
a <b>turn budget</b>.</p>
</div>

<div class="card"><h2>Concepts</h2>
<table>
<tr><th>Term</th><th>What it means</th></tr>
<tr><td><b>Target / engagement</b></td><td>A company you're testing, with its scope and seed assets.</td></tr>
<tr><td><b>Scope</b></td><td>{TIP['scope']}</td></tr>
<tr><td><b>Seed assets</b></td><td>{TIP['assets']}</td></tr>
<tr><td><b>Task</b></td><td>A goal against a target, with a turn budget. Running it starts the engine.</td></tr>
<tr><td><b>Goal</b></td><td>{TIP['goal']}</td></tr>
<tr><td><b>Intent</b></td><td>{TIP['intents']}</td></tr>
<tr><td><b>Fact</b></td><td>{TIP['facts']}</td></tr>
<tr><td><b>Finding</b></td><td>{TIP['findings']}</td></tr>
</table></div>

<div class="card"><h2>Turns &amp; budgets</h2>
<p>{TIP['turns']}</p>
<p>You'll see <code>turns 7/40</code> on a task — that's spent / budget. When the
budget is hit the task stops cleanly between steps and is marked <b>capped</b>
(it also ends as capped if it reaches the planner-round limit). That's different
from <b>completed</b>, which means the planner proved the goal or ran out of things to
test. <b>Restart / continue</b> on a capped task adds 20 turns and picks up where it
stopped. There's also a token budget (total model tokens) that works the same way. Set the
turn budget when you create a task; raise it for broader targets, lower it to keep
runs short and cheap.</p></div>

<div class="card"><h2>Running tasks &amp; the queue</h2>
<p>You can create and start tasks at any time. To keep results clean and avoid two
runs fighting over the tool agent, runs are <b>serialized</b>: starting a task while
another is running <b>queues</b> it, and it begins automatically when the current
run finishes. A task's status moves <code>queued → running → done</code> (or
<code>failed</code>). Pages update <b>live</b> — you don't need to refresh.</p></div>

<div class="card" id="captures"><h2>Packet captures</h2>
<p>When <b>Settings → Tasks → Capture each command's traffic</b> is on, the tool
agent runs each command in its own network namespace and sends back what it sent
and received: a <b>pcap</b>, the <b>TLS session keys</b> and a copy with the keys
built in (opens decrypted in Wireshark). They are saved next to the command's
output in the task's <code>scans/</code> folder. Whole packets are kept up to the
cap you set (default 50 MB per command); the true size is always recorded. The
pcap shows the tool's side of each connection, not raw wire packets. In a
finding's details each command shows its capture size, the downloads and
<b>Show packets</b>: a Wireshark-style packet list (addresses, protocol guessed
from the port, TCP flags), 100 per page, no payload decoding. Exports and
backups leave captures out unless you tick <b>captures</b>. The tools host needs
the <code>passt</code> package (re-run <code>install.sh --agent</code>).</p>
</div>

<div class="card" id="findings"><h2>Finding workflow: open → verified → fixed / false positive</h2>
<p>Every finding moves through a small lifecycle. You change status from the
dropdown on the <b>Findings</b> page. Here's who does what:</p>
<table>
<tr><th>Status</th><th>Meaning</th><th>Set by</th></tr>
<tr><td><b>open</b></td>
    <td>A worker recorded a potential issue. Not yet confirmed by a human.</td>
    <td><b>Automatic</b> — set when the engine records the finding.</td></tr>
<tr><td><b>verified</b></td>
    <td>You (the analyst) confirmed it's a real, reproducible issue — ideally
        backed by the captured request/response evidence on the finding.</td>
    <td><b>You</b> — review the evidence, then mark it verified. (Manual.)</td></tr>
<tr><td><b>fixed</b></td>
    <td>The issue no longer reproduces after remediation.</td>
    <td><b>Automatic or you</b> — the <b>retester</b> agent sets this when a
        re-test no longer reproduces the finding; you can also set it by hand once
        you've confirmed the fix.</td></tr>
<tr><td><b>false_positive</b></td>
    <td>On review it isn't a real issue (noise, intended behavior, out of scope).</td>
    <td><b>You</b> — mark it manually. (Manual.)</td></tr>
</table>
<p><b>Typical flow:</b> the engine creates findings as <b>open</b> → you triage on
the Findings page, marking each <b>verified</b> or <b>false_positive</b> → after the
client remediates, open the finding and click <b>Retest</b> (optionally say what
changed). The retest joins the run queue. It first replays the finding's own
command; if the evidence shows up again it is <b>still reproducible</b>, with no
model call. Otherwise the retester model checks, up to the turns set in Settings →
Tasks. Its verdict: <b>Fixed</b> sets the finding to fixed; <b>Still reproducible</b>
on a finding marked fixed sets it back to open ("regressed"); <b>Inconclusive</b>
changes nothing; a false positive keeps that status. The history shows each retest's
commands. CLI: <code>run_task.py retest &lt;id or 8-char prefix&gt; "patched in
v1.4"</code>.</p>
<p class="muted">Automatic steps: creating findings (open) and a retest setting
<b>fixed</b> (or reopening a regressed finding). Everything else — verifying, marking false
positives, and deciding when to re-test — is your call.</p>
<p><b>Findings table:</b> the Findings page, each task page and each target page
show findings in one table. Use the <b>▾</b> on a column header to filter (tick
values, or type "contains…" text, or pick a date range) and to sort, like a
spreadsheet; a highlighted ▾ marks an active filter and <b>Clear filters</b> resets
them. Several ticked values in one column match any of them; filters in different
columns must all match. Filters, sort and page are kept in the page URL, so a view
can be bookmarked. The table refreshes itself (paused while a filter or a finding
is open). "(not recorded)" in the Tool filter means findings from before 0.45.5.</p>
<p><b>Finding details:</b> click a finding's title (Findings page or a task page) to
open its details in a popup; ctrl/middle-click opens the full page in a new tab. It
shows the command that produced the finding, that command's full output with the
evidence highlighted (scrolled to the first match), the intent's other commands,
the captured HTTP request/response, retest history, a <b>Download output</b> button,
and a status dropdown. Findings recorded before 0.45.5 have no recorded command:
the popup says so and shows a clearly labelled <b>best guess</b> (the newest earlier
command whose output contains the evidence, else the intent's last command before
the finding).</p></div>

<div class="card"><h2>Severity &amp; proof</h2>
<p>Findings carry a <b>severity</b> (info / low / medium / high / critical) and a
proof-of-exploitation level (<b>asserted</b> → <b>observed</b> → <b>proven</b>). A
finding is strongest when backed by a captured request/response.</p></div>

<div class="card"><h2>Authentication</h2>
<p>{TIP['auth']} Change the username/password under <b>Settings</b>, or from the
command line with <code>python3 scripts/reset-auth.py</code> (use
<code>--user</code>/<code>--password</code> for a one-liner, or run it with no flags
to be prompted). Binding the UI to <code>0.0.0.0</code> requires a password.</p></div>

<div class="card" id="playbooks"><h2>Playbooks: the token-reduction engine</h2>
<p><b>Playbooks</b> let deterministic rules handle the mechanical recon fan-out
(service discovered → run the usual tools) with <b>no model turn</b>, so your
Claude token spend goes to judgement calls, not routine scanning. Rules live in
shareable <b>packs</b> (TOML or JSON files in the <code>playbooks/</code> folder).
A rule is simply: <i>when</i> an asset looks a certain way (a service, a port, a
parameterized endpoint…), <i>then</i> run one tool. The engine consults rules
<b>before</b> the model and only falls back to Claude for what no rule covers.</p>
<table>
<tr><th>Mode</th><th>What happens</th><th>Tokens saved</th></tr>
<tr><td><b>off</b></td><td>Rules disabled — pure LLM, the original behaviour.</td><td>none</td></tr>
<tr><td><b>suggest</b></td>
    <td><b>Shadow mode.</b> Rules only observe and propose; the LLM still drives the
        whole run. Nothing about the engagement changes — you just see what rules
        <i>would</i> do and accumulate candidates. The trust-building dry run.</td>
    <td>none yet — but it shows what you'd save</td></tr>
<tr><td><b>assist</b> <span class="muted">(default)</span></td>
    <td>A matched rule runs the tool deterministically with no model call; the LLM
        is consulted only for decisions no rule covers. This is where tokens
        actually drop.</td>
    <td><b>yes</b></td></tr>
<tr><td><b>auto</b></td>
    <td>Assist, plus recurring uncovered decisions self-promote into rules within
        your guardrails.</td>
    <td><b>yes, and grows</b></td></tr>
</table>
<p class="muted">The learner runs in suggest, assist and auto alike — it always
watches the model's real choices and distils recurring ones into
<b>candidates</b>. Only <b>off</b> disables everything. Decisions that could never
become a rule (not tied to a known asset, or a fixed target) are only counted for the
statistics, not stored or listed.</p>
<p><b>Candidates &amp; promotion.</b> A candidate is a decision the LLM kept making
that no rule covered. On the Playbooks page you <b>promote</b> it (it becomes a rule
in the editable <code>learned</code> pack) or <b>dismiss</b> it — the same
propose-then-confirm shape as the finding lifecycle. In <b>auto</b> mode a candidate
self-promotes only when it clears your thresholds: minimum times seen
(<b>N</b>), minimum distinct engagements (<b>M</b>), no more than a set number of
scope-blocks, and (by default) only catalogued tools. Every threshold is editable
globally and <b>per engagement</b>.</p>
<p><b>Packs are yours.</b> There are no read-only packs — the shipped defaults are
seeded as ordinary, editable packs. Edit them in the browser, create or clone new
ones, and <b>export</b>/<b>import</b> a pack file to share it. Packs are anonymous
by construction (a rule is <i>http → whatweb</i>, never a real host), so they're
safe to hand to a colleague or commit to a shared repo.</p>
<p class="muted">Per engagement, set the mode and thresholds on the target page; the
global defaults live on the Playbooks page and are inherited unless overridden.</p>
</div>

<div class="card" id="bounty"><h2>Bounty import: program scope → targets</h2>
<p class="muted">The <b>Bounty</b> tab pulls a bug-bounty program's scope from a
platform (HackerOne, Intigriti, YesWeHack, Bugcrowd, the public
bounty-targets-data set) or from a file (CSV / Burp config / text list), and turns
it into a target with scope rules. Each platform is a separate <b>importer</b>
module; drop a <code>.py</code> into <code>scripts/bounty_importers/custom/</code>
and it shows up with its own settings form (docs/BOUNTY-IMPORT.md).</p>
<p class="muted"><b>Flow:</b> open an importer → save its credentials/defaults →
<b>Fetch programs</b> → tick the programs → <b>Export selected</b> → review each
<code>.scope.txt</code> → <b>Create target</b> or <b>Add to target</b>.</p>
<p class="muted"><b>Safety:</b> scope is never widened. Non-network assets are
skipped, untyped ones only with "guess untyped", and exact hosts are pinned to
<code>https://host</code> because a bare host rule also matches its subdomains.
Everything not imported is listed at the bottom of the scope file — review it.
Saved tokens/cookies are stored in a mode-600 file next to the database and are
never shown again.</p>
</div>

<div class="card"><h2>More</h2>
<p class="muted">Full docs ship in <code>docs/</code>: INSTALL, USAGE, ARCHITECTURE,
THEMING. Reports are generated from editable templates in
<code>harness/report_templates/</code>. Playbook packs live in
<code>playbooks/</code> next to the database.</p></div>
"""


# ---- Theming -----------------------------------------------------------------
# A theme is just a CSS file in webui/themes/ that defines the palette variables
# on :root. Structural CSS (below) only references those variables, so a theme
# never touches layout. Drop a new <name>.css in webui/themes/ and it appears in
# the selector automatically. See docs/THEMING.md.
THEME_DIR = os.path.join(HERE, "themes")
DEFAULT_THEME = os.environ.get("ARTEXNX_WEB_THEME", "dark")


def list_themes() -> list[str]:
    if not os.path.isdir(THEME_DIR):
        return []
    return sorted(f[:-4] for f in os.listdir(THEME_DIR) if f.endswith(".css"))


# Structural CSS — palette-agnostic; every color comes from a var(--…).
STRUCTURAL_CSS = """
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
 header{background:var(--panel);border-bottom:1px solid var(--line);padding:12px 20px;display:flex;gap:16px;align-items:center;position:sticky;top:0;z-index:50}
 header b{color:var(--accent);font-size:17px;letter-spacing:.5px}
 a{color:var(--accent);text-decoration:none} a:hover{text-decoration:underline}
 header a{padding:4px 2px} header a.navactive{color:var(--txt);font-weight:600;
   border-bottom:2px solid var(--accent);text-decoration:none}
 .wrap{max-width:1000px;margin:0 auto;padding:20px}
 .card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:18px}
 h2{margin:.2em 0 .6em;font-size:16px} h3{font-size:14px;color:var(--muted);margin:.4em 0}
 input,select,textarea{background:var(--input-bg);border:1px solid var(--line);color:var(--txt);border-radius:6px;padding:7px 9px;font:inherit;width:100%}
 label{display:block;color:var(--muted);font-size:12px;margin:8px 0 3px}
 button,.btn{background:var(--accent);color:var(--accent-txt);border:0;border-radius:6px;padding:8px 14px;cursor:pointer;font:inherit}
 .btn.sm{padding:4px 9px;font-size:12px} .btn.ghost{background:var(--ghost);color:var(--txt)}
 table{width:100%;border-collapse:collapse} td,th{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
 .row{display:flex;gap:12px;flex-wrap:wrap} .row>div{flex:1;min-width:160px}
 .pill{display:inline-block;padding:1px 8px;border-radius:20px;font-size:11px;border:1px solid var(--line)}
 .sev-critical,.sev-high{color:var(--hi);border-color:var(--hi)} .sev-medium{color:var(--warn);border-color:var(--warn)}
 .sev-low,.sev-info{color:var(--muted)} .muted{color:var(--muted)}
 .flash{background:var(--flash-bg);border:1px solid var(--accent);padding:8px 12px;border-radius:6px;margin-bottom:12px}
 .inline{display:flex;gap:8px;align-items:end}
 header select{width:auto;padding:4px 6px} .themebtn{width:auto;padding:4px 10px}
 .st{display:inline-block;padding:1px 9px;border-radius:20px;font-size:11px;border:1px solid var(--line);white-space:nowrap}
 .st-done{color:var(--ok);border-color:var(--ok)}
 .st-failed{color:var(--hi);border-color:var(--hi)}
 .st-running{color:var(--accent);border-color:var(--accent)}
 .st-queued,.st-wrapup{color:var(--warn);border-color:var(--warn)}
 .st-interrupted{color:var(--warn);border-color:var(--warn)}
 .st-capped{color:var(--muted);border-color:var(--muted)}
 .hint{display:inline-block;width:15px;height:15px;line-height:15px;text-align:center;
   border-radius:50%;background:var(--ghost);color:var(--muted);font-size:10px;
   cursor:help;border:1px solid var(--line);vertical-align:middle;margin-left:4px}
 label .hint{margin-left:3px}
 .live{font-size:11px;color:var(--muted)} .live .dot{color:var(--ok)}
 ul.queue{list-style:none;margin:0 0 8px;padding:0}
 ul.queue li.qrow{display:flex;align-items:center;gap:10px;padding:8px 10px;margin:6px 0;
   border:1px solid var(--line);border-radius:8px;background:var(--input-bg)}
 ul.queue li.queued{cursor:grab} ul.queue li.queued:active{cursor:grabbing}
 ul.queue li.running{border-color:var(--accent)}
 ul.queue li.qdragover{border-color:var(--accent);border-style:dashed}
 ul.queue li.qdragging{opacity:.5}
 ul.queue .qgrip{color:var(--muted);cursor:grab} ul.queue .qpos{font-size:12px}
 .pager{display:flex;gap:4px;align-items:center;flex-wrap:wrap;margin-top:10px}
 .pager button{background:var(--ghost);color:var(--txt);border:1px solid var(--line);
   border-radius:6px;padding:3px 9px;font-size:12px;cursor:pointer;min-width:30px}
 .pager button.cur{background:var(--accent);color:var(--accent-txt);border-color:var(--accent)}
 .pager button:disabled{opacity:.4;cursor:default}
 .pager .pinfo{color:var(--muted);font-size:12px;margin-left:auto}
 .pgctl{float:right;font-size:12px;font-weight:400;color:var(--muted)}
 .pgctl select{width:auto;padding:2px 6px;display:inline-block}
 h2:has(>.pgctl){display:flow-root}   /* keep the floated picker inside the heading */
 /* ---- Responsive layout (phones / tablets) ---- */
 header{flex-wrap:wrap;row-gap:6px}
 .hbrand{display:flex;align-items:center;gap:10px}
 #mainnav{display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;flex:1}
 .hmeta{display:flex;gap:10px;align-items:center;margin-left:auto}
 .navtoggle{display:none;width:auto;padding:4px 12px;font-size:18px;line-height:1.2}
 .tscroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
 .card,.flash{overflow-wrap:anywhere} code,pre{overflow-wrap:anywhere}
 /* Badges and column headers must not break mid-word inside narrow table cells. */
 .pill,.st,th,td button,td .btn,td select{white-space:nowrap;overflow-wrap:normal}
 /* Table text breaks between words only (break-word doesn't shrink min-content),
    so columns never collapse to a letter wide; .tscroll scrolls any excess. */
 table{overflow-wrap:break-word}
 img,video{max-width:100%}
 .qmove{display:none;background:var(--ghost);color:var(--txt);border:1px solid var(--line);
   border-radius:6px;padding:4px 10px;font-size:13px;width:auto}
 #tip-pop{position:absolute;z-index:100;max-width:min(320px,calc(100vw - 16px));
   background:var(--panel);color:var(--txt);border:1px solid var(--accent);border-radius:8px;
   padding:8px 10px;font-size:12px;line-height:1.45;box-shadow:0 6px 24px rgba(0,0,0,.35)}
 @media (max-width:860px){
   header{padding:10px 14px}
   .hbrand{width:100%} .navtoggle{display:inline-block;margin-left:auto}
   #mainnav{display:none;flex-direction:column;align-items:stretch;gap:0;width:100%;
     max-height:calc(100vh - 60px);overflow-y:auto}
   header.navopen #mainnav{display:flex}
   #mainnav a{padding:10px 4px;border-bottom:1px solid var(--line)}
   header a.navactive{border-bottom:1px solid var(--line);border-left:3px solid var(--accent);padding-left:8px}
   .hmeta{margin:8px 0 2px;flex-wrap:wrap}
   .hagent{flex-basis:100%;font-size:12px}
 }
 @media (max-width:640px){
   .wrap{padding:12px} .card{padding:12px;border-radius:8px}
   /* 16px inputs stop iOS from zooming the page when a field gets focus */
   input,select,textarea{font-size:16px}
   .inline{flex-wrap:wrap}
   .inline>*{flex:1 1 140px;min-width:0}
   .inline>button,.inline>.btn,.inline>input[type=submit]{flex:0 0 auto}
   .row>div{min-width:min(160px,100%)}
   td,th{padding:6px 6px}
   /* Text cells keep a readable width; the .tscroll wrapper scrolls the rest. */
   td{min-width:4.5em} td:has(>input[type=checkbox]:only-child){min-width:0}
   .pager .pinfo{margin-left:0;flex-basis:100%}
   .pgctl{float:none;display:block;margin-top:6px}
 }
 /* ---- Finding details (popup + full page) ---- */
 dialog#fd-modal{width:min(1100px,96vw);max-height:92vh;padding:0;border:1px solid var(--line);
   border-radius:10px;background:var(--panel);color:var(--txt)}
 dialog#fd-modal::backdrop{background:rgba(0,0,0,.6)}
 #fd-modal-body{padding:16px;max-height:92vh;overflow:auto;box-sizing:border-box}
 .fd-head{display:flex;gap:10px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;
   margin:8px 0 10px}
 .fd-actions{display:flex;gap:6px;flex-wrap:wrap}
 .fd h3{margin:16px 0 6px;font-size:15px}
 table.fd-meta th{text-align:left;width:110px;color:var(--muted);font-weight:400}
 .fd-text{white-space:pre-wrap}
 pre.fd-out,pre.fd-cmd{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--input-bg);
   border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px;margin:6px 0}
 pre.fd-out{max-height:420px;overflow:auto}
 .fd mark{background:var(--warn);color:#000;border-radius:2px}
 .fd-warn{border:1px solid var(--warn);border-radius:8px;padding:8px 10px;margin:6px 0}
 details.fd-other{border:1px solid var(--line);border-radius:8px;padding:6px 10px;margin:6px 0}
 details.fd-other summary{cursor:pointer}
 .fd-jump{font-size:12px;font-weight:400;margin-left:8px}
 table.fd-pkt{font-family:monospace;font-size:12px;min-width:100%}
 table.fd-pkt td,table.fd-pkt th{padding:2px 6px;white-space:nowrap}
 table.fd-pkt tr.fd-bad td{color:var(--warn)}
 /* ---- Findings table (0.47.0) ---- */
 .ft-bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:8px 0}
 .ft-bar .pgctl{margin-left:auto;float:none}
 .ft-table th{white-space:nowrap}
 .ft-btn{background:none;border:1px solid transparent;color:var(--muted);cursor:pointer;
   padding:0 4px;margin-left:2px;border-radius:4px;font-size:12px}
 .ft-btn:hover{border-color:var(--line)} .ft-btn.on{color:var(--accent-txt);background:var(--accent)}
 .ft-pop{position:fixed;z-index:50;background:var(--panel);border:1px solid var(--line);
   border-radius:8px;padding:10px;min-width:220px;max-width:340px;overflow:auto;
   box-shadow:0 6px 24px rgba(0,0,0,.35)}
 .ft-sorts,.ft-popbtns{display:flex;gap:6px;margin:4px 0 8px}
 .ft-popbtns{margin:10px 0 0}
 .ft-opts{max-height:260px;overflow:auto}
 .ft-opt{display:block;padding:3px 0;font-weight:400;white-space:normal}
 .ft-opt input{width:auto;margin-right:6px}
 .ft-allnone{font-size:12px;margin-top:6px}
 .ft-pop label{display:block;margin:4px 0}
 @media (max-width:640px){
   dialog#fd-modal{width:100vw;max-width:100vw;height:100vh;max-height:100vh;margin:0;border-radius:0}
   .ft-pop{left:0!important;right:0;bottom:0;top:auto!important;max-width:none;
     max-height:70vh!important;border-radius:12px 12px 0 0}
   #fd-modal-body{max-height:100vh;padding:12px}
 }
 @media (hover:none),(pointer:coarse){
   .btn.sm{padding:7px 12px} .pager button{padding:6px 11px;min-width:36px}
   .hint{width:22px;height:22px;line-height:22px;font-size:12px}
   .qmove{display:inline-block} ul.queue .qgrip{display:none}
   ul.queue li.queued{cursor:default}
 }
"""

BASE = """
<!doctype html><html lang="en" data-theme="{{ default_theme }}"><head><meta charset="utf-8">
<title>ARTEX-NX</title><meta name="viewport" content="width=device-width,initial-scale=1">
<link id="theme-css" rel="stylesheet" href="{{ url_for('theme_css', name=default_theme) }}">
<script>
 // Apply the saved theme before first paint to avoid a flash of the default.
 (function(){try{var t=localStorage.getItem('artexnx_theme');
   if(t){document.getElementById('theme-css').href='/themes/'+t+'.css';
   document.documentElement.setAttribute('data-theme',t);}}catch(e){}})();
</script>
<style>{{ structural_css }}</style></head><body>
<header id="topbar">
 <div class="hbrand"><b>ARTEX-NX</b> <span class="muted" style="font-size:11px">v{{ version }}</span>
  <button type="button" class="navtoggle btn ghost" aria-label="Menu" aria-controls="mainnav"
    aria-expanded="false" onclick="toggleNav()">☰</button></div>
 <nav id="mainnav">
 <a href="{{ url_for('index') }}" class="{{ 'navactive' if active=='targets' }}">Targets</a>
 <a href="{{ url_for('tasks') }}" class="{{ 'navactive' if active=='tasks' }}">Tasks</a>
 <a href="{{ url_for('findings_all') }}" class="{{ 'navactive' if active=='findings' }}">Findings</a>
 <a href="{{ url_for('reports_page') }}" class="{{ 'navactive' if active=='reports' }}">Reports</a>
 <a href="{{ url_for('bounty_page') }}" class="{{ 'navactive' if active=='bounty' }}">Bounty</a>
 <a href="{{ url_for('playbooks_page') }}" class="{{ 'navactive' if active=='playbooks' }}">Playbooks</a>
 <a href="{{ url_for('logs_page') }}" class="{{ 'navactive' if active=='logs' }}">Logs</a>
 <a href="{{ url_for('help_page') }}" class="{{ 'navactive' if active=='help' }}">Help</a>
 <a href="{{ url_for('settings') }}" class="{{ 'navactive' if active=='settings' }}">Settings</a>
 <a href="{{ url_for('api_docs') }}" target="_blank" title="REST API explorer (Swagger UI)">API</a>
 {% if pending_approvals %}<a href="{{ url_for('approvals_page') }}" class="st st-queued"
   title="Tool calls waiting for your approval">⚑ {{ pending_approvals }} approval{{ 's' if pending_approvals != 1 }}</a>{% endif %}
 {% if update_available %}<a href="{{ url_for('settings') }}#updates" class="st st-done"
   title="A newer version is available ({{ update_available[0].name }} {{ update_available[0].version }}). Nothing is installed until you apply it.">⬆ update {{ update_available[0].version }}</a>{% endif %}
 <span class="hmeta"><span class="muted hagent">agent: {{ agent }}</span>
 <select id="themeSel" title="Theme" onchange="applyTheme(this.value)"></select>
 <button class="btn sm ghost themebtn" title="Toggle dark / light"
   onclick="toggleMode()">◐</button></span>
 </nav>
</header>
<div class="wrap">
 {% with msgs = get_flashed_messages() %}{% for m in msgs %}<div class="flash">{{ m }}</div>{% endfor %}{% endwith %}
 {{ body|safe }}
</div>
<script>
 var THEMES = {{ themes_json|safe }};
 var DEFAULT_THEME = "{{ default_theme }}";
 function currentTheme(){try{return localStorage.getItem('artexnx_theme')||DEFAULT_THEME;}catch(e){return DEFAULT_THEME;}}
 function applyTheme(name){
   if(THEMES.indexOf(name)<0) name=DEFAULT_THEME;
   document.getElementById('theme-css').href='/themes/'+name+'.css';
   document.documentElement.setAttribute('data-theme',name);
   try{localStorage.setItem('artexnx_theme',name);}catch(e){}
   var sel=document.getElementById('themeSel'); if(sel) sel.value=name;
 }
 function toggleMode(){
   // Flip between the two mode themes if present, else cycle the whole list.
   var c=currentTheme();
   if(THEMES.indexOf('light')>=0 && THEMES.indexOf('dark')>=0 && (c==='light'||c==='dark')){
     applyTheme(c==='light'?'dark':'light'); return;
   }
   applyTheme(THEMES[(THEMES.indexOf(c)+1)%THEMES.length]);
 }
 // ---- Responsive helpers: mobile nav, scrollable tables, tap-to-show hints ----
 function toggleNav(force){
   var h=document.getElementById('topbar'); if(!h) return;
   var open=(force===undefined)?!h.classList.contains('navopen'):!!force;
   h.classList.toggle('navopen',open);
   var b=h.querySelector('.navtoggle'); if(b) b.setAttribute('aria-expanded',open?'true':'false');
 }
 function wrapTables(root){
   // Wrap every table in a horizontal-scroll box so wide tables never widen the page.
   // The table element itself is kept (pollers patch it by id), only re-parented.
   [].forEach.call((root||document).querySelectorAll('table'),function(t){
     var p=t.parentElement; if(!p || p.classList.contains('tscroll')) return;
     var w=document.createElement('div'); w.className='tscroll';
     p.insertBefore(w,t); w.appendChild(t);
   });
 }
 wrapTables(document);
 try{ new MutationObserver(function(ms){
     for(var i=0;i<ms.length;i++){ if(ms[i].addedNodes.length){ wrapTables(document); return; } }
   }).observe(document.body,{childList:true,subtree:true}); }catch(e){}
 function hideTip(){var p=document.getElementById('tip-pop'); if(p) p.hidden=true;}
 document.addEventListener('click',function(e){
   var t=e.target, h=t.closest?t.closest('.hint'):null;
   if(!h){ if(!(t.closest&&t.closest('#tip-pop'))) hideTip(); return; }
   // Tooltips are title= attributes, which touch screens never show: tap opens a popover.
   e.preventDefault(); e.stopPropagation();
   var txt=h.getAttribute('title')||h.getAttribute('data-tip')||'';
   if(!txt) return;
   var p=document.getElementById('tip-pop');
   if(!p){ p=document.createElement('div'); p.id='tip-pop'; p.setAttribute('role','tooltip');
     document.body.appendChild(p); }
   if(!p.hidden && p._for===h){ hideTip(); return; }
   p._for=h; p.textContent=txt; p.hidden=false;
   var r=h.getBoundingClientRect(), pw=p.offsetWidth, vw=document.documentElement.clientWidth;
   var left=Math.max(8, Math.min(r.left, vw-pw-8));
   p.style.left=(left+window.scrollX)+'px'; p.style.top=(r.bottom+window.scrollY+6)+'px';
 }, true);
 window.addEventListener('resize',function(){ hideTip();
   if(window.innerWidth>860) toggleNav(false); });
 document.addEventListener('keydown',function(e){ if(e.key==='Escape'){ hideTip(); toggleNav(false);} });
 (function(){
   var sel=document.getElementById('themeSel');
   THEMES.forEach(function(n){var o=document.createElement('option');o.value=n;
     o.textContent=n.charAt(0).toUpperCase()+n.slice(1);sel.appendChild(o);});
   applyTheme(currentTheme());
 })();
</script>
<dialog id="fd-modal" aria-label="Finding details"><div id="fd-modal-body"></div></dialog>
<script>
 // ---- Live updates: poll a JSON endpoint and patch the DOM in place ----
 var POLL = {{ poll_json|safe }};   // {type, id} or null
 function esc(s){var d=document.createElement('div');d.textContent=(s==null?'':s);return d.innerHTML;}
 // ---- Finding details popup. The HTML comes from ONE server renderer
 //      (/finding/<id>/view); the full page /finding/<id> shows the same HTML. ----
 function fdLink(f){return '<a class="fd-link" data-fid="'+esc(f.id)+'" href="/finding/'
   +encodeURIComponent(f.id)+'">'+esc(f.title)+'</a>';}
 function fdScrollMarks(root){   // scroll each output box to its first highlight
   root.querySelectorAll('pre.fd-out').forEach(function(pre){
     var m=pre.querySelector('mark'); if(!m) return;
     pre.scrollTop+=m.getBoundingClientRect().top-pre.getBoundingClientRect().top-30;});}
 function openFinding(fid){
   var dlg=document.getElementById('fd-modal'), body=document.getElementById('fd-modal-body');
   if(!dlg||!dlg.showModal){ location.href='/finding/'+encodeURIComponent(fid); return; }
   body.innerHTML='<div class="fd"><p class="muted">Loading…</p></div>';
   if(!dlg.open) dlg.showModal();
   fetch('/finding/'+encodeURIComponent(fid)+'/view',{headers:{'Accept':'text/html'}})
     .then(function(r){return r.text();})
     .then(function(h){body.innerHTML=h; fdScrollMarks(body); fdRetestPoll(body);})
     .catch(function(){body.innerHTML='<div class="fd"><p>Could not load the finding.</p></div>';});
 }
 function closeFinding(){var dlg=document.getElementById('fd-modal'); if(dlg&&dlg.open) dlg.close();}
 function findingSetStatus(sel){
   var fid=sel.getAttribute('data-fid'), note=sel.parentNode.querySelector('.fd-saved');
   fetch('/api/v1/findings/'+encodeURIComponent(fid),{method:'PATCH',
       headers:{'Content-Type':'application/json','Accept':'application/json'},
       body:JSON.stringify({status:sel.value})})
     .then(function(r){ if(!r.ok) throw 0;
       if(note) note.textContent='saved';
       // keep the page underneath in step (findings dropdowns, task page pills)
       document.querySelectorAll('[data-fid-status="'+fid+'"]').forEach(function(el){
         if(el.tagName==='SELECT') el.value=sel.value; else el.textContent=sel.value;});})
     .catch(function(){ if(note) note.textContent='not saved'; });
 }
 function fdLoadTrace(det){
   if(!det.open||det._loaded) return; det._loaded=true;
   var box=det.querySelector('.fd-trace-body');
   fetch('/trace/'+encodeURIComponent(det.getAttribute('data-trace'))+'/view?finding='
         +encodeURIComponent(det.getAttribute('data-fid')),{headers:{'Accept':'text/html'}})
     .then(function(r){return r.text();})
     .then(function(h){box.className='fd-trace-body'; box.innerHTML=h; fdScrollMarks(box);})
     .catch(function(){det._loaded=false; box.textContent='Could not load this command.';});
 }
 document.addEventListener('click',function(e){
   var a=e.target.closest?e.target.closest('a.fd-link'):null;
   if(a && e.button===0 && !e.ctrlKey && !e.metaKey && !e.shiftKey && !e.altKey){
     e.preventDefault(); openFinding(a.getAttribute('data-fid')); return; }
   var dlg=document.getElementById('fd-modal');
   if(dlg && e.target===dlg) dlg.close();   // click on the backdrop closes
 });
 document.addEventListener('DOMContentLoaded',function(){
   var fd=document.querySelector('.card > .fd'); if(fd){ fdScrollMarks(fd); fdRetestPoll(fd); } });
 function fdRetest(form){   // queue a retest via the API, then follow it
   var box=form.closest('.fd-rt'), fid=box.getAttribute('data-fid');
   var btn=form.querySelector('button'); btn.disabled=true; btn.textContent='Queuing…';
   fetch('/api/v1/findings/'+encodeURIComponent(fid)+'/retests',{method:'POST',
     headers:{'Content-Type':'application/json','Accept':'application/json'},
     body:JSON.stringify({note:form.querySelector('[name=note]').value})})
     .then(function(r){ return r.json().then(function(j){ return [r.ok,j]; }); })
     .then(function(x){ if(!x[0]){ alert((x[1]&&x[1].error)||'Could not queue the retest.'); }
       fdRetestReload(box); })
     .catch(function(){ fdRetestReload(box); });
   return false;
 }
 function fdRetestReload(box){
   var fid=box.getAttribute('data-fid');
   fetch('/finding/'+encodeURIComponent(fid)+'/retests/view',{headers:{'Accept':'text/html'}})
     .then(function(r){return r.text();})
     .then(function(h){
       if(!document.body.contains(box)) return;      // popup closed / changed
       var t=document.createElement('div'); t.innerHTML=h;
       var nb=t.firstElementChild; if(!nb) return;
       var openD=[].map.call(box.querySelectorAll('details[open]'),function(d){return d.getAttribute('data-trace');});
       box.replaceWith(nb);
       openD.forEach(function(id){ var d=nb.querySelector('details[data-trace="'+id+'"]'); if(d){ d.open=true; fdLoadTrace(d);} });
       if(nb.getAttribute('data-active')==='1') setTimeout(function(){ fdRetestReload(nb); },3000);
       else fdSyncStatus(fid);    // a verdict may have changed the finding's status
     }).catch(function(){});
 }
 function fdSyncStatus(fid){
   fetch('/api/v1/findings/'+encodeURIComponent(fid),{headers:{'Accept':'application/json'}})
     .then(function(r){return r.json();})
     .then(function(j){ var f=j.data||j; if(!f||!f.status) return;
       document.querySelectorAll('.fd[data-fid="'+fid+'"] select[data-fid], [data-fid-status="'+fid+'"]')
         .forEach(function(el){ if(el.tagName==='SELECT') el.value=f.status; else el.textContent=f.status; }); })
     .catch(function(){});
 }
 function fdRetestPoll(root){   // a popup opened while a retest is active keeps it fresh
   (root||document).querySelectorAll('.fd-rt[data-active="1"]').forEach(function(b){
     setTimeout(function(){ fdRetestReload(b); },3000); });
 }
 function fdPackets(btn, page){   // load one page of a command's packet list
   var cap=btn.closest('.fd-cap'), box=cap.querySelector('.fd-pk');
   var show=cap.querySelector('.fd-actions button');
   if(page===1 && box.getAttribute('data-open') && btn===show){   // toggle off
     box.innerHTML=''; box.removeAttribute('data-open'); show.textContent='Show packets'; return; }
   box.setAttribute('data-open','1'); show.textContent='Hide packets';
   box.innerHTML='<div class="muted">Loading packets…</div>';
   fetch('/trace/'+encodeURIComponent(box.getAttribute('data-trace'))+'/packets/view?page='+page,
         {headers:{'Accept':'text/html'}})
     .then(function(r){return r.text();})
     .then(function(h){ box.innerHTML=h; })
     .catch(function(){ box.textContent='Could not load the packet list.'; });
 }
 function fdJump(a){   // scroll the details to the first highlighted evidence
   var m=a.closest('.fd').querySelector('pre.fd-out mark');
   if(m) m.scrollIntoView({block:'center',behavior:'smooth'}); return false; }
 // ---- Findings table (0.47.0): the server renders the whole block; this only
 //      collects the filter state, fetches /findings/table and swaps it in. ----
 function ftState(ft){ var i=ft.querySelector('.ft-in');
   try{ return JSON.parse(i.getAttribute('data-state')); }catch(e){ return {}; } }
 function ftQuery(ft, st){
   var q=new URLSearchParams(), fx={};
   try{ fx=JSON.parse(ft.getAttribute('data-fixed')||'{}'); }catch(e){}
   Object.keys(fx).forEach(function(k){ (fx[k]||[]).forEach(function(v){ q.append('fx_'+k,v); }); });
   if(ft.getAttribute('data-hide')) q.set('hide', ft.getAttribute('data-hide'));
   return [q, ftStateQuery(st)];
 }
 function ftStateQuery(st){
   var q=new URLSearchParams();
   Object.keys(st).forEach(function(k){ var v=st[k];
     if(Array.isArray(v)) v.forEach(function(x){ q.append(k,x); });
     else if(v!==''&&v!=null&&!(k==='page'&&+v===1)&&!(k==='per_page'&&+v===25)
             &&!(k==='sort'&&v==='severity')&&!(k==='dir'&&v==='asc'&&st.sort!=='found')
             &&!(k==='dir'&&v==='desc'&&st.sort==='found')) q.set(k,v); });
   return q;
 }
 function ftLoad(ft, st){
   var parts=ftQuery(ft, st), q=parts[0];
   parts[1].forEach(function(v,k){ q.append(k,v); });
   ft._busy=true;
   return fetch('/findings/table?'+q.toString(),{headers:{'Accept':'text/html'}})
     .then(function(r){ if(!r.ok) throw 0; return r.text(); })
     .then(function(h){ ft.innerHTML=h;
       if(ft.getAttribute('data-url')==='1'){ var s=parts[1].toString();
         history.replaceState(null,'',location.pathname+(s?'?'+s:'')+location.hash); } })
     .catch(function(){}).then(function(){ ft._busy=false; });
 }
 function ftClosePops(except){ document.querySelectorAll('.ft-pop').forEach(function(p){
   if(p!==except) p.hidden=true; }); }
 function ftOpenPop(btn){
   var ft=btn.closest('.ft'), pop=ft.querySelector('.ft-pop[data-col="'+btn.getAttribute('data-col')+'"]');
   if(!pop) return;
   if(!pop.hidden){ pop.hidden=true; return; }
   ftClosePops(pop); pop.hidden=false;
   if(window.innerWidth>640){   // fixed position: never clipped by the table's scroll box
     var r=btn.getBoundingClientRect(), w=pop.offsetWidth, vw=document.documentElement.clientWidth;
     pop.style.left=Math.max(8,Math.min(r.left,vw-w-8))+'px'; pop.style.top=(r.bottom+4)+'px';
     pop.style.maxHeight=Math.max(160,window.innerHeight-r.bottom-16)+'px';
   } else { pop.style.left=''; pop.style.top=''; pop.style.maxHeight=''; }
   var t=pop.querySelector('input[type=search]'); if(t) t.focus();
 }
 function ftApply(pop, st){   // read one popup's inputs into the state
   var kind=pop.getAttribute('data-kind'), key=pop.getAttribute('data-key');
   if(kind==='facet') st[key]=[].map.call(pop.querySelectorAll('input[type=checkbox]:checked'),
                                          function(c){ return c.value; });
   else if(kind==='text') st[key]=pop.querySelector('.ft-text').value.trim();
   else { st.from=pop.querySelector('.ft-from').value; st.to=pop.querySelector('.ft-to').value; }
   st.page=1;
 }
 document.addEventListener('click',function(e){
   var t=e.target;
   if(t.closest&&t.closest('.ft-btn')){ e.preventDefault(); ftOpenPop(t.closest('.ft-btn')); return; }
   var act=t.closest?t.closest('[data-ft]'):null;
   if(!act){ if(!(t.closest&&t.closest('.ft-pop'))) ftClosePops(); return; }
   var ft=act.closest('.ft'); if(!ft) return;
   e.preventDefault();
   var st=ftState(ft), pop=act.closest('.ft-pop'), a=act.getAttribute('data-ft');
   if(a==='all'||a==='none'){ pop.querySelectorAll('input[type=checkbox]').forEach(function(c){
       c.checked=(a==='all'); }); return; }
   if(a==='apply'){ ftApply(pop, st); }
   else if(a==='clearcol'){ var k=pop.getAttribute('data-kind');
     if(k==='facet') st[pop.getAttribute('data-key')]=[];
     else if(k==='text') st[pop.getAttribute('data-key')]='';
     else { st.from=''; st.to=''; } st.page=1; }
   else if(a==='sort'){ ftApply(pop, st); st.sort=pop.getAttribute('data-sort');
     st.dir=act.getAttribute('data-dir'); }
   else if(a==='page'){ st.page=+act.getAttribute('data-page'); }
   else if(a==='clearall'){ Object.keys(st).forEach(function(k){
       if(Array.isArray(st[k])) st[k]=[]; else if(['q','title','asset','from','to'].indexOf(k)>=0) st[k]='';});
     st.page=1; }
   ftLoad(ft, st);
 });
 document.addEventListener('change',function(e){
   if(!e.target.classList||!e.target.classList.contains('ft-size')) return;
   var ft=e.target.closest('.ft'), st=ftState(ft);
   st.per_page=+e.target.value; st.page=1;
   try{ localStorage.setItem('ft-per-page', String(st.per_page)); }catch(x){}
   ftLoad(ft, st);
 });
 document.addEventListener('keydown',function(e){
   if(e.key==='Escape') ftClosePops();
   if(e.key==='Enter'&&e.target.closest&&e.target.closest('.ft-pop')){
     var b=e.target.closest('.ft-pop').querySelector('[data-ft=apply]'); if(b){ e.preventDefault(); b.click(); } }
 });
 document.querySelectorAll('.ft').forEach(function(ft){
   // remembered page size, unless the URL already chose one
   try{ var n=+localStorage.getItem('ft-per-page'), st=ftState(ft);
     if(n && n!==+st.per_page && !/[?&]per_page=/.test(location.search)){ st.per_page=n; ftLoad(ft, st); }
   }catch(x){}
   var ms=+ft.getAttribute('data-refresh')||0;
   if(ms) setInterval(function(){   // live refresh, paused while you interact
     var dlg=document.getElementById('fd-modal');
     if(ft._busy||document.hidden||(dlg&&dlg.open)) return;
     if(ft.querySelector('.ft-pop:not([hidden])')) return;
     if(document.activeElement&&ft.contains(document.activeElement)
        &&document.activeElement.tagName==='SELECT') return;
     ftLoad(ft, ftState(ft));
   }, ms);
 });
 function pill(txt,cls){return '<span class="pill '+(cls||'')+'">'+esc(txt)+'</span>';}
 function setHTML(id,html){var el=document.getElementById(id); if(el) el.innerHTML=html;}
 function markLive(){var el=document.getElementById('live-dot');
   if(el) el.innerHTML='<span class="dot">●</span> live';}
 function renderTask(d){
   setHTML('task-status', esc(d.state));
   var pos = d.queue_position>0 ? ' (queue position '+d.queue_position+')' : '';
   setHTML('task-queuepos', pos);
   setHTML('task-turns', d.spent_turns+'/'+d.budget_turns);
   setHTML('task-stall', d.stalled ? ' ⚠ possibly stalled' : '');
   if(d.terminal) setHTML('task-activity', esc(d.finished_label));
   else if(d.last_activity_age!=null) setHTML('task-activity','last activity '+d.last_activity_age+'s ago');
   // run button area
   var ra=document.getElementById('run-area');
   if(ra){
     if(d.state==='running') ra.innerHTML='<span class="pill">running…</span>';
     else if(d.state==='queued') ra.innerHTML='<span class="pill">queued'+pos+'</span>';
     else ra.innerHTML=runBtnHTML;
   }
   var ir=(d.intents.length?d.intents.map(function(i){
     return '<tr><td>'+esc(i.summary)+'</td><td>'+pill(i.status)+'</td></tr>';}).join('')
     :'<tr><td colspan=2 class="muted">none yet</td></tr>');
   setHTML('intents-body','<tr><th>Summary</th><th>Status</th></tr>'+ir);
   // findings: the findings table component refreshes itself (0.47.0)
   var facts=(d.facts.length?d.facts.map(function(s){return '<li>'+esc(s)+'</li>';}).join('')
     :'<li class="muted">none yet</li>');
   setHTML('facts-list',facts);
   // approvals: server-rendered (escaped); only replace when it changed so a
   // half-typed note is not wiped by the next poll
   var ab=document.getElementById('approvals-body');
   if(ab && d.approvals_html!==undefined && ab.dataset.last!==d.approvals_html){
     var focused=ab.contains(document.activeElement);
     if(!focused){ ab.innerHTML=d.approvals_html; ab.dataset.last=d.approvals_html; }
   }
   if(d.approvals_pending!==undefined) setHTML('approvals-count', ''+d.approvals_pending);
   markLive();
 }
 var STATUS_LABEL={created:'created',queued:'● queued',running:'● running',
   wrapup:'wrapping up',done:'✓ completed',capped:'◼ capped',interrupted:'⚠ interrupted'};
 function stBadge(state){
   var base=(''+state).indexOf('failed')===0?'failed':(''+state);
   var cls={done:'st-done',failed:'st-failed',running:'st-running',queued:'st-queued',
     wrapup:'st-wrapup',capped:'st-capped',interrupted:'st-interrupted'}[base]||'st';
   var label=STATUS_LABEL[base]||(base==='failed'?'✕ error':base);
   return '<span class="st '+cls+'">'+esc(label)+'</span>';
 }
 function taskRank(t){
   if((''+t.state).indexOf('running')===0) return 0;
   if(t.queue_position>0) return 1;
   return 2;
 }
 function renderTaskRows(list, bodyId, filterCompany){
   var items=list.filter(function(t){return !filterCompany||t.company_id===filterCompany;});
   // order by the run queue: running first, then queued by position, then the rest
   // (stable sort keeps the server's newest-first order within the last bucket).
   items.sort(function(a,b){return taskRank(a)-taskRank(b) || (a.queue_position-b.queue_position);});
   var rows=items.map(function(t){
       return '<tr><td><a href="/task/'+t.id+'">'+esc(t.title)+'</a></td><td>'+stBadge(t.state)
         +(t.queue_position>0?' <span class="muted">#'+t.queue_position+'</span>':'')
         +'</td><td class="muted">'+esc(t.goal)+'</td></tr>';}).join('');
   setHTML(bodyId,'<tr><th>Title</th><th>Status</th><th>Goal</th></tr>'
     +(rows||'<tr><td colspan=3 class="muted">No tasks.</td></tr>'));
   markLive();
 }
 // ---- Run queue: drag-and-drop reordering of queued tasks ----
 var qDragging=false, qSuppressUntil=0, qSrc=null;
 function markQLive(){var el=document.getElementById('q-live');
   if(el) el.innerHTML='<span class="dot">●</span> live';}
 function queueSave(){
   var ul=document.getElementById('queue-list'); if(!ul) return;
   var order=[].map.call(ul.querySelectorAll('li.queued'),function(li){return li.getAttribute('data-tid');});
   fetch('/api/queue/reorder',{method:'POST',headers:{'Content-Type':'application/json'},
     body:JSON.stringify({order:order})}).catch(function(){});
 }
 function queueAttach(){
   var ul=document.getElementById('queue-list'); if(!ul) return;
   [].forEach.call(ul.querySelectorAll('li.queued'), function(li){
     li.addEventListener('dragstart', function(e){ qDragging=true; qSrc=li; li.classList.add('qdragging');
       if(e.dataTransfer){e.dataTransfer.effectAllowed='move';
         try{e.dataTransfer.setData('text/plain',li.getAttribute('data-tid'));}catch(_){}}});
     li.addEventListener('dragend', function(){ li.classList.remove('qdragging');
       [].forEach.call(ul.querySelectorAll('.qdragover'),function(x){x.classList.remove('qdragover');});
       qDragging=false; qSuppressUntil=Date.now()+2500; qSrc=null; queueSave(); });
     li.addEventListener('dragover', function(e){ e.preventDefault();
       if(!qSrc||li===qSrc||!li.classList.contains('queued')) return;
       var r=li.getBoundingClientRect(); var after=(e.clientY-r.top)/r.height>0.5;
       li.classList.add('qdragover');
       ul.insertBefore(qSrc, after?li.nextSibling:li); });
     li.addEventListener('dragleave', function(){ li.classList.remove('qdragover'); });
   });
 }
 var QMOVE='<button type="button" class="qmove" title="Move up" aria-label="Move up" onclick="queueMove(this,-1)">▲</button>'
   +'<button type="button" class="qmove" title="Move down" aria-label="Move down" onclick="queueMove(this,1)">▼</button>';
 function queueMove(btn, dir){
   // Touch-friendly reorder: swap with the neighbouring queued row, then save.
   var li=btn.closest('li.queued'), ul=li&&li.parentElement; if(!ul) return;
   var sib=dir<0?li.previousElementSibling:li.nextElementSibling;
   if(!sib||!sib.classList.contains('queued')) return;
   if(dir<0) ul.insertBefore(li,sib); else ul.insertBefore(sib,li);
   [].forEach.call(ul.querySelectorAll('li.queued .qpos'),function(s,i){s.textContent='#'+(i+1);});
   qSuppressUntil=Date.now()+2500; queueSave();
 }
 function renderQueue(list){
   var ul=document.getElementById('queue-list'); if(!ul) return;
   if(qDragging || Date.now()<qSuppressUntil){ markQLive(); return; }
   var items=list.filter(function(t){var s=''+t.state;
     return s.indexOf('running')===0 || s==='queued';});
   items.sort(function(a,b){
     var ar=(''+a.state).indexOf('running')===0?0:1, br=(''+b.state).indexOf('running')===0?0:1;
     return ar-br || (a.queue_position-b.queue_position);});
   var html=items.map(function(t){
     if((''+t.state).indexOf('running')===0)
       return '<li class="qrow running" data-tid="'+t.id+'"><span class="qgrip" style="visibility:hidden">⠿</span>'
         +'<a href="'+esc(t.href||('/task/'+t.id))+'">'+esc(t.title)+'</a>'
         +'<span class="st st-running" style="margin-left:auto">● running</span></li>';
     return '<li class="qrow queued" draggable="true" data-tid="'+t.id+'"><span class="qgrip" title="Drag to reorder">⠿</span>'
       +'<a href="'+esc(t.href||('/task/'+t.id))+'">'+esc(t.title)+'</a>'
       +'<span class="muted qpos" style="margin-left:auto">#'+t.queue_position+'</span>'+QMOVE+'</li>';
   }).join('');
   ul.innerHTML = html || '<li class="muted" style="border:0">Nothing running or queued.</li>';
   queueAttach(); markQLive();
 }
 // ---- Generic pager --------------------------------------------------------
 // Any <table data-pg="key" data-pg-noun="rule"> (or <ul>/<ol>) is paged in place:
 // rows outside the current page get `hidden`, and a .pager bar is inserted after
 // it. A <select data-pg-size="key"> (server helper _pg_ctl) picks the page size,
 // saved per key in localStorage. Header rows (<th>), single-cell colspan
 // placeholder rows and a lone .muted <li> are not counted; rows with class
 // `pg-out` (filtered away) are hidden and not counted. A MutationObserver
 // re-applies paging when a poller rewrites the rows, keeping the current page.
 var PG_DEFAULT=10, PG_LEGACY={tasks:'artexnx_tasks_pagesize', cand:'artexnx_cand_pagesize'};
 function pgGetSize(key){
   try{var v=localStorage.getItem('artexnx_pg_'+key);
     if(!v && PG_LEGACY[key]) v=localStorage.getItem(PG_LEGACY[key]);
     if(v) return v==='All'?'All':(parseInt(v,10)||PG_DEFAULT);}catch(e){}
   return PG_DEFAULT;
 }
 function pgRows(el){ return [].slice.call(el.tagName==='TABLE'?el.rows:el.children); }
 function pgItems(el){
   var all=pgRows(el);
   return all.filter(function(r){
     if(r.classList.contains('pg-out')) return false;
     if(el.tagName==='TABLE'){
       if(r.querySelector(':scope > th')) return false;
       if(r.cells.length===1 && r.cells[0].colSpan>1) return false;
     } else if(all.length===1 && r.classList.contains('muted')) return false;
     return true;
   });
 }
 function pgNavBtn(p,label,dis,cur){
   return '<button type="button" data-p="'+p+'"'+(dis?' disabled':'')+(cur?' class="cur"':'')+'>'+label+'</button>';
 }
 function pgApply(el){
   var key=el.getAttribute('data-pg'), size=pgGetSize(key);
   var items=pgItems(el), total=items.length;
   var pages=(size==='All')?1:Math.max(1,Math.ceil(total/size));
   var p=el._pgPage||1; if(p>pages) p=pages; if(p<1) p=1; el._pgPage=p;
   pgRows(el).forEach(function(r){ if(r.classList.contains('pg-out') && !r.hidden) r.hidden=true; });
   items.forEach(function(r,i){
     var show=(size==='All')||(i>=(p-1)*size && i<p*size);
     if(r.hidden===show) r.hidden=!show;
   });
   var nav=el._pgNav;
   if(!nav || !nav.isConnected){
     nav=document.createElement('div'); nav.className='pager';
     nav.addEventListener('click',function(e){
       var b=e.target.closest?e.target.closest('button[data-p]'):null;
       if(b && !b.disabled){ el._pgPage=parseInt(b.getAttribute('data-p'),10); pgApply(el); }
     });
     var a=(el.parentElement && el.parentElement.classList.contains('tscroll'))?el.parentElement:el;
     a.parentNode.insertBefore(nav, a.nextSibling); el._pgNav=nav;
   }
   if(total===0){ nav.innerHTML=''; nav.hidden=true; }
   else {
     nav.hidden=false;
     var noun=el.getAttribute('data-pg-noun')||'item';
     var h=pgNavBtn(p-1,'‹ Prev',p<=1);
     var win=4, from=Math.max(1,p-win), to=Math.min(pages,p+win);   // ~9 numbered buttons
     if(from>1){ h+=pgNavBtn(1,'1'); if(from>2) h+='<span class="muted">…</span>'; }
     for(var i=from;i<=to;i++) h+=pgNavBtn(i,''+i,false,i===p);
     if(to<pages){ if(to<pages-1) h+='<span class="muted">…</span>'; h+=pgNavBtn(pages,''+pages); }
     h+=pgNavBtn(p+1,'Next ›',p>=pages);
     h+='<span class="pinfo">'+total+' '+noun+(total===1?'':'s')+' · page '+p+' of '+pages+'</span>';
     nav.innerHTML=h;
   }
   try{ el.dispatchEvent(new CustomEvent('pgchange')); }catch(e){}
 }
 function pgSync(key){
   var v=String(pgGetSize(key));
   [].forEach.call(document.querySelectorAll('select[data-pg-size="'+key+'"]'),
     function(s){ s.value=v; });
 }
 function pgSetSize(key,v){
   try{ localStorage.setItem('artexnx_pg_'+key, v); }catch(e){}
   pgSync(key);
   [].forEach.call(document.querySelectorAll('[data-pg="'+key+'"]'),
     function(el){ el._pgPage=1; pgApply(el); });
 }
 function pgInit(el){
   if(el._pgInit) return; el._pgInit=true;
   pgSync(el.getAttribute('data-pg')); pgApply(el);
   try{ new MutationObserver(function(ms){
       for(var i=0;i<ms.length;i++){ if(ms[i].type==='childList'){ pgApply(el); return; } }
     }).observe(el,{childList:true,subtree:true}); }catch(e){}
 }
 function pgInitAll(){ [].forEach.call(document.querySelectorAll('[data-pg]'), pgInit); }
 // ---- Tasks table: ordering (paging is the generic pager) ----
 function sortTasks(list){
   return list.slice().sort(function(a,b){
     var ra=taskRank(a), rb=taskRank(b);
     if(ra!==rb) return ra-rb;
     if(ra===1) return a.queue_position-b.queue_position;      // queued: by position
     if(ra===2) return (b.updated_at||0)-(a.updated_at||0);    // done/etc: most recent first
     return 0;                                                 // running
   });
 }
 function taskRowHTML(t){
   return '<tr><td><a href="/task/'+t.id+'">'+esc(t.title)+'</a></td><td>'+stBadge(t.state)
     +(t.queue_position>0?' <span class="muted">#'+t.queue_position+'</span>':'')
     +'</td><td class="muted">'+esc(t.goal)+'</td></tr>';
 }
 function renderAllTasks(list){
   list=list.filter(function(t){return t.kind!=='retest';});
   var rows=sortTasks(list).map(taskRowHTML).join('');
   setHTML('tasks-body','<tr><th>Title</th><th>Status</th><th>Goal</th></tr>'
     +(rows||'<tr><td colspan=3 class="muted">No tasks.</td></tr>'));
   markLive();
 }
 // ---- Playbooks candidates: list, checkboxes, AJAX mass actions (generic pager) ----
 var candAll=[], candSel={};
 function nfmt(n){try{return (n||0).toLocaleString();}catch(e){return ''+(n||0);}}
 function candKey(c){return c.signature+'\u0001'+c.tool+'\u0001'+c.args_sig;}
 function markCandLive(){var el=document.getElementById('cand-live');
   if(el) el.innerHTML='<span class="dot">●</span> live';}
 function loadCandidates(){
   if(!document.getElementById('cand-body')) return;
   fetch('/api/playbooks/candidates',{headers:{'Accept':'application/json'}})
     .then(function(r){return r.json();})
     .then(function(d){candAll=d.candidates||[]; renderCandidates();}).catch(function(){});
 }
 function candVisible(){   // candidates on the page the pager is showing
   var body=document.getElementById('cand-body'); if(!body) return [];
   return [].filter.call(body.querySelectorAll('tr[data-idx]'),function(tr){return !tr.hidden;})
     .map(function(tr){return candAll[parseInt(tr.getAttribute('data-idx'),10)];});
 }
 function renderCandidates(){
   var body=document.getElementById('cand-body'); if(!body) return;
   if(candAll.length===0){
     body.innerHTML='<tr><td colspan=8 class="muted">No candidates yet. Run tasks in '
       +'suggest, assist or auto mode and recurring LLM decisions that no rule covers '
       +'will appear here.</td></tr>';
   } else {
     body.innerHTML=candAll.map(function(c,i){
       return '<tr data-idx="'+i+'">'
         +'<td><input type="checkbox" class="cand-cb" style="width:auto"></td>'
         +'<td><code>'+esc(c.signature)+'</code> → <b>'+esc(c.tool)+'</b>'
           +'<br><span class="muted" style="font-size:11px">'+esc(c.args_sig)+'</span>'
           +(c.promotable===false?'<br><span style="font-size:11px;color:var(--warn)">not promotable: '
             +esc(c.blocked_reason||'')+'</span>':'')+'</td>'
         +'<td>'+c.times_seen+'</td><td>'+c.distinct_targets+'</td>'
         +'<td>'+nfmt(c.avg_tokens)+'</td><td>'+nfmt(c.total_tokens)+'</td>'
         +'<td>'+c.yield_count+'× <span class="muted" style="font-size:11px">'+c.scope_blocks+' blocked</span></td>'
         +'<td>'+(c.promotable===false
             ?'<button class="btn sm cand-promote" disabled title="'+esc(c.blocked_reason||'')+'">promote</button> '
             :'<button class="btn sm cand-promote">promote</button> ')
           +'<button class="btn sm ghost cand-dismiss">dismiss</button></td></tr>';
     }).join('');
     [].forEach.call(body.querySelectorAll('tr[data-idx]'), function(tr){
       var c=candAll[parseInt(tr.getAttribute('data-idx'),10)];
       var cb=tr.querySelector('.cand-cb');
       if(cb){ cb.checked=!!candSel[candKey(c)];
         cb.addEventListener('change',function(){
           if(cb.checked) candSel[candKey(c)]=true; else delete candSel[candKey(c)];
           updateCandSelUI();});}
       var pb=tr.querySelector('.cand-promote');
       if(pb) pb.addEventListener('click',function(){candAction('promote',[c]);});
       var db2=tr.querySelector('.cand-dismiss');
       if(db2) db2.addEventListener('click',function(){candAction('dismiss',[c]);});
     });
   }
   var tbl=document.getElementById('cand-table');
   if(tbl){ pgInit(tbl); pgApply(tbl); }   // page now so select-all sees the right rows
   updateCandSelUI();
   markCandLive();
 }
 function candSelectAllPage(on){
   candVisible().forEach(function(c){ if(on) candSel[candKey(c)]=true; else delete candSel[candKey(c)]; });
   renderCandidates();
 }
 function updateCandSelUI(){
   var n=Object.keys(candSel).length;
   var pb=document.getElementById('cand-promote-sel'), db2=document.getElementById('cand-dismiss-sel');
   if(pb) pb.disabled=(n===0); if(db2) db2.disabled=(n===0);
   var info=document.getElementById('cand-selinfo'); if(info) info.textContent=n?(n+' selected'):'';
   var vis=candVisible(), sa=document.getElementById('cand-selall');
   if(sa) sa.checked=(vis.length>0 && vis.every(function(c){return candSel[candKey(c)];}));
 }
 function candAction(action, items){
   if(!items||!items.length) return;
   fetch('/api/playbooks/candidates/action',{method:'POST',
     headers:{'Content-Type':'application/json'},
     body:JSON.stringify({action:action, items:items.map(function(c){
       return {signature:c.signature, tool:c.tool, args_sig:c.args_sig};})})})
     .then(function(r){return r.json();})
     .then(function(d){ items.forEach(function(c){delete candSel[candKey(c)];});
       var info=document.getElementById('cand-selinfo');
       if(info && d && d.errors && d.errors.length) info.textContent=d.errors.join(' · ');
       loadCandidates(); })
     .catch(function(){});
 }
 function candActionSelected(action){
   var keys={}; Object.keys(candSel).forEach(function(k){keys[k]=true;});
   candAction(action, candAll.filter(function(c){return keys[candKey(c)];}));
 }
 function renderFindings(list){
   var rows=list.map(function(f){
     return '<tr><td>'+pill(f.severity,'sev-'+f.severity)+'</td><td>'+fdLink(f)+'</td><td>'
       +'<span class="pill" data-fid-status="'+esc(f.id)+'">'+esc(f.status)+'</span></td>'
       +'<td class="muted">'+esc(f.evidence)+'</td></tr>';}).join('');
   setHTML('findings-body','<tr><th>Sev</th><th>Title</th><th>Status</th><th>Evidence</th></tr>'
     +(rows||'<tr><td colspan=4 class="muted">none</td></tr>'));
   markLive();
 }
 function renderLogs(d){
   var pre=document.getElementById('log-view');
   if(pre){
     var atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
     pre.textContent = d.tail || '(log is empty)';
     if(atBottom) pre.scrollTop = pre.scrollHeight;  // follow the tail
   }
   markLive();
 }
 function pollOnce(){
   if(!POLL) return;
   var url = POLL.type==='task' ? '/api/task/'+POLL.id
           : POLL.type==='findings' ? '/api/findings'
           : POLL.type==='logs' ? '/api/logs' : '/api/tasks';
   fetch(url,{headers:{'Accept':'application/json'}}).then(function(r){
     if(!r.ok) throw 0; return r.json();
   }).then(function(d){
     if(POLL.type==='task') renderTask(d);
     else if(POLL.type==='findings') renderFindings(d);
     else if(POLL.type==='logs') renderLogs(d);
     else if(POLL.type==='tasks'){ renderAllTasks(d); renderQueue(d); }
     else if(POLL.type==='target') renderTaskRows(d,'target-tasks-body',POLL.id);
   }).catch(function(){});
 }
 pgInitAll();   // page every [data-pg] table/list on this page
 (function(){ var t=document.getElementById('cand-table');   // select-all follows the page
   if(t) t.addEventListener('pgchange', updateCandSelUI); })();
 loadCandidates();   // Playbooks page: load suggestions (no-op elsewhere)
 queueAttach();   // wire drag handlers on the server-rendered queue before first poll
 if(POLL){ pollOnce(); setInterval(pollOnce, 3000); }
</script>
</body></html>
"""


def _active_tab() -> str:
    p = request.path
    if p.startswith("/tasks") or p.startswith("/task/") or p == "/task/create":
        return "tasks"
    if p.startswith("/findings") or p.startswith("/finding/"):
        return "findings"
    if p.startswith("/reports"):
        return "reports"
    if p.startswith("/playbooks"):
        return "playbooks"
    if p.startswith(("/bounty", "/api/bounty")):
        return "bounty"
    if p.startswith("/logs") or p.startswith("/api/logs"):
        return "logs"
    if p.startswith("/help"):
        return "help"
    if p.startswith("/settings"):
        return "settings"
    if p == "/" or p.startswith("/target"):
        return "targets"
    return ""


_PG_SIZES = ("5", "10", "15", "20", "25", "50", "100", "All")


def _pg_ctl(key: str) -> str:
    """'Show N per page' picker for every table/list tagged data-pg="<key>" on the
    page (generic pager in BASE). Goes in the card's <h2>; the JS restores the
    viewer's saved size for that key on load."""
    opts = "".join(f"<option value='{v}'{' selected' if v == '10' else ''}>{v}</option>"
                   for v in _PG_SIZES)
    return (f"<span class='pgctl'>Show <select data-pg-size='{key}' "
            f"onchange=\"pgSetSize('{key}',this.value)\">{opts}</select> per page</span>")


def _pg(key: str, noun: str) -> str:
    """Attributes that put a table/list on the generic pager."""
    return f" data-pg='{key}' data-pg-noun='{noun}'"


def page(body, poll=None):
    """poll: None, or a dict like {"type":"task","id":tid} / {"type":"tasks"} /
    {"type":"findings"} / {"type":"target","id":company_id}."""
    import json as _json
    return render_template_string(
        BASE, body=body, agent=CFG["agent_url"], version=get_version(),
        pending_approvals=_pending_approval_count(),
        update_available=_update_available(),
        active=_active_tab(),
        structural_css=STRUCTURAL_CSS,
        default_theme=(DEFAULT_THEME if DEFAULT_THEME in list_themes() else
                       (list_themes()[0] if list_themes() else "dark")),
        themes_json=_json.dumps(list_themes()),
        poll_json=_json.dumps(poll))


@app.route("/themes/<name>.css")
def theme_css(name):
    # name is validated against the listed themes, so no path traversal.
    if name not in list_themes():
        return Response("/* unknown theme */", status=404, mimetype="text/css")
    with open(os.path.join(THEME_DIR, name + ".css")) as f:
        return Response(f.read(), mimetype="text/css",
                        headers={"Cache-Control": "no-cache"})


@app.route("/")
def index():
    db = g()
    companies = db.list_companies()
    rows = "".join(
        f"<tr><td><a href='{url_for('target', cid=c['id'])}'>{_html_escape(c['name'])}</a></td>"
        f"<td class='muted'>{c['id'][:8]}</td>"
        f"<td><form method='get' action='{url_for('export_target', cid=c['id'])}' style='display:inline'>"
        f"<label class='muted' style='display:inline' title='Also include packet captures (pcap + TLS keys); they can be large'>"
        f"<input type='checkbox' name='captures' value='1' style='width:auto'> captures</label> "
        f"<button class='btn sm ghost' title='Download a full plaintext export of this target'>export</button></form>"
        f" <form method='post' action='{url_for('delete_target', cid=c['id'])}' "
        f"style='display:inline' onsubmit=\"return confirm('Delete target &quot;{_html_escape(c['name'])}&quot; and ALL its data? This cannot be undone.');\">"
        f"<button class='btn sm ghost' title='Delete this target and all its data'>delete</button>"
        f"</form></td></tr>" for c in companies) or \
        "<tr><td colspan=3 class='muted'>No targets yet.</td></tr>"
    body = f"""
    <div class="card"><h2>Targets / Engagements {_pg_ctl('targets')}</h2>
      <table{_pg('targets', 'target')}><tr><th>Name</th><th>ID</th><th></th></tr>{rows}</table>
      <div class="muted" style="margin-top:6px">Each target's data, scans, scan
        logs, evidence and reports are stored in its own segregated folder.
        <b>Export</b> downloads a complete plaintext bundle; <b>delete</b> removes
        the target and all of its data.</div>
    </div>
    <div class="card"><h2>New target</h2>
      <form method="post" action="{url_for('create_target')}" class="inline">
        <div style="flex:1"><label>Name</label><input name="name" required placeholder="Acme Corp"></div>
        <button>Create</button>
      </form>
    </div>
    <div class="card"><h2>Import target</h2>
      <form method="post" action="{url_for('import_target')}" enctype="multipart/form-data" class="inline">
        <div style="flex:1"><label>Export bundle (.tar.gz or data.json)</label>
          <input type="file" name="bundle" accept=".gz,.tgz,.json" required></div>
        <button class="btn ghost">Import</button>
      </form>
      <div class="muted" style="margin-top:6px">Imported as a new, separate target
        (IDs are remapped; the original is never touched).</div>
    </div>"""
    return page(body)


@app.route("/target/create", methods=["POST"])
def create_target():
    try:
        cid = svc_create_target(request.form.get("name", ""))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("index"))
    flash("Target created.")
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/export")
def export_target(cid):
    try:
        name, blob = svc_export_target(cid, request.args.get("captures") == "1")
    except ServiceError as e:
        flash(str(e))
        return redirect(url_for("index") if e.status == 404 else url_for("target", cid=cid))
    return Response(blob, mimetype="application/gzip",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/target/import", methods=["POST"])
def import_target():
    f = request.files.get("bundle")
    if not f or not f.filename:
        flash("No file selected."); return redirect(url_for("index"))
    try:
        new_cid = svc_import_target(f.read())
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("index"))
    flash("Target imported (data, scans, evidence and reports).")
    return redirect(url_for("target", cid=new_cid))


@app.route("/target/<cid>/delete", methods=["POST"])
def delete_target(cid):
    # Confirmation is handled by the browser's confirm() dialog on the delete button.
    try:
        comp = svc_delete_target(cid)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("index"))
    flash(f"Target '{comp['name']}' and all its data were deleted.")
    return redirect(url_for("index"))


@app.route("/target/<cid>")
def target(cid):
    db = g()
    company = next((c for c in db.list_companies() if c["id"] == cid), None)
    if not company:
        flash("No such target."); return redirect(url_for("index"))
    scope = db.list_scope(cid)
    assets = db.list_assets(cid)
    tasks = db.list_tasks(cid)

    import scope as _scope
    scope_rows = "".join(
        f"<tr><td><span class='pill'>{s['kind']}</span></td>"
        f"<td>{_html_escape(s['value'])} "
        f"<span class='muted' style='font-size:11px'>({_scope.classify(s['value'])})</span></td>"
        f"<td><form method='post' action='{url_for('del_scope', sid=s['id'], cid=cid)}'>"
        f"<button class='btn sm ghost'>x</button></form></td></tr>" for s in scope) or \
        "<tr><td colspan=3 class='muted'>No scope rules — nothing will be explored until you add an include.</td></tr>"

    asset_rows = "".join(
        f"<tr><td class='muted'>{_html_escape(a['kind'])}</td><td>{_html_escape(a['value'])}</td>"
        f"<td><form method='post' action='{url_for('exclude_asset', cid=cid)}'>"
        f"<input type='hidden' name='value' value=\"{_html_escape(a['value'])}\">"
        f"<button class='btn sm ghost' title='Add this asset's host to the scope "
        f"exclusions'>exclude</button></form></td></tr>" for a in assets) or \
        "<tr><td colspan=3 class='muted'>No seed assets.</td></tr>"

    task_rows = "".join(
        f"<tr><td><a href='{url_for('task_view', tid=t['id'])}'>{_html_escape(t['title'])}</a></td>"
        f"<td>{status_badge(_task_state(t))}</td>"
        f"<td class='muted'>{_html_escape(t['goal'][:60])}</td></tr>" for t in tasks) or \
        "<tr><td colspan=3 class='muted'>No tasks.</td></tr>"

    comp = db.get_company(cid)
    contacts = db.list_contacts(cid)
    logo_uri = branding.data_uri(comp.get("logo_path", ""), comp.get("logo_mime", ""))
    logo_html = (f"<img src='{url_for('company_logo', cid=cid)}' alt='logo' "
                 f"style='max-height:48px;max-width:160px;border-radius:6px'>"
                 if logo_uri else "<span class='muted'>no logo</span>")

    contact_cards = ""
    for ct in contacts:
        method_rows = "".join(
            f"<tr><td class='muted'>{_html_escape(m['kind'])}</td>"
            f"<td>{_html_escape(m['value'])}</td>"
            f"<td>{'<span class=pill>preferred</span>' if m['preferred'] else ''}</td>"
            f"<td>"
            + ("" if m['preferred'] else
               f"<form method='post' action='{url_for('method_preferred', mid=m['id'], cid=cid)}' style='display:inline'>"
               f"<button class='btn sm ghost' title='Make preferred'>★</button></form> ")
            + f"<form method='post' action='{url_for('method_del', mid=m['id'], cid=cid)}' style='display:inline'>"
              f"<button class='btn sm ghost'>x</button></form></td></tr>"
            for m in ct["methods"]) or "<tr><td colspan=4 class='muted'>no contact methods yet</td></tr>"
        primary_badge = " <span class='pill'>primary</span>" if ct["is_primary"] else ""
        contact_cards += f"""
      <div class="card" style="background:var(--input-bg)">
        <div class="inline" style="justify-content:space-between">
          <div><b>{_html_escape(ct['name'])}</b>{primary_badge}
            {f"<span class='muted'> — {_html_escape(ct['role'])}</span>" if ct['role'] else ""}</div>
          <form method="post" action="{url_for('contact_del', contact_id=ct['id'], cid=cid)}">
            <button class="btn sm ghost">remove contact</button></form>
        </div>
        <form method="post" action="{url_for('contact_edit', contact_id=ct['id'], cid=cid)}"
              class="inline" style="margin-top:8px">
          <div><label>Name</label><input name="name" value="{_html_escape(ct['name'])}"></div>
          <div><label>Role</label><input name="role" value="{_html_escape(ct['role'])}"></div>
          <div style="max-width:120px"><label>Primary</label>
            <select name="is_primary"><option value="0"{'' if ct['is_primary'] else ' selected'}>no</option>
              <option value="1"{' selected' if ct['is_primary'] else ''}>yes</option></select></div>
          <button class="btn ghost sm">Save</button>
        </form>
        <table style="margin-top:8px"><tr><th>Method</th><th>Value</th><th></th><th></th></tr>
          {method_rows}</table>
        <form method="post" action="{url_for('method_add', contact_id=ct['id'], cid=cid)}"
              class="inline" style="margin-top:6px">
          <div style="max-width:140px"><label>Method</label>
            <select name="kind"><option>email</option><option>phone</option>
              <option>slack</option><option>signal</option><option>teams</option>
              <option>other</option></select></div>
          <div><label>Value</label><input name="value" required placeholder="jane@client.test"></div>
          <div style="max-width:120px"><label>Preferred</label>
            <select name="preferred"><option value="0">no</option><option value="1">yes</option></select></div>
          <button class="btn sm">Add method</button>
        </form>
      </div>"""

    eff_auto = uisettings.resolve_automation(
        uisettings.load_settings(CFG), db.get_playbook_overrides(cid))
    has_override = bool(db.get_playbook_overrides(cid))
    all_packs = playbooks.list_pack_names(CFG)
    inherit_note = ("<span class='pill'>overriding global</span>" if has_override
                    else "<span class='muted'>inheriting global defaults</span>")
    automation_card = f"""
    <div class="card"><h2>Automation / Playbooks
      <span class="hint" title="{TIP['pb_automation']}">?</span> {inherit_note}</h2>
      <div class="muted">Controls how much the deterministic playbook engine drives
        this engagement's runs. Inherits the <a href="{url_for('playbooks_page')}">global
        defaults</a> unless you save an override here.</div>
      <form method="post" action="{url_for('target_automation', cid=cid)}" style="margin-top:8px">
        {_automation_fields(eff_auto, all_packs)}
        <div style="margin-top:12px"><button name="action" value="save">Save override</button>
          <button class="btn ghost sm" name="action" value="reset" style="margin-left:8px"
            onclick="return confirm('Clear this target\\'s override and inherit global defaults?')"
            >Reset to global</button></div>
      </form>
    </div>"""

    body = f"""
    <div class="card inline" style="justify-content:space-between">
      <h2 style="margin:0">{company['name']}</h2>
      <form method="post" action="{url_for('rename_target', cid=cid)}" class="inline">
        <div><label>Rename</label><input name="name" value="{company['name']}"></div>
        <button class="btn ghost sm">Save</button>
      </form>
    </div>

    <div class="card"><h2>Client details</h2>
      <div class="inline" style="gap:20px;align-items:center;margin-bottom:10px">
        <div>{logo_html}</div>
        <form method="post" action="{url_for('upload_logo', cid=cid)}"
              enctype="multipart/form-data" class="inline">
          <div><label>Client logo (PNG/JPG/SVG, ≤2 MB)</label>
            <input type="file" name="logo" accept="image/*" required></div>
          <button class="btn ghost sm">Upload</button>
        </form>
      </div>
      <form method="post" action="{url_for('set_client', cid=cid)}" class="inline">
        <div><label>Client name (appears on reports)</label>
          <input name="client_name" value="{_html_escape(comp.get('client_name',''))}"
            placeholder="Acme Corporation"></div>
        <button class="btn ghost sm">Save</button>
      </form>
    </div>

    <div class="card"><h2>Contacts</h2>
      {contact_cards or "<div class='muted'>No contacts yet.</div>"}
      <form method="post" action="{url_for('contact_add', cid=cid)}" class="inline" style="margin-top:10px">
        <div><label>Name</label><input name="name" required placeholder="Jane Doe"></div>
        <div><label>Role</label><input name="role" placeholder="Security Lead"></div>
        <div style="max-width:120px"><label>Primary</label>
          <select name="is_primary"><option value="0">no</option><option value="1">yes</option></select></div>
        <button>Add contact</button>
      </form>
    </div>

    <div class="card"><h2>Scope <span class="hint" title="{TIP['scope']}">?</span> {_pg_ctl('scope')}</h2>
      <table{_pg('scope', 'rule')}><tr><th>Kind</th><th>Value</th><th></th></tr>{scope_rows}</table>
      <form method="post" action="{url_for('add_scope', cid=cid)}" class="inline" style="margin-top:10px">
        <div style="max-width:140px"><label>Kind</label>
          <select name="kind"><option value="include">include</option><option value="exclude">exclude</option></select></div>
        <div><label>Value (domain / *.wildcard / CIDR)</label><input name="value" required placeholder="*.acme.test"></div>
        <button>Add</button>
      </form>
      <form method="post" action="{url_for('import_scope', cid=cid)}" enctype="multipart/form-data"
            class="inline" style="margin-top:10px;border-top:1px solid var(--line);padding-top:10px">
        <div style="max-width:160px"><label>Import a list <span class="hint" title="{TIP['scope_import']}">?</span></label>
          <input type="file" name="file" accept=".txt,.csv,.list,text/plain" required></div>
        <div style="max-width:160px"><label>Default kind</label>
          <select name="kind"><option value="include">include</option><option value="exclude">exclude</option></select></div>
        <button class="btn ghost">Import list</button>
      </form>
      <div class="muted" style="margin-top:4px;font-size:12px">One entry per line (or
        comma/space separated). Blank lines and <code>#</code> comments are ignored.
        A line or token may start with <code>+</code>/<code>include</code> or
        <code>-</code>/<code>exclude</code> to override the default kind.</div>
    </div>

    <div class="card"><h2>Seed assets <span class="hint" title="{TIP['assets']}">?</span> {_pg_ctl('assets')}</h2>
      <table{_pg('assets', 'asset')}><tr><th>Kind</th><th>Value</th><th></th></tr>{asset_rows}</table>
      <form method="post" action="{url_for('add_asset', cid=cid)}" class="inline" style="margin-top:10px">
        <div style="max-width:160px"><label>Kind</label>
          <select name="kind">
            <option>root_domain</option><option>subdomain</option><option>ip</option>
            <option>service</option><option>app</option><option>endpoint</option></select></div>
        <div><label>Value</label><input name="value" required placeholder="acme.test"></div>
        <button>Add</button>
      </form>
    </div>

    <div class="card"><h2>Findings <span class="hint" title="{TIP['findings']}">?</span></h2>
      {findings_table(request.args, fixed={"company_id": [cid]}, hide=("target",))}</div>
    <div class="card"><h2>Tasks
      <span class="hint" title="{TIP['status']}">?</span>
      <span id="live-dot" class="live" style="margin-left:10px"></span> {_pg_ctl('target-tasks')}</h2>
      <table id="target-tasks-body"{_pg('target-tasks', 'task')}><tr><th>Title</th><th>Status</th><th>Goal</th></tr>{task_rows}</table>
      <form method="post" action="{url_for('add_task', cid=cid)}" style="margin-top:10px">
        <div class="row">
          <div><label>Title</label><input name="title" required placeholder="External recon"></div>
          <div style="max-width:140px"><label>Budget turns
            <span class="hint" title="{TIP['budget_turns']}">?</span></label>
            <input name="budget_turns" value="40"></div>
        </div>
        <label>Goal <span class="hint" title="{TIP['goal']}">?</span></label>
        <input name="goal" required placeholder="Find and prove one web vulnerability on acme.test">
        <div style="margin-top:10px"><button>Create task</button></div>
        <div class="muted" style="margin-top:6px">You can create and start tasks any
          time — if a run is already in progress, new ones are queued.</div>
      </form>
    </div>
    {automation_card}
    <p><a href="{url_for('index')}">&larr; all targets</a></p>
    """
    return page(body, poll={"type": "target", "id": cid})


@app.route("/target/<cid>/automation", methods=["POST"])
def target_automation(cid):
    db = g()
    if not db.get_company(cid):
        flash("No such target."); return redirect(url_for("index"))
    if request.form.get("action") == "reset":
        db.set_playbook_overrides(cid, {})
        flash("Automation reset to global defaults.")
    else:
        overrides = _parse_automation_form(request.form, playbooks.list_pack_names(CFG))
        db.set_playbook_overrides(cid, overrides)
        flash("Automation override saved for this target.")
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/rename", methods=["POST"])
def rename_target(cid):
    try:
        svc_rename_target(cid, request.form.get("name", ""))
        flash("Renamed.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/scope/add", methods=["POST"])
def add_scope(cid):
    g().add_scope(cid, request.form["kind"], request.form["value"])
    return redirect(url_for("target", cid=cid))


def _parse_scope_list(text: str, default_kind: str):
    """Parse an uploaded scope list into [(kind, value), ...].

    One entry per line, or comma/space separated. Blank lines and '#' comments
    are ignored. A line or token may start with + / include (→ include) or
    - / exclude (→ exclude) to override the default kind."""
    import re as _re
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line_kind = default_kind
        low = line.lower()
        if low.startswith("include ") or low.startswith("include\t"):
            line_kind, line = "include", line.split(None, 1)[1]
        elif low.startswith("exclude ") or low.startswith("exclude\t"):
            line_kind, line = "exclude", line.split(None, 1)[1]
        for tok in _re.split(r"[\s,]+", line):
            tok = tok.strip()
            if not tok:
                continue
            kind = line_kind
            if tok[0] == "+":
                kind, tok = "include", tok[1:]
            elif tok[0] == "-":
                kind, tok = "exclude", tok[1:]
            tok = tok.strip()
            if tok:
                out.append((kind, tok))
    return out


@app.route("/target/<cid>/scope/import", methods=["POST"])
def import_scope(cid):
    f = request.files.get("file")
    if not f or not f.filename:
        flash("No file selected."); return redirect(url_for("target", cid=cid))
    try:
        text = f.read(2_000_000).decode("utf-8", errors="replace")   # cap ~2 MB
    except Exception:  # noqa: BLE001
        flash("Could not read the file."); return redirect(url_for("target", cid=cid))
    try:
        flash(svc_import_scope(cid, text, request.form.get("kind", "include"))["message"])
    except ServiceError as e:
        flash(str(e))
        if e.status == 404:
            return redirect(url_for("index"))
    return redirect(url_for("target", cid=cid))


@app.route("/scope/<sid>/del/<cid>", methods=["POST"])
def del_scope(sid, cid):
    g().delete_scope(sid)
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/asset/add", methods=["POST"])
def add_asset(cid):
    g().upsert_asset(cid, request.form["kind"], request.form["value"])
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/asset/exclude", methods=["POST"])
def exclude_asset(cid):
    import scope as _scope
    raw = (request.form.get("value") or "").strip()
    # Store the asset value EXACTLY. A URL asset becomes a URL exclusion (only
    # that URL/sub-path is blocked); a host/ip/cidr becomes a host-level one.
    if raw:
        g().add_scope(cid, "exclude", raw)
        flash(f"Excluded '{raw}' ({_scope.classify(raw)}-level) from scope.")
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/client", methods=["POST"])
def set_client(cid):
    g().set_company_details(cid, client_name=(request.form.get("client_name") or "").strip())
    flash("Client details saved.")
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/logo", methods=["POST"])
def upload_logo(cid):
    f = request.files.get("logo")
    if not f or not f.filename:
        flash("No file selected."); return redirect(url_for("target", cid=cid))
    try:
        svc_set_target_logo(cid, f.filename, f.read())
        flash("Logo uploaded.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/logo.img")
def company_logo(cid):
    comp = g().get_company(cid)
    if not comp or not comp.get("logo_path") or not os.path.exists(comp["logo_path"]):
        return Response(status=404)
    with open(comp["logo_path"], "rb") as fh:
        return Response(fh.read(), mimetype=comp.get("logo_mime") or "image/png")


@app.route("/target/<cid>/contact/add", methods=["POST"])
def contact_add(cid):
    name = (request.form.get("name") or "").strip()
    if name:
        g().add_contact(cid, name, (request.form.get("role") or "").strip(),
                        request.form.get("is_primary") == "1")
        flash("Contact added.")
    return redirect(url_for("target", cid=cid))


@app.route("/contact/<contact_id>/edit/<cid>", methods=["POST"])
def contact_edit(contact_id, cid):
    g().update_contact(contact_id, name=(request.form.get("name") or "").strip(),
                       role=(request.form.get("role") or "").strip(),
                       is_primary=request.form.get("is_primary") == "1")
    flash("Contact updated.")
    return redirect(url_for("target", cid=cid))


@app.route("/contact/<contact_id>/del/<cid>", methods=["POST"])
def contact_del(contact_id, cid):
    g().delete_contact(contact_id)
    flash("Contact removed.")
    return redirect(url_for("target", cid=cid))


@app.route("/contact/<contact_id>/method/add/<cid>", methods=["POST"])
def method_add(contact_id, cid):
    value = (request.form.get("value") or "").strip()
    if value:
        g().add_contact_method(contact_id, (request.form.get("kind") or "other").strip(),
                               value, request.form.get("preferred") == "1")
    return redirect(url_for("target", cid=cid))


@app.route("/method/<mid>/preferred/<cid>", methods=["POST"])
def method_preferred(mid, cid):
    g().set_preferred_method(mid)
    return redirect(url_for("target", cid=cid))


@app.route("/method/<mid>/del/<cid>", methods=["POST"])
def method_del(mid, cid):
    g().delete_contact_method(mid)
    return redirect(url_for("target", cid=cid))


@app.route("/target/<cid>/task/add", methods=["POST"])
def add_task(cid):
    try:
        r = svc_create_task(cid, request.form.get("title", ""), request.form.get("goal", ""),
                            request.form.get("budget_turns", "40"))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("index"))
    _flash_new_task(r["started"], r["queue_position"])
    return redirect(url_for("task_view", tid=r["id"]))


# Up/down buttons for reordering queued tasks on touch screens, where HTML5
# drag-and-drop doesn't fire. CSS shows them only on (hover:none)/(pointer:coarse).
# Keep in sync with QMOVE in BASE.
_QMOVE_HTML = ("<button type='button' class='qmove' title='Move up' aria-label='Move up' "
               "onclick='queueMove(this,-1)'>▲</button>"
               "<button type='button' class='qmove' title='Move down' aria-label='Move down' "
               "onclick='queueMove(this,1)'>▼</button>")


def _queue_li(item: dict) -> str:
    if item["state"] == "running":
        return (f"<li class='qrow running' data-tid='{item['id']}'>"
                f"<span class='qgrip' style='visibility:hidden'>⠿</span>"
                f"<a href='{_html_escape(item['href'])}'>{_html_escape(item['title'])}</a>"
                f"<span class='st st-running' style='margin-left:auto'>● running</span></li>")
    return (f"<li class='qrow queued' draggable='true' data-tid='{item['id']}'>"
            f"<span class='qgrip' title='Drag to reorder'>⠿</span>"
            f"<a href='{_html_escape(item['href'])}'>{_html_escape(item['title'])}</a>"
            f"<span class='muted qpos' style='margin-left:auto'>#{item['pos']}</span>"
            f"{_QMOVE_HTML}</li>")


def _render_queue_card(db) -> str:
    items = _queue_items(db)
    inner = "".join(_queue_li(i) for i in items) or \
        "<li class='muted' style='border:0'>Nothing running or queued.</li>"
    return (f"<div class='card'><h2>Run queue "
            f"<span class='hint' title=\"{TIP['queue']}\">?</span>"
            f"<span id='q-live' class='live' style='margin-left:10px'></span></h2>"
            f"<ul id='queue-list' class='queue'>{inner}</ul>"
            f"<div class='muted' style='font-size:12px'>Runs are serialized — one at a "
            f"time. Drag a queued task (or tap ▲/▼ on a touch screen) to move it forward or back in line.</div></div>")


@app.route("/tasks")
def tasks():
    db = g()
    rows = "".join(
        f"<tr><td><a href='{url_for('task_view', tid=t['id'])}'>{_html_escape(t['title'])}</a></td>"
        f"<td>{status_badge(_task_state(t))}</td>"
        f"<td class='muted'>{_html_escape(t['goal'][:70])}</td></tr>"
        for t in sorted(db.list_tasks(), key=_task_sort_key)) or \
        "<tr><td colspan=3 class='muted'>No tasks.</td></tr>"

    companies = db.list_companies()
    if companies:
        opts = "".join(f"<option value='{c['id']}'>{_html_escape(c['name'])}</option>"
                       for c in companies)
        new_form = f"""
      <form method="post" action="{url_for('create_task')}" style="margin-top:12px">
        <div class="row">
          <div style="max-width:220px"><label>Target</label>
            <select name="company_id">{opts}</select></div>
          <div><label>Title</label><input name="title" required placeholder="External recon"></div>
          <div style="max-width:140px"><label>Budget turns
            <span class="hint" title="{TIP['budget_turns']}">?</span></label>
            <input name="budget_turns" value="40"></div>
        </div>
        <label>Goal <span class="hint" title="{TIP['goal']}">?</span></label>
        <input name="goal" required placeholder="Find and prove one web vulnerability">
        <div style="margin-top:10px"><button>Create task</button></div>
      </form>"""
    else:
        new_form = (f"<div class='muted' style='margin-top:10px'>Create a "
                    f"<a href='{url_for('index')}'>target</a> first, then you can add tasks here.</div>")

    return page(_render_queue_card(db)
                + f"<div class='card'><h2>All tasks "
                f"<span class='hint' title=\"{TIP['status']}\">?</span>"
                f"<span id='live-dot' class='live' style='margin-left:10px'></span>"
                f" {_pg_ctl('tasks')}</h2>"
                f"<table id='tasks-body'{_pg('tasks', 'task')}><tr><th>Title</th><th>Status</th><th>Goal</th></tr>"
                f"{rows}</table></div>"
                f"<div class='card'><h2>New task</h2>{new_form}</div>",
                poll={"type": "tasks"})


@app.route("/task/create", methods=["POST"])
def create_task():
    try:
        r = svc_create_task(request.form.get("company_id", ""), request.form.get("title"),
                            request.form.get("goal"), request.form.get("budget_turns", "40"))
    except ServiceError:
        flash("Choose a valid target."); return redirect(url_for("tasks"))
    _flash_new_task(r["started"], r["queue_position"])
    return redirect(url_for("task_view", tid=r["id"]))


@app.route("/task/<tid>")
def task_view(tid):
    db = g()
    t = db.get_task(tid)
    if not t:
        flash("No such task."); return redirect(url_for("tasks"))
    state = _task_state(t)
    intents = db.list_intents(tid)
    facts = db.list_facts(tid)

    intent_rows = "".join(
        f"<tr><td>{_html_escape(i['summary'])}</td><td><span class='pill'>{_html_escape(i['status'])}</span></td></tr>"
        for i in intents) or "<tr><td colspan=2 class='muted'>none yet</td></tr>"
    fact_rows = "".join(f"<li>{_html_escape(f['summary'])}</li>" for f in facts[-30:]) or \
        "<li class='muted'>none yet</li>"

    health = _task_health(t)
    has_progress = (t["status"] in ("done", "capped", "failed", "interrupted", "wrapup")
                    or bool(intents) or bool(facts))
    if has_progress:
        # Restart = continue where it left off (re-queues in-flight intents).
        run_form = (f"<form method='post' action='{url_for('restart_task', tid=tid)}'>"
                    f"<button title='Re-queues any in-flight intents and continues "
                    f"from the current graph state'>Restart / continue</button></form>")
    else:
        run_form = (f"<form method='post' action='{url_for('run_task', tid=tid)}'>"
                    f"<button>Run engine</button></form>")
    if state == "running":
        run_area = "<span class='pill'>running…</span>"
    elif state == "queued":
        run_area = f"<span class='pill'>queued (position {_queue_position(tid)})</span>"
    else:
        run_area = run_form

    tmpl_opts = "".join(f"<option value='{t}'>{t}</option>" for t in reports.list_templates())
    report_card = f"""
    <div class="card"><h2>Report
      <span class="hint" title="{TIP['report']}">?</span></h2>
      <form method="get" action="{url_for('report', tid=tid)}" class="inline" target="_blank">
        <div style="max-width:220px"><label>Template</label>
          <select name="template">{tmpl_opts}</select></div>
        <div style="max-width:140px"><label>Format</label>
          <select name="fmt"><option value="html">HTML (view)</option>
            <option value="pdf">PDF (download)</option>
            <option value="md">Markdown (download)</option></select></div>
        <button class="btn">Generate</button>
      </form>
      <div class="muted" style="margin-top:6px">Edit templates in
        <code>harness/report_templates/</code>.</div>
    </div>"""

    approvals = [_ser_approval(a) for a in db.list_approvals(tid, limit=50)]
    n_pending = sum(1 for a in approvals if a["status"] == "pending")
    approvals_card = (
        f"<div class='card' id='approvals-card'><h2>Tool calls awaiting approval "
        f"<span class='hint' title=\"{TIP['approve_tool_calls']}\">?</span> "
        f"<span id='approvals-count' class='pill'>{n_pending}</span></h2>"
        f"<table id='approvals-body'>{_approvals_html(tid, approvals)}</table></div>"
        if approvals or uisettings.load_settings(CFG)["approve_tool_calls"] != "off" else "")
    backends = db.llm_backend_summary(tid)
    backends_html = ("<div class='muted' style='font-size:11px'>reasoner: " + ", ".join(
        f"{_html_escape(b['backend'])} ×{b['calls']}" for b in backends) + "</div>"
        if backends else "")
    # runBtnHTML is used by the live poller to restore the Run button when idle.
    run_btn_js = json.dumps(run_form)

    body = f"""
    <script>var runBtnHTML = {run_btn_js};</script>
    <div class="card inline" style="justify-content:space-between">
      <div><h2 style="margin:0">{_html_escape(t['title'])}</h2>
        <div class="muted">{_html_escape(t['goal'])}</div></div>
      <div style="text-align:right"><div id="run-area">{run_area}</div>
        <div class="muted" style="margin-top:6px">status: <b id="task-status">{state}</b>
        <span id="task-stall" style="color:var(--warn)">{' ⚠ possibly stalled' if health['stalled'] else ''}</span>
        <span id="task-queuepos"></span> ·
        turns <span id="task-turns" title="{TIP['turns']}">{t['spent_turns']}/{t['budget_turns']}</span>
        <span class="hint" title="{TIP['turns']}">?</span>
        <span id="live-dot" class="live" style="margin-left:8px"></span></div>
        {backends_html}
        <div class="muted" id="task-activity" style="font-size:11px">{(_finished_info(t, state)[1] if _finished_info(t, state)[0] else f"last activity {health['last_activity_age']}s ago")}</div></div>
    </div>
    {approvals_card}
    <div class="card"><h2>Intents <span class="muted" style="font-weight:400">(exploration frontier)</span>
      <span class="hint" title="{TIP['intents']}">?</span> {_pg_ctl('intents')}</h2>
      <table id="intents-body"{_pg('intents', 'intent')}><tr><th>Summary</th><th>Status</th></tr>{intent_rows}</table></div>
    <div class="card"><h2>Findings <span class="hint" title="{TIP['findings']}">?</span></h2>
      {findings_table(request.args, fixed={"task_id": [tid]}, hide=("task", "target"), refresh_ms=3000)}</div>
    {report_card}
    <div class="card"><h2>Facts <span class="hint" title="{TIP['facts']}">?</span> {_pg_ctl('facts')}</h2>
      <ul id="facts-list"{_pg('facts', 'fact')}>{fact_rows}</ul></div>
    <p><a href="{url_for('target', cid=t['company_id'])}">&larr; target</a></p>
    """
    return page(body, poll={"type": "task", "id": tid})


@app.route("/task/<tid>/run", methods=["POST"])
def run_task(tid):
    try:
        r = svc_run_task(tid)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("tasks"))
    if not r["changed"] and r["state"] == "running":
        flash("Already running.")
    elif not r["changed"]:
        flash(f"Already queued (position {r['queue_position']}).")
    elif r["state"] == "running":
        flash("Engine started.")
    else:
        flash(f"Queued for the engine (position {r['queue_position']}). "
              f"It starts when the current run finishes.")
    return redirect(url_for("task_view", tid=tid))


@app.route("/task/<tid>/restart", methods=["POST"])
def restart_task(tid):
    try:
        r = svc_restart_task(tid, request.form.get("add_turns", "0"))
    except ServiceError as e:
        flash(str(e))
        return redirect(url_for("tasks") if e.status == 404 else url_for("task_view", tid=tid))
    add = r["added_turns"]
    flash(f"Queued to continue where it left off (re-queued {r['reset_intents']} in-flight "
          f"intent(s)" + (f", +{add} turns" if add else "") + ").")
    return redirect(url_for("task_view", tid=tid))


@app.route("/task/<tid>/report")
def report(tid):
    try:
        data, mime, disp, fname = svc_render_report(
            tid, request.args.get("template", "technical"), request.args.get("fmt", "html"))
    except ServiceError as e:
        flash(str(e))
        return redirect(url_for("tasks") if e.status == 404 and not g().get_task(tid)
                        else url_for("task_view", tid=tid))
    headers = {} if disp == "inline" else {"Content-Disposition": f"attachment; filename={fname}"}
    return Response(data, mimetype=mime, headers=headers)


@app.route("/reports")
def reports_page():
    db = g()
    tasks_all = db.list_tasks()
    companies = {c["id"]: c["name"] for c in db.list_companies()}
    templates = reports.list_templates()

    if not tasks_all:
        body = ("<div class='card'><h2>Reports</h2>"
                "<div class='muted'>No tasks yet. Create a target and a task, run it, "
                "then generate a report here.</div></div>")
        return page(body)

    task_opts = "".join(
        f"<option value='{t['id']}'>{_html_escape(companies.get(t['company_id'],'?'))}"
        f" — {_html_escape(t['title'])} ({len(db.list_findings(t['id']))} findings)</option>"
        for t in tasks_all)
    tmpl_opts = "".join(f"<option value='{t}'>{t}</option>" for t in templates)
    tmpl_list = ", ".join(f"<code>{t}</code>" for t in templates)

    subtabs = (f"<div class='inline' style='gap:14px;margin-bottom:12px'>"
               f"<b>Generate</b> · <a href='{url_for('reports_editor')}'>Template editor</a></div>")
    body = f"""
    {subtabs}
    <div class="card"><h2>Reports <span class="hint" title="{TIP['report']}">?</span></h2>
      <form method="get" action="{url_for('reports_generate')}" target="_blank">
        <label>Task</label>
        <select name="task_id">{task_opts}</select>
        <div class="row" style="margin-top:10px">
          <div><label>Template</label><select name="template">{tmpl_opts}</select></div>
          <div style="max-width:180px"><label>Format</label>
            <select name="fmt"><option value="html">HTML (view)</option>
              <option value="pdf">PDF (download)</option>
              <option value="md">Markdown (download)</option></select></div>
        </div>
        <div style="margin-top:10px"><button>Generate report</button>
          <span class="muted" style="margin-left:8px">opens in a new tab</span></div>
      </form>
      <div class="muted" style="margin-top:10px">
        Templates available: {tmpl_list}. They're plain Markdown in
        <code>harness/report_templates/</code> — add a <code>.md</code> file to create
        your own (see <code>_variables.md</code> there for every field you can use).
      </div>
    </div>
    {_generated_reports_card(db)}"""
    return page(body)


def _generated_reports_card(db) -> str:
    import storage
    companies = {c["id"]: c["name"] for c in db.list_companies()}
    sections = ""
    any_reports = False
    for cid, cname in sorted(companies.items(), key=lambda kv: kv[1]):
        task_blocks = ""
        for t in db.list_tasks(cid):
            files = storage.list_task_reports(CFG, cid, t["id"])
            if not files:
                continue
            any_reports = True
            rows = "".join(
                f"<tr><td><code>{_html_escape(f['name'])}</code></td>"
                f"<td class='muted'>{f['size']:,} B</td>"
                f"<td><a class='btn sm ghost' target='_blank' href='"
                f"{url_for('report_file', cid=cid, tid=t['id'], name=f['name'])}'>open</a></td></tr>"
                for f in files)
            task_blocks += (
                f"<h3 style='margin-top:10px'><a href='{url_for('task_view', tid=t['id'])}'>"
                f"{_html_escape(t['title'])}</a> <span class='muted'>· {len(files)} report(s)</span></h3>"
                f"<table{_pg('reports', 'report')}><tr><th>File</th><th>Size</th><th></th></tr>{rows}</table>")
        if task_blocks:
            sections += (f"<div class='card'><h2>{_html_escape(cname)}</h2>{task_blocks}"
                         "<div class='muted' style='margin-top:6px'>Saved under "
                         "<code>targets/&lt;id&gt;/tasks/&lt;task&gt;/reports/</code>.</div></div>")
    if not any_reports:
        return ("<div class='card'><h2>Generated reports</h2>"
                "<div class='muted'>None yet — generate one above and it's saved in its "
                "task folder.</div></div>")
    return (f"<div class='card'><h2>Generated reports {_pg_ctl('reports')}</h2>"
            "<div class='muted'>Previously generated reports, grouped by target and "
            "task. Each is stored in its task's folder.</div></div>" + sections)


@app.route("/target/<cid>/task/<tid>/report-file/<name>")
def report_file(cid, tid, name):
    import storage
    path = storage.safe_report_path(CFG, cid, tid, name)
    if not path:
        flash("No such report file."); return redirect(url_for("reports_page"))
    ext = os.path.splitext(name)[1].lower()
    mime = {".pdf": "application/pdf", ".html": "text/html",
            ".md": "text/markdown"}.get(ext, "application/octet-stream")
    with open(path, "rb") as f:
        data = f.read()
    # view html/pdf inline; download md
    disp = "inline" if ext in (".pdf", ".html") else "attachment"
    return Response(data, mimetype=mime,
                    headers={"Content-Disposition": f"{disp}; filename={name}"})


@app.route("/reports/editor")
def reports_editor():
    templates = reports.list_templates()
    edit = request.args.get("edit", "")
    content = ""
    if edit and reports.valid_template_name(edit):
        try:
            content = reports.read_template(edit)
        except (ValueError, FileNotFoundError):
            edit = ""

    tmpl_rows = "".join(
        f"<tr><td><code>{t}</code></td>"
        f"<td><a class='btn sm ghost' href='{url_for('reports_editor', edit=t)}'>edit</a> "
        f"<form method='post' action='{url_for('reports_template_new')}' style='display:inline'>"
        f"<input type='hidden' name='clone_from' value='{t}'>"
        f"<input type='hidden' name='name' value='{t}-copy'>"
        f"<button class='btn sm ghost' title='Clone to {t}-copy'>clone</button></form> "
        f"<form method='post' action='{url_for('reports_template_delete')}' style='display:inline'>"
        f"<input type='hidden' name='name' value='{t}'>"
        f"<button class='btn sm ghost'>delete</button></form></td></tr>"
        for t in templates)

    editor_card = ""
    if edit:
        editor_card = f"""
      <div class="card"><h2>Editing <code>{edit}</code>.md</h2>
        <form method="post" action="{url_for('reports_template_save')}">
          <input type="hidden" name="name" value="{edit}">
          <textarea name="content" rows="22" style="font:12px/1.5 ui-monospace,Menlo,Consolas,monospace"
            >{_html_escape(content)}</textarea>
          <div style="margin-top:8px"><button>Save template</button>
            <a class="btn ghost sm" href="{url_for('reports_page')}"
               style="margin-left:8px">Go to Generate</a></div>
        </form>
      </div>"""

    varref = reports.variables_reference()
    body = f"""
    <div class='inline' style='gap:14px;margin-bottom:12px'>
      <a href="{url_for('reports_page')}">Generate</a> · <b>Template editor</b></div>

    <div class="card"><h2>Templates</h2>
      <table><tr><th>Name</th><th>Actions</th></tr>{tmpl_rows or "<tr><td colspan=2 class='muted'>none</td></tr>"}</table>
      <form method="post" action="{url_for('reports_template_new')}" class="inline" style="margin-top:10px">
        <div><label>New template name</label>
          <input name="name" required placeholder="my-report" pattern="[A-Za-z0-9][A-Za-z0-9_-]*"></div>
        <div style="max-width:220px"><label>Clone from (optional)</label>
          <select name="clone_from"><option value="">(blank)</option>
            {''.join(f"<option>{t}</option>" for t in templates)}</select></div>
        <button>Create</button>
      </form>
    </div>
    {editor_card}
    <div class="card"><h2>Available variables <span class="hint" title="{TIP['report']}">?</span></h2>
      <div class="muted">Every field a template can use and what it maps to
        (<code>harness/report_templates/_variables.md</code>):</div>
      <pre style="max-height:420px;overflow:auto;white-space:pre-wrap;background:var(--input-bg);
        border:1px solid var(--line);border-radius:6px;padding:10px;font:12px/1.5 ui-monospace,Menlo,Consolas,monospace"
        >{_html_escape(varref)}</pre>
    </div>"""
    return page(body)


@app.route("/reports/template/save", methods=["POST"])
def reports_template_save():
    name = (request.form.get("name") or "").strip()
    try:
        reports.save_template(name, request.form.get("content") or "")
        flash(f"Saved template '{name}'.")
    except ValueError as e:
        flash(f"Could not save: {e}")
    return redirect(url_for("reports_editor", edit=name))


@app.route("/reports/template/new", methods=["POST"])
def reports_template_new():
    name = (request.form.get("name") or "").strip()
    clone = (request.form.get("clone_from") or "").strip() or None
    try:
        reports.create_template(name, clone_from=clone)
        flash(f"Created template '{name}'.")
        return redirect(url_for("reports_editor", edit=name))
    except ValueError as e:
        flash(f"Could not create: {e}")
        return redirect(url_for("reports_editor"))


@app.route("/reports/template/delete", methods=["POST"])
def reports_template_delete():
    name = (request.form.get("name") or "").strip()
    try:
        reports.delete_template(name)
        flash(f"Deleted template '{name}'.")
    except ValueError as e:
        flash(f"Could not delete: {e}")
    return redirect(url_for("reports_editor"))


@app.route("/reports/generate")
def reports_generate():
    tid = request.args.get("task_id", "")
    db = g()
    if not db.get_task(tid):
        flash("Choose a valid task."); return redirect(url_for("reports_page"))
    # Reuse the per-task report renderer.
    return report(tid)


# ---- Playbooks: the deterministic token-reduction engine --------------------
# ---- Bounty import (bug-bounty scope importers) -------------------------------
# The importers live in scripts/bounty_importers/ (built-ins + drop-in custom
# modules). Everything here goes through bounty_importers.service, the same code
# the CLI (scripts/import-bounty.py) uses. Fetch/export run as background jobs
# (platform APIs are throttled and can take minutes); results are files in
# BOUNTY_EXPORT_ROOT, which the operator reviews before creating a target.
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import bounty_importers as _bi  # noqa: E402
from bounty_importers import service as _bis  # noqa: E402
from bounty_importers.base import ImporterError as _BIError  # noqa: E402
from bounty_importers.base import capture_warnings as _bi_capture  # noqa: E402

BOUNTY_EXPORT_ROOT = os.path.abspath(
    os.environ.get("ARTEXNX_BOUNTY_EXPORT") or os.path.join(ROOT, "bounty-export"))
BOUNTY_JOBS: dict = {}
_BJ_LOCK = threading.Lock()
_BJ_MAX_RUNNING = 2
_BJ_KEEP = 20
_BJ_UPLOAD_MAX = 5_000_000


def _bounty_cfg_path() -> str:
    return (os.environ.get("ARTEXNX_BOUNTY_CONFIG")
            or os.path.join(os.path.dirname(uisettings.settings_path(CFG)),
                            "bounty_importers.json"))


def _bounty_registry(warnings: list | None = None) -> dict:
    return _bi.discover(warnings=warnings)


def _bounty_cls(name: str, registry: dict | None = None):
    reg = registry if registry is not None else _bounty_registry()
    cls = reg.get(name)
    if cls is None:   # accept an alias too
        cls = next((c for c in reg.values() if name in getattr(c, "aliases", ())), None)
    if cls is None:
        raise ServiceError("No such importer.", 404)
    return cls


def _bounty_info(name: str, cls, cfg_all: dict) -> dict:
    conf = _bis.importer_config(cfg_all, name)
    fields = []
    for f in _bis.importer_fields(cls, name):
        saved = conf["options"].get(f["dest"])
        if f["secret"]:
            f["saved_set"] = bool(saved)
            f["configured"] = bool(saved) or bool(f["default_set"])
        else:
            f["saved"] = saved
        fields.append(f)
    secrets = [f for f in fields if f["secret"]]
    src = getattr(cls, "_source", "built-in")
    mod = sys.modules.get(cls.__module__)
    return {
        "name": name, "title": cls.title or name, "description": cls.description,
        "aliases": list(cls.aliases), "official": bool(cls.official),
        "needs_credentials": bool(cls.needs_credentials),
        "source": "built-in" if src == "built-in" else "custom",
        "path": "" if src == "built-in" else src,
        "doc": ((mod.__doc__ if mod else "") or "").strip(),
        "enabled": conf["enabled"], "common": conf["common"], "fields": fields,
        "credentials_ready": (not cls.needs_credentials)
        or any(f["configured"] for f in secrets),
    }


def svc_bounty_importers() -> dict:
    warnings: list = []
    reg = _bounty_registry(warnings)
    cfg_all = _bis.load_config(_bounty_cfg_path())
    return {"importers": [_bounty_info(n, c, cfg_all) for n, c in reg.items()],
            "load_warnings": warnings, "custom_dirs": _bi.custom_dirs(),
            "export_root": BOUNTY_EXPORT_ROOT}


def svc_bounty_importer(name: str) -> dict:
    reg = _bounty_registry()
    cls = _bounty_cls(name, reg)
    return _bounty_info(cls.name, cls, _bis.load_config(_bounty_cfg_path()))


def _bounty_merge_options(cls, name: str, saved: dict, given: dict | None) -> dict:
    """given over saved; a blank secret keeps the saved value."""
    merged = dict(saved)
    if not given:
        return merged
    try:
        cleaned = _bis.clean_options(cls, name, given)
    except _BIError as e:
        raise ServiceError(str(e))
    secret = {f["dest"] for f in _bis.importer_fields(cls, name) if f["secret"]}
    for k, v in cleaned.items():
        if k in secret and v == "":
            continue
        merged[k] = v
    return merged


def svc_bounty_save_config(name: str, *, enabled=None, options: dict | None = None,
                           common: dict | None = None, clear: list | None = None) -> dict:
    """Save an importer's defaults. Secrets left blank keep their saved value;
    list them in `clear` to remove them."""
    cls = _bounty_cls(name)
    name = cls.name
    path = _bounty_cfg_path()
    cfg_all = _bis.load_config(path)
    conf = _bis.importer_config(cfg_all, name)
    opts = _bounty_merge_options(cls, name, conf["options"], options)
    for k in clear or []:
        opts.pop(k, None)
    if common is not None:
        conf["common"] = {k: bool(common.get(k)) for k in _bis.COMMON_SAVED}
    if enabled is not None:
        conf["enabled"] = bool(enabled)
    cfg_all[name] = {"enabled": conf["enabled"], "options": opts, "common": conf["common"]}
    try:
        _bis.save_config(path, cfg_all)
    except OSError as e:
        LOG.error("bounty config save failed — %s", logkit.kv(
            importer=name, error=str(e), hint=f"check write permission on {path}"),
            exc_info=e)
        raise ServiceError(f"Could not save settings: {e}", 500)
    LOG.info("bounty importer settings saved — %s", logkit.kv(importer=name))
    return _bounty_info(name, cls, cfg_all)


# ---- jobs ----
def _bj_public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _bj_prune() -> None:
    """Keep the newest _BJ_KEEP finished jobs (caller holds _BJ_LOCK)."""
    import shutil as _sh
    done = sorted((j for j in BOUNTY_JOBS.values() if j["status"] != "running"),
                  key=lambda j: j["started"])
    busy_parents = {j.get("parent") for j in BOUNTY_JOBS.values() if j["status"] == "running"}
    for j in done[:max(0, len(done) - _BJ_KEEP)]:
        if j["id"] in busy_parents:
            continue
        if j.get("_tmpdir"):
            _sh.rmtree(j["_tmpdir"], ignore_errors=True)
        BOUNTY_JOBS.pop(j["id"], None)


def _bj_new(kind: str, importer: str, parent: str = "", tmpdir: str = "") -> dict:
    import uuid
    with _BJ_LOCK:
        if sum(1 for j in BOUNTY_JOBS.values() if j["status"] == "running") >= _BJ_MAX_RUNNING:
            raise ServiceError("Too many bounty jobs running; wait for one to finish.", 409)
        _bj_prune()
        job = {"id": uuid.uuid4().hex[:12], "kind": kind, "importer": importer,
               "status": "running", "started": _time.time(), "finished": None,
               "parent": parent, "log": [], "warnings": [], "error": "",
               "programs": [], "notes": [], "result": None, "_tmpdir": tmpdir}
        BOUNTY_JOBS[job["id"]] = job
    return job


def _bj_spawn(job: dict, fn) -> None:
    def run():
        try:
            with _bi_capture() as w:
                job["warnings"] = w          # live: the page shows them while running
                fn()
            job["status"] = "done"
        except _BIError as e:
            job.update(status="error", error=str(e))
            LOG.error("bounty job failed — %s", logkit.kv(
                job=job["id"], importer=job["importer"], kind=job["kind"], error=str(e),
                hint="check the importer's credentials/options on the Bounty tab"))
        except NotImplementedError as e:
            job.update(status="error", error=f"importer is incomplete — {e}")
            LOG.error("bounty job failed — %s", logkit.kv(
                job=job["id"], importer=job["importer"], error=str(e),
                hint="the importer module is missing list_programs/fetch_scope"))
        except Exception as e:  # a broken plug-in must not kill the UI
            job.update(status="error", error=f"{type(e).__name__}: {e}")
            LOG.error("bounty job crashed — %s", logkit.kv(
                job=job["id"], importer=job["importer"], kind=job["kind"], error=str(e),
                hint="bug in the importer module? run it with scripts/import-bounty.py "
                     "to see the traceback"), exc_info=e)
        finally:
            job["finished"] = _time.time()
    threading.Thread(target=run, daemon=True, name=f"bounty-{job['id']}").start()


def _bj_save_uploads(cls, name: str, uploads: list | None) -> tuple[str, dict]:
    """Store uploaded files in a private temp dir for the first 'files' field."""
    import re as _re
    import tempfile
    uploads = [(fn, data) for fn, data in (uploads or []) if fn]
    if not uploads:
        return "", {}
    dest = next((f["dest"] for f in _bis.importer_fields(cls, name)
                 if f["kind"] == "files"), None)
    if not dest:
        raise ServiceError("This importer does not take file uploads.")
    tmp = tempfile.mkdtemp(prefix="artexnx-bounty-")
    paths, used = [], set()
    for fn, data in uploads:
        if len(data) > _BJ_UPLOAD_MAX:
            raise ServiceError(f"{fn}: file too large (max {_BJ_UPLOAD_MAX // 1_000_000} MB).")
        base = _re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(fn)).strip("._") or "scope"
        stem, ext = os.path.splitext(base)
        cand, i = base, 1
        while cand in used:
            i += 1
            cand = f"{stem}-{i}{ext}"
        used.add(cand)
        path = os.path.join(tmp, cand)
        with open(path, "wb") as f:
            f.write(data)
        paths.append(path)
    return tmp, {dest: paths}


def _bj_export(job: dict, imp, cls, programs: list, common: dict) -> None:
    name = cls.name
    job["result"] = _bis.export_programs(
        imp, name, cls.title or name, programs, os.path.join(BOUNTY_EXPORT_ROOT, name),
        guess_untyped=bool(common.get("guess_untyped")),
        bare_hosts=bool(common.get("bare_hosts")), progress=job["log"].append)
    LOG.info("bounty export done — %s", logkit.kv(
        job=job["id"], importer=name, programs=len(programs),
        failed=job["result"]["failed"]))


def _bounty_prepare(name: str, options, common, handles, uploads, list_only: bool):
    cls = _bounty_cls(name)
    name = cls.name
    conf = _bis.importer_config(_bis.load_config(_bounty_cfg_path()), name)
    if not conf["enabled"]:
        raise ServiceError(f"Importer '{name}' is disabled (enable it in its settings).", 409)
    opts = _bounty_merge_options(cls, name, conf["options"], options)
    com = dict(conf["common"])
    if common is not None:
        com.update({k: bool(common.get(k)) for k in _bis.COMMON_SAVED})
    tmp, up = _bj_save_uploads(cls, name, uploads)
    try:
        ns = _bis.make_namespace(cls, name, opts, com, up, handles=handles,
                                 list_only=list_only)
    except _BIError as e:
        if tmp:
            import shutil as _sh
            _sh.rmtree(tmp, ignore_errors=True)
        raise ServiceError(str(e))
    return cls, ns, com, tmp


def svc_bounty_start_list(name: str, *, options: dict | None = None,
                          common: dict | None = None, handles: list | None = None,
                          uploads: list | None = None) -> dict:
    """Start a background 'fetch programs' job; returns the job."""
    cls, ns, com, tmp = _bounty_prepare(name, options, common, handles, uploads, True)
    job = _bj_new("list", cls.name, tmpdir=tmp)

    def work():
        imp = cls()
        imp.setup(ns)
        progs = imp.list_programs()
        progs, unknown = _bis.filter_programs(progs, ns.handle, ns.only_open)
        if unknown:
            job["notes"].append(f"{unknown} program(s) with unknown status were dropped "
                                "by 'only open'.")
        job["_imp"], job["_programs"], job["_common"] = imp, progs, com
        job["programs"] = [_bis.program_dict(p) for p in progs]
        job["log"].append(f"{len(progs)} program(s) found.")
    _bj_spawn(job, work)
    return _bj_public(job)


def svc_bounty_start_export(job_id: str, handles: list) -> dict:
    """Export the chosen programs of a finished 'fetch programs' job."""
    parent = BOUNTY_JOBS.get(job_id)
    if not parent or parent["kind"] != "list":
        raise ServiceError("No such program list (it may have expired — fetch again).", 404)
    if parent["status"] != "done" or "_imp" not in parent:
        raise ServiceError("That program list has not finished successfully.", 409)
    wanted = {h for h in (handles or []) if h}
    progs = [p for p in parent["_programs"] if p.handle in wanted]
    if not progs:
        raise ServiceError("Select at least one program.")
    cls = _bounty_cls(parent["importer"])
    job = _bj_new("export", cls.name, parent=job_id)
    _bj_spawn(job, lambda: _bj_export(job, parent["_imp"], cls, progs, parent["_common"]))
    return _bj_public(job)


def svc_bounty_start_export_direct(name: str, *, handles: list | None = None,
                                   export_all: bool = False, options: dict | None = None,
                                   common: dict | None = None,
                                   uploads: list | None = None) -> dict:
    """List + filter + export in one job (API convenience)."""
    if not handles and not export_all:
        raise ServiceError("Give 'handles', or set 'all' to export every matching program.")
    cls, ns, com, tmp = _bounty_prepare(name, options, common, handles, uploads, False)
    job = _bj_new("export", cls.name, tmpdir=tmp)

    def work():
        imp = cls()
        imp.setup(ns)
        progs, _unknown = _bis.filter_programs(imp.list_programs(), ns.handle, ns.only_open)
        job["programs"] = [_bis.program_dict(p) for p in progs]
        if not progs:
            raise _BIError("no matching programs")
        _bj_export(job, imp, cls, progs, com)
    _bj_spawn(job, work)
    return _bj_public(job)


def svc_bounty_job(job_id: str) -> dict:
    job = BOUNTY_JOBS.get(job_id)
    if not job:
        raise ServiceError("No such job (jobs are kept in memory and reset on restart).", 404)
    return _bj_public(job)


def svc_bounty_jobs() -> list:
    return [_bj_public(j) for j in sorted(BOUNTY_JOBS.values(),
                                          key=lambda j: j["started"], reverse=True)]


# ---- export files ----
def svc_bounty_exports() -> list:
    return _bis.list_exports(BOUNTY_EXPORT_ROOT)


def _bounty_file(importer: str, filename: str) -> str:
    path = _bis.export_path(BOUNTY_EXPORT_ROOT, importer, filename)
    if not path:
        raise ServiceError("No such export file.", 404)
    return path


def svc_bounty_export_file(importer: str, filename: str) -> tuple[bytes, str]:
    path = _bounty_file(importer, filename)
    mime = ("application/json" if filename.endswith(".json") else
            "text/markdown" if filename.endswith(".md") else "text/plain")
    with open(path, "rb") as f:
        return f.read(), mime


def svc_bounty_create_target(importer: str, stem: str) -> str:
    """Create a NEW target (name + scope rules) from an export's .target.json."""
    with open(_bounty_file(importer, f"{stem}.target.json"), "rb") as f:
        raw = f.read()
    cid = svc_import_target(raw)
    LOG.info("target created from bounty export — %s", logkit.kv(
        target=cid[:8], importer=importer))
    return cid


def svc_bounty_add_scope(importer: str, stem: str, cid: str) -> dict:
    """Add an export's .scope.txt rules to an EXISTING target (dupes skipped)."""
    with open(_bounty_file(importer, f"{stem}.scope.txt"), encoding="utf-8",
              errors="replace") as f:
        text = f.read(2_000_000)
    return svc_import_scope(cid, text, "include")


def svc_bounty_delete_export(importer: str, stem: str) -> int:
    if not _bis.safe_name(stem):
        raise ServiceError("No such export.", 404)
    n = _bis.delete_export(BOUNTY_EXPORT_ROOT, importer, stem)
    if not n:
        raise ServiceError("No such export.", 404)
    return n


# ---- pages ----
_BJ_STATE = {"running": "running", "done": "done", "error": "failed"}


def _bounty_subnav(current: str = "") -> str:
    return (f"<div class='inline' style='gap:14px;margin-bottom:12px'>"
            f"<a href='{url_for('bounty_page')}'>Importers &amp; exports</a>"
            + (f" · <b>{_html_escape(current)}</b>" if current else "") + "</div>")


def _bounty_target_opts() -> str:
    return "".join(f"<option value='{c['id']}'>{_html_escape(c['name'])}</option>"
                   for c in g().list_companies())


def _bounty_export_actions(importer: str, stem: str, target_opts: str) -> str:
    imp, st = _html_escape(importer), _html_escape(stem)
    add = (f"<form method='post' action='{url_for('bounty_add_scope', importer=imp, stem=st)}'"
           f" class='inline' style='display:inline-flex;gap:4px'>"
           f"<select name='target_id' style='width:auto;padding:3px 6px;font-size:12px'>"
           f"{target_opts}</select><button class='btn sm ghost' "
           f"title='Add these scope rules to an existing target (duplicates skipped)'>"
           f"add to target</button></form>") if target_opts else ""
    return (
        f"<a class='btn sm ghost' target='_blank' href='"
        f"{url_for('bounty_export_file', importer=imp, filename=st + '.scope.txt')}'"
        f" title='Review the mapped rules and what was NOT imported'>review scope</a> "
        f"<form method='post' action='{url_for('bounty_create_target', importer=imp, stem=st)}'"
        f" style='display:inline'><button class='btn sm' title='Create a new target with "
        f"this name and scope'>create target</button></form> {add} "
        f"<a class='btn sm ghost' href='"
        f"{url_for('bounty_export_file', importer=imp, filename=st + '.target.json', dl=1)}'"
        f">.json</a> "
        f"<form method='post' action='{url_for('bounty_export_delete', importer=imp, stem=st)}'"
        f" style='display:inline' onsubmit=\"return confirm('Delete the export files for "
        f"{st}?');\"><button class='btn sm ghost'>delete</button></form>")


def _bounty_link(url) -> str:
    url = str(url or "")
    if not url.startswith(("https://", "http://")):
        return ""
    return f"<a target='_blank' rel='noopener' href='{_html_escape(url)}'>page</a>"


def _bounty_counts(e: dict) -> str:
    extra = (f" · <span title='listed at the bottom of the scope file'>"
             f"{e['not_imported']} not imported</span>") if e.get("not_imported") else ""
    return f"<span class='muted'>{e['include']} in / {e['exclude']} out{extra}</span>"


@app.route("/bounty")
def bounty_page():
    data = svc_bounty_importers()
    rows = ""
    for i in data["importers"]:
        cred = ("<span class='st st-done'>ready</span>" if i["credentials_ready"] else
                "<span class='st st-queued'>needs credentials</span>")
        if not i["needs_credentials"] and not any(f["secret"] for f in i["fields"]):
            cred = "<span class='muted'>none needed</span>"
        tags = ("" if i["official"] else " <span class='pill sev-medium'>unofficial</span>")
        tags += (" <span class='pill'>custom</span>" if i["source"] == "custom" else "")
        state = ("" if i["enabled"] else " <span class='pill sev-high'>disabled</span>")
        rows += (f"<tr><td><a href='{url_for('bounty_importer', name=i['name'])}'><b>"
                 f"{_html_escape(i['title'])}</b></a>{tags}{state}<br>"
                 f"<code class='muted'>{_html_escape(i['name'])}</code></td>"
                 f"<td class='muted'>{_html_escape(i['description'])}</td><td>{cred}</td>"
                 f"<td><a class='btn sm' href='{url_for('bounty_importer', name=i['name'])}'>"
                 f"open</a></td></tr>")
    warn = "".join(f"<div class='flash'>⚠ {_html_escape(w)}</div>"
                   for w in data["load_warnings"])
    dirs = "".join(f"<li><code>{_html_escape(d)}</code>"
                   + ("" if os.path.isdir(d) else " <span class='muted'>(missing)</span>")
                   + "</li>" for d in data["custom_dirs"])

    jobs = svc_bounty_jobs()
    job_rows = "".join(
        f"<tr><td><a href='{url_for('bounty_job', jid=j['id'])}'><code>{j['id']}</code></a></td>"
        f"<td>{_html_escape(j['importer'])}</td><td>{'fetch programs' if j['kind'] == 'list' else 'export'}</td>"
        f"<td>{status_badge(_BJ_STATE[j['status']])}</td>"
        f"<td class='muted'>{_time.strftime('%H:%M:%S', _time.localtime(j['started']))}</td></tr>"
        for j in jobs)
    jobs_card = (f"<div class='card'><h2>Recent jobs {_pg_ctl('bounty-jobs')}</h2>"
                 f"<table{_pg('bounty-jobs', 'job')}><tr><th>Job</th><th>Importer"
                 f"</th><th>Kind</th><th>Status</th><th>Started</th></tr>{job_rows}</table>"
                 "<div class='muted' style='margin-top:6px'>Kept in memory; cleared on "
                 "restart. The exported files stay.</div></div>") if jobs else ""

    exports = svc_bounty_exports()
    topts = _bounty_target_opts()
    by_imp: dict = {}
    for e in exports:
        by_imp.setdefault(e["importer"], []).append(e)
    ex_html = ""
    for imp_name, items in sorted(by_imp.items()):
        ex_rows = "".join(
            f"<tr><td><b>{_html_escape(e['name'])}</b><br><code class='muted'>"
            f"{_html_escape(e['stem'])}</code><br>{_bounty_counts(e)} · <span class='muted'>"
            f"{_time.strftime('%Y-%m-%d %H:%M', _time.localtime(e['mtime']))}</span></td>"
            f"<td>{_bounty_export_actions(imp_name, e['stem'], topts)}</td></tr>"
            for e in items)
        ex_html += (f"<h3 style='margin-top:10px'>{_html_escape(imp_name)} "
                    f"<span class='muted'>· {len(items)}</span></h3>"
                    f"<table{_pg('bounty-exports', 'export')}><tr><th>Program</th><th></th></tr>{ex_rows}</table>")
    ex_html = ex_html or "<div class='muted'>No exports yet — open an importer above.</div>"

    body = f"""
    {warn}
    <div class="card"><h2>Bounty importers <span class="hint" title="{TIP['bounty']}">?</span></h2>
      <table><tr><th>Importer</th><th>Source</th><th>Credentials</th><th></th></tr>{rows}</table>
      <div class="muted" style="margin-top:10px">Importers are modules. Add your own by
        dropping a <code>.py</code> file (start from <code>_example.py</code>) into one of:
        <ul style="margin:4px 0">{dirs}</ul>
        (more folders via <code>$ARTEXNX_BOUNTY_IMPORTERS</code>). It appears here on the
        next page load, with a settings form built from its <code>add_arguments()</code>.
        Files starting with <code>_</code> are ignored. Guide:
        <code>docs/BOUNTY-IMPORT.md</code>. Only load importer code you trust — it runs
        inside the WebUI process.</div>
    </div>
    {jobs_card}
    <div class="card"><h2>Exports {_pg_ctl('bounty-exports')}</h2>
      <div class="muted" style="margin-bottom:6px">Files in <code>{_html_escape(BOUNTY_EXPORT_ROOT)}</code>
        (also where <code>scripts/import-bounty.py</code> writes when run from the repo root).
        <b>Review the scope</b> before creating a target: it lists everything that was not
        imported and why. These files hold real engagement data — keep them out of git.</div>
      {ex_html}
    </div>"""
    return page(body)


def _bounty_field_html(f: dict) -> str:
    dest = _html_escape(f["dest"])
    label = (f"<label>{_html_escape(f['option'])}"
             + (" <span class='muted'>(required)</span>" if f["required"] else "")
             + (f" <span class='hint' title='{_html_escape(f['help'])}'>?</span>"
                if f["help"] else "") + "</label>")
    help_line = (f"<div class='muted' style='font-size:12px'>{_html_escape(f['help'])}</div>"
                 if f["help"] else "")
    kind = f["kind"]
    if kind == "files":
        return (f"<div>{label}<input type='file' name='upload__{dest}' multiple>"
                f"<div class='muted' style='font-size:12px'>Used for <b>Fetch programs</b> "
                f"only; uploads are not saved.</div></div>")
    if kind == "bool":
        cur = f["saved"] if f.get("saved") is not None else bool(f["default"])
        return (f"<div><label style='display:flex;gap:6px;align-items:center'>"
                f"<input type='hidden' name='opt__{dest}' value=''>"
                f"<input type='checkbox' name='opt__{dest}' value='1' style='width:auto'"
                f"{' checked' if cur else ''}> {_html_escape(f['option'])}</label>{help_line}</div>")
    if f["secret"]:
        if f.get("saved_set"):
            state = "saved"
        elif f.get("default_set"):
            state = "set in the environment"
        else:
            state = "not set"
        clear = (f" <label style='display:inline;font-size:12px'><input type='checkbox' "
                 f"name='clear' value='{dest}' style='width:auto'> clear saved</label>"
                 if f.get("saved_set") else "")
        return (f"<div>{label}<input type='password' name='opt__{dest}' value='' "
                f"autocomplete='off' placeholder='{state} — leave blank to keep'>"
                f"<div class='muted' style='font-size:12px'>Stored value is never shown. "
                f"{clear}</div></div>")
    cur = f["saved"] if f.get("saved") not in (None, "", []) else f["default"]
    if kind == "choice":
        opts = "".join(f"<option{' selected' if str(cur) == c else ''}>{_html_escape(c)}</option>"
                       for c in f["choices"])
        return f"<div>{label}<select name='opt__{dest}'>{opts}</select>{help_line}</div>"
    if kind == "multi":
        cur = set(cur or [])
        boxes = "".join(
            f"<label style='display:inline-flex;gap:4px;margin-right:10px'><input "
            f"type='checkbox' name='opt__{dest}' value='{_html_escape(c)}' style='width:auto'"
            f"{' checked' if c in cur else ''}>{_html_escape(c)}</label>" for c in f["choices"])
        return (f"<div>{label}<input type='hidden' name='opt__{dest}' value=''>{boxes}"
                f"<div class='muted' style='font-size:12px'>None ticked = the importer's "
                f"default (usually all).</div></div>")
    if kind == "list":
        val = "\n".join(cur or [])
        return (f"<div>{label}<textarea name='opt__{dest}' rows='3' placeholder='one per "
                f"line'>{_html_escape(val)}</textarea>{help_line}</div>")
    return (f"<div>{label}<input name='opt__{dest}' value='{_html_escape(str(cur or ''))}'>"
            f"{help_line}</div>")


def _bounty_form_values(form) -> tuple[dict, dict, list, list, list]:
    """(options, common, handles, clear, uploads) from the importer form."""
    options: dict = {}
    for key in form:
        if key.startswith("opt__"):
            vals = [v for v in form.getlist(key) if v != ""]
            dest = key[5:]
            options[dest] = vals if len(vals) > 1 else (vals[0] if vals else "")
    common = {k: form.get(f"common__{k}") == "1" for k in _bis.COMMON_SAVED}
    handles = [h.strip() for h in (form.get("handles") or "").replace(",", "\n").splitlines()
               if h.strip()]
    uploads = [(f.filename, f.read()) for key in request.files
               if key.startswith("upload__") for f in request.files.getlist(key) if f.filename]
    return options, common, handles, form.getlist("clear"), uploads


@app.route("/bounty/importer/<name>")
def bounty_importer(name):
    try:
        i = svc_bounty_importer(name)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("bounty_page"))
    # a multi field submitted with only some boxes ticked must not keep stale state:
    # normalise saved multi values to lists
    for f in i["fields"]:
        if f["kind"] == "multi" and isinstance(f.get("saved"), str):
            f["saved"] = [f["saved"]] if f["saved"] else []
    fields = "".join(_bounty_field_html(f) for f in i["fields"]) or \
        "<div class='muted'>This importer has no options of its own.</div>"

    def cb(key, tip):
        return (f"<label style='display:flex;gap:6px;align-items:center'>"
                f"<input type='checkbox' name='common__{key}' value='1' style='width:auto'"
                f"{' checked' if i['common'].get(key) else ''}> {key.replace('_', ' ')} "
                f"<span class='hint' title='{TIP[tip]}'>?</span></label>")
    badges = ("<span class='pill'>official API</span>" if i["official"]
              else "<span class='pill sev-medium'>unofficial — may break</span>")
    badges += f" <span class='pill'>{i['source']}</span>"
    if i["path"]:
        badges += f" <code class='muted'>{_html_escape(i['path'])}</code>"
    doc = (f"<details style='margin-top:8px'><summary class='muted'>About this importer"
           f"</summary><pre style='white-space:pre-wrap;font:12px/1.5 ui-monospace,Menlo,"
           f"Consolas,monospace'>{_html_escape(i['doc'])}</pre></details>") if i["doc"] else ""
    dis = "" if i["enabled"] else " disabled title='Enable the importer and save first'"
    body = f"""
    {_bounty_subnav(i['title'])}
    <div class="card"><h2>{_html_escape(i['title'])} <span class="muted">({_html_escape(i['name'])})</span></h2>
      <div>{badges}</div>
      <div class="muted" style="margin-top:6px">{_html_escape(i['description'])}</div>
      {doc}
    </div>
    <form method="post" enctype="multipart/form-data" action="{url_for('bounty_list', name=i['name'])}">
    <div class="card"><h2>Settings</h2>
      <label style='display:flex;gap:6px;align-items:center'>
        <input type='hidden' name='enabled' value='0'>
        <input type='checkbox' name='enabled' value='1' style='width:auto'
          {' checked' if i['enabled'] else ''}> enabled</label>
      <div class="row">{fields}</div>
      <h3 style="margin-top:12px">Mapping defaults</h3>
      <div class="row"><div>{cb('only_open', 'bounty_open')}</div>
        <div>{cb('guess_untyped', 'bounty_guess')}</div>
        <div>{cb('bare_hosts', 'bounty_bare')}</div></div>
      <div style="margin-top:10px"><button class="btn ghost"
        formaction="{url_for('bounty_config_save', name=i['name'])}">Save settings</button>
        <span class="muted" style="margin-left:8px">Saved to a mode-600 file next to the
          database. Secrets are never shown again.</span></div>
    </div>
    <div class="card"><h2>Fetch programs</h2>
      <div class="muted">Uses the values in the form above (blank secrets fall back to the
        saved value, then the environment). Nothing is imported yet — you pick programs on
        the next page.</div>
      <label>Only these programs (handles or names, one per line; optional)</label>
      <textarea name="handles" rows="2" placeholder="acme"></textarea>
      <div style="margin-top:10px"><button{dis}>Fetch programs</button></div>
    </div>
    </form>"""
    return page(body)


@app.route("/bounty/importer/<name>/config", methods=["POST"])
def bounty_config_save(name):
    options, common, _h, clear, _u = _bounty_form_values(request.form)
    enabled = "1" in request.form.getlist("enabled")
    try:
        svc_bounty_save_config(name, enabled=enabled, options=options, common=common,
                               clear=clear)
        flash("Importer settings saved.")
    except ServiceError as e:
        flash(str(e))
        if e.status == 404:
            return redirect(url_for("bounty_page"))
    return redirect(url_for("bounty_importer", name=name))


@app.route("/bounty/importer/<name>/programs", methods=["POST"])
def bounty_list(name):
    options, common, handles, _c, uploads = _bounty_form_values(request.form)
    try:
        job = svc_bounty_start_list(name, options=options, common=common,
                                    handles=handles, uploads=uploads)
    except ServiceError as e:
        flash(str(e))
        return redirect(url_for("bounty_importer", name=name) if e.status != 404
                        else url_for("bounty_page"))
    return redirect(url_for("bounty_job", jid=job["id"]))


@app.route("/bounty/job/<jid>/export", methods=["POST"])
def bounty_export(jid):
    try:
        job = svc_bounty_start_export(jid, request.form.getlist("handle"))
    except ServiceError as e:
        flash(str(e))
        return redirect(url_for("bounty_job", jid=jid) if e.status != 404
                        else url_for("bounty_page"))
    return redirect(url_for("bounty_job", jid=job["id"]))


@app.route("/bounty/job/<jid>")
def bounty_job(jid):
    try:
        j = svc_bounty_job(jid)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("bounty_page"))
    kind = "Fetch programs" if j["kind"] == "list" else "Export"
    log = "\n".join(j["log"][-500:])
    warns = "".join(f"<li>{_html_escape(w)}</li>" for w in j["warnings"])
    notes = "".join(f"<li>{_html_escape(n)}</li>" for n in j["notes"])
    head = f"""
    {_bounty_subnav(f"{j['importer']} · {kind.lower()}")}
    <div class="card"><h2>{kind}: {_html_escape(j['importer'])} {status_badge(_BJ_STATE[j['status']])}</h2>
      <div class="muted">Job <code>{j['id']}</code>{' · from list <a href="' + url_for('bounty_job', jid=j['parent']) + '"><code>' + j['parent'] + '</code></a>' if j['parent'] else ''}
        · <a href="{url_for('bounty_importer', name=j['importer'])}">importer settings</a></div>
      {f"<div class='flash' style='margin-top:8px'>✕ {_html_escape(j['error'])}</div>" if j['error'] else ''}
      {f"<ul class='muted'>{notes}</ul>" if notes else ''}
      {f"<h3>Warnings</h3><ul class='muted'>{warns}</ul>" if warns else ''}
      {f"<pre style='max-height:240px;overflow:auto;white-space:pre-wrap;background:var(--input-bg);border:1px solid var(--line);border-radius:6px;padding:8px;font:12px/1.5 ui-monospace,Menlo,Consolas,monospace'>{_html_escape(log)}</pre>" if log else ''}
    </div>"""
    body = head
    if j["status"] == "running":
        body += f"""
    <div class="card"><div class="muted">Working… this page refreshes when the job
      finishes (platform APIs are rate-limited, so large exports take a while).</div></div>
    <script>(function(){{
      function chk(){{ fetch('{url_for('api_bounty_job', jid=j['id'])}',{{headers:{{'Accept':'application/json'}}}})
        .then(function(r){{return r.json();}}).then(function(d){{
          if(d.status && d.status!=='running') location.reload(); }}).catch(function(){{}}); }}
      setInterval(chk, 2000);
    }})();</script>"""
    elif j["kind"] == "list" and j["status"] == "done":
        rows = "".join(
            f"<tr class='bprog'><td><input type='checkbox' name='handle' value='"
            f"{_html_escape(p['handle'])}' style='width:auto'></td>"
            f"<td><b>{_html_escape(p['name'])}</b><br><code class='muted'>"
            f"{_html_escape(p['handle'])}</code></td>"
            f"<td>{_html_escape(p['state'])}</td>"
            f"<td>{_bounty_link(p['url'])}</td></tr>"
            for p in j["programs"])
        body += f"""
    <form method="post" action="{url_for('bounty_export', jid=j['id'])}">
    <div class="card"><h2>Programs <span class="muted">· {len(j['programs'])}</span> {_pg_ctl('bounty-programs')}</h2>
      <div class="inline" style="margin-bottom:8px">
        <div style="flex:1"><input id="bfilter" placeholder="filter by name / handle / state"></div>
        <button type="button" class="btn ghost sm" id="bsel"
          title="Select every program matching the filter, on all pages">select matching</button>
        <button type="button" class="btn ghost sm" id="bnone">clear</button>
      </div>
      <table id="btable"{_pg('bounty-programs', 'program')}><tr><th></th><th>Program</th>
        <th>State</th><th></th></tr>{rows or "<tr><td colspan=4 class='muted'>No programs.</td></tr>"}</table>
      <div style="margin-top:10px"><button>Export selected</button>
        <span class="muted" style="margin-left:8px">Fetches each scope and writes
        <code>.target.json</code> + <code>.scope.txt</code>; you review before importing.</span></div>
    </div></form>
    <script>(function(){{
      var f=document.getElementById('bfilter'), rows=document.querySelectorAll('tr.bprog'),
          tbl=document.getElementById('btable');
      // filtered-out rows get .pg-out: hidden and not counted by the pager
      f.addEventListener('input',function(){{ var q=f.value.toLowerCase();
        rows.forEach(function(r){{ var out=r.textContent.toLowerCase().indexOf(q)<0;
          r.classList.toggle('pg-out',out); if(!out) r.hidden=false; }});
        tbl._pgPage=1; pgApply(tbl); }});
      document.getElementById('bsel').addEventListener('click',function(){{
        rows.forEach(function(r){{ if(!r.classList.contains('pg-out')) r.querySelector('input').checked=true; }}); }});
      document.getElementById('bnone').addEventListener('click',function(){{
        rows.forEach(function(r){{ r.querySelector('input').checked=false; }}); }});
    }})();</script>"""
    elif j["kind"] == "export" and j["result"]:
        res = j["result"]
        topts = _bounty_target_opts()
        rows = "".join(
            f"<tr><td><b>{_html_escape(r['name'])}</b><br><code class='muted'>"
            f"{_html_escape(r['handle'])}</code><br>"
            + (f"<span class='sev-high'>error: {_html_escape(r['error'])}</span>" if r["error"]
               else _bounty_counts(r)
               + (" <span class='sev-medium'>· no include rules</span>" if not r["include"] else ""))
            + "</td><td>"
            + ("" if r["error"] else _bounty_export_actions(j["importer"], r["stem"], topts))
            + "</td></tr>" for r in res["results"])
        body += f"""
    <div class="card"><h2>Exported <span class="muted">· {res['programs'] - res['failed']}/{res['programs']}
      program(s) · {res['total_include']} include / {res['total_exclude']} exclude</span> {_pg_ctl('bounty-exported')}</h2>
      <table{_pg('bounty-exported', 'program')}><tr><th>Program</th><th></th></tr>{rows}</table>
      <div class="muted" style="margin-top:6px">Saved in <code>{_html_escape(res['out_dir'])}</code>
        · <a target="_blank" href="{url_for('bounty_export_file', importer=j['importer'], filename='INDEX.md')}">INDEX.md</a>.
        <b>Review scope</b> first — the platform's wording is authoritative, not the importer.</div>
    </div>"""
    return page(body)


@app.route("/api/bounty/job/<jid>")
def api_bounty_job(jid):
    try:
        return jsonify(svc_bounty_job(jid))
    except ServiceError as e:
        return jsonify({"error": str(e)}), e.status


@app.route("/bounty/export/<importer>/<filename>")
def bounty_export_file(importer, filename):
    try:
        data, mime = svc_bounty_export_file(importer, filename)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("bounty_page"))
    disp = "attachment" if request.args.get("dl") else "inline"
    # never let a program name in the file render as HTML: serve as text
    return Response(data, mimetype=("application/json" if mime == "application/json"
                                    else "text/plain"),
                    headers={"Content-Disposition": f"{disp}; filename={filename}",
                             "X-Content-Type-Options": "nosniff"})


@app.route("/bounty/export/<importer>/<stem>/target", methods=["POST"])
def bounty_create_target(importer, stem):
    try:
        cid = svc_bounty_create_target(importer, stem)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("bounty_page"))
    flash("Target created from the bounty export — check its scope before running tasks.")
    return redirect(url_for("target", cid=cid))


@app.route("/bounty/export/<importer>/<stem>/scope", methods=["POST"])
def bounty_add_scope(importer, stem):
    cid = request.form.get("target_id", "")
    try:
        flash(svc_bounty_add_scope(importer, stem, cid)["message"])
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("bounty_page"))
    return redirect(url_for("target", cid=cid))


@app.route("/bounty/export/<importer>/<stem>/delete", methods=["POST"])
def bounty_export_delete(importer, stem):
    try:
        n = svc_bounty_delete_export(importer, stem)
        flash(f"Deleted {n} export file(s).")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("bounty_page"))


def _automation_fields(eff: dict, all_packs: list[str], show_packs: bool = True) -> str:
    """Inner form fields for an automation block (reused by the global defaults
    form and the per-target override form)."""
    modes = [("off", "off — rules disabled (pure LLM)"),
             ("suggest", "suggest — shadow mode, observe only"),
             ("assist", "assist — rules run, LLM fills gaps (default)"),
             ("auto", "auto — assist + self-promotion")]
    mode_opts = "".join(
        f"<option value='{m}'{' selected' if eff['pb_mode'] == m else ''}>{lbl}</option>"
        for m, lbl in modes)
    yn = lambda v: (f"<option value='1'{' selected' if v else ''}>yes</option>"
                    f"<option value='0'{'' if v else ' selected'}>no</option>")
    packs_html = ""
    if show_packs:
        enabled = eff.get("pb_enabled_packs") or []
        boxes = "".join(
            f"<label style='display:inline-flex;gap:5px;align-items:center;width:auto;margin:2px 12px 2px 0'>"
            f"<input type='checkbox' name='pb_pack' value='{p}' style='width:auto'"
            f"{' checked' if (not enabled or p in enabled) else ''}> {p}</label>"
            for p in all_packs) or "<span class='muted'>no packs yet</span>"
        packs_html = (f"<label>Enabled packs <span class='hint' title=\"{TIP['pb_packs']}\">?</span></label>"
                      f"<div style='margin:4px 0 6px'>{boxes}</div>")
    return f"""
      <label>Automation mode <span class="hint" title="{TIP['pb_mode']}">?</span></label>
      <select name="pb_mode">{mode_opts}</select>
      {packs_html}
      <div class="row" style="margin-top:8px">
        <div style="max-width:150px"><label>Exec budget / task
          <span class="hint" title="{TIP['pb_exec_budget']}">?</span></label>
          <input name="pb_max_tool_execs" value="{eff['pb_max_tool_execs']}"></div>
        <div style="max-width:150px"><label>Chain depth / intent
          <span class="hint" title="{TIP['pb_chain_depth']}">?</span></label>
          <input name="pb_max_chain_depth" value="{eff['pb_max_chain_depth']}"></div>
      </div>
      <div class="muted" style="margin-top:10px">Auto-promotion thresholds (used in
        <b>auto</b> mode):</div>
      <div class="row" style="margin-top:4px">
        <div style="max-width:120px"><label>Min times seen (N)
          <span class="hint" title="{TIP['pb_recurrence']}">?</span></label>
          <input name="pb_auto_min_recurrence" value="{eff['pb_auto_min_recurrence']}"></div>
        <div style="max-width:140px"><label>Min targets (M)
          <span class="hint" title="{TIP['pb_targets']}">?</span></label>
          <input name="pb_auto_min_targets" value="{eff['pb_auto_min_targets']}"></div>
        <div style="max-width:140px"><label>Max scope-blocks
          <span class="hint" title="{TIP['pb_scope_blocks']}">?</span></label>
          <input name="pb_auto_max_scope_blocks" value="{eff['pb_auto_max_scope_blocks']}"></div>
        <div style="max-width:150px"><label>Allowlisted tools only
          <span class="hint" title="{TIP['pb_allowlisted']}">?</span></label>
          <select name="pb_auto_require_allowlisted">{yn(eff['pb_auto_require_allowlisted'])}</select></div>
      </div>"""


def _parse_automation_form(form, all_packs: list[str]) -> dict:
    """Read automation fields from a POST into a settings dict."""
    out = {}
    if form.get("pb_mode") is not None:
        out["pb_mode"] = form.get("pb_mode")
    for k in ("pb_max_tool_execs", "pb_max_chain_depth", "pb_auto_min_recurrence",
              "pb_auto_min_targets", "pb_auto_max_scope_blocks"):
        if form.get(k) not in (None, ""):
            try:
                out[k] = int(form.get(k))
            except ValueError:
                pass
    if form.get("pb_auto_require_allowlisted") is not None:
        out["pb_auto_require_allowlisted"] = form.get("pb_auto_require_allowlisted") == "1"
    if "pb_pack" in form:
        checked = form.getlist("pb_pack")
        # all boxes checked => store [] so future packs stay enabled by default
        out["pb_enabled_packs"] = [] if set(checked) == set(all_packs) else checked
    return out


def normalize_automation(data: dict, all_packs: list[str]) -> dict:
    """JSON counterpart of _parse_automation_form (used by the API): keep only
    known automation keys, coerce types; values are clamped later by
    uisettings.sanitize_pb."""
    if not isinstance(data, dict):
        raise ServiceError("Body must be a JSON object.")
    out = {}
    if data.get("pb_mode") is not None:
        if data["pb_mode"] not in uisettings.PB_MODES:
            raise ServiceError(f"pb_mode must be one of: {', '.join(uisettings.PB_MODES)}.")
        out["pb_mode"] = data["pb_mode"]
    for k in ("pb_max_tool_execs", "pb_max_chain_depth", "pb_auto_min_recurrence",
              "pb_auto_min_targets", "pb_auto_max_scope_blocks"):
        if data.get(k) not in (None, ""):
            try:
                out[k] = int(data[k])
            except (TypeError, ValueError):
                raise ServiceError(f"{k} must be an integer.")
    if data.get("pb_auto_require_allowlisted") is not None:
        out["pb_auto_require_allowlisted"] = bool(data["pb_auto_require_allowlisted"])
    if data.get("pb_enabled_packs") is not None:
        packs = data["pb_enabled_packs"]
        if not isinstance(packs, list):
            raise ServiceError("pb_enabled_packs must be a list of pack names ([] = all).")
        packs = [str(p) for p in packs]
        out["pb_enabled_packs"] = [] if set(packs) == set(all_packs) else packs
    return out


def _pb_kpi_card(db) -> str:
    k = db.playbook_kpis()
    def tile(num, label):
        return (f"<div style='flex:1;min-width:150px;text-align:center'>"
                f"<div style='font-size:24px;font-weight:700;color:var(--accent)'>{num}</div>"
                f"<div class='muted' style='font-size:12px'>{label}</div></div>")
    return f"""
    <div class="card"><h2>Token reduction
      <span class="hint" title="{TIP['pb_tokens_saved']}">?</span></h2>
      <div class="row" style="text-align:center">
        {tile(f"{k['tokens_saved']:,}", "tokens saved (rules handled it)")}
        {tile(f"{k['local_pct']}%", "decisions handled locally")}
        {tile(f"{k['decisions_local']:,}", "local decisions")}
        {tile(f"{k['decisions_llm']:,}", "LLM decisions")}
        {tile(f"{k['would_save']:,}", "projected (suggest mode)")}
      </div>
    </div>"""


def _pb_candidates_card(db) -> str:
    return f"""
    <div class="card"><h2>Rule suggestions (candidates)
      <span class="hint" title="{TIP['pb_candidate']}">?</span>
      <span id='cand-live' class='live' style='margin-left:10px'></span>
      {_pg_ctl('cand')}</h2>
      <div class="inline" style="gap:8px;margin-bottom:8px">
        <button id="cand-promote-sel" class="btn sm" disabled
          onclick="candActionSelected('promote')">Promote selected</button>
        <button id="cand-dismiss-sel" class="btn sm ghost" disabled
          onclick="candActionSelected('dismiss')">Dismiss selected</button>
        <span id="cand-selinfo" class="muted" style="font-size:12px"></span>
      </div>
      <table id="cand-table"{_pg('cand', 'candidate')}><thead><tr>
        <th style="width:22px"><input type="checkbox" id="cand-selall" style="width:auto"
          title="Select all on this page" onclick="candSelectAllPage(this.checked)"></th>
        <th>Decision → tool</th><th>Seen</th><th>Targets</th>
        <th>Saving / use</th><th>Cumulative</th><th>Yield</th><th></th></tr></thead>
        <tbody id="cand-body"><tr><td colspan=8 class="muted">Loading…</td></tr></tbody></table>
      <div class="muted" style="margin-top:6px">Saving / use = average model tokens a
        rule would remove per occurrence; cumulative = that × times seen.</div>
    </div>"""


@app.route("/playbooks")
def playbooks_page():
    db = g()
    all_packs = playbooks.list_pack_names(CFG)
    s = uisettings.load_settings(CFG)
    eff = uisettings.resolve_automation(s, None)

    edit = request.args.get("edit", "")
    editor_card = ""
    if edit and playbooks.valid_pack_name(edit):
        try:
            content = playbooks.read_pack_text(CFG, edit)
            editor_card = f"""
      <div class="card"><h2>Editing pack <code>{_html_escape(edit)}</code></h2>
        <form method="post" action="{url_for('playbooks_pack_save')}">
          <input type="hidden" name="name" value="{_html_escape(edit)}">
          <textarea name="content" rows="20" spellcheck="false"
            style="font:12px/1.5 ui-monospace,Menlo,Consolas,monospace">{_html_escape(content)}</textarea>
          <div style="margin-top:8px"><button>Save pack</button>
            <a class="btn ghost sm" href="{url_for('playbooks_page')}" style="margin-left:8px">Done</a></div>
        </form>
        <div class="muted" style="margin-top:6px">A rule is
          <code>when = {{ asset_kind = "service", service = "http|https" }}</code> and
          <code>then = {{ tool = "whatweb", args = {{ target = "{{url}}" }} }}</code>.
          Template vars: {{host}} {{port}} {{url}} {{scheme}} {{value}} {{ip}}.</div>
      </div>"""
        except (FileNotFoundError, ValueError):
            flash(f"Could not open pack '{edit}'.")

    pack_rows = ""
    for p in playbooks.pack_summaries(CFG):
        n = p["name"]
        meta = p.get("meta", {})
        err = f" <span class='sev-high'>⚠ {_html_escape(p['error'])}</span>" if p["error"] else ""
        nrules = len(p.get("rules", []))
        enabled_rules = sum(1 for r in p.get("rules", []) if r.get("enabled", True))
        pack_rows += (
            f"<tr><td><b>{_html_escape(n)}</b> <span class='muted'>({p['format']})</span>{err}</td>"
            f"<td class='muted'>{_html_escape(meta.get('version',''))}</td>"
            f"<td>{enabled_rules}/{nrules}</td>"
            f"<td><a class='btn sm ghost' href='{url_for('playbooks_page')}?edit={n}'>edit</a> "
            f"<a class='btn sm ghost' href='{url_for('playbooks_pack_export', name=n)}'>export</a> "
            f"<form method='post' action='{url_for('playbooks_pack_new')}' style='display:inline'>"
            f"<input type='hidden' name='clone_from' value='{n}'><input type='hidden' name='name' value='{n}-copy'>"
            f"<button class='btn sm ghost'>clone</button></form> "
            f"<form method='post' action='{url_for('playbooks_pack_delete')}' style='display:inline'>"
            f"<input type='hidden' name='name' value='{n}'>"
            f"<button class='btn sm ghost' onclick=\"return confirm('Delete pack {n}?')\">delete</button></form></td></tr>")

    packs_card = f"""
    <div class="card"><h2>Packs <span class="hint" title="{TIP['pb_packs']}">?</span></h2>
      <table><tr><th>Pack</th><th>Version</th><th>Rules</th><th>Actions</th></tr>
        {pack_rows or "<tr><td colspan=4 class='muted'>none</td></tr>"}</table>
      <div class="row" style="margin-top:10px">
        <form method="post" action="{url_for('playbooks_pack_new')}" class="inline">
          <div><label>New pack name</label>
            <input name="name" required placeholder="my-pack" pattern="[A-Za-z0-9][A-Za-z0-9_-]*"></div>
          <div style="max-width:120px"><label>Format</label>
            <select name="fmt"><option>toml</option><option>json</option></select></div>
          <button>Create</button>
        </form>
        <form method="post" action="{url_for('playbooks_import')}" enctype="multipart/form-data" class="inline">
          <div><label>Import a pack file (.toml / .json)</label>
            <input type="file" name="pack" accept=".toml,.json,application/json,text/plain" required></div>
          <button class="btn ghost">Import</button>
        </form>
      </div>
    </div>"""

    settings_card = f"""
    <div class="card"><h2>Automation defaults (global)</h2>
      <div class="muted">Applied to every engagement unless a target overrides them
        on its own page.</div>
      <form method="post" action="{url_for('playbooks_settings_save')}" style="margin-top:8px">
        {_automation_fields(eff, all_packs)}
        <div style="margin-top:12px"><button>Save defaults</button></div>
      </form>
    </div>"""

    body = (_pb_kpi_card(db) + settings_card + packs_card + editor_card
            + _pb_candidates_card(db))
    return page(body)


@app.route("/playbooks/settings", methods=["POST"])
def playbooks_settings_save():
    updates = _parse_automation_form(request.form, playbooks.list_pack_names(CFG))
    uisettings.save_settings(CFG, updates)
    flash("Automation defaults saved.")
    return redirect(url_for("playbooks_page"))


@app.route("/playbooks/pack/save", methods=["POST"])
def playbooks_pack_save():
    name = (request.form.get("name") or "").strip()
    try:
        playbooks.write_pack_text(CFG, name, request.form.get("content") or "")
        flash(f"Saved pack '{name}'.")
    except (ValueError, FileNotFoundError) as e:
        flash(f"Could not save: {e}")
    return redirect(f"{url_for('playbooks_page')}?edit={name}")


@app.route("/playbooks/pack/new", methods=["POST"])
def playbooks_pack_new():
    name = (request.form.get("name") or "").strip()
    clone = (request.form.get("clone_from") or "").strip() or None
    fmt = request.form.get("fmt") or "toml"
    try:
        playbooks.create_pack(CFG, name, clone_from=clone, fmt=fmt)
        flash(f"Created pack '{name}'.")
        return redirect(f"{url_for('playbooks_page')}?edit={name}")
    except (ValueError, FileNotFoundError) as e:
        flash(f"Could not create: {e}")
    return redirect(url_for("playbooks_page"))


@app.route("/playbooks/pack/delete", methods=["POST"])
def playbooks_pack_delete():
    name = (request.form.get("name") or "").strip()
    try:
        playbooks.delete_pack(CFG, name)
        flash(f"Deleted pack '{name}'.")
    except ValueError as e:
        flash(f"Could not delete: {e}")
    return redirect(url_for("playbooks_page"))


@app.route("/playbooks/pack/<name>/export")
def playbooks_pack_export(name):
    if not playbooks.valid_pack_name(name):
        return Response("bad name", status=400)
    try:
        text = playbooks.read_pack_text(CFG, name)
    except FileNotFoundError:
        return Response("not found", status=404)
    ext = "json" if playbooks._pack_path(CFG, name).endswith(".json") else "toml"
    return Response(text, mimetype="text/plain",
                    headers={"Content-Disposition": f"attachment; filename={name}.{ext}"})


@app.route("/playbooks/import", methods=["POST"])
def playbooks_import():
    f = request.files.get("pack")
    if not f or not f.filename:
        flash("No file selected."); return redirect(url_for("playbooks_page"))
    try:
        text = f.read().decode("utf-8", errors="replace")
        name = playbooks.import_pack(CFG, f.filename, text)
        flash(f"Imported pack as '{name}'.")
    except ValueError as e:
        flash(f"Import rejected: {e}")
    return redirect(url_for("playbooks_page"))


@app.route("/playbooks/candidate/promote", methods=["POST"])
def playbooks_candidate_promote():
    r = svc_candidates_action("promote", [request.form.to_dict()])
    if r["promoted"]:
        flash(f"Promoted to rule '{r['promoted'][0]}' in the 'learned' pack.")
    else:
        flash(f"Could not promote: {'; '.join(r['errors']) or 'missing signature/tool'}")
    return redirect(url_for("playbooks_page"))


@app.route("/playbooks/candidate/dismiss", methods=["POST"])
def playbooks_candidate_dismiss():
    svc_candidates_action("dismiss", [request.form.to_dict()])
    flash("Candidate dismissed.")
    return redirect(url_for("playbooks_page"))


@app.route("/api/playbooks/candidates")
def api_playbooks_candidates():
    return jsonify({"candidates": learning.candidates(g())})


@app.route("/api/playbooks/candidates/action", methods=["POST"])
def api_playbooks_candidates_action():
    """Promote or dismiss one or many candidates in a single AJAX call (no page
    reload). items: [{signature, tool, args_sig}, ...]."""
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(svc_candidates_action(data.get("action"), data.get("items") or []))
    except ServiceError as e:
        return jsonify({"error": str(e)}), e.status


_FINDING_STATUSES = ["open", "verified", "fixed", "false_positive"]
_SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


@app.route("/findings")
def findings_all():
    header = (f"<div class='card'><h2>Findings "
              f"<span class='hint' title=\"{TIP['findings']}\">?</span></h2>"
              "<div class='muted'>Filter and sort with the ▾ on each column header, "
              "like a spreadsheet. Click a title for its details; change status from the "
              "dropdown — see <a href='" + url_for('help_page') +
              "#findings'>Help</a> for the open → verified → fixed workflow.</div>"
              f"{findings_table(request.args)}</div>")
    return page(header)


@app.route("/finding/<fid>/status", methods=["POST"])
def finding_status(fid):
    status = (request.form.get("status") or "").strip()
    try:
        svc_set_finding_status(fid, status)
        flash(f"Finding marked '{status}'.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("findings_all"))


# ---- Finding details (popup + full page share ONE renderer) ------------------
def _esc(v) -> str:
    return _html_escape("" if v is None else str(v))


def _highlight(text: str, ranges: list) -> str:
    """Escaped text with <mark> around each (start, end) range. Escaping happens
    per segment, so markup in tool output can never become HTML."""
    out, pos = [], 0
    for s, e in sorted((int(a), int(b)) for a, b in ranges):
        if s < pos or e <= s:
            continue
        out.append(_esc(text[pos:s]))
        out.append(f"<mark>{_esc(text[s:e])}</mark>")
        pos = e
    out.append(_esc(text[pos:]))
    return "".join(out)


def _argv_str(argv: list, tool: str = "") -> str:
    import shlex
    return " ".join(shlex.quote(str(a)) for a in argv) if argv else (tool or "")


def _command_html(cmd: dict, ranges: dict | None) -> str:
    """Command line, run facts, stdout (evidence highlighted), stderr, download."""
    ranges = ranges or {}
    argv = _argv_str(cmd.get("argv") or [], cmd.get("tool") or "")
    args = json.dumps(cmd.get("args") or {}, sort_keys=True, ensure_ascii=False)
    stdout, stderr = cmd.get("stdout") or "", cmd.get("stderr") or ""
    hits = len(ranges.get("stdout") or []) + len(ranges.get("stderr") or [])
    hit_note = (f" · evidence found {hits} time(s), highlighted" if hits else
                " · evidence text not found in this output")
    trunc = ("" if not cmd.get("stdout_truncated") else
             "<div class='fd-warn'>Output truncated at 200 KB in the database. "
             + ("<b>Download output</b> for the full copy.</div>" if cmd.get("has_scan_file")
                else "No fuller copy was saved for this command.</div>"))
    err_block = (f"<div class='muted' style='margin-top:8px'>stderr</div>"
                 f"<pre class='fd-out'>{_highlight(stderr, ranges.get('stderr') or [])}</pre>"
                 if stderr.strip() else "")
    return (
        f"<pre class='fd-cmd'>$ {_esc(argv)}</pre>"
        f"<div class='muted'>{_esc(cmd.get('tool'))} · exit {_esc(cmd.get('exit_code'))} · "
        f"{_esc(cmd.get('duration_ms'))} ms · {_esc(_fmt_ts(cmd.get('created_at')))} · "
        f"role {_esc(cmd.get('role'))}{hit_note}</div>"
        f"<div class='muted' style='margin-top:4px'>requested args: <code>{_esc(args)}</code></div>"
        f"<div class='muted' style='margin-top:8px'>stdout "
        f"<a class='btn ghost sm' href='{url_for('trace_output', trace_id=cmd['id'])}'>"
        f"Download output</a></div>"
        f"{trunc}<pre class='fd-out'>{_highlight(stdout, ranges.get('stdout') or []) or '(no output)'}</pre>"
        f"{err_block}{_capture_html(cmd)}")


def _capture_html(cmd: dict) -> str:
    """Packet capture block under a command: sizes, downloads, and a "Show
    packets" button that loads the list page by page."""
    c = cmd.get("capture")
    if c is None:
        try:
            c = svc_trace_capture(cmd["id"])
        except ServiceError:
            return ""
    tid = cmd["id"]
    if not c["files"].get("pcap"):
        return (f"<div class='fd-cap muted' style='margin-top:8px'><b>Packet capture:</b> "
                f"{_esc(c['message'])}</div>")
    labels = (("pcap", "Download .pcap"), ("keys", "TLS keys"),
              ("pcapng", ".pcapng with keys"))
    keys_tip = " title='Decrypts the TLS traffic in this capture'"
    links = " ".join(
        f"<a class='btn ghost sm' href='{url_for('trace_capture_file', trace_id=tid, kind=k)}'"
        f"{keys_tip if k == 'keys' else ''}>{label}</a>"
        for k, label in labels if c["files"].get(k))
    return (f"<div class='fd-cap' style='margin-top:8px'><div class='muted'><b>Packet capture:</b> "
            f"{_esc(c['message'])}</div><div class='fd-actions' style='margin-top:4px'>{links}"
            f" <button type='button' class='btn ghost sm' onclick=\"fdPackets(this,1)\">"
            f"Show packets</button></div>"
            f"<div class='fd-pk' data-trace='{_esc(tid)}'></div></div>")


def _packets_html(trace_id: str, d: dict) -> str:
    """One page of the packet list as a table, with a pager."""
    bad = " class='fd-bad'"
    rows = "".join(
        f"<tr{bad if p['malformed'] else ''}>"
        f"<td>{p['no']}</td><td>{p['time']:.6f}</td><td>{_esc(p['src'])}</td>"
        f"<td>{_esc(p['dst'])}</td><td>{_esc(p['proto'])}</td><td>{p['length']}</td>"
        f"<td>{_esc(p['info'])}</td></tr>" for p in d["items"])
    first = (d["page"] - 1) * d["per_page"] + 1
    last = first + len(d["items"]) - 1
    span = (f"packets {first:,}–{last:,} of {d['total']:,}" if d["items"]
            else f"no packets on this page (of {d['total']:,})")
    if not d["complete"]:
        span += "+"

    def nav(p, label, ok):
        return (f"<button type='button' class='btn ghost sm' onclick=\"fdPackets(this,{p})\""
                f"{'' if ok else ' disabled'}>{label}</button>")
    pager = (f"<div class='fd-actions' style='margin:4px 0'>"
             f"{nav(1, '« First', d['page'] > 1)}{nav(d['page'] - 1, '‹ Prev', d['page'] > 1)}"
             f"<span class='muted' style='align-self:center'>{span} · page {d['page']} of "
             f"{d['pages']}</span>"
             f"{nav(d['page'] + 1, 'Next ›', d['page'] < d['pages'])}"
             f"{nav(d['pages'], 'Last »', d['page'] < d['pages'])}</div>")
    note = (f"<div class='muted'>{_esc(d['error'])}</div>" if d.get("error") else "")
    return (f"{pager}<table class='fd-pkt'><tr><th>No.</th><th>Time</th><th>Source</th>"
            f"<th>Destination</th><th>Protocol</th><th>Length</th><th>Info</th></tr>"
            f"{rows}</table>{note}")


_GUESS_REASON = {
    "evidence_match": "the newest command of this intent, run before the finding, "
                      "whose output contains the evidence",
    "last_before_finding": "the last command of this intent run before the finding "
                           "(no command's output contains the evidence)",
}


def _finding_detail_html(d: dict, full_page: bool = False) -> str:
    fid = d["id"]
    sev = _esc(d["severity"])
    opts = "".join(f"<option value='{s}'{' selected' if s == d['status'] else ''}>{s}</option>"
                   for s in _FINDING_STATUSES)
    status_sel = (f"<select data-fid='{_esc(fid)}' onchange='findingSetStatus(this)' "
                  f"style='width:auto;padding:3px 6px'>{opts}</select> "
                  f"<span class='muted fd-saved'></span>")
    assets = ", ".join(f"{_esc(a['kind'])}: {_esc(a['value'])}" for a in d["assets"]) or "—"
    intent = _esc(d["intent"]["summary"]) if d["intent"] else "—"
    task = (f"<a href='{url_for('task_view', tid=d['task_id'])}'>{_esc(d['task_title'])}</a>"
            if d.get("task_title") else "—")
    newtab = ("" if full_page else
              f"<a class='btn ghost sm' href='{url_for('finding_view', fid=fid)}' "
              f"target='_blank' rel='noopener'>Open in new tab ↗</a> ")
    close = ("" if full_page else
             "<button type='button' class='btn ghost sm' onclick='closeFinding()'>Close</button>")
    head = (f"<div class='fd-head'><h2 style='margin:0'><span class='pill sev-{sev}'>{sev}</span> "
            f"{_esc(d['title'])}</h2><div class='fd-actions'>{newtab}{close}</div></div>"
            f"<table class='fd-meta'>"
            f"<tr><th>Status</th><td>{status_sel}</td></tr>"
            f"<tr><th>PoE</th><td>{_esc(d['poe'])}</td></tr>"
            f"<tr><th>Target</th><td>{_esc(d.get('company_name') or '—')}</td></tr>"
            f"<tr><th>Task</th><td>{task}</td></tr>"
            f"<tr><th>Intent</th><td>{intent}</td></tr>"
            f"<tr><th>Assets</th><td>{assets}</td></tr>"
            f"<tr><th>Recorded</th><td>{_esc(_fmt_ts(d['created_at']))} · id "
            f"<code>{_esc(fid[:8])}</code></td></tr></table>")
    er = d.get("evidence_ranges") or {}
    jump = (" <a href='#' class='fd-jump' onclick='return fdJump(this)'>Jump to evidence ↓</a>"
            if (er.get("stdout") or er.get("stderr")) else "")
    desc = (f"<h3>Description</h3><div class='fd-text'>{_esc(d['description']) or '—'}</div>"
            f"<h3>Evidence{jump}</h3><pre class='fd-cmd'>{_esc(d['evidence']) or '—'}</pre>")

    src, cmd = d["command_source"], d["command"]
    if src == "recorded":
        cmd_html = "<h3>Command that produced it</h3>" + _command_html(cmd, d["evidence_ranges"])
    elif src == "best_guess":
        cmd_html = ("<h3>Command that produced it</h3>"
                    "<div class='fd-warn'><b>⚠ No command was recorded for this finding.</b> "
                    f"Best guess: {_esc(_GUESS_REASON.get(d['best_guess_reason'], ''))}.</div>"
                    + _command_html(cmd, d["evidence_ranges"]))
    else:
        cmd_html = ("<h3>Command that produced it</h3><div class='fd-warn'><b>⚠ No command "
                    "was recorded for this finding</b>, and no command of its intent ran "
                    "before it, so there is no best guess.</div>")

    others = [c for c in d["intent_commands"] if not c["is_command"]]
    other_rows = "".join(
        f"<details class='fd-other' data-trace='{_esc(c['id'])}' data-fid='{_esc(fid)}' "
        f"ontoggle='fdLoadTrace(this)'><summary><code>{_esc(_argv_str(c['argv'], c['tool']))}"
        f"</code> <span class='muted'>· exit {_esc(c['exit_code'])} · "
        f"{_esc(_fmt_ts(c['created_at']))}</span></summary>"
        f"<div class='fd-trace-body muted'>loading…</div></details>" for c in others)
    others_html = (f"<h3>Other commands for this intent ({len(others)})</h3>{other_rows}"
                   if others else "")

    tr = d["traffic"]
    traffic_html = ""
    if tr:
        def _hdrs(h):
            return "\n".join(f"{k}: {v}" for k, v in (h or {}).items())
        traffic_html = (
            f"<h3>HTTP request / response</h3>"
            f"<pre class='fd-out'>{_esc(tr['method'])} {_esc(tr['url'])}\n"
            f"{_esc(_hdrs(tr['req_headers']))}\n\n{_esc(tr['req_body'])}</pre>"
            f"<pre class='fd-out'>{_esc(tr['status_code'])}\n{_esc(_hdrs(tr['resp_headers']))}"
            f"\n\n{_esc(tr['resp_body'])}</pre>")

    return (f"<div class='fd' data-fid='{_esc(fid)}'>{head}{desc}{cmd_html}{others_html}"
            f"{traffic_html}{_retests_html(fid, d['retests'], d.get('status'))}</div>")


_RETEST_SOURCE = {"replay": "replay (no model)", "llm": "model", "manual": "manual"}


def _retest_state_html(r: dict) -> str:
    st = r["status"]
    if st == "done":
        cls = {"fixed": "st-done", "still_reproducible": "st-failed"}.get(r["result"] or "", "")
        reg = " <span class='pill sev-high'>regressed</span>" if r["regressed"] else ""
        return f"<span class='st {cls}'>{_esc(r['label'] or r['result'] or '—')}</span>{reg}"
    if st in ("queued", "running"):
        return f"<span class='st st-running'>● {_esc(st)}</span>"
    return (f"<span class='st st-interrupted'>⚠ {_esc(st)}</span>"
            + (f"<div class='muted'>{_esc(r['error'])}</div>" if r["error"] else ""))


def _retests_html(fid: str, retests: list, finding_status: str | None = None) -> str:
    """The Retest section: a Retest button (+ optional "what changed" note) and
    the history, each retest's commands expandable like other commands. The
    block reloads itself (JS fdRetestPoll) while a retest is queued/running."""
    active = any(r["status"] in ("queued", "running") for r in retests)
    fp = ("<div class='muted'>This finding is marked <b>false_positive</b>; a retest "
          "records a verdict but won't change that status.</div>"
          if finding_status == "false_positive" else "")
    form = (f"<form method='post' action='{url_for('finding_retest', fid=fid)}' class='inline' "
            f"onsubmit='return fdRetest(this)'>"
            f"<div style='flex:1;min-width:180px'><label>What changed (optional)</label>"
            f"<input name='note' maxlength='{RETEST_NOTE_MAX}' "
            f"placeholder='e.g. patched in the latest release'></div>"
            f"<button class='btn sm'{' disabled' if active else ''}>"
            f"{'Retest queued…' if active else 'Retest'}</button></form>")
    rows = []
    for r in retests:
        cmds = "".join(
            f"<details class='fd-other' data-trace='{_esc(c['id'])}' data-fid='{_esc(fid)}' "
            f"ontoggle='fdLoadTrace(this)'><summary><code>{_esc(_argv_str(c['argv'], c['tool']))}"
            f"</code> <span class='muted'>· exit {_esc(c['exit_code'])}</span></summary>"
            f"<div class='fd-trace-body muted'>loading…</div></details>" for c in r["commands"])
        notes = "".join(
            f"<div><span class='muted'>{label}:</span> {_esc(v)}</div>"
            for label, v in (("what changed", r["fix_note"]), ("verdict note", r["note"])) if v)
        rows.append(
            f"<tr><td>{_esc(_fmt_ts(r['created_at']))}</td><td>{_retest_state_html(r)}</td>"
            f"<td>{_esc(_RETEST_SOURCE.get(r['source'], r['source']) if r['status'] == 'done' else '')}"
            f"</td><td>{notes}{cmds}</td><td>{r['tokens'] or ''}</td></tr>")
    table = (f"<table><tr><th>When</th><th>Result</th><th>How</th><th>Notes / commands</th>"
             f"<th>Tokens</th></tr>{''.join(rows)}</table>" if rows else
             "<div class='muted'>No retests yet.</div>")
    return (f"<div class='fd-rt' data-fid='{_esc(fid)}' data-active='{1 if active else 0}'>"
            f"<h3>Retest</h3>{fp}{form}<div style='margin-top:8px'>{table}</div></div>")


def _finding_link(f: dict) -> str:
    """Finding title as a link: click opens the details popup, ctrl/middle-click
    or no JS opens the full page."""
    return (f"<a class='fd-link' data-fid='{_esc(f['id'])}' "
            f"href='{url_for('finding_view', fid=f['id'])}'>{_esc(f['title'])}</a>")


# ---- Findings table: spreadsheet-style filters, server-side paging (0.47.0) ----
# (key, header, filter kind, state key, sort key). kind: facet | text | date.
FT_COLS = (
    ("sev", "Sev", "facet", "severity", "severity"),
    ("title", "Title", "text", "title", "title"),
    ("status", "Status", "facet", "status", "status"),
    ("target", "Target", "facet", "company_id", "target"),
    ("asset", "Asset", "text", "asset", "asset"),
    ("task", "Task", "facet", "task_id", "task"),
    ("tool", "Tool", "facet", "tool", "tool"),
    ("poe", "PoE", "facet", "poe", "poe"),
    ("found", "Found", "date", None, "found"),
    ("retest", "Retest", "facet", "retest", "retest"),
)


def _ft_active(st: dict, fixed: dict) -> bool:
    return any(st.get(k) for k in FT_FACETS if k not in fixed) or \
        any(st.get(k) for k in (*FT_TEXT, "from", "to"))


def _ft_cell(key: str, r: dict) -> str:
    if key == "sev":
        sev = _esc(r["severity"])
        return f"<span class='pill sev-{sev}'>{sev}</span>"
    if key == "title":
        return _finding_link(r)
    if key == "status":
        opts = "".join(f"<option value='{s}'{' selected' if s == r['status'] else ''}>{s}</option>"
                       for s in _FINDING_STATUSES)
        return (f"<select data-fid='{_esc(r['id'])}' data-fid-status='{_esc(r['id'])}' "
                f"onchange='findingSetStatus(this)' style='width:auto;padding:3px 6px'>"
                f"{opts}</select>")
    if key == "target":
        return _esc(r["company_name"])
    if key == "asset":
        more = f" <span class='muted'>+{r['asset_count'] - 1}</span>" if r["asset_count"] > 1 else ""
        return (_esc(r["asset"]) + more) if r["asset"] else "<span class='muted'>—</span>"
    if key == "task":
        return f"<a href='{url_for('task_view', tid=r['task_id'])}'>{_esc(r['task_title'])}</a>"
    if key == "tool":
        return _esc(r["tool"]) if r["tool"] else "<span class='muted'>—</span>"
    if key == "poe":
        return f"<span class='muted'>{_esc(r['poe'])}</span>"
    if key == "found":
        return f"<span class='muted'>{_esc(_fmt_ts(r['created_at'])[:16])}</span>"
    if key == "retest":
        return _esc(r["retest"]) if r["retest"] else "<span class='muted'>—</span>"
    return ""


def _ft_pop(col, st: dict, facets: dict) -> str:
    """The filter popup for one column (positioned by JS, outside the table so
    the scroll wrapper never clips it)."""
    key, _label, kind, skey, sort = col
    if kind == "facet":
        chosen = set(st.get(skey) or [])
        items = facets.get(skey) or []
        boxes = "".join(
            f"<label class='ft-opt'><input type='checkbox' value='{_esc(i['value'])}'"
            f"{' checked' if i['value'] in chosen else ''}> {_esc(i['label'])} "
            f"<span class='muted'>({i['count']})</span></label>" for i in items) or \
            "<div class='muted'>No values.</div>"
        body = (f"<div class='ft-opts'>{boxes}</div><div class='ft-allnone'>"
                f"<a href='#' data-ft='all'>Select all</a> · <a href='#' data-ft='none'>None</a></div>")
    elif kind == "text":
        body = (f"<input type='search' class='ft-text' placeholder='contains…' "
                f"value='{_esc(st.get(skey) or '')}'>")
    else:
        body = (f"<label>From <input type='date' class='ft-from' value='{_esc(st.get('from'))}'>"
                f"</label><label>To <input type='date' class='ft-to' value='{_esc(st.get('to'))}'>"
                f"</label>")
    return (f"<div class='ft-pop' hidden data-col='{key}' data-kind='{kind}' "
            f"data-key='{skey or ''}' data-sort='{sort}'>"
            f"<div class='ft-sorts'><button type='button' class='btn ghost sm' data-ft='sort' "
            f"data-dir='asc'>Sort ↑</button><button type='button' class='btn ghost sm' "
            f"data-ft='sort' data-dir='desc'>Sort ↓</button></div>{body}"
            f"<div class='ft-popbtns'><button type='button' class='btn sm' data-ft='apply'>"
            f"Apply</button><button type='button' class='btn ghost sm' data-ft='clearcol'>"
            f"Clear</button></div></div>")


def _findings_table_inner(st: dict, fixed: dict, hide: set) -> str:
    """Toolbar + table + pager + filter popups. The JS swaps this whole block
    when a filter, sort or page changes, and on each live refresh."""
    data = svc_list_findings(st)
    facets = svc_finding_facets(st)
    cols = [c for c in FT_COLS if c[0] not in hide]
    active = _ft_active(st, fixed)

    def th(c):
        key, label, kind, skey, sort = c
        on = ((skey and st.get(skey) and skey not in fixed) or
              (kind == "text" and st.get(skey)) or
              (kind == "date" and (st.get("from") or st.get("to"))))
        arrow = (" ↑" if st["dir"] == "asc" else " ↓") if st["sort"] == sort else ""
        return (f"<th><span class='ft-h'>{label}{arrow}</span><button type='button' "
                f"class='ft-btn{' on' if on else ''}' data-col='{key}' "
                f"aria-label='Filter and sort {label}'>▾</button></th>")

    rows = "".join("<tr>" + "".join(f"<td>{_ft_cell(c[0], r)}</td>" for c in cols) + "</tr>"
                   for r in data["items"])
    if not rows:
        msg = "No findings match these filters." if active else "No findings yet."
        rows = f"<tr><td colspan='{len(cols)}' class='muted'>{msg}</td></tr>"
    total, page, per = data["total"], data["page"], data["per_page"]
    first = (page - 1) * per + 1 if total else 0
    last = min(total, page * per)
    sizes = "".join(f"<option value='{n}'{' selected' if n == per else ''}>{n}</option>"
                    for n in FT_PAGE_SIZES)
    tools = (f"<div class='ft-bar'><span class='muted'>{total} finding(s)</span>"
             + (" <a href='#' data-ft='clearall'>Clear filters</a>" if active else "")
             + f"<span class='pgctl'>Show <select class='ft-size'>{sizes}</select> per page"
             f"</span></div>")
    pager = ""
    if data["pages"] > 1:
        nums = sorted({1, data["pages"], *range(max(1, page - 2), min(data["pages"], page + 2) + 1)})
        btns, prev = [], 0
        for n in nums:
            if n - prev > 1:
                btns.append("<span class='muted'>…</span>")
            btns.append(f"<button type='button' data-ft='page' data-page='{n}'"
                        f"{' class=cur' if n == page else ''}>{n}</button>")
            prev = n
        pager = (f"<div class='pager'><button type='button' data-ft='page' "
                 f"data-page='{max(1, page - 1)}'>‹</button>{''.join(btns)}"
                 f"<button type='button' data-ft='page' data-page='{min(data['pages'], page + 1)}'>"
                 f"›</button><span class='pinfo'>{first}–{last} of {total}</span></div>")
    state = {k: st[k] for k in (*FT_FACETS, *FT_TEXT, "from", "to", "sort", "dir",
                                "page", "per_page") if k not in fixed}
    return (f"<div class='ft-in' data-state='{_esc(json.dumps(state))}'>{tools}"
            f"<table class='ft-table'><tr>{''.join(th(c) for c in cols)}</tr>{rows}</table>"
            f"{pager}{''.join(_ft_pop(c, st, facets) for c in cols)}</div>")


def findings_table(args, fixed: dict | None = None, hide=(), refresh_ms: int = 10000,
                   url_state: bool = True) -> str:
    """The findings table component for a page. `fixed` filters (task / target
    page) always apply; `hide` drops columns; `url_state` mirrors the filters in
    the page URL so a view can be bookmarked."""
    fixed = fixed or {}
    try:
        st = _ft_state(args, fixed)
    except ServiceError:
        st = _ft_state({}, fixed)
    hide = set(hide)
    return (f"<div class='ft' data-fixed='{_esc(json.dumps(fixed))}' "
            f"data-hide='{_esc(','.join(sorted(hide)))}' data-refresh='{int(refresh_ms)}' "
            f"data-url='{1 if url_state else 0}'>{_findings_table_inner(st, fixed, hide)}</div>")


@app.route("/findings/table")
def findings_table_view():
    """The table block alone (what the component fetches). Page context comes as
    fixed filters in the query (`task_id` / `company_id`) and `hide`."""
    hide = {h for h in (request.args.get("hide") or "").split(",") if h}
    fixed = {}
    for k in ("task_id", "company_id"):
        if request.args.get("fx_" + k):
            fixed[k] = [request.args["fx_" + k]]
    try:
        st = _ft_state(request.args, fixed)
    except ServiceError as e:
        return Response(_esc(e), status=e.status, mimetype="text/html")
    return _findings_table_inner(st, fixed, hide)


@app.route("/finding/<fid>")
def finding_view(fid):
    try:
        d = svc_get_finding(fid)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("findings_all"))
    return page(f"<div class='card'><a href='{url_for('findings_all')}'>← Findings</a>"
                f"{_finding_detail_html(d, full_page=True)}</div>")


@app.route("/finding/<fid>/view")
def finding_fragment(fid):
    """The details HTML alone: what the popup loads."""
    try:
        return _finding_detail_html(svc_get_finding(fid))
    except ServiceError as e:
        return Response(f"<div class='fd'><p>{_esc(e)}</p></div>", status=e.status,
                        mimetype="text/html")


@app.route("/trace/<trace_id>/view")
def trace_view(trace_id):
    """One command's output, for an expanded 'other command' row."""
    try:
        cmd = svc_get_trace(trace_id, request.args.get("finding") or None)
    except ServiceError as e:
        return Response(_esc(e), status=e.status, mimetype="text/html")
    return _command_html(cmd, cmd.get("evidence_ranges"))


@app.route("/trace/<trace_id>/output")
def trace_output(trace_id):
    try:
        data, name = svc_trace_output(trace_id)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("findings_all"))
    return Response(data, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/finding/<fid>/retest", methods=["POST"])
def finding_retest(fid):
    """No-JS form fallback; the popup posts to the API."""
    try:
        svc_retest_finding(fid, request.form.get("note") or "")
        flash("Retest queued.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("finding_view", fid=fid))


@app.route("/finding/<fid>/retests/view")
def finding_retests_view(fid):
    """The Retest section alone (the popup reloads it while a retest runs)."""
    try:
        rts = svc_list_retests(fid)
    except ServiceError as e:
        return Response(_esc(e), status=e.status, mimetype="text/html")
    return _retests_html(fid, rts, (g().get_finding(fid) or {}).get("status"))


@app.route("/trace/<trace_id>/capture/<kind>")
def trace_capture_file(trace_id, kind):
    try:
        path, name, mime = svc_capture_file(trace_id, kind)
    except ServiceError as e:
        return Response(_esc(e), status=e.status, mimetype="text/plain")
    return send_file(path, mimetype=mime, as_attachment=True, download_name=name)


@app.route("/trace/<trace_id>/packets/view")
def trace_packets_view(trace_id):
    """One page of the packet list (HTML fragment for the details popup)."""
    try:
        d = svc_trace_packets(trace_id, request.args.get("page") or 1)
    except ServiceError as e:
        return Response(f"<div class='muted'>{_esc(e)}</div>", status=e.status,
                        mimetype="text/html")
    return _packets_html(trace_id, d)


# ---- JSON API for live updates (polled by the pages; no full reloads) --------
@app.route("/api/task/<tid>")
def api_task(tid):
    db = g()
    t = db.get_task(tid)
    if not t:
        return jsonify({"error": "not found"}), 404
    health = _task_health(t)
    terminal, finished_label = _finished_info(t, _task_state(t))
    return jsonify({
        "id": tid,
        "state": _task_state(t),
        "stalled": health["stalled"],
        "last_activity_age": health["last_activity_age"],
        "terminal": terminal,
        "finished_label": finished_label,
        "queue_position": _queue_position(tid),
        "spent_turns": t["spent_turns"], "budget_turns": t["budget_turns"],
        "spent_tokens": t["spent_tokens"], "budget_tokens": t["budget_tokens"],
        "intents": [{"summary": i["summary"], "status": i["status"]}
                    for i in db.list_intents(tid)],
        "facts": [f["summary"] for f in db.list_facts(tid)[-30:]],
        "approvals_html": _approvals_html(tid, [_ser_approval(a) for a in
                                                db.list_approvals(tid, limit=50)]),
        "approvals_pending": len(db.list_approvals(tid, status="pending")),
        "findings": [{"id": f["id"], "severity": f["severity"], "title": f["title"],
                      "status": f["status"], "evidence": (f["evidence"] or "")[:60]}
                     for f in db.list_findings(tid)],
    })


@app.route("/api/tasks")
def api_tasks():
    db = g()
    out = [
        {"id": t["id"], "title": t["title"], "goal": t["goal"][:70],
         "state": _task_state(t), "queue_position": _queue_position(t["id"]),
         "updated_at": t.get("updated_at") or 0, "company_id": t["company_id"]}
        for t in db.list_tasks()]
    # live retests (0.50.0), for the queue card only (kind=retest)
    with _QLOCK:
        live = [(e, st) for e, st in RUN_STATE.items() if _is_retest(e)]
    for e, st in live:
        if i := _retest_entry_info(db, e):
            out.append({"id": e, "title": i["title"], "href": i["href"], "kind": "retest",
                        "state": st, "queue_position": _queue_position(e)})
    return jsonify(out)


@app.route("/api/queue/reorder", methods=["POST"])
def api_queue_reorder():
    data = request.get_json(silent=True) or {}
    order = data.get("order") or []
    if not isinstance(order, list):
        return jsonify({"error": "order must be a list"}), 400
    new_order = reorder_queue([str(x) for x in order])
    return jsonify({"ok": True, "order": new_order})


@app.route("/api/findings")
def api_findings():
    db = g()
    return jsonify([
        {"id": f["id"], "severity": f["severity"], "title": f["title"],
         "status": f["status"], "evidence": (f["evidence"] or "")[:80]}
        for f in db.list_findings()])


# ---- Settings / authentication management -----------------------------------
@app.route("/settings", methods=["GET"])
def settings():
    src = ("credentials file" if webauth.load_creds(AUTH_FILE)
           else ("environment variables" if WEB_PASSWORD else "none (loopback, auth off)"))
    note = ("" if _auth_required() else
            "<div class='muted'>Auth is currently OFF because the UI is on loopback "
            "with no password set. Setting a password here turns it on.</div>")

    s = uisettings.load_settings(CFG)
    org_uri = branding.data_uri(s.get("org_logo_path", ""), s.get("org_logo_mime", ""))
    org_logo_html = (f"<img src='{url_for('org_logo')}' alt='org logo' "
                     f"style='max-height:48px;max-width:160px;border-radius:6px'>"
                     if org_uri else "<span class='muted'>no logo</span>")
    org_card = f"""
    <div class="card"><h2>Your organization (for reports)</h2>
      <div class="muted">Appears as the testing firm's branding on generated reports.</div>
      <form method="post" action="{url_for('settings_org')}" class="inline" style="margin-top:8px">
        <div><label>Organization name</label>
          <input name="org_name" value="{_html_escape(s.get('org_name',''))}"
            placeholder="Your organization name"></div>
        <button class="btn ghost sm">Save</button>
      </form>
      <div class="inline" style="gap:20px;align-items:center;margin-top:10px">
        <div>{org_logo_html}</div>
        <form method="post" action="{url_for('settings_org_logo')}"
              enctype="multipart/form-data" class="inline">
          <div><label>Organization logo (PNG/JPG/SVG, ≤2 MB)</label>
            <input type="file" name="logo" accept="image/*" required></div>
          <button class="btn ghost sm">Upload</button>
        </form>
      </div>
    </div>"""

    env_ar = os.environ.get("ARTEXNX_AUTO_RESUME", "").strip()
    ar_note = (f"<div class='muted'>Overridden by <code>ARTEXNX_AUTO_RESUME={_html_escape(env_ar)}"
               f"</code> in the service environment (currently "
               f"<b>{'on' if _auto_resume_enabled() else 'off'}</b>).</div>" if env_ar else "")
    tasks_card = f"""
    <div class="card"><h2>Tasks
      <span class="hint" title="{TIP['auto_resume']}">?</span></h2>
      <form method="post" action="{url_for('settings_tasks')}" class="inline">
        <label style="display:inline"><input type="checkbox" name="auto_resume_tasks"
          value="1" style="width:auto" {'checked' if s.get('auto_resume_tasks', True) else ''}>
          Resume tasks after a restart (upgrade / service restart)</label>
        <button class="btn ghost sm">Save</button>
      </form>
      {ar_note}
      <form method="post" action="{url_for('settings_approvals')}" class="inline"
            style="margin-top:10px">
        <div><label>Approve each tool call
          <span class="hint" title="{TIP['approve_tool_calls']}">?</span></label>
          <select name="approve_tool_calls">
            <option value="off" {'selected' if s['approve_tool_calls'] == 'off' else ''}>Off: run without asking</option>
            <option value="llm" {'selected' if s['approve_tool_calls'] == 'llm' else ''}>Calls the model proposes</option>
            <option value="all" {'selected' if s['approve_tool_calls'] == 'all' else ''}>Every call (also playbook rules)</option>
          </select></div>
        <div><label>Deny if unanswered after (minutes, 0 = never)</label>
          <input name="approval_timeout_minutes" type="number" min="0" max="10080"
            value="{s['approval_timeout_minutes']}" style="max-width:120px"></div>
        <button class="btn ghost sm">Save</button>
      </form>
      <form method="post" action="{url_for('settings_repeat')}" class="inline"
            style="margin-top:10px">
        <div><label>Don't repeat identical tool calls within (minutes, 0 = off)
          <span class="hint" title="{TIP['repeat_window']}">?</span></label>
          <input name="repeat_window_minutes" type="number" min="0"
            max="{uisettings.REPEAT_WINDOW_MAX}" value="{s['repeat_window_minutes']}"
            style="max-width:120px"></div>
        <button class="btn ghost sm">Save</button>
      </form>
      <form method="post" action="{url_for('settings_retest')}" class="inline"
            style="margin-top:10px">
        <div><label>Retest: most model turns per retest
          <span class="hint" title="{TIP['retest_turns']}">?</span></label>
          <input name="retest_max_turns" type="number" min="1"
            max="{uisettings.RETEST_MAX_TURNS_MAX}" value="{s['retest_max_turns']}"
            style="max-width:120px"></div>
        <button class="btn ghost sm">Save</button>
      </form>
      <form method="post" action="{url_for('settings_capture')}" class="inline"
            style="margin-top:10px">
        <label style="display:inline"><input type="checkbox" name="capture_pcaps" value="1"
          style="width:auto" {'checked' if s['capture_pcaps'] else ''}>
          Capture each command's traffic (pcap + TLS keys)
          <span class="hint" title="{TIP['capture']}">?</span></label>
        <div><label>Keep up to (MB per command)</label>
          <input name="pcap_cap_mb" type="number" min="1" max="{uisettings.PCAP_CAP_MAX_MB}"
            value="{s['pcap_cap_mb']}" style="max-width:120px"></div>
        <button class="btn ghost sm">Save</button>
      </form>
    </div>"""

    body = org_card + tasks_card + _reasoner_card() + _update_card() + _backup_card() + f"""
    <div class="card"><h2>Authentication
      <span class="hint" title="{TIP['auth']}">?</span></h2>
      <div class="muted">Current username: <b>{_display_user()}</b> ·
        source: {src} · credentials file: <code>{AUTH_FILE}</code></div>
      {note}
      <form method="post" action="{url_for('settings_save')}" style="margin-top:12px">
        <div class="row">
          <div><label title="{TIP['auth_user']}">Username</label>
            <input name="user" value="{_display_user()}" required></div>
        </div>
        <div class="row">
          <div><label title="{TIP['auth_pass']}">New password</label>
            <input name="password" type="password" required autocomplete="new-password"></div>
          <div><label>Confirm password</label>
            <input name="confirm" type="password" required autocomplete="new-password"></div>
        </div>
        <div style="margin-top:10px"><button>Update credentials</button></div>
      </form>
      <div class="muted" style="margin-top:10px">
        After saving, your browser may need to re-authenticate with the new
        credentials. You can also change these from the command line:
        <code>python3 scripts/reset-auth.py --user NAME --password PASS</code>.
      </div>
    </div>"""
    return page(body)


@app.route("/settings/save", methods=["POST"])
def settings_save():
    try:
        svc_save_credentials(request.form.get("user"), request.form.get("password") or "",
                             request.form.get("confirm") or "")
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    flash("Credentials updated. Your browser will re-authenticate with the new "
          "username/password on the next action.")
    return redirect(url_for("settings"))


def _fmt_ts(ts) -> str:
    try:
        return _time.strftime("%Y-%m-%d %H:%M %Z", _time.localtime(int(ts))) if ts else ""
    except (TypeError, ValueError, OverflowError):
        return ""


_CMP_BADGE = {"newer": "<span class='st st-done'>newer</span>",
              "same": "<span class='st'>current</span>",
              "older": "<span class='st st-queued'>older</span>",
              "unknown": "<span class='st'>?</span>"}


def _llm_opt_label(o: dict) -> str:
    """One line of the local model select: size, quality, fit, and status."""
    head = o["quant"] or o["name"]
    if not o["available"]:
        return f"{head} (download not configured yet)"
    parts = [head]
    if o["mb"]:
        parts.append(f"{o['mb'] / 1024:.1f} GB")
    if o["model"] == "bimo":
        parts.append(o["note"])
    if o["model"] == "bimo":
        parts.append(f"fits, {o['fits_ctx'] // 1024}k context" if o["fits"]
                     else "⚠ may not fit this host")
    if o["active"]:
        parts.append("● active")
    elif o["downloaded"]:
        parts.append("✓ downloaded")
    elif o["partial_pct"] is not None:
        parts.append(f"◐ partial {o['partial_pct']}%")
    if o["recommended"]:
        parts.append("★ recommended")
    return " · ".join(parts)


_LLM_PHASE_TEXT = {"preparing": "Preparing (fetching the installer)…",
                   "downloading": "Downloading…",
                   "verifying": "Verifying the SHA-256 checksum…",
                   "installing": "Switching: the installer is restarting the services…",
                   "finishing": "Finishing…",
                   "deleting": "Deleting…"}


def _llm_progress_html(p: dict) -> str:
    """The model job status line + progress bar (the card's JS re-renders it live)."""
    esc = _html_escape
    if p["state"] == "queued":
        return (f"<div>{esc(p['action'].capitalize())} of <b>{esc(p['name'])}</b> "
                "requested; the updater picks it up within a minute…</div>"
                "<progress style='width:100%'></progress>")
    if p["state"] == "running":
        txt = _LLM_PHASE_TEXT.get(p["phase"], "Working…")
        size = (f" {p['bytes'] / 1048576:,.0f} of {p['total'] / 1048576:,.0f} MB"
                if p["phase"] == "downloading" and p["total"] else "")
        bar = (f"<progress style='width:100%' max='100' value='{p['pct']}'></progress>"
               if p["pct"] is not None and p["phase"] == "downloading"
               else "<progress style='width:100%'></progress>")
        return (f"<div>{esc(p['action'].capitalize())} <b>{esc(p['name'])}</b>: "
                f"{esc(txt)}{esc(size)}</div>{bar}")
    last = p.get("last") or {}
    if last.get("state") == "failed":
        return ("<div class='st st-failed'>Last model job failed: "
                f"{esc(last.get('message') or '')}</div>")
    if last.get("state") == "success" and last.get("llm_action"):
        return f"<div class='muted'>Last model job: {esc(last.get('message') or '')}</div>"
    return ""


def _llm_model_form() -> str:
    info = svc_llm_models()
    esc = _html_escape
    cur = {"bimo": "Bimo-7B", "test": "test model", "file": "your own GGUF"}.get(
        info["installed"], "none on this host")
    if info["installed_quant"]:
        cur += f" {info['installed_quant']}"
    opts = info["options"]
    act = next((o for o in opts if o["active"]), None)
    if act:                                  # what the server actually loads
        cur = act["name"]
    prog = info["progress"]
    busy = prog["state"] != "idle" or updater.read_status().get("state") == "running"
    usable = [o for o in opts if o["available"]]
    pick = (next((o for o in usable if o["active"]), None)
            or next((o for o in usable if o["recommended"]), None)
            or (usable[0] if usable else (opts[0] if opts else None)))

    def option(o: dict) -> str:
        data = (f"data-dl='{int(o['downloaded'])}' data-act='{int(o['active'])}' "
                f"data-part='{int(o['partial_pct'] is not None)}' "
                f"data-fit='{int(o['fits'])}' data-name='{esc(o['name'])}'")
        # A select whose options are all disabled renders blank: keep the pick enabled
        # (the buttons stay disabled through data-can).
        dis = "" if o["available"] or o is pick else "disabled"
        sel = " selected" if o is pick else ""
        return f"<option value='{o['id']}' {data} {dis}{sel}>{esc(_llm_opt_label(o))}</option>"

    groups: dict = {}
    for o in opts:
        groups.setdefault(o["group"], []).append(option(o))
    sel_html = "".join(f"<optgroup label='{esc(g)}'>{''.join(v)}</optgroup>"
                       for g, v in groups.items())
    can = info["can_apply"] and bool(usable)
    why = ("" if info["can_apply"] else
           f"<div class='muted'>Not available here: {esc(info['reason'])}</div>")
    warn = ("" if info["llama_cpp_pinned"] else
            "<div class='muted'>llama.cpp is not pinned yet in "
            "<code>scripts/llm-pins.conf</code>, so the installer cannot fetch "
            "<code>llama-server</code> itself.</div>")
    no_srv = ("" if info["has_server"] else
              "<div class='muted'>No local model server on this host yet: Switch installs "
              "one. Download and Delete need it.</div>")
    return f"""
      <form method="post" action="{url_for('settings_llm_model')}" id="llm-form"
            style="margin-top:12px" data-can="{int(can)}" data-busy="{int(busy)}"
            data-srv="{int(info['has_server'])}">
        <div><label>Local model on this host
          <span class="hint" title="{TIP['llm_model']}">?</span>
          <span class="muted">(running: <b>{esc(cur)}</b>)</span></label>
          <select name="choice" id="llm-choice">{sel_html}</select></div>
        <div class="muted" style="margin-top:4px">● active · ✓ downloaded ·
          ◐ partly downloaded (Download resumes it) · ★ recommended for this host ·
          ⚠ may not fit: usable, but expect it to be very slow or to swap</div>
        <div id="llm-note" class="muted" style="margin-top:4px"></div>
        <div class="inline" style="margin-top:8px">
          <button class="btn ghost sm" name="action" value="download" id="llm-dl">Download</button>
          <button class="btn ghost sm" name="action" value="switch" id="llm-sw">Switch to this model</button>
          <label style="display:inline"><input type="checkbox" name="force" value="1"
            style="width:auto"> interrupt running tasks (switch)</label>
          <button class="btn ghost sm" name="action" value="delete" id="llm-del">Delete</button>
        </div>
      </form>
      <div id="llm-prog" data-state="{esc(prog['state'])}" style="margin-top:8px">{_llm_progress_html(prog)}</div>
      {why}{warn}{no_srv}
      <script>
      (function(){{
        var f=document.getElementById('llm-form'); if(!f) return;
        var sel=document.getElementById('llm-choice'), note=document.getElementById('llm-note');
        var dl=document.getElementById('llm-dl'), sw=document.getElementById('llm-sw'),
            del=document.getElementById('llm-del');
        var can=f.dataset.can==='1', busy=f.dataset.busy==='1', srv=f.dataset.srv==='1';
        function sync(){{
          var o=sel.options[sel.selectedIndex]; if(!o) return; var d=o.dataset;
          var off=!can||busy||o.disabled;
          dl.disabled=off||!srv||d.dl==='1'||d.act==='1';
          sw.disabled=off||d.act==='1';
          del.disabled=off||!srv||d.act==='1'||!(d.dl==='1'||d.part==='1');
          var t=d.act==='1'?'The model server runs this model now.':
                d.dl==='1'?'Downloaded: switching to it needs no new download.':
                d.part==='1'?'Partly downloaded: Download resumes it.':
                'Not downloaded: Download fetches it without switching; Switch downloads it first.';
          if(d.fit==='0') t+=' ⚠ It may not fit this host: expect it to be very slow or to swap.';
          if(busy) t+=' (a model or software update job is in progress)';
          note.textContent=t;
        }}
        sel.addEventListener('change',sync); sync();
        del.addEventListener('click',function(e){{
          var o=sel.options[sel.selectedIndex];
          if(!confirm('Delete the downloaded '+(o?o.dataset.name:'model')+'?')) e.preventDefault(); }});
        sw.addEventListener('click',function(e){{
          var o=sel.options[sel.selectedIndex];
          if(o&&o.dataset.fit==='0'&&!confirm(o.dataset.name+' may not fit this host and '+
             'could be very slow or swap. Switch anyway?')) e.preventDefault(); }});
        var box=document.getElementById('llm-prog'), last=null;
        var txt={{preparing:'Preparing (fetching the installer)…',downloading:'Downloading…',
          verifying:'Verifying the SHA-256 checksum…',
          installing:'Switching: the installer is restarting the services…',
          finishing:'Finishing…',deleting:'Deleting…'}};
        function fmt(s){{ s=Math.max(0,Math.round(s)); var m=Math.floor(s/60);
          return m>=60?Math.floor(m/60)+'h '+(m%60)+'m':m+'m '+(s%60)+'s'; }}
        function mb(n){{ return Math.round(n/1048576).toLocaleString(); }}
        function render(p){{
          if(p.state==='idle'){{ location.reload(); return false; }}
          var act=(p.action||'').charAt(0).toUpperCase()+(p.action||'').slice(1);
          var head=document.createElement('div'), b=document.createElement('b');
          b.textContent=p.name||'';
          var bar=document.createElement('progress'); bar.style.width='100%';
          var line;
          if(p.state==='queued'){{
            head.appendChild(document.createTextNode(act+' of '));
            line=' requested; the updater picks it up within a minute…';
          }} else {{
            head.appendChild(document.createTextNode(act+' '));
            line=': '+(txt[p.phase]||'Working…');
            if(p.phase==='downloading'&&p.total){{
              line+=' '+mb(p.bytes)+' of '+mb(p.total)+' MB';
              var now=Date.now();
              if(last&&p.bytes>last.b){{
                var rate=(p.bytes-last.b)/((now-last.t)/1000);
                line+=' · '+(rate/1048576).toFixed(1)+' MB/s · about '+
                      fmt((p.total-p.bytes)/rate)+' left';
              }}
              last={{b:p.bytes,t:now}};
              if(p.pct!==null&&p.pct!==undefined){{ bar.max=100; bar.value=p.pct; }}
            }}
          }}
          head.appendChild(b); head.appendChild(document.createTextNode(line));
          box.replaceChildren(head,bar);
          return true;
        }}
        function poll(){{
          fetch('/api/v1/settings/reasoner/model/progress',{{headers:{{'Accept':'application/json'}}}})
            .then(function(r){{ if(!r.ok) throw r; return r.json(); }})
            .then(function(j){{ if(render(j.data||j)) setTimeout(poll,2000); }})
            // the WebUI itself restarts during a switch: keep trying
            .catch(function(){{ setTimeout(poll,3000); }});
        }}
        if(box.dataset.state!=='idle') setTimeout(poll,1500);
      }})();
      </script>"""


def _reasoner_card() -> str:
    st = svc_reasoner_state()
    esc = _html_escape

    def sel(name: str, cur: str, inherit_label: str) -> str:
        opts = [("", inherit_label), ("claude", "Claude (claude CLI)"),
                ("local", "Local model (llama-server)")]
        return (f"<select name='{name}'>" + "".join(
            f"<option value='{v}' {'selected' if v == cur else ''}>{esc(lbl)}</option>"
            for v, lbl in opts) + "</select>")

    cfg_r = st["config"]["reasoner"] or "claude"
    ov = st["overrides"]
    eff = st["effective"]
    roles = "".join(
        f"<div><label>{r.capitalize()} <span class='muted'>(now: <b>{eff[r]}</b>)</span></label>"
        f"{sel('reasoner_' + r, ov['reasoner_' + r], 'Same as default')}</div>"
        for r in ("planner", "worker", "retester"))
    h = st["health"]
    if h is None:
        health = "<span class='muted'>not in use</span>"
    elif h.get("ok"):
        health = "<span class='st st-done'>reachable</span>"
    else:
        health = (f"<span class='st st-failed'>unreachable</span> "
                  f"<span class='muted'>{esc(str(h.get('error', ''))[:160])}</span>")
    ua = st["llm_unavailable_action"]
    return f"""
    <div class="card"><h2>Reasoner
      <span class="hint" title="{TIP['reasoner']}">?</span></h2>
      <div class="muted">Which model makes the planner / worker / retester decisions.
        Either way the model only proposes JSON actions; the harness checks scope
        and runs the tools. Changes apply from the next task run.</div>
      <form method="post" action="{url_for('settings_reasoner')}" style="margin-top:8px">
        <div class="row">
          <div><label>Default reasoner</label>
            {sel('reasoner', ov['reasoner'], f'From config.json ({cfg_r})')}</div>
          {roles}
        </div>
        <div class="row" style="margin-top:8px">
          <div><label>When the local model is unavailable
            <span class="hint" title="{TIP['llm_unavailable']}">?</span></label>
            <select name="llm_unavailable_action">
              <option value="pause" {'selected' if ua == 'pause' else ''}>Pause the task (keep data local)</option>
              <option value="fallback_claude" {'selected' if ua == 'fallback_claude' else ''}>Fall back to Claude (sends that prompt to Anthropic)</option>
            </select></div>
        </div>
        <div style="margin-top:10px"><button class="btn ghost sm">Save</button></div>
      </form>
      {_llm_model_form()}
      <div class="muted" style="margin-top:10px">Local model server:
        <code>{esc(st['llm_url'])}</code> · {health} · format <code>{esc(st['llm_format'])}</code>
        · token {'set' if st['llm_token_set'] else 'not set'}
        · tool output shown to the model: {st['tool_output_chars']} chars
        <br>Server address, token and model are install-time settings
        (<code>config.json</code> keys <code>llm_url</code>, <code>llm_token</code>,
        <code>llm_model</code>).</div>
    </div>"""


def _update_card() -> str:
    s = svc_update_state()
    esc = _html_escape
    ref = s["installed_ref"]
    head = (f"Running <b>{esc(s['running_version'])}</b> · installed from "
            f"<code>{esc(s['repo'])}</code> @ <b>{esc(ref or 'unknown branch')}</b>")
    if s["restart_pending"]:
        head += (f" · <span class='st st-queued'>version {esc(s['installed_version'])} is "
                 "on disk — restart artexnx-web to load it</span>")
    if s["mode"] == "web":
        head += ("<br>This host runs the web + logic services only; updating here does "
                 "not update the remote tool agent (update it on that host).")

    st = s["status"]
    status_html = ""
    if st.get("state") == "running":
        status_html = (
            f"<div style='margin-top:10px'><span class='st st-running'>● updating</span> "
            f"to <b>{esc(st.get('ref', ''))}</b> ({esc(st.get('from_version', ''))} → "
            f"{esc(st.get('to_version') or '…')}) · {esc(st.get('phase', ''))} · started "
            f"{_fmt_ts(st.get('started_at'))}<div class='muted'>The services restart "
            "during the update; this page reconnects by itself.</div></div>")
    elif st.get("state") in ("success", "failed"):
        badge = ("<span class='st st-done'>✓ last update succeeded</span>"
                 if st["state"] == "success" else
                 "<span class='st st-failed'>✕ last update failed</span>")
        status_html = (f"<div style='margin-top:10px'>{badge} {esc(st.get('message', ''))} "
                       f"<span class='muted'>({_fmt_ts(st.get('finished_at'))})</span></div>")
    hist = st.get("history") or []
    if hist:
        rows = "".join(
            f"<tr><td>{_fmt_ts(h.get('finished_at'))}</td><td>{esc(str(h.get('state')))}</td>"
            f"<td>{esc(str(h.get('ref') or ''))}</td>"
            f"<td>{esc(str(h.get('from_version') or ''))} → {esc(str(h.get('to_version') or ''))}</td>"
            f"<td>{esc(str(h.get('requested_by') or ''))}</td>"
            f"<td class='muted'>{esc(str(h.get('message') or ''))}</td></tr>" for h in hist)
        status_html += ("<details style='margin-top:6px'><summary class='muted'>Update history"
                        f"</summary><div style='overflow:hidden;margin:6px 0'>{_pg_ctl('update-history')}</div>"
                        f"<table{_pg('update-history', 'update')}><tr><th>Finished</th><th>Result</th><th>Branch</th>"
                        f"<th>Version</th><th>By</th><th>Message</th></tr>{rows}</table></details>")

    pend = s["pending"]
    pend_html = ""
    if pend.get("ref"):
        when = ("now (starting…)" if int(pend.get("run_at", 0)) <= _time.time() + 30
                else _fmt_ts(pend.get("run_at")))
        pend_html = (
            f"<div style='margin-top:10px' class='inline'><span class='st st-queued'>"
            f"⏲ update to <b>{esc(str(pend['ref']))}</b> scheduled for {esc(when)}</span>"
            f"<span class='muted'>by {esc(str(pend.get('requested_by') or '?'))}</span>"
            f"<form method='post' action='{url_for('update_cancel')}' class='inline'>"
            f"<button class='btn sm ghost'>Cancel</button></form></div>")

    chk = s["last_check"]
    check_html = (f"<form method='post' action='{url_for('update_check')}' class='inline' "
                  f"style='margin-top:12px'><button class='btn ghost sm'>Check for updates</button>"
                  f"<span class='muted'>"
                  f"{('last checked ' + _fmt_ts(chk['checked_at'])) if chk else 'not checked yet'}"
                  f"</span></form>")
    cs = s["check_schedule"]
    sched_opts = "".join(
        f"<option value='{v}'{' selected' if cs['schedule'] == v else ''}>{lbl}</option>"
        for v, lbl in (("off", "Off (manual only)"), ("hourly", "Every hour"),
                       ("daily", "Daily"), ("weekly", "Weekly")))
    day_opts = "".join(
        f"<option value='{d}'{' selected' if cs['day'] == d else ''}>{d.capitalize()}</option>"
        for d in uisettings.UPDATE_CHECK_DAYS)
    next_txt = (f"next check {_fmt_ts(cs['next_check'])}" if cs["next_check"]
                else "automatic checks are off")
    sched_html = f"""
      <form method="post" action="{url_for('settings_update_schedule')}" id="upd-sched"
            style="margin-top:12px">
        <div class="row">
          <div style="max-width:200px"><label title="{TIP['update_check_schedule']}">
            Check automatically</label>
            <select name="schedule" id="upd-sched-sel">{sched_opts}</select></div>
          <div style="max-width:130px" class="upd-sched-at"><label>At (server time)</label>
            <input type="time" name="time" value="{esc(cs['time'])}"></div>
          <div style="max-width:130px" class="upd-sched-day"><label>On</label>
            <select name="day">{day_opts}</select></div>
        </div>
        <div style="margin-top:8px" class="inline"><button class="btn sm">Save schedule</button>
          <span class="muted">{esc(next_txt)} · checks only, updates are never applied
          automatically</span></div>
      </form>
      <script>
      (function(){{
        var sel=document.getElementById('upd-sched-sel'); if(!sel) return;
        function sync(){{
          var v=sel.value;
          document.querySelectorAll('#upd-sched .upd-sched-at').forEach(function(e){{
            e.hidden=!(v==='daily'||v==='weekly'); }});
          document.querySelectorAll('#upd-sched .upd-sched-day').forEach(function(e){{
            e.hidden=v!=='weekly'; }});
        }}
        sel.addEventListener('change',sync); sync();
      }})();
      </script>"""
    avail = s["update_available"]
    if avail:
        sched_html = (f"<div style='margin-top:10px'><span class='st st-done'>⬆ newer version "
                      f"available: {', '.join(esc(b['name']) + ' ' + esc(b['version']) for b in avail)}"
                      "</span> <span class='muted'>apply it below when you are ready</span></div>"
                      + sched_html)
    table_html = form_html = ""
    if chk and chk.get("error"):
        table_html = f"<div class='st st-failed' style='margin-top:8px'>{esc(chk['error'])}</div>"
    elif chk:
        rows = "".join(
            f"<tr><td><code>{esc(b['name'])}</code>"
            f"{' <span class=muted>(installed)</span>' if b['name'] == ref else ''}</td>"
            f"<td>{esc(b['version']) or '<span class=muted>' + esc(b['error']) + '</span>'}</td>"
            f"<td>{_CMP_BADGE[b['compare']]}</td></tr>" for b in chk["branches"])
        table_html = ("<table style='margin-top:8px'><tr><th>Branch</th><th>Version</th>"
                      f"<th>vs running {esc(s['running_version'])}</th></tr>{rows}</table>")
        usable = [b for b in chk["branches"] if b["version"]]
        if not s["can_apply"]:
            form_html = f"<div class='muted' style='margin-top:10px'>{esc(s['reason'])}</div>"
        elif st.get("state") == "running":
            form_html = ""
        elif usable:
            default = ref if any(b["name"] == ref for b in usable) else usable[0]["name"]
            opts = "".join(
                f"<option value='{esc(b['name'])}'{' selected' if b['name'] == default else ''}>"
                f"{esc(b['name'])} — {esc(b['version'])} ({b['compare']})</option>"
                for b in usable)
            force_html = ""
            if s["active_runs"]:
                force_html = (
                    f"<div style='margin-top:6px'><label style='display:inline'>"
                    f"<input type='checkbox' name='force' value='1' style='width:auto'> "
                    f"Interrupt the {s['active_runs']} running/queued task(s) if applying now "
                    "(they can be restarted afterwards)</label></div>")
            form_html = f"""
      <form method="post" action="{url_for('update_apply')}" id="upd-form" style="margin-top:12px">
        <div class="row">
          <div style="max-width:320px"><label title="{TIP['update_branch']}">Branch</label>
            <select name="ref">{opts}</select></div>
          <div><label title="{TIP['update_when']}">When</label>
            <div class="inline">
              <label style="display:inline"><input type="radio" name="when" value="now"
                checked style="width:auto"> Apply now</label>
              <label style="display:inline"><input type="radio" name="when" value="schedule"
                style="width:auto"> Schedule</label>
              <input type="datetime-local" name="run_at_local" id="upd-at" style="max-width:220px">
            </div></div>
        </div>
        <input type="hidden" name="run_at" id="upd-run-at" value="now">
        {force_html}
        <div style="margin-top:10px"><button>Apply update</button>
          <span class="muted">Services restart automatically.</span></div>
      </form>"""

    live = st.get("state") == "running" or bool(pend.get("ref"))
    script = f"""
    <script>
    (function(){{
      var f=document.getElementById('upd-form');
      if(f){{ f.addEventListener('submit',function(ev){{
        var when=f.querySelector('input[name=when]:checked').value;
        var hid=document.getElementById('upd-run-at');
        if(when==='schedule'){{
          var v=document.getElementById('upd-at').value;
          if(!v){{ ev.preventDefault(); alert('Pick a date and time for the update.'); return; }}
          hid.value=new Date(v).toISOString();   // browser-local time -> UTC
        }} else {{
          hid.value='now';
          if(!confirm('Update now? The ARTEX-NX services will restart.')) ev.preventDefault();
        }}
      }}); }}
      var live={'true' if live else 'false'};
      if(!live) return;
      var running={json.dumps(RUNNING_VERSION)}, seen={json.dumps(st.get('updated_at', 0))};
      var el=document.getElementById('upd-live');
      function poll(){{
        fetch('{url_for('api_v1.get_update_status')}',{{headers:{{'Accept':'application/json'}}}})
          .then(function(r){{ if(!r.ok) throw r; return r.json(); }})
          .then(function(d){{
            var st=d.status||{{}};
            if(d.running_version!==running || (st.updated_at||0)!==seen){{ location.reload(); return; }}
            el.textContent=st.state==='running' ? 'Updating ('+(st.phase||'')+')…' : '';
            setTimeout(poll, (d.pending&&d.pending.ref&&d.pending.run_at*1000-Date.now()>120000)?30000:3000);
          }})
          .catch(function(){{ el.textContent='WebUI restarting — reconnecting…'; setTimeout(poll,3000); }});
      }}
      setTimeout(poll,3000);
    }})();
    </script>"""

    return f"""
    <div class="card" id="updates"><h2>Software updates
      <span class="hint" title="{TIP['updates']}">?</span></h2>
      <div class="muted">{head}</div>
      {status_html}{pend_html}
      <div class="muted" id="upd-live"></div>
      {sched_html}{check_html}{table_html}{form_html}
    </div>{script}"""


@app.route("/settings/update/check", methods=["POST"])
def update_check():
    data = svc_update_check(force=True)
    if data.get("error"):
        flash(f"Update check failed: {data['error']}")
    else:
        newer = [b["name"] for b in data["branches"] if b["compare"] == "newer"]
        flash(f"Newer version available on: {', '.join(newer)}." if newer
              else "No newer version on any branch.")
    return redirect(url_for("settings") + "#updates")


@app.route("/settings/update/schedule", methods=["POST"])
def settings_update_schedule():
    try:
        cs = svc_set_update_schedule(request.form.get("schedule"), request.form.get("time"),
                                     request.form.get("day"))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings") + "#updates")
    flash(f"Automatic update checks: {cs['schedule']}"
          + (f" — next check {_fmt_ts(cs['next_check'])}." if cs["next_check"] else ".")
          + (" Updates are only checked, never applied automatically."
             if cs["schedule"] != "off" else ""))
    return redirect(url_for("settings") + "#updates")


@app.route("/settings/update/apply", methods=["POST"])
def update_apply():
    try:
        r = svc_update_apply(request.form.get("ref") or "", request.form.get("run_at") or "now",
                             force=request.form.get("force") == "1")
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings") + "#updates")
    flash(f"Update to '{r['ref']}' starting — the services will restart shortly."
          if r["immediate"] else
          f"Update to '{r['ref']}' scheduled for {_fmt_ts(r['run_at'])}.")
    return redirect(url_for("settings") + "#updates")


@app.route("/settings/update/cancel", methods=["POST"])
def update_cancel():
    try:
        flash("Scheduled update cancelled." if svc_update_cancel()
              else "No update was pending.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("settings") + "#updates")


def _backup_card() -> str:
    esc = _html_escape
    rows = []
    for b in svc_backup_list():
        if b.get("error"):
            rows.append(f"<tr><td><code>{esc(b['name'])}</code></td><td colspan=4>"
                        f"<span class='st st-failed'>unreadable</span></td></tr>")
            continue
        size = f"{b['bytes'] / 1048576:.1f} MB" if b["bytes"] >= 104858 else f"{b['bytes'] // 1024} KB"
        extra = " · logs" if b.get("include_logs") else ""
        extra += " · captures" if b.get("include_captures") else ""
        extra += " · system files" if b.get("include_system") else ""
        n = esc(b["name"])
        rows.append(f"""<tr><td><code>{n}</code>{f"<div class='muted'>{esc(b['label'])}</div>" if b.get('label') else ''}</td>
          <td>{esc(_fmt_ts(b.get('created_at')))}</td><td>{esc(b.get('app_version', ''))}{extra}</td>
          <td>{size}</td>
          <td><div class="inline">
            <a class="btn ghost sm" href="{url_for('backup_download', name=b['name'])}">Download</a>
            <form method="post" action="{url_for('backup_restore', name=b['name'])}" class="inline"
                  onsubmit="return confirm('Replace ALL data on this instance with {n}?')">
              <label style="display:inline" title="Restore replaces every target, task, finding, setting, playbook and login with the backup's. A pre-restore backup is taken first."><input type="checkbox" name="confirm" value="1" style="width:auto" required> replace all data</label>
              <label style="display:inline" title="Also restore the tool-agent and local-model-server URL/token and the reasoner choice from the backup. Leave off when moving to a new host (its own links are kept)."><input type="checkbox" name="restore_connection" value="1" style="width:auto"> agent link</label>
              <button class="btn sm">Restore</button></form>
            <form method="post" action="{url_for('backup_delete', name=b['name'])}" class="inline"
                  onsubmit="return confirm('Delete {n}?')"><button class="btn ghost sm">Delete</button></form>
          </div></td></tr>""")
    table = (f"<table{_pg('backups', 'backup')}><tr><th>Backup</th><th>Created</th><th>Version</th><th>Size</th><th></th></tr>"
             + "".join(rows) + "</table>") if rows else "<div class='muted'>No backups yet.</div>"
    return f"""
    <div class="card" id="backup"><h2>Backup &amp; restore
      <span class="hint" title="{TIP['backup']}">?</span> {_pg_ctl('backups')}</h2>
      <div class="muted">One file with this whole instance: database (targets, tasks,
        findings, traffic, playbook learning), per-target files, settings, WebUI login,
        playbooks, bounty importer settings and exports, config.json, custom report
        templates, themes and importers. Stored in <code>{esc(backup.backups_dir(CFG))}</code>.
        Backups hold password hashes and tokens — keep downloaded copies safe.</div>
      <form method="post" action="{url_for('backup_create')}" class="inline" style="margin-top:10px">
        <div><label>Label (optional)</label><input name="label" maxlength="40" placeholder="before-upgrade"></div>
        <label style="display:inline"><input type="checkbox" name="include_logs" value="1"
          style="width:auto"> include logs</label>
        <label style="display:inline" title="Packet captures (pcap + TLS keys) under the per-target files; can be large">
          <input type="checkbox" name="include_captures" value="1" style="width:auto"> include captures</label>
        <button class="btn sm">Create backup</button>
      </form>
      <div style="margin-top:12px">{table}</div>
      <form method="post" action="{url_for('backup_upload')}" enctype="multipart/form-data"
            class="inline" style="margin-top:12px">
        <div><label>Upload a backup (to restore it here)</label>
          <input type="file" name="backup" accept=".gz,application/gzip" required></div>
        <button class="btn ghost sm">Upload</button>
      </form>
      <div class="muted" style="margin-top:10px">Restoring needs no running or queued tasks,
        takes a <i>pre-restore</i> backup first, and brings tasks that were running back as
        <i>interrupted</i> (never auto-resumed). Restart <code>artexnx-web</code> afterwards.
        Not included: the Claude CLI login (run <code>claude</code> once on a new host), the
        scanner tools, and the root-only service files / agent token — for those use
        <code>sudo python3 scripts/artexnx-backup.py create --system</code>.</div>
    </div>"""


@app.route("/settings/backup/create", methods=["POST"])
def backup_create():
    try:
        info = svc_backup_create(request.form.get("include_logs") == "1",
                                 request.form.get("label") or "",
                                 request.form.get("include_captures") == "1")
        flash(f"Backup created: {info['name']}")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("settings") + "#backup")


@app.route("/settings/backup/<name>/download")
def backup_download(name):
    try:
        path = svc_backup_path(name)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings") + "#backup")
    return send_file(path, mimetype="application/gzip", as_attachment=True, download_name=name)


@app.route("/settings/backup/upload", methods=["POST"])
def backup_upload():
    try:
        info = svc_backup_upload(request.files.get("backup"))
        flash(f"Backup uploaded and verified: {info['name']} (ARTEX-NX "
              f"{info.get('app_version', '?')}). Use Restore to apply it.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("settings") + "#backup")


@app.route("/settings/backup/<name>/restore", methods=["POST"])
def backup_restore(name):
    try:
        rep = svc_backup_restore(name, request.form.get("confirm") == "1",
                                 request.form.get("restore_connection") == "1")
        flash(f"Restored from {name}. Safety backup of the previous state: "
              f"{rep.get('safety_backup') or 'none'}. " + " ".join(rep.get("notes", [])))
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("settings") + "#backup")


@app.route("/settings/backup/<name>/delete", methods=["POST"])
def backup_delete(name):
    try:
        svc_backup_delete(name)
        flash(f"Deleted {name}.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("settings") + "#backup")


@app.route("/settings/org", methods=["POST"])
def settings_org():
    uisettings.save_settings(CFG, {"org_name": (request.form.get("org_name") or "").strip()})
    flash("Organization name saved.")
    return redirect(url_for("settings"))


@app.route("/settings/reasoner", methods=["POST"])
def settings_reasoner():
    keys = (*uisettings.REASONER_KEYS, "llm_unavailable_action")
    try:
        svc_set_reasoner({k: request.form.get(k, "") for k in keys if k in request.form})
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    flash("Reasoner settings saved. They apply from the next task run.")
    return redirect(url_for("settings"))


@app.route("/approvals")
def approvals_page():
    """Every tool call waiting for approval, across tasks."""
    db = g()
    rows = db.list_approvals(status="pending")
    by_task: dict = {}
    for a in rows:
        by_task.setdefault(a["task_id"], []).append(_ser_approval(a))
    cards = []
    for tid, items in by_task.items():
        tk = db.get_task(tid) or {"title": tid[:8]}
        cards.append(
            f"<div class='card'><h2><a href='{url_for('task_view', tid=tid)}'>"
            f"{_html_escape(tk['title'])}</a></h2>"
            f"<table{_pg('approvals', 'call')}>{_approvals_html(tid, items)}</table></div>")
    mode = uisettings.load_settings(CFG)["approve_tool_calls"]
    head = (f"<div class='card'><h2>Tool calls awaiting approval "
            f"<span class='hint' title=\"{TIP['approve_tool_calls']}\">?</span> {_pg_ctl('approvals')}</h2>"
            f"<div class='muted'>Approval mode: <b>{_html_escape(mode)}</b> "
            f"(<a href='{url_for('settings')}'>Settings → Tasks</a>)</div></div>")
    return page(head + ("".join(cards) or
                        "<div class='card muted'>Nothing is waiting for approval.</div>"))


@app.route("/settings/approvals", methods=["POST"])
def settings_approvals():
    try:
        s = svc_set_approval_settings(request.form.get("approve_tool_calls"),
                                      request.form.get("approval_timeout_minutes"))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    flash({"off": "Tool calls run without asking.",
           "llm": "Tool calls the MODEL proposes now wait for your approval.",
           "all": "Every tool call now waits for your approval."}[s["approve_tool_calls"]])
    return redirect(url_for("settings"))


@app.route("/task/<tid>/approval/<aid>", methods=["POST"])
def task_approval(tid, aid):
    try:
        a = svc_decide_approval(tid, aid, request.form.get("decision", ""),
                                request.form.get("note", ""))
        flash(f"{a['tool']} call {a['status']}.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("task_view", tid=tid))


@app.route("/settings/reasoner/model", methods=["POST"])
def settings_llm_model():
    choice = request.form.get("choice", "")
    if choice:                                   # "bimo:Q5_K_M" | "test"
        model, _, quant = choice.partition(":")
    else:                                        # older form: model + size selects
        model = request.form.get("model", "")
        # the size select is ignored for the test model
        quant = request.form.get("quant", "") if model == "bimo" else ""
    action = request.form.get("action", "switch")
    try:
        svc_llm_model_request(model, force=request.form.get("force") == "1",
                              quant=quant, action=action)
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    flash({"download": "Model download requested. Progress shows under Reasoner; the "
                       "model server keeps running and nothing restarts.",
           "delete": "Model delete requested; the list updates when the updater has "
                     "run (within a minute)."}.get(
        action, "Local model switch requested. The updater re-runs the installer now and "
                "restarts the services; progress shows under Reasoner."))
    return redirect(url_for("settings"))


@app.route("/settings/tasks", methods=["POST"])
def settings_tasks():
    on = svc_set_auto_resume(request.form.get("auto_resume_tasks") == "1")
    flash("Tasks will be resumed after a restart." if on else
          "Tasks will NOT be resumed after a restart; restart them manually.")
    return redirect(url_for("settings"))


@app.route("/settings/repeat", methods=["POST"])
def settings_repeat():
    try:
        s = svc_set_repeat_window(request.form.get("repeat_window_minutes"))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    m = s["repeat_window_minutes"]
    flash(f"Identical tool calls within {m} min in the same task are not repeated."
          if m else "Repeat guard off: identical tool calls always run.")
    return redirect(url_for("settings"))


@app.route("/settings/retest", methods=["POST"])
def settings_retest():
    try:
        s = svc_set_retest_turns(request.form.get("retest_max_turns"))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    flash(f"A retest may take up to {s['retest_max_turns']} model turns.")
    return redirect(url_for("settings"))


@app.route("/settings/capture", methods=["POST"])
def settings_capture():
    try:
        s = svc_set_capture_settings(request.form.get("capture_pcaps") == "1",
                                     request.form.get("pcap_cap_mb"))
    except ServiceError as e:
        flash(str(e)); return redirect(url_for("settings"))
    flash(f"Packet capture on: up to {s['pcap_cap_mb']} MB per command."
          if s["capture_pcaps"] else "Packet capture off.")
    return redirect(url_for("settings"))


@app.route("/settings/logo", methods=["POST"])
def settings_org_logo():
    f = request.files.get("logo")
    if not f or not f.filename:
        flash("No file selected."); return redirect(url_for("settings"))
    try:
        svc_set_org_logo(f.filename, f.read())
        flash("Organization logo uploaded.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("settings"))


@app.route("/settings/logo.img")
def org_logo():
    s = uisettings.load_settings(CFG)
    p = s.get("org_logo_path", "")
    if not p or not os.path.exists(p):
        return Response(status=404)
    with open(p, "rb") as fh:
        return Response(fh.read(), mimetype=s.get("org_logo_mime") or "image/png")


@app.route("/help")
def help_page():
    return page(HELP_BODY)


# ---- Logs: view / download / level / retention ------------------------------
def _apply_retention(days: int) -> None:
    """Regenerate the logrotate conf the daily timer runs, so a new retention
    takes effect without root. Best-effort: logs a warning if it can't write."""
    try:
        run_user = os.environ.get("ARTEXNX_RUN_USER", "")
        logkit.write_logrotate_conf(CFG, days, run_user=run_user)
    except OSError as e:
        LOG.warning("could not update logrotate conf — %s", logkit.kv(
            error=str(e), path=logkit.logrotate_conf_path(CFG)))


@app.route("/logs")
def logs_page():
    s = uisettings.load_settings(CFG)
    level = s["log_level"]
    retention = s["log_retention_days"]
    files = logkit.list_log_files(CFG)

    def _sel(v):
        return " selected" if v == level else ""
    level_opts = (f"<option value='none'{_sel('none')}>none</option>"
                  f"<option value='error'{_sel('error')}>error</option>"
                  f"<option value='debug'{_sel('debug')}>debug</option>")

    file_rows = "".join(
        f"<tr><td><code>{_html_escape(f['name'])}</code></td>"
        f"<td class='muted'>{f['size']:,} B</td>"
        f"<td><a class='btn sm ghost' href='{url_for('log_download', name=f['name'])}'>download</a></td>"
        f"</tr>" for f in files) or "<tr><td colspan=3 class='muted'>No log files yet.</td></tr>"

    last_rot = s.get("log_last_rotation", "") or "never (daily auto-rotation runs via logrotate)"
    body = f"""
    <div class="card"><h2>Logging <span class="hint" title="{TIP['logs']}">?</span></h2>
      <div class="row">
        <form method="post" action="{url_for('logs_set_level')}" class="inline">
          <div style="max-width:220px"><label>Log level
            <span class="hint" title="{TIP['log_level']}">?</span></label>
            <select name="level">{level_opts}</select></div>
          <button>Set level</button>
        </form>
        <form method="post" action="{url_for('logs_set_retention')}" class="inline">
          <div style="max-width:220px"><label>Retention (days)
            <span class="hint" title="{TIP['log_retention']}">?</span></label>
            <input name="days" type="number" min="1" max="3650" value="{retention}"></div>
          <button>Set retention</button>
        </form>
        <form method="post" action="{url_for('logs_rotate')}" class="inline">
          <div><label>Rotation</label>
            <button title="Rotate and compress the current log now">Force rotation now</button></div>
        </form>
      </div>
      <div class="muted" style="margin-top:8px">
        Log file: <code>{logkit.log_file(CFG)}</code> ·
        rotated daily &amp; compressed by logrotate, keeping {retention} days.<br>
        Last forced rotation: <b>{_html_escape(last_rot)}</b>
      </div>
    </div>

    <div class="card"><h2>Log viewer
      <button id="log-refresh" class="btn sm ghost" style="margin-left:10px">Refresh</button>
      <label style="display:inline;color:var(--muted);font-size:12px;margin-left:8px">
        <input type="checkbox" id="log-live" style="width:auto">
        Live (auto-refresh)</label>
      <a class="btn sm ghost" style="float:right"
         href="{url_for('log_download', name='artexnx.log')}">download current</a></h2>
      <pre id="log-view" style="max-height:460px;overflow:auto;white-space:pre-wrap;
        background:var(--input-bg);border:1px solid var(--line);border-radius:6px;
        padding:10px;font:12px/1.5 ui-monospace,Menlo,Consolas,monospace">{_html_escape(logkit.tail(CFG, 300))}</pre>
      <div class="muted">Last 300 lines. Static by default (so you can select text);
        use <b>Refresh</b> or tick <b>Live</b> to auto-update.</div>
    </div>

    <div class="card"><h2>Log files {_pg_ctl('log-files')}</h2>
      <table{_pg('log-files', 'file')}><tr><th>File</th><th>Size</th><th></th></tr>{file_rows}</table>
      <div class="muted" style="margin-top:6px">Rotated files are gzip-compressed
        (<code>.gz</code>); downloading one decompresses it for you.</div>
    </div>

    <script>
    (function(){{
      var pre=document.getElementById('log-view');
      var live=document.getElementById('log-live');
      var timer=null;
      function refresh(){{
        fetch('/api/logs',{{headers:{{'Accept':'application/json'}}}})
          .then(function(r){{return r.json();}}).then(function(d){{
            // never clobber an active text selection inside the viewer
            var sel=window.getSelection&&window.getSelection();
            if(sel&&!sel.isCollapsed&&pre.contains(sel.anchorNode)) return;
            var atBottom=pre.scrollTop+pre.clientHeight>=pre.scrollHeight-30;
            pre.textContent=d.tail||'(log is empty)';
            if(atBottom) pre.scrollTop=pre.scrollHeight;
          }}).catch(function(){{}});
      }}
      document.getElementById('log-refresh').addEventListener('click',refresh);
      live.addEventListener('change',function(){{
        if(live.checked){{ refresh(); timer=setInterval(refresh,3000); }}
        else if(timer){{ clearInterval(timer); timer=null; }}
      }});
    }})();
    </script>"""
    return page(body)


@app.route("/api/logs")
def api_logs():
    s = uisettings.load_settings(CFG)
    return jsonify({"tail": logkit.tail(CFG, 300),
                    "level": s["log_level"],
                    "retention_days": s["log_retention_days"],
                    "files": logkit.list_log_files(CFG)})


@app.route("/logs/level", methods=["POST"])
def logs_set_level():
    level = (request.form.get("level") or "").strip()
    try:
        svc_set_log_level(level)
        flash(f"Log level set to '{level}'.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("logs_page"))


@app.route("/logs/retention", methods=["POST"])
def logs_set_retention():
    try:
        days = svc_set_log_retention(request.form.get("days", "14"))
        flash(f"Log retention set to {days} days. (Applies at the next daily rotation.)")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("logs_page"))


@app.route("/logs/rotate", methods=["POST"])
def logs_rotate():
    try:
        flash(f"Log rotated at {svc_rotate_logs()}.")
    except ServiceError as e:
        flash(str(e))
    return redirect(url_for("logs_page"))


@app.route("/logs/file/<name>")
def log_download(name):
    path = logkit.safe_log_path(CFG, name)
    if not path:
        flash("No such log file."); return redirect(url_for("logs_page"))
    try:
        data = logkit.read_log_bytes(path)   # decompresses .gz
    except OSError as e:
        flash(f"Could not read log: {e}"); return redirect(url_for("logs_page"))
    dl_name = name.removesuffix(".gz")
    return Response(data, mimetype="text/plain",
                    headers={"Content-Disposition": f"attachment; filename={dl_name}"})


# ---- REST API (/api/v1) + Swagger explorer (/api/docs) ------------------------
# Registered last so it can reuse every helper above. It sits behind the same
# _check_auth before_request hook as the HTML pages (invariant 7).
import api as _api  # noqa: E402

_api.init_app(app, sys.modules[__name__])


if __name__ == "__main__":
    bind = _BIND
    port = int(os.environ.get("ARTEXNX_WEB_PORT", "8787"))
    # Fail-safe: never expose an unauthenticated control panel off loopback.
    if not _LOOPBACK and not webauth.auth_is_configured(AUTH_FILE, WEB_PASSWORD):
        sys.exit(
            "[webui] REFUSING TO START: bound to %s (not loopback) with no "
            "credentials.\n"
            "        Set a password:  python3 scripts/reset-auth.py --user NAME "
            "--password PASS\n"
            "        or set ARTEXNX_WEB_PASSWORD, or bind to 127.0.0.1.\n" % bind)
    import signal
    signal.signal(signal.SIGTERM, _on_shutdown_signal)
    signal.signal(signal.SIGINT, _on_shutdown_signal)
    _ensure_worker()
    _ensure_watchdog()
    authmsg = ("auth: ON (user=%s)" % _display_user()) if _auth_required() \
        else "auth: off (loopback only)"
    print(f"[webui] http://{bind}:{port}  (db={CFG['db_path']})  {authmsg}")
    app.run(host=bind, port=port, debug=False)
