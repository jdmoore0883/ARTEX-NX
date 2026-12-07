"""Regression tests: findings link to the command (trace) and traffic that
produced them (0.45.5).

Before 0.45.5 `findings.traffic_id` was never set, so reports' `has_traffic`
was always false, and nothing recorded which command a finding came from.
The worker now picks the newest command whose output contains the evidence,
else the last command that ran OK, else the last command. Traffic rows carry
their command too, so a finding never gets an unrelated command's traffic.

The tool agent is faked (no network); the reasoner is tests/stub_llm.py.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-links-")
_ENV = {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_LLM_CMD": f"{sys.executable} {os.path.join(HERE, 'stub_llm.py')}",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
}
sys.path.insert(0, os.path.join(ROOT, "harness"))

import reports  # noqa: E402
import uisettings  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402
from tools import ToolResult  # noqa: E402

CURL_OUT = "HTTP/1.1 200 OK\nX-Debug: stacktrace enabled\n<html>debug page</html>"
NMAP_OUT = "PORT   STATE SERVICE\n80/tcp open  http"
TRAFFIC = {"method": "GET", "url": "http://app.acme.test/debug", "status_code": 200,
           "req_headers": {"Host": "app.acme.test"}, "req_body": "",
           "resp_headers": {"X-Debug": "stacktrace enabled"},
           "resp_body": "<html>debug page</html>"}


def _run(tool, target="app.acme.test"):
    return {"type": "run_tool", "tool": tool, "args": {"target": target}}


def _finding(evidence):
    return {"type": "record_finding", "title": "Debug page exposed", "severity": "low",
            "poe": "observed", "description": "d", "evidence": evidence}


class FakeDispatcher:
    """Stands in for ToolDispatcher: canned results per tool, no network."""

    def __init__(self, results: dict[str, ToolResult]):
        self.results = results

    def precheck(self, tool, args):
        return ""

    def dispatch(self, tool, args):
        return self.results[tool]


def _results(nmap_ok=True):
    return {
        "curl": ToolResult(True, "curl", ["curl", "-i", "http://app.acme.test/debug"],
                           CURL_OUT, "", 0, 20, traffic=dict(TRAFFIC)),
        "nmap": ToolResult(nmap_ok, "nmap", ["nmap", "app.acme.test"],
                           NMAP_OUT if nmap_ok else "", "", 0 if nmap_ok else -1, 30,
                           error="" if nmap_ok else "agent unreachable"),
        "httpx": ToolResult(True, "httpx", ["httpx", "-u", "app.acme.test"],
                            "http://app.acme.test [200]", "", 0, 10),
    }


class FindingLinks(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in _ENV}
        os.environ.update(_ENV)
        self.db = os.path.join(_TMP, f"{self._testMethodName}.db")
        self.g = Graph(self.db)
        self.cid = self.g.create_company("Acme")
        self.g.add_scope(self.cid, "include", "*.acme.test")
        self.tid = self.g.create_task(self.cid, "t", "explore acme.test", budget_turns=20)
        self.g.add_intent(self.tid, "probe", "")
        self.intent = self.g.claim_next_intent(self.tid)
        self.eng = Engine(EngineConfig(db_path=self.db, agent_url="http://127.0.0.1:9",
                                       agent_token=""))
        uisettings.save_settings(self.eng.cfg_dict, {
            "pb_mode": "off", "approve_tool_calls": "off", "repeat_window_minutes": 30})
        self.fake = FakeDispatcher(_results())
        self.eng._dispatcher = lambda cid: self.fake

    def tearDown(self):
        os.environ.pop("STUB_WORKER_TURNS", None)
        try:
            os.remove(_ENV["ARTEXNX_UI_SETTINGS"])
        except OSError:
            pass
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # -- helpers --
    def _work(self, *turns):
        os.environ["STUB_WORKER_TURNS"] = json.dumps(list(turns))
        self.eng.run_worker(self.tid, self.intent)
        fs = self.g.list_findings(self.tid)
        self.assertEqual(len(fs), 1)
        return fs[0]

    def _trace(self, tool):
        r = self.g.one("SELECT id FROM traces WHERE task_id=? AND tool=?"
                       " ORDER BY created_at DESC LIMIT 1", (self.tid, tool))
        return r["id"]

    # -- tests --
    def test_curl_then_finding_links_trace_and_traffic(self):
        f = self._work([_run("curl"), _finding("X-Debug: stacktrace enabled")])
        self.assertEqual(f["trace_id"], self._trace("curl"))
        tr = self.g.one("SELECT * FROM traffic WHERE id=?", (f["traffic_id"],))
        self.assertIsNotNone(tr)
        self.assertEqual(tr["trace_id"], f["trace_id"])
        ctx = reports.build_context(self.g, self.tid)
        rf = ctx["findings"][0]
        self.assertTrue(rf["has_traffic"])
        self.assertEqual(rf["traffic"]["url"], TRAFFIC["url"])
        self.assertEqual(rf["traffic"]["status_code"], 200)

    def test_evidence_from_earlier_command_beats_last_command(self):
        f = self._work([_run("curl")], [_run("nmap")],
                       [_finding("X-Debug: stacktrace enabled")])
        self.assertEqual(f["trace_id"], self._trace("curl"))
        self.assertIsNotNone(f["traffic_id"])   # curl's traffic, not nmap's (none)

    def test_loose_multiline_quote_matches_by_line(self):
        f = self._work([_run("curl")], [_run("nmap")],
                       [_finding('"x-debug: STACKTRACE enabled"\n(also seen elsewhere)')])
        self.assertEqual(f["trace_id"], self._trace("curl"))

    def test_unmatched_evidence_links_last_ok_command(self):
        self.fake.results = _results(nmap_ok=False)
        f = self._work([_run("curl")], [_run("nmap")], [_finding("nothing like this")])
        self.assertEqual(f["trace_id"], self._trace("curl"))   # nmap failed

    def test_unmatched_evidence_links_last_command_when_all_failed(self):
        self.fake.results = _results(nmap_ok=False)
        f = self._work([_run("nmap")], [_finding("nothing like this")])
        self.assertEqual(f["trace_id"], self._trace("nmap"))
        self.assertIsNone(f["traffic_id"])

    def test_no_command_leaves_links_empty(self):
        f = self._work([_finding("X-Debug: stacktrace enabled")])
        self.assertIsNone(f["trace_id"])
        self.assertIsNone(f["traffic_id"])
        self.assertFalse(reports.build_context(self.g, self.tid)["findings"][0]["has_traffic"])

    def test_repeat_guard_links_the_earlier_trace(self):
        # An identical earlier curl in this task: the model's call is not re-run
        # and it is shown that output, so the finding must point at that trace.
        self.eng._exec_tool(self.tid, self.intent, _run("curl"), self.fake, source="rule")
        earlier = self._trace("curl")
        f = self._work([_run("curl")], [_finding("X-Debug: stacktrace enabled")])
        self.assertEqual(self.g.one("SELECT count(*) n FROM traces WHERE tool='curl'")["n"], 1)
        self.assertEqual(f["trace_id"], earlier)
        self.assertEqual(f["traffic_id"], self.g.traffic_for_trace(earlier))

    def test_export_import_keeps_links(self):
        self._work([_run("curl")], [_finding("X-Debug: stacktrace enabled")])
        new_cid, _ = self.g.import_target(self.g.export_target(self.cid), "Acme copy")
        new_tid = next(t["id"] for t in self.g.list_tasks(new_cid))
        f = self.g.list_findings(new_tid)[0]
        self.assertNotEqual(f["trace_id"], self._trace("curl"))   # remapped
        tr = self.g.one("SELECT task_id FROM traces WHERE id=?", (f["trace_id"],))
        self.assertEqual(tr["task_id"], new_tid)
        traffic = self.g.one("SELECT trace_id FROM traffic WHERE id=?", (f["traffic_id"],))
        self.assertEqual(traffic["trace_id"], f["trace_id"])

    def test_import_drops_links_to_rows_not_in_bundle(self):
        self._work([_run("curl")], [_finding("X-Debug: stacktrace enabled")])
        data = self.g.export_target(self.cid)
        data["traces"], data["traffic"] = [], []
        new_cid, _ = self.g.import_target(data, "Acme partial")
        new_tid = next(t["id"] for t in self.g.list_tasks(new_cid))
        f = self.g.list_findings(new_tid)[0]
        self.assertIsNone(f["trace_id"])
        self.assertIsNone(f["traffic_id"])


class Migration(unittest.TestCase):
    def test_old_db_gains_columns_and_keeps_findings_unlinked(self):
        path = os.path.join(_TMP, "old.db")
        Graph(path)   # current schema, then strip the new columns like a 0.45.4 DB
        con = sqlite3.connect(path)
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("DROP INDEX idx_traffic_trace")
        for tbl in ("findings", "traffic"):
            con.execute(f"ALTER TABLE {tbl} DROP COLUMN trace_id")
        con.execute("INSERT INTO companies(id,name,created_at) VALUES('c1','Acme',0)")
        con.execute("INSERT INTO tasks(id,company_id,title,goal,created_at,updated_at)"
                    " VALUES('t1','c1','t','g',0,0)")
        con.execute("INSERT INTO findings(id,task_id,title,created_at,updated_at)"
                    " VALUES('f1','t1','old finding',0,0)")
        con.commit()
        con.close()
        g = Graph(path)
        for tbl in ("findings", "traffic"):
            cols = {r["name"] for r in g._conn.execute(f"PRAGMA table_info({tbl})")}
            self.assertIn("trace_id", cols)
        self.assertIsNone(g.get_finding("f1")["trace_id"])


if __name__ == "__main__":
    unittest.main()
