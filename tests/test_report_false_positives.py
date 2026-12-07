"""Regression tests: reports leave out false positives (0.45.6).

Before 0.45.6 `reports.build_context()` used every finding, so findings the
operator marked `false_positive` reached client reports: in the list, the
numbering, "Total findings" and the severity counts. They are now excluded
from all of those and offered separately as `false_positives`.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import reports  # noqa: E402
from graph import Graph  # noqa: E402

FP_TITLE = "Dismissed banner issue"


class ReportFalsePositives(unittest.TestCase):
    def setUp(self):
        self.g = Graph(os.path.join(tempfile.mkdtemp(prefix="artexnx-fp-"), "x.db"))
        cid = self.g.create_company("Acme")
        self.tid = self.g.create_task(cid, "t", "explore acme.test")
        self.g.add_finding(self.tid, "Open redirect", severity="medium")
        self.g.add_finding(self.tid, "Old TLS version", severity="low", status="fixed")
        self.g.add_finding(self.tid, FP_TITLE, severity="high", status="false_positive")

    def test_context_excludes_false_positives(self):
        ctx = reports.build_context(self.g, self.tid)
        self.assertEqual(ctx["finding_count"], 2)
        self.assertEqual([f["title"] for f in ctx["findings"]],
                         ["Open redirect", "Old TLS version"])
        self.assertEqual([f["index"] for f in ctx["findings"]], [1, 2])
        self.assertEqual(ctx["count_high"], 0)          # the false positive was high
        self.assertEqual(ctx["count_medium"], 1)
        self.assertEqual(ctx["count_low"], 1)            # fixed findings still count
        self.assertNotIn("high", ctx["counts"])
        self.assertEqual(ctx["false_positive_count"], 1)
        self.assertTrue(ctx["has_false_positives"])
        self.assertEqual(ctx["false_positives"][0]["title"], FP_TITLE)
        self.assertEqual(ctx["false_positives"][0]["index"], 1)

    def test_only_false_positives_means_no_findings(self):
        g = self.g
        tid = g.create_task(g.list_companies()[0]["id"], "t2", "g")
        g.add_finding(tid, FP_TITLE, status="false_positive")
        ctx = reports.build_context(g, tid)
        self.assertFalse(ctx["has_findings"])
        self.assertEqual(ctx["finding_count"], 0)
        self.assertTrue(ctx["has_false_positives"])

    def test_shipped_templates_leave_them_out(self):
        for name in ("technical", "executive", "bug-bounty"):
            out = reports.render_report(self.g, self.tid, name)
            self.assertNotIn(FP_TITLE, out, name)
            self.assertIn("Open redirect", out, name)

    def test_no_false_positives(self):
        g = self.g
        tid = g.create_task(g.list_companies()[0]["id"], "t3", "g")
        g.add_finding(tid, "Open redirect")
        ctx = reports.build_context(g, tid)
        self.assertEqual(ctx["false_positives"], [])
        self.assertEqual(ctx["false_positive_count"], 0)
        self.assertFalse(ctx["has_false_positives"])


if __name__ == "__main__":
    unittest.main()
