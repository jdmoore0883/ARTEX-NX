# ARTEX-NX — Usage

## Importing bug-bounty programs

The **Bounty** tab in the WebUI (or `scripts/import-bounty.py` on the command
line) pulls program scopes from HackerOne, Intigriti, YesWeHack, Bugcrowd, the
public bounty-targets-data dataset, or a local CSV / Burp config / text list.
You review each mapped scope, then create a target from it or add it to an
existing one. Each platform is a plug-in importer; custom importers can be
added. See [BOUNTY-IMPORT.md](BOUNTY-IMPORT.md).

## Data segregation, export, import, delete

Every target/engagement is **segregated** on disk, organized **per task** (like
AutoRecon's results tree):

```
data/targets/<target-id>/
  uploads/                 client logo
  export/                  export bundles
  tasks/<task-id>/
    scans/
      _commands.log        every command the engine ran for this task
      _errors.log          failed commands (if any)
      NNN_<tool>_<host>.txt  the raw output of each command
    evidence/<id>.txt      captured request/response exchanges
    reports/               reports generated for this task
```

On the **Targets** page you can:

- **Export** — download a **navigable** `.tar.gz`: a folder per target with
  `target.json`, one folder per task (`task.json` + `scans/` + `evidence/` +
  `reports/`), `uploads/`, and a `README.txt`. Easy to browse; good for
  backup/handover.
- **Import** — upload a bundle; it's recreated as a **new, separate** target with
  all IDs remapped, and every scan/evidence/report file restored into the new
  task folders (your existing targets are never touched).
- **Delete** — permanently remove a target and all of its data (confirm by typing
  the target name). Cascades the database and deletes the folder.

Generated reports are also listed on the **Reports** tab, grouped by target and
task, so you can re-open any report you've made.

## Concepts (same as ARTEX)

- **Target / engagement** = a *company* with **scope** rules and seed **assets**.
- **Scope** = `include` / `exclude` rules. A target is testable only if it matches
  an include and no exclude. **No include rules = nothing is explored.** Rules are
  classified automatically:
  - `acme.test` / `*.acme.test` → **host** (matches the host and subdomains)
  - `10.0.0.0/24` → **cidr**, `1.2.3.4` → **ip**
  - `https://admin.acme.test/login` → **url** — an *exclusion* here blocks only
    that URL and its sub-paths, **not** the whole host. Excluding the host instead
    (`admin.acme.test`) blocks everything on it.

  When a tool supports an exclude flag, only the **suitable** exclusion types are
  passed to it (e.g. `nmap --exclude` and `nuclei -exclude-hosts` get host/IP
  exclusions; a URL exclusion is never sent to a host/IP tool). The scope gate
  still refuses any out-of-scope target before a tool runs.
- **Task** = a goal against a target, with a **budget** (turns/tokens). Running a
  task starts the engine loop.
- **Intent** = a testing direction the planner dispatches; a **worker** claims and
  executes it.
- **Fact** = a durable observation. **Finding** = a vulnerability, ideally with a
  verbatim **evidence** quote and a captured request/response.

## Live updates, the queue, and Help

- **Live updates:** the task, tasks-list, findings, and target pages refresh
  themselves in place (no full reload, no manual refresh) — a small JSON poll
  every few seconds patches the tables as the engine works. A green **● live**
  indicator shows it's active.
- **Create/run tasks any time; runs are queued:** you can add and start tasks
  whenever you like. To avoid two runs fighting over the tool agent, a start
  while another run is in progress **queues** the task (status shows `queued`
  with its position) and it begins automatically when the current run finishes.
- **Stall detection & restart/continue:** each task shows its last activity; a run
  with no progress past `ARTEXNX_STALL_SECONDS` (default 300) is flagged
  "⚠ possibly stalled" and logged. If the service restarts mid-run, the task is
  marked `interrupted`. After a clean stop (an upgrade, `systemctl restart`)
  the running task and the queue are re-queued automatically when the service
  comes back (**Settings → Tasks**, on by default). A crashed run is not
  auto-resumed. **Restart / continue** re-queues any in-flight
  intents and resumes from where it left off (topping up the budget if it was
  spent) — it does not start over from scratch.
- **Tooltips + Help:** hover the small `?` hints for a one-line explanation
  (what "Turns" means, scope rules, severity, etc.); the **Help** link in the nav
  opens a full glossary.

## Option 1 — WebUI

```bash
ARTEXNX_CONFIG=config.json python3 webui/app.py
# open http://127.0.0.1:8787
```

1. **Targets** → *New target* → name it (this is target **creation**).
2. Open the target. **Rename** at the top (target **editing**). Add **client
   details** (client name + logo), **contacts** (each with a name, role, and one
   or more contact methods — mark one preferred), **scope** include/exclude rows,
   and seed **assets**. Each seed asset has an **exclude** button that adds its
   exact value to the exclusions. Clicking a target is target **selection**.
3. Create a task with a goal + budget — on the target, or from the **Tasks** tab
   (which has a target picker). Open it and press **Run engine**. Pages update
   live; no need to refresh.
4. **Findings** lists everything across tasks; **Reports** generates a report for
   any task; **Logs** shows the app log.

Bind elsewhere with `ARTEXNX_WEB_BIND` / `ARTEXNX_WEB_PORT`. To reach it from
another machine safely, prefer an SSH tunnel over binding `0.0.0.0`.

## Option 1b — REST API

Everything in the WebUI is also available as a REST API at `/api/v1`, using the
same login. You can browse and try it in the Swagger explorer at `/api/docs`
(the **API** link in the header). See [API.md](API.md).

## Option 2 — CLI

```bash
# target creation / editing / selection are all here too
python3 scripts/run_task.py company add "Acme"
python3 scripts/run_task.py scope  add Acme include "*.acme.test"
python3 scripts/run_task.py scope  add Acme exclude "admin.acme.test"
python3 scripts/run_task.py asset  add Acme root_domain acme.test
python3 scripts/run_task.py asset  list Acme

# create + run a task
TID=$(python3 scripts/run_task.py task add Acme "External recon" \
      "Enumerate acme.test and prove one web vulnerability with evidence")
python3 scripts/run_task.py task run "$TID"

# review
python3 scripts/run_task.py task list
python3 scripts/run_task.py findings "$TID"

# retest a finding after a claimed fix (runs the retester agent)
python3 scripts/run_task.py retest <finding_id> "patched in release 1.4"
```

## What a run does

1. The **planner** reads the graph + scope and dispatches intents only where
   there's an uncovered direction (most wake-ups dispatch zero).
2. Each intent is claimed by a **worker**, which calls real tools on the tools host
   agent, one tool per turn, reacting to output. Scope is checked on every target
   before the call leaves the harness.
3. Workers write **assets / facts / findings** back into the graph. Tool I/O is
   stored as a **trace**; curl requests/responses are stored as **traffic**
   evidence bound to the task.
4. The loop repeats until the planner calls `prove_goal`, there's nothing left to
   test (`done`), or the task's **budget** or planner-round limit runs out
   (`capped`; Restart / continue adds turns and picks up from there).

## Reporting

ARTEX-NX turns a task's findings + evidence into a shareable report from an
**editable template**.

**WebUI:** open a task → the **Report** card → pick a template and format →
*Generate*. HTML opens in the browser; Markdown downloads.

**CLI:**

```bash
python3 scripts/run_task.py templates                 # list templates
python3 scripts/run_task.py report <task_id>                     # technical, Markdown -> reports/
python3 scripts/run_task.py report <task_id> executive --html    # HTML
python3 scripts/run_task.py report <task_id> bug-bounty          # one block per finding
```

Built-in templates:

| Template | For |
|----------|-----|
| `technical` | full report: scope, severity table, per-finding detail with evidence + captured request/response |
| `executive` | non-technical summary: risk-at-a-glance table and key issues |
| `bug-bounty` | one copy-pasteable submission block per finding (summary / repro / evidence / impact) |

Generate reports from the **Reports** tab (pick any task + template + format), from
a task's own **Report** card, or from the CLI. Formats: **HTML** (opens in a new
tab), **PDF** (download), and **Markdown** (download). Reports include the client's
name and logo, the client contacts, and your organization's name and logo (set
under **Settings → Your organization**).

