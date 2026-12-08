"""
ARTEX-NX REST API (/api/v1) + Swagger UI explorer (/api/docs).

Feature parity with the WebUI is the design goal: every WebUI page and action
has an API operation here, and both call the SAME shared functions in app.py
(the `svc_*` helpers, `_parse_scope_list`, `_task_state`, ...). Nothing here
re-implements WebUI logic.

How it stays in sync
--------------------
* Every endpoint is declared with the `@op(...)` decorator. One declaration
  registers the Flask route, writes its OpenAPI 3 entry (so the Swagger docs
  can't fall behind the code), and records which WebUI endpoint(s) it covers
  (`ui=[...]`).
* `scripts/check-api-parity.py` walks the Flask URL map and fails if any WebUI
  route has no API operation covering it. Run it after adding a WebUI route.

Auth
----
These routes live in the same Flask app, so the app-wide `_check_auth`
before_request hook (HTTP Basic, invariant 7) gates them exactly like the HTML
pages - including the Swagger UI page and the OpenAPI document. On top of that,
unsafe methods (POST/PUT/PATCH/DELETE) reject a cross-origin `Origin` header
(CSRF guard), and JSON bodies must be sent as application/json.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from collections.abc import Callable
from types import ModuleType
from typing import Any
from urllib.parse import urlparse

from flask import Blueprint, Response, request

API_PREFIX = "/api/v1"
bp = Blueprint("api_v1", __name__, url_prefix=API_PREFIX)

M: ModuleType = None  # type: ignore[assignment]  # the webui app module, set by init_app

# OpenAPI paths, filled in by @op
_PATHS: dict[str, dict[str, Any]] = {}
# WebUI endpoint name -> [operationId, ...] (drives the parity check)
UI_PARITY: dict[str, list[str]] = {}

# Pinned Swagger UI build (jsDelivr). Override the base URL to self-host it,
# e.g. on an offline tools host: ARTEXNX_SWAGGER_UI_CDN=/static/swagger-ui
SWAGGER_UI_CDN = os.environ.get(
    "ARTEXNX_SWAGGER_UI_CDN", "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14")


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _default(o):
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if isinstance(o, (set, tuple)):
        return list(o)
    if isinstance(o, bytes):
        return o.decode("utf-8", errors="replace")
    return str(o)


def ok(payload: Any, status: int = 200) -> Response:
    return Response(json.dumps(payload, default=_default), status=status,
                    mimetype="application/json")


def err(message: str, status: int) -> Response:
    return ok({"error": message}, status)


def body() -> dict:
    """The JSON request body (must be application/json and an object)."""
    if request.mimetype and not request.is_json:
        raise ApiError("Send the request body as application/json.", 415)
    if not request.data:
        return {}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("Request body must be a JSON object.")
    return data


def need(data: dict, key: str) -> str:
    v = data.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        raise ApiError(f"'{key}' is required.")
    return v.strip() if isinstance(v, str) else v


def upload(field: str) -> tuple[str, bytes]:
    f = request.files.get(field)
    if not f or not f.filename:
        raise ApiError(f"Upload a file in the multipart field '{field}'.")
    return f.filename, f.read()


def file_response(data: bytes, mime: str, filename: str, inline: bool = False) -> Response:
    disp = "inline" if inline else "attachment"
    return Response(data, mimetype=mime,
                    headers={"Content-Disposition": f"{disp}; filename={filename}"})


def _db():
    return M.g()


def _company(db, cid: str) -> dict:
    comp = db.get_company(cid)
    if not comp:
        raise ApiError("No such target.", 404)
    return comp


def _task(db, tid: str) -> dict:
    t = db.get_task(tid)
    if not t:
        raise ApiError("No such task.", 404)
    return t


def _contact(db, cid: str, contact_id: str) -> dict:
    _company(db, cid)
    ct = next((c for c in db.list_contacts(cid) if c["id"] == contact_id), None)
    if not ct:
        raise ApiError("No such contact on this target.", 404)
    return ct


# ---- serializers ---------------------------------------------------------- #
def ser_company(c: dict) -> dict:
    out = {k: v for k, v in c.items() if k not in ("logo_path", "logo_mime")}
    out["has_logo"] = bool(c.get("logo_path")) and os.path.exists(c.get("logo_path") or "")
    out["logo_url"] = f"{API_PREFIX}/targets/{c['id']}/logo" if out["has_logo"] else None
    return out


def ser_asset(a: dict) -> dict:
    out = dict(a)
    try:
        out["attrs"] = json.loads(a.get("attrs") or "{}")
    except (TypeError, ValueError):
        pass
    return out


def ser_scope(s: dict) -> dict:
    import scope as _scope
    return {**s, "classification": _scope.classify(s["value"])}


def ser_task(t: dict) -> dict:
    state = M._task_state(t)
    health = M._task_health(t)
    terminal, finished_label = M._finished_info(t, state)
    return {**t, "state": state, "queue_position": M._queue_position(t["id"]),
            "stalled": health["stalled"], "last_activity_age": health["last_activity_age"],
            "terminal": terminal, "finished_label": finished_label}


def automation_view(db, cid: str | None) -> dict:
    s = M.uisettings.load_settings(M.CFG)
    overrides = db.get_playbook_overrides(cid) if cid else None
    return {"effective": M.uisettings.resolve_automation(s, overrides),
            "overrides": overrides if cid else None,
            "inheriting_global": (not overrides) if cid else None,
            "available_packs": M.playbooks.list_pack_names(M.CFG)}


# --------------------------------------------------------------------------- #
#  The @op decorator: route + OpenAPI entry + parity record, in one place
# --------------------------------------------------------------------------- #
def _param_schema(name: str) -> dict:
    return {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}


def op(method: str, path: str, summary: str, tag: str, *, ui: list[str] | None = None,
       description: str = "", query: list[dict] | None = None,
       json_body: dict | None = None, multipart: dict | None = None,
       responses: dict | None = None, status: int = 200) -> Callable:
    """Declare an API operation.

    path uses OpenAPI-style {params}. json_body / multipart are OpenAPI schemas
    for the request body. ui lists the WebUI endpoint names this covers."""
    method = method.upper()

    def deco(fn: Callable) -> Callable:
        op_id = fn.__name__
        flask_path = re.sub(r"{(\w+)}", r"<\1>", path)

        def view(**kwargs):
            try:
                return fn(**kwargs)
            except ApiError as e:
                return err(str(e), e.status)
            except M.ServiceError as e:
                return err(str(e), e.status)

        view.__name__ = op_id
        bp.add_url_rule(flask_path, endpoint=op_id, view_func=view, methods=[method])

        entry: dict[str, Any] = {
            "operationId": op_id, "summary": summary, "tags": [tag],
            "parameters": [_param_schema(p) for p in re.findall(r"{(\w+)}", path)]
            + (query or []),
            "responses": responses or {
                str(status): {"description": "OK",
                              "content": {"application/json": {"schema": {"type": "object"}}}}},
        }
        entry["responses"].setdefault("401", {"$ref": "#/components/responses/Unauthorized"})
        if path.count("{") or method != "GET":
            entry["responses"].setdefault("4XX", {"$ref": "#/components/responses/Error"})
        desc = description or (fn.__doc__ or "").strip()
        if ui:
            desc += ("\n\n" if desc else "") + "WebUI equivalent: " + ", ".join(
                f"`{u}`" for u in ui)
        if desc:
            entry["description"] = desc
        if json_body is not None:
            entry["requestBody"] = {"required": True, "content": {
                "application/json": {"schema": json_body}}}
        elif multipart is not None:
            entry["requestBody"] = {"required": True, "content": {
                "multipart/form-data": {"schema": multipart}}}
        _PATHS.setdefault(path, {})[method.lower()] = entry
        for u in ui or []:
            UI_PARITY.setdefault(u, []).append(op_id)
        return fn
    return deco


# Reusable schema bits
def obj(props: dict, required: list[str] | None = None) -> dict:
    s: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        s["required"] = required
    return s


STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
FILE = {"type": "string", "format": "binary"}


def binary(mime: str, desc: str = "File download") -> dict:
    return {"200": {"description": desc, "content": {mime: {"schema": FILE}}}}


AUTOMATION_SCHEMA = obj({
    "pb_mode": {"type": "string", "enum": ["off", "suggest", "assist", "auto"]},
    "pb_enabled_packs": {"type": "array", "items": STR,
                         "description": "Enabled pack names; [] or all = every pack"},
    "pb_max_tool_execs": INT, "pb_max_chain_depth": INT,
    "pb_auto_min_recurrence": INT, "pb_auto_min_targets": INT,
    "pb_auto_max_scope_blocks": INT, "pb_auto_require_allowlisted": BOOL,
})


# --------------------------------------------------------------------------- #
#  Meta / help
# --------------------------------------------------------------------------- #
@op("GET", "/meta", "Version, configuration and enumerations", "Meta",
    ui=["theme_css"])
def get_meta():
    """Server version, tools-agent URL, available themes, auth status, and the
    allowed values used by other endpoints."""
    return ok({
        "version": M.get_version(),
        "agent_url": M.CFG["agent_url"],
        "themes": M.list_themes(), "default_theme": M.DEFAULT_THEME,
        "auth_required": M._auth_required(), "user": M._display_user(),
        "report_templates": M.reports.list_templates(),
        "report_formats": list(M.REPORT_FORMATS),
        "finding_statuses": M._FINDING_STATUSES,
        "scope_kinds": ["include", "exclude"],
        "asset_kinds": ["root_domain", "subdomain", "ip", "service", "app", "endpoint"],
        "contact_method_kinds": ["email", "phone", "slack", "signal", "teams", "other"],
        "log_levels": list(M.logkit.VALID_LEVELS),
        "automation_modes": list(M.uisettings.PB_MODES),
    })


@op("GET", "/help", "Help text (HTML)", "Meta", ui=["help_page"])
def get_help():
    """The WebUI Help page body, as an HTML fragment."""
    return ok({"html": M.HELP_BODY, "tooltips": M.TIP})


# --------------------------------------------------------------------------- #
#  Targets
# --------------------------------------------------------------------------- #
@op("GET", "/targets", "List targets", "Targets", ui=["index"])
def list_targets():
    return ok([ser_company(c) for c in _db().list_companies()])


@op("POST", "/targets", "Create a target", "Targets", ui=["create_target"],
    json_body=obj({"name": STR}, ["name"]), status=201)
def create_target():
    cid = M.svc_create_target(need(body(), "name"))
    return ok(ser_company(_db().get_company(cid)), 201)


@op("POST", "/targets/import", "Import a target export bundle", "Targets",
    ui=["import_target"], status=201,
    multipart=obj({"bundle": {**FILE, "description": ".tar.gz bundle or data.json"}},
                  ["bundle"]))
def import_target():
    """Imported as a new, separate target (IDs remapped; original untouched)."""
    _, raw = upload("bundle")
    cid = M.svc_import_target(raw)
    return ok(ser_company(_db().get_company(cid)), 201)


@op("GET", "/targets/{cid}", "Get a target with everything on its page", "Targets",
    ui=["target"])
def get_target(cid):
    """Target details, client info, contacts, scope, seed assets, tasks and the
    automation (global defaults + this target's override)."""
    db = _db()
    comp = _company(db, cid)
    return ok({**ser_company(comp),
               "scope": [ser_scope(s) for s in db.list_scope(cid)],
               "assets": [ser_asset(a) for a in db.list_assets(cid)],
               "tasks": [ser_task(t) for t in db.list_tasks(cid)],
               "contacts": db.list_contacts(cid),
               "automation": automation_view(db, cid)})


@op("PATCH", "/targets/{cid}", "Rename a target / set client name", "Targets",
    ui=["rename_target", "set_client"],
    json_body=obj({"name": STR, "client_name": {**STR, "description": "Appears on reports"}}))
def update_target(cid):
    data = body()
    db = _db()
    _company(db, cid)
    if "name" in data:
        M.svc_rename_target(cid, str(data["name"]))
    if "client_name" in data:
        db.set_company_details(cid, client_name=str(data["client_name"] or "").strip())
    return ok(ser_company(db.get_company(cid)))


@op("DELETE", "/targets/{cid}", "Delete a target and ALL its data", "Targets",
    ui=["delete_target"])
def delete_target(cid):
    """Irreversible: removes the target, its tasks/findings and its storage folder."""
    comp = M.svc_delete_target(cid)
    return ok({"deleted": True, "id": cid, "name": comp["name"]})


@op("GET", "/targets/{cid}/export", "Download a full export bundle", "Targets",
    ui=["export_target"], responses=binary("application/gzip", "tar.gz export bundle"),
    query=[{"name": "include_captures", "in": "query", "schema": BOOL,
            "description": "Also include packet captures (pcap + TLS keys); default false"}])
def export_target(cid):
    inc = (request.args.get("include_captures") or "").lower() in ("1", "true", "yes")
    name, blob = M.svc_export_target(cid, inc)
    return file_response(blob, "application/gzip", name)


@op("GET", "/targets/{cid}/logo", "Get the client logo", "Targets",
    ui=["company_logo"], responses=binary("image/*", "Logo image"))
def get_target_logo(cid):
    comp = _company(_db(), cid)
    if not comp.get("logo_path") or not os.path.exists(comp["logo_path"]):
        raise ApiError("No logo.", 404)
    with open(comp["logo_path"], "rb") as fh:
        return Response(fh.read(), mimetype=comp.get("logo_mime") or "image/png")


@op("PUT", "/targets/{cid}/logo", "Upload the client logo", "Targets",
    ui=["upload_logo"], multipart=obj({"logo": {**FILE, "description": "PNG/JPG/SVG, ≤2 MB"}},
                                      ["logo"]))
def put_target_logo(cid):
    name, data = upload("logo")
    M.svc_set_target_logo(cid, name, data)
    return ok(ser_company(_db().get_company(cid)))


@op("GET", "/targets/{cid}/automation", "Get automation settings for a target",
    "Targets", ui=["target"])
def get_target_automation(cid):
    db = _db()
    _company(db, cid)
    return ok(automation_view(db, cid))


@op("PUT", "/targets/{cid}/automation", "Save a per-target automation override",
    "Targets", ui=["target_automation"], json_body=AUTOMATION_SCHEMA)
def put_target_automation(cid):
    """Only the keys you send are overridden; the rest inherit global defaults."""
    db = _db()
    _company(db, cid)
    db.set_playbook_overrides(cid, M.normalize_automation(
        body(), M.playbooks.list_pack_names(M.CFG)))
    return ok(automation_view(db, cid))


@op("DELETE", "/targets/{cid}/automation", "Reset a target to global automation",
    "Targets", ui=["target_automation"])
def reset_target_automation(cid):
    db = _db()
    _company(db, cid)
    db.set_playbook_overrides(cid, {})
    return ok(automation_view(db, cid))


# ---- scope ---------------------------------------------------------------- #
@op("GET", "/targets/{cid}/scope", "List scope rules", "Scope", ui=["target"])
def list_scope(cid):
    db = _db()
    _company(db, cid)
    return ok([ser_scope(s) for s in db.list_scope(cid)])


@op("POST", "/targets/{cid}/scope", "Add a scope rule", "Scope", ui=["add_scope"],
    status=201, json_body=obj({
        "kind": {"type": "string", "enum": ["include", "exclude"]},
        "value": {**STR, "description": "domain / *.wildcard / CIDR / IP / URL"}},
        ["kind", "value"]))
def add_scope(cid):
    data = body()
    kind, value = need(data, "kind"), need(data, "value")
    if kind not in ("include", "exclude"):
        raise ApiError("kind must be 'include' or 'exclude'.")
    db = _db()
    _company(db, cid)
    sid = db.add_scope(cid, kind, value)
    return ok(ser_scope(next(s for s in db.list_scope(cid) if s["id"] == sid)), 201)


@op("POST", "/targets/{cid}/scope/import", "Bulk-import scope rules from a list",
    "Scope", ui=["import_scope"],
    multipart=obj({"file": {**FILE, "description": "Text list, ≤2 MB"},
                   "kind": {"type": "string", "enum": ["include", "exclude"],
                            "default": "include"}}, ["file"]))
def import_scope(cid):
    """One entry per line (or comma/space separated). `#` comments ignored.
    Prefix a line/token with +/include or -/exclude to override the default kind.
    Duplicates are skipped; at most 5000 entries per import."""
    _, raw = upload("file")
    text = raw[:2_000_000].decode("utf-8", errors="replace")
    return ok(M.svc_import_scope(cid, text, request.form.get("kind", "include")))


@op("DELETE", "/targets/{cid}/scope/{sid}", "Delete a scope rule", "Scope",
    ui=["del_scope"])
def delete_scope(cid, sid):
    db = _db()
    _company(db, cid)
    if not any(s["id"] == sid for s in db.list_scope(cid)):
        raise ApiError("No such scope rule on this target.", 404)
    db.delete_scope(sid)
    return ok({"deleted": True, "id": sid})


# ---- assets --------------------------------------------------------------- #
@op("GET", "/targets/{cid}/assets", "List assets", "Assets", ui=["target"])
def list_assets(cid):
    db = _db()
    _company(db, cid)
    return ok([ser_asset(a) for a in db.list_assets(cid)])


@op("POST", "/targets/{cid}/assets", "Add a seed asset", "Assets", ui=["add_asset"],
    status=201, json_body=obj({
        "kind": {**STR, "description": "root_domain, subdomain, ip, service, app, endpoint"},
        "value": STR}, ["kind", "value"]))
def add_asset(cid):
    data = body()
    kind, value = need(data, "kind"), need(data, "value")
    db = _db()
    _company(db, cid)
    aid = db.upsert_asset(cid, kind, value)
    return ok(ser_asset(next(a for a in db.list_assets(cid) if a["id"] == aid)), 201)


@op("POST", "/targets/{cid}/assets/exclude", "Exclude an asset from scope", "Assets",
    ui=["exclude_asset"], status=201, json_body=obj({"value": STR}, ["value"]))
def exclude_asset(cid):
    """Adds the exact value as an exclude rule: a URL blocks only that URL/sub-path;
    a host/IP/CIDR blocks at host level."""
    value = need(body(), "value")
    db = _db()
    _company(db, cid)
    sid = db.add_scope(cid, "exclude", value)
    return ok(ser_scope(next(s for s in db.list_scope(cid) if s["id"] == sid)), 201)


# ---- contacts ------------------------------------------------------------- #
CONTACT_SCHEMA = obj({"name": STR, "role": STR, "is_primary": BOOL})


@op("GET", "/targets/{cid}/contacts", "List contacts (with methods)", "Contacts",
    ui=["target"])
def list_contacts(cid):
    db = _db()
    _company(db, cid)
    return ok(db.list_contacts(cid))


@op("POST", "/targets/{cid}/contacts", "Add a contact", "Contacts", ui=["contact_add"],
    status=201, json_body={**CONTACT_SCHEMA, "required": ["name"]})
def add_contact(cid):
    data = body()
    db = _db()
    _company(db, cid)
    ctid = db.add_contact(cid, need(data, "name"), str(data.get("role") or "").strip(),
                          bool(data.get("is_primary")))
    return ok(_contact(db, cid, ctid), 201)


@op("PATCH", "/targets/{cid}/contacts/{contact_id}", "Edit a contact", "Contacts",
    ui=["contact_edit"], json_body=CONTACT_SCHEMA)
def update_contact(cid, contact_id):
    data = body()
    db = _db()
    _contact(db, cid, contact_id)
    db.update_contact(
        contact_id,
        name=str(data["name"]).strip() if data.get("name") else None,
        role=str(data["role"]).strip() if "role" in data else None,
        is_primary=bool(data["is_primary"]) if "is_primary" in data else None)
    return ok(_contact(db, cid, contact_id))


@op("DELETE", "/targets/{cid}/contacts/{contact_id}", "Remove a contact", "Contacts",
    ui=["contact_del"])
def delete_contact(cid, contact_id):
    db = _db()
    _contact(db, cid, contact_id)
    db.delete_contact(contact_id)
    return ok({"deleted": True, "id": contact_id})


@op("POST", "/targets/{cid}/contacts/{contact_id}/methods", "Add a contact method",
    "Contacts", ui=["method_add"], status=201, json_body=obj({
        "kind": {"type": "string", "enum": ["email", "phone", "slack", "signal",
                                            "teams", "other"]},
        "value": STR, "preferred": BOOL}, ["value"]))
def add_contact_method(cid, contact_id):
    data = body()
    db = _db()
    _contact(db, cid, contact_id)
    db.add_contact_method(contact_id, str(data.get("kind") or "other").strip(),
                          need(data, "value"), bool(data.get("preferred")))
    return ok(_contact(db, cid, contact_id), 201)


def _method(db, cid, contact_id, mid):
    ct = _contact(db, cid, contact_id)
    if not any(m["id"] == mid for m in ct["methods"]):
        raise ApiError("No such method on this contact.", 404)


@op("POST", "/targets/{cid}/contacts/{contact_id}/methods/{mid}/preferred",
    "Make a contact method preferred", "Contacts", ui=["method_preferred"])
def prefer_contact_method(cid, contact_id, mid):
    db = _db()
    _method(db, cid, contact_id, mid)
    db.set_preferred_method(mid)
    return ok(_contact(db, cid, contact_id))


@op("DELETE", "/targets/{cid}/contacts/{contact_id}/methods/{mid}",
    "Delete a contact method", "Contacts", ui=["method_del"])
def delete_contact_method(cid, contact_id, mid):
    db = _db()
    _method(db, cid, contact_id, mid)
    db.delete_contact_method(mid)
    return ok(_contact(db, cid, contact_id))


# --------------------------------------------------------------------------- #
#  Tasks / queue
# --------------------------------------------------------------------------- #
@op("GET", "/tasks", "List tasks (run order)", "Tasks", ui=["tasks", "api_tasks"],
    query=[{"name": "company_id", "in": "query", "schema": STR,
            "description": "Only tasks for this target"}])
def list_tasks():
    """Sorted like the WebUI: running, then queued (queue order), then the rest
    most-recently-finished first. `state` is the live run state."""
    db = _db()
    cid = request.args.get("company_id") or None
    return ok([ser_task(t) for t in sorted(db.list_tasks(cid), key=M._task_sort_key)])


@op("POST", "/tasks", "Create a task (starts or queues it)", "Tasks",
    ui=["create_task", "add_task"], status=201, json_body=obj({
        "company_id": STR, "title": STR,
        "goal": {**STR, "description": "What the task should achieve or prove"},
        "budget_turns": {"type": "integer", "default": 40}},
        ["company_id", "title", "goal"]))
def create_task():
    """Like the WebUI, a new task starts immediately if nothing is running,
    otherwise it is queued (runs are serialized)."""
    data = body()
    r = M.svc_create_task(need(data, "company_id"), need(data, "title"),
                          need(data, "goal"), data.get("budget_turns", 40))
    return ok({**ser_task(_db().get_task(r["id"])), "started": r["started"]}, 201)


@op("GET", "/tasks/{tid}", "Get a task: state, intents, facts, findings", "Tasks",
    ui=["task_view", "api_task"])
def get_task(tid):
    db = _db()
    t = _task(db, tid)
    return ok({**ser_task(t),
               "intents": db.list_intents(tid),
               "facts": db.list_facts(tid),
               "findings": db.list_findings(tid),
               "llm_backends": db.llm_backend_summary(tid),
               "report_templates": M.reports.list_templates()})


@op("POST", "/tasks/{tid}/run", "Run (enqueue) a task", "Tasks", ui=["run_task"])
def run_task(tid):
    """No-op if it's already running or queued (`changed: false`)."""
    return ok(M.svc_run_task(tid))


@op("POST", "/tasks/{tid}/restart", "Restart / continue a task", "Tasks",
    ui=["restart_task"], json_body=obj({"add_turns": {
        "type": "integer", "default": 0,
        "description": "Extra budget turns; if 0 and the budget is exhausted, +20"}}))
def restart_task(tid):
    """Re-queues in-flight intents and continues from the current graph state.
    409 if the task is already running or queued."""
    return ok(M.svc_restart_task(tid, body().get("add_turns", 0)))


@op("GET", "/tasks/{tid}/report", "Generate a report", "Reports",
    ui=["report", "reports_generate"],
    query=[{"name": "template", "in": "query", "schema": {**STR, "default": "technical"}},
           {"name": "fmt", "in": "query",
            "schema": {"type": "string", "enum": ["html", "pdf", "md"], "default": "html"}}],
    responses={"200": {"description": "Rendered report (also saved in the task folder)",
                       "content": {"text/html": {"schema": STR},
                                   "application/pdf": {"schema": FILE},
                                   "text/markdown": {"schema": STR}}}})
def generate_report(tid):
    data, mime, disp, fname = M.svc_render_report(
        tid, request.args.get("template", "technical"), request.args.get("fmt", "html"))
    return file_response(data, mime, fname, inline=(disp == "inline"))


@op("GET", "/tasks/{tid}/reports", "List saved reports for a task", "Reports",
    ui=["reports_page"])
def list_task_reports(tid):
    import storage
    t = _task(_db(), tid)
    files = storage.list_task_reports(M.CFG, t["company_id"], tid)
    return ok([{**f, "url": f"{API_PREFIX}/tasks/{tid}/reports/{f['name']}"} for f in files])


@op("GET", "/tasks/{tid}/reports/{name}", "Download a saved report", "Reports",
    ui=["report_file"], responses=binary("application/octet-stream", "Report file"))
def get_task_report(tid, name):
    import storage
    t = _task(_db(), tid)
    path = storage.safe_report_path(M.CFG, t["company_id"], tid, name)
    if not path:
        raise ApiError("No such report file.", 404)
    ext = os.path.splitext(name)[1].lower()
    mime = {".pdf": "application/pdf", ".html": "text/html",
            ".md": "text/markdown"}.get(ext, "application/octet-stream")
    with open(path, "rb") as f:
        return file_response(f.read(), mime, name, inline=ext in (".pdf", ".html"))


@op("GET", "/queue", "Get the run queue", "Tasks", ui=["tasks"])
def get_queue():
    """Running entry first, then queued ones in run order. Entries are tasks or
    finding retests (`kind`: task | retest; a retest's `id` is `retest:<id>`,
    usable in `PUT /queue`); `href` links each."""
    return ok(M._queue_items(_db()))


@op("PUT", "/queue", "Reorder the run queue", "Tasks", ui=["api_queue_reorder"],
    json_body=obj({"order": {"type": "array", "items": STR,
                             "description": "Queued task ids in the desired order"}},
                  ["order"]))
def reorder_queue():
    """Only currently queued ids are honoured; omitted queued ids keep their
    relative place at the end."""
    order = body().get("order")
    if not isinstance(order, list):
        raise ApiError("order must be a list of task ids.")
    return ok({"order": M.reorder_queue([str(x) for x in order])})


# --------------------------------------------------------------------------- #
#  Findings
# --------------------------------------------------------------------------- #
_FINDING_QUERY = (
    [{"name": n, "in": "query", "schema": {"type": "array", "items": STR},
      "style": "form", "explode": True,
      "description": d} for n, d in (
        ("severity", "info / low / medium / high / critical (repeat for several)"),
        ("status", "open / verified / fixed / false_positive"),
        ("company_id", "target id"), ("task_id", "task id"),
        ("tool", "tool of the producing command; `-` = no recorded command"),
        ("poe", "asserted / observed / proven"),
        ("retest", "latest retest result; `-` = never retested"))]
    + [{"name": n, "in": "query", "schema": STR, "description": d} for n, d in (
        ("q", "text search over title, description and evidence"),
        ("title", "title contains"), ("asset", "a linked asset's value contains"),
        ("from", "created on/after this date (YYYY-MM-DD)"),
        ("to", "created on/before this date (YYYY-MM-DD)"),
        ("sort", "severity | title | status | target | task | tool | poe | found | retest | asset"),
        ("dir", "asc | desc"))]
    + [{"name": "page", "in": "query", "schema": {"type": "integer", "default": 1}},
       {"name": "per_page", "in": "query",
        "schema": {"type": "integer", "enum": [10, 25, 50, 100, 250, 500], "default": 25}}])


@op("GET", "/findings", "List findings (filter, sort, page)", "Findings",
    ui=["findings_all", "api_findings", "findings_table_view"], query=_FINDING_QUERY)
def list_findings():
    """One page of findings, filtered and sorted on the server: `{items, total,
    page, per_page, pages, sort, dir}`. Several values of one filter combine with
    OR; different filters combine with AND. Each item carries `company_name`,
    `task_title`, `tool` and `retest` (null when none), `asset` (first linked
    asset) and `asset_count`."""
    return ok(M.svc_list_findings(M._ft_state(request.args)))


@op("GET", "/findings/facets", "Filter values with counts for the findings table",
    "Findings", query=_FINDING_QUERY)
def finding_facets():
    """For each filter column (severity, status, company_id, task_id, tool, poe,
    retest): `[{value, label, count}]` under all the OTHER filters given, so a
    column's own filter never hides its other values. Selected values with no
    matches are listed with count 0."""
    return ok(M.svc_finding_facets(M._ft_state(request.args)))


@op("GET", "/findings/{fid}", "Get a finding with its command, evidence and history",
    "Findings", ui=["findings_all", "finding_view", "finding_fragment"])
def get_finding(fid):
    """The finding row plus: `company_name`, `task_title`, `intent`, `assets`;
    `command` (the trace that produced it: argv, args, exit code, stdout, stderr)
    with `command_source` = `recorded` | `best_guess` | `none` and, for a guess,
    `best_guess_reason` = `evidence_match` | `last_before_finding` (findings
    recorded before 0.45.5 have no recorded command); `evidence_ranges`
    (`stdout`/`stderr` lists of [start, end] offsets of the evidence in that
    output); `intent_commands` (the intent's commands, no output; `is_command`
    marks the one above); `traffic`; `retests`."""
    return ok(M.svc_get_finding(fid))


@op("POST", "/findings/{fid}/retests", "Retest a finding (queued)", "Findings",
    ui=["finding_retest"], status=202, json_body=obj({
        "note": {**STR, "description": "What changed (optional, max 2000 chars), "
                 "shown to the retester"}}))
def create_retest(fid):
    """Queues a retest in the shared run queue (one job at a time). It first
    replays the finding's recorded command (no model call if the evidence shows
    up again), then asks the model retester. 409 if one is already queued or
    running for this finding. Poll `GET /findings/{fid}/retests`."""
    return ok(M.svc_retest_finding(fid, str(body().get("note") or "")), 202)


@op("GET", "/findings/{fid}/retests", "A finding's retests, newest first", "Findings",
    ui=["finding_retests_view"])
def list_retests(fid):
    """Each: `status` (queued | running | done | failed | interrupted), `result`
    (still_reproducible | fixed | cannot_confirm, null until done) + `label`,
    `source` (replay | llm | manual), `note` (verdict), `fix_note` (what
    changed), `tokens`, `error`, `regressed` (still reproducible on a finding
    marked fixed: it went back to open), `commands` (the commands it ran)."""
    return ok(M.svc_list_retests(fid))


@op("GET", "/traces/{trace_id}", "Get one command (trace) with its output", "Findings",
    ui=["trace_view"],
    query=[{"name": "finding", "in": "query", "schema": STR,
            "description": "A finding id: adds `evidence_ranges` for its evidence"}])
def get_trace(trace_id):
    return ok(M.svc_get_trace(trace_id, request.args.get("finding") or None))


@op("GET", "/traces/{trace_id}/output", "Download a command's output as text", "Findings",
    ui=["trace_output"], responses=binary("text/plain", "Command line, stdout and stderr"))
def get_trace_output(trace_id):
    data, name = M.svc_trace_output(trace_id)
    return file_response(data, "text/plain; charset=utf-8", name)


@op("GET", "/traces/{trace_id}/capture", "A command's packet capture (sizes, files)",
    "Findings")
def get_trace_capture(trace_id):
    """`status` = none | captured | disabled | unavailable | failed; true and
    kept sizes; `truncated`; `files` = which of pcap / keys / pcapng are on disk
    (an export without captures has the stats but no files); `message`."""
    return ok(M.svc_trace_capture(trace_id))


@op("GET", "/traces/{trace_id}/capture/{kind}", "Download a capture file", "Findings",
    ui=["trace_capture_file"],
    responses=binary("application/octet-stream",
                     "kind = pcap (the capture), keys (TLS key log) or pcapng (keys built in)"))
def get_trace_capture_file(trace_id, kind):
    path, name, mime = M.svc_capture_file(trace_id, kind)
    return M.send_file(path, mimetype=mime, as_attachment=True, download_name=name)


@op("GET", "/traces/{trace_id}/packets", "A command's packet list, one page", "Findings",
    ui=["trace_packets_view"],
    query=[{"name": "page", "in": "query", "schema": {"type": "integer", "default": 1}},
           {"name": "per_page", "in": "query",
            "schema": {"type": "integer", "default": 100, "minimum": 1, "maximum": 1000}}])
def get_trace_packets(trace_id):
    """Shallow, like Wireshark's packet list: no., time since the first packet,
    source, destination, protocol (from well-known ports), length, info (ports,
    TCP flags, lengths). No payload decoding. `complete` false = the count is a
    lower bound (reading stopped early)."""
    return ok(M.svc_trace_packets(trace_id, request.args.get("page") or 1,
                                  request.args.get("per_page") or 100))


@op("PATCH", "/findings/{fid}", "Set a finding's status", "Findings",
    ui=["finding_status"], json_body=obj({"status": {
        "type": "string", "enum": ["open", "verified", "fixed", "false_positive"]}},
        ["status"]))
def update_finding(fid):
    M.svc_set_finding_status(fid, str(need(body(), "status")))
    return ok(_db().get_finding(fid))


# --------------------------------------------------------------------------- #
#  Reports (saved files + templates)
# --------------------------------------------------------------------------- #
@op("GET", "/reports", "List all saved reports by target and task", "Reports",
    ui=["reports_page"])
def list_reports():
    import storage
    db = _db()
    out = []
    for c in db.list_companies():
        for t in db.list_tasks(c["id"]):
            files = storage.list_task_reports(M.CFG, c["id"], t["id"])
            if files:
                out.append({"company_id": c["id"], "company_name": c["name"],
                            "task_id": t["id"], "task_title": t["title"],
                            "files": [{**f, "url": f"{API_PREFIX}/tasks/{t['id']}/reports/"
                                                   f"{f['name']}"} for f in files]})
    return ok(out)


@op("GET", "/report-templates", "List report templates", "Report templates",
    ui=["reports_editor", "reports_page"])
def list_report_templates():
    return ok(M.reports.list_templates())


@op("GET", "/report-templates/variables", "Template variable reference", "Report templates",
    ui=["reports_editor"])
def report_template_variables():
    """Every field a template can use (contents of _variables.md)."""
    return ok({"markdown": M.reports.variables_reference()})


@op("POST", "/report-templates", "Create a template (blank or cloned)", "Report templates",
    ui=["reports_template_new"], status=201, json_body=obj({
        "name": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]*$"},
        "clone_from": STR}, ["name"]))
