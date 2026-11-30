"""bounty-targets-data — public program scopes from several platforms, from the
community dataset at github.com/arkadiyt/bounty-targets-data (updated ~hourly).

No credentials. Public programs ONLY — private/invite programs are not in it.
Pick the platform(s) with --platform; --source can point at a local copy (a
directory holding the *_data.json files, or one such file) for offline use.
"""

from __future__ import annotations

import json
import os

from .base import Http, Importer, ImporterError, Program, ScopeItem, slug

RAW = "https://raw.githubusercontent.com/arkadiyt/bounty-targets-data/{branch}/data/{file}"
# Platforms the dataset currently publishes (fetched by default).
PLATFORMS = ("hackerone", "bugcrowd", "intigriti", "yeswehack")
# Platforms the dataset used to publish but has since dropped. Still accepted
# by --platform (e.g. for an old --source copy); a missing file is skipped.
LEGACY_PLATFORMS = ("hackenproof", "federacy")
ALL_PLATFORMS = PLATFORMS + LEGACY_PLATFORMS
ID_KEYS = ("asset_identifier", "endpoint", "target", "uri", "name")
TYPE_KEYS = ("asset_type", "type", "category")


def _ident(t: dict) -> str:
    for k in ID_KEYS:
        if t.get(k):
            return str(t[k])
    return ""


def _type(t: dict) -> str:
    for k in TYPE_KEYS:
        if t.get(k):
            return str(t[k])
    return ""


def _open(p: dict):
    if "submission_state" in p:
        return p["submission_state"] == "open"
    if "disabled" in p:
        return not p["disabled"]
    if "archived" in p:
        return not p["archived"]
    status = p.get("status")
    if isinstance(status, str) and status:
        return status.lower() == "open"
    return None


class BountyTargetsData(Importer):
    name = "bounty-targets-data"
    aliases = ("btd",)
    title = "bounty-targets-data"
    description = ("Public scopes for HackerOne/Bugcrowd/Intigriti/YesWeHack "
                   "(no credentials; public programs only)")
    official = False

    def add_arguments(self, p):
        p.add_argument("--platform", action="append", default=[], choices=ALL_PLATFORMS,
                       help="dataset platform(s) to read (repeatable; default: "
                            + ", ".join(PLATFORMS) + ")")
        p.add_argument("--source", default="",
                       help="local directory or *_data.json file instead of downloading")
        p.add_argument("--branch", default="main", help="dataset git branch (default main)")
        p.add_argument("--bounty-only", action="store_true",
                       help="only programs that pay bounties (where the dataset says so)")

    def setup(self, args):
        super().setup(args)
        self.http = Http(throttle=0.2)
        if not args.handle and not args.list:
            self.warn("no --handle given: this exports EVERY public program on the "
                      "selected platform(s) (thousands of files). Use --list first, "
                      "then --handle to pick programs.")

    def _load(self, platform: str):
        fname = f"{platform}_data.json"
        src = self.args.source
        if src:
            if os.path.isdir(src):
                path = os.path.join(src, fname)
            else:
                # a single file: use it for its own platform (by file name), or
                # for the one --platform given
                named = os.path.basename(src).split("_data", 1)[0]
                mine = named == platform if named in ALL_PLATFORMS else \
                    self.args.platform == [platform]
                if not mine:
                    return None
                path = src
            if not os.path.isfile(path):
                self.warn(f"{path} not found; skipping {platform}")
                return None
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        url = RAW.format(branch=self.args.branch, file=fname)
        try:
            raw = self.http.get_bytes(url)
        except ImporterError as e:
            if e.status != 404:
                raise
            raw = None
            if self.args.branch == "main":
                try:
                    raw = self.http.get_bytes(RAW.format(branch="master", file=fname))
                except ImporterError as e2:
                    if e2.status != 404:
                        raise
            if raw is None:
                # The dataset drops platforms from time to time (HackenProof and
                # Federacy are gone). Skip it rather than failing the whole fetch.
                self.warn(f"{fname} is not in the dataset ({url} returned 404); "
                          f"skipping {platform}. The dataset may no longer "
                          f"publish this platform.")
                return None
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ImporterError(f"{fname} is not valid JSON — dataset format changed?")

    def list_programs(self):
        out = []
        for platform in (self.args.platform or PLATFORMS):
            data = self._load(platform)
            if not isinstance(data, list):
                continue
            for p in data:
                if not isinstance(p, dict):
                    continue
                if self.args.bounty_only:
                    pays = p.get("offers_bounties", p.get("offers_awards"))
                    if pays is None and "max_bounty" in p:
                        pays = bool(p.get("max_bounty"))
                    if pays is False:
                        continue
                url = str(p.get("url") or "")
                handle = (p.get("handle") or p.get("slug")
                          or (url.rstrip("/").rsplit("/", 1)[-1] if url else "")
                          or slug(p.get("name", "")))
                targets = p.get("targets") or {}
                scope = [ScopeItem(_ident(t), _type(t),
                                   t.get("eligible_for_submission", True) is not False,
                                   str(t.get("instruction") or "")[:200])
                         for t in targets.get("in_scope", []) or [] if isinstance(t, dict)]
                scope += [ScopeItem(_ident(t), _type(t), False)
                          for t in targets.get("out_of_scope", []) or [] if isinstance(t, dict)]
                out.append(Program(handle=f"{platform}-{handle}",
                                   name=p.get("name") or handle, platform=platform,
                                   url=url, open=_open(p), scope=scope,
                                   aliases=[str(handle)]))
        return out
