{{# has_org_logo }}![{{ org_name }}]({{ org_logo }}){{/ has_org_logo }}
{{# has_client_logo }}![{{ client_name }}]({{ client_logo }}){{/ has_client_logo }}

# Executive Summary — {{ task_title }}

**Prepared for:** {{ client_name }}
{{# org_name }}**Prepared by:** {{ org_name }}{{/ org_name }}
**Date:** {{ date }}

## Overview

An authorized security assessment was performed against {{ client_name }} with
the objective: _{{ task_goal }}_. This summary is intended for a non-technical
audience; full technical detail is available in the accompanying technical report.
{{# primary_contact }}

Primary client contact: **{{ primary_contact.name }}**{{# primary_contact.role }} ({{ primary_contact.role }}){{/ primary_contact.role }}{{# primary_contact.preferred_method }} — {{ primary_contact.preferred_method }}{{/ primary_contact.preferred_method }}.
{{/ primary_contact }}

## Risk at a glance

| Severity | Number of issues |
|----------|------------------|
| Critical | {{ count_critical }} |
| High | {{ count_high }} |
| Medium | {{ count_medium }} |
| Low | {{ count_low }} |

**{{ finding_count }}** issue(s) were identified across **{{ asset_count }}**
in-scope asset(s).

{{# has_findings }}
## Key issues

{{# findings }}
- **{{ title }}** — _{{ severity }}_. {{ description }}
{{/ findings }}
{{/ has_findings }}
{{^ has_findings }}
No security issues were identified within the defined scope during this assessment.
{{/ has_findings }}

## Recommendation

Issues rated **high** or **critical** should be prioritized for immediate
remediation. Once fixes are deployed, each issue can be re-validated with the
ARTEX-NX retester to confirm it no longer reproduces.

---

_This summary was generated{{# org_name }} for {{ org_name }}{{/ org_name }} by
ARTEX-NX on {{ generated_at }}. Testing was limited to the authorized scope listed
in the technical report._
