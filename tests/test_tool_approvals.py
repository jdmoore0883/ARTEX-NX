"""Regression tests: operator approval of tool calls (0.39.0).

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-approve-")
_ENV = {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
    "ARTEXNX_LLM_CMD": f"{sys.executable} {os.path.join(HERE, 'stub_llm.py')}",
}
os.environ["ARTEXNX_APPROVAL_POLL_SECONDS"] = "0.05"
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

import orchestrator  # noqa: E402
import uisettings  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402

RUN_NMAP = [{"type": "run_tool", "tool": "nmap", "args": {"target": "app.acme.test"}}]


class _Env:
    """Point the harness at this module's temp files for the duration."""

    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in _ENV}
        os.environ.update(_ENV)
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class EngineGate(unittest.TestCase):
    def setUp(self):
        self.env = _Env().__enter__()
        self.db = os.path.join(_TMP, f"e-{self._testMethodName}.db")
        self.g = Graph(self.db)
        self.cid = self.g.create_company("Acme")
        self.g.add_scope(self.cid, "include", "*.acme.test")
        self.tid = self.g.create_task(self.cid, "t", "explore acme.test", budget_turns=10)
        self.g.add_intent(self.tid, "probe", "")
        self.intent = self.g.claim_next_intent(self.tid)
        self.eng = Engine(EngineConfig(db_path=self.db, agent_url="http://127.0.0.1:9",
                                       agent_token=""))

    def tearDown(self):
        os.environ.pop("STUB_WORKER_ACTIONS", None)
        try:
            os.remove(_ENV["ARTEXNX_UI_SETTINGS"])
        except OSError:
            pass
        self.env.__exit__()

    def _mode(self, mode, timeout=60):
        uisettings.save_settings(self.eng.cfg_dict, {"approve_tool_calls": mode,
                                                     "approval_timeout_minutes": timeout})

    def _decide_when_pending(self, status, note=""):
        def worker():
            for _ in range(200):
                p = Graph(self.db).list_approvals(self.tid, "pending")
                if p:
                    Graph(self.db).decide_approval(p[0]["id"], status, note, "operator")
                    return
                time.sleep(0.02)
        th = threading.Thread(target=worker, daemon=True)
        th.start()
        return th

    def _traces(self):
        return self.g._conn.execute("SELECT tool FROM traces WHERE task_id=?",
                                    (self.tid,)).fetchall()

    def test_off_runs_without_asking(self):
        self._mode("off")
        os.environ["STUB_WORKER_ACTIONS"] = json.dumps(RUN_NMAP)
        self.eng.run_worker(self.tid, self.intent)
        self.assertEqual(self.g.list_approvals(self.tid), [])
        self.assertEqual(len(self._traces()), 1)

    def test_approved_call_runs(self):
        self._mode("llm")
        os.environ["STUB_WORKER_ACTIONS"] = json.dumps(RUN_NMAP)
        th = self._decide_when_pending("approved")
        self.eng.run_worker(self.tid, self.intent)
        th.join(5)
        a = self.g.list_approvals(self.tid)
        self.assertEqual([x["status"] for x in a], ["approved"])
        self.assertEqual(json.loads(a[0]["args"]), {"target": "app.acme.test"})
        self.assertEqual(len(self._traces()), 1)

    def test_denied_call_does_not_run(self):
        self._mode("all")
        os.environ["STUB_WORKER_ACTIONS"] = json.dumps(RUN_NMAP)
        th = self._decide_when_pending("denied", "too noisy")
        self.eng.run_worker(self.tid, self.intent)
        th.join(5)
        self.assertEqual(self.g.list_approvals(self.tid)[0]["status"], "denied")
        self.assertEqual(self._traces(), [])          # never reached the tool agent

    def test_denial_text_goes_back_to_the_model(self):
        self._mode("all")
        th = self._decide_when_pending("denied", "too noisy")
        out = self.eng._exec_tool(self.tid, self.intent, RUN_NMAP[0],
                                  self.eng._dispatcher(self.cid))
        th.join(5)
        self.assertIn("NOT RUN", out)
        self.assertIn("too noisy", out)

    def test_timeout_expires_the_call(self):
        self._mode("all", timeout=1)
        clock = iter(range(0, 10_000, 30))           # +30 s per monotonic() call
        with mock.patch.object(orchestrator.time, "monotonic", lambda: next(clock)):
            out = self.eng._exec_tool(self.tid, self.intent, RUN_NMAP[0],
                                      self.eng._dispatcher(self.cid))
        self.assertIn("expired", out)
        self.assertEqual(self.g.list_approvals(self.tid)[0]["status"], "expired")
        self.assertEqual(self._traces(), [])

    def test_out_of_scope_call_is_not_put_to_the_operator(self):
        self._mode("all")
        out = self.eng._exec_tool(self.tid, self.intent,
                                  {"tool": "nmap", "args": {"target": "evil.example.com"}},
                                  self.eng._dispatcher(self.cid))
        self.assertIn("SCOPE DENIED", out)
        self.assertEqual(self.g.list_approvals(self.tid), [])

    def test_llm_mode_skips_playbook_rule_calls(self):
        self._mode("llm")
        self.assertIsNone(self.eng._await_approval(
            self.tid, self.intent, "nmap", {"target": "app.acme.test"}, "rule",
            self.eng._dispatcher(self.cid)))
        self.assertEqual(self.g.list_approvals(self.tid), [])

    def test_stale_pending_expired_at_run_start(self):
        aid = self.g.add_approval(self.tid, None, "nmap", {"target": "app.acme.test"})
        self.g.expire_pending_approvals(self.tid)
        self.assertEqual(self.g.get_approval(aid)["status"], "expired")
        self.assertFalse(self.g.decide_approval(aid, "approved"))   # can't revive it


