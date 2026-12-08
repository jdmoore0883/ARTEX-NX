# ARTEX-NX — REST API

The WebUI ships a versioned REST API at **`/api/v1`** with **full feature parity**:
anything you can see or do in the WebUI, you can do with the API. That covers
targets, scope, assets, contacts, logos, automation, tasks, the run queue,
findings, reports, report templates, playbooks, settings and logs.

## Explorer (Swagger UI)

Open **`http://<webui-host>:8787/api/docs`** (or click **API** in the WebUI
header). It lists every endpoint with request/response shapes and has a "Try it
out" button. The machine-readable OpenAPI 3 document is at
`/api/v1/openapi.json`.

The explorer page itself loads the Swagger UI assets from jsDelivr (a pinned
version). On a tools host with no internet access, host `swagger-ui-dist` yourself
and point `ARTEXNX_SWAGGER_UI_CDN` at it (the base URL holding
`swagger-ui.css` and `swagger-ui-bundle.js`).

## Authentication

The API uses **the same HTTP Basic credentials as the WebUI**, checked by the
same code (`_check_auth`). That check covers the explorer page and the OpenAPI
document as well as the endpoints. Change the credentials in **Settings**,
with `scripts/reset-auth.py`, or with `PUT /api/v1/settings/credentials`.

As with the WebUI, auth is enforced whenever credentials are configured or the
UI listens off loopback. On loopback with no password set, auth is off for both
the UI and the API.

Extra protection for scripted use:

- State-changing requests (POST/PUT/PATCH/DELETE) carrying a cross-origin
  `Origin` header are refused (CSRF guard). curl and scripts don't send `Origin`.
- JSON bodies must be sent as `Content-Type: application/json`.

## Conventions

- JSON in, JSON out. File uploads (`bundle`, `file`, `logo`, `pack`) use
  `multipart/form-data`. Downloads (exports, reports, logs, packs, logos)
  return the file itself.
- Errors are `{"error": "..."}` with a 4xx/5xx status: 400 bad input,
  401 auth, 403 cross-origin, 404 not found, 409 conflict (e.g. restarting a
  running task), 415 wrong content type.
- `GET /api/v1/meta` returns the allowed values (finding statuses, scope
  kinds, report formats, automation modes, ...).

## Examples

```bash
API=http://127.0.0.1:8787/api/v1
AUTH="-u operator:YOURPASS"

# create a target, scope it, seed an asset
CID=$(curl -s $AUTH -H 'Content-Type: application/json' \
  -d '{"name":"Acme Corp"}' $API/targets | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s $AUTH -H 'Content-Type: application/json' \
  -d '{"kind":"include","value":"*.acme.test"}' $API/targets/$CID/scope
curl -s $AUTH -F kind=include -F file=@scope.txt $API/targets/$CID/scope/import
curl -s $AUTH -H 'Content-Type: application/json' \
  -d '{"kind":"root_domain","value":"acme.test"}' $API/targets/$CID/assets

# create a task (starts now, or queues if a run is in progress) — LIVE TESTING
curl -s $AUTH -H 'Content-Type: application/json' \
  -d "{\"company_id\":\"$CID\",\"title\":\"External recon\",\"goal\":\"Find one web vuln\"}" \
  $API/tasks

# watch it, then pull findings and a PDF report
curl -s $AUTH $API/tasks/$TID
curl -s $AUTH "$API/findings?company_id=$CID&severity=high&severity=critical&per_page=50"
curl -s $AUTH "$API/findings/facets?company_id=$CID"   # filter values with counts
curl -s $AUTH -o report.pdf "$API/tasks/$TID/report?template=technical&fmt=pdf"

# triage a finding: its details (command, output, evidence offsets, traffic,
# retests), then its status; download the producing command's output
curl -s $AUTH $API/findings/$FID
curl -s $AUTH -X PATCH -H 'Content-Type: application/json' \
  -d '{"status":"verified"}' $API/findings/$FID
curl -s $AUTH -o output.txt $API/traces/$TRACE_ID/output
# retest a finding (0.50.0): queued; poll its history
curl -s $AUTH -H 'Content-Type: application/json' -d '{"note":"patched in v1.4"}' \
  $API/findings/$FID/retests
curl -s $AUTH $API/findings/$FID/retests
# packet capture of that command (0.49.0): stats, a page of the packet list, files
curl -s $AUTH $API/traces/$TRACE_ID/capture
curl -s $AUTH "$API/traces/$TRACE_ID/packets?page=1&per_page=100"
curl -s $AUTH -OJ $API/traces/$TRACE_ID/capture/pcap     # also: keys, pcapng

# bounty import: list programs (background job), export two, create a target
JOB=$(curl -s $AUTH -H 'Content-Type: application/json' -d '{}' \
  $API/bounty/importers/hackerone/programs | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s $AUTH $API/bounty/jobs/$JOB                 # poll until "status" != "running"
curl -s $AUTH -H 'Content-Type: application/json' \
  -d '{"handles":["acme","acme-labs"]}' $API/bounty/jobs/$JOB/export
curl -s $AUTH $API/bounty/exports/hackerone/hackerone-acme.scope.txt   # REVIEW it
curl -s $AUTH -X POST $API/bounty/exports/hackerone/hackerone-acme/target

# bounty import from a file (multipart: JSON "payload" + "files")
curl -s $AUTH -F 'payload={"all":true,"options":{"name":"Acme Corp"}}' \
  -F files=@scope.csv $API/bounty/importers/file/export
```

