"""Regression tests: finding details popup/page, its API, and command output
download (0.46.0).

Covers the three command sources (recorded / best guess / none), both
best-guess reasons, evidence highlight offsets, escaping of model- and
tool-controlled text (with <mark> only around escaped text), the trace routes,
status changes through the API, and finding links on the findings and task pages.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-fd-")
# setdefault: under `discover` another module may already own the shared WebUI.
for _k, _v in {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
}.items():
    os.environ.setdefault(_k, _v)
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

import evidence  # noqa: E402
from graph import Graph  # noqa: E402

XSS = "<script>alert(1)</script>"
XSS_ESC = "&lt;script&gt;alert(1)&lt;/script&gt;"
EVIDENCE = "X-Debug: stacktrace enabled"
CURL_OUT = f"HTTP/1.1 200 OK\nServer: demo\n{EVIDENCE}\n<body>{XSS}</body>"


class EvidenceModule(unittest.TestCase):
    def test_exact_then_lines(self):
        text = "aaa X-Debug: stacktrace enabled bbb"
        self.assertEqual(evidence.find_ranges(EVIDENCE, text), [(4, 31)])
        # loose quote: case changed, wrapped in quotes, extra line -> per-line match
        r = evidence.find_ranges('"x-debug: STACKTRACE enabled"\nnot present here', text)
        self.assertEqual(r, [(4, 31)])
        self.assertEqual(evidence.find_ranges("abc", text), [])   # too short
        self.assertEqual(evidence.find_ranges(EVIDENCE, ""), [])

    def test_pick_prefers_whole_quote(self):
        items = [("new", "only x-debug: stacktrace enabled lower"),
                 ("old", "has X-Debug: stacktrace enabled verbatim")]
        self.assertEqual(evidence.pick(EVIDENCE, items, lambda x: x[1])[0], "old")
        self.assertIsNone(evidence.pick("nothing like it", items, lambda x: x[1]))


class FindingDetails(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.client = webapp.app.test_client()
        g = cls.g = Graph(webapp.CFG["db_path"])
        cls.cid = g.create_company("Acme details")
        cls.tid = g.create_task(cls.cid, "details task", "explore acme.test")
        cls.iid = g.add_intent(cls.tid, "probe the debug page")
        argv = ["curl", "-i", "http://app.acme.test/debug?q=" + XSS]
        cls.curl = g.add_trace(cls.tid, "worker", "curl", argv, CURL_OUT, "warn " + XSS,
                               0, 21, intent_id=cls.iid, args={"target": "app.acme.test"})
        cls.nmap = g.add_trace(cls.tid, "worker", "nmap", ["nmap", "app.acme.test"],
                               "80/tcp open http", "", 0, 30, intent_id=cls.iid)
        cls.traffic = g.add_traffic(cls.tid, "GET", "http://app.acme.test/debug", 200,
                                    {"Host": "app.acme.test"}, "", {"X-Debug": "on"},
                                    "<b>" + XSS + "</b>", trace_id=cls.curl)
        aid = g.upsert_asset(cls.cid, "url", "http://app.acme.test/debug")
        # recorded link (0.45.5+)
        cls.recorded = g.add_finding(cls.tid, "Debug page " + XSS, severity="low",
                                     description="desc " + XSS, evidence=EVIDENCE,
                                     intent_id=cls.iid, trace_id=cls.curl,
                                     traffic_id=cls.traffic, asset_ids=[aid])
        g.add_retest(cls.recorded, "still_reproducible", "note " + XSS)
        # pre-0.45.5 findings: no trace_id
        cls.guess_match = g.add_finding(cls.tid, "Old finding", evidence=EVIDENCE,
                                        intent_id=cls.iid)
        cls.guess_last = g.add_finding(cls.tid, "Old finding 2", evidence="not in any output",
                                       intent_id=cls.iid)
        cls.no_intent = g.add_finding(cls.tid, "Orphan finding", evidence=EVIDENCE)
        # a command AFTER the findings must never be the guess
        late = g.add_trace(cls.tid, "worker", "httpx", ["httpx"], EVIDENCE, "", 0, 5,
                           intent_id=cls.iid)
        with g.tx() as c:
            c.execute("UPDATE traces SET created_at=? WHERE id=?", (time.time() + 60, late))

    def _api(self, fid):
        r = self.client.get(f"/api/v1/findings/{fid}")
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    # -- API --
    def test_api_recorded(self):
        d = self._api(self.recorded)
        self.assertEqual(d["command_source"], "recorded")
        self.assertIsNone(d["best_guess_reason"])
        self.assertEqual(d["command"]["id"], self.curl)
        self.assertEqual(d["command"]["argv"][0], "curl")
        s, e = d["evidence_ranges"]["stdout"][0]
        self.assertEqual(d["command"]["stdout"][s:e], EVIDENCE)
        self.assertEqual(d["traffic"]["id"], self.traffic)
        self.assertEqual(d["traffic"]["req_headers"], {"Host": "app.acme.test"})
        self.assertEqual(d["assets"], [{"kind": "url", "value": "http://app.acme.test/debug"}])
        self.assertEqual(d["intent"]["summary"], "probe the debug page")
        self.assertEqual(d["retests"][0]["result"], "still_reproducible")
        marks = {c["id"]: c["is_command"] for c in d["intent_commands"]}
        self.assertTrue(marks[self.curl])
        self.assertFalse(marks[self.nmap])
        self.assertNotIn("stdout", d["intent_commands"][0])   # no output in the list

    def test_api_best_guess_evidence_match(self):
        d = self._api(self.guess_match)
        self.assertEqual(d["command_source"], "best_guess")
        self.assertEqual(d["best_guess_reason"], "evidence_match")
        self.assertEqual(d["command"]["id"], self.curl)   # not the later httpx
        self.assertEqual(d["traffic"]["id"], self.traffic)

    def test_api_best_guess_last_before_finding(self):
        d = self._api(self.guess_last)
        self.assertEqual(d["command_source"], "best_guess")
        self.assertEqual(d["best_guess_reason"], "last_before_finding")
        self.assertEqual(d["command"]["id"], self.nmap)

    def test_api_none(self):
        d = self._api(self.no_intent)
        self.assertEqual(d["command_source"], "none")
        self.assertIsNone(d["command"])
        self.assertEqual(d["intent_commands"], [])

    def test_api_unknown_finding_404(self):
        self.assertEqual(self.client.get("/api/v1/findings/nope").status_code, 404)
        self.assertEqual(self.client.get("/finding/nope/view").status_code, 404)

    def test_api_trace_and_output(self):
        r = self.client.get(f"/api/v1/traces/{self.curl}?finding={self.recorded}")
        d = r.get_json()
        self.assertEqual(d["stdout"], CURL_OUT)
        self.assertTrue(d["evidence_ranges"]["stdout"])
        r = self.client.get(f"/api/v1/traces/{self.curl}/output")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        body = r.get_data(as_text=True)
        self.assertIn("--- stdout ---", body)
        self.assertIn(EVIDENCE, body)
        self.assertEqual(self.client.get("/api/v1/traces/nope").status_code, 404)

    def test_status_change_via_api(self):
        fid = self.g.add_finding(self.tid, "status target", intent_id=self.iid)
        r = self.client.patch(f"/api/v1/findings/{fid}", data=json.dumps(
            {"status": "false_positive"}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.g.get_finding(fid)["status"], "false_positive")

    # -- HTML --
    def test_fragment_escapes_and_highlights(self):
        r = self.client.get(f"/finding/{self.recorded}/view")
        self.assertEqual(r.status_code, 200)
        h = r.get_data(as_text=True)
        self.assertNotIn(XSS, h)
        self.assertIn(XSS_ESC, h)
        self.assertIn(f"<mark>{EVIDENCE}</mark>", h)
        self.assertNotIn("<mark><", h)   # marks only wrap escaped text
        self.assertIn("Open in new tab", h)
        self.assertIn(f"/trace/{self.curl}/output", h)
        self.assertIn("findingSetStatus", h)
        self.assertIn(f"data-trace='{self.nmap}'", h)   # other command, lazy
        self.assertNotIn("No command was recorded", h)

    def test_fragment_best_guess_is_labelled(self):
        h = self.client.get(f"/finding/{self.guess_match}/view").get_data(as_text=True)
        self.assertIn("No command was recorded for this finding", h)
        self.assertIn("Best guess", h)
        self.assertIn("contains the evidence", h)
        h = self.client.get(f"/finding/{self.no_intent}/view").get_data(as_text=True)
        self.assertIn("no best guess", h)

    def test_full_page(self):
        r = self.client.get(f"/finding/{self.recorded}")
        self.assertEqual(r.status_code, 200)
        h = r.get_data(as_text=True)
        self.assertNotIn(XSS, h)
        self.assertIn("← Findings", h)
        self.assertNotIn("Open in new tab", h)

    def test_trace_view_escapes(self):
        h = self.client.get(f"/trace/{self.curl}/view?finding={self.recorded}").get_data(
            as_text=True)
        self.assertNotIn(XSS, h)
        self.assertIn(f"<mark>{EVIDENCE}</mark>", h)

    def test_pages_link_findings(self):
        link = f"href='/finding/{self.recorded}'"
        self.assertIn(link, self.client.get("/findings").get_data(as_text=True))
        self.assertIn(link, self.client.get(f"/task/{self.tid}").get_data(as_text=True))
        d = self.client.get(f"/api/task/{self.tid}").get_json()
        self.assertIn(self.recorded, [f["id"] for f in d["findings"]])
        self.assertIn(self.recorded, [f["id"] for f in
                                      self.client.get("/api/findings").get_json()])


if __name__ == "__main__":
    unittest.main()