class WebUIApprovals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = _Env().__enter__()
        cls._saved_mods = {m: sys.modules.pop(m) for m in ("app", "api") if m in sys.modules}
        import app
        cls.M = app
        app.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        for m in ("app", "api"):
            sys.modules.pop(m, None)
        sys.modules.update(cls._saved_mods)
        cls.env.__exit__()

    def setUp(self):
        self.c = self.M.app.test_client()
        self.g = Graph(self.M.CFG["db_path"])
        cid = self.g.create_company("Acme")
        self.tid = self.g.create_task(cid, "t", "explore acme.test")
        self.aid = self.g.add_approval(self.tid, None, "curl",
                                       {"target": "https://app.acme.test/<script>x</script>"})

    def tearDown(self):
        self.g.expire_pending_approvals()

    def test_decide_once_via_api(self):
        r = self.c.post(f"/api/v1/tasks/{self.tid}/approvals/{self.aid}",
                        json={"decision": "deny", "note": "not now"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.g.get_approval(self.aid)["status"], "denied")
        again = self.c.post(f"/api/v1/tasks/{self.tid}/approvals/{self.aid}",
                            json={"decision": "approve"})
        self.assertEqual(again.status_code, 409)
        other = self.g.create_task(self.g.create_company("Other"), "o", "g")
        wrong = self.c.post(f"/api/v1/tasks/{other}/approvals/{self.aid}",
                            json={"decision": "approve"})
        self.assertEqual(wrong.status_code, 404)

    def test_form_route_and_escaping(self):
        html = self.c.get(f"/task/{self.tid}").get_data(as_text=True)
        self.assertIn("Tool calls awaiting approval", html)
        self.assertNotIn("<script>x</script>", html)           # model-supplied args escaped
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("⚑ 1 approval", html)                   # header badge
        page = self.c.get("/approvals").get_data(as_text=True)
        self.assertIn("Approve", page)
        r = self.c.post(f"/task/{self.tid}/approval/{self.aid}", data={"decision": "approve"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.g.get_approval(self.aid)["status"], "approved")
        poll = self.c.get(f"/api/task/{self.tid}").get_json()
        self.assertEqual(poll["approvals_pending"], 0)

    def test_settings(self):
        r = self.c.patch("/api/v1/settings/approvals",
                         json={"approve_tool_calls": "llm", "approval_timeout_minutes": 15})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        s = uisettings.load_settings(self.M.CFG)
        self.assertEqual((s["approve_tool_calls"], s["approval_timeout_minutes"]), ("llm", 15))
        self.assertEqual(self.c.patch("/api/v1/settings/approvals",
                                      json={"approve_tool_calls": "maybe"}).status_code, 400)
        self.assertIn("Approve each tool call", self.c.get("/settings").get_data(as_text=True))
        self.c.patch("/api/v1/settings/approvals", json={"approve_tool_calls": "off"})


if __name__ == "__main__":
    unittest.main()