def create_report_template():
    data = body()
    name = need(data, "name")
    try:
        M.reports.create_template(name, clone_from=(data.get("clone_from") or None))
    except ValueError as e:
        raise ApiError(f"Could not create: {e}")
    return ok({"name": name, "content": M.reports.read_template(name)}, 201)


def _template_name(name: str) -> str:
    if not M.reports.valid_template_name(name) or name not in M.reports.list_templates():
        raise ApiError("No such template.", 404)
    return name


@op("GET", "/report-templates/{name}", "Get a template's Markdown", "Report templates",
    ui=["reports_editor"])
def get_report_template(name):
    return ok({"name": name, "content": M.reports.read_template(_template_name(name))})


@op("PUT", "/report-templates/{name}", "Save a template", "Report templates",
    ui=["reports_template_save"], json_body=obj({"content": STR}, ["content"]))
def save_report_template(name):
    content = body().get("content")
    if not isinstance(content, str):
        raise ApiError("'content' (string) is required.")
    try:
        M.reports.save_template(name, content)
    except ValueError as e:
        raise ApiError(f"Could not save: {e}")
    return ok({"name": name, "content": M.reports.read_template(name)})


@op("DELETE", "/report-templates/{name}", "Delete a template", "Report templates",
    ui=["reports_template_delete"])