> PDF rendering uses WeasyPrint (installed by the installer), or `wkhtmltopdf`,
> or a headless Chromium — whichever is present, in that order. If none is
> installed, the UI tells you and you can still use HTML/Markdown.

The Reports tab has a **Template editor** sub-tab: list every template, create a
new one, clone an existing one, edit its Markdown, and delete — all in the browser,
with the full variable reference shown on the page.

**Editing / adding templates:** they're plain Markdown in
`harness/report_templates/*.md` (on an all-in-one box:
`/opt/artexnx/harness/report_templates/`). Drop a new `.md` file and it appears in
the CLI and the WebUI dropdowns automatically. Every variable a template can use —
and what it maps to — is documented in
`harness/report_templates/_variables.md` (files starting with `_` are reference
docs, not selectable templates). Template syntax:

- `{{ var }}` — insert a value
- `{{# findings }} … {{/ findings }}` — repeat per finding (or show once if truthy)
- `{{^ has_findings }} … {{/ has_findings }}` — show when empty/false

Available context keys (company_name, task_goal, counts, findings[], assets[],
scope_includes[], …) are built in `harness/reports.py build_context()` — add keys
there if a new template needs more.

## Safety controls

- **Scope gate** (`harness/scope.py`): every targeted tool call is checked; out of
  scope → refused before execution. Hosts/IPs/URLs inside free-form `flags` (and
  options that add targets, like a second `-u` or `-iL`) are checked too, and
  model-proposed assets outside scope are kept as a fact, never as targets.
