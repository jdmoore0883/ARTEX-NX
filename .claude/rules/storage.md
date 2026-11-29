---
paths:
  - "harness/storage.py"
---

# Per-target segregation + export/import/delete (0.15)

`harness/storage.py` owns the on-disk layout: `data/targets/<cid>/` with
target-level `uploads/` + `export/`, and PER-TASK `tasks/<tid>/{scans,evidence,reports}`.

- AutoRecon-style: `save_scan()` writes one `NNN_<tool>_<host>.txt` per command +
  appends `_commands.log` (+ `_errors.log`); `write_evidence()` per exchange;
  `save_report()` per task. `orchestrator._exec_tool` calls `save_scan` +
  `write_evidence` (task-scoped).
- `Graph.export_target` dumps a target's full subgraph; `import_target` re-inserts
  with every id remapped (`nid()`), RETURNS `(new_cid, idmap)`. `delete_company`
  cascades via FKs.
- Export is a NAVIGABLE `.tar.gz` (`storage.export_bundle`: `target.json` +
  `tasks/<slug>/task.json` + scans/evidence/reports + uploads + README).
  `read_bundle` parses it back (structured v2 or flat v1), returns
  `(data, extract_dir, task_folders)`; `install_task_files` copies per-task files
  to the remapped task folders, `install_uploads` restores the logo.