def delete_report_template(name):
    try:
        M.reports.delete_template(name)
    except ValueError as e:
        raise ApiError(f"Could not delete: {e}")
    return ok({"deleted": True, "name": name})


# --------------------------------------------------------------------------- #
#  Bounty import
# --------------------------------------------------------------------------- #
BOUNTY_RUN_SCHEMA = obj({
    "options": {"type": "object", "description": "Importer-specific values by `dest` "
                "(see GET /bounty/importers/{name} `fields`). Merged over the saved "
                "settings; a blank secret keeps the saved value."},
    "common": obj({"only_open": BOOL, "guess_untyped": BOOL, "bare_hosts": BOOL}),
    "handles": {"type": "array", "items": STR, "description": "Only these programs"},
})
BOUNTY_MULTIPART = obj({
    "payload": {"type": "string", "description": "The JSON body as a string"},
    "files": {"type": "array", "items": FILE,
              "description": "Scope files, for importers with an upload field (e.g. `file`)"},
})


def _bounty_body() -> tuple[dict, list]:
    """JSON body, or multipart with a `payload` JSON string + `files` uploads."""
    if request.mimetype == "multipart/form-data":
        try:
            data = json.loads(request.form.get("payload") or "{}")
        except ValueError:
            raise ApiError("'payload' must be a JSON object string.")
        if not isinstance(data, dict):
            raise ApiError("'payload' must be a JSON object string.")
        ups = [(f.filename, f.read()) for f in request.files.getlist("files") if f.filename]
        return data, ups
    return body(), []