### Bounty import endpoints

| Endpoint | Does |
|---|---|
| `GET /bounty/importers[/{name}]` | importers (built-in + custom) and their settings `fields`; secrets are reported only as set / not set |
| `PUT /bounty/importers/{name}/config` | save `enabled`, `options` (by field `dest`), `common` (`only_open`, `guess_untyped`, `bare_hosts`), `clear` |
| `POST /bounty/importers/{name}/programs` | start a "fetch programs" job (202) |
| `POST /bounty/jobs/{jid}/export` | export the chosen `handles` of a finished list job (202) |
| `POST /bounty/importers/{name}/export` | list + export in one job; needs `handles` or `"all": true` |
| `GET /bounty/jobs[/{jid}]` | job status, log, warnings, `programs`, `result` (in memory; reset on restart) |
| `GET /bounty/exports`, `GET /bounty/exports/{importer}/{filename}` | export files (also CLI output) |
| `POST /bounty/exports/{importer}/{stem}/target` | create a new target from `.target.json` |
| `POST /bounty/exports/{importer}/{stem}/scope` | add `.scope.txt` to `{"target_id": ...}` |
| `DELETE /bounty/exports/{importer}/{stem}` | delete an export's files |

### Update endpoints

| Endpoint | Does |
|---|---|
| `GET /updates/status` | running/installed version, repo + installed branch, `can_apply`/`reason`, `status` of the root updater, `pending` request, cached `last_check` (no network) |
| `POST /updates/check` | fetch every branch's `VERSION` from GitHub; each branch gets `compare` = newer / same / older / unknown |
| `GET /updates/schedule` | automatic-check schedule: `schedule`, `time`, `day`, `last_check`, `next_check` |
| `PATCH /updates/schedule` | `{"schedule": "off" \| "hourly" \| "daily" \| "weekly", "time": "03:00", "day": "mon"}` — scheduled runs only CHECK; nothing is applied automatically |
| `POST /updates/apply` | `{"ref": "dev", "run_at": "now" \| Unix time \| ISO-8601, "force": false}` (202). 409 if an update is running, or tasks are active and `force` is false |
| `DELETE /updates/pending` | cancel a pending/scheduled update |

```bash
curl -s $AUTH -X POST $API/updates/check
curl -s $AUTH -X PATCH -H 'Content-Type: application/json' \
  -d '{"schedule":"daily","time":"03:00"}' $API/updates/schedule
curl -s $AUTH -H 'Content-Type: application/json' \
  -d '{"ref":"main","run_at":"2026-12-01T02:00:00Z"}' $API/updates/apply
```

`GET /targets/{cid}/export?include_captures=true` adds the packet captures to a target export (left out by default).

### Backup endpoints

| Endpoint | Does |
|---|---|
| `GET /backups` | list stored whole-instance backups (+ `backups_dir`) |
| `POST /backups` | `{"include_logs": false, "include_captures": false, "label": "before-upgrade"}` → create one (201). Packet captures (pcap + TLS keys) are left out unless `include_captures` |
| `GET /backups/{name}` | download the archive |
| `POST /backups/upload` | multipart `backup` → store + verify an archive (not applied) |
| `POST /backups/{name}/restore` | `{"confirm": true, "restore_connection": false}` → REPLACE all data; 409 while tasks are queued/running or for a newer-version backup. Returns what was restored + the `safety_backup` name |
| `DELETE /backups/{name}` | delete a stored backup |

Root-only system files (`--system`) are CLI-only: `scripts/artexnx-backup.py`.

```bash
curl -s $AUTH -H 'Content-Type: application/json' -d '{"label":"nightly"}' $API/backups
curl -s $AUTH -OJ $API/backups/artexnx-backup-20261129-020000-nightly.tar.gz
```

### Reasoner endpoints

