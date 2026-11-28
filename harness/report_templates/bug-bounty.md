{{! One submission block per finding — paste into a bug-bounty platform. }}
{{# findings }}
## {{ title }}

**Severity:** {{ severity }} ({{ poe }})
**Program / client:** {{ client_name }}
{{# org_name }}**Reported by:** {{ org_name }}{{/ org_name }}

### Summary
{{ description }}

### Steps to reproduce
{{# has_traffic }}
1. Send the following request:
   ```
   {{ traffic.method }} {{ traffic.url }}
   ```
2. Observe the response (HTTP {{ traffic.status_code }}).
{{/ has_traffic }}
{{^ has_traffic }}
1. Target the affected asset within scope.
2. Reproduce using the evidence below.
{{/ has_traffic }}

### Evidence
{{# has_evidence }}
```
{{ evidence }}
```
{{/ has_evidence }}
{{^ has_evidence }}
_Evidence pending capture._
{{/ has_evidence }}

### Impact
A {{ severity }}-severity issue affecting an in-scope asset of {{ company_name }}.

---
{{/ findings }}
{{^ has_findings }}
_No findings to submit for {{ task_title }}._
{{/ has_findings }}