- **Approve each tool call** (Settings → Tasks, or `PATCH /api/v1/settings/approvals`):
  `off` (default), `llm` (only calls the model proposes) or `all` (also
  playbook-rule calls). A gated call waits on its task page (a **⚑ N approvals**
  badge in the header links to `/approvals`) for **Approve** or **Deny**. A denied
  call, or one unanswered for `approval_timeout_minutes` (0 = never), is reported
  back to the model as not run. Calls the scope gate refuses are never put to
  you. It applies from the next tool call, even in a running task.
- **Repeat guard** (Settings → Tasks, or `PATCH /api/v1/settings/repeat-guard`):
  within ONE task, a tool call the model repeats with exactly the same tool and
  args inside `repeat_window_minutes` (default 30; 0 = off) is not run again; the
  model gets the earlier output instead. The planner likewise can't re-dispatch
  the same intent in the window, and now sees its recent intents. Older calls (a
  re-scan), a new task, failed runs, playbook-rule calls and retests always run.
- **Tool args shape**: `flags` must be one string (or a flat list of strings).
  A dict or nested list is refused by the harness and the tool agent with
  "INVALID ARGS", instead of being turned into junk command-line words.
- **On-box allowlist** (`tool-agent/agent_server.py`): the agent only runs known
  tools; the optional `bash` tool is off by default and, when on, restricted to an
  allowlisted set of binaries with deny rules.
- **Budgets**: set per task (`budget_turns`). The loop stops and wraps up when
  exhausted.
- **Untrusted-output boundary**: tool output is wrapped in nonce-tagged markers so
  the model treats it as data. Disable by setting `untrusted_boundary: false` in
  config (not recommended).
