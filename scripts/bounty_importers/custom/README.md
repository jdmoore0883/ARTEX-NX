# Custom bounty importers

Drop your own importer modules (`*.py`) in this folder and they show up as
sub-commands of `scripts/import-bounty.py` automatically.

- Start from `_example.py` (copy it to a name **without** a leading `_`).
- Files starting with `_` are never loaded.
- Everything in this folder except this README and `_example.py` is
  **git-ignored**, because a private importer may contain internal URLs or
  endpoints (RULE 0). To share an importer with everyone, contribute it as a
  built-in instead (see the guide).
- Importers kept elsewhere: `--importers-dir DIR` (before the importer name) or
  `export ARTEXNX_BOUNTY_IMPORTERS=/path/a:/path/b`.

Full guide: [docs/BOUNTY-IMPORT.md](../../../docs/BOUNTY-IMPORT.md#writing-a-custom-importer)
