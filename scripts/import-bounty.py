#!/usr/bin/env python3
"""
Export bug-bounty program scopes into ARTEX-NX import files.

    python3 scripts/import-bounty.py --list-importers
    python3 scripts/import-bounty.py hackerone --list
    python3 scripts/import-bounty.py intigriti --handle acme
    python3 scripts/import-bounty.py bounty-targets-data --platform bugcrowd --list
    python3 scripts/import-bounty.py file scope.csv burp-config.json --name "Acme Corp"

Built-in importers: hackerone, intigriti, yeswehack, bugcrowd (experimental),
bounty-targets-data, file (CSV / Burp / text). Custom importers are loaded from
scripts/bounty_importers/custom/, $ARTEXNX_BOUNTY_IMPORTERS and --importers-dir.

Full docs, including how to write your own importer: docs/BOUNTY-IMPORT.md

ANONYMITY NOTE (RULE 0): this code holds no real program data or credentials.
The files it WRITES do — treat them as engagement data, keep them out of git.
Stdlib only.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bounty_importers.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
