"""
Operator-adjustable runtime settings for ARTEX-NX (separate from the static
config.json): log level/retention, org branding, task auto-resume and
playbook automation defaults. Stored as JSON next to the
database so the WebUI and CLI agree. Stdlib only.
"""

from __future__ import annotations

import json
import os

DEFAULTS = {
    "log_level": "error",        # none | error | debug
    "log_retention_days": 14,
    "log_last_rotation": "",     # ISO timestamp of the last forced rotation
    "org_name": "",              # operator / testing firm name (for reports)
    "org_logo_path": "",
    "org_logo_mime": "",
    # Re-queue tasks that a clean service stop (upgrade/restart) interrupted.
    "auto_resume_tasks": True,
    # ----- Playbooks engine: GLOBAL automation defaults -----
    # A target inherits these unless it overrides them (playbook_settings table).
    "pb_mode": "assist",                  # off | suggest | assist | auto (default assist since 0.42.0)
    "pb_auto_require_allowlisted": True,  # auto-promote: only allowlisted-tool candidates
    "pb_auto_min_recurrence": 3,          # auto-promote: min times seen (N)
    "pb_auto_min_targets": 2,             # auto-promote: min distinct targets (M)
    "pb_auto_max_scope_blocks": 0,        # auto-promote: max scope-blocks tolerated
    "pb_max_tool_execs": 40,              # per-task cap on rule-driven tool runs
    "pb_max_chain_depth": 3,              # per-intent cap on chained rule runs
    "pb_enabled_packs": [],               # [] = all packs; else list of pack names
    # ----- Reasoner (runtime overrides of config.json; "" = use config.json) -----
    "reasoner": "",                       # "" | claude | local
    "reasoner_planner": "",               # "" | claude | local
    "reasoner_worker": "",
    "reasoner_retester": "",
    # Local model down/unreachable: pause the task (default) or retry the call on
    # Claude (sends that prompt, incl. target data, to Anthropic; logged).
    "llm_unavailable_action": "pause",    # pause | fallback_claude
    # ----- Operator approval of tool calls -----
    # off | llm (calls the MODEL proposed) | all (also playbook-rule calls)
    "approve_tool_calls": "off",
    "approval_timeout_minutes": 60,       # unanswered -> denied; 0 = wait forever
    # ----- Repeat guard (within ONE task) -----
    # An identical model-proposed tool call (same tool + args) that already ran
    # OK in this task less than this many minutes ago is not re-run (the earlier
    # output is returned), and an identical planner intent is not re-dispatched.
    # Older calls, other tasks, playbook rules and retests always run. 0 = off.
    "repeat_window_minutes": 30,
    # ----- Per-command packet capture (0.48.0) -----
    # The tool agent runs each command in its own network namespace (pasta) and
    # sends back a pcap (+ TLS keys). Kept: whole packets up to this many MB per
    # command; the agent also clamps to its own ARTEXNX_PCAP_MAX_MB.
    "capture_pcaps": True,
    # ----- Retests (0.50.0) -----
    # Most model turns one retest may take (one tool call per turn). A replay of
    # the finding's own command runs first and costs no turn.
    "retest_max_turns": 4,
    "pcap_cap_mb": 50,
    # ----- Automatic update CHECKS (never applied automatically) -----
    # off | hourly | daily | weekly. Off by default: no outbound call to GitHub
    # unless the operator turns it on (or clicks "Check for updates").
    "update_check_schedule": "off",
    "update_check_time": "03:00",         # HH:MM server local time (daily / weekly)
    "update_check_day": "mon",            # weekly: mon..sun
    "update_check_last": 0,               # epoch of the last check (manual or scheduled)
    # Summary of the last check, so the "update available" badge survives a
    # WebUI restart: {"checked_at", "error", "newer": [{"name", "version"}]}.
    "update_check_result": {},
}

UPDATE_CHECK_SCHEDULES = ("off", "hourly", "daily", "weekly")
UPDATE_CHECK_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

REPEAT_WINDOW_MAX = 10_080   # one week
PCAP_CAP_MAX_MB = 1024
RETEST_MAX_TURNS_MAX = 20

APPROVAL_MODES = ("off", "llm", "all")

REASONER_KEYS = ("reasoner", "reasoner_planner", "reasoner_worker", "reasoner_retester")

# The automation keys (subset of DEFAULTS) a target may override per-engagement.
PB_KEYS = (
    "pb_mode", "pb_auto_require_allowlisted", "pb_auto_min_recurrence",
    "pb_auto_min_targets", "pb_auto_max_scope_blocks", "pb_max_tool_execs",
    "pb_max_chain_depth", "pb_enabled_packs",
)
PB_MODES = ("off", "suggest", "assist", "auto")


def settings_path(cfg: dict) -> str:
    return (os.environ.get("ARTEXNX_UI_SETTINGS")
            or os.path.join(os.path.dirname(os.path.abspath(
                cfg.get("db_path", "data/artexnx.db"))) or ".", "webui_settings.json"))