def _dict(data: dict, key: str) -> dict | None:
    v = data.get(key)
    if v is not None and not isinstance(v, dict):
        raise ApiError(f"'{key}' must be an object.")
    return v


def _list(data: dict, key: str) -> list:
    v = data.get(key) or []
    if not isinstance(v, list):
        raise ApiError(f"'{key}' must be an array of strings.")
    return [str(x) for x in v]


@op("GET", "/bounty/importers", "List bounty importers (built-in + custom)", "Bounty import",
    ui=["bounty_page"])
def list_bounty_importers():
    """Each importer with its derived settings `fields` (secrets are never
    returned, only whether they are set), plus custom-importer load warnings."""
    return ok(M.svc_bounty_importers())


@op("GET", "/bounty/importers/{name}", "Get an importer and its settings", "Bounty import",
    ui=["bounty_importer"])
def get_bounty_importer(name):
    return ok(M.svc_bounty_importer(name))


@op("PUT", "/bounty/importers/{name}/config", "Save an importer's settings", "Bounty import",
    ui=["bounty_config_save"], json_body=obj({
        "enabled": BOOL,
        "options": {"type": "object", "description": "Values by field `dest`; a blank "
                    "secret keeps the saved value"},
        "common": obj({"only_open": BOOL, "guess_untyped": BOOL, "bare_hosts": BOOL}),
        "clear": {"type": "array", "items": STR,
                  "description": "Option dests to remove (e.g. a saved token)"}}))