- **WebUI authentication**: HTTP Basic Auth gates the UI whenever credentials are
  set or it binds off loopback. Manage them in **Settings** or with
  `scripts/reset-auth.py` (stored as a salted hash in `web_auth.json`); env vars
  are a fallback. Binding to `0.0.0.0` with no credentials is refused at startup.
  See [Managing WebUI access](#managing-webui-access-login) and
  [INSTALL.md](INSTALL.md#webui-binding-and-authentication).

## Theming the WebUI

The UI ships **dark** and **light** themes with a toggle (◐) and a selector in the
header; your pick is remembered per browser. Themes are plain CSS palette files in
`webui/themes/` — drop a `<name>.css` in and it appears in the selector, no restart.
Set the default with `ARTEXNX_WEB_THEME=<name>`. Full guide, including the variable
list for building your own: [THEMING.md](THEMING.md).

## Logs & diagnostics

ARTEX-NX writes a local application log (`<install>/logs/artexnx.log`) with
structured, grep-friendly entries — ISO timestamps, level, and `key=value`
context, with a `hint=` and a full traceback on errors — so a problem and its fix
are easy to read off the log (handy to paste to Claude when something breaks).

Open **Logs** in the nav to:

- **Set the level** — `none` / `error` / `debug` (takes effect immediately;
  persisted). Use `debug` while diagnosing; it records planner/worker/tool activity.
- **View** the log — the viewer shows the last 300 lines and is **static by
  default** (so you can select/copy text). Hit **Refresh** to update, or tick
  **Live** for auto-refresh (which won't disturb an active text selection).
- **Download** the current log or any rotated file (compressed `.gz` files are
  decompressed for you).
- **Set retention** — how many daily rotated files to keep (default 14).
- **Force rotation now** — rotate + compress immediately. The time of the last
  forced rotation is shown on the page and written into the logrotate config
  header.

**Rotation** is handled by Linux **logrotate**: daily, compressed, keeping the
retention you set. The installer sets up a per-user `artexnx-logrotate.timer` that
runs ARTEX-NX's own `logrotate.conf`, so changing retention in the WebUI takes
effect at the next daily rotation — no root needed. Force a rotation now with
`sudo systemctl start artexnx-logrotate.service` (or
`logrotate -f <install>/logrotate.conf` as the run user).

The tool agent is a separate service; its request log is in journald
(`journalctl -u artexnx-agent -f`). The harness/engine activity (the useful part
for diagnosing a run) is in `artexnx.log`.

## Updating ARTEX-NX from the WebUI

**Settings → Software updates**: check GitHub for every branch and its version,
pick a branch (`main`, `dev`, or any other), and apply now or schedule it. The
services restart on their own. Details and how it works: `docs/INSTALL.md`
("Updating from the WebUI"). API: `/api/v1/updates/*`.

**Check automatically** (same card) runs the check on a schedule: off (default,
manual only), every hour, daily at a time, or weekly on a day and time (server
local time). A scheduled run only **checks**: when the installed branch has a
newer version, a **⬆ update** badge shows in the header and on the card, and a
WARNING line is logged. Nothing is downloaded or installed until you apply it.
A check missed while the WebUI was down runs once at the next start.

## Whole-instance backup & restore

**Settings → Backup & restore** writes one `artexnx-backup-<time>[-label].tar.gz`
holding everything this instance needs to come back on the same or a new host:

- the database (targets, scope, assets, tasks, intents, facts, findings, traffic,
  traces, retests, LLM accounting, playbook learning) as a consistent snapshot
  taken while the service runs;
- every per-target folder (scans, evidence, reports, uploads, exports), Settings
  (`webui_settings.json`), the WebUI login (`web_auth.json`), playbook packs,
  bounty importer settings (tokens) and export files, `config.json`, uploaded
  logos and anything else in the data directory;
- operator additions inside the code tree: custom report templates, custom
  themes and custom bounty importers (on restore, files with the same name keep
  the installed copy, so shipped defaults are never downgraded);
- optionally the logs.

Backups are stored in `data/backups/` (mode 600; they hold password hashes and
tokens). Download them to keep an off-box copy; upload one on another instance
to restore it there.

**Restore replaces all data** on the instance. It is refused while a task is
queued or running, and refused for a backup made by a newer ARTEX-NX (update
first). A `pre-restore` backup of the current state is taken first. Tasks that
were running when the backup was made come back `interrupted` and are never
auto-resumed. This host's database path and tool-agent URL/token are kept
unless you tick **agent link**. Absolute paths (logos) are rewritten to this
host's layout. Restart `artexnx-web` afterwards so the restored `config.json`
is loaded.

Not included: the Claude CLI login (run `claude` once as the service user on a
new host), the scanner toolchain, and the code (install the same or a newer
version first). The root-only files (`/etc/artexnx-agent.env` with the agent
token, `/etc/artexnx-update.conf`, the `artexnx-*` systemd units) need the CLI
as root:

```bash
cd /opt/artexnx    # your install prefix
sudo python3 scripts/artexnx-backup.py --config config.json create --system --logs
python3 scripts/artexnx-backup.py --config config.json list
python3 scripts/artexnx-backup.py --config config.json verify artexnx-backup-....tar.gz
sudo python3 scripts/artexnx-backup.py --config config.json restore FILE --yes \
     [--system] [--restore-connection]
sudo systemctl daemon-reload && sudo systemctl restart artexnx-agent artexnx-web
```

API: `/api/v1/backups*` (see `docs/API.md`).

## Managing WebUI access (login)

The WebUI gates on a username + password (HTTP Basic). Credentials are stored as a
salted PBKDF2 hash in `web_auth.json` (next to the database by default, mode 600),
read on every request — so changes take effect immediately, no restart.

**From the UI:** open **Settings** → set a new username/password. Your browser
re-authenticates with the new credentials on the next action.

**From the command line** (`scripts/reset-auth.py`):

```bash
# one-liner
python3 scripts/reset-auth.py --user operator --password 'new-strong-pass'
# interactive (prompts, hidden input, confirmation) when flags are omitted
python3 scripts/reset-auth.py
python3 scripts/reset-auth.py --user alice          # prompt only for the password
# inspect current state
python3 scripts/reset-auth.py --show
# point at a specific install's config (locates its creds file)
python3 scripts/reset-auth.py --config /opt/artexnx/config.json --user op --password '...'
```

Resolution order: the creds file wins; if absent, `ARTEXNX_WEB_USER` /
`ARTEXNX_WEB_PASSWORD` env vars are used; on loopback with neither, auth is off.
Binding off-loopback (`0.0.0.0`) with no credentials is refused at startup.

## Reasoning backend

Each reasoning turn returns a JSON decision that the harness validates and
executes; the model never runs anything itself. Two backends, chosen per role:

| `reasoner` | What runs | Data leaves the box? |
|---|---|---|
| `claude` (default) | the Claude Code CLI (`claude -p`, your subscription, no API key) | yes, prompts (incl. tool output) go to Anthropic |
| `local` | a local model behind llama.cpp `llama-server` (OpenAI-compatible HTTP), addressed by `llm_url` / `llm_token` like the tool agent | no (when `llm_url` is on your network) |

Config keys (`config.json`; env override in brackets):

| Key | Meaning |
|---|---|
| `reasoner` [`ARTEXNX_REASONER`] | `claude` or `local` for every role |
| `reasoner_planner` / `reasoner_worker` / `reasoner_retester` | per-role override (`""` = use `reasoner`). E.g. Claude as planner + local workers. |
| `llm_url` [`ARTEXNX_LLM_URL`] | local server base URL (default `http://127.0.0.1:8798`) |
| `llm_token` [`ARTEXNX_LLM_TOKEN`] | bearer token (`llama-server --api-key-file`) |
| `llm_model` [`ARTEXNX_LLM_MODEL`] | model name sent to the server (optional for llama-server) |
| `llm_format` | `json_schema` (default: the reply is constrained to the decision JSON by a per-role schema; works even when the model's chat template ignores `tools`) or `hermes` (actions declared as functions; reads `tool_calls`, `<tool_call>` blocks or bare `{"name", "arguments"}` JSON) |
| `llm_temperature` / `llm_top_p` | sampling (default 0.1 / 0.95) |
| `llm_timeout` | seconds per call (default 1200; CPU inference is slow) |
| `tool_output_chars` [`ARTEXNX_TOOL_OUTPUT_CHARS`] | max tool stdout shown to the model per turn (default 16000; ~6000 suits an 8k-32k context). Full output is always kept in traces/scans. |
| `model` [`ARTEXNX_MODEL`] | model passed to `claude --model` |
| [`ARTEXNX_CLAUDE_BIN`] | path to the `claude` binary |
| [`ARTEXNX_LLM_CMD`] | replace the Claude CLI with any command that reads the prompt on stdin and prints the model's text (tests, other CLIs). Does not affect `local`. |

**Settings → Reasoner** in the WebUI (or `PATCH /api/v1/settings/reasoner`)
overrides `reasoner` and the per-role keys at runtime (stored in
`webui_settings.json`; blank = use config.json), shows whether the local server is
reachable, and sets `llm_unavailable_action`: `pause` (default: the task is
paused as `interrupted` and can be resumed) or `fallback_claude` (that call is
retried on Claude and logged, so its prompt goes to Anthropic). Each LLM call
records which backend served it (`llm_calls.backend`); the task page shows the
per-backend call counts.

**Settings → Reasoner → Local model on this host** is one list of every local
model and size: each Bimo-7B size, and the tiny *test* model for checking the
whole path on a small box. Each line shows the download size, whether it fits
this host's RAM/VRAM, and its state: **● active** (the model server runs it),
**✓ downloaded**, **◐ partial** (an interrupted download; Download resumes it).
**★** marks the size picked for this host. A size marked **⚠ may not fit** can
still be chosen; expect it to be very slow or to swap.

- **Download** only fetches and SHA-256-verifies the file. Nothing restarts and
  running tasks keep going, so you can download ahead and switch later.
- **Switch to this model** makes it the model the server runs. The root updater
  (the same one that applies **Software updates**) re-runs the installer for the
  installed branch with `--reasoner local --llm-model <model>` (and
  `--llm-quant`), downloading the file first if needed. The services restart, so
  running tasks are interrupted only if you tick the box.
- **Delete** removes a downloaded (or partial) model. The active one can't be
  deleted; switch to another first.

The WebUI is unprivileged: it only writes a request naming one of these models
and actions, and the root updater maps it to fixed installer flags. A progress
bar under the list shows the job: preparing, downloading (MB, speed, time left),
verifying the checksum, and for a switch the restart.

The installer sets all of this up (`--reasoner local`, see
[INSTALL.md](INSTALL.md#choosing-the-reasoner-claude-or-a-local-model)): the
`artexnx-llm` service, the model, `llm_url` / `llm_token` and a lower
`tool_output_chars` (6000).

## Tuning

| Config key | Effect |
|------------|--------|
| `max_planner_rounds` | hard cap on planner wake-ups per task |
| `max_worker_turns` | max tool/reasoning turns per intent |
| `model` | model passed to the `claude` CLI |
| `tool_output_chars` | tool stdout shown to the model per turn |

## Troubleshooting

- **`could not find reasoning command 'claude'`** — install Claude Code and run
  `claude` once to sign in, or set `ARTEXNX_LLM_CMD`.
- **`tool-agent unreachable`** — check the service (`systemctl status
  artexnx-agent`), the firewall, and that `agent_url`/`agent_token` match.
- **Everything is `SCOPE DENIED`** — you have no `include` rule, or the target
  doesn't match it.
- **`<tool> not installed on this tools host`** — run `install-tools.sh` and restart
  the agent.