def load_settings(cfg: dict) -> dict:
    s = dict(DEFAULTS)
    path = settings_path(cfg)
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            s.update({k: data[k] for k in DEFAULTS if k in data})
    except (OSError, json.JSONDecodeError):
        pass
    # sanitize
    if s["log_level"] not in ("none", "error", "debug"):
        s["log_level"] = "error"
    try:
        s["log_retention_days"] = max(1, min(3650, int(s["log_retention_days"])))
    except (TypeError, ValueError):
        s["log_retention_days"] = 14
    s["auto_resume_tasks"] = bool(s.get("auto_resume_tasks", True))
    for k in REASONER_KEYS:
        if s.get(k) not in ("", "claude", "local"):
            s[k] = ""
    if s.get("llm_unavailable_action") not in ("pause", "fallback_claude"):
        s["llm_unavailable_action"] = "pause"
    if s.get("approve_tool_calls") not in APPROVAL_MODES:
        s["approve_tool_calls"] = "off"
    try:
        s["approval_timeout_minutes"] = max(0, min(10_080, int(s["approval_timeout_minutes"])))
    except (TypeError, ValueError):
        s["approval_timeout_minutes"] = 60
    try:
        s["repeat_window_minutes"] = max(0, min(REPEAT_WINDOW_MAX, int(s["repeat_window_minutes"])))
    except (TypeError, ValueError):
        s["repeat_window_minutes"] = 30
    try:
        s["retest_max_turns"] = max(1, min(RETEST_MAX_TURNS_MAX, int(s["retest_max_turns"])))
    except (TypeError, ValueError):
        s["retest_max_turns"] = 4
    s["capture_pcaps"] = bool(s.get("capture_pcaps", True))
    try:
        s["pcap_cap_mb"] = max(1, min(PCAP_CAP_MAX_MB, int(s["pcap_cap_mb"])))
    except (TypeError, ValueError):
        s["pcap_cap_mb"] = 50
    if s.get("update_check_schedule") not in UPDATE_CHECK_SCHEDULES:
        s["update_check_schedule"] = "off"
    t = str(s.get("update_check_time") or "")
    hh, _, mm = t.partition(":")
    if not (hh.isdigit() and mm.isdigit() and int(hh) < 24 and int(mm) < 60 and len(mm) == 2):
        s["update_check_time"] = "03:00"
    else:
        s["update_check_time"] = f"{int(hh):02d}:{mm}"
    if s.get("update_check_day") not in UPDATE_CHECK_DAYS:
        s["update_check_day"] = "mon"
    try:
        s["update_check_last"] = max(0, int(s.get("update_check_last") or 0))
    except (TypeError, ValueError):
        s["update_check_last"] = 0
    res = s.get("update_check_result")
    if not isinstance(res, dict):
        res = {}
    newer = res.get("newer") if isinstance(res.get("newer"), list) else []
    s["update_check_result"] = {
        "checked_at": res.get("checked_at") if isinstance(res.get("checked_at"), int) else 0,
        "error": str(res.get("error") or "")[:500],
        "newer": [{"name": str(b.get("name", ""))[:100], "version": str(b.get("version", ""))[:40]}
                  for b in newer[:20] if isinstance(b, dict)]}
    s = sanitize_pb(s)
    return s


def sanitize_pb(s: dict) -> dict:
    """Clamp/normalize the playbook automation keys in-place and return s."""
    if s.get("pb_mode") not in PB_MODES:
        s["pb_mode"] = "assist"
    s["pb_auto_require_allowlisted"] = bool(s.get("pb_auto_require_allowlisted", True))
    for k, lo, hi, dv in (("pb_auto_min_recurrence", 1, 10_000, 3),
                          ("pb_auto_min_targets", 1, 10_000, 2),
                          ("pb_auto_max_scope_blocks", 0, 10_000, 0),
                          ("pb_max_tool_execs", 1, 100_000, 40),
                          ("pb_max_chain_depth", 1, 1_000, 3)):
        try:
            s[k] = max(lo, min(hi, int(s.get(k, dv))))
        except (TypeError, ValueError):
            s[k] = dv
    packs = s.get("pb_enabled_packs", [])
    if not isinstance(packs, list):
        packs = []
    s["pb_enabled_packs"] = [str(p) for p in packs]
    return s


def resolve_automation(global_settings: dict, overrides: dict | None) -> dict:
    """Effective automation settings for a target: global defaults with the
    target's per-engagement overrides applied, then sanitized."""
    eff = {k: global_settings.get(k, DEFAULTS[k]) for k in PB_KEYS}
    for k, v in (overrides or {}).items():
        if k in PB_KEYS and v is not None:
            eff[k] = v
    return sanitize_pb(eff)


def save_settings(cfg: dict, updates: dict) -> dict:
    s = load_settings(cfg)
    s.update({k: v for k, v in updates.items() if k in DEFAULTS})
    path = settings_path(cfg)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, path)
    return load_settings(cfg)


def effective_llm_cfg(cfg: dict, settings: dict | None = None) -> dict:
    """config.json reasoner keys with the WebUI's non-empty runtime overrides on top."""
    import config as _config  # local: keep import graph flat
    out = {k: cfg.get(k, _config.DEFAULTS.get(k)) for k in _config.LLM_KEYS}
    s = settings if settings is not None else load_settings(cfg)
    for k in REASONER_KEYS:
        if s.get(k):
            out[k] = s[k]
    return out
