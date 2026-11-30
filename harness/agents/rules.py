"""
RuleDriver — the deterministic, no-LLM reasoner.

It is a sibling of ClaudeDriver (agents/llm.py): given the current graph state it
returns the SAME shape of JSON decision the harness already executes
(`run_tool`), or abstains (`None`) so the orchestrator falls back to the model.
Because it only ever emits a JSON action the harness interprets — and never
touches tools, scope, budgets or the DB itself — it preserves ARTEX-NX's
load-bearing invariant while removing a metered model turn for every decision a
playbook rule covers.

It also classifies a model-chosen action back into a (signature, args_sig) pair
so the learning layer can (a) count would-be savings and (b) mine uncovered
model decisions into candidate rules.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import playbooks as P


class RuleDriver:
    """Finds the next unexecuted playbook command that matches the current asset
    graph. One command per call, mirroring the worker's one-tool-per-turn
    protocol; chains advance across turns as new assets appear and dedup keeps
    them from repeating."""

    def __init__(self, rules: list):
        self.rules = rules or []

    def next_action(self, assets: list, executed: set) -> dict | None:
        """Return a decision dict for the next rule-driven command, or None.

        The returned dict carries a `_meta` block the orchestrator uses for
        accounting and dedup; the `actions` list is exactly what the worker loop
        already knows how to run."""
        for asset in assets:
            vars = P.asset_vars(asset)
            sig = P.signature_for(asset, vars)
            for rule in self.rules:
                if not P.rule_matches(rule, asset, vars):
                    continue
                args = P.render_args(rule.then.get("args", {}), vars)
                if not str(args.get("target", "")).strip():
                    continue
                fp = P.fingerprint(rule.tool, args)
                if fp in executed:
                    continue
                args_sig = json.dumps(rule.then.get("args", {}), sort_keys=True)
                return {
                    "thought": f"playbook: {rule.id} ({rule.pack}) on {asset.get('value','')}",
                    "actions": [{"type": "run_tool", "tool": rule.tool, "args": args}],
                    "_meta": {"rule_id": rule.id, "origin": rule.origin,
                              "signature": sig, "args_sig": args_sig,
                              "fingerprint": fp},
                }
        return None

    def would_cover(self, assets: list) -> bool:
        """True if any rule matches any current asset (used by suggest/shadow to
        decide whether to flag a model decision as 'a rule would have done this')."""
        for asset in assets:
            vars = P.asset_vars(asset)
            for rule in self.rules:
                if P.rule_matches(rule, asset, vars):
                    return True
        return False


def classify_llm_action(rules: list, assets: list, tool: str, args: dict) -> dict:
    """Map a model-chosen run_tool back to (signature, args_sig, covering_rule).

    - signature / args_sig let the learning layer group recurring model choices.
    - covering_rule is the id of an active rule that would have produced the same
      command (empty when none) — i.e. would-be coverage / savings.
    """
    args = args or {}
    # where the aim lives: target/url for most tools, the command for bash
    target = " ".join(str(args.get(k) or "") for k in ("target", "url", "cmd")).strip()
    # Pick the most specific asset the args actually name. Matches are
    # boundary-aware (P.bounded_in), so asset "example.com" is not picked for
    # "www.example.com" -- that used to yield templates like "https://www.{url}".
    chosen, best = None, (0, 0)
    for a in assets:
        v = P.asset_vars(a)
        host, url, value = v.get("host", ""), v.get("url", ""), v.get("value", "")
        if value and value == target:
            score = (2, len(value))
        else:
            hits = [c for c in (value, url, host) if P.bounded_in(c, target)]
            score = (1, max(len(c) for c in hits)) if hits else (0, 0)
        if score > best:
            chosen, best = (a, v), score
    if not chosen:
        clean = {k: v for k, v in args.items() if k != "exclude"}
        return {"signature": "unknown", "args_sig": json.dumps(clean, sort_keys=True),
                "covering_rule": ""}
    asset, vars = chosen
    sig = P.signature_for(asset, vars)
    args_sig = P.canonicalize_args(args, vars)
    covering = ""
    for r in rules:
        if r.tool == tool and P.rule_matches(r, asset, vars):
            if json.dumps(r.then.get("args", {}), sort_keys=True) == args_sig:
                covering = r.id
                break
    return {"signature": sig, "args_sig": args_sig, "covering_rule": covering}
