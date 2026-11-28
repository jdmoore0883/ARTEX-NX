# CLAUDE.md — handoff notes for future Claude instances

Condensed map of ARTEX-NX so you can orient fast and extend it safely. Read this
before changing anything.

## RULE 0 — anonymous information only (read this first)

Use **only anonymous / placeholder information** anywhere in this project: code,
comments, docs, examples, tests, sample data, UI placeholders, report templates,
commit messages — everything. **Never** hard-code or bake in a real person's name,
a real company/customer/client name, real domains, IPs, emails, tokens, or any
other personal or internal identifying detail.

- Use neutral placeholders: `Acme`, `Acme Corp`, `example.com` / `*.acme.test`,
  `Jane Doe`, `Your organization name`, `jane@acme.test`, etc.
- Real client/engagement details belong in the **running database at runtime**
  (entered by the operator in the WebUI), never in the source tree.
- This applies to programmers and to Claude. If you're tempted to add a real
  name "just as an example," use a placeholder instead.

(There is one specific operator org name that must never appear in this project
unless explicitly requested in the moment — see the imported project-memory file.)

## Versioning — read this first

The version lives in the top-level **`VERSION`** file, read at runtime by
`harness/version.py` (and by `tool-agent/agent_server.py`, which reads the file
directly since it's stdlib-only). It shows in the WebUI header, `run_task.py
version`, and the tool agent `/health`.

**Bump `VERSION` on every change, and add a `CHANGELOG.md` entry.** Semantic
versioning: PATCH for fixes, MINOR for features, MAJOR for breaking changes.

## Naming note (de-Kali'd in 0.9.0)

The execution host is called the **tools host** (any Linux box with the scanners,
Kali being the canonical one). Directory is `tool-agent/` (not `kali-agent/`), the
unified installer is `install.sh` (`--all`/`--agent`/`--web`), config keys are `agent_url` /
`agent_token` (legacy `kali_url`/`kali_token` + `ARTEXNX_KALI_*` still accepted),
and the client class is `ToolAgentClient`. Don't reintroduce "Kali" except as an
example distro.

## What this project is

An autonomous, multi-agent **penetration-testing harness** — a from-scratch
reimplementation of the ideas in [ARTEX](https://github.com/BaaRai/ARTEX) with one
deliberate difference: **no LLM API**. Reasoning is driven by the local
**Claude Code CLI** (`claude -p`), using the operator's subscription, not a
metered key. Everything is designed to run **on one tools host**.

Core loop: a **planner** decomposes a goal into **intents**; **workers** each claim
one intent and run **real tools** on the tools host; results are written back into a
**dual graph**; a **retester** re-checks findings; a **reporter** renders findings
into templated reports. Scope rules, budgets, and an untrusted-output boundary gate
every autonomous action.

## The one load-bearing idea

The harness owns a **ReAct loop**. The model is only ever asked to return a **JSON
decision**; the harness executes it. The model never touches tools, the DB, scope,
or budgets directly. This is what makes "no API" work (swap the CLI for any
command via `ARTEXNX_LLM_CMD`) and what keeps the whole thing auditable. **Preserve
this boundary.** If you add a capability, add it as (a) a JSON action the harness
interprets, and/or (b) a deterministic gate — never by letting the model act.

## File map

```
harness/
  graph.py          SQLite dual-graph store (asset graph + exploration graph). ALL state.
  scope.py          ScopeGate (include/exclude, domains+CIDR) + argv deny rules. Deterministic.
  tools.py          ToolDispatcher: scope-checks a tool call, then HTTP to the tool agent.
  agents/llm.py     ClaudeDriver: runs `claude -p` (or ARTEXNX_LLM_CMD), parses JSON out. NO API.
  agents/rules.py   RuleDriver: the DETERMINISTIC reasoner. Emits the SAME JSON decisions
                    as ClaudeDriver from playbook rules, or abstains (None). Consulted
                    BEFORE the LLM in run_worker. Also classify_llm_action() for learning.
  playbooks.py      Pack engine: load/parse/write TOML+JSON packs from the data-dir
                    playbooks/ folder, asset normalization + signatures, rule matching,
                    arg templating, command fingerprint, default-pack seeding, promotion.
  learning.py       Candidate promotion/dismiss + guardrailed auto-promotion (auto mode).
  playbooks_default/  Shipped default packs (web-recon, network-services, discovery),
                    SEEDED into the data-dir playbooks/ as editable user packs on first use.
  orchestrator.py   Engine: the loop. run_task / run_worker / run_retester. The only
                    place that mutates the graph from model decisions. frame_untrusted() here.
                    run_worker consults the RuleDriver first (assist/auto) before the LLM.
  reports.py        Mustache-ish renderer + build_context + md->html. Reporting lives here.
  report_templates/ *.md templates (technical, executive, bug-bounty). Operator-editable.
  prompts/          planner.md / worker.md / retester.md — the agent system prompts.
  config.py         config.json + env overrides. Defaults to loopback agent.
tool-agent/
  agent_server.py   stdlib HTTP server that RUNS tools on the tools host. Token auth + on-box allowlist.
  install.sh        DEPRECATED forwarder -> ../install.sh --agent (kept so old cmd works).
  install-tools.sh  installs nmap/httpx/nuclei/ffuf/sqlmap/... 
webui/app.py        Flask UI: targets CRUD + tasks + findings + reports + Settings + Help.
                    Live updates via JSON polling (/api/task|tasks|findings) patching DOM in
                    place (POLL var + poller in BASE). Runs are SERIALIZED through one worker
                    thread + a queue (enqueue_task/_run_worker_loop); RUN_STATE tracks state.
                    Tooltips in TIP dict; HELP_BODY is /help. Auth via harness/webauth.py.
webui/themes/       Theme palette CSS (dark.css, light.css, ...). Structural CSS is in app.py
                    (STRUCTURAL_CSS); themes only set :root variables. Add a .css = new theme.
harness/webauth.py  Shared WebUI credential store: salted PBKDF2 hash in web_auth.json (next to
                    the db), env-var fallback. Used by webui/app.py and scripts/reset-auth.py.
scripts/reset-auth.py  Set/update WebUI user+password (flags or interactive). No restart needed.
harness/logkit.py   Local logging: logs/artexnx.log, levels none/error/debug (LEVELS), ISO+kv
                    formatter, tail/list/download helpers, and the logrotate conf writer. Call
                    setup_logging(cfg, level) once; get_logger() elsewhere; kv(**ctx) for context.
harness/uisettings.py  Runtime settings store (webui_settings.json): log_level, log_retention_days,
                    org_name, org_logo_path/mime. Logs + Settings pages read/write it.
harness/branding.py  Logo upload storage (uploads/ next to the db) + data_uri() for embedding
                    client/org logos into reports. Used by webui + reports.
harness/report_templates/_variables.md  The report variable reference; also shown in the editor.
                    Files starting with _/. are NOT selectable templates (list_templates filters them).
                    PDF export: reports.html_to_pdf() tries weasyprint, wkhtmltopdf, then headless
                    chromium. Report HTML/PDF open in a new tab (target=_blank); PDF/MD download.
                    Logs page is static by default (no POLL); Refresh button + Live checkbox drive a
                    page-local poller that skips updates while text is selected. Force rotation:
                    logkit.force_rotate() (system logrotate or a python fallback), timestamp in the
                    conf header + uisettings.log_last_rotation. Task lists use status_badge() (colored).
scripts/run_task.py CLI: company/scope/asset/task/findings/retest/report/templates.
scripts/ensure-claude.sh  Distro-agnostic install/repair/locate of the Claude Code CLI
                    (native installer first, npm fallback, stub repair). Sourced by installers;
                    fixes the "native binary not installed" npm optional-dep stub.
install.sh          THE unified installer. Modes: --all (agent+web on one box, loopback
                    agent, two systemd services), --agent (tools host only, bind 0.0.0.0),
                    --web (harness+WebUI pointing at a remote --agent-url/--agent-token).
                    No flags -> interactive menu. --dry-run prints the plan. The old
                    install-allinone.sh + tool-agent/install.sh are deprecated forwarders.
run-all.sh          no-systemd foreground launcher.
docs/               INSTALL / USAGE / ARCHITECTURE.
```

## Data model (SQLite, see graph.py SCHEMA)

- **Asset graph (shared):** `companies → scopes → assets` (root_domain|subdomain|ip|
  service|app|endpoint), dedup `(company,kind,value)`.
- **Exploration graph (per task):** `tasks → intents → facts / findings`.
- **anchors**(node_kind,node_id,asset_id) link exploration nodes ↔ assets → coverage.
- **traffic** = captured request/response evidence. **traces** = every tool exec.
  **retests**, **llm_calls** (turn/token accounting).
- A "target/engagement" in the UI == a `company` with scope + assets.

## The JSON action protocol (what the model returns)

Planner: `dispatch_intent{summary,detail,asset_ids}`, `prove_goal{rationale}`, `done`.
Worker: `run_tool{tool,args}` (ONE per turn), `insert_assets{assets[]}`,
`record_fact{...}`, `record_finding{title,severity,poe,description,evidence}`, `done`.
Retester: `run_tool`, `record_finding_retest_result{result,note}`.
Decisions are parsed in orchestrator.py (`apply_planner`, `run_worker`, `run_retester`).
Tools and their args are defined in tools.py `TOOL_CATALOGUE` and built into argv in
`tool-agent/agent_server.py build_argv()`. **Both** must know a tool for it to work.

## Invariants — do not break

1. Model returns JSON only; harness executes. No direct model tool use.
2. Every targeted tool call passes `ScopeGate.check()` **before** leaving the harness,
   and the tool agent independently enforces a binary allowlist. Two layers; keep both.
3. Tool output shown back to the model is wrapped by `frame_untrusted()` (nonce tags).
4. Budgets (`tasks.budget_turns/tokens`) are checked before each planner round and
   worker turn. Don't add an unbounded loop.
5. The tool agent requires a bearer token on every request; the `bash` tool is
   OFF unless `ARTEXNX_ALLOW_BASH=1` and is allowlist+denylist gated even then.
6. `claude` auth is per-OS-user; the `artexnx-web` service must run as the user who
   ran `claude` login. That's why the installer runs it as the invoking user.
7. WebUI auth (webui/app.py `_check_auth`): HTTP Basic, required when
   `ARTEXNX_WEB_PASSWORD` is set OR bind != loopback. Off-loopback with no password
   == refuse to start. Don't weaken this; the UI can launch live offensive tasks.
   Credentials live in the `artexnx-web` service file (mode 600).

## How to add a new tool

1. Add it to `tools.py TOOL_CATALOGUE` (+ `TARGETED_TOOLS` if it hits a target).
2. Add an argv template in `tool-agent/agent_server.py build_argv()`.
3. Mention it in `prompts/worker.md` so the model knows it exists.
4. If it's HTTP and you want evidence, return a `traffic` dict like the `curl` branch.

## Per-target segregation + export/import/delete (0.15)

harness/storage.py owns the on-disk layout: data/targets/<cid>/ with target-level
uploads/ + export/, and PER-TASK tasks/<tid>/{scans,evidence,reports}. AutoRecon-
style: save_scan() writes one NNN_<tool>_<host>.txt per command + appends
_commands.log (+ _errors.log); write_evidence() per exchange; save_report() per task.
orchestrator._exec_tool calls save_scan + write_evidence (task-scoped). Graph.export_target
dumps a target's full subgraph; import_target re-inserts with every id remapped (nid()),
RETURNS (new_cid, idmap). delete_company cascades via FKs. Export is a NAVIGABLE
.tar.gz (storage.export_bundle: target.json + tasks/<slug>/task.json + scans/evidence/
reports + uploads + README). read_bundle parses it back (structured v2 or flat v1),
returns (data, extract_dir, task_folders); install_task_files copies per-task files to
the remapped task folders, install_uploads restores the logo. Reports tab lists saved
reports grouped by target->task (report_file route serves them, path-guarded).
Findings page groups by company→task and finding_status route sets status. Finding
lifecycle (Help #findings): open auto on creation; verified/false_positive manual;
fixed via retester (auto) or manual. Active nav tab via _active_tab()/navactive.
Report renderer collapses 3+ newlines so empty sections leave no gaps.

## Playbooks: deterministic token-reduction engine (0.17)

The whole point: handle the mechanical recon fan-out with rules instead of the
model, so tokens go to judgement. The insertion is deliberately minimal and keeps
every invariant.

- **RuleDriver is a reasoner, not a new power.** `agents/rules.py` returns the
  same `run_tool` JSON ClaudeDriver does; the harness executes it through the
  identical path (scope gate, budgets, trace/evidence, untrusted boundary). So a
  "learned" rule can only ever recombine already-catalogued tools/args — the tool
  agent still rejects any non-allowlisted binary at exec time. **Preserve this:**
  the model (and the rules) only ever emit a JSON action the harness interprets.
- **Where it runs:** `orchestrator.run_worker`. For `assist`/`auto`, before each
  model turn it asks `RuleDriver.next_action(assets, executed_fingerprints)` for
  the next unexecuted matching command and runs it with NO LLM call. Bounded by
  `pb_max_tool_execs` (per task) and `pb_max_chain_depth` (per intent) — the depth
  cap also hands the model periodic turns to interpret results. v1 is worker-level
  only; the planner/retester still use the LLM.
- **Modes** (`uisettings` global default, per-company override in
  `playbook_settings`, resolved by `uisettings.resolve_automation`): off / suggest
  (shadow: rules observe only, LLM drives) / assist / auto. `pb_enabled_packs=[]`
  means all packs (and future ones).
- **A "decision" for accounting/learning** = `(signature, tool, args_sig)`.
  `signature` = normalized asset key (e.g. `service|http`); `args_sig` =
  canonicalized arg template. Every tool decision is a `rule_observations` row:
  `source='rule'` (handled locally; `est_tokens` = projected saving via
  `avg_llm_tokens`), or `source='llm'` (model decided; `est_tokens` = real turn
  tokens; `rule_id` set when a rule WOULD have covered it = would-save). Candidates
  = uncovered `llm` rows grouped (`graph.candidate_stats`); promotion writes a rule
  to the `learned` pack and marks the rows (`mark_candidate_promoted`).
- **Packs** live in `<db dir>/playbooks/` (NOT the source tree — RULE 0, and they
  survive upgrades). Rule schema: `when` is AND-ed predicates (`asset_kind`,
  `service`, `port`, `scheme`, `value`, `has_param`); `then` is one `{tool, args}`
  with `{host}/{port}/{url}/{scheme}/{value}/{ip}` tokens. Adding a `when` field:
  extend `rule_matches` + `asset_vars`. Dedup: `playbooks.fingerprint` +
  `playbook_exec`.
- **Default-pack upgrades (TODO):** seeding records version+checksum in
  `playbooks/.seeded.json`; a real upgrade reconciliation (update untouched packs,
  leave edited ones, offer new versions) is on the roadmap — see the memory file.

## Scope exclusions & tool suitability (0.13)

`scope.py` classifies each rule (url/cidr/ip/host). Exclusions are precise:
`_rule_matches` blocks a URL exclusion at path level (same host + path prefix), so
excluding one URL does not exclude the host. `ScopeGate.tool_exclude_values(tool)`
returns only the exclusion TYPES a tool can use (`TOOL_EXCLUDE_TYPES`); the
dispatcher injects them as `args['exclude']`, and the agent's `build_argv` maps
them to `--exclude` (nmap) / `-exclude-hosts` (nuclei). URL exclusions are never
passed to host/IP tools. When adding a tool with an exclude flag, add it to both
`TOOL_EXCLUDE_TYPES` (scope) and `build_argv` (agent).

## Task health & restart (0.13)

Orphaned "running" tasks (after a crash) are reconciled to `interrupted` on
startup (`_reconcile_orphans`); a watchdog logs stalls (no progress past
`ARTEXNX_STALL_SECONDS`). Restart/continue (`restart_task`) calls
`reset_claimed_intents` (claimed→frontier) + `extend_budget` if exhausted, then
enqueues — the engine resumes from graph state, it does not restart from zero.

## Logging (for diagnosability)

`harness/logkit.py` is the logger. The engine (orchestrator.py) and WebUI log at
the key failure points with `log.error(..., logkit.kv(task=..., tool=..., error=...,
hint=...), exc_info=True)`. When adding a failure path, log it the same way —
include a `hint=` that says what to check, because these logs are meant to be
pasted to Claude to diagnose. Levels: none/error/debug, set from the Logs page and
persisted in uisettings. Rotation is system logrotate via a per-user timer running
`<prefix>/logrotate.conf`; the WebUI changes retention by rewriting that file (no
root), so don't move rotation into Python's RotatingFileHandler (it would fight
copytruncate).

## How to add a WebUI theme

Drop `webui/themes/<name>.css` defining the `:root` palette variables (see
`dark.css` for the full list). It auto-appears in the header selector. Structural
CSS lives in `app.py STRUCTURAL_CSS` and only uses `var(--…)`; keep layout there,
colour in theme files. Default via `ARTEXNX_WEB_THEME`. Docs: docs/THEMING.md.

## How to add a report template

Drop `harness/report_templates/<name>.md`. It auto-appears in the CLI
(`run_task.py templates`) and the WebUI dropdown. Syntax: `{{ var }}`,
`{{# list }}…{{/ list }}`, `{{^ empty }}…{{/ empty }}`. Context keys are built in
`reports.py build_context()` — add keys there if a template needs more data.

## Good next features (requested / natural)

- **Richer reporting**: CVSS scoring, remediation guidance per finding type,
  grouping/dedup of findings (schema has `finding_fingerprint`-style room).
- **Authenticated capture**: an ingest endpoint that bulk-inserts into `traffic`
  (ARTEX had a browser extension; a `/api/traffic/ingest` on the WebUI would mirror it).
- **Coverage view** in the WebUI (data already in `anchors` + `graph_overview()`).
- **Scheduled re-tests** of open findings.
- **Multi-model rotation**: `ARTEXNX_LLM_CMD` already allows local models; a wrapper
  could alternate reasoning commands per turn.

## Testing without a live target or real `claude`

- Stub the reasoner: `export ARTEXNX_LLM_CMD="python3 stub.py"` where stub reads the
  prompt on stdin and prints a JSON decision (branch on "PLANNER agent"/"WORKER agent").
- Stub the tool agent: point `agent_url` at a dead port — the dispatcher records tool failures
  gracefully and the loop still exercises planner→worker→write-back.
- `curl` against a local `python3 -m http.server` is a real end-to-end tool path that
  needs no external network and produces real `traffic` evidence.

## Gotchas

- `claude -p --output-format json` wraps the reply in an envelope; `llm.py` reads
  `.result`. A custom `ARTEXNX_LLM_CMD` is expected to print raw text.
- SQLite is WAL-mode and shared between the WebUI and CLI — fine for this scale.
- The WebUI runs the engine in a background thread; `RUN_STATE` is in-memory only
  (resets on restart) while the DB holds the durable task status.
- Don't exfiltrate or widen scope to "be helpful" — scope denial is correct behavior.