def save_bounty_config(name):
    data = body()
    enabled = data.get("enabled")
    return ok(M.svc_bounty_save_config(
        name, enabled=None if enabled is None else bool(enabled),
        options=_dict(data, "options"), common=_dict(data, "common"),
        clear=_list(data, "clear")))


@op("POST", "/bounty/importers/{name}/programs", "Start a 'fetch programs' job",
    "Bounty import", ui=["bounty_list"], status=202, json_body=BOUNTY_RUN_SCHEMA)
def start_bounty_list(name):
    """Returns the job (202). Poll GET /bounty/jobs/{jid}; when `status` is
    `done`, `programs` holds the list. For an upload importer send
    multipart/form-data with `payload` (this JSON as a string) and `files`."""
    data, ups = _bounty_body()
    return ok(M.svc_bounty_start_list(
        name, options=_dict(data, "options"), common=_dict(data, "common"),
        handles=_list(data, "handles"), uploads=ups), 202)


@op("POST", "/bounty/importers/{name}/export", "Fetch + export programs in one job",
    "Bounty import", ui=["bounty_list", "bounty_export"], status=202, json_body=obj({
        **BOUNTY_RUN_SCHEMA["properties"],
        "all": {"type": "boolean", "description": "Export every matching program "
                "(required when `handles` is empty)"}}))
def start_bounty_export_direct(name):
    """Writes `.target.json` + `.scope.txt` per program into the export folder.
    Multipart (`payload` + `files`) works as for /programs."""
    data, ups = _bounty_body()
    return ok(M.svc_bounty_start_export_direct(
        name, handles=_list(data, "handles"), export_all=bool(data.get("all")),
        options=_dict(data, "options"), common=_dict(data, "common"), uploads=ups), 202)


@op("POST", "/bounty/jobs/{jid}/export", "Export chosen programs of a finished list job",
    "Bounty import", ui=["bounty_export"], status=202,
    json_body=obj({"handles": {"type": "array", "items": STR}}, ["handles"]))
def start_bounty_export(jid):
    return ok(M.svc_bounty_start_export(jid, _list(body(), "handles")), 202)


@op("GET", "/bounty/jobs", "List bounty jobs (in memory)", "Bounty import",
    ui=["bounty_page"])
def list_bounty_jobs():
    return ok(M.svc_bounty_jobs())


@op("GET", "/bounty/jobs/{jid}", "Get a bounty job", "Bounty import",
    ui=["bounty_job", "api_bounty_job"])
def get_bounty_job(jid):
    """`status`: running | done | error. List jobs carry `programs`; export jobs
    carry `result.results[]` with each program's `stem`."""
    return ok(M.svc_bounty_job(jid))


@op("GET", "/bounty/exports", "List export files", "Bounty import", ui=["bounty_page"])
def list_bounty_exports():
    """Every `<importer>/<stem>.target.json` in the export folder (also CLI output)."""
    return ok(M.svc_bounty_exports())


@op("GET", "/bounty/exports/{importer}/{filename}", "Download an export file",
    "Bounty import", ui=["bounty_export_file"],
    responses=binary("text/plain", "`.scope.txt`, `.target.json` or `INDEX.md`"))
def get_bounty_export_file(importer, filename):
    data, mime = M.svc_bounty_export_file(importer, filename)
    return file_response(data, mime, filename)


@op("POST", "/bounty/exports/{importer}/{stem}/target", "Create a target from an export",
    "Bounty import", ui=["bounty_create_target"], status=201)
def bounty_create_target(importer, stem):
    """A NEW target named after the program, with the export's scope rules."""
    cid = M.svc_bounty_create_target(importer, stem)
    return ok(ser_company(_db().get_company(cid)), 201)


@op("POST", "/bounty/exports/{importer}/{stem}/scope", "Add an export's scope to a target",
    "Bounty import", ui=["bounty_add_scope"],
    json_body=obj({"target_id": STR}, ["target_id"]))
def bounty_add_scope(importer, stem):
    return ok(M.svc_bounty_add_scope(importer, stem, need(body(), "target_id")))


@op("DELETE", "/bounty/exports/{importer}/{stem}", "Delete an export's files",
    "Bounty import", ui=["bounty_export_delete"])
def delete_bounty_export(importer, stem):
    return ok({"deleted": M.svc_bounty_delete_export(importer, stem)})


# --------------------------------------------------------------------------- #
#  Playbooks
# --------------------------------------------------------------------------- #
@op("GET", "/playbooks/kpis", "Token-reduction KPIs", "Playbooks", ui=["playbooks_page"])
def playbook_kpis():
    return ok(_db().playbook_kpis())


@op("GET", "/playbooks/settings", "Global automation defaults", "Playbooks",
    ui=["playbooks_page"])
def get_playbook_settings():
    return ok(automation_view(_db(), None))


@op("PUT", "/playbooks/settings", "Save global automation defaults", "Playbooks",
    ui=["playbooks_settings_save"], json_body=AUTOMATION_SCHEMA)
def put_playbook_settings():
    M.uisettings.save_settings(M.CFG, M.normalize_automation(
        body(), M.playbooks.list_pack_names(M.CFG)))
    return ok(automation_view(_db(), None))


@op("GET", "/playbooks/packs", "List packs (parsed metadata + rules)", "Playbooks",
    ui=["playbooks_page"])
def list_packs():
    return ok(M.playbooks.pack_summaries(M.CFG))


@op("POST", "/playbooks/packs", "Create a pack (blank or cloned)", "Playbooks",
    ui=["playbooks_pack_new"], status=201, json_body=obj({
        "name": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]*$"},
        "clone_from": STR,
        "fmt": {"type": "string", "enum": ["toml", "json"], "default": "toml"}}, ["name"]))
def create_pack():
    data = body()
    name = need(data, "name")
    try:
        M.playbooks.create_pack(M.CFG, name, clone_from=(data.get("clone_from") or None),
                                fmt=data.get("fmt") or "toml")
    except (ValueError, FileNotFoundError) as e:
        raise ApiError(f"Could not create: {e}")
    return ok(_pack(name), 201)


