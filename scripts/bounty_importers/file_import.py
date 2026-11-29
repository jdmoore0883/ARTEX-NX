"""Generic file importer — for any platform without an API, or a scope you were
handed by a client. Accepts:

  * CSV  (.csv / .tsv) — e.g. HackerOne's "Download CSV" scope export, or any
    sheet with an identifier column. Recognised headers (case-insensitive):
      identifier : identifier, asset_identifier, asset, target, endpoint, uri,
                   url, host, domain, value, scope, name
      type       : asset_type, type, category, scope_type
      in/out     : eligible_for_submission, in_scope, inscope, kind, status, tier
                   (true/yes/1/in/include  vs  false/no/0/out/exclude/
                    "out of scope"/oos)
    With no header row: column 1 = identifier, column 2 (optional) = in/out.
  * Burp Suite project/user config JSON (.json) — target.scope.include/exclude,
    both simple ("prefix") and advanced ("host"/"file" regex) mode. Simple
    regexes are turned back into hosts/wildcards; complex ones are listed for
    manual review.
  * Plain text (.txt / anything else) — one entry per line, ARTEX-NX style:
    "#" comments, "exclude <value>" / "-value" for out-of-scope.

Each file becomes one program named after the file; with --name, all files are
merged into one program of that name.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re

from .base import Importer, ImporterError, Program, ScopeItem, slug

ID_COLS = ("identifier", "asset_identifier", "asset", "target", "endpoint", "uri",
           "url", "host", "domain", "value", "scope", "name")
TYPE_COLS = ("asset_type", "type", "category", "scope_type")
INOUT_COLS = ("eligible_for_submission", "in_scope", "inscope", "kind", "status", "tier")
TRUE = {"true", "yes", "y", "1", "in", "include", "included", "in scope", "in-scope",
        "inscope", "eligible", "open"}
FALSE = {"false", "no", "n", "0", "out", "exclude", "excluded", "out of scope",
         "out-of-scope", "outofscope", "oos", "ineligible"}
FILE_TYPE = "url"   # operator-supplied file: treat untyped lines as network assets


def _truth(v: str, default: bool) -> bool:
    v = (v or "").strip().lower()
    if v in TRUE:
        return True
    if v in FALSE or "out of scope" in v:
        return False
    return default


def parse_csv(text: str, default_in: bool = True) -> list:
    dialect = "excel-tab" if text.count("\t") > text.count(",") else "excel"
    rows = [r for r in csv.reader(io.StringIO(text), dialect=dialect) if any(c.strip() for c in r)]
    if not rows:
        return []
    head = [c.strip().lower() for c in rows[0]]

    def col(names):
        for n in names:
            if n in head:
                return head.index(n)
        return None

    i_id = col(ID_COLS)
    if i_id is None:                           # no header row
        return [ScopeItem(r[0].strip(), FILE_TYPE,
                          _truth(r[1], default_in) if len(r) > 1 else default_in)
                for r in rows if not r[0].strip().startswith("#")]
    i_ty, i_io = col(TYPE_COLS), col(INOUT_COLS)
    i_note = col(("instruction", "description", "note"))
    out = []
    for r in rows[1:]:
        # Called only within this iteration, so binding `r` late is fine.
        cell = lambda i: r[i].strip() if i is not None and i < len(r) else ""  # noqa: B023
        ident = cell(i_id)
        if not ident:
            continue
        out.append(ScopeItem(ident, cell(i_ty) or FILE_TYPE,
                             _truth(cell(i_io), default_in) if i_io is not None else default_in,
                             cell(i_note)[:200]))
    return out


_WILD_PREFIXES = (r"(.*\.)?", r"(.+\.)?", r"(.*\.)*", r".*\.", r".+\.", r".*", r"*.")


def burp_regex_to_host(rx: str):
    """'^.*\\.acme\\.test$' -> '*.acme.test'; None if too complex."""
    h = (rx or "").strip()
    h = h.removeprefix("^")
    h = h.removesuffix("$")
    wild = False
    for p in _WILD_PREFIXES:
        if h.startswith(p):
            h, wild = h[len(p):], True
            break
    h = h.replace(r"\.", ".").replace(r"\-", "-")
    if not h or re.search(r"[\\^$()\[\]{}|+?*]", h):
        return None
    return f"*.{h}" if wild else h


def burp_regex_to_path(rx: str):
    p = (rx or "").strip()
    p = p.removeprefix("^")
    p = p.removesuffix("$")
    if p in ("", ".*", "/.*", "/"):
        return ""
    p = p.removesuffix(".*")
    p = p.replace(r"\/", "/").replace(r"\.", ".").replace(r"\-", "-")
    if re.search(r"[\\^$()\[\]{}|+?*]", p):
        return None
    return p


def parse_burp(data: dict) -> tuple[list, list]:
    scope = ((data.get("target") or {}).get("scope")) or {}
    if not scope:
        raise ImporterError("JSON has no target.scope — not a Burp Suite config "
                            "(Burp: Project -> Project options -> Save, or Target -> Scope)")
    items, skipped = [], []
    for kind in ("include", "exclude"):
        for e in scope.get(kind, []) or []:
            label = e.get("prefix") or e.get("host") or "?"
            if e.get("enabled") is False:
                skipped.append(("burp", label, "disabled in Burp config"))
                continue
            if e.get("prefix"):
                items.append(ScopeItem(str(e["prefix"]), "url", kind == "include"))
                continue
            host = burp_regex_to_host(e.get("host", ""))
            path = burp_regex_to_path(e.get("file", ""))
            if host is None or path is None:
                skipped.append(("burp", label, "regex too complex to convert — add by hand"))
                continue
            items.append(ScopeItem(host + (path if path.startswith("/") or not path
                                           else "/" + path),
                                   "url", kind == "include"))
    return items, skipped


def parse_text(text: str) -> list:
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        in_scope, low = True, line.lower()
        if low.startswith(("exclude ", "exclude\t")):
            in_scope, line = False, line.split(None, 1)[1]
        elif low.startswith(("include ", "include\t")):
            line = line.split(None, 1)[1]
        for tok in re.split(r"[\s,]+", line):
            if not tok:
                continue
            tin = in_scope
            if tok[0] in "+-":
                tin, tok = tok[0] == "+", tok[1:]
            if tok:
                out.append(ScopeItem(tok, FILE_TYPE, tin))
    return out


class FileImport(Importer):
    name = "file"
    aliases = ("csv", "burp")
    title = "Scope file (CSV / Burp / text)"
    description = "Local CSV, Burp Suite scope config JSON, or plain-text scope list"
    official = True

    def add_arguments(self, p):
        p.add_argument("files", nargs="+", metavar="FILE", help="scope file(s)")
        p.add_argument("--name", default="",
                       help="program/target name (merges all files into one program)")
        p.add_argument("--default-kind", choices=("include", "exclude"), default="include",
                       help="kind for CSV rows without an in/out column (default include)")

    def setup(self, args):
        super().setup(args)
        for f in args.files:
            if not os.path.isfile(f):
                raise ImporterError(f"{f}: no such file")

    def _parse(self, path: str) -> tuple[list, list]:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
        ext = os.path.splitext(path)[1].lower()
        stripped = text.lstrip()
        if ext == ".json" or stripped.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError as e:
                raise ImporterError(f"{path}: invalid JSON ({e})")
            return parse_burp(data)
        if ext in (".csv", ".tsv"):
            return parse_csv(text, self.args.default_kind == "include"), []
        return parse_text(text), []

    def list_programs(self):
        progs = []
        for f in self.args.files:
            items, skipped = self._parse(f)
            name = os.path.splitext(os.path.basename(f))[0]
            progs.append(Program(handle=slug(name), name=name, platform=self.name,
                                 url="", open=True, scope=items,
                                 raw={"pre_skipped": skipped, "file": f}))
        if self.args.name and progs:
            merged = Program(handle=slug(self.args.name), name=self.args.name,
                             platform=self.name, open=True,
                             scope=[i for p in progs for i in p.scope],
                             raw={"pre_skipped": [s for p in progs
                                                  for s in p.raw["pre_skipped"]]})
            return [merged]
        return progs
