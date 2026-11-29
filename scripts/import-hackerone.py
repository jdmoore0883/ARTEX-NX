#!/usr/bin/env python3
"""
Export HackerOne program scopes into ARTEX-NX import files.

Uses HackerOne's official **Hacker API** (api.hackerone.com) — not scraping — to
read the programs your account is a member of and each program's *structured
scope* (in-scope / out-of-scope assets), then writes, per program:

  * <handle>.target.json  — a ready-to-import ARTEX-NX target (name + scope).
                            Import it from the WebUI: Targets -> Import.
  * <handle>.scope.txt    — a plain scope list for Targets -> a target ->
                            Scope -> "Import a list" (if you already made the target).
  * INDEX.md              — a summary of everything exported.

Authentication (HTTP Basic: API token identifier + value). Create a token at
your HackerOne API settings page, then provide it via environment variables
(preferred, so the secret never lands in your shell history or this repo):

    export H1_API_USERNAME='your-api-token-identifier'
    export H1_API_TOKEN='your-api-token-value'
    python3 scripts/import-hackerone.py --out ./hackerone-export

Or pass --user / --token on the command line.

ANONYMITY NOTE (ARTEX-NX RULE 0): this script is generic and contains no real
program/engagement data or credentials — those come from your account at
runtime. The files it WRITES do contain real program names and domains; treat
them as engagement data and keep them out of the source tree.

Stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.hackerone.com/v1/hackers"

# HackerOne asset types that are network-reachable and meaningful to ARTEX-NX.
# Everything else (mobile apps, source code, hardware, …) is listed as a comment
# in the scope file but not turned into a scannable scope rule.
NET_ASSET_TYPES = {"URL", "WILDCARD", "DOMAIN", "CIDR", "IP_ADDRESS", "API"}


# --------------------------------------------------------------------------- #
#  HTTP (HTTP Basic auth, JSON API, pagination, polite rate limiting)
# --------------------------------------------------------------------------- #
class H1Error(RuntimeError):
    pass


def _auth_header(user: str, token: str) -> str:
    raw = f"{user}:{token}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def api_get(url: str, auth: str, *, timeout: int = 60, retries: int = 4) -> dict:
    """GET a full URL (or API path) and return parsed JSON. Retries on HTTP 429
    (rate limit) using Retry-After."""
    if url.startswith("/"):
        url = "https://api.hackerone.com" + url
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={
            "Authorization": auth, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise H1Error("401 Unauthorized — check H1_API_USERNAME / "
                              "H1_API_TOKEN (the API token identifier and value).")
            if e.code == 429 and attempt < retries:
                wait = int(e.headers.get("Retry-After", "0") or 0) or (2 ** attempt)
                sys.stderr.write(f"  rate-limited; waiting {wait}s…\n")
                time.sleep(wait)
                continue
            body = e.read().decode(errors="replace")[:300]
            raise H1Error(f"HTTP {e.code} for {url}: {body}")
        except urllib.error.URLError as e:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise H1Error(f"network error for {url}: {e.reason}")
    raise H1Error(f"giving up on {url}")


def paginate(path: str, auth: str, *, page_size: int = 100, throttle: float = 1.2):
    """Yield every JSON-API data item across all pages, following links.next."""
    sep = "&" if "?" in path else "?"
    url = f"{path}{sep}page[size]={page_size}"
    while url:
        page = api_get(url, auth)
        for item in page.get("data", []):
            yield item
        url = (page.get("links") or {}).get("next")
        if url:
            time.sleep(throttle)   # structured_scopes is limited to 50 req/min


# --------------------------------------------------------------------------- #
#  Mapping HackerOne scope -> ARTEX-NX
# --------------------------------------------------------------------------- #
def scope_entries(scope_items: list) -> tuple[list, list]:
    """Turn structured_scope data items into (entries, skipped).

    entries: list of (kind, value) where kind is 'include'/'exclude'.
    skipped: list of (asset_type, identifier) for non-network assets.
    De-duplicates (kind, value)."""
    entries, skipped, seen = [], [], set()
    for it in scope_items:
        a = it.get("attributes", {}) if isinstance(it, dict) else {}
        atype = str(a.get("asset_type", "")).upper()
        ident = str(a.get("asset_identifier", "")).strip()
        if not ident:
            continue
        if atype not in NET_ASSET_TYPES:
            skipped.append((atype or "UNKNOWN", ident))
            continue
        kind = "include" if a.get("eligible_for_submission", True) else "exclude"
        key = (kind, ident)
        if key in seen:
            continue
        seen.add(key)
        entries.append((kind, ident))
    return entries, skipped


def scope_txt(program_name: str, handle: str, entries: list, skipped: list) -> str:
    """ARTEX-NX 'Import a list' scope file. Excludes are marked with 'exclude '."""
    lines = [f"# ARTEX-NX scope list — {program_name} ({handle})",
             f"# source: HackerOne structured scope",
             f"# {sum(1 for k, _ in entries if k == 'include')} include, "
             f"{sum(1 for k, _ in entries if k == 'exclude')} exclude",
             ""]
    for kind, value in entries:
        lines.append(value if kind == "include" else f"exclude {value}")
    if skipped:
        lines.append("")
        lines.append("# Non-network assets (not scannable by ARTEX-NX), for reference:")
        for atype, ident in skipped:
            lines.append(f"#   {atype}: {ident}")
    return "\n".join(lines) + "\n"


def target_json(program_name: str, handle: str, entries: list) -> str:
    """A bare 'artexnx-target' bundle importable via Targets -> Import. IDs are
    placeholders; ARTEX-NX remaps them on import."""
    now = time.time()
    cid = f"h1-{handle}"
    scopes = [{
        "id": f"{cid}-s{i}", "company_id": cid, "kind": kind, "value": value,
        "note": "imported from HackerOne", "created_at": now,
    } for i, (kind, value) in enumerate(entries)]
    bundle = {
        "format": "artexnx-target", "version": 1,
        "company": {"id": cid, "name": program_name, "client_name": program_name,
                    "logo_path": "", "logo_mime": "", "created_at": now},
        "scopes": scopes, "assets": [], "contacts": [], "contact_methods": [],
        "tasks": [], "intents": [], "facts": [], "findings": [],
        "traffic": [], "traces": [], "llm_calls": [], "retests": [], "anchors": [],
    }
    return json.dumps(bundle, indent=2) + "\n"


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-") or "program"


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #
def list_programs(auth: str) -> list:
    out = []
    for p in paginate(f"{API_BASE}/programs", auth):
        a = p.get("attributes", {})
        out.append({"handle": a.get("handle", ""), "name": a.get("name", ""),
                    "state": a.get("state", ""),
                    "submission_state": a.get("submission_state", "")})
    return [p for p in out if p["handle"]]


def program_scope(auth: str, handle: str) -> list:
    return list(paginate(f"{API_BASE}/programs/{urllib.parse.quote(handle)}/structured_scopes",
                         auth))


def main() -> int:
    ap = argparse.ArgumentParser(description="Export HackerOne scopes for ARTEX-NX.")
    ap.add_argument("--user", default=os.environ.get("H1_API_USERNAME", ""),
                    help="API token identifier (or env H1_API_USERNAME)")
    ap.add_argument("--token", default=os.environ.get("H1_API_TOKEN", ""),
                    help="API token value (or env H1_API_TOKEN)")
    ap.add_argument("--out", default="./hackerone-export", help="output directory")
    ap.add_argument("--handle", action="append", default=[],
                    help="only this program handle (repeatable); default = all your programs")
    ap.add_argument("--only-open", action="store_true",
                    help="only programs whose submission_state is 'open'")
    ap.add_argument("--list", action="store_true",
                    help="just list your programs and exit (no files written)")
    args = ap.parse_args()

    if not args.user or not args.token:
        sys.stderr.write("error: provide credentials via H1_API_USERNAME/H1_API_TOKEN "
                         "or --user/--token.\n")
        return 2
    auth = _auth_header(args.user, args.token)

    try:
        programs = list_programs(auth)
    except H1Error as e:
        sys.stderr.write(f"error: {e}\n")
        return 1

    if args.handle:
        wanted = {h.lower() for h in args.handle}
        programs = [p for p in programs if p["handle"].lower() in wanted]
    if args.only_open:
        programs = [p for p in programs if p["submission_state"] == "open"]

    if args.list or not programs:
        for p in programs:
            print(f"{p['handle']:30} {p['submission_state']:10} {p['name']}")
        if not programs:
            sys.stderr.write("no matching programs.\n")
        return 0

    os.makedirs(args.out, exist_ok=True)
    index = ["# HackerOne → ARTEX-NX export", ""]
    total_in = total_ex = 0
    for p in programs:
        handle, name = p["handle"], p["name"] or p["handle"]
        sys.stderr.write(f"• {handle} … ")
        sys.stderr.flush()
        try:
            items = program_scope(auth, handle)
        except H1Error as e:
            sys.stderr.write(f"skip ({e})\n")
            index.append(f"- **{name}** (`{handle}`): error — {e}")
            continue
        entries, skipped = scope_entries(items)
        inc = sum(1 for k, _ in entries if k == "include")
        exc = sum(1 for k, _ in entries if k == "exclude")
        total_in += inc
        total_ex += exc
        slug = _slug(handle)
        with open(os.path.join(args.out, f"{slug}.scope.txt"), "w") as f:
            f.write(scope_txt(name, handle, entries, skipped))
        with open(os.path.join(args.out, f"{slug}.target.json"), "w") as f:
            f.write(target_json(name, handle, entries))
        sys.stderr.write(f"{inc} in / {exc} out"
                         + (f", {len(skipped)} non-network" if skipped else "") + "\n")
        index.append(f"- **{name}** (`{handle}`): {inc} include, {exc} exclude"
                     f"{f', {len(skipped)} non-network' if skipped else ''} — "
                     f"`{slug}.target.json`, `{slug}.scope.txt`")

    with open(os.path.join(args.out, "INDEX.md"), "w") as f:
        f.write("\n".join(index) + f"\n\nTotal: {total_in} include, {total_ex} "
                f"exclude across {len(programs)} program(s).\n")
    sys.stderr.write(f"\nDone. {len(programs)} program(s) → {args.out}\n"
                     f"Import a target: WebUI → Targets → Import → <handle>.target.json\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
