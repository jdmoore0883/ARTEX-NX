"""HackerOne — official Hacker API (api.hackerone.com), HTTP Basic with an API
token (identifier + value). Covers every program your account can see,
including private invites."""

from __future__ import annotations

import os
import urllib.parse

from .base import Http, Importer, ImporterError, Program, ScopeItem

API = "https://api.hackerone.com"


class HackerOne(Importer):
    name = "hackerone"
    aliases = ("h1",)
    title = "HackerOne"
    description = "HackerOne Hacker API (official; API token; private programs included)"
    official = True
    needs_credentials = True

    def add_arguments(self, p):
        p.add_argument("--user", default=os.environ.get("H1_API_USERNAME", ""),
                       help="API token identifier (or env H1_API_USERNAME)")
        p.add_argument("--token", default=os.environ.get("H1_API_TOKEN", ""),
                       help="API token value (or env H1_API_TOKEN)")

    def setup(self, args):
        super().setup(args)
        if not args.user or not args.token:
            raise ImporterError("provide credentials via H1_API_USERNAME/H1_API_TOKEN "
                                "or --user/--token (HackerOne -> Settings -> API Token)")
        import base64
        auth = base64.b64encode(f"{args.user}:{args.token}".encode()).decode()
        # structured_scopes is limited to ~50 req/min -> 1.2s between requests
        self.http = Http({"Authorization": f"Basic {auth}"}, throttle=1.2,
                         hint="check H1_API_USERNAME / H1_API_TOKEN (identifier and value)")

    def _paginate(self, path: str):
        sep = "&" if "?" in path else "?"
        url = f"{API}{path}{sep}page[size]=100"
        while url:
            page = self.http.get_json(url)
            yield from page.get("data", [])
            url = (page.get("links") or {}).get("next")
            if url and url.startswith("/"):
                url = API + url

    def list_programs(self):
        out = []
        for p in self._paginate("/v1/hackers/programs"):
            a = p.get("attributes", {})
            handle = a.get("handle", "")
            if not handle:
                continue
            sub = a.get("submission_state", "")
            out.append(Program(handle=handle, name=a.get("name") or handle,
                               platform=self.name,
                               url=f"https://hackerone.com/{handle}",
                               open=(sub == "open") if sub else None, state=sub))
        return out

    def fetch_scope(self, program):
        items = []
        path = f"/v1/hackers/programs/{urllib.parse.quote(program.handle)}/structured_scopes"
        for it in self._paginate(path):
            a = it.get("attributes", {}) if isinstance(it, dict) else {}
            items.append(ScopeItem(
                identifier=str(a.get("asset_identifier", "")),
                asset_type=str(a.get("asset_type", "")),
                in_scope=bool(a.get("eligible_for_submission", True)),
                note=str(a.get("instruction") or "")[:200]))
        return items
