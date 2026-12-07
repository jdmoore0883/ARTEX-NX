---
paths:
  - "harness/storage.py"
  - "harness/backup.py"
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

# Packet captures (0.48.0)

`storage.save_capture()` moves a run's received files into the task's `scans/`
as `<trace_id>.pcap` / `.keys` / `.dsb.pcapng` (mode 600: the keys decrypt
TLS). The `pcap_captures` row (stats + file names) is the link; it travels in
`task.json` and import keeps it (file names are not remapped). Exports and
backups SKIP `storage.is_capture_file()` files unless `include_captures`
(WebUI checkbox, API flag, backup CLI `--captures`); the rows always go.

# Whole-instance backup / restore (0.32)

`harness/backup.py` (CLI `scripts/artexnx-backup.py`, WebUI Settings card, API
`/api/v1/backups*`, tests `tests/test_backup.py`). `components(cfg)` is THE list
of instance state, resolved through each module's own path helper (so every
`ARTEXNX_*` override is honoured); anything else in the data dir is picked up as
`data_extra/<name>`. **If you add a new state file or folder, make sure it lives
in the data dir or add it to `components()`.** Restore swaps the DB via the
SQLite backup API, stages files then moves them, merges config.json (keeps this
host's `db_path` + agent link), remaps absolute logo paths (`_post_restore`),
marks running tasks `interrupted` and clears `resume_pending`. Code-tree
components (`mode="add-missing"`) never overwrite installed files. Bump `FORMAT`
only for an incompatible archive change.
