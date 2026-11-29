---
paths:
  - "harness/logkit.py"
  - "harness/uisettings.py"
---

# Logging (for diagnosability)

`harness/logkit.py` is the logger: `logs/artexnx.log`, levels none/error/debug
(`LEVELS`), ISO+kv formatter, tail/list/download helpers, and the logrotate conf
writer. Call `setup_logging(cfg, level)` once; `get_logger()` elsewhere;
`kv(**ctx)` for context.

- The engine (orchestrator.py) and WebUI log at the key failure points with
  `log.error(..., logkit.kv(task=..., tool=..., error=..., hint=...), exc_info=True)`.
  Always include a `hint=` that says what to check.
- Levels are set from the Logs page and persisted in `uisettings`.
- Rotation is system logrotate via a per-user timer running
  `<prefix>/logrotate.conf`; the WebUI changes retention by rewriting that file (no
  root), so **don't move rotation into Python's RotatingFileHandler** (it would
  fight copytruncate).
- Force rotation: `logkit.force_rotate()` (system logrotate or a python fallback),
  timestamp in the conf header + `uisettings.log_last_rotation`.
