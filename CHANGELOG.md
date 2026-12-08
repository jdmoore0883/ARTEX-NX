# Changelog

All notable changes to ARTEX-NX. The version lives in the top-level `VERSION`
file and is read at runtime by `harness/version.py`. **Bump it on every change**
(semantic versioning: MAJOR.MINOR.PATCH).

## 0.52.0 — 2026-12-07

- **One local model list in Settings → Reasoner.** The model and Bimo size
  selects are now a single list with a line for every model and size, grouped
  by model. Each line shows the download size, quality, whether it fits this
  host (and at which context) and its state: **● active**, **✓ downloaded**,
  **◐ partial NN%**, plus **★ recommended** for the size Auto would pick. A size
  that may not fit is still selectable, with a **⚠ may not fit** warning (and a
  confirmation on switch). The "running" label now names the model the server
  actually loads.
- **Download only.** A new **Download** button fetches and SHA-256-verifies a
  model without switching to it. Nothing restarts, so running tasks keep going.
  **Switch to this model** works as before (and downloads first if needed).
- **Delete.** Removes a downloaded or partial model to free disk space. The
  active model can't be deleted.
- **Progress bar.** While a model job runs, the card shows the phase
  (preparing, downloading with MB / speed / time left, verifying, restarting)
  and updates every 2 s. The page refreshes when it finishes.
- **API.** `POST /settings/reasoner/model` takes `action` (`switch` default,
  `download`, `delete`). `GET /settings/reasoner/models` adds `options`,
  `has_server` and `progress`. New `GET /settings/reasoner/model/progress`.
- **Updater.** A request may carry `llm_action` (`download` | `delete`, needs
  the test model or a Bimo size), mapped to fixed installer flags. The status
  file records `llm_model` / `llm_quant` / `llm_action`. A download or delete
  doesn't install code, so the version doesn't change.
- **install.sh.** `--llm-fetch-only` and `--llm-delete-model` (with
  `--llm-model` / `--llm-quant`) touch only that model file in the existing model
  server's directory and return before any other step. The model download now
  records its expected size (`<file>.part.total`) for the progress bar.

## 0.51.0 — 2026-12-07

- **Pick the Bimo size in Settings.** Settings → Reasoner has a **Bimo size**
  select next to the local model: Auto (the largest that fits this host, as
  before) or a fixed size (Q8_0, Q5_K_M, Q4_K_M, Q4_0). Each option shows its
  download size and whether it fits this host's RAM/VRAM (and at which
  context). The installed size shows next to the model. Q4_0 is listed but
  disabled until its download is pinned in `scripts/llm-pins.conf`, and it is
  never picked automatically. The API has the same: `GET
  /settings/reasoner/models` returns `quants`, `auto_quant` and
  `installed_quant`, and `POST /settings/reasoner/model` takes `quant`.
- **Updater.** A request may carry `llm_quant`, validated against a fixed set
  and only with `llm_model: bimo`. The root updater maps it to a fixed
  `--llm-quant` flag.
- **install.sh.** `--llm-quant` accepts Q4_0 and implies `--llm-model bimo`.
  **Fix:** on `--update`, `--llm-quant` alone used to be silently ignored.
  An explicit size now tries 32k, 16k and then 8k context. Before, Q8_0 was only
  tried at 32k. A model or size switch on an update re-sizes the context
  unless `--llm-ctx` is given. A size whose download is not pinned is refused
  up front.

## 0.50.0 — 2026-12-07

- **Retest from the WebUI.** The finding details (popup and full page) have a
  **Retest** button with an optional "what changed" note. Retests join the run
  queue next to tasks ("Retest: <finding>" on the Tasks page, reorderable), so
  they never compete with a task for the tool agent. Only one per finding at a
  time. While it runs, the section refreshes itself, then the finding's status
  updates.
- **Replay first.** A retest re-runs the finding's recorded command with the
  same arguments (scope is checked again). If the evidence appears again, the
  verdict is "Still reproducible" with no model call. Otherwise the retester
  model takes over and is shown the replay output. Replay alone never decides
  "Fixed". Commands recorded without arguments (before 0.26.1) aren't replayed.
- **Verdicts.** Fixed sets the finding to fixed. Still reproducible on a
  finding marked fixed sets it back to open, marked "regressed". Inconclusive
  changes nothing. A false_positive finding keeps that status.
- **Retest history** shows each retest's status, verdict, how it was decided
  (replay / model), notes, tokens, and the commands it ran, expandable with
  output and packet capture.
- **Fix: `run_retester()` hardening.**
  - Reasoner errors are caught: a usage/rate limit (or a down local model
    server) marks the retest interrupted; any other model error marks it failed.
    Both are logged with a hint.
  - One tool call per turn, like workers.
  - Retest commands are recorded as role "retester" (they said "worker").
  - The turn limit is a setting: Settings → Tasks, `retest_max_turns`, default 4
    (was a fixed 5).
  - A retest that ends without a verdict is recorded as inconclusive with that
    reason.
  - Retest tokens are accounted (role retester) but don't count against the
    original task's budget.
- **Restarts** treat retests like tasks. One cut off by a clean stop is
  re-queued when auto-resume is on. One cut off by a crash becomes
  "interrupted".
- **API.**
  - New: `POST /api/v1/findings/{fid}/retests` (202, 409 while one is active),
    `GET /findings/{fid}/retests` and `PATCH /settings/retest`.
  - `GET /findings/{fid}` returns the richer `retests`.
  - `GET /queue` lists retest entries (`kind`, `href`; id `retest:<id>`).
- **Other changes.**
  - Retests in exports and imports keep their status and commands.
  - The findings table's Retest column shows "queued" / "running".
  - The CLI `run_task.py retest` accepts an 8-character id prefix.
  - The retester prompt no longer has an example target for small models to copy.

## 0.49.0 — 2026-12-07

- **Packet capture in the finding details.** Under each command (the popup,
  the full finding page, and other commands opened from it) a "Packet capture"
  line shows the size, and when truncated, how much was kept of the true size.
  Downloads: **.pcap**, **TLS keys** and **.pcapng with keys** (opens decrypted
  in Wireshark). When there is no capture it says why: none recorded, capture
  was off, the agent couldn't capture (with the reason), the capture failed, or
  the file is not in this copy (export/backup without captures).
- **Show packets**: a Wireshark-style packet list (No., Time since the first
  packet, Source, Destination, Protocol, Length, Info), 100 per page with
  First/Prev/Next/Last, read on the server. Shallow on purpose: Ethernet /
  Linux cooked / raw IP, IPv4/IPv6, TCP/UDP/ICMP/ARP headers; protocol is
  guessed from well-known ports and Info shows ports, TCP flags and lengths; no
  payload decoding. A packet that can't be read shows as "malformed".
- **API**: `GET /api/v1/traces/{id}/capture` (stats, which files exist),
  `GET /traces/{id}/capture/{pcap|keys|pcapng}` (attachments) and
  `GET /traces/{id}/packets?page=&per_page=`. `GET /traces/{id}` and
  `GET /findings/{fid}` (its `command`) now include `capture`.
- Capture file names are checked: bare names inside the task's `scans/` only.

## 0.48.0 — 2026-12-07

**Tools hosts must re-run `install.sh --agent`** (new packages `passt` and
`wireshark-common`, new agent code). Until then, runs work as before and
their captures show as "unavailable".

- **Per-command packet capture.** The tool agent runs each command in its own
  unprivileged network namespace (`pasta`) and records its traffic: a pcap,
  the TLS session keys (`SSLKEYLOGFILE`) and a pcapng with the keys built in
  (`editcap --inject-secrets`). The agent stays a normal user. Whole packets are
  kept up to a cap; true totals are always counted. api-probe is captured too
  (it runs as a child process), and so is tls-cert's handshake. pasta runs with
  `--no-map-gw`: by default it maps the gateway address to the tools host's own
  loopback, so a scan of an in-scope router would have hit the tools host.
- **Tar result bundle.** When the harness asks for it (`Accept:
  application/x-tar`), `/run` answers with a tar: `result.json` first, then the
  raw capture files. There is no base64, and the agent pushes the files on the
  reply it already sends, so this keeps working once agents sit behind NAT.
  Old agents and old harnesses fall back to plain JSON. `/health` reports
  `capture` (available / reason / max_mb).
- **Storage.** Files go to the task's `scans/` as `<trace>.pcap`, `.keys`
  (mode 600) and `.dsb.pcapng`. A new `pcap_captures` table keeps one row per
  run (status, reason, bytes/packets total and kept, truncated, cap, key and
  pcapng sizes, file names) for later analysis. The rows travel in exports and
  survive import.
- **Settings.** In Settings → Tasks you can turn capture on/off (default on)
  and set MB kept per command (default 50). API: `GET|PATCH
  /api/v1/settings/capture`. The agent clamps the cap to `ARTEXNX_PCAP_MAX_MB`
  (default 200); `ARTEXNX_CAPTURE=0` turns capture off on one agent.
- **Exports and backups leave captures out by default.** Use the "captures"
  checkbox by Export on the Targets page or `?include_captures=true` on the API.
  For backups, use "include captures", the `include_captures` API flag, or
  `artexnx-backup.py create --captures`.
- **Fix: tool timeouts leaked processes.** Every command now runs in its own
  process group. On timeout the whole group is terminated, then killed, so
  sqlmap/nuclei children no longer keep hitting the target. Leftover children
  are killed after a normal exit too. A timed-out command now returns what it
  printed before the timeout, and the model is shown that partial output. A
  crash inside a tool run is returned as a failed result, not a dropped request.
  On startup the agent removes run folders that a killed agent left in /tmp
  (only its own, and only if older than the tool timeout plus an hour).
- Inside the capture namespace the tool sees uid 0: nmap defaults to SYN scans,
  and a connect scan (`-sT`) reports closed ports as filtered. The pcap shows
  the tool's side of each connection (pasta re-originates it from the host).

## 0.47.0 — 2026-12-07

