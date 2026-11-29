---
paths:
  - "harness/reports.py"
  - "harness/report_templates/**"
  - "harness/branding.py"
---

# Reports

## How to add a report template

Drop `harness/report_templates/<name>.md`. It auto-appears in the CLI
(`run_task.py templates`) and the WebUI dropdown. Syntax: `{{ var }}`,
`{{# list }}…{{/ list }}`, `{{^ empty }}…{{/ empty }}`. Context keys are built in
`reports.py build_context()` — add keys there if a template needs more data.

## Details

- `harness/report_templates/_variables.md` is the report variable reference; also
  shown in the editor. Files starting with `_` or `.` are NOT selectable templates
  (`list_templates` filters them).
- The renderer collapses 3+ newlines so empty sections leave no gaps.
- PDF export: `reports.html_to_pdf()` tries weasyprint, wkhtmltopdf, then headless
  chromium (first present wins).
- Client/org logos are embedded via `branding.data_uri()`.
- Saved per-task reports are written by `storage.save_report()`.
