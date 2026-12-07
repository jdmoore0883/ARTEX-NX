# harness/ — engine notes

Loaded when working in `harness/`. Core rules (RULE 0, invariants, JSON protocol)
are in the root `CLAUDE.md`. Topic files that load on their own paths:
playbooks, reports, storage/export, logging — see `.claude/rules/`.

## File map

```
graph.py          SQLite dual-graph store (asset graph + exploration graph). ALL state.
scope.py          ScopeGate (include/exclude, domains+CIDR) + argv deny rules. Deterministic.
tools.py          ToolDispatcher: scope-checks a tool call, then HTTP to the tool agent.
                  Adding a tool: see tool-agent/CLAUDE.md.
agents/llm.py     ClaudeDriver: runs `claude -p` (or ARTEXNX_LLM_CMD), parses JSON out. No
                  network client here. LLMError / LLMRateLimitError / LLMUnavailableError.
agents/local_llm.py  LocalLLMDriver: llama-server (OpenAI API) via urllib. Default
                  json_schema: per-role schema from role_tools() (decision_schema;
                  llama.cpp treats missing additionalProperties as false, so every
                  field is listed and free-form objects are opened). hermes:
                  tool_calls / <tool_call> / bare {"name","arguments"} -> the SAME
                  decision JSON (decision_from_reply). Schema strings/lists are
                  length-capped (_MAX_LEN/_MAX_ITEMS) against repetition loops;
                  decide() re-asks ONCE on an unusable reply.
agents/routing.py make_driver(role, cfg): claude | local per role; FallbackDriver applies
                  Settings `llm_unavailable_action` (pause | fallback_claude) per call.
agents/rules.py   RuleDriver: the DETERMINISTIC reasoner. Emits the SAME JSON decisions
                  as ClaudeDriver from playbook rules, or abstains (None). Consulted
                  BEFORE the LLM in run_worker. Also classify_llm_action() for learning.
playbooks.py      Pack engine (load/parse/write packs, normalization, rule matching,
                  arg templating, fingerprint, seeding, promotion).
learning.py       Candidate promotion/dismiss + guardrailed auto-promotion (auto mode).
playbooks_default/  Shipped default packs, SEEDED into the data-dir playbooks/.
pcaplist.py       Shallow packet list of a pcap (0.49.0): Ethernet/SLL/raw IP, IPv4/6,
                  TCP/UDP/ICMP/ARP headers, protocol from ports; no payload decoding.
                  packet_page() skips records before the page; never raises on bad data.
evidence.py       Locate a finding's evidence quote in tool output (whole quote, then
                  per line, case-insensitive): engine finding links + WebUI highlights.
orchestrator.py   Engine: the loop. run_task / run_worker / run_retester. The only
                  place that mutates the graph from model decisions. frame_untrusted() here.
                  run_worker consults the RuleDriver first (assist/auto) before the LLM.
reports.py        Mustache-ish renderer + build_context + md->html.
report_templates/ *.md templates (technical, executive, bug-bounty). Operator-editable.
prompts/          planner.md / worker.md / retester.md — the agent system prompts.
config.py         config.json + env overrides. Defaults to loopback agent.
storage.py        On-disk per-target/per-task layout, scans/evidence, export bundles.
backup.py         Whole-instance backup/restore (components(), restore_backup). Rules:
                  .claude/rules/storage.md. CLI scripts/artexnx-backup.py.
webauth.py        Shared WebUI credential store (salted PBKDF2 in web_auth.json, env fallback).
logkit.py         Local logging (see .claude/rules/logging.md).
uisettings.py     Runtime settings store (webui_settings.json): log_level,
                  log_retention_days, org_name, org_logo_path/mime, automation defaults.
branding.py       Logo upload storage (uploads/ next to the db) + data_uri() for reports.
version.py        Reads the top-level VERSION file.
updater.py        WebUI side of self-update: GitHub branch/VERSION check, request +
                  status files. The root side is scripts/artexnx-updater.py.
```

## Data model (SQLite, see graph.py SCHEMA)

- **Asset graph (shared):** `companies → scopes → assets` (root_domain|subdomain|ip|
  service|app|endpoint), dedup `(company,kind,value)`.
- **Exploration graph (per task):** `tasks → intents → facts / findings`.
- **anchors**(node_kind,node_id,asset_id) link exploration nodes ↔ assets → coverage.
- **traffic** = captured request/response evidence. **traces** = every tool exec.
  **retests**, **llm_calls** (turn/token accounting).
- `findings.trace_id` / `traffic.trace_id` (0.45.5) = the command that produced
  the row; `findings.traffic_id` = that command's traffic. `run_worker` keeps a
  `runs` list per intent and `_finding_link` picks the trace (evidence match →
  last OK → last). NULL = no command recorded (pre-0.45.5). Tests:
  tests/test_finding_links.py (`STUB_WORKER_TURNS` scripts the stub per turn).
- `traces.scan_file` (0.47.0) = the task's `scans/` file with the full output (DB
  keeps 200 KB). Findings table queries: `Graph.query_findings` / `finding_facets`.
- `pcap_captures` (0.48.0) = one row per traced run that got a capture report
  (captured / unavailable / failed / disabled) with true + kept sizes, for
  analytics; files `<trace_id>.pcap|.keys|.dsb.pcapng` in `scans/`
  (`storage.save_capture`). `Engine._dispatcher` passes uisettings
  `capture_pcaps` / `pcap_cap_mb` to `ToolDispatcher(capture=)`; the client
  asks the agent for a tar result bundle (`tools.read_bundle`) and
  `_exec_tool` → `_store_capture` saves it and ALWAYS `result.release()`s the
  temp dir. A timed-out run shows the model its partial output.
