<!--
  REPORT TEMPLATE VARIABLE REFERENCE  (not a selectable template)

  Files in this folder whose name starts with "_" or "." are ignored by the
  template picker, so this reference never shows up as a report option. Copy one
  of the real templates (technical.md / executive.md / bug-bounty.md) to start a
  new one.

  NOTE: use only anonymous/placeholder data in templates and examples (Acme,
  example.com, Jane Doe). Real client details come from the database at runtime,
  never from the template source.

  Template syntax (a tiny Mustache-style renderer — see harness/reports.py):
    {{ var }}                     insert a value
    {{ a.b }}                     nested value (e.g. {{ traffic.url }})
    {{# list }} … {{/ list }}     repeat the block for each item in a list
    {{# flag }} … {{/ flag }}     show the block once if the value is truthy
    {{^ list }} … {{/ list }}     show the block once if the list is empty / falsy
    {{! comment }}                dropped from output

  Inside a {{# findings }} … {{/ findings }} block, each finding's own fields
  (title, severity, …) are available directly, as in the table below.
-->

# Report template variables

All variables below are provided to every template by
`reports.build_context()`. Add a new key there if a template needs more data.

## Top-level (engagement + task)

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `generated_at` | string | Report generation time, `YYYY-MM-DD HH:MM`. |
| `date` | string | Generation date, ISO `YYYY-MM-DD`. |
| `company_name` | string | The target/engagement (internal) name. |
| `task_title` | string | The task's title. |
| `task_goal` | string | The task's goal text. |
| `task_status` | string | Task status (created / running / done / …). |
| `spent_turns` | int | Reasoning turns the task consumed. |

## Client branding (set per target under “Client details”)

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `client_name` | string | The client/customer name (falls back to the target name if unset). |
| `client_logo` | string | A `data:` URI of the client logo, ready for `![alt]({{ client_logo }})`. Empty if none. |
| `has_client_logo` | bool | True if a client logo was uploaded. |

## Client contacts (set per target under “Contacts”)

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `contacts` | list | All client contacts. Fields per item below. |
| `has_contacts` | bool | True if there is at least one contact. |
| `primary_contact` | object or empty | The primary contact (or the first one); same fields as a `contacts` item. |

Each item inside `{{# contacts }} … {{/ contacts }}` (and `primary_contact`):

| Field | Type | Maps to / meaning |
|-------|------|-------------------|
| `name` | string | Contact's name. |
| `role` | string | Role/title (may be empty). |
| `is_primary` | bool | True if this is the primary contact. |
| `preferred_method` | string | Preferred method rendered as `kind: value` (e.g. `email: jane@acme.test`). |
| `preferred_kind` | string | Preferred method kind only (email/phone/slack/…). |
| `preferred_value` | string | Preferred method value only. |
| `methods` | list | All methods; each has `kind`, `value`, `preferred` (bool). |

## Your organization (set under Settings → “Your organization”)

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `org_name` | string | The testing firm / operator organization name. Empty if unset. |
| `org_logo` | string | A `data:` URI of the org logo for `![alt]({{ org_logo }})`. Empty if none. |
| `has_org_logo` | bool | True if an org logo was uploaded. |

## Scope

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `scope_includes` | list | Include rules. Each item has `value` (the pattern). |
| `scope_excludes` | list | Exclude rules. Each item has `value`. |

Example:
```
{{# scope_includes }}
- in scope: {{ value }}
{{/ scope_includes }}
```

## Assets

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `asset_count` | int | Number of in-scope assets for the company. |
| `assets` | list | Each item has `kind` (root_domain/subdomain/ip/service/app/endpoint) and `value`. |

## Facts

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `fact_count` | int | Number of recorded facts. |
| `facts` | list | Each item has `summary` and `detail`. |

## Findings

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `finding_count` | int | Findings for the task, excluding false positives. |
| `has_findings` | bool | True if there is at least one finding (false positives don't count). |
| `findings` | list | One entry per finding, sorted by severity (critical first). Excludes findings marked `false_positive`. Fields below. |
| `false_positive_count` | int | Findings marked `false_positive`. |
| `has_false_positives` | bool | True if at least one finding is marked `false_positive`. |
| `false_positives` | list | Findings marked `false_positive`, same fields as `findings` (own `index` 1…N). No shipped template shows them. |

Each item inside `{{# findings }} … {{/ findings }}`:

| Field | Type | Maps to / meaning |
|-------|------|-------------------|
| `index` | int | 1-based position in the sorted list. |
| `id` | string | Short finding id (first 8 chars). |
| `title` | string | Finding title. |
| `severity` | string | `info` / `low` / `medium` / `high` / `critical`. |
| `severity_upper` | string | Severity upper-cased (e.g. `HIGH`). |
| `status` | string | `open` / `verified` / `fixed` / `false_positive`. |
| `poe` | string | Proof-of-exploitation: `asserted` / `observed` / `proven`. |
| `description` | string | Finding description (placeholder text if empty). |
| `evidence` | string | Verbatim evidence quote. |
| `has_evidence` | bool | True if `evidence` is non-empty. |
| `has_traffic` | bool | True if a captured request/response is bound to the finding. |
| `traffic.method` | string | HTTP method of the bound request (when `has_traffic`). |
| `traffic.url` | string | URL of the bound request. |
| `traffic.status_code` | int | Response status code. |
| `traffic.resp_body` | string | Response body (may be large). |

## Severity counts (for summary tables)

Counts exclude false positives.

| Variable | Type | Maps to / meaning |
|----------|------|-------------------|
| `count_critical` | int | Number of critical findings. |
| `count_high` | int | Number of high findings. |
| `count_medium` | int | Number of medium findings. |
| `count_low` | int | Number of low findings. |
| `count_info` | int | Number of info findings. |
| `counts` | dict | Map of severity → count (only present severities). |

## Minimal example

```
# {{ task_title }} — {{ company_name }}

{{ finding_count }} finding(s), generated {{ generated_at }}.

{{# findings }}
## {{ index }}. {{ title }} ({{ severity_upper }})
{{ description }}
{{# has_evidence }}Evidence: {{ evidence }}{{/ has_evidence }}
{{/ findings }}
{{^ has_findings }}No findings.{{/ has_findings }}
```
