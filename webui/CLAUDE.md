# webui/ — Flask UI notes

Loaded when working in `webui/`. Core rules (incl. invariant 7, WebUI auth) are in
the root `CLAUDE.md`.

## app.py structure

Flask UI: targets CRUD + tasks + findings + reports + playbooks + logs + Settings + Help.

- **Live updates** via JSON polling (`/api/task|tasks|findings`) patching the DOM in
  place (`POLL` var + poller in `BASE`).
- **Runs are SERIALIZED** through one worker thread + a queue
  (`enqueue_task` / `_run_worker_loop` → `_run_one`). `RUN_STATE` is in-memory
  and holds ONLY live `queued`/`running`; a finished run is removed from it and
  its status comes from the DB (source of truth). Clean stop/resume:
  `harness/CLAUDE.md` "Task statuses, health & restart".
- Tooltips in the `TIP` dict; `HELP_BODY` is `/help`.
- Auth via `harness/webauth.py` (`_check_auth`). `scripts/reset-auth.py` sets/updates
  the WebUI user+password (flags or interactive); no restart needed.
- Active nav tab via `_active_tab()` / `navactive`. Task lists use `status_badge()`
  (colored).
- Settings/runtime values via `harness/uisettings.py`; logo uploads via
  `harness/branding.py`.

## REST API (`api.py`) — keep 100% parity

- `/api/v1` blueprint + Swagger UI at `/api/docs` + spec at `/api/v1/openapi.json`,
  all behind the same `_check_auth` hook (invariant 7). Unsafe methods also
  refuse a cross-origin `Origin` (CSRF guard); JSON bodies must be
  `application/json`.
- State-changing logic lives ONCE in app.py `svc_*` functions (raise
  `ServiceError(msg, status)`). Form routes wrap them with flash/redirect; API
  routes wrap them with JSON. **Never put action logic directly in a route.**
- Declare every API endpoint with `@op(method, path, summary, tag, ui=[...],
  json_body=/multipart=...)`. That one call registers the route, writes its OpenAPI
  entry, and records which WebUI endpoints it covers.
- **Adding a WebUI route? Add/extend an `@op` with `ui=["<endpoint>"]`** and run
  `python3 scripts/check-api-parity.py`, which fails on any uncovered route.
- Legacy unversioned `/api/task|tasks|findings|...` stay; the page pollers use them.
- Docs: `docs/API.md`.

## Pages

