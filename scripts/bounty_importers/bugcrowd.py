"""Bugcrowd — EXPERIMENTAL, unofficial.

Bugcrowd's official API (api.bugcrowd.com) is for program owners, not
researchers. This importer reads the JSON behind researcher-facing program pages
(engagement listing -> target groups -> targets), the same data community tools
use. Those endpoints are undocumented and change; if this breaks, use the
`bounty-targets-data` importer (public programs) or export the scope by hand
and use the `file` importer.

Private programs need your logged-in session cookie (--cookie / BUGCROWD_COOKIE,
the value of the Cookie header from your browser). Check Bugcrowd's terms on
automated access before using it.
"""

from __future__ import annotations

import os
import urllib.parse

from .base import Http, Importer, ImporterError, Program, ScopeItem

WEB = "https://bugcrowd.com"


class Bugcrowd(Importer):
    name = "bugcrowd"
    aliases = ("bc",)
    title = "Bugcrowd"
    description = "Bugcrowd program pages (EXPERIMENTAL/unofficial; optional session cookie)"
    official = False

    def add_arguments(self, p):
        p.add_argument("--cookie", default=os.environ.get("BUGCROWD_COOKIE", ""),
                       help="browser Cookie header for private programs (or env BUGCROWD_COOKIE)")
        p.add_argument("--program", action="append", default=[], metavar="CODE",
                       help="program code/URL path (e.g. 'acme' or '/engagements/acme'); "
                            "skips the listing step. Repeatable.")

    def setup(self, args):
        super().setup(args)
        hdrs = {"Cookie": args.cookie} if args.cookie else {}
        self.http = Http(hdrs, throttle=1.0,
                         hint="session cookie missing/expired, or Bugcrowd changed its pages")

    def _path(self, code: str) -> str:
        code = code.strip()
        if code.startswith("http"):
            code = urllib.parse.urlparse(code).path
        return code if code.startswith("/") else f"/{code}"

    def list_programs(self):
        out = []
        if self.args.program:
            for code in self.args.program:
                path = self._path(code)
                handle = path.rstrip("/").rsplit("/", 1)[-1]
                out.append(Program(handle=handle, name=handle, platform=self.name,
                                   url=WEB + path, raw={"path": path}))
            return out
        page = 1
        while True:
            try:
                data = self.http.get_json(
                    f"{WEB}/engagements.json?category=bug_bounty&page={page}"
                    "&sort_by=promoted&sort_direction=desc")
            except ImporterError as e:
                raise ImporterError(f"{e} — Bugcrowd's listing endpoint may have changed; "
                                    "try --program CODE, or the bounty-targets-data importer")
            engagements = data.get("engagements", [])
            for e in engagements:
                path = e.get("briefUrl") or e.get("brief_url") or e.get("url") or ""
                if not path:
                    continue
                path = self._path(path)
                handle = path.rstrip("/").rsplit("/", 1)[-1]
                out.append(Program(handle=handle, name=e.get("name") or handle,
                                   platform=self.name, url=WEB + path, open=True,
                                   raw={"path": path}))
            meta = data.get("paginationMeta") or data.get("pagination_meta") or {}
            total = int(meta.get("totalCount") or meta.get("total_count") or 0)
            per = int(meta.get("limit") or len(engagements) or 1)
            if not engagements or page * per >= total:
                break
            page += 1
        return out

    def fetch_scope(self, program):
        path = program.raw.get("path") or self._path(program.handle)
        groups = self.http.get_json(f"{WEB}{path}/target_groups")
        items = []
        for g in groups.get("groups", []) or []:
            turl = g.get("targets_url")
            if not turl:
                continue
            in_scope = bool(g.get("in_scope", True))
            targets = self.http.get_json(turl if turl.startswith("http") else WEB + turl)
            for t in targets.get("targets", []) or []:
                ident = t.get("uri") or t.get("name") or ""
                items.append(ScopeItem(identifier=str(ident),
                                       asset_type=str(t.get("category") or ""),
                                       in_scope=in_scope))
        if not items:
            self.warn(f"{program.handle}: no targets parsed — page format may have changed")
        return items
