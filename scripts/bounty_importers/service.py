"""
Programmatic API over the bounty importers, shared by the CLI (cli.py) and the
WebUI (webui/app.py "Bounty" tab), so both behave exactly the same.

  * importer_fields(cls)       — form fields derived from the importer's own
                                 add_arguments(); custom importers get a WebUI
                                 form with no extra code.
  * make_namespace(...)        — build the argparse-style args an importer's
                                 setup() expects, from saved/form values.
  * filter_programs(...)       — --handle / --only-open filtering.
  * export_programs(...)       — fetch scope, normalise(), write the files.
  * list_exports / export_path / delete_export — the export folder
                                 (<root>/<importer>/<stem>.{target.json,scope.txt}).
  * load_config / save_config  — WebUI per-importer settings (JSON, mode 600:
                                 it can hold API tokens).

Stdlib only. Importers still only return data; all mapping stays in
base.normalise() and all writing in output.py.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re

from .base import ImporterError, Program, normalise
from .output import write_index, write_program

# Options every importer gets from the framework (see add_common_options).
COMMON_DESTS = ("out", "handle", "only_open", "list", "guess_untyped", "bare_hosts")
# Common options the WebUI saves per importer.
COMMON_SAVED = ("only_open", "guess_untyped", "bare_hosts")

_SECRET_RE = re.compile(r"(token|cookie|passw|secret|api_?key|credential)", re.IGNORECASE)
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
EXPORT_SUFFIXES = (".target.json", ".scope.txt")


# --------------------------------------------------------------------------- #
#  Parser / form fields
# --------------------------------------------------------------------------- #
def add_common_options(g, name: str) -> None:
    g.add_argument("--out", default="", help=f"output dir (default ./bounty-export/{name})")
    g.add_argument("--handle", action="append", default=[],
                   help="only this program handle or name (repeatable)")
    g.add_argument("--only-open", action="store_true",
                   help="only programs accepting submissions")
    g.add_argument("--list", action="store_true",
                   help="list programs and exit (no files written)")
    g.add_argument("--guess-untyped", action="store_true",
                   help="import untyped/'other' in-scope items that parse as host/URL/IP")
    g.add_argument("--bare-hosts", action="store_true",
                   help="keep exact hosts bare (NB: bare host rules match subdomains)")


def importer_parser(cls, name: str):
    """Return (parser, importer_specific_actions) for one importer."""
    p = argparse.ArgumentParser(prog=name, add_help=False)
    add_common_options(p.add_argument_group("common options"), name)
    before = {id(a) for a in p._actions}
    cls().add_arguments(p.add_argument_group(f"{cls.title or name} options"))
    return p, [a for a in p._actions if id(a) not in before]


def _is_secret(cls, a) -> bool:
    declared = tuple(getattr(cls, "secret_args", ()) or ())
    return a.dest in declared if declared else bool(_SECRET_RE.search(a.dest))


def _is_upload(cls, a) -> bool:
    declared = tuple(getattr(cls, "upload_args", ()) or ())
    if declared:
        return a.dest in declared
    return (not a.option_strings and a.nargs in ("+", "*")
            and "FILE" in str(a.metavar or "").upper())


def _field(cls, a) -> dict:
    secret = _is_secret(cls, a)
    if isinstance(a, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        kind = "bool"
    elif _is_upload(cls, a):
        kind = "files"
    elif isinstance(a, argparse._AppendAction) or a.nargs in ("+", "*"):
        kind = "multi" if a.choices else "list"
    elif a.choices:
        kind = "choice"
    else:
        kind = "text"
    longest = max(a.option_strings, key=len) if a.option_strings else a.dest
    default = a.default
    return {
        "dest": a.dest, "option": longest, "kind": kind, "secret": secret,
        "help": (a.help or "") if a.help is not argparse.SUPPRESS else "",
        "choices": [str(c) for c in a.choices] if a.choices else None,
        "required": bool(a.required or (not a.option_strings and a.nargs == "+")),
        # never expose a secret's default (it is usually an env var's value)
        "default": None if secret else (list(default) if isinstance(default, list)
                                        else default),
        "default_set": bool(default) if secret else None,
    }


def importer_fields(cls, name: str) -> list:
    _p, own = importer_parser(cls, name)
    return [_field(cls, a) for a in own if a.dest != "help"]


def _split(v) -> list:
    if isinstance(v, (list, tuple)):
        items = [str(x) for x in v]
    else:
        items = re.split(r"[\n,]+", str(v or ""))
    return [x.strip() for x in items if str(x).strip()]


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "on", "yes", "y")


def _coerce(cls, a, value):
    f = _field(cls, a)
    kind = f["kind"]
    if kind == "bool":
        b = _truthy(value)
        return (not b) if isinstance(a, argparse._StoreFalseAction) else b
    if kind in ("list", "multi"):
        vals = _split(value)
        if a.choices:
            bad = [v for v in vals if v not in [str(c) for c in a.choices]]
            if bad:
                raise ImporterError(f"{f['option']}: invalid value(s) {bad}; "
                                    f"choose from {f['choices']}")
        return [a.type(v) for v in vals] if a.type else vals
    value = str(value).strip()
    if a.choices and value not in [str(c) for c in a.choices]:
        raise ImporterError(f"{f['option']}: '{value}' is not one of {f['choices']}")
    if a.type:
        try:
            return a.type(value)
        except (TypeError, ValueError) as e:
            raise ImporterError(f"{f['option']}: {e}")
    return value


def clean_options(cls, name: str, options: dict) -> dict:
    """Validate {dest: value} for storage: bools as bool, lists as list[str],
    everything else as str. Unknown dests and upload fields are dropped.
    Raises ImporterError on an invalid choice/type."""
    _p, own = importer_parser(cls, name)
    out = {}
    for a in own:
        if a.dest == "help" or a.dest not in options:
            continue
        f = _field(cls, a)
        v = options[a.dest]
        if f["kind"] == "files":
            continue
        if f["kind"] == "bool":
            out[a.dest] = _truthy(v)
        elif f["kind"] in ("list", "multi"):
            vals = _split(v)
            _coerce(cls, a, vals)
            out[a.dest] = vals
        else:
            v = str(v if v is not None else "").strip()
            if v:
                _coerce(cls, a, v)
            out[a.dest] = v
    return out


def make_namespace(cls, name: str, options: dict | None = None,
                   common: dict | None = None, uploads: dict | None = None,
                   *, handles: list | None = None, list_only: bool = False,
                   out: str = "") -> argparse.Namespace:
    """Build the args an importer's setup() expects.

    options : {dest: value} for importer-specific fields. Bools are set even when
              False; any other empty value keeps the parser default (so env-var
              credentials keep working when nothing was saved).
    uploads : {dest: [local paths]} for 'files' fields.
    """
    options, common, uploads = options or {}, common or {}, uploads or {}
    p, own = importer_parser(cls, name)
    ns = argparse.Namespace()
    for a in p._actions:
        if a.dest != "help" and a.default is not argparse.SUPPRESS:
            setattr(ns, a.dest, copy.copy(a.default))
    for a in own:
        if a.dest == "help":
            continue
        f = _field(cls, a)
        if f["kind"] == "files":
            paths = list(uploads.get(a.dest) or [])
            if f["required"] and not paths:
                raise ImporterError(f"upload at least one file for {f['option']}")
            setattr(ns, a.dest, paths)
            continue
        if a.dest not in options:
            continue
        v = options[a.dest]
        if f["kind"] != "bool" and (v is None or v == "" or v == []):
            continue
        setattr(ns, a.dest, _coerce(cls, a, v))
    ns.out = out
    ns.handle = _split(handles or [])
    ns.only_open = _truthy(common.get("only_open"))
    ns.guess_untyped = _truthy(common.get("guess_untyped"))
    ns.bare_hosts = _truthy(common.get("bare_hosts"))
    ns.list = bool(list_only)
    ns.importers_dir = []
    ns._importer_cls, ns._importer_name = cls, name
    return ns


# --------------------------------------------------------------------------- #
#  Running
# --------------------------------------------------------------------------- #
def filter_programs(programs: list, handles: list | None, only_open: bool):
    """Apply --handle / --only-open. Returns (programs, n_dropped_unknown_status)."""
    if handles:
        wanted = {h.lower() for h in handles}
        programs = [p for p in programs
                    if {p.handle.lower(), (p.name or "").lower(),
                        *(a.lower() for a in p.aliases)} & wanted]
    unknown = 0
    if only_open:
        unknown = sum(1 for p in programs if p.open is None)
        programs = [p for p in programs if p.open is True]
    return programs, unknown


def program_state(p: Program) -> str:
    return p.state or {True: "open", False: "closed", None: "?"}[p.open]


def program_dict(p: Program) -> dict:
    return {"handle": p.handle, "name": p.name, "platform": p.platform, "url": p.url,
            "open": p.open, "state": program_state(p), "aliases": list(p.aliases)}


def export_programs(imp, name: str, title: str, programs: list, out_dir: str, *,
                    guess_untyped: bool = False, bare_hosts: bool = False,
                    progress=None) -> dict:
    """Fetch, normalise and write every program. One failing program never stops
    the run. progress(msg) is called with short status lines."""
    say = progress or (lambda _m: None)
    os.makedirs(out_dir, exist_ok=True)
    index, results, total_in, total_ex, failed = [], [], 0, 0, 0
    for p in programs:
        try:
            items = imp.fetch_scope(p)
        except Exception as e:  # noqa: BLE001 — one bad program must not stop the run
            failed += 1
            msg = str(e) if isinstance(e, ImporterError) else f"{type(e).__name__}: {e}"
            say(f"{p.handle}: skip ({msg})")
            index.append(f"- **{p.name}** (`{p.handle}`): error — {msg}")
            results.append({"handle": p.handle, "name": p.name, "stem": "",
                            "include": 0, "exclude": 0, "not_imported": 0, "error": msg})
            continue
        n = normalise(items, guess_untyped=guess_untyped, bare_hosts=bare_hosts)
        skipped = list(p.raw.get("pre_skipped", [])) + n.skipped
        inc = sum(1 for k, _ in n.entries if k == "include")
        exc = len(n.entries) - inc
        total_in += inc
        total_ex += exc
        stem = write_program(out_dir, name, title, p, n.entries, skipped)
        extra = f", {len(skipped)} not imported" if skipped else ""
        say(f"{p.handle}: {inc} in / {exc} out{extra}"
            + ("" if inc else " — no include rules; see the .scope.txt comments"))
        index.append(f"- **{p.name}** (`{p.handle}`): {inc} include, {exc} exclude{extra} — "
                     f"`{stem}.target.json`, `{stem}.scope.txt`")
        results.append({"handle": p.handle, "name": p.name, "stem": stem, "include": inc,
                        "exclude": exc, "not_imported": len(skipped), "error": ""})
    write_index(out_dir, title, index, total_in, total_ex, len(programs))
    return {"out_dir": out_dir, "results": results, "total_include": total_in,
            "total_exclude": total_ex, "failed": failed, "programs": len(programs)}


# --------------------------------------------------------------------------- #
#  Export folder
# --------------------------------------------------------------------------- #
def safe_name(s: str) -> bool:
    return bool(s) and bool(_SAFE_NAME.match(s)) and ".." not in s


def _within(root: str, path: str) -> bool:
    root = os.path.realpath(root)
    return os.path.realpath(path).startswith(root + os.sep)


def _summary(dirpath: str, stem: str) -> dict:
    tpath = os.path.join(dirpath, stem + ".target.json")
    spath = os.path.join(dirpath, stem + ".scope.txt")
    name, inc, exc, skipped = stem, 0, 0, 0
    try:
        with open(tpath, encoding="utf-8") as f:
            d = json.load(f)
        name = (d.get("company") or {}).get("name") or stem
        for s in d.get("scopes") or []:
            if s.get("kind") == "exclude":
                exc += 1
            else:
                inc += 1
    except (OSError, ValueError, AttributeError):
        pass
    if os.path.isfile(spath):
        try:
            with open(spath, encoding="utf-8", errors="replace") as f:
                skipped = sum(1 for ln in f if ln.startswith("#   ["))
        except OSError:
            pass
    return {"stem": stem, "name": name, "include": inc, "exclude": exc,
            "not_imported": skipped, "mtime": os.path.getmtime(tpath),
            "has_scope_txt": os.path.isfile(spath)}


def list_exports(root: str) -> list:
    """[{importer, stem, name, include, exclude, not_imported, mtime, ...}],
    newest first. Includes files written by the CLI into the same folder."""
    out = []
    if not os.path.isdir(root):
        return out
    for imp in sorted(os.listdir(root)):
        d = os.path.join(root, imp)
        if not os.path.isdir(d) or not safe_name(imp):
            continue
        for fn in sorted(os.listdir(d)):
            if fn.endswith(".target.json"):
                stem = fn[:-len(".target.json")]
                if safe_name(stem):
                    out.append({"importer": imp, **_summary(d, stem)})
    out.sort(key=lambda e: e["mtime"], reverse=True)
    return out


def export_path(root: str, importer: str, filename: str) -> str | None:
    """Path of one export file, or None if the name is unsafe or missing."""
    if not (safe_name(importer) and safe_name(filename)):
        return None
    if not (filename.endswith(EXPORT_SUFFIXES) or filename == "INDEX.md"):
        return None
    path = os.path.join(root, importer, filename)
    return path if _within(root, path) and os.path.isfile(path) else None


def delete_export(root: str, importer: str, stem: str) -> int:
    removed = 0
    for suf in EXPORT_SUFFIXES:
        path = export_path(root, importer, stem + suf)
        if path:
            os.remove(path)
            removed += 1
    return removed


# --------------------------------------------------------------------------- #
#  Saved per-importer settings (WebUI)
# --------------------------------------------------------------------------- #
def load_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def importer_config(cfg: dict, name: str) -> dict:
    c = cfg.get(name) if isinstance(cfg.get(name), dict) else {}
    return {"enabled": c.get("enabled", True) is not False,
            "options": dict(c.get("options") or {}),
            "common": {k: bool((c.get("common") or {}).get(k)) for k in COMMON_SAVED}}


def save_config(path: str, cfg: dict) -> None:
    """Atomic write, mode 600 (the file may hold API tokens / session cookies)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
