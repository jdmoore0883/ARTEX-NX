"""Intigriti — official Researcher API (api.intigriti.com/external/researcher),
Bearer personal access token. Covers every program your account can see.

Scope ("domains") entries carry a type (Url, Wildcard, IpRange, Android, iOS,
Device, Other) and a tier; tier "Out Of Scope" becomes an exclude rule.
Parsing is defensive because the API's envelope has changed between versions.
"""

from __future__ import annotations

import os
import urllib.parse

from .base import Http, Importer, ImporterError, Program, ScopeItem

API = "https://api.intigriti.com/external/researcher/v1"


def _val(x):
    """Intigriti wraps enums as {"id": n, "value": "Text"}."""
    if isinstance(x, dict):
        return str(x.get("value") or x.get("name") or x.get("id") or "")
    return str(x or "")


class Intigriti(Importer):
    name = "intigriti"
    title = "Intigriti"
    description = "Intigriti Researcher API (official; personal access token)"
    official = True
    needs_credentials = True

    def add_arguments(self, p):
        p.add_argument("--token", default=os.environ.get("INTIGRITI_TOKEN", ""),
                       help="personal access token (or env INTIGRITI_TOKEN)")

    def setup(self, args):
        super().setup(args)
        if not args.token:
            raise ImporterError("provide a token via INTIGRITI_TOKEN or --token "
                                "(Intigriti -> Settings -> Personal access tokens)")
        self.http = Http({"Authorization": f"Bearer {args.token}"}, throttle=0.5,
                         hint="check INTIGRITI_TOKEN (expired or missing scope?)")

    def list_programs(self):
        out, offset, limit = [], 0, 100
        while True:
            page = self.http.get_json(f"{API}/programs?limit={limit}&offset={offset}")
            recs = page.get("records", page if isinstance(page, list) else [])
            for r in recs:
                pid = r.get("id")
                handle = r.get("handle") or str(pid or "")
                if not pid or not handle:
                    continue
                status = _val(r.get("status"))
                link = (r.get("webLinks") or {}).get("detail", "")
                out.append(Program(handle=handle, name=r.get("name") or handle,
                                   platform=self.name, url=link,
                                   open=(status.lower() == "open") if status else None,
                                   state=status, raw={"id": pid}))
            offset += len(recs)
            total = page.get("maxCount") if isinstance(page, dict) else None
            if not recs or isinstance(page, list) or (total is not None and offset >= total):
                break
        return out

    def fetch_scope(self, program):
        d = self.http.get_json(f"{API}/programs/{urllib.parse.quote(str(program.raw['id']))}")
        domains = d.get("domains") or {}
        content = domains.get("content", []) if isinstance(domains, dict) else domains
        items = []
        for e in content or []:
            tier = _val(e.get("tier")).lower()
            items.append(ScopeItem(
                identifier=str(e.get("endpoint", "")),
                asset_type=_val(e.get("type")),
                in_scope="out of scope" not in tier,
                note=str(e.get("description") or "")[:200]))
        return items
