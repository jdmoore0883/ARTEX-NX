# webui/ — Flask UI notes

Loaded when working in `webui/`. Core rules (incl. invariant 7, WebUI auth) are in
the root `CLAUDE.md`.

## app.py structure

Flask UI: targets CRUD + tasks + findings + reports + playbooks + logs + Settings + Help.

- **Live updates** via JSON polling (`/api/task|tasks|findings`) patching the DOM in
  place (`POLL` var + poller in `BASE`).
- **Runs are SERIALIZED** through one worker thread + a queue
  (`enqueue_task` / `_run_worker_loop`); `RUN_STATE` tracks state. `RUN_STATE` is
  in-memory only (resets on restart) while the DB holds the durable task status.
- Tooltips in the `TIP` dict; `HELP_BODY` is `/help`.
- Auth via `harness/webauth.py` (`_check_auth`). `scripts/reset-auth.py` sets/updates
  the WebUI user+password (flags or interactive); no restart needed.
- Active nav tab via `_active_tab()` / `navactive`. Task lists use `status_badge()`
  (colored).
- Settings/runtime values via `harness/uisettings.py`; logo uploads via
  `harness/branding.py`.

## Pages

- **Findings** groups by company → task; `finding_status` route sets status.
  Lifecycle (Help #findings): `open` auto on creation; `verified` / `false_positive`
  manual; `fixed` via retester (auto) or manual.
- **Reports** tab lists saved reports grouped by target → task (`report_file` route
  serves them, path-guarded). Report HTML/PDF open in a new tab (`target=_blank`);
  PDF/MD download. Renderer/template details: `.claude/rules/reports.md`.
- **Logs** page is static by default (no `POLL`); a Refresh button + Live checkbox
  drive a page-local poller that skips updates while text is selected. Force
  rotation calls `logkit.force_rotate()`.

## How to add a theme

Drop `webui/themes/<name>.css` defining the `:root` palette variables (see
`dark.css` for the full list). It auto-appears in the header selector. Structural
CSS lives in `app.py STRUCTURAL_CSS` and only uses `var(--…)`; keep layout there,
colour in theme files. Default via `ARTEXNX_WEB_THEME`. Docs: `docs/THEMING.md`.
