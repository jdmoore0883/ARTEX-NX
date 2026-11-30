"""
Learning layer: distill recurring model decisions into playbook rules.

The engine records every tool decision as an observation (graph.record_observation).
Uncovered model decisions — ones no active rule handled — are grouped by
(signature, tool, args_sig) into *candidates* (graph.candidate_stats). A candidate
is anonymous by construction: a normalized pattern plus counters, never a real
host/URL. Promoting one writes a rule into a pack (default: the editable
`learned` pack) and marks the candidate's observations so it leaves the list.

Promotion is a human decision by default (the Playbooks page). In `auto` mode the
engine may promote a candidate on its own, but only within the operator's
guardrails (min recurrence N, min distinct targets M, max scope-blocks, and the
allowlisted-tools filter), all editable per engagement.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import playbooks
from tools import TOOL_CATALOGUE


def candidates(db, min_recurrence: int = 1) -> list[dict]:
    """graph.candidate_stats() plus `promotable` / `blocked_reason` per row
    (see playbooks.promotable): fixed-target or badly templated candidates can
    still be dismissed but never become rules."""
    rows = db.candidate_stats(min_recurrence=min_recurrence)
    for c in rows:
        ok, why = playbooks.promotable(c["signature"], c.get("args_sig") or "{}")
        c["promotable"], c["blocked_reason"] = ok, why
    return rows


def promote(cfg: dict, db, signature: str, tool: str, args_sig: str,
            pack: str = playbooks.LEARNED_PACK) -> str:
    """Manually promote one candidate to a rule. Returns the new rule id."""
    rid = playbooks.promote_candidate(
        cfg, {"signature": signature, "tool": tool, "args_sig": args_sig}, pack=pack)
    db.mark_candidate_promoted(signature, tool, args_sig)
    return rid


def dismiss(cfg: dict, db, signature: str, tool: str, args_sig: str) -> int:
    """Dismiss a candidate without creating a rule (it leaves the candidate list
    but its observations stay for the token-savings history)."""
    return db.mark_candidate_promoted(signature, tool, args_sig)


def auto_promote(cfg: dict, db, automation: dict) -> list[str]:
    """In `auto` mode, promote every candidate that clears the thresholds.
    Returns the list of promoted rule ids. A no-op in other modes."""
    if automation.get("pb_mode") != "auto":
        return []
    n = int(automation.get("pb_auto_min_recurrence", 3))
    m = int(automation.get("pb_auto_min_targets", 2))
    max_blocks = int(automation.get("pb_auto_max_scope_blocks", 0))
    require_allow = bool(automation.get("pb_auto_require_allowlisted", True))
    promoted = []
    for c in candidates(db, min_recurrence=n):
        if not c["promotable"]:
            continue
        if c["distinct_targets"] < m:
            continue
        if (c["scope_blocks"] or 0) > max_blocks:
            continue
        if require_allow and c["tool"] not in TOOL_CATALOGUE:
            continue
        rid = promote(cfg, db, c["signature"], c["tool"], c["args_sig"])
        promoted.append(rid)
    return promoted
