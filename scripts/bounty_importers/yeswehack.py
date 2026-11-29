"""YesWeHack — api.yeswehack.com (the JSON API behind the YesWeHack web app).

Public programs work without credentials. For private programs pass a token
(--token / YWH_TOKEN); it is sent as "Authorization: Bearer <token>". Check
YesWeHack's current terms and token options before automating with a token.

Out-of-scope is usually prose on YesWeHack; only entries that parse as a host,
URL or IP become exclude rules — the rest is listed for manual review.
"""

from __future__ import annotations

import os
import urllib.parse

from .base import Http, Importer, Program, ScopeItem

API = "https://api.yeswehack.com"


class YesWeHack(Importer):
    name = "yeswehack"
    aliases = ("ywh",)
    title = "YesWeHack"
    description = "YesWeHack API (public programs anonymously; token for private)"
    official = False

    def add_arguments(self, p):
        p.add_argument("--token", default=os.environ.get("YWH_TOKEN", ""),
                       help="optional bearer token for private programs (or env YWH_TOKEN)")

    def setup(self, args):
        super().setup(args)
        hdrs = {"Authorization": f"Bearer {args.token}"} if args.token else {}
        self.http = Http(hdrs, throttle=0.5,
                         hint="token rejected — refresh YWH_TOKEN, or omit it for public programs")

    def list_programs(self):
        out, page = [], 1
        while True:
            data = self.http.get_json(f"{API}/programs?page={page}&resultsPerPage=50")
            for p in data.get("items", []):
                slug_ = p.get("slug", "")
                if not slug_:
                    continue
                disabled = bool(p.get("disabled"))
                out.append(Program(handle=slug_, name=p.get("title") or slug_,
                                   platform=self.name,
                                   url=f"https://yeswehack.com/programs/{slug_}",
                                   open=not disabled,
                                   state="disabled" if disabled else
                                   ("public" if p.get("public") else "private")))
            pag = data.get("pagination") or {}
            if page >= int(pag.get("nb_pages") or 1):
                break
            page += 1
        return out

    def fetch_scope(self, program):
        d = self.http.get_json(f"{API}/programs/{urllib.parse.quote(program.handle)}")
        items = []
        for s in d.get("scopes", []) or []:
            if isinstance(s, dict):
                items.append(ScopeItem(identifier=str(s.get("scope", "")),
                                       asset_type=str(s.get("scope_type", "")),
                                       in_scope=True))
        for s in d.get("out_of_scope", []) or []:
            ident = s.get("scope", "") if isinstance(s, dict) else str(s)
            atype = s.get("scope_type", "") if isinstance(s, dict) else ""
            items.append(ScopeItem(identifier=str(ident), asset_type=str(atype),
                                   in_scope=False))
        return items