@op("POST", "/playbooks/packs/import", "Import a pack file", "Playbooks",
    ui=["playbooks_import"], status=201,
    multipart=obj({"pack": {**FILE, "description": ".toml or .json pack"}}, ["pack"]))
def import_pack():
    filename, raw = upload("pack")
    try:
        name = M.playbooks.import_pack(M.CFG, filename, raw.decode("utf-8", errors="replace"))
    except ValueError as e:
        raise ApiError(f"Import rejected: {e}")
    return ok(_pack(name), 201)


def _pack(name: str) -> dict:
    if not M.playbooks.valid_pack_name(name):
        raise ApiError("Bad pack name.")
    try:
        text = M.playbooks.read_pack_text(M.CFG, name)
    except FileNotFoundError:
        raise ApiError("No such pack.", 404)
    fmt = "json" if (M.playbooks._pack_path(M.CFG, name) or "").endswith(".json") else "toml"
    return {"name": name, "format": fmt, "content": text}


@op("GET", "/playbooks/packs/{name}", "Get a pack's source", "Playbooks",
    ui=["playbooks_page"])
def get_pack(name):
    return ok(_pack(name))


@op("GET", "/playbooks/packs/{name}/export", "Download a pack file", "Playbooks",
    ui=["playbooks_pack_export"], responses=binary("text/plain", "Pack file"))
def export_pack(name):
    p = _pack(name)
    return file_response(p["content"].encode(), "text/plain", f"{name}.{p['format']}")


@op("PUT", "/playbooks/packs/{name}", "Save a pack's source", "Playbooks",
    ui=["playbooks_pack_save"], json_body=obj({"content": STR}, ["content"]))
def save_pack(name):
    content = body().get("content")
    if not isinstance(content, str):
        raise ApiError("'content' (string) is required.")
    try:
        M.playbooks.write_pack_text(M.CFG, name, content)
    except FileNotFoundError:
        raise ApiError("No such pack.", 404)
    except ValueError as e:
        raise ApiError(f"Could not save: {e}")
    return ok(_pack(name))


@op("DELETE", "/playbooks/packs/{name}", "Delete a pack", "Playbooks",
    ui=["playbooks_pack_delete"])
def delete_pack(name):
    try:
        M.playbooks.delete_pack(M.CFG, name)
    except ValueError as e:
        raise ApiError(f"Could not delete: {e}")
    return ok({"deleted": True, "name": name})


CANDIDATE_ITEM = obj({"signature": STR, "tool": STR, "args_sig": STR},
                     ["signature", "tool"])


@op("GET", "/playbooks/candidates", "List learned-rule candidates", "Playbooks",
    ui=["api_playbooks_candidates", "playbooks_page"])
def list_candidates():
    return ok(M.learning.candidates(_db()))


@op("POST", "/playbooks/candidates/action", "Promote or dismiss candidates", "Playbooks",
    ui=["api_playbooks_candidates_action", "playbooks_candidate_promote",
        "playbooks_candidate_dismiss"],
    json_body=obj({"action": {"type": "string", "enum": ["promote", "dismiss"]},
                   "items": {"type": "array", "items": CANDIDATE_ITEM}},
                  ["action", "items"]))
def candidates_action():
    """Promote adds a rule to the 'learned' pack. Bulk: send several items."""
    data = body()
    items = data.get("items")
    if not isinstance(items, list):
        raise ApiError("items must be a list.")
    return ok(M.svc_candidates_action(data.get("action"), items))


# --------------------------------------------------------------------------- #
#  Settings
# --------------------------------------------------------------------------- #
@op("GET", "/settings", "Organization branding and auth status", "Settings",
    ui=["settings"])
def get_settings():
    s = M.uisettings.load_settings(M.CFG)
    logo = s.get("org_logo_path", "")
    has_logo = bool(logo) and os.path.exists(logo)
    src = ("credentials file" if M.webauth.load_creds(M.AUTH_FILE)
           else ("environment variables" if M.WEB_PASSWORD else "none (loopback, auth off)"))
    return ok({"org_name": s.get("org_name", ""), "has_org_logo": has_logo,
               "auto_resume_tasks": M._auto_resume_enabled(),
               "approve_tool_calls": s["approve_tool_calls"],
               "approval_timeout_minutes": s["approval_timeout_minutes"],
               "repeat_window_minutes": s["repeat_window_minutes"],
               "org_logo_url": f"{API_PREFIX}/settings/org/logo" if has_logo else None,
               "auth": {"required": M._auth_required(), "user": M._display_user(),
                        "source": src, "credentials_file": M.AUTH_FILE}})


@op("PATCH", "/settings/org", "Set the organization name", "Settings",
    ui=["settings_org"], json_body=obj({"org_name": STR}, ["org_name"]))
def update_org():
    name = str(body().get("org_name") or "").strip()
    M.uisettings.save_settings(M.CFG, {"org_name": name})
    return ok({"org_name": name})


@op("PATCH", "/settings/tasks", "Turn resume-tasks-after-restart on or off", "Settings",
    ui=["settings_tasks"], json_body=obj({
        "auto_resume_tasks": {**BOOL, "description": "Re-queue the running task and the "
                              "queue after a clean service stop (upgrade/restart). "
                              "ARTEXNX_AUTO_RESUME in the service environment overrides it."}},
        ["auto_resume_tasks"]))
def update_task_settings():
    data = body()
    val = data.get("auto_resume_tasks")
    if not isinstance(val, bool):
        raise ApiError("auto_resume_tasks must be true or false.")
    return ok({"auto_resume_tasks": M.svc_set_auto_resume(val),
               "effective": M._auto_resume_enabled()})


_REASONER_ENUM = {"type": "string", "enum": ["", "claude", "local"],
                  "description": "\"\" = use config.json"}


@op("GET", "/settings/reasoner", "Reasoner per role, local model server and health",
    "Settings")
def get_reasoner():
    """Effective reasoner per role (planner/worker/retester), where it comes from
    (config.json vs runtime override), the local server URL/model and a live
    health check when a role uses it. The token is never returned."""
    return ok(M.svc_reasoner_state())


@op("PATCH", "/settings/reasoner", "Change the reasoner per role / unavailable action",
    "Settings", ui=["settings_reasoner"], json_body=obj({
        "reasoner": _REASONER_ENUM, "reasoner_planner": _REASONER_ENUM,
        "reasoner_worker": _REASONER_ENUM, "reasoner_retester": _REASONER_ENUM,
        "llm_unavailable_action": {"type": "string", "enum": ["pause", "fallback_claude"],
                                   "description": "pause (default) or retry the call "
                                   "on Claude (its prompt then goes to Anthropic)"}}))
def update_reasoner():
    """Applies from the next task run."""
    return ok(M.svc_set_reasoner(body()))


@op("GET", "/settings/reasoner/models", "Local models installable from the WebUI",
    "Settings")
def get_llm_models():
    """Each model, whether its download is configured yet, the installed one (and
    Bimo size), Bimo's sizes with whether each fits this host, and whether the
    root updater can apply a change here. `options` lists every model + size as
    the Settings select does (`id` bimo:<size> | test, `downloaded`,
    `partial_pct`, `active`, `fits`, `recommended`), and `progress` is the same
    as GET /settings/reasoner/model/progress."""
    return ok(M.svc_llm_models())


@op("GET", "/settings/reasoner/model/progress", "Progress of a local model job",
    "Settings")
def get_llm_model_progress():
    """state idle | queued | running. Running: `action` (switch | download |
    delete), `phase` (preparing | downloading | verifying | installing |
    finishing | deleting), `bytes` / `total` / `pct` while downloading. Idle:
    `last` = the previous model job's result."""
    return ok(M.svc_llm_progress())


@op("POST", "/settings/reasoner/model", "Switch to, download or delete a local model",
    "Settings", ui=["settings_llm_model"], json_body=obj({
        "model": {"type": "string", "enum": ["bimo", "test"]},
        "quant": {"type": "string", "enum": ["", "auto", "Q4_0", "Q4_K_M", "Q5_K_M", "Q8_0"],
                  "description": "Bimo size (bimo only). switch: empty/auto = the largest "
                  "that fits this host; download: empty = that same size; delete: "
                  "required"},
        "action": {"type": "string", "enum": ["switch", "download", "delete"],
                   "description": "switch (default): install it and make it the model "
                   "the server runs (services restart). download: only download + "
                   "verify it; nothing restarts. delete: remove a downloaded model "
                   "that is not active"},
        "force": {**BOOL, "description": "switch: interrupt running/queued tasks (the "
                  "services restart)"}}, ["model"]))
def request_llm_model():
    """Asks the root updater to act: switch re-runs the installer (installed
    branch) with `--reasoner local --llm-model <model>` (and `--llm-quant`);
    download / delete run it with `--llm-fetch-only` / `--llm-delete-model`,
    which touch that one model file only. 409 while tasks run (switch, unless
    force), when the download is not configured, already downloaded (download),
    active or absent (delete), or another update is pending/running; 503
    without the updater."""
    d = body()
    return ok(M.svc_llm_model_request(d.get("model", ""), force=bool(d.get("force")),
                                      quant=str(d.get("quant") or ""),
                                      action=str(d.get("action") or "switch")))