- **Findings table** (0.47.0) on the Findings, task and target pages:
  `findings_table(args, fixed=, hide=, refresh_ms=)` renders the component; the
  server renders the WHOLE block (`_findings_table_inner`: toolbar, headers with
  ▾, rows, pager, filter popups) and JS (`ftLoad` in `BASE`) only collects state
  and swaps `/findings/table` in. Filtering/sorting/paging is SQL
  (`Graph.query_findings` / `finding_facets`) via `_ft_state` + `svc_list_findings`
  / `svc_finding_facets`, shared with `GET /api/v1/findings[/facets]`. Page context
  goes as `fx_task_id` / `fx_company_id`; popups sit outside the table
  (position:fixed) so the `.tscroll` wrapper can't clip them. Don't use `_pg()`
  on it. The old `finding_status` form route stays for no-JS use.
  Lifecycle (Help #findings): `open` auto on creation; `verified` / `false_positive`
  manual; `fixed` via retester (auto) or manual.
  **Finding details** (0.46.0): ONE server renderer `_finding_detail_html()` over
  `svc_get_finding()` (command / labelled best guess / none, evidence ranges via
  harness/evidence.py, intent commands, traffic, retests). Popup = `<dialog
  id="fd-modal">` in `BASE` filled from `/finding/<fid>/view`; full page
  `/finding/<fid>`; other commands lazy-load from `/trace/<id>/view`; output
  download `/trace/<id>/output`. Titles are `_finding_link()` / JS `fdLink()`
  (`a.fd-link`, click delegated in `BASE`). Status dropdown PATCHes the API and
  syncs `[data-fid-status]` elements. All tool/model text goes through `_esc` /
  `_highlight` (escape per segment, then `<mark>`).
  **Packet capture block** (0.49.0): `_capture_html()` at the end of
  `_command_html` (so the popup, full page and lazy-loaded commands all get it)
  over `svc_trace_capture()` (status message, files on disk via
  `_capture_paths`: bare names, realpath under the task's scans/). Downloads
  `/trace/<id>/capture/<pcap|keys|pcapng>` (`svc_capture_file`, send_file
  attachment); packet list `/trace/<id>/packets/view?page=` (`svc_trace_packets`
  → harness/pcaplist.py, 100 per page, server-side), loaded by JS `fdPackets`.
  API: `/traces/{id}/capture[/{kind}]`, `/traces/{id}/packets`.
- **Reports** tab lists saved reports grouped by target → task (`report_file` route
  serves them, path-guarded). Report HTML/PDF open in a new tab (`target=_blank`);
  PDF/MD download. Renderer/template details: `.claude/rules/reports.md`.
- **Bounty** tab (`/bounty*`): UI over `scripts/bounty_importers/service.py`
  (same code as the CLI). Importer forms are GENERATED from each importer's
  `add_arguments()` — never hand-write a per-importer form. Fetch/export run as
  in-memory background jobs (`BOUNTY_JOBS`, max 2 running, polled via
  `/api/bounty/job/<id>`); results are files in `BOUNTY_EXPORT_ROOT`
  (`bounty-export/`), reviewed before `svc_bounty_create_target` /
  `svc_bounty_add_scope`. Saved settings (incl. tokens) are in
  `bounty_importers.json` next to the DB, mode 600; secrets are never echoed.
- **Settings → Software updates** (`_update_card`, `svc_update_*`, routes
  `update_check|apply|cancel`, API `/api/v1/updates/*`): logic in
  `harness/updater.py`. The WebUI is unprivileged and NEVER updates itself; it
  writes `REQUEST_DIR/request.json` and the root `artexnx-update.service`
  (`scripts/artexnx-updater.py`, run via `.path` + minutely `.timer`) applies it
  with `install.sh --update`. Page loads never hit GitHub (cached check only).
  Keep that split; never run anything as root from the run-user-writable prefix.
  **Scheduled checks** (0.44.0): uisettings `update_check_schedule|time|day`,
  `_update_check_loop` thread (started from `_ensure_watchdog`) calls
  `svc_update_check(scheduled=True)` when `updater.check_due()`. CHECK ONLY —
  it must never call `write_request`. The last result is saved
  (`update_check_result`) for the header badge (`_update_available`).
- **Settings → Backup & restore** (`_backup_card`, `svc_backup_*`, routes
  `backup_create|download|upload|restore|delete`, API `/api/v1/backups*`): logic in
  `harness/backup.py`. Restore holds `_QLOCK` and is refused while `RUN_STATE` has
  queued/running tasks. Root-only system files are CLI-only (`--system`).
- **Settings → Reasoner** (`_reasoner_card`, `svc_reasoner_state` /
  `svc_set_reasoner`, route `settings_reasoner`, API `/api/v1/settings/reasoner`):
  runtime overrides of the per-role reasoner + `llm_unavailable_action` in
  uisettings; server URL/token/model stay install-time config.json keys (the
  token is never rendered or returned). Health is probed only when a role uses
  `local`. **Local model install/switch** (`_llm_model_form`, `svc_llm_models` /
  `svc_llm_model_request`, route `settings_llm_model`, API
  `/api/v1/settings/reasoner/model[s]`): writes an updater request with a
  whitelisted `llm_model` (test|bimo); the ROOT updater maps it to fixed
  installer flags (`LLM_MODEL_FLAGS` in scripts/artexnx-updater.py). Availability
  comes from `scripts/llm-pins.conf` (placeholders = not installable).
  (0.52.0) ONE select of every model + size (`_llm_options`, ids `bimo:<Q>` |
  `test`); state from the installed server's models dir (`_llm_unit` →
  WorkingDirectory): bare file = downloaded (install.sh moves it in only after
  the SHA-256 matched), `<f>.part` + `<f>.part.total` = partial / in progress,
  unit `-m` = active. `action` switch | download | delete (`llm_action` in the
  request; download/delete never restart anything, never need force, and refuse
  while another request is pending). Progress: `svc_llm_progress` (status file
  `llm_*` fields + `.part` size), polled by the card's JS from `GET
  /api/v1/settings/reasoner/model/progress`; the page reloads when it goes idle.
- **Tool-call approvals** (`svc_set_approval_settings`, `svc_decide_approval`,
  `_approvals_html`, routes `settings_approvals`, `task_approval`, `approvals_page`;
  API `/settings/approvals`, `/approvals`, `/tasks/{tid}/approvals[/{aid}]`): the
  engine (`Engine._await_approval`) writes a `tool_approvals` row and polls it.
  Tool args are MODEL-supplied: always escape them (server `_html_escape`; the
  poller swaps server-rendered `approvals_html`, and skips the swap while a note
  field has focus). Header badge = `_pending_approval_count()` in `page()`.
- **Repeat guard** (`svc_set_repeat_window`, route `settings_repeat`, form in the
  Settings → Tasks card; API `PATCH /settings/repeat-guard`): uisettings
  `repeat_window_minutes`; engine side in harness/CLAUDE.md.
- **Retests** (0.50.0): queue entries are task ids OR `"retest:<id>"`
  (`RETEST_PREFIX`, `_is_retest`, `enqueue_retest`, `_run_retest`); anything
  iterating `RUN_STATE`/`_QUEUED` for TASKS must filter (`_task_entries`).
  `_queue_items` / `/api/tasks` carry `kind` + `href` (JS `renderAllTasks` skips
  kind=retest). `svc_retest_finding` (409 while one is active; calls
  `_ensure_watchdog` FIRST), `svc_list_retests`; section `_retests_html` in the
  details (reloaded by JS `fdRetestReload` every 3 s while active, then
  `fdSyncStatus`); routes `finding_retest` (no-JS form), `finding_retests_view`;
  API `POST|GET /findings/{fid}/retests`, `PATCH /settings/retest`. Restart:
  clean stop marks retests interrupted with `RETEST_RESTART_NOTE`;
  `_reconcile_retests` re-queues those when auto-resume is on and marks
  leftovers (unclean stop) interrupted.
- **Packet capture** (`svc_capture_settings` / `svc_set_capture_settings`, route
  `settings_capture`, form in the Settings → Tasks card; API `GET|PATCH
  /settings/capture`, the GET also asks the agent's `/health`): uisettings
  `capture_pcaps` / `pcap_cap_mb`. Export (target list "captures" checkbox,
  `?include_captures=`) and backup ("include captures") leave captures out by
  default.
- **Paging** (any list that can grow): generic pager in `BASE` (`pgApply` /
  `pgInit`). Tag the `<table>`/`<ul>` with `_pg("<key>", "<noun>")` and put
  `_pg_ctl("<key>")` in the card `<h2>`; page size is saved per key in
  localStorage. Rows are hidden in place (`hidden`), so pollers just rewrite the
  rows and a MutationObserver re-pages them, keeping the page. `<th>` rows and
  single colspan placeholder rows aren't counted; add class `pg-out` to filter a
  row out (see bounty Programs). Don't hand-roll another pager.
- **Logs** page is static by default (no `POLL`); a Refresh button + Live checkbox
  drive a page-local poller that skips updates while text is selected. Force
  rotation calls `logkit.force_rotate()`.

## Responsive / mobile

The whole UI must stay usable on a phone (~390px) and tablet. It's handled
globally in `STRUCTURAL_CSS` + `BASE`, so new pages get it for free if they use the
standard building blocks (`.card`, `.row`, `.inline`, tables, `.hint`):
- Header collapses to a ☰ menu at ≤860px (`toggleNav`, `#mainnav`).
- Every `<table>` is auto-wrapped in a `.tscroll` horizontal-scroll box by
  `wrapTables()` (MutationObserver covers JS-rendered tables) — don't add your own.
- `.hint` tooltips open as a tap popover (`#tip-pop`) since touch has no hover.
- Queue reordering has ▲/▼ `.qmove` buttons on touch devices (HTML5 drag-and-drop
  doesn't fire on touch); keep `_QMOVE_HTML` and JS `QMOVE` in sync.
- Avoid fixed `width:`/`min-width:` in px wider than ~300px and `white-space:nowrap`
  on long text. Check a new page at 390px wide before calling it done.

## How to add a theme

Drop `webui/themes/<name>.css` defining the `:root` palette variables (see
`dark.css` for the full list). It auto-appears in the header selector. Structural
CSS lives in `app.py STRUCTURAL_CSS` and only uses `var(--…)`; keep layout there,
colour in theme files. Default via `ARTEXNX_WEB_THEME`. Docs: `docs/THEMING.md`.