- **Findings table with spreadsheet-style filters.** The Findings page, every
  task page and every target page (new findings card) show findings in one
  table: Sev, Title, Status, Target, Asset, Task, Tool, PoE, Found, Retest
  (the task page hides Task and Target; the target page hides Target). The ▾ on
  each header opens a filter: checkbox lists with counts (severity, status,
  target, task, tool, PoE, retest), "contains" text (title, asset) or a date
  range (found), plus sort up/down. Filtering, sorting and paging happen on the
  server (10/25/50/100/250/500 per page, default 25, remembered), so they cover
  every finding. Filters live in the page URL, so a view can be bookmarked. The
  table refreshes itself (every 10 s; 3 s on a task page), pausing while a
  filter or the details popup is open. Status changes save in place without a
  page reload. This replaces the old per-task grouping.
- **API.** `GET /api/v1/findings` now takes multi-value filters (`severity`,
  `status`, `company_id`, `task_id`, `tool`, `poe`, `retest`; `-` = none), text
  (`q`, `title`, `asset`), dates (`from`, `to`), `sort`/`dir` and
  `page`/`per_page`, and returns `{items, total, page, per_page, pages, sort,
  dir}` instead of a bare list. New `GET /api/v1/findings/facets` returns the
  filter values with counts.
- **Full command output.** Each command now records which `scans/` file holds
  its output. **Download output** serves that file, the full copy (up to the
  tool agent's 400 KB), and the details say so when the database copy was
  truncated at 200 KB.
- **Jump to evidence.** The finding details have a "Jump to evidence ↓" link
  that scrolls to the first highlight.
- Tests: `tests/test_findings_table.py`.

## 0.46.0 — 2026-12-07

- **Finding details popup.** Click a finding's title on the Findings page or a
  task page to open its details in a popup (ctrl/middle-click, or "Open in new
  tab", opens the full page `/finding/<id>`). It shows the severity, status, PoE,
  target, task, intent and assets; the description and evidence; the command
  that produced the finding, with its full output, the evidence highlighted and
  the output scrolled to the first match; stderr; the intent's other commands
  (output loads when expanded); the captured HTTP request/response; and retest
  history. A **Download output** button saves a command's stored output as text,
  and a status dropdown changes the finding's status in place. On phones the
  popup fills the screen.
- **Best guess for older findings.** Findings recorded before 0.45.5 have no
  recorded command. The details say so clearly and show a labelled best guess:
  the newest command of the intent, run before the finding, whose output
  contains the evidence, else the intent's last command before the finding.
- **API.** `GET /api/v1/findings/{id}` now returns the details too
  (`command`, `command_source`, `best_guess_reason`, `evidence_ranges`,
  `intent_commands`, `traffic`, `assets`, `retests`, ...; the existing fields are
  unchanged). New: `GET /api/v1/traces/{id}` (one command with output; add
  `?finding=<id>` for evidence offsets) and `GET /api/v1/traces/{id}/output`
  (download). The task and findings poll JSON gain finding ids.
- Evidence matching moved to `harness/evidence.py`, shared by the engine's
  finding links (0.45.5) and the WebUI highlights. Tests:
  `tests/test_finding_details.py`.

## 0.45.6 — 2026-12-07

- **Reports leave out false positives.** Findings marked `false_positive` were
  still in generated reports: in the finding list and its numbering, "Total
  findings" and the severity counts. `reports.build_context()` now excludes
  them from `findings`, `finding_count`, `has_findings` and the counts, so all
  templates are correct with no template changes. Fixed findings are still
  reported. False positives are available separately as `false_positives`,
  `false_positive_count` and `has_false_positives`; no shipped template shows
  them. Tests: `tests/test_report_false_positives.py`.

## 0.45.5 — 2026-12-07

- **Findings link to the command and traffic that produced them.** Before this,
  `findings.traffic_id` was never set, so reports never showed a finding's
  captured request/response (`has_traffic` was always false), and nothing
  recorded which command a finding came from. Findings and traffic rows now
  have a `trace_id` column (added automatically on startup). When the worker
  records a finding, the harness links the newest command of that intent whose
  output contains the evidence quote, else the last command that ran OK, else
  the last command. The finding gets that command's traffic, so it never picks
  up an unrelated `curl` call's request. A call skipped by the repeat guard
  links the earlier run the model was shown. Findings recorded before this
  version stay unlinked. Target export/import carries the new links. What the
  model returns is unchanged. Tests: `tests/test_finding_links.py`.

## 0.45.4 — 2026-12-07

- **WebUI: escape model and tool text (stored XSS fix).** The task page showed
  intent summaries, facts, finding titles/evidence/severity and the task
  title/goal as raw HTML. An XSS probe that a worker recorded from a target (for
  example `<img src=x onerror=alert(1)>`) ran in the operator's browser every
  time the task loaded, which showed up as an `alert` popup reading "1". Those
  fields are now escaped. So are asset kind/value on the target page, finding
  `poe`/severity on the findings page, and log file names. The live poller
  already escaped them. A new test, `tests/test_webui_escaping.py`, covers these
  pages.

## 0.45.3 — 2026-12-07

- **nmap accepts `host:port` and URL targets.** Local models often send nmap a
  target like `127.0.0.1:8000` or `http://app.acme.test/login`, which nmap
  rejects. The tool agent's `build_argv` now scans the host alone and adds
  `-p <port>` (80/443 implied by an `http`/`https` URL). If the flags already
  choose ports (`-p`, `--top-ports`, `--port-ratio`, `-F`), those win. Hosts, IPs,
  CIDRs and bare IPv6 are unchanged. The scanned host is always the one the scope
  gate checked; a test pins that, including `user@host` URLs.

## 0.45.2 — 2026-12-07

- **Worker prompt: no example values to copy.** In the first real local-model
  task, Bimo-7B copied the example's `https://api.acme.test` and `/login` as
  real targets. The scope gate blocked them, but those turns were wasted. A
  placeholder version was then copied literally too (`"<URL seen in tool
  output>"`). The Output section now lists each action type and its fields with
  no example values, plus two rules: take targets only from scope, known assets
  or tool output (with the service's real `http`/`https` scheme), and record
  only what tool output actually shows; with no output yet, just run a tool.

## 0.45.1 — 2026-12-07

Fixes from the first real task on the local Bimo-7B reasoner, where one planner
reply ran into a repetition loop until the 2048-token reply cap (about 12 minutes
on CPU). The cut-off JSON failed the whole task.

- **Length caps in the `json_schema` grammar.** Every free-text field has a
  `maxLength` (e.g. thought 400, evidence 1500 chars), and `actions`,
  `asset_ids` and `assets` have a `maxItems`. llama-server forces each string and
  list to close, so a decision always ends well inside `max_tokens`. Tool `args`
  stay free-form.
- **One re-ask on an unusable reply** (local reasoner). A malformed, cut-off or
  unknown-action reply is asked again once, with the error appended to the
  prompt. Both calls count toward the token budget. A second failure raises an
  error that shows both errors. Server errors are not retried.
- **Cut-off replies are named.** When llama-server reports
  `finish_reason = length`, the error says the reply was cut off at
  `max_tokens` (often a repetition loop) instead of "unbalanced JSON".
- **Fix: the JSON reader no longer miscounts braces inside strings** (e.g. a
  planner `detail` mentioning `/api/{id}`), for both reasoners. It now parses
  the whole reply first and never falls back to an inner object, which would
  hide a truncated reply.
- Tests: the reasoner-settings test no longer assumes nothing listens on the
  default model-server port 8798.

## 0.45.0 — 2026-12-07

The default local model, **Bimo-7B-CyberAgent**, is now pinned and downloadable,
and the local reasoner talks to it in a format it actually follows.

- **Model pinned.** `scripts/llm-pins.conf` now holds the commit-pinned
  Hugging Face URL, file names and SHA-256 of the Q4_K_M / Q5_K_M / Q8_0 GGUFs
  (sizes 4466 / 5192 / 7723 MB). `--reasoner local` no longer needs
  `--llm-model-file`. The GGUFs carry the YaRN rope-scaling metadata, so
  `ARTEXNX_LLM_EXTRA_FLAGS` stays empty.
- **`llm_format` now defaults to `json_schema`** (was `hermes`). Bimo's chat
  template ignores the OpenAI `tools` list, so in `hermes` mode the model never
  saw its actions and invented function names. `json_schema` constrains the reply
  to the decision JSON instead.
- **Fix: the `json_schema` schema is now built per role** from the role's actions
  (`decision_schema()`): one branch per action with its real fields, open `args`,
  `thought` required, at least one action. The old generic schema only declared
  `type`; llama-server treats undeclared fields as forbidden, so every action came
  back empty (e.g. `run_tool` with no `tool` or `args`).
- **`hermes` mode also reads bare `{"name", "arguments"}` JSON** (one object or a
  list), the form this model writes natively. Names outside the role's actions
  are still rejected.
- Installs that set `llm_format` explicitly in `config.json` keep their value.
- Known limit, from the model's smoke test: on very long tool output (~13k
  tokens) it can miss an item at the very start. Keep `tool_output_chars` low
  (~6000) for local models.
- Lint only: drop an unused `# noqa: DTZ001` in `tests/test_update_schedule.py`
  (that rule isn't enabled), so `ruff check` passes again.

## 0.44.1 — 2026-12-01

- Lint only: mark the intentional broad `except` in the one-time
  never-promotable-observation migration (`graph.py`, 0.42.0) with
  `# noqa: BLE001`. A failure there must never stop the DB from opening; it
  still rolls back, logs, and retries on the next start. No behavior change.

## 0.44.0 — 2026-12-01

Software updates can now be **checked for automatically** on a schedule. They
are only checked, never applied automatically.

- **Settings → Software updates → Check automatically**: Off (default, manual
  only), Every hour, Daily at HH:MM, or Weekly on a day at HH:MM (server local
  time). Manual checks count toward the schedule; a slot missed while the WebUI
  was down is checked once at the next start.
- **Update badge.** When the installed branch (any branch on a dev checkout)
  has a newer version, a **⬆ update** badge shows in the header and on the
  card, and a WARNING is logged. The result is saved, so the badge survives a
  WebUI restart, and it clears once the newer version is running.
- **API:** `GET` / `PATCH /api/v1/updates/schedule`.
- Scheduled checks run in a WebUI background thread that wakes every minute and
  never writes an update request; applying still needs an operator.

## 0.43.0 — 2026-12-01

Every list in the WebUI that can grow long is now paged the same way as the
Tasks list: a **Show N per page** picker in the card heading (5–100 or All,
remembered per section in the browser) and a Prev / numbered pages / Next bar
under the list.

- **One shared pager.** The two hand-written pagers (All tasks, Rule
  suggestions) are replaced by one generic pager in `BASE`: tag a table or list
  with `data-pg="<key>"` (server helper `_pg()`) and put `_pg_ctl("<key>")` in
  the heading. Live-updating lists keep their current page across polls. Saved
  Tasks / candidates page sizes carry over.
- **Newly paged:** Targets list; target Scope, Seed assets and Tasks; task
  Intents, Findings and Facts; Findings page (each task table); Generated
  reports; Bounty recent jobs, exports, job Programs and Exported results;
  Settings backups and update history; Log files; Approvals.
- **Bounty programs** lose the fixed-height scroll box; the filter now works
  with paging, and "select visible" is now **select matching** (every program
  matching the filter, on all pages).
- Bounty recent jobs and update history show all entries (paged) instead of
  only the last 10.
- On phones the page-size picker sits on its own line under the heading.

## 0.42.0 — 2026-12-01

Playbook candidates no longer pile up as rows that can never become a rule, and
the default automation mode is now **assist**.

- **Never-promotable LLM decisions are counted, not stored.** A decision that
  `playbooks.promotable()` rejects (not tied to a known asset, a fixed target,
  or a placeholder spliced into a larger name) is no longer written to
  `rule_observations`. Only per-target, per-day counters are kept in the new
  `rule_obs_rollup` table (decisions + tokens; no tool, args or target), so the
  Playbooks KPIs (LLM decisions, handled-locally %) and the average-LLM-turn
  estimate behind "tokens saved" stay exact. Such decisions stop appearing in
  the candidate list. Decisions an existing rule covers are still stored (they
  feed "would save").
- **One-time migration.** On first start, existing never-promotable rows are
  folded into the counters and deleted (guarded by the new `schema_marks`
  table; runs once, retries if the DB was locked, stats unchanged). The DB file
  only shrinks after a `VACUUM`; otherwise the freed space is reused.
- **Default automation mode: assist** (was suggest) — matched rules run with no
  model turn. Installs that already saved Settings keep their stored mode;
  change it under Settings → Playbooks automation.

## 0.41.0 — 2026-11-30

Plain Debian (12/13) and other non-Kali hosts are now supported end to end.

- **Installers no longer install nothing when one package is missing.** apt
  packages are checked one by one; what the distro lacks is skipped and listed.
  Before, Debian 13 (no `wkhtmltopdf`) silently got no Flask, logrotate, git or
  curl, and `install-tools.sh` installed no scanners on Debian (no `seclists`).
- **PDF export uses WeasyPrint** (`apt install weasyprint`, packaged by Debian
  12/13, Ubuntu and Kali) — the engine reports already tried first; wkhtmltopdf
  only where WeasyPrint is not packaged.
- **Pinned Kali repo for the toolchain, added only when needed.** On a non-Kali
  host the installer checks (up front, read-only: `install-tools.sh --check-kali`)
  whether any tool is neither installed nor in the host's own repos, or needs Go
  that the host can't provide. If so, an interactive install offers the Kali repo
  (default yes) and an unattended one adds it; if not, no repo is added.
  `--no-kali-repo` / `--kali-repo` override. Every Kali package is blocked except
  the tools listed in the new `tool-agent/tool-packages.conf` (`apt` / `kali` /
  `kali-fallback` / `kali-host` entries; add Kali tools there later). The signing
  key is checked by fingerprint. Kali's `seclists` needs `kali-defaults`, so it is
  installed on Kali hosts only; elsewhere the default ffuf wordlist is downloaded
  (SecLists `common.txt`, SHA-256 pinned) and the agent falls back to it
  automatically. `install-tools.sh --remove-kali-repo` and `uninstall.sh` remove
  the repo.
- **Go tools** are skipped with a clear note when Go is older than 1.21 (Debian
  12), and fall back to the Kali packages when the repo is on.
- **GPU / CUDA notice** for the local model: the plan (and the model-server setup)
  states which case applies — no NVIDIA GPU (CUDA not needed), NVIDIA GPU without
  a driver, NVIDIA GPU + driver without the CUDA toolkit, or CUDA available.
  NVIDIA cards are found via sysfs even without a driver. Unattended installs now
  build with CUDA when GPU, driver and toolkit are all present; otherwise they
  carry on without CUDA and log why to the journal (`journalctl -t artexnx-install`). `--llm-build cuda-toolkit` is refused up front when
  `nvidia-cuda-toolkit` is not installable (Debian: non-free component).
- **No sudo needed**: when sudo is absent (Debian installed with a root
  password, installer run from `su -`), user-level steps use `runuser`.
- **Flask 2.2+** (`webui/requirements.txt`): Debian 12's Flask works; tested
  with Python 3.11 + Flask/Werkzeug 2.2.2.
- docs/INSTALL.md: distro-neutral prerequisites and a Debian section.
- `tool-agent/install-tools.sh` is executable again in the repo, so the documented
  `sudo /opt/artexnx/tool-agent/install-tools.sh` works after an `--all` install.

## 0.40.0 — 2026-11-30

Found by the first live run with a local model (Qwen2.5-0.5B test model): the
worker re-ran the same `httpx` call over and over, the planner re-dispatched the
goal verbatim every round, and the model sometimes sent `flags` as an object.

- **Repeat guard** (Settings → Tasks, `PATCH /api/v1/settings/repeat-guard`):
  within ONE task, a model-proposed tool call identical to one that already ran
  successfully less than `repeat_window_minutes` ago (default 30; 0 = off) is not
  run again; the model gets that run's output with a note to try something
  different. The planner can't re-dispatch an identical intent (case and spacing
  ignored) inside the window, gets a note when one is skipped, and now sees its
  recent intents with their status. Re-scans are unaffected: older calls, a new
  task, failed runs, playbook-rule calls and retests always run.
- **Malformed tool args refused**: `flags` must be a string or a flat list of
  plain values, bash `cmd` a string. Anything else is refused before approval
  or dispatch ("INVALID ARGS: …", fed back to the model) and, independently, by
  the tool agent. Before, a dict became junk argv words like `{silent:` `True}`
  (both layers saw the same words, so scope checking was never bypassed).
- Prompts: the worker is told `flags` is one string; the planner is told not to
  repeat dispatched intents.

## 0.39.2 — 2026-11-30

- **Pins filled in** (`scripts/llm-pins.conf`): llama.cpp `b12374` (2026-11-14,
  the first build after llama.cpp v1.0.0) with the SHA-256 of its prebuilt
  Ubuntu x64 CPU and Vulkan archives (both match the release's published
  digests), and the TEST model, Qwen2.5-0.5B-Instruct Q4_K_M (Apache-2.0), at a
  commit-pinned Hugging Face URL with its SHA-256. `--llm-test-model` and the
  WebUI **Install / switch → test model** now work end to end; llama.cpp is
  installed automatically. Only the Bimo-7B GGUF is still a placeholder.
- Checked against the real archives: `llama-server` unpacks as a regular file
  that loads its libraries from its own directory (`$ORIGIN`), and every flag the
  service uses exists in this build (`--defrag-thold`, removed in v1.0, is not used).
- Tests: a shipped-pins format check; the "unpinned download is refused" checks
  now use Bimo.

## 0.39.1 — 2026-11-29

- Docs: INSTALL links the upstream Bimo-7B-CyberAgent model card and summarizes
  its limits (a small model that can invent CVEs and flags), with pointers to
  tool-call approval and a Claude planner + local workers setup.

## 0.39.0 — 2026-11-29

- **Approve each tool call** (operator's choice; Settings → Tasks and
  `PATCH /api/v1/settings/approvals`): `off` (default), `llm` (only calls the
  model proposes) or `all` (also playbook-rule calls). A gated call pauses the
  run and waits on its task page for **Approve** / **Deny** (optional note). A
  **⚑ N approvals** header badge links to the new `/approvals` page, which lists
  pending calls across tasks. A denied call, or one unanswered for
  `approval_timeout_minutes` (default 60; 0 = wait forever), is NOT run and is
  reported back to the model ("TOOL … NOT RUN: the operator denied this call:
  <note>"). Scope and other harness checks run first, so an out-of-scope call
  is refused without asking. The setting applies from the next tool call, even
  in a running task. Waiting is not flagged as a stall, and approvals left
  pending by a cut-off run are expired when the task runs again.
- New `tool_approvals` table; `ToolDispatcher.precheck()` holds every
  harness-side refusal (used by `dispatch()` and the approval gate). API:
  `GET /approvals`, `GET /tasks/{tid}/approvals`,
  `POST /tasks/{tid}/approvals/{aid}`; `GET /settings` reports the mode.
  Model-supplied tool args are escaped everywhere they are shown.
- Docs: USAGE safety controls, API.md, webui/ + harness/ CLAUDE.md. Tests:
  `tests/test_tool_approvals.py` (off / approve / deny / timeout, out-of-scope
  not asked, `llm` mode skips rule calls, stale expiry, API decide-once + 404,
  escaping, header badge, settings validation).

## 0.38.0 — 2026-11-29

- **Install or switch the local model from the WebUI** (Settings → Reasoner →
  *Local model on this host*) and the API (`GET /api/v1/settings/reasoner/models`,
  `POST /api/v1/settings/reasoner/model`). Choices: Bimo-7B, or the tiny **test**
  model for checking the whole path on small boxes. The WebUI stays
  unprivileged: it writes an update request carrying `llm_model`, and the root
  updater re-runs the installer for the installed branch with FIXED flags
  (`--reasoner local --llm-model test|bimo`). The request can only name one of
  those two values. Progress shows under Software updates. Running tasks block it
  unless "interrupt running tasks" is ticked, and a download that is not
  configured yet (`scripts/llm-pins.conf` placeholder) cannot be chosen.
- Installer: `--llm-model bimo|test` (`--llm-test-model` stays as an alias). On
  an existing install it switches the model; on an update it also sets up the
  server when one was not installed before.
- Root updater hardening: a request whose `llm_model` is not a string (e.g. a
  JSON list) is now rejected cleanly instead of crashing the updater.
- Docs: API.md, USAGE, webui/CLAUDE.md, install rules. Tests:
  `tests/test_llm_model_switch.py` (request writing + validation, root-updater
  whitelist and argv, WebUI/API refusal for unconfigured downloads, request
  written when configured).

## 0.37.0 — 2026-11-29

- **Installer: every question first, then one "Proceed?".** `install.sh` now
  runs quick read-only checks (existing install, RAM / disk / CPU / GPU), asks
  every question up front (mode, reasoner, local model, llama.cpp build, scanner
  toolchain, GitHub token), prints the full plan, asks ONE `Proceed? [Y/n]`, and
  then runs to the end with no further prompts. The scanner-toolchain question
  no longer interrupts the install. The root check now happens before any
  question. Updates and the WebUI updater never prompt.
- **Reasoner choice at install time** (`--reasoner claude|local`, or asked):
  default **Claude on hosts with 8 GB RAM or less**, the **local model above
  that**; the operator always decides. With a local reasoner the Claude CLI is
  optional (`--with-claude`, for "fall back to Claude" or a Claude planner).
- **Local model server** (`artexnx-llm.service`): llama.cpp `llama-server` under a
  dedicated, locked-down system user (`ProtectSystem=strict`, `NoNewPrivileges`,
  …), bearer token in `<dir>/api-key` (never on the command line), `--jinja`
  for tool calls. The installer picks the largest Bimo-7B quantization (Q4_K_M /
  Q5_K_M / Q8_0) and context (8k/16k/32k) that fit RAM or NVIDIA VRAM, and
  warns and asks when nothing fits. llama.cpp: an NVIDIA GPU with the CUDA
  toolkit gets an offered **CUDA source build**; an NVIDIA GPU without it
  defaults to the **prebuilt Vulkan** build (or installs the toolkit and
  builds); everything else uses the prebuilt CPU/Vulkan build. config.json gets
  `reasoner`, `llm_url`, `llm_token` and `tool_output_chars = 6000`.
- **New `--llm` mode**: a model-server-only host (listens on the network, token
  protected; the banner prints the URL/token and the harness-side command).
  `--web`/`--all` accept `--llm-url` / `--llm-token` for a model server on another
  host. Hardening of that remote link (TLS) is planned separately.
- **Pinned, verified downloads**: `scripts/llm-pins.conf` pins the llama.cpp tag,
  the asset names and SHA-256s, plus the model and test-model URLs and SHA-256s.
  Values still marked `__REPLACE_ME_` are refused with a clear message: the
  hosted Bimo GGUF and the test model are not published yet, and the llama.cpp
  pins are not filled in yet. Until then use `--llm-model-file /path/model.gguf`
  and put `llama-server` in `<dir>/bin/`. Model downloads resume
  (`curl -C -`). Re-runs skip llama.cpp and model work unless the pins or
  choices changed, and restart `artexnx-llm` only when something changed.
- New flags: `--llm`, `--reasoner`, `--llm-url`, `--llm-token`, `--llm-port`,
  `--llm-test-model`, `--llm-model-file`, `--llm-quant`, `--llm-ctx`,
  `--llm-build prebuilt|source|cuda-toolkit`, `--with-claude`.
- **Uninstall** removes `artexnx-llm` and its system user, and asks up front
  whether to delete the downloaded models (kept by default and with `--yes`;
  removed with `--purge`).
- **Backup/restore**: the reasoner and the model-server URL/token are now
  host-specific connection settings, kept from this host on restore unless
  "restore connection" is chosen (like the tool-agent link). Models are never
  in backups.
- Docs: INSTALL (questions, reasoner/local model, `--llm`), USAGE, README,
  `.claude/rules/install.md`. Tests: `tests/test_install_llm.py` (installer
  functions with stubbed systemctl/useradd against `file://` fixtures: fresh
  install, idempotent re-run, checksum refusals; dry-run plans per mode; quant
  fitting), backup tests extended.

## 0.36.0 — 2026-11-29

- **Settings → Reasoner** (WebUI) and `GET`/`PATCH /api/v1/settings/reasoner`
  (API parity): choose Claude or the local model as the default reasoner and per
  role (planner / worker / retester), and what happens when the local model is
  unavailable: **Pause the task** (default) or **Fall back to Claude** (that
  call's prompt then goes to Anthropic; logged). Blank = use config.json.
  Changes apply from the next task run. The card shows the local server URL,
  whether it is reachable (only probed when a role uses it), the call format,
  whether a token is set (never the token itself) and the tool-output cap.
- **Task page** shows which reasoner served the task's calls
  (e.g. `local:default ×12, claude:default (fallback) ×1`); `GET /api/v1/tasks/{tid}`
  returns the same as `llm_backends`.
- Docs: API.md reasoner endpoints, USAGE reasoning backend. Tests:
  `tests/test_reasoner_settings.py` (API defaults + validation, form route,
  settings page, health probe only when used, per-backend summary).

## 0.35.0 — 2026-11-29

- **Local reasoner (harness side).** New `reasoner = "local"` drives a local model
  behind llama.cpp `llama-server` (OpenAI-compatible HTTP), addressed by
  `llm_url` / `llm_token` exactly like the tool agent, so the model server can
  live on this box or another one. Claude stays the default and fully supported.
  - `harness/agents/local_llm.py` (`LocalLLMDriver`, stdlib urllib). Default
    `llm_format = "hermes"`: each role's JSON actions are declared as functions,
    and the reply's `tool_calls` (or `<tool_call>{...}</tool_call>` blocks, or a
    plain decision JSON) are translated into the SAME decision JSON as before.
    Unknown actions / malformed arguments are rejected. `json_schema` mode
    (constrained decision JSON) is the fallback option. Sampling defaults to
    temperature 0.1 / top_p 0.95.
  - **Per-role reasoner:** `reasoner_planner` / `reasoner_worker` /
    `reasoner_retester` (e.g. Claude planner + local workers). Runtime overrides
    live in `webui_settings.json` (WebUI controls arrive in a later release).
  - **Local server down/busy** raises `LLMUnavailableError`: by default the task
    PAUSES (`interrupted`, resumable), like a Claude rate limit. Setting
    `llm_unavailable_action = "fallback_claude"` instead retries that call on
    Claude and logs a warning (its prompt then goes to Anthropic). Never silent.
  - Token usage from the server is recorded, so `budget_tokens` keeps working.
    New `llm_calls.backend` column (migrated) records which backend served each
    call, including fallbacks; it survives export/import.
- **`tool_output_chars`** (config / `ARTEXNX_TOOL_OUTPUT_CHARS`, default 16000):
  how much tool stdout the model sees per turn; lower it for small-context models.
  Full output is still kept in traces, scans and evidence.
- `ARTEXNX_LLM_CMD` now replaces only the Claude CLI (the `claude` backend); it
  no longer overrides a `local` reasoner. Existing setups that only set
  `ARTEXNX_LLM_CMD` behave as before.
- `EngineConfig.from_cfg()` replaces three hand-built configs (WebUI, CLI run,
  CLI retest), so new config keys reach the engine everywhere.
- Docs: USAGE "Reasoning backend" rewritten; ARCHITECTURE, README, INSTALL,
  CLAUDE.md files updated. Tests: `tests/test_local_llm.py` (stub OpenAI server:
  translation, token/sampling, 503/unreachable, pause vs fallback, per-role
  routing, end-to-end task with backend recorded).

## 0.34.1 — 2026-11-29

- **Security: free-form `flags` can no longer widen scope.** Only `args.target`
  was scope-checked, so a bare host in nmap `flags`, or a second `-u`/`-l` for
  httpx/nuclei, reached argv unchecked. `ToolDispatcher` now runs
  `ScopeGate.check_flags()`: options that add targets, read them from a file or
  run a command (`FLAG_TARGET_OPTS`: nmap `-iL`/`-iR`, httpx/nuclei `-u`/`-l`,
  ffuf `-input-cmd`, sqlmap `-m`/`-r`, ...) are refused, and every token that
  looks like a destination (URL, IP, CIDR, dotted hostname, `--opt=value` values)
  must be in scope. The bash tool's `cmd` gets the same token check. dig's
  `@resolver` is exempt (it picks the DNS server, not a target).
- **Defence in depth:** the tool agent refuses the same target-adding options in
  `build_argv` (its own copy of the table; a test asserts both match).
- **Security: `insert_assets` is scope-checked.** Model-proposed assets with an
  out-of-scope network value are no longer added to the asset graph (where they
  could become targets of later intents); they are kept as one fact
  ("N out-of-scope asset(s) observed") and logged. Non-network values
  (e.g. `app: nginx/1.18`) are unaffected. Operator-added assets are unchanged.
- `worker.md` tells the model: one target per call, options only in `flags`.
- Tests: `tests/test_flags_scope.py`; `tests/stub_llm.py` gained
  `STUB_WORKER_ACTIONS`.

## 0.34.0 — 2026-11-29

- **New `api-probe` tool + `api-recon` playbook pack.** Discovers API
  documentation an app has left reachable and parses the endpoint list out of it.
  Reimplements (from scratch, stdlib-only) the fingerprint ideas from
  [APIKit](https://github.com/API-Security/APIKit): Swagger/OpenAPI, Spring Boot
  Actuator, GraphQL introspection, SOAP/WSDL and REST/WADL, each matched on a
  *content signature* (not just a 200). Args: `{target}` (an in-scope URL/host).
  Output lists each exposed doc, the endpoints/operations parsed from it, and any
  sensitive Actuator endpoints (`env`, `heapdump`, `jolokia`, …); the most
  significant hit's request/response is returned as `traffic` so a finding can
  bind to evidence. Framed untrusted like every tool result.
- **Scope stays enforced (invariant 2).** `api-probe` is a `TARGETED_TOOLS` entry,
  so its `target` passes the same `ScopeGate.check()` as any host. The probe only
  requests paths on that one in-scope origin, never follows redirects (a 3xx to
  another host is not fetched), and never fetches a URL named *inside* a spec
  (those often point off-host). It also does **not** auto-send requests to the
  endpoints it finds — exercising one (including unauthenticated-access checks) is
  a separate, scope-gated worker decision, so it can't silently hit a write
  endpoint. Request volume is bounded (one origin, fixed candidate-path list).
- The `api-recon` default pack fans `api-probe` out over every in-scope
  `http`/`https` service. `worker.md` gained guidance: turn a hit into `endpoint`
  assets and into findings (exposed Actuator severity-by-leak; GraphQL
  introspection), and test endpoints for missing auth only with read-only methods.
- Implemented stdlib-only in `tool-agent/agent_server.py` (like `tls-cert`), so it
  needs no new binary on the tools host. Tests: `tests/test_api_probe.py`.

## 0.33.0 — 2026-11-29

- **New `github-dork` tool + `secrets-recon` playbook pack.** Searches public
  GitHub code (`gh search code`) for leaked credentials that reference an
  in-scope domain. The tool's `target` is the domain, so it passes the same
  `ScopeGate.check()` as any host — a worker can only dork for the client's own
  identifiers, never an arbitrary org. Args: `{target, pattern?, limit?}`;
  `pattern` tokens are charset-validated and can never start with `-` (no gh-flag
  smuggling), `limit` is capped at 100. Output is framed untrusted like every
  tool result. **Discovery only:** a hit is reported as a finding with the
  repo/path/line as evidence; the harness never authenticates the found key
  against its vendor — verifying whether a key is live is left to a human.
- The `secrets-recon` default pack fans the common exposure classes (`.env`
  files, `api_key`/`password` references, AWS/GitHub/Slack token prefixes) out
  over every in-scope `root_domain`/`subdomain`, each ANDed with the domain.
  GitHub code search is rate-limited (~10 req/min); playbook caps bound the
  fan-out, and large scopes should trim the enabled rule set.
- `gh` (GitHub CLI) added to `tool-agent/install-tools.sh`; it reads
  `GH_TOKEN`/`GITHUB_TOKEN` from the agent environment.
- **Installer wiring:** `install.sh` (agent/all modes) now takes `--gh-token`
  (or `ARTEXNX_GH_TOKEN`, falling back to a `GH_TOKEN`/`GITHUB_TOKEN` in env),
  prompts for it interactively when unset, and writes/updates `GH_TOKEN` in
  `/etc/artexnx-agent.env` (fresh installs get a commented placeholder; re-runs
  upsert without clobbering the agent token or duplicating the line). The agent
  install banner reports whether `github-dork` is enabled.
- Tests: `tests/test_github_dork.py` (argv build, limit cap, flag/charset
  rejection, scope gating of the domain, pack loads & rules fire).

## 0.32.0 — 2026-11-29

- **New: whole-instance backup & restore** (Settings → Backup & restore, API
  `/api/v1/backups*`, CLI `scripts/artexnx-backup.py`). One `.tar.gz` holds the
  database (consistent online snapshot), every per-target folder, Settings, the
  WebUI login, playbook packs, bounty importer settings and exports,
  `config.json`, anything else in the data dir, custom report templates /
  themes / bounty importers and, optionally, the logs. As root, the CLI's
  `--system` also covers `/etc/artexnx-agent.env`, `/etc/artexnx-update.conf`
  and the `artexnx-*` systemd units. Backups are kept in `data/backups/`
  (mode 600), can be downloaded, uploaded and verified.
- Restore replaces all data: refused while tasks are queued/running or for a
  backup from a newer version; takes a `pre-restore` safety backup first; swaps
  the DB through the SQLite backup API; keeps this host's DB path and
  tool-agent link unless asked; rewrites absolute logo paths for a different
  install layout; brings running tasks back as `interrupted` with no
  auto-resume; never overwrites installed template/theme/importer files.
- Tests: `tests/test_backup.py` (two instances with different layouts,
  round-trip, guards, unsafe archives, upload).

## 0.31.0 — 2026-11-29

- **Fix: learned rules no longer bake in a fixed target.** A model decision
  that couldn't be tied to a known asset was recorded as signature `unknown`
  with its raw args, and promoting it created a rule aimed at that one host on
  every engagement. New `playbooks.promotable()` gate: candidates that are
  `unknown`, have no `{host}/{url}/...` placeholder, glue a placeholder into a
  larger name (`www.{url}`, `{host}.evil`) or prefix a scheme to `{url}`/`{value}`
  (`https://{url}`) are refused by Promote and skipped by auto-promote. The
  candidate list (UI + `GET /api/v1/playbooks/candidates`) now carries
  `promotable` / `blocked_reason`; the UI shows the reason, disables Promote for
  those rows (Dismiss still works) and shows promote errors.
- **Fix: placeholders spliced into URLs (`https://www.{url}`).** Asset matching
  and arg canonicalization used plain substring replacement, so asset
  `acme.test` matched inside `www.acme.test`, and a host's scheme-less `url` won
  over `{host}`. Both are now hostname-boundary aware, the most specific
  matching asset wins, `{host}` is preferred for scheme-less values, and
  `bash` `cmd` is also inspected for the target (`harness/agents/rules.py`,
  `harness/playbooks.py`).
- Tests extended in `tests/test_playbook_promote.py`.

## 0.30.1 — 2026-11-29

- **Fix: promoting a learned rule could corrupt the pack** (`could not parse
  pack (toml): Illegal character '\n'`). The TOML writer (`_toml_str` in
  `harness/playbooks.py`) only escaped `\` and `"`, so a model-chosen arg
  containing a newline/tab/control char (e.g. curl `headers` as
  `"K: V\nK: V"`) was written raw, and the next read of the pack failed. It now
  escapes all control characters, quotes non-bare dict keys, maps `None` to
  `""`, and `dump_pack_toml` re-parses its own output before anything is
  written, so a bad serialization can no longer reach disk.
- **Fix: curl `headers` given as a string or list no longer crash the tool
  agent.** `build_argv` assumed a dict; it now also accepts `"K: V"` lines or a
  list of them (`tool-agent/agent_server.py _norm_headers`).
- Tests: `tests/test_playbook_promote.py`.

## 0.30.0 — 2026-11-29

- **Fix: reasoning failures are no longer logged with a blank message.**
  `claude -p --output-format json` reports errors in its stdout envelope
  (`is_error`/`subtype`/`result`), often with an empty stderr and sometimes a
  zero exit code. The driver only read stderr, so the real reason was discarded
  (`reasoning command failed (1): `). It now parses the envelope and surfaces the
  envelope result/subtype (falling back to stderr, then stdout), and detects the
  `is_error` flag even on a zero exit (`harness/agents/llm.py`).
- **New: transient usage/rate limits are retried with exponential backoff**
  instead of instantly failing the turn. Tunable via `ARTEXNX_LLM_RETRIES`
  (default 3), `ARTEXNX_LLM_BACKOFF` (base seconds, default 5),
  `ARTEXNX_LLM_BACKOFF_CAP` (default 120), and `ARTEXNX_LLM_MIN_INTERVAL`
  (stagger between call starts, default 0).
- **New error type `LLMRateLimitError`** (subclass of `LLMError`). A persistent
  subscription usage/rate limit now **pauses** the task as `interrupted`
  (resumable) rather than marking it `failed`; workers stop the current intent
  instead of burning its remaining turns hammering the limit.
- **New tools `dig` and `tls-cert`.** `dig{target,type?,flags?}` does DNS
  lookups; `tls-cert{target,port?}` fetches and parses the server certificate
  (subject/issuer/validity/SANs) via two shell-free `openssl` invocations. Both
  are scope-gated and allowlisted — the worker previously reached for the
  disabled `bash` tool to run these by hand.

## 0.29.0 — 2026-11-29

- **Fix: finished tasks no longer come back as "interrupted" after an upgrade
  or restart.** A task that used up its budget was left in the DB as `wrapup`
  forever. The WebUI showed "completed" from in-memory state only, so after a
  restart the startup recovery saw `wrapup` and marked the task `interrupted`.
- **New final status `capped`** (badge "◼ capped"): the task stopped because
  its own turn/token budget, or the planner-round limit, ran out. `done` now
  only means the goal was proved or the planner ran out of things to test.
  Restart / continue on a capped task tops the budget up and carries on.
- **One-time repair** on startup: tasks left as `wrapup`, and `interrupted`
  tasks whose budget is spent, become `capped` (logged as "repaired task
  statuses"). Tasks that really were cut off mid-run stay `interrupted`.
- **The DB is the source of truth for task status.** `RUN_STATE` now holds only
  live `queued`/`running`. A run that crashes is marked `failed` in the DB, not
  just in memory, and a run that ends without a final status is logged and
  marked `failed`.
- **Clean shutdown + auto-resume.** On SIGTERM/SIGINT (systemd stop/restart,
  upgrades, Ctrl-C) the running task is marked `interrupted` and it and the
  queue are recorded in the DB (`tasks.resume_pending`, `resume_rank`). On the
  next start they are re-queued in the same order. New setting **Settings →
  Tasks → Resume tasks after a restart** (default **on**;
  `PATCH /api/v1/settings/tasks`; `ARTEXNX_AUTO_RESUME=0|1` overrides it).
  Tasks cut off by a crash or kill are never auto-resumed.
- New `tests/` regression suite (`python3 -m unittest discover -s tests`) with a
  stub reasoner. It needs no network or `claude` login.

## 0.28.1 — 2026-11-29

- **Python 3.11+ is now the documented and enforced minimum.** The harness
  already needed it (stdlib `tomllib` in `harness/playbooks.py`), so 3.9/3.10
  never actually worked despite `docs/INSTALL.md` saying 3.9+.
  `install.sh` (all modes, incl. updates) now checks `/usr/bin/python3` — the
  interpreter the services run — and stops with a clear message if it is
  older; `run-all.sh` checks too. Docs updated.
- **No more silent failures** in PDF export: each engine (weasyprint →
  wkhtmltopdf → chromium) that fails now logs why before falling back to the
  next one (a missing weasyprint is just a debug line). The WebUI stall
  watchdog logs a failed check instead of swallowing it, and the unhandled-error
  logger passes the exception itself to `exc_info`.
- Lint cleanup across the code base (no functional change): ruff's auto-fixes
  (unused imports and variables, import order, `Optional[X]` → `X | None`,
  stale `# noqa`, `removeprefix/removesuffix`), explicit `check=False` on
  `subprocess.run` calls that handle the exit code themselves, and an unused
  variable in `run-all.sh` (shellcheck).
- New `ruff.toml`: targets Python 3.11, enables `E402`/`BLE001` (already
  annotated in the code), and ignores rules that clash with project
  conventions (each one commented). `ruff check .` and `shellcheck` are clean.

## 0.28.0 — 2026-11-29

- **Responsive WebUI — fully usable from a phone or tablet.**
  - Header collapses into a ☰ menu on narrow screens (≤860px) and wraps
    instead of overflowing on mid-size screens. Desktop layout unchanged.
  - Every table scrolls horizontally inside its card instead of widening the
    page; table text wraps between words only, so columns stay readable.
  - Inline form rows wrap on phones; inputs use 16px text so iOS doesn't
    zoom on focus; long paths/code wrap instead of running off-screen.
  - `?` help hints open as a tap popover (touch screens have no hover).
  - Run queue: ▲/▼ buttons to reorder queued tasks on touch devices, where
    drag-and-drop doesn't work.
  - Bigger tap targets for small buttons and pagers on touch devices.

## 0.27.1 — 2026-11-28

- Docs: removed a note from `CLAUDE.md` that referred to private, out-of-tree
  material. No functional change.

## 0.27.0 — 2026-11-28

- **Update ARTEX-NX from the WebUI** (Settings → Software updates).
  - **Version check**: shows the running version and the branch it was
    installed from; **Check for updates** lists every branch of the GitHub
    repo with its `VERSION` and whether it is newer, current or older.
  - **Branch selection**: `main` and `dev` first, then any other branch
    (e.g. `alpha`, `beta`) automatically — nothing to change when a branch
    is added. Switching to an older version is allowed.
  - **Apply now or schedule** a date/time (browser time zone); a pending
    schedule can be cancelled. "Apply now" is refused while tasks are
    running/queued unless you confirm interrupting them.
  - The services restart automatically. The page shows progress, reconnects
    while the WebUI restarts, and keeps an update history.
  - REST API: `GET /updates/status`, `POST /updates/check`,
    `POST /updates/apply`, `DELETE /updates/pending`.
- **New root updater, set up by `install.sh`** (all-in-one and web modes):
  `/usr/local/sbin/artexnx-updater` plus `artexnx-update.service` / `.path` /
  `.timer` and `/etc/artexnx-update.conf`. The unprivileged WebUI only writes a
  request file. The updater validates it, downloads the chosen branch, and runs
  that tree's `install.sh --update`. It never runs code from the install
  folder. Installer output goes to the root-only
  `/var/log/artexnx-update.log`. `uninstall.sh` removes all of it.
  Existing installs get the updater the next time the installer runs.
- `install.sh` records the installed branch (`--ref`, or the checkout's git
  branch).

## 0.26.2 — 2026-11-28

- **Fix `bounty-targets-data` importer failing with HTTP 404.** The upstream
  dataset no longer publishes `hackenproof_data.json` or `federacy_data.json`,
  and one missing file aborted the whole **Fetch programs** job.
  - Default platforms are now the four the dataset still publishes
    (HackerOne, Bugcrowd, Intigriti, YesWeHack).
  - `hackenproof` / `federacy` are still accepted by `--platform` (useful with
    an old `--source` copy).
  - A platform file that returns 404 is skipped with a warning instead of
    failing the job; other HTTP errors still fail.

## 0.26.1 — 2026-11-28

- **Log the requested tool args on every tool call**, so a failed or refused
  call can be traced back to what was actually attempted. Before, only the
  built `argv` was recorded, and a call the tool agent refuses before building
  one (e.g. `bash` while `ARTEXNX_ALLOW_BASH=0`) left no record of its command.
  - `tool failed` / `tool blocked` / `tool dispatch` log lines now carry
    `args=` (JSON, capped at 2000 chars). `tool failed` also adds `intent=`,
    `argv=` and a `hint=`.
  - New `traces.args` column (added automatically to existing DBs; carried in
    export bundles; older bundles import with `{}`).
  - Per-task scan files get an `# args :` header line. When nothing was
    executed, the file and `_commands.log` show `<tool> <args>  [not executed]`
    instead of a bare tool name.
  - The tool agent prints the full args (was cut at 200 chars) and adds a
    `refused/failed` journal line with the reason when a call doesn't run.

## 0.26.0 — 2026-11-28

- **Bounty tab in the WebUI** for the bug-bounty scope importers. It lists
  every importer (built-in and drop-in custom modules, with load errors shown),
  has per-importer settings (enable/disable, credentials, mapping defaults),
  and runs **Fetch programs** → pick → **Export selected** as background jobs.
  You then review each `.scope.txt` and **create a target** or **add the scope
  to an existing target**. The export list also shows files written by the CLI.
- Modular like report templates: each importer's settings form is generated
  from its own `add_arguments()`, so a custom importer dropped into
  `scripts/bounty_importers/custom/` gets a working UI with no extra code.
  Optional `Importer.secret_args` / `upload_args` override the field
  guesses.
- Saved importer settings go to `bounty_importers.json` next to the database
  (mode 600; `$ARTEXNX_BOUNTY_CONFIG`). Secrets are never echoed back by the
  page or the API; a blank secret keeps the saved one, and env vars still work
  as a fallback. Export folder: `bounty-export/` (`$ARTEXNX_BOUNTY_EXPORT`).
- REST API parity: 13 new `/api/v1/bounty/...` operations (importers, config,
  list/export jobs, export files, create target, add scope, delete). Upload
  importers take multipart `payload` + `files`. See `docs/API.md`.
- Refactor: new `bounty_importers/service.py` holds the run logic shared by
  the CLI and the WebUI (filtering, export, common options). CLI output is
  unchanged. `discover()` can also return load warnings, and `Importer.warn()`
  can be captured per thread.

## 0.25.0 — 2026-11-28

- **REST API with full WebUI feature parity** at `/api/v1` (70 operations):
  targets (create/import/export/rename/delete, client name, logo), scope (add,
  bulk import, delete), seed assets and asset exclusion, contacts and contact
  methods, per-target and global automation, tasks (create/run/restart, full
  state with intents/facts/findings), run-queue view and reorder, findings
  (filter, status), report generation and saved-report downloads, report
  templates, playbook packs (CRUD/import/export), KPIs and candidate
  promote/dismiss, org branding, credentials, and logs (tail, level,
  retention, rotation, download). Docs: `docs/API.md`.
- **Swagger UI explorer** at `/api/docs` (new **API** link in the header) and
  an OpenAPI 3 spec at `/api/v1/openapi.json`. Both require the same HTTP Basic
  login as the WebUI. The Swagger assets come from a pinned jsDelivr build;
  override with `ARTEXNX_SWAGGER_UI_CDN` for offline hosts.
- API hardening: state-changing requests with a cross-origin `Origin` are
  refused (403), JSON bodies must be `application/json` (415), and errors and
  401s on `/api/*` are JSON. Child resources are checked against their parent
  target (e.g. you can't delete another target's scope rule through its URL).
- Refactor: every WebUI action's logic moved into shared `svc_*` functions in
  `webui/app.py`, used by both the form routes and the API so they can't drift.
  Small behaviour fixes from this: **Run** on a nonexistent task id now reports
  "No such task" instead of queueing it; renaming a target to an empty name is
  rejected; changing credentials is logged.
- `scripts/check-api-parity.py`: fails if any WebUI route has no API equivalent.

## 0.24.1 — 2026-11-28

- Use the canonical lowercase GitHub owner `jdmoore0883` in the installer's
  default repo, its help text, and the README / INSTALL.md one-liners. The old
  mixed-case URLs still redirect, so nothing broke; this just stops relying on
  the redirect.

## 0.24.0 — 2026-11-28

- **Install and update with `curl | bash`.** `install.sh` now works when piped:
  `curl -fsSL https://raw.githubusercontent.com/JDMoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --all`.
  With no local source tree, it downloads the source tarball from GitHub
  (`--ref` branch/tag, default `main`; `--repo`; `--source DIR` / `--fetch` to
  force local or download). The script is now all function definitions plus a
  final `main` call, so a pipe can never execute a partial script, and child
  processes get an empty stdin so they can't swallow the rest of it.
- **Re-running updates in place.** An existing install is detected from its
  systemd units (mode, prefix, run user). Code is replaced and the services are
  **restarted** (previously `enable --now` left the old code running).
  `config.json` is merged instead of overwritten. The agent token, WebUI
  bind/port/login/theme and run user are kept unless a flag overrides them, so
  an update no longer regenerates the password or resets the bind. New
  `--update` flag; installs leave `install.sh` in the prefix
  (`sudo /opt/artexnx/install.sh --update` always fetches fresh code). Updates
  don't re-run the scanner toolchain unless `--tools` is given.
- Agent-only installs now also keep `install-tools.sh` in their prefix.
- Docs: one-liner install/update in README and INSTALL.md (new "Updating" section).

## 0.23.0 — 2026-11-28

- **Modular bug-bounty scope importers** (`scripts/import-bounty.py` +
  `scripts/bounty_importers/`, stdlib only). One sub-command per platform:
  `hackerone` (official API), `intigriti` (official Researcher API),
  `yeswehack` (public anonymously, token for private), `bugcrowd`
  (experimental, unofficial pages), `bounty-targets-data` (public scopes of six
  platforms, no credentials, offline `--source` supported) and `file`
  (CSV, Burp Suite scope config JSON, or plain-text list; `--name` merges files).
  Shared options: `--out`, `--handle`, `--only-open`, `--list`,
  `--guess-untyped`, `--bare-hosts`.
- **Custom importers**: any `Importer` subclass in
  `scripts/bounty_importers/custom/` (git-ignored except README/template),
  `$ARTEXNX_BOUNTY_IMPORTERS` or `--importers-dir` is auto-discovered as a new
  sub-command. Template `custom/_example.py`; guide in `docs/BOUNTY-IMPORT.md`.
- **Safer scope mapping (all importers)**: an exact in-scope host is now written
  as `https://host` because a bare host rule also matches every subdomain (the
  0.22.0 HackerOne importer widened scope this way). Untyped/"other" in-scope
  items are skipped unless `--guess-untyped`. Everything not imported is
  listed with a reason in the `.scope.txt`.
- `scripts/import-hackerone.py` is now a compatibility wrapper for
  `import-bounty.py hackerone`. Output files are now named
  `<importer>-<handle>.*` (were `<handle>.*`).
- `bounty-export/` is git-ignored.

## 0.22.0 — 2026-11-28

- **HackerOne scope importer** (`scripts/import-hackerone.py`, stdlib only). Uses
  the official HackerOne Hacker API (HTTP Basic with an API token via
  `H1_API_USERNAME` / `H1_API_TOKEN`, or `--user` / `--token`) to read your
  programs and their structured scopes, and writes per program a
  `<handle>.target.json` (import via Targets -> Import) and a `<handle>.scope.txt`
  (Scope -> Import a list), plus an `INDEX.md`. Out-of-scope assets become
  exclude rules; non-network assets are listed as comments only. Options:
  `--handle` (repeatable), `--only-open`, `--list`, `--out`. Handles pagination
  and HTTP 429 rate limiting.
- The default output folder `hackerone-export/` is git-ignored (it holds real
  engagement data — RULE 0).

## 0.21.1 — 2026-11-28

- **Split Claude handoff notes by area to cut per-session context.** The root
  `CLAUDE.md` now holds only what applies everywhere (RULE 0, versioning,
  invariants, JSON protocol, a "where the detail lives" index). Area detail moved
  to `harness/CLAUDE.md`, `tool-agent/CLAUDE.md`, `webui/CLAUDE.md` (loaded only
  when working in that folder) and path-scoped `.claude/rules/` files (playbooks,
  reports, storage/export, logging, installers). No code changes.

## 0.21.0 — 2026-11-28

- **Playbooks rule suggestions: in-place actions, pagination, and bulk select.**
  Promote/dismiss now happen over AJAX — no page reload and no jump back to the
  top; the candidates list just updates in place. Added a **Show N per page**
  selector (5–100 / All, remembered) with Prev / numbered / Next pagination, a
  checkbox per suggestion plus a select-all, and **Promote selected** /
  **Dismiss selected** mass-action buttons (selection persists across pages). New
  endpoints: `GET /api/playbooks/candidates` and
  `POST /api/playbooks/candidates/action` (single or bulk). The old form POST
  routes remain for compatibility.

## 0.20.0 — 2026-11-28

- **Tasks table: explicit ordering + pagination.** The All-tasks list is ordered
  running → queued (in run order) → finished, with finished tasks newest-first
  (most recently completed at the top, down to the oldest). Added a **Show N per
  page** selector (5 / 10 / 15 / 20 / 25 / 50 / 100 / All; remembered per browser)
  and page navigation (Prev / numbered pages / Next, with a "N tasks · page X of
  Y" readout). Paging is client-side over the live-polled data, so it stays in
  sync without extra round-trips.

## 0.19.0 — 2026-11-28

- **Tasks page: a drag-and-drop run queue.** A new **Run queue** card shows the
  running task (pinned on top) and the queued tasks in run order; drag a queued
  task to move it earlier or later. The worker now takes the next task from the
  head of the (reorderable) queue, so the new order takes effect immediately.
  Reordering is saved via `POST /api/queue/reorder`. The **All tasks** table is
  also ordered by the queue (running → queued by position → the rest, newest
  first).
- **Completed tasks show their finish time.** On a finished task (done / failed /
  stopped / interrupted), the detail page now shows e.g. "Completed 2026-11-28
  15:51" instead of a live "last activity … ago"; running/queued tasks still show
  live activity.

## 0.18.3 — 2026-11-28

- **Bulk scope import.** The Scope card on a target now takes a file upload to add
  many scope rules at once. One entry per line (or comma/space separated);
  domains, `*.wildcards`, CIDRs, IPs or URLs. Blank lines and `#` comments are
  ignored, a default include/exclude kind is chosen per import, and a line or token
  may start with `+`/`include` or `-`/`exclude` to override it. Duplicates are
  skipped and the result is reported (added / duplicates / capped at 5000).

## 0.18.2 — 2026-11-28

- **Tasks auto-start on creation.** Creating a task (from a target or the Tasks
  tab) now starts it immediately when no other task is running, or queues it when
  one is — no separate "Run" click needed. Runs stay serialized through the single
  worker, so the queue still guarantees one engagement runs at a time. The flash
  message says whether it started or was queued (with its position). The manual Run
  / Restart-continue controls are unchanged.

## 0.18.1 — 2026-11-28

- **Simpler target deletion.** Deleting a target/engagement now uses a plain
  browser "Are you sure?" confirmation instead of making you type the target name.
  The server-side name-match check was removed accordingly (the confirm dialog is
  the guard). Deletion still removes the target and all its data.

## 0.18.0 — 2026-11-28

- **Unified installer.** The three installers are merged into one top-level
  `install.sh` with modes:
  - `--all` — all-in-one on a single host (tool agent on loopback + harness/WebUI;
    both systemd services). Replaces `install-allinone.sh`.
  - `--agent` — tool-execution agent only (binds `0.0.0.0`), for a separate tools
    host. Replaces `tool-agent/install.sh`; offers the scanner toolchain inline.
  - `--web` — harness + WebUI only, pointing at a remote agent via `--agent-url` /
    `--agent-token`. Installs the `artexnx-web` service.
  - **No flags → interactive menu.** Also `--dry-run` (print the plan, change
    nothing), `--yes` (non-interactive), and flags for prefix/bind/port/user/
    password/agent-port (the matching `ARTEXNX_*` env vars still work too).
  - `install-allinone.sh` and `tool-agent/install.sh` are now thin **deprecated
    forwarders** to the unified script (old commands keep working; safe to delete).
  - Docs updated (README, docs/INSTALL.md, systemd/README.md). New installs also
    pre-create the `playbooks/` data folder.

## 0.17.0 — 2026-11-28

- **Playbooks: a deterministic token-reduction engine.** Rules handle the
  mechanical recon fan-out (service discovered → run the usual tools) with **no
  model turn**, so Claude tokens go to judgement, not routine scanning. Inspired
  by AutoRecon's service→plugin chaining, but expressed as an alternative
  *reasoner*: a new **RuleDriver** (`harness/agents/rules.py`) emits the same JSON
  decisions the harness already executes and is consulted **before** the LLM in
  the worker loop; the model is the fallback for whatever no rule covers. Every
  invariant is preserved — rules pass the same scope gate, budgets, evidence
  capture and untrusted-output boundary; the model never gains standing tool
  authority.
  - **Packs** (`harness/playbooks.py`): shareable rule files (TOML preferred,
    JSON accepted) in a `playbooks/` folder next to the database. A rule is
    `when = { … }` (AND-ed predicates over a normalized asset) → `then = { tool,
    args }` with `{host}/{port}/{url}/…` templating. No read-only packs: the
    shipped defaults (`web-recon`, `network-services`, `discovery`) are **seeded
    as ordinary, editable packs**, with a `.seeded.json` version+checksum manifest
    for a future upgrade process. Export/import/clone/create/delete from the UI.
  - **Automation modes**, per engagement (global default inherited unless
    overridden): `off` (pure LLM) · `suggest` (shadow — rules only observe and
    propose, nothing changes) · `assist` (rules run deterministically, LLM fills
    gaps — where tokens actually drop) · `auto` (assist + guardrailed
    self-promotion). Bounded by a per-task exec budget and a per-intent chain
    depth (which also hands the model periodic turns to interpret results).
  - **Learning.** Every tool decision is recorded as an anonymous
    `(signature → action)` observation. Recurring **uncovered** model decisions
    become **candidates** you can **promote** to a rule (written to the editable
    `learned` pack) or **dismiss** — the same propose-then-confirm shape as the
    finding lifecycle. In `auto` mode a candidate self-promotes only within your
    thresholds (min times seen N, min distinct targets M, max scope-blocks, and an
    allowlisted-tools filter), all editable globally and per engagement.
  - **Command dedup** (`playbook_exec` fingerprints) so chains and
    restart/continue never re-run an identical command.
  - **Playbooks WebUI page**: a token-saved KPI header, global automation
    defaults, a pack editor (clone of the report-template editor), import/export,
    and a candidates table with per-candidate token-saving stats. Per-target
    **Automation / Playbooks** block on the target page. Help gains a Playbooks
    section; tooltips cover every mode and threshold.
  - New tables: `playbook_settings`, `rule_observations`, `playbook_exec`
    (per-target overrides travel with target export/import).

## 0.16.2 — 2026-11-28

- **Anonymous-information convention documented.** CLAUDE.md (RULE 0), README, and
  the report-template variable reference now state clearly that only anonymous /
  placeholder data may be used anywhere in the project — code, docs, examples,
  tests, UI placeholders, templates. Real engagement details live only in the
  runtime database, never in the source tree. (No functional code change; the
  source tree was verified to contain no real/personal identifiers.)

## 0.16.1 — 2026-11-28

- **Uninstaller** (`uninstall.sh`, shipped to the install prefix). Default mode
  removes the application, systemd services, logrotate timer/config and the agent
  env **but keeps customer data** (the database + every target's
  scans/evidence/reports, located via `config.json`'s `db_path`). `--purge`
  removes 100% of ARTEX-NX including all data (confirms by typing `PURGE`).
  `--yes` skips prompts; `--prefix` overrides the install location.

## 0.16.0 — 2026-11-27

- **AutoRecon-style per-task scan storage.** Every command the engine runs is
  saved as its own file under `targets/<id>/tasks/<task>/scans/`
  (`NNN_<tool>_<host>.txt`), with a `_commands.log` listing every command run and
  an `_errors.log` for failures. Captured HTTP exchanges go to the task's
  `evidence/` folder. (Not surfaced in the WebUI — they live on disk and travel
  with exports.)
- **Reports saved per task.** A generated report is written into its task's
  `reports/` folder, and the **Reports** tab now lists all previously generated
  reports grouped by target → task, each openable/downloadable.
- **Navigable export archive.** Exports are now a folder/file `.tar.gz` you can
  browse — a top folder per target with `target.json`, one folder per task
  (`task.json` + `scans/` + `evidence/` + `reports/`), `uploads/`, and a
  `README.txt` — instead of one large JSON. Import reads the structure back,
  remaps IDs, and restores every scan/evidence/report file into the new task
  folders. Old flat bundles still import.

## 0.15.0 — 2026-11-27

- **Per-target data segregation.** Each target now has its own folder under
  `data/targets/<id>/` holding its **scans/scan logs**, **evidence** (captured
  request/response files), **reports**, logo, and exports. Relational data stays
  isolated by target in the store.
- **Export / import / delete** on the Targets page: **export** downloads a complete
  plaintext bundle (`data.json` + the target's files as a `.tar.gz`); **import**
  recreates it as a new, separate target with all IDs remapped (the original is
  untouched); **delete** removes a target and all of its data (type-the-name
  confirmation), cascading the database and deleting the folder.
- **Findings grouped by target → task**, with a per-finding **status** dropdown
  (open / verified / fixed / false_positive).
- **Help** now documents the finding lifecycle (open → verified → fixed / false
  positive), clearly marking which steps are automatic and which need your input.
- **Active nav tab** is highlighted so the current page is obvious.
- **Cleaner report output** — empty template sections no longer leave blank-line
  gaps (the renderer collapses them).

## 0.14.0 — 2026-11-27

- **Sticky header** — the top nav now stays pinned while scrolling.
- **Log viewer is static by default** so you can select text without it jumping.
  Added a **Refresh** button and a **Live (auto-refresh)** checkbox for the old
  auto-updating behavior; even in live mode it won't clobber an active selection.
- **Force log rotation** button on the Logs page. The rotation timestamp is shown
  next to the control (Last forced rotation) and written into the logrotate config
  file header. Works via system logrotate, with a Python fallback if it's absent.
- **PDF reports** — a new PDF download option (renders via wkhtmltopdf, weasyprint,
  or headless Chromium; the installer now installs wkhtmltopdf).
- **Reports open in a new tab** (both the Reports tab and a task's Report card).
- **Task status indicators** — the Tasks and target pages now show colored status
  badges (✓ completed, ✕ error, ● running, ● queued, ⚠ interrupted, …), live-updating.
- Settings: the suggested organization name is now a generic placeholder.

## 0.13.1 — 2026-11-27

- **Fix: task crash on `FOREIGN KEY constraint failed`.** The planner is shown
  assets and echoes back their ids as `asset_ids`; it was being shown truncated
  8-char ids, so anchoring an intent to the (nonexistent) short id failed the
  `anchors` foreign key and crashed the whole run. Now:
  - `graph.anchor()` resolves a reference to a real asset (full id, short id
    prefix, or value) and **skips** anything it can't resolve instead of raising;
  - the planner/worker are shown **full** asset ids;
  - planner and worker action loops catch and log a single bad action instead of
    aborting the task, so one malformed LLM action can't end an engagement.
  A task that hit this can be resumed with **Restart / continue**.

## 0.13.0 — 2026-11-27

- **Precise URL exclusions.** Excluding an asset now stores its exact value: a URL
  (e.g. `https://admin.acme.test/login`) blocks only that URL and its sub-paths,
  not the whole host. The scope table shows each rule's precision (url/host/ip/cidr).
- **Tool-suitable exclusions.** The harness only hands a tool the exclusion types
  it can use — a URL exclusion is never passed to a host/IP scanner. `nmap`
  (`--exclude`) and `nuclei` (`-exclude-hosts`) receive host/IP exclusions; the
  scope gate still blocks everything else.
- **Client details per target:** client name + uploadable client logo, and
  **contacts** (add/edit/remove) each with a name, role, and multiple **contact
  methods** (one preferred, add/edit/remove).
- **Your organization in Settings:** operator org name + logo upload, used as the
  report's "prepared by" branding.
- **Report variables** for all of the above (`client_name`, `client_logo`,
  `contacts`, `primary_contact`, `org_name`, `org_logo`, …) wired into the three
  templates; `_variables.md` documents them all.
- **Report template editor** (a sub-tab of Reports): list, create, clone, edit and
  delete templates in the browser, with the full variable reference on the page.
- **Task healthchecks + restart/continue.** Heartbeat + a watchdog flag stalled
  runs (no progress past `ARTEXNX_STALL_SECONDS`, default 300s) in the log and UI;
  orphaned "running" tasks (after a crash/restart) are recovered to `interrupted`
  on startup. **Restart / continue** re-queues in-flight intents and resumes from
  the current graph state (topping up the budget if it was exhausted).

## 0.12.0 — 2026-11-27

- **Exclude-from-assets:** each seed asset now has an **exclude** button that adds
  its host to the scope exclusions in one click.
- **Create tasks from the Tasks tab:** a New-task form (with a target picker) lives
  on the Tasks page, not only on a target.
- **Reports tab:** a dedicated **Reports** page to generate a report for any task
  (pick task + template + format).
- **Template variable reference:** `harness/report_templates/_variables.md`
  documents every variable a report template can use and what it maps to.
  Files beginning with `_`/`.` in that folder are now excluded from the template
  picker, so the reference isn't offered as a report option.

## 0.11.0 — 2026-11-27

- **Local logging + a Logs page.** New `harness/logkit.py` writes a structured
  local log (`logs/artexnx.log`) with ISO timestamps, levels, and grep-friendly
  `key=value` context plus a `hint=` on errors and full tracebacks — tuned so a
  problem and its fix are easy to read off the log. Errors are logged at the key
  failure points (tool-agent unreachable, planner/worker reasoning failure, tool
  failure, scope block, task crash, unhandled WebUI error).
- **Log levels in the WebUI:** none / error / debug, switchable live from the new
  **Logs** page (persisted in `webui_settings.json` via `harness/uisettings.py`).
- **Review & download logs** in the WebUI: live-tailing viewer + per-file download
  (rotated `.gz` files are decompressed on download).
- **logrotate** daily + compress, default **14 days**, **retention settable in the
  WebUI**. The installer now installs `logrotate`, writes
  `<prefix>/logrotate.conf`, and adds a per-user `artexnx-logrotate.timer` so the
  WebUI can change retention without root (it rewrites the conf the timer runs).

## 0.10.0 — 2026-11-27

- **Live updates.** Task, task-list, findings, and target pages now update in
  place via lightweight JSON polling (`/api/task/<id>`, `/api/tasks`,
  `/api/findings`) — no full page reloads, no manual refresh. A "● live"
  indicator shows it's active. (Polling keeps the zero-extra-deps footprint;
  WebSockets weren't needed.)
- **Task queue.** Tasks can be created and started at any time; concurrent run
  requests are **serialized** through one background worker thread so they don't
  contend for the tool agent. Status shows `queued` with a position, then
  `running`.
- **Auth management UI.** New **Settings** page to change the WebUI username and
  password at runtime (no restart).
- **Credentials store + reset script.** Credentials now live in a salted-PBKDF2
  hash file (`web_auth.json`, mode 600) read on each request, with env vars as
  fallback. New `scripts/reset-auth.py` sets/updates them: one-liner with
  `--user/--password`, interactive (hidden input + confirm) when flags are
  omitted, plus `--show`. `harness/webauth.py` is the shared store.
- **Tooltips + Help.** `?` hints across the UI (Turns, budgets, scope, intents,
  findings, etc.) with a full **/help** glossary page.

## 0.9.0 — 2026-11-27

- **De-Kali'd the project.** Generalized naming so ARTEX-NX reads as running on
  "the tools host" (any Linux box with the scanners), not specifically Kali:
  - renamed `kali-agent/` → `tool-agent/`
  - renamed `install-kali-allinone.sh` → `install-allinone.sh`
  - config keys `kali_url` / `kali_token` → `agent_url` / `agent_token`
    (**legacy keys and `ARTEXNX_KALI_*` env vars still accepted** for compat)
  - renamed `KaliClient` → `ToolAgentClient`; updated prose, banners, logs
    (`[kali-agent]` → `[tool-agent]`), and the WebUI header label
- **Versioning added.** `VERSION` file + `harness/version.py`; the WebUI header,
  the CLI (`--version` / `version`), and the tool agent `/health` now report it.
- Installer now prints the ARTEX-NX version at the start.

## 0.8.0 — 2026-11-27

- Robust, distro-agnostic Claude Code CLI install (`scripts/ensure-claude.sh`):
  official native installer first, npm fallback, broken-stub repair, verification,
  and wiring the resolved binary path into the `artexnx-web` service. Hardened
  detection to reject a broken "native binary not installed" stub even when it
  exits 0, and to purge a shadowing npm global before installing.

## 0.7.0 — 2026-11-27

- WebUI theming: dark/light toggle + selector, drop-in custom themes
  (`webui/themes/`), documented in `docs/THEMING.md`.

## 0.6.0 — 2026-11-27

- WebUI HTTP Basic Auth (`ARTEXNX_WEB_USER` / `ARTEXNX_WEB_PASSWORD`); refuses to
  start when bound off-loopback with no password. Documented IP binding.
- Reference systemd unit templates in `systemd/`.

## 0.5.0 — 2026-11-27

- Reporting feature: `harness/reports.py` + editable templates
  (`technical`, `executive`, `bug-bounty`), Markdown + HTML output, CLI + WebUI.

## 0.4.0 — 2026-11-27

- All-in-one single-host deployment with two systemd services; `CLAUDE.md`
  handoff notes.

## 0.1.0 — 2026-11-27

- Initial build: no-API harness (planner/worker/retester driven by the local
  Claude Code CLI), dual-graph SQLite store, tool agent + installers, scope /
  budget / untrusted-output gates, stripped-down WebUI.