_APPROVAL_SCHEMA = {"type": "string", "enum": ["off", "llm", "all"],
                    "description": "off | llm (model-proposed calls) | all (also "
                    "playbook-rule calls)"}


@op("PATCH", "/settings/approvals", "Approve each tool call: mode and timeout",
    "Settings", ui=["settings_approvals"], json_body=obj({
        "approve_tool_calls": _APPROVAL_SCHEMA,
        "approval_timeout_minutes": {"type": "integer", "minimum": 0, "maximum": 10080,
                                     "description": "unanswered -> denied; 0 = never"}},
        ["approve_tool_calls"]))
def update_approval_settings():
    """Applies to the next tool call, including in a running task."""
    d = body()
    return ok(M.svc_set_approval_settings(d.get("approve_tool_calls"),
                                          d.get("approval_timeout_minutes")))


@op("GET", "/settings/capture", "Packet capture settings", "Settings")
def get_capture_settings():
    """Also reports what the tool agent says about capture (`agent`: available /
    reason / max_mb), or `agent_error` when it can't be reached."""
    out = M.svc_capture_settings()
    try:
        from tools import ToolAgentClient
        h = ToolAgentClient(M.CFG["agent_url"], M.CFG.get("agent_token", "")).health()
        out["agent"] = h.get("capture") or {"available": False,
                                            "reason": "tool agent too old (no capture support)"}
    except Exception as e:  # noqa: BLE001
        out["agent_error"] = str(e)[:300]
    return ok(out)


@op("PATCH", "/settings/retest", "Retests: most model turns per retest", "Settings",
    ui=["settings_retest"], json_body=obj({
        "retest_max_turns": {"type": "integer", "minimum": 1, "maximum": 20,
                             "description": "one tool call per turn; the replay of the "
                             "finding's own command runs first and is free"}},
        ["retest_max_turns"]))
def update_retest_settings():
    return ok(M.svc_set_retest_turns(body().get("retest_max_turns")))


@op("PATCH", "/settings/capture", "Packet capture: on/off and per-command cap",
    "Settings", ui=["settings_capture"], json_body=obj({
        "capture_pcaps": {**BOOL, "description": "capture each tool command's traffic"},
        "pcap_cap_mb": {"type": "integer", "minimum": 1, "maximum": 1024,
                        "description": "whole packets kept per command, in MB; the "
                        "agent clamps to its ARTEXNX_PCAP_MAX_MB"}}))
def update_capture_settings():
    d = body()
    return ok(M.svc_set_capture_settings(d.get("capture_pcaps"), d.get("pcap_cap_mb")))


@op("PATCH", "/settings/repeat-guard", "Repeat guard: window for identical tool calls",
    "Settings", ui=["settings_repeat"], json_body=obj({
        "repeat_window_minutes": {"type": "integer", "minimum": 0, "maximum": 10080,
                                  "description": "within one task, an identical "
                                  "model-proposed tool call (or planner intent) inside "
                                  "this many minutes is not repeated; 0 = off"}},
        ["repeat_window_minutes"]))
def update_repeat_guard():
    """Applies to the next call, including in a running task. Older calls, other
    tasks, playbook-rule calls and retests always run."""
    return ok(M.svc_set_repeat_window(body().get("repeat_window_minutes")))


@op("GET", "/approvals", "Tool calls waiting for approval (all tasks)", "Tasks",
    ui=["approvals_page"])
def list_pending_approvals():
    db = _db()
    return ok([{**M._ser_approval(a), "task_id": a["task_id"]}
               for a in db.list_approvals(status="pending")])


@op("GET", "/tasks/{tid}/approvals", "A task's tool-call approvals", "Tasks")
def list_task_approvals(tid):
    """Newest first; `?status=pending|approved|denied|expired` filters."""
    return ok(M.svc_list_approvals(tid, request.args.get("status") or None))


@op("POST", "/tasks/{tid}/approvals/{aid}", "Approve or deny a pending tool call",
    "Tasks", ui=["task_approval"], json_body=obj({
        "decision": {"type": "string", "enum": ["approve", "deny"]},
        "note": {**STR, "description": "optional; a deny note is shown to the model"}},
        ["decision"]))
def decide_task_approval(tid, aid):
    """409 if it was already decided or expired."""
    d = body()
    return ok(M.svc_decide_approval(tid, aid, d.get("decision", ""), d.get("note", "")))


@op("GET", "/settings/org/logo", "Get the organization logo", "Settings",
    ui=["org_logo"], responses=binary("image/*", "Logo image"))
def get_org_logo():
    s = M.uisettings.load_settings(M.CFG)
    p = s.get("org_logo_path", "")
    if not p or not os.path.exists(p):
        raise ApiError("No logo.", 404)
    with open(p, "rb") as fh:
        return Response(fh.read(), mimetype=s.get("org_logo_mime") or "image/png")


@op("PUT", "/settings/org/logo", "Upload the organization logo", "Settings",
    ui=["settings_org_logo"],
    multipart=obj({"logo": {**FILE, "description": "PNG/JPG/SVG, ≤2 MB"}}, ["logo"]))
def put_org_logo():
    name, data = upload("logo")
    M.svc_set_org_logo(name, data)
    return ok({"has_org_logo": True, "org_logo_url": f"{API_PREFIX}/settings/org/logo"})


@op("PUT", "/settings/credentials", "Change the WebUI/API username and password",
    "Settings", ui=["settings_save"], json_body=obj({
        "user": STR, "password": {**STR, "format": "password"},
        "confirm": {**STR, "format": "password",
                    "description": "Optional; must equal password if sent"}},
        ["user", "password"]))
def put_credentials():
    """Takes effect immediately for the WebUI and the API: later requests must
    use the new credentials."""
    data = body()
    pw = str(data.get("password") or "")
    M.svc_save_credentials(str(data.get("user") or ""), pw,
                           str(data["confirm"]) if "confirm" in data else pw)
    return ok({"updated": True, "user": M._display_user()})


# --------------------------------------------------------------------------- #
#  Software updates
# --------------------------------------------------------------------------- #
@op("GET", "/updates/status", "Running version, updater status, pending update",
    "Updates", ui=["settings"])
def get_update_status():
    """No network call: `last_check` is the cached result of the last
    `POST /updates/check` (null if none). `can_apply`/`reason` say whether this
    install has the root updater (set up by install.sh). `status` is the root
    updater's last/current run; `pending` is a requested-but-not-started update."""
    return ok(M.svc_update_state())


@op("POST", "/updates/check", "Check GitHub for branches and their versions", "Updates",
    ui=["update_check"])
def check_updates():
    """Lists every branch of the update repo with its VERSION and `compare`
    (newer / same / older / unknown) against the running version. On failure
    `error` is set and `branches` is empty (HTTP 200)."""
    return ok(M.svc_update_check(force=True))


@op("GET", "/updates/schedule", "Automatic update-check schedule", "Updates")
def get_update_schedule():
    """`schedule` (off | hourly | daily | weekly), `time` (HH:MM server local
    time), `day` (mon..sun), `last_check` and `next_check` (Unix time or null)."""
    return ok(M.svc_update_schedule())


@op("PATCH", "/updates/schedule", "Set the automatic update-check schedule", "Updates",
    ui=["settings_update_schedule"], json_body=obj({
        "schedule": {"type": "string", "enum": ["off", "hourly", "daily", "weekly"]},
        "time": {**STR, "description": "HH:MM, 24-hour, server local time (daily/weekly)"},
        "day": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                "description": "Weekday (weekly)"}}, ["schedule"]))
def set_update_schedule():
    """Scheduled runs only CHECK for updates (like `POST /updates/check`); a
    newer version is reported, never applied automatically."""
    d = body()
    for k in ("schedule", "time", "day"):
        if k in d and d[k] is not None and not isinstance(d[k], str):
            raise ApiError(f"{k} must be a string.")
    return ok(M.svc_set_update_schedule(need(d, "schedule"), d.get("time"), d.get("day")))


@op("POST", "/updates/apply", "Apply an update now or schedule it", "Updates",
    ui=["update_apply"], json_body=obj({
        "ref": {**STR, "description": "Branch name, e.g. main or dev"},
        "run_at": {**STR, "description": "'now' (default), Unix time, or ISO-8601 "
                   "(e.g. 2026-12-01T02:00:00Z; no offset = server local time)"},
        "force": {**BOOL, "description": "Apply now even if tasks are running/queued "
                  "(they are interrupted, and re-queued after the restart when "
                  "auto_resume_tasks is on)"}}, ["ref"]))
def apply_update():
    """Writes the update request; the root updater applies it (immediately, or
    within a minute of `run_at`) and restarts the services. Replaces any pending
    request. 409 if an update is running, or tasks are active and force is not set."""
    data = body()
    run_at = data.get("run_at", "now")
    if not isinstance(run_at, (str, int, float)) or isinstance(run_at, bool):
        raise ApiError("run_at must be a string or number.")
    return ok(M.svc_update_apply(need(data, "ref"), run_at, force=bool(data.get("force"))),
              202)


@op("DELETE", "/updates/pending", "Cancel a pending/scheduled update", "Updates",
    ui=["update_cancel"])
def cancel_update():
    return ok({"cancelled": M.svc_update_cancel()})


