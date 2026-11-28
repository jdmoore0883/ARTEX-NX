{{# has_org_logo }}![{{ org_name }}]({{ org_logo }}){{/ has_org_logo }}
{{# has_client_logo }}![{{ client_name }}]({{ client_logo }}){{/ has_client_logo }}

# Penetration Test Report — {{ task_title }}

**Client:** {{ client_name }}
{{# org_name }}**Prepared by:** {{ org_name }}{{/ org_name }}
**Engagement goal:** {{ task_goal }}
**Status:** {{ task_status }} · **Generated:** {{ generated_at }}

{{# has_contacts }}
**Client contacts:**
{{# contacts }}
- {{ name }}{{# role }} ({{ role }}){{/ role }}{{# preferred_method }} — {{ preferred_method }}{{/ preferred_method }}
{{/ contacts }}
{{/ has_contacts }}

---

## 1. Scope

**In scope:**
{{# scope_includes }}
- `{{ value }}`
{{/ scope_includes }}
{{^ scope_includes }}
- _No include scope was defined._
{{/ scope_includes }}

{{# scope_excludes }}
**Excluded:** `{{ value }}`
{{/ scope_excludes }}

Assets enumerated: **{{ asset_count }}** · Facts recorded: **{{ fact_count }}**

## 2. Summary of findings

| Severity | Count |
|----------|-------|
| Critical | {{ count_critical }} |
| High | {{ count_high }} |
| Medium | {{ count_medium }} |
| Low | {{ count_low }} |
| Info | {{ count_info }} |

**Total findings: {{ finding_count }}**

{{^ has_findings }}
> No findings were recorded for this engagement.
{{/ has_findings }}

## 3. Findings

{{# findings }}
### {{ index }}. {{ title }}  — {{ severity_upper }}

- **Severity:** {{ severity }}
- **Status:** {{ status }} · **Proof-of-exploitation:** {{ poe }}
- **Finding ID:** {{ id }}

**Description**

{{ description }}

{{# has_evidence }}
**Evidence**

```
{{ evidence }}
```
{{/ has_evidence }}
{{# has_traffic }}
**Captured request/response**

```
{{ traffic.method }} {{ traffic.url }} -> {{ traffic.status_code }}
```
{{/ has_traffic }}

---
{{/ findings }}

## 4. Assets

{{# assets }}
- **{{ kind }}** — `{{ value }}`
{{/ assets }}

## 5. Methodology notes

This engagement was executed autonomously by ARTEX-NX: a planner decomposed the
goal into intents, worker agents ran real tooling on the authorized tools host,
and findings were bound to captured evidence. Reasoning turns used this engagement
scope as a hard gate; out-of-scope destinations were refused before execution.

_Report produced by ARTEX-NX on {{ date }}._
