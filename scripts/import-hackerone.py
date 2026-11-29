#!/usr/bin/env python3
"""
Compatibility wrapper — the HackerOne importer is now one of several modular
importers. This is equivalent to:

    python3 scripts/import-bounty.py hackerone [options]

(default output dir kept as ./hackerone-export). See docs/BOUNTY-IMPORT.md.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bounty_importers.cli import main  # noqa: E402

if __name__ == "__main__":
    argv = sys.argv[1:]
    if not any(a == "--out" or a.startswith("--out=") for a in argv):
        argv += ["--out", "./hackerone-export"]
    sys.exit(main(["hackerone", *argv]))