# --------------------------------------------------------------------------- #
#  Backup & restore (whole instance)
# --------------------------------------------------------------------------- #
@op("GET", "/backups", "List whole-instance backups", "Backup", ui=["settings"])
def list_backups():
    return ok({"backups_dir": M.backup.backups_dir(M.CFG), "backups": M.svc_backup_list()})


@op("POST", "/backups", "Create a whole-instance backup", "Backup", ui=["backup_create"],
    status=201, json_body=obj({"include_logs": BOOL,
                               "include_captures": {**BOOL, "description":
                                                    "Include packet captures (pcap + TLS keys)"},
                               "label": {**STR, "description": "Short label for the file name"}}))
def create_backup():
    """Database + every instance file (settings, login, playbooks, per-target files,
    config.json, custom templates/themes/importers). Root-only service files are CLI-only
    (`sudo scripts/artexnx-backup.py create --system`)."""
    d = body()
    return ok(M.svc_backup_create(bool(d.get("include_logs")), str(d.get("label") or ""),
                                  bool(d.get("include_captures"))), 201)


@op("GET", "/backups/{name}", "Download a backup archive", "Backup", ui=["backup_download"],
    responses=binary("application/gzip", "tar.gz instance backup"))
def download_backup(name):
    return M.send_file(M.svc_backup_path(name), mimetype="application/gzip",
                       as_attachment=True, download_name=name)


@op("POST", "/backups/upload", "Upload a backup archive (verified, not applied)", "Backup",
    ui=["backup_upload"], status=201,
    multipart=obj({"backup": {**FILE, "description": "artexnx-backup-*.tar.gz"}}, ["backup"]))
def upload_backup():
    return ok(M.svc_backup_upload(request.files.get("backup")), 201)


@op("POST", "/backups/{name}/restore", "Restore: REPLACE all instance data with a backup",
    "Backup", ui=["backup_restore"],
    json_body=obj({"confirm": {**BOOL, "description": "Must be true"},
                   "restore_connection": {**BOOL, "description":
                                          "Also restore the tool-agent and model-server "
                                          "connection (URL/token) and the reasoner"}},
                  ["confirm"]))
def restore_backup(name):
    """Refused (409) while tasks are queued or running. A `pre-restore` backup is taken
    first. Restart artexnx-web afterwards to load the restored config.json."""
    d = body()
    return ok(M.svc_backup_restore(name, d.get("confirm") is True,
                                   bool(d.get("restore_connection"))))


@op("DELETE", "/backups/{name}", "Delete a backup", "Backup", ui=["backup_delete"])
def delete_backup(name):
    M.svc_backup_delete(name)
    return ok({"deleted": name})


# --------------------------------------------------------------------------- #
#  Logs
# --------------------------------------------------------------------------- #
@op("GET", "/logs", "Log tail, level, retention and files", "Logs",
    ui=["logs_page", "api_logs"],
    query=[{"name": "lines", "in": "query",
            "schema": {"type": "integer", "default": 300, "minimum": 1, "maximum": 5000}}])
def get_logs():
    try:
        lines = max(1, min(5000, int(request.args.get("lines", 300))))
    except ValueError:
        raise ApiError("lines must be an integer.")
    s = M.uisettings.load_settings(M.CFG)
    return ok({"tail": M.logkit.tail(M.CFG, lines), "level": s["log_level"],
               "retention_days": s["log_retention_days"],
               "last_rotation": s.get("log_last_rotation", ""),
               "log_file": M.logkit.log_file(M.CFG),
               "files": M.logkit.list_log_files(M.CFG)})


@op("PUT", "/logs/level", "Set the log level", "Logs", ui=["logs_set_level"],
    json_body=obj({"level": {"type": "string", "enum": ["none", "error", "debug"]}},
                  ["level"]))
def put_log_level():
    level = str(need(body(), "level"))
    M.svc_set_log_level(level)
    return ok({"level": level})


@op("PUT", "/logs/retention", "Set log retention (days)", "Logs",
    ui=["logs_set_retention"],
    json_body=obj({"days": {"type": "integer", "minimum": 1, "maximum": 3650}}, ["days"]))
def put_log_retention():
    """Applies at the next daily rotation."""
    return ok({"retention_days": M.svc_set_log_retention(need(body(), "days"))})


@op("POST", "/logs/rotate", "Force log rotation now", "Logs", ui=["logs_rotate"])
def rotate_logs():
    return ok({"rotated_at": M.svc_rotate_logs()})


@op("GET", "/logs/files/{name}", "Download a log file", "Logs", ui=["log_download"],
    responses=binary("text/plain", "Log file (.gz files are decompressed)"))
def get_log_file(name):
    path = M.logkit.safe_log_path(M.CFG, name)
    if not path:
        raise ApiError("No such log file.", 404)
    try:
        data = M.logkit.read_log_bytes(path)
    except OSError as e:
        raise ApiError(f"Could not read log: {e}", 500)
    return file_response(data, "text/plain", name.removesuffix(".gz"))


# --------------------------------------------------------------------------- #
#  OpenAPI document + Swagger UI
# --------------------------------------------------------------------------- #
def openapi_spec() -> dict:
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "ARTEX-NX API",
            "version": M.get_version(),
            "description": (
                "REST API with feature parity to the ARTEX-NX WebUI. Authenticate "
                "with the **same HTTP Basic credentials as the WebUI** (Settings → "
                "Authentication, or `scripts/reset-auth.py`).\n\n"
                "Request bodies are `application/json` unless an endpoint takes a "
                "file upload (`multipart/form-data`). Errors are "
                "`{\"error\": \"...\"}` with a 4xx/5xx status.\n\n"
                "⚠ Creating or running a task launches **live testing** against "
                "the target's scope."),
        },
        "servers": [{"url": API_PREFIX}],
        "security": [{"basicAuth": []}],
        "tags": [{"name": n} for n in (
            "Meta", "Targets", "Scope", "Assets", "Contacts", "Tasks", "Findings",
            "Reports", "Report templates", "Bounty import", "Playbooks", "Settings", "Updates",
            "Logs")],
        "paths": _PATHS,
        "components": {
            "securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}},
            "schemas": {"Error": obj({"error": STR}, ["error"])},
            "responses": {
                "Unauthorized": {"description": "Missing or wrong credentials",
                                 "content": {"application/json": {
                                     "schema": {"$ref": "#/components/schemas/Error"}}}},
                "Error": {"description": "Bad request / not found / conflict",
                          "content": {"application/json": {
                              "schema": {"$ref": "#/components/schemas/Error"}}}},
            },
        },
    }


SWAGGER_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ARTEX-NX API explorer</title>
<link rel="stylesheet" href="{cdn}/swagger-ui.css">
<style>body{{margin:0}} .topbar{{display:none}}
 .nx-bar{{font:14px system-ui,sans-serif;padding:10px 20px;background:#1b1f27;color:#ddd}}
 .nx-bar a{{color:#7cc4ff}}</style>
</head><body>
<div class="nx-bar"><b>ARTEX-NX</b> API explorer · v{version} ·
 <a href="/">back to the WebUI</a> · <a href="{spec}">openapi.json</a></div>
<div id="swagger-ui"></div>
<script src="{cdn}/swagger-ui-bundle.js"></script>
<script>
window.ui = SwaggerUIBundle({{
  url: "{spec}", dom_id: "#swagger-ui", deepLinking: true,
  persistAuthorization: false, tryItOutEnabled: false,
  // Same-origin requests reuse the Basic credentials you logged in with.
  requestInterceptor: function(r){{ r.credentials = "same-origin"; return r; }}
}});
</script></body></html>"""


def _swagger_page():
    html = SWAGGER_HTML.format(cdn=SWAGGER_UI_CDN, version=M.get_version(),
                               spec=f"{API_PREFIX}/openapi.json")
    return Response(html, mimetype="text/html")


def _spec_view():
    return ok(openapi_spec())


# --------------------------------------------------------------------------- #
#  Wiring
# --------------------------------------------------------------------------- #
@bp.before_request
def _csrf_guard():
    """Reject state-changing requests from another origin. Browsers always send
    Origin on cross-site POST/PUT/PATCH/DELETE; non-browser clients don't."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if origin and origin != "null" and urlparse(origin).netloc != request.host:
        return err("Cross-origin request refused.", 403)
    if origin == "null":
        return err("Cross-origin request refused.", 403)
    return None


def init_app(app, app_module: ModuleType) -> None:
    """Register the API blueprint, the spec and Swagger UI on the WebUI app.
    Called once at the bottom of webui/app.py."""
    global M
    M = app_module
    app.add_url_rule(f"{API_PREFIX}/openapi.json", endpoint="api_openapi",
                     view_func=_spec_view, methods=["GET"])
    app.add_url_rule("/api/docs", endpoint="api_docs", view_func=_swagger_page,
                     methods=["GET"])
    app.register_blueprint(bp)

    from werkzeug.exceptions import HTTPException

    def _json_http_error(e: HTTPException):
        if request.path.startswith(API_PREFIX):
            return err(e.description or e.name, e.code or 500)
        return e

    for code in (400, 404, 405, 413, 415):
        app.register_error_handler(code, _json_http_error)
