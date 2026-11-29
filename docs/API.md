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
curl -s $AUTH "$API/findings?company_id=$CID&severity=high"
curl -s $AUTH -o report.pdf "$API/tasks/$TID/report?template=technical&fmt=pdf"

# triage a finding
curl -s $AUTH -X PATCH -H 'Content-Type: application/json' \
  -d '{"status":"verified"}' $API/findings/$FID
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
