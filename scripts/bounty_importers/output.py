"""
Writers for ARTEX-NX import files. Every importer produces the same output:

  <platform>-<handle>.target.json  — bare 'artexnx-target' bundle
                                     (WebUI: Targets -> Import)
  <platform>-<handle>.scope.txt    — scope list
                                     (WebUI: a target -> Scope -> Import a list)
  INDEX.md                         — summary of the run
"""

from __future__ import annotations

import json
import os
import time

from .base import Program, slug


def scope_txt(program: Program, platform_title: str, entries: list, skipped: list) -> str:
    inc = sum(1 for k, _ in entries if k == "include")
    exc = len(entries) - inc
    lines = [f"# ARTEX-NX scope list — {program.name} ({program.handle})",
             f"# source: {platform_title}" + (f" — {program.url}" if program.url else ""),
             f"# {inc} include, {exc} exclude", ""]
    for kind, value in entries:
        lines.append(value if kind == "include" else f"exclude {value}")
    if skipped:
        lines += ["", "# Not imported (review by hand):"]
        for atype, ident, reason in skipped:
            lines.append(f"#   [{atype}] {ident}  — {reason}")
    return "\n".join(lines) + "\n"


def target_json(program: Program, platform_name: str, platform_title: str,
                entries: list) -> str:
    """IDs are placeholders; ARTEX-NX remaps them on import."""
    now = time.time()
    cid = f"{platform_name}-{slug(program.handle)}"
    scopes = [{"id": f"{cid}-s{i}", "company_id": cid, "kind": kind, "value": value,
               "note": f"imported from {platform_title}", "created_at": now}
              for i, (kind, value) in enumerate(entries)]
    bundle = {
        "format": "artexnx-target", "version": 1,
        "company": {"id": cid, "name": program.name, "client_name": program.name,
                    "logo_path": "", "logo_mime": "", "created_at": now},
        "scopes": scopes, "assets": [], "contacts": [], "contact_methods": [],
        "tasks": [], "intents": [], "facts": [], "findings": [],
        "traffic": [], "traces": [], "llm_calls": [], "retests": [], "anchors": [],
    }
    return json.dumps(bundle, indent=2) + "\n"


def write_program(out_dir: str, platform_name: str, platform_title: str,
                  program: Program, entries: list, skipped: list) -> str:
    """Write both files for one program; returns the file stem."""
    stem = f"{platform_name}-{slug(program.handle)}"
    with open(os.path.join(out_dir, f"{stem}.scope.txt"), "w") as f:
        f.write(scope_txt(program, platform_title, entries, skipped))
    with open(os.path.join(out_dir, f"{stem}.target.json"), "w") as f:
        f.write(target_json(program, platform_name, platform_title, entries))
    return stem


def write_index(out_dir: str, platform_title: str, lines: list,
                total_in: int, total_ex: int, n_programs: int) -> None:
    with open(os.path.join(out_dir, "INDEX.md"), "w") as f:
        f.write(f"# {platform_title} → ARTEX-NX export\n\n" + "\n".join(lines)
                + f"\n\nTotal: {total_in} include, {total_ex} exclude across "
                  f"{n_programs} program(s).\n")
