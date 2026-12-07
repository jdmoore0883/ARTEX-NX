#!/usr/bin/env python3
"""
ARTEX-NX CLI: create companies/scope/targets, and run a task's engine loop.

Examples:
  # set up a company + scope + target asset
  python scripts/run_task.py company add "Acme"
  python scripts/run_task.py scope add Acme include "*.acme.test"
  python scripts/run_task.py asset add Acme root_domain acme.test

  # create and run a task (drives planner/workers through the local claude CLI)
  python scripts/run_task.py task add Acme "External recon" "Find and prove one web vuln on acme.test"
  python scripts/run_task.py task run <task_id>

  # list state
  python scripts/run_task.py task list
  python scripts/run_task.py findings <task_id>
  python scripts/run_task.py retest <finding_id> "patched in v1.2"
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import logkit  # noqa: E402
import uisettings  # noqa: E402
from config import load_config  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402


def _graph(cfg) -> Graph:
    return Graph(cfg["db_path"])


def _company_id(g: Graph, name_or_id: str) -> str:
    for c in g.list_companies():
        if c["name"] == name_or_id or c["id"] == name_or_id or c["id"].startswith(name_or_id):
            return c["id"]
    raise SystemExit(f"no company matching {name_or_id!r}")


def main():
    cfg = load_config()
    p = argparse.ArgumentParser(prog="artex-nx")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("company"); c.add_argument("op"); c.add_argument("name", nargs="?")
    s = sub.add_parser("scope")
    s.add_argument("op"); s.add_argument("company"); s.add_argument("kind", nargs="?")
    s.add_argument("value", nargs="?")
    a = sub.add_parser("asset")
    a.add_argument("op"); a.add_argument("company"); a.add_argument("kind", nargs="?")
    a.add_argument("value", nargs="?")
    t = sub.add_parser("task")
    t.add_argument("op"); t.add_argument("a1", nargs="?"); t.add_argument("a2", nargs="?")
    t.add_argument("a3", nargs="?")
    f = sub.add_parser("findings"); f.add_argument("task_id")
    r = sub.add_parser("retest"); r.add_argument("finding_id"); r.add_argument("note", nargs="?", default="")
    rp = sub.add_parser("report")
    rp.add_argument("task_id")
    rp.add_argument("template", nargs="?", default="technical")
    rp.add_argument("--html", action="store_true")
    rp.add_argument("--out", default="reports")
    sub.add_parser("templates")
    sub.add_parser("version")

    args = p.parse_args()
    logkit.setup_logging(cfg, uisettings.load_settings(cfg)["log_level"])
    g = _graph(cfg)

    if args.cmd == "company":
        if args.op == "add":
            print(g.create_company(args.name))
        elif args.op == "list":
            for c_ in g.list_companies():
                print(f"{c_['id'][:8]}  {c_['name']}")
    elif args.cmd == "scope":
        cid = _company_id(g, args.company)
        if args.op == "add":
            print(g.add_scope(cid, args.kind, args.value))
        elif args.op == "list":
            for row in g.list_scope(cid):
                print(f"{row['id'][:8]}  {row['kind']:7} {row['value']}")
    elif args.cmd == "asset":
        cid = _company_id(g, args.company)
        if args.op == "add":
            print(g.upsert_asset(cid, args.kind, args.value))
        elif args.op == "list":
            for row in g.list_assets(cid):
                print(f"{row['id'][:8]}  {row['kind']:12} {row['value']}")
    elif args.cmd == "task":
        if args.op == "add":
            cid = _company_id(g, args.a1)
            tid = g.create_task(cid, args.a2 or "task", args.a3 or args.a2 or "explore")
            print(tid)
        elif args.op == "list":
            for row in g.list_tasks():
                print(f"{row['id'][:8]}  [{row['status']:8}] {row['title']}  :: {row['goal'][:60]}")
        elif args.op == "run":
            eng = Engine(EngineConfig.from_cfg(cfg))
            result = eng.run_task(args.a1)
            print(json.dumps({k: (len(v) if k == "findings" else v)
                              for k, v in result.items()}, indent=2))
    elif args.cmd == "findings":
        for fnd in g.list_findings(args.task_id):
            print(f"{fnd['id'][:8]}  [{fnd['severity']}/{fnd['status']}] {fnd['title']}")
            if fnd["evidence"]:
                print(f"           evidence: {fnd['evidence'][:120]}")
    elif args.cmd == "retest":
        # full id or a unique prefix (the findings list shows 8 chars)
        ref = args.finding_id.strip().lower()
        rows = [r["id"] for r in g.q("SELECT id FROM findings WHERE id LIKE ?",
                                     (ref.replace("%", "").replace("_", "") + "%",))]
        if len(rows) != 1:
            raise SystemExit(f"no finding matches {ref!r}" if not rows else
                             f"{len(rows)} findings start with {ref!r}; give more characters")
        if g.active_retest(rows[0]):
            raise SystemExit("a retest of this finding is already queued or running")
        eng = Engine(EngineConfig.from_cfg(cfg))
        print(json.dumps(eng.run_retester(rows[0], args.note), indent=2))
    elif args.cmd == "version":
        from version import get_version
        print(f"ARTEX-NX {get_version()}")
    elif args.cmd == "templates":
        import reports
        for t in reports.list_templates():
            print(t)
    elif args.cmd == "report":
        import reports
        path = reports.write_report(g, args.task_id, args.template,
                                    out_dir=args.out, as_html=args.html, cfg=cfg)
        print(path)


if __name__ == "__main__":
    main()
