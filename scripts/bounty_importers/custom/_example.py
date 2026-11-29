"""
TEMPLATE for a custom ARTEX-NX bounty importer.

Files starting with "_" are NOT loaded. To use this:

    cp scripts/bounty_importers/custom/_example.py \\
       scripts/bounty_importers/custom/acmebounty.py
    # edit it, then:
    python3 scripts/import-bounty.py --list-importers
    python3 scripts/import-bounty.py acmebounty --list

Everything here is a placeholder (RULE 0): "Acme Bounty", api.acme.test, etc.
Full guide: docs/BOUNTY-IMPORT.md ("Writing a custom importer").
"""

from __future__ import annotations

import os
import urllib.parse

# The scripts/ dir is on sys.path when run via scripts/import-bounty.py, so a
# custom importer anywhere on disk can import the shared base like this:
from bounty_importers.base import Http, Importer, ImporterError, Program, ScopeItem

API = "https://api.acme.test/v1"


class AcmeBounty(Importer):
    # --- identity ------------------------------------------------------- #
    name = "acmebounty"                  # sub-command: lowercase, digits, '-'
    aliases = ("acme",)                  # optional extra names
    title = "Acme Bounty"                # shown in output files
    description = "Acme Bounty platform API (example)"
    official = True                      # False if you use undocumented endpoints
    needs_credentials = True
    # WebUI only (optional): which options are secrets (password field, never
    # echoed back). By default any dest containing "token"/"cookie"/... is.
    secret_args = ("token",)

    # --- CLI options ---------------------------------------------------- #
    def add_arguments(self, p):
        # Read secrets from env by default so they stay out of shell history.
        p.add_argument("--token", default=os.environ.get("ACME_BOUNTY_TOKEN", ""),
                       help="API token (or env ACME_BOUNTY_TOKEN)")

    # --- validate + build an HTTP client --------------------------------- #
    def setup(self, args):
        super().setup(args)                       # stores args on self.args
        if not args.token:
            raise ImporterError("set ACME_BOUNTY_TOKEN or pass --token")
        self.http = Http({"Authorization": f"Bearer {args.token}"},
                         throttle=1.0,             # seconds between requests
                         hint="check ACME_BOUNTY_TOKEN")

    # --- 1. which programs? --------------------------------------------- #
    def list_programs(self):
        data = self.http.get_json(f"{API}/programs")
        return [Program(handle=p["slug"],
                        name=p.get("name") or p["slug"],
                        platform=self.name,
                        url=p.get("url", ""),
                        open=p.get("status") == "open")   # None if unknown
                for p in data.get("programs", [])]

    # --- 2. what is in scope? ------------------------------------------- #
    def fetch_scope(self, program):
        d = self.http.get_json(f"{API}/programs/{urllib.parse.quote(program.handle)}/scope")
        items = []
        for a in d.get("assets", []):
            items.append(ScopeItem(
                identifier=a["target"],          # "*.acme.test", "https://…", "192.0.2.0/24"
                asset_type=a.get("type", ""),    # platform label; framework classifies it
                in_scope=a.get("in_scope", True)))
        return items
