---
paths:
  - "scripts/bounty_importers/**"
  - "scripts/import-bounty.py"
  - "scripts/import-hackerone.py"
---

# Bounty scope importers (0.23)

User docs: `docs/BOUNTY-IMPORT.md` (also the custom-importer guide; keep it in
sync with `base.py`'s contract).

- `scripts/import-bounty.py` → `bounty_importers/cli.py main()`. One sub-command
  per importer; common options are added by `cli.build_parser`, importer-specific
  ones by `Importer.add_arguments`.
- `__init__.discover()`: built-ins from `BUILTIN_MODULES`, then custom dirs
  (`custom/`, `$ARTEXNX_BOUNTY_IMPORTERS`, `--importers-dir`); `_*.py` skipped;
  name clashes with built-ins are refused.
- Importers only return `Program`/`ScopeItem` data. ALL mapping goes through
  `base.normalise()`, and ALL writing through `output.py`. Don't map scope inside
  an importer.
- Safety: `normalise()` must never widen scope. Non-network → skipped; untyped
  in-scope → skipped unless `--guess-untyped`; exact in-scope hosts pinned as
  `https://host`, because a bare host rule matches subdomains in `harness/scope.py`.
- Output is a bare `artexnx-target` JSON (`graph.import_target` /
  `storage.read_bundle` v1 path) + a scope list in the `_parse_scope_list` format.
- `custom/` is git-ignored except README + `_example.py`. Output dirs
  `bounty-export/`, `hackerone-export/` are git-ignored (real engagement data).