| Endpoint | Does |
|---|---|
| `GET /settings/reasoner` | effective reasoner per role (`planner`/`worker`/`retester`: `claude` or `local`), config.json values vs runtime overrides, `llm_unavailable_action`, local server URL/model/format, and a live `health` check when a role uses the local model. The token is never returned. |
| `PATCH /settings/reasoner` | any of `reasoner`, `reasoner_planner`, `reasoner_worker`, `reasoner_retester` (`""` = use config.json, `claude`, `local`) and `llm_unavailable_action` (`pause` \| `fallback_claude`). Applies from the next task run. |

| `GET /settings/reasoner/models` | local models installable from the WebUI (`bimo`, `test`), whether each download is configured yet, the installed one (`installed_quant` for Bimo), Bimo's sizes (`quants`: `available`, `mb`, `fits_ctx` (0 = too big for this host)), what auto picks here (`auto_quant`), whether the updater can apply a change here, `has_server` (a model server on this host), `options` (every model + size as one list: `id` `bimo:<size>`\|`test`, `downloaded`, `partial_pct`, `active`, `fits`, `recommended`) and `progress` (as below) |
| `GET /settings/reasoner/model/progress` | the current model job: `state` `idle` (with `last` = the previous job's result) \| `queued` \| `running` (`action`, `phase` preparing \| downloading \| verifying \| installing \| finishing \| deleting, and `bytes` / `total` / `pct` while downloading) |
| `POST /settings/reasoner/model` | `{"model": "test"\|"bimo", "quant": ""\|"auto"\|"Q4_0"\|"Q4_K_M"\|"Q5_K_M"\|"Q8_0", "action": "switch"\|"download"\|"delete", "force": false}`. **switch** (default): the root updater re-runs the installer (installed branch) with `--reasoner local --llm-model <model>` (plus `--llm-quant <quant>` for bimo; empty = the largest that fits) and restarts the services; 409 while tasks run unless `force`. **download**: only downloads + verifies that file (`--llm-fetch-only`; bimo with no size = the recommended one); nothing restarts. **delete**: removes that downloaded or partial file (`--llm-delete-model`; bimo needs a size); never the active one. 400 for a size with `test` or an unknown action; 409 when the download is not configured, already downloaded (download), active or absent (delete), when another update is pending/running (download/delete), or with no model server on this host (download/delete); 503 without the updater |

### Tool-call approval endpoints

| Endpoint | Does |
|---|---|
| `PATCH /settings/approvals` | `{"approve_tool_calls": "off"\|"llm"\|"all", "approval_timeout_minutes": 60}` (0 = wait forever) |
| `GET /approvals` | every pending tool call across tasks (`task_id`, `tool`, `args`, `source`) |
| `GET /tasks/{tid}/approvals` | a task's approvals, newest first (`?status=pending` …) |
| `POST /tasks/{tid}/approvals/{aid}` | `{"decision": "approve"\|"deny", "note": "…"}`; 409 if already decided/expired |
| `PATCH /settings/retest` | `{"retest_max_turns": 4}` (1..20): model turns per retest, one tool call each; the replay of the finding's own command runs first and is free |
| `GET /settings/capture` | packet capture settings (`capture_pcaps`, `pcap_cap_mb`) plus the tool agent's view: `agent: {available, reason, max_mb}` (or `agent_error`) |
| `PATCH /settings/capture` | `{"capture_pcaps": true, "pcap_cap_mb": 50}` (1..1024; the agent clamps to its `ARTEXNX_PCAP_MAX_MB`). Applies to the next tool call |
| `PATCH /settings/repeat-guard` | `{"repeat_window_minutes": 30}`: within one task, identical model-proposed tool calls / planner intents inside the window are not repeated (0 = off, max 10080). Also in `GET /settings` |

`GET /tasks/{tid}` also returns `llm_backends`: calls and tokens per backend
(e.g. `local:default`, `claude:default (fallback)`).

```bash
curl -s $AUTH -X PATCH -H 'Content-Type: application/json' \
  -d '{"reasoner_planner":"claude","reasoner_worker":"local"}' $API/settings/reasoner
```

## Keeping parity

The WebUI form routes and the API call the same shared functions in
`webui/app.py` (`svc_*`). Every API operation is declared once with the
`@op(...)` decorator in `webui/api.py`. That one declaration registers the
route, generates its OpenAPI entry, and records which WebUI endpoints it covers
(`ui=[...]`). `python3 scripts/check-api-parity.py` exits non-zero if any WebUI
route is not covered. Run it after adding a WebUI feature.

The older unversioned `/api/task|tasks|findings|logs|queue/reorder|playbooks/*`
endpoints remain because the WebUI's live polling uses them. New
integrations should use `/api/v1`.
