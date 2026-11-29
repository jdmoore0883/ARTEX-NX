"""
Modular bug-bounty scope importers for ARTEX-NX.

Built-in importers live in this package (BUILTIN_MODULES). Custom importers are
discovered at runtime from:

  1. scripts/bounty_importers/custom/*.py     (git-ignored, except the example)
  2. every directory in $ARTEXNX_BOUNTY_IMPORTERS (os.pathsep-separated)
  3. every --importers-dir DIR given on the command line

A custom importer is any module-level subclass of base.Importer with a `name`.
Files whose name starts with "_" are not loaded (so _example.py is a template).
See docs/BOUNTY-IMPORT.md.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import re
import sys

from .base import Importer, ImporterError, Program, ScopeItem

__all__ = ["Importer", "ImporterError", "Program", "ScopeItem", "discover", "custom_dirs"]

BUILTIN_MODULES = ("hackerone", "intigriti", "yeswehack", "bugcrowd",
                   "bounty_targets_data", "file_import")

CUSTOM_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "custom")
ENV_VAR = "ARTEXNX_BOUNTY_IMPORTERS"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _importers_in(module, source: str) -> list:
    found = []
    for _n, obj in inspect.getmembers(module, inspect.isclass):
        if (issubclass(obj, Importer) and obj is not Importer
                and obj.__module__ == module.__name__ and getattr(obj, "name", "")):
            obj._source = source
            found.append(obj)
    return found


def _load_file(path: str):
    modname = "artexnx_custom_importer_" + re.sub(r"\W", "_",
                                                  os.path.splitext(os.path.basename(path))[0])
    spec = importlib.util.spec_from_file_location(modname, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    spec.loader.exec_module(mod)
    return mod


def custom_dirs(extra: list | None = None) -> list:
    dirs = [CUSTOM_DIR]
    dirs += [d for d in os.environ.get(ENV_VAR, "").split(os.pathsep) if d]
    dirs += list(extra or [])
    out, seen = [], set()
    for d in dirs:
        d = os.path.abspath(os.path.expanduser(d))
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def discover(extra_dirs: list | None = None, warnings: list | None = None) -> dict:
    """Return {name: ImporterClass}. Built-ins first; a custom importer that
    reuses a built-in name (or alias) is skipped with a warning. Warnings go to
    stderr and, if given, are also appended to `warnings`."""
    registry: dict = {}
    taken: set = set()

    def _warn(msg: str) -> None:
        msg = msg.rstrip("\n")
        sys.stderr.write(f"warning: {msg}\n")
        if warnings is not None:
            warnings.append(msg)

    def add(cls, origin):
        names = [cls.name, *getattr(cls, "aliases", ())]
        bad = [n for n in names if not _NAME_RE.match(n)]
        if bad:
            _warn(f"{origin}: invalid importer name(s) {bad} — "
                  "use lowercase letters, digits and '-'; skipped")
            return
        clash = [n for n in names if n in taken]
        if clash:
            _warn(f"{origin}: importer name(s) {clash} already "
                  "taken; skipped (rename the custom importer)")
            return
        registry[cls.name] = cls
        taken.update(names)

    for m in BUILTIN_MODULES:
        mod = importlib.import_module(f"{__name__}.{m}")
        for cls in _importers_in(mod, "built-in"):
            add(cls, f"built-in {m}")

    for d in custom_dirs(extra_dirs):
        if not os.path.isdir(d):
            if d != CUSTOM_DIR:
                _warn(f"importer dir {d} does not exist")
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".py") or fn.startswith("_"):
                continue
            path = os.path.join(d, fn)
            try:
                mod = _load_file(path)
            except Exception as e:  # noqa: BLE001 — a broken plugin must not kill the CLI
                _warn(f"could not load custom importer {path}: "
                      f"{type(e).__name__}: {e} — fix or remove the file")
                continue
            classes = _importers_in(mod, path)
            if not classes:
                _warn(f"{path} defines no Importer subclass "
                      "with a `name`; ignored")
            for cls in classes:
                add(cls, path)
    return registry
