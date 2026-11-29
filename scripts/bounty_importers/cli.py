"""
Command-line driver shared by every importer:

    python3 scripts/import-bounty.py --list-importers
    python3 scripts/import-bounty.py <importer> [common options] [importer options]

Common options (every importer):
    --out DIR          output directory (default ./bounty-export/<importer>)
    --handle H         only this program (handle or name; repeatable)
    --only-open        only programs that accept submissions
    --list             list programs and exit; nothing written
    --guess-untyped    also import in-scope items whose type is unknown/"other"
                       when they parse as a host/URL/IP (review the result!)
    --bare-hosts       don't pin exact in-scope hosts to https://host
                       (a bare host rule in ARTEX-NX also matches subdomains)
"""

from __future__ import annotations

import argparse
import os
import sys

from . import custom_dirs, discover
from .base import ImporterError, normalise
from .output import write_index, write_program


def _pre_parse_dirs(argv: list) -> list:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--importers-dir", action="append", default=[])
    known, _ = pre.parse_known_args(argv)
    return known.importers_dir


def build_parser(registry: dict) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="import-bounty.py",
        description="Export bug-bounty program scopes into ARTEX-NX import files.",
        epilog="See docs/BOUNTY-IMPORT.md. Run '<importer> -h' for importer options.")
    ap.add_argument("--importers-dir", action="append", default=[], metavar="DIR",
                    help="extra directory of custom importers (repeatable; also "
                         "$ARTEXNX_BOUNTY_IMPORTERS)")
    ap.add_argument("--list-importers", action="store_true",
                    help="list available importers and exit")
    sub = ap.add_subparsers(dest="importer", metavar="<importer>")
    for name, cls in registry.items():
        imp = cls()
        tag = "" if cls.official else " [unofficial]"
        sp = sub.add_parser(name, aliases=list(cls.aliases),
                            help=(cls.description or cls.title) + tag,
                            description=(cls.__module__ and
                                         (sys.modules[cls.__module__].__doc__ or "")).strip()
                            or cls.description,
                            formatter_class=argparse.RawDescriptionHelpFormatter)
        g = sp.add_argument_group("common options")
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
        imp.add_arguments(sp.add_argument_group(f"{cls.title or name} options"))
        sp.set_defaults(_importer_cls=cls, _importer_name=name)
    return ap


def print_importers(registry: dict, extra_dirs: list | None = None) -> None:
    print(f"{'importer':22} {'aliases':10} {'source':10} description")
    for name, cls in registry.items():
        src = "built-in" if getattr(cls, "_source", "") == "built-in" else "custom"
        tag = "" if cls.official else " [unofficial]"
        print(f"{name:22} {','.join(cls.aliases):10} {src:10} {cls.description}{tag}")
    print("\ncustom importer dirs searched:")
    for d in custom_dirs(extra_dirs):
        print(f"  {d}{'' if os.path.isdir(d) else '  (missing)'}")


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    registry = discover(_pre_parse_dirs(argv))
    ap = build_parser(registry)
    args = ap.parse_args(argv)

    if args.list_importers or not getattr(args, "importer", None):
        print_importers(registry, args.importers_dir)
        if not args.list_importers:
            sys.stderr.write("\nusage: import-bounty.py <importer> [options]  (-h for help)\n")
            return 2
        return 0

    cls, name = args._importer_cls, args._importer_name
    imp = cls()
    title = cls.title or name
    try:
        imp.setup(args)
        programs = imp.list_programs()
    except ImporterError as e:
        sys.stderr.write(f"error: {name}: {e}\n")
        return 1
    except NotImplementedError as e:
        sys.stderr.write(f"error: {name}: importer is incomplete — {e}\n")
        return 1

    if args.handle:
        wanted = {h.lower() for h in args.handle}
        programs = [p for p in programs
                    if {p.handle.lower(), (p.name or "").lower(),
                        *(a.lower() for a in p.aliases)} & wanted]
    if args.only_open:
        unknown = sum(1 for p in programs if p.open is None)
        if unknown:
            sys.stderr.write(f"note: {unknown} program(s) have unknown status and are "
                             "dropped by --only-open\n")
        programs = [p for p in programs if p.open is True]

    if args.list or not programs:
        for p in programs:
            state = p.state or {True: "open", False: "closed", None: "?"}[p.open]
            print(f"{p.handle:40} {state:10} {p.name}")
        if not programs:
            sys.stderr.write("no matching programs.\n")
        return 0

    out = args.out or os.path.join(".", "bounty-export", name)
    os.makedirs(out, exist_ok=True)
    index, total_in, total_ex, failed = [], 0, 0, 0
    for p in programs:
        sys.stderr.write(f"• {p.handle} … ")
        sys.stderr.flush()
        try:
            items = imp.fetch_scope(p)
        except Exception as e:  # noqa: BLE001 — one bad program must not stop the run
            failed += 1
            msg = str(e) if isinstance(e, ImporterError) else f"{type(e).__name__}: {e}"
            sys.stderr.write(f"skip ({msg})\n")
            index.append(f"- **{p.name}** (`{p.handle}`): error — {msg}")
            continue
        n = normalise(items, guess_untyped=args.guess_untyped, bare_hosts=args.bare_hosts)
        skipped = list(p.raw.get("pre_skipped", [])) + n.skipped
        inc = sum(1 for k, _ in n.entries if k == "include")
        exc = len(n.entries) - inc
        total_in += inc
        total_ex += exc
        stem = write_program(out, name, title, p, n.entries, skipped)
        extra = f", {len(skipped)} not imported" if skipped else ""
        sys.stderr.write(f"{inc} in / {exc} out{extra}\n")
        if not inc:
            sys.stderr.write("    note: no include rules — the target would have an empty "
                             "scope; see the comments in the .scope.txt\n")
        index.append(f"- **{p.name}** (`{p.handle}`): {inc} include, {exc} exclude{extra} — "
                     f"`{stem}.target.json`, `{stem}.scope.txt`")

    write_index(out, title, index, total_in, total_ex, len(programs))
    sys.stderr.write(f"\nDone. {len(programs) - failed}/{len(programs)} program(s) → {out}\n"
                     "Import a target: WebUI → Targets → Import → <file>.target.json\n"
                     "These files hold real engagement data — keep them out of the repo.\n")
    return 1 if failed and failed == len(programs) else 0