- **Retests are jobs** (0.50.0): `retests.status` queued|running|done|failed|
  interrupted, `source` replay|llm|manual, `trace_ids`, `tokens`, `regressed`.
  `Engine.run_retester(fid, note, retest_id)`: replay the finding's trace (same
  tool + stored args, scope re-checked; evidence verbatim -> still_reproducible,
  no model; never "fixed" from replay), then the model (`retest_max_turns`, ONE
  run_tool per turn, rate limit -> interrupted, LLMError -> failed; never
  raises for those). Traces get role "retester" (`_exec_tool(role=)`); replay
  uses `source="replay"` (approval mode "llm" doesn't ask, like rules). Status
  effects live in `Graph._apply_retest_effect` (false_positive never changed).
  Retest tokens go to llm_calls but NOT the task budget. Tests: tests/test_retest.py.
- A "target/engagement" in the UI == a `company` with scope + assets.

## Scope exclusions & tool suitability (0.13)

`scope.py` classifies each rule (url/cidr/ip/host). Exclusions are precise:
`_rule_matches` blocks a URL exclusion at path level (same host + path prefix), so
excluding one URL does not exclude the host. `ScopeGate.tool_exclude_values(tool)`
returns only the exclusion TYPES a tool can use (`TOOL_EXCLUDE_TYPES`); the
dispatcher injects them as `args['exclude']`, and the agent's `build_argv` maps
them to `--exclude` (nmap) / `-exclude-hosts` (nuclei). URL exclusions are never
passed to host/IP tools. When adding a tool with an exclude flag, add it to both
`TOOL_EXCLUDE_TYPES` (scope) and `build_argv` (agent).

## Flags + inserted assets are scope-gated too (0.34.1)

`ToolDispatcher.dispatch` also runs `ScopeGate.check_flags(tool, flags)` (bash:
the `cmd`): target-adding options (`FLAG_TARGET_OPTS`) are refused and every
destination-looking token (`looks_like_target`: URL/IP/CIDR/dotted host, incl.
`--opt=value`) must pass `check()`. The heuristic errs toward "is a target"
(a false positive only denies a call). `run_worker`'s `insert_assets` drops
out-of-scope network values and records them as one fact instead.

## Task statuses, health & restart

**Final statuses** (`orchestrator.run_task` must end in one, never leave
`running`): `done` (goal proved, or planner done with an empty frontier),
`capped` (the task's OWN turn/token budget or `max_planner_rounds` ran out),
`failed` (LLM error / crash), `interrupted` (service stopped mid-run). `wrapup`
is legacy (pre-0.29) and is migrated to `capped` in `Graph._migrate`. Keep the
word **"exhausted"** free: it's reserved for future LLM-subscription token
monitoring, which is a different thing from a task's budget.

The **DB status is the source of truth**. WebUI `RUN_STATE` only holds live
`queued`/`running`; `_task_state()` ignores anything else in it.

Clean stop (SIGTERM/SIGINT → `_on_shutdown_signal`) marks the running task
`interrupted` and records it + the queue in `tasks.resume_pending/resume_rank`
(rank 0 = was running). On start, `_reconcile_orphans` marks tasks an UNCLEAN
stop left `running` as `interrupted` (or `capped` if budget spent), then
`_resume_after_restart` re-queues recorded tasks in order when auto-resume is on
(Settings, `uisettings.auto_resume_tasks`, default on; `ARTEXNX_AUTO_RESUME`
overrides). Crashed tasks are never auto-resumed. A watchdog logs stalls (no
progress past `ARTEXNX_STALL_SECONDS`). Restart/continue (`restart_task`) calls
`reset_claimed_intents` (claimed→frontier) + `extend_budget` if exhausted, then
enqueues — the engine resumes from graph state, it does not restart from zero.
Tests: `tests/test_task_status.py`.

## Reasoner selection (0.35.0)

`Engine._llm(role)` builds one driver per role per run from config.json
(`config.LLM_KEYS`) + WebUI overrides (`uisettings.effective_llm_cfg`).
`LLMUnavailableError` subclasses `LLMRateLimitError`, so a down local server
PAUSES the task (`interrupted`) through the existing rate-limit path. Every
`llm_calls` row records `backend`. Tool stdout shown to the model is capped at
`tool_output_chars`. Tests: tests/test_local_llm.py (stub HTTP server).

## Tool-call approval (0.39.0)

`_exec_tool(..., source=llm|rule|retester)` calls `_await_approval` first. Mode
from uisettings `approve_tool_calls` (off | llm | all). `dispatcher.precheck()`
runs before asking, so scope-refused calls are never put to the operator. The
run blocks polling `tool_approvals` (touching `tasks.updated_at` so it isn't a
stall) until approved / denied / `approval_timeout_minutes`; a refusal is fed
back as the (framed) tool result. `run_task` expires stale pending rows.

## Repeat guard + args shape (0.40.0)

`_exec_tool` (source `llm` only) calls `_repeat_tool_result` BEFORE approval:
`Graph.recent_identical_trace` finds a successful (`exit_code=0`) trace in the
same task, same tool, `canonical_args` equal, within uisettings
`repeat_window_minutes`; the call is not run and that output is returned.
`apply_planner` skips an intent whose normalized summary was dispatched in the
window and queues a note (`_planner_notes`) for the next planner prompt, which
also lists recent intents (`_intents_block`). Rules and retests are exempt on
purpose (re-runs are their job). `tools.args_shape_error` (in `precheck`) and the
agent's `flags_list` both refuse non-string `flags` / bash `cmd`; keep them in
sync. Tests: tests/test_repeat_guard.py.

## Gotchas

- `claude -p --output-format json` wraps the reply in an envelope; `llm.py` reads
  `.result`. A custom `ARTEXNX_LLM_CMD` is expected to print raw text.
