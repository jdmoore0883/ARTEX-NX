"""Regression tests: findings table with spreadsheet-style filters, server-side
sort/paging and facets (0.47.0), plus the output-cap note / full download and
the "Jump to evidence" link in the finding details.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-ft-")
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

from graph import Graph  # noqa: E402

XSS = "<img src=x onerror=alert(1)>"


def _seed(g: Graph, name: str) -> dict:
    """Two tasks on one target; findings across severities/statuses/tools."""
    cid = g.create_company(name)
    t1 = g.create_task(cid, "Recon one", "g")
    t2 = g.create_task(cid, "Recon two", "g")
    i1 = g.add_intent(t1, "probe")
    curl = g.add_trace(t1, "worker", "curl", ["curl", "x"], "out", "", 0, 1, intent_id=i1)
    nmap = g.add_trace(t1, "worker", "nmap", ["nmap", "x"], "out", "", 0, 1, intent_id=i1)
    a1 = g.upsert_asset(cid, "url", "http://app.acme.test/login")
    a2 = g.upsert_asset(cid, "url", "http://app.acme.test/zz")
    ids = {
        "crit": g.add_finding(t1, "SQL injection in login", severity="critical",
                              trace_id=curl, asset_ids=[a1, a2], evidence="100% match"),
        "high": g.add_finding(t1, "Stored XSS " + XSS, severity="high", status="verified",
                              trace_id=curl, asset_ids=[a1]),
        "med": g.add_finding(t1, "Open port", severity="medium", trace_id=nmap),
        "low": g.add_finding(t2, "Old TLS", severity="low", status="fixed"),
        "info": g.add_finding(t2, "Banner shown", severity="info", status="false_positive"),
    }
    g.add_retest(ids["low"], "fixed", "")
    # spread creation times: crit oldest ... info newest, two days apart from 'low'
    base = time.time() - 10 * 86400
    for n, k in enumerate(("crit", "high", "med", "low", "info")):
        with g.tx() as c:
            c.execute("UPDATE findings SET created_at=? WHERE id=?", (base + n * 86400, ids[k]))
    return {"cid": cid, "t1": t1, "t2": t2, "ids": ids, "base": base}


class GraphQuery(unittest.TestCase):
    def setUp(self):
        self.g = Graph(os.path.join(tempfile.mkdtemp(prefix="artexnx-ftg-"), "x.db"))
        self.s = _seed(self.g, "Acme")

    def _titles(self, flt, **kw):
        rows, total = self.g.query_findings(flt, **kw)
        return [r["title"].split(" ")[0] for r in rows], total

    def test_default_sort_is_severity(self):
        titles, total = self._titles({})
        self.assertEqual(total, 5)
        self.assertEqual(titles, ["SQL", "Stored", "Open", "Old", "Banner"])

    def test_multi_value_is_or_and_columns_are_and(self):
        _, total = self.g.query_findings({"severity": ["critical", "high"]})
        self.assertEqual(total, 2)
        _, total = self.g.query_findings({"severity": ["critical", "high"],
                                          "status": ["verified"]})
        self.assertEqual(total, 1)

    def test_tool_and_retest_none_values(self):
        titles, _ = self._titles({"tool": ["-"]})
        self.assertEqual(sorted(titles), ["Banner", "Old"])
        titles, _ = self._titles({"retest": ["fixed"]})
        self.assertEqual(titles, ["Old"])
        _, total = self.g.query_findings({"retest": ["-"]})
        self.assertEqual(total, 4)

    def test_text_filters_escape_like_wildcards(self):
        self.assertEqual(self._titles({"q": "100%"})[1], 1)      # literal %
        self.assertEqual(self._titles({"q": "%"})[1], 1)         # not "everything"
        self.assertEqual(self._titles({"title": "xss"})[0], ["Stored"])
        self.assertEqual(sorted(self._titles({"asset": "/login"})[0]), ["SQL", "Stored"])
        self.assertEqual(self._titles({"asset": "/zz"})[0], ["SQL"])

    def test_dates(self):
        b = self.s["base"]
        _, total = self.g.query_findings({"from": b + 3 * 86400 - 1})
        self.assertEqual(total, 2)        # low + info
        _, total = self.g.query_findings({"to": b + 86400 + 1})
        self.assertEqual(total, 2)        # crit + high

    def test_sort_and_paging(self):
        titles, _ = self._titles({}, sort="found", desc=True)
        self.assertEqual(titles, ["Banner", "Old", "Open", "Stored", "SQL"])
        titles, total = self._titles({}, sort="title", limit=2, offset=2)
        self.assertEqual(total, 5)
        self.assertEqual(titles, ["Open", "SQL"])

    def test_row_columns(self):
        rows, _ = self.g.query_findings({"severity": ["critical"]})
        r = rows[0]
        self.assertEqual((r["tool"], r["retest"], r["asset"], r["asset_count"]),
                         ("curl", "-", "http://app.acme.test/login", 2))
        self.assertEqual(r["company_name"], "Acme")
        self.assertEqual(r["task_title"], "Recon one")

    def test_facets_ignore_their_own_filter(self):
        f = self.g.finding_facets({"severity": ["critical"]})
        self.assertEqual(len(f["severity"]), 5)                       # own column: all
        self.assertEqual({i["value"]: i["count"] for i in f["status"]}, {"open": 1})
        f = self.g.finding_facets({"status": ["fixed"], "severity": ["critical"]})
        sev = {i["value"]: i["count"] for i in f["severity"]}
        self.assertEqual(sev, {"low": 1, "critical": 0})              # selected kept at 0


class WebTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.webapp = webapp
        cls.client = webapp.app.test_client()
        cls.g = Graph(webapp.CFG["db_path"])
        cls.s = _seed(cls.g, "Acme table " + str(time.time()))
        cls.cid = cls.s["cid"]

    def _api(self, qs, status=200):
        r = self.client.get(f"/api/v1/findings?company_id={self.cid}&{qs}")
        self.assertEqual(r.status_code, status, r.get_data(as_text=True))
        return r.get_json()

    def test_api_envelope_and_filters(self):
        d = self._api("severity=critical&severity=high&per_page=10")
        self.assertEqual((d["total"], d["page"], d["per_page"], d["pages"]), (2, 1, 10, 1))
        self.assertEqual([i["severity"] for i in d["items"]], ["critical", "high"])
        self.assertEqual(d["items"][0]["tool"], "curl")
        self.assertIsNone(self._api("tool=-")["items"][0]["tool"])
        self.assertEqual(self._api("per_page=10&page=1&sort=found&dir=desc")["items"][0]["title"],
                         "Banner shown")
        self.assertEqual(self._api("q=xss")["total"], 1)

    def test_api_rejects_bad_params(self):
        self._api("per_page=7", 400)
        self._api("sort=nope", 400)
        self._api("dir=up", 400)
        self._api("from=yesterday", 400)

    def test_api_date_filter(self):
        day = dt.date.fromtimestamp(self.s["base"] + 3 * 86400).isoformat()
        self.assertEqual(self._api(f"from={day}")["total"], 2)
        self.assertEqual(self._api(f"to={day}")["total"], 4)       # inclusive

    def test_api_facets(self):
        r = self.client.get(f"/api/v1/findings/facets?company_id={self.cid}")
        f = r.get_json()
        self.assertEqual([i["value"] for i in f["severity"]],
                         ["critical", "high", "medium", "low", "info"])
        tools = {i["value"]: i["label"] for i in f["tool"]}
        self.assertEqual(tools["-"], "(not recorded)")
        self.assertEqual({i["label"] for i in f["task_id"]}, {"Recon one", "Recon two"})

    def test_fragment_fixed_filter_hide_and_escaping(self):
        h = self.client.get(f"/findings/table?fx_task_id={self.s['t1']}&hide=task,target"
                            ).get_data(as_text=True)
        self.assertIn("3 finding(s)", h)
        self.assertNotIn("Old TLS", h)                 # other task
        self.assertNotIn(">Task", h)
        self.assertNotIn(">Target", h)
        self.assertNotIn(XSS, h)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", h)
        self.assertIn("findingSetStatus", h)
        self.assertIn("class='ft-pop'", h)
        self.assertIn("(not recorded)", self.client.get(
            f"/findings/table?fx_company_id={self.cid}").get_data(as_text=True))

    def test_fragment_pager(self):
        h = self.client.get(f"/findings/table?fx_company_id={self.cid}&per_page=10"
                            ).get_data(as_text=True)
        self.assertNotIn("class='pager'", h)
        # 5 findings, 10 per page: one page. Force paging via a tiny company set:
        for n in range(8):
            self.g.add_finding(self.s["t2"], f"Extra {n}", severity="info")
        h = self.client.get(f"/findings/table?fx_company_id={self.cid}&per_page=10&page=2"
                            ).get_data(as_text=True)
        self.assertIn("11–13 of 13", h)
        self.assertIn("data-page='1'", h)

    def test_pages_embed_the_table(self):
        h = self.client.get(f"/findings?company_id={self.cid}&severity=critical"
                            ).get_data(as_text=True)
        self.assertIn("class='ft'", h)
        self.assertIn("SQL injection in login", h)
        self.assertNotIn("Open port", h)                 # URL state applied on first load
        h = self.client.get(f"/task/{self.s['t1']}").get_data(as_text=True)
        self.assertIn("class='ft'", h)
        self.assertIn(self.s["t1"], h)                   # fixed filter in data-fixed
        self.assertIn("data-refresh='3000'", h)
        h = self.client.get(f"/target/{self.cid}").get_data(as_text=True)
        self.assertIn("class='ft'", h)
        self.assertIn("Old TLS", h)

    def test_bad_page_args_fall_back_on_pages_but_400_on_fragment(self):
        r = self.client.get("/findings?per_page=7")
        self.assertEqual(r.status_code, 200)
        self.assertIn("class='ft'", r.get_data(as_text=True))
        self.assertEqual(self.client.get("/findings/table?sort=nope").status_code, 400)


class OutputCapAndJump(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        import storage
        cls.client = webapp.app.test_client()
        g = cls.g = Graph(webapp.CFG["db_path"])
        cid = g.create_company("Acme cap " + str(time.time()))
        tid = g.create_task(cid, "t", "g")
        iid = g.add_intent(tid, "probe")
        big = "NEEDLE-LINE here\n" + "A" * 200_100
        cls.trace = g.add_trace(tid, "worker", "curl", ["curl", "x"], big, "", 0, 1,
                                intent_id=iid)
        storage.ensure_task(webapp.CFG, cid, tid)
        cls.scan = "001_curl_x.txt"
        with open(os.path.join(storage.scans_dir(webapp.CFG, cid, tid), cls.scan), "w") as f:
            f.write("# command : curl x\n" + big + "TAIL-ONLY-IN-FILE\n")
        g.set_trace_scan_file(cls.trace, cls.scan)
        cls.fid = g.add_finding(tid, "Needle", evidence="NEEDLE-LINE here", intent_id=iid,
                                trace_id=cls.trace)

    def test_truncation_note_and_jump_link(self):
        h = self.client.get(f"/finding/{self.fid}/view").get_data(as_text=True)
        self.assertIn("Output truncated at 200 KB", h)
        self.assertIn("for the full copy", h)
        self.assertIn("Jump to evidence", h)
        d = self.client.get(f"/api/v1/findings/{self.fid}").get_json()
        self.assertTrue(d["command"]["stdout_truncated"])
        self.assertTrue(d["command"]["has_scan_file"])

    def test_download_serves_scan_file(self):
        r = self.client.get(f"/trace/{self.trace}/output")
        self.assertEqual(r.status_code, 200)
        self.assertIn(self.scan, r.headers["Content-Disposition"])
        self.assertIn("TAIL-ONLY-IN-FILE", r.get_data(as_text=True))

    def test_scan_file_name_cannot_escape(self):
        self.g.set_trace_scan_file(self.trace, "../../etc/passwd")
        try:
            r = self.client.get(f"/trace/{self.trace}/output")
            self.assertNotIn("root:", r.get_data(as_text=True))
            self.assertIn("--- stdout ---", r.get_data(as_text=True))   # DB copy instead
        finally:
            self.g.set_trace_scan_file(self.trace, self.scan)


if __name__ == "__main__":
    unittest.main()
