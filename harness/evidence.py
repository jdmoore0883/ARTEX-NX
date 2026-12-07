"""Locate a finding's evidence quote in tool output. Stdlib only, deterministic.

Used by the engine when a worker records a finding (which command to link,
orchestrator `_finding_link`) and by the WebUI finding details (best guess for
findings with no recorded command, and where to highlight the evidence).

Models quote loosely: they trim, change case, wrap lines in quotes and stitch
lines from different places together. So matching is two-pass: the whole quote
verbatim first, then any substantial line of it, case-insensitively.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import TypeVar

T = TypeVar("T")

MIN_QUOTE = 4        # shorter quotes are too ambiguous to match at all
MIN_LINE = 8         # shorter lines are skipped in the per-line pass
MAX_RANGES = 50      # highlight cap per output


def _quote(evidence: str | None) -> str:
    q = (evidence or "").strip()
    return q if len(q) >= MIN_QUOTE else ""


def _lines(evidence: str) -> list[str]:
    out = []
    for ln in evidence.splitlines():
        ln = ln.strip().strip("\"'`").strip()
        if len(ln) >= MIN_LINE:
            out.append(ln)
    return out


def exact_ranges(evidence: str | None, text: str) -> list[tuple[int, int]]:
    """(start, end) of every verbatim occurrence of the whole quote."""
    q = _quote(evidence)
    if not q or not text:
        return []
    out, i = [], text.find(q)
    while i != -1 and len(out) < MAX_RANGES:
        out.append((i, i + len(q)))
        i = text.find(q, i + len(q))
    return out


def line_ranges(evidence: str | None, text: str) -> list[tuple[int, int]]:
    """(start, end) of every case-insensitive occurrence of any quote line,
    sorted, overlaps merged. Regex, so offsets stay right for any Unicode."""
    q = _quote(evidence)
    if not q or not text:
        return []
    spans = []
    for ln in _lines(q):
        for m in re.finditer(re.escape(ln), text, re.IGNORECASE):
            spans.append((m.start(), m.end()))
            if len(spans) >= MAX_RANGES * 4:
                break
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged[:MAX_RANGES]


def find_ranges(evidence: str | None, text: str) -> list[tuple[int, int]]:
    """Where to highlight: verbatim matches, else per-line matches."""
    return exact_ranges(evidence, text) or line_ranges(evidence, text)


def pick(evidence: str | None, items_newest_first: Iterable[T],
         text_of: Callable[[T], str]) -> T | None:
    """The first (newest) item whose text holds the whole quote; failing that,
    the first holding any quote line. None when nothing matches."""
    items = list(items_newest_first)
    if not _quote(evidence):
        return None
    for it in items:
        if exact_ranges(evidence, text_of(it)):
            return it
    for it in items:
        if line_ranges(evidence, text_of(it)):
            return it
    return None
