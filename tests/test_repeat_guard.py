"""Regression tests: repeat guard + malformed tool args (0.40.0).

Repeat guard: within ONE task and inside `repeat_window_minutes`, an identical
model-proposed tool call is not re-run (the earlier output goes back to the
model) and an identical planner intent is not re-dispatched. Outside the window,
in another task, for playbook rules / retests, or after a failed run, the call
runs. Malformed `flags` (dict, nested list) are refused by the harness AND the
tool agent instead of being stringified into argv.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-repeat-")
_ENV = {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
}
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

import uisettings  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402
from tools import args_shape_error  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "agent_server_rg", os.path.join(ROOT, "tool-agent", "agent_server.py"))
agent_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_server)

ARGS = {"target": "http://app.acme.test/", "flags": "-title"}


class _Env:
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


class ArgsShape(unittest.TestCase):
    def test_harness_rule(self):
        for ok in ({}, {"flags": ""}, {"flags": "-p 80"}, {"flags": ["-p", "80", 443]}):
            self.assertEqual(args_shape_error("nmap", ok), "", ok)
        for bad in ({"flags": {"silent": True}}, {"flags": [["-p"]]},
                    {"flags": [{"a": 1}]}, {"flags": [True]}, {"flags": 5}):
            self.assertIn("INVALID ARGS", args_shape_error("httpx", bad), bad)
        self.assertIn("INVALID ARGS", args_shape_error("bash", {"cmd": ["ls"]}))
        self.assertEqual(args_shape_error("bash", {"cmd": "ls"}), "")
        self.assertIn("INVALID ARGS", args_shape_error("nmap", ["not", "a", "dict"]))

    def test_agent_rule(self):
        self.assertEqual(agent_server.flags_list({"flags": "-p 80"}, "nmap"), ["-p", "80"])
        self.assertEqual(agent_server.flags_list({"flags": ["-p", 80]}, "nmap"), ["-p", "80"])
        for bad in ({"silent": True}, [["-p"]], [False], 7):
            with self.assertRaises(ValueError, msg=repr(bad)):
                agent_server.flags_list({"flags": bad}, "httpx")


class EngineRepeat(unittest.TestCase):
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
        self.disp = self.eng._dispatcher(self.cid)
        self._window(30)

    def tearDown(self):
        try:
            os.remove(_ENV["ARTEXNX_UI_SETTINGS"])
        except OSError:
            pass
        self.env.__exit__()

    def _window(self, minutes):
        uisettings.save_settings(self.eng.cfg_dict, {"repeat_window_minutes": minutes,
                                                     "approve_tool_calls": "off"})

    def _prior(self, exit_code=0, age_s=0, args=None, task=None):
        tr = self.g.add_trace(task or self.tid, "worker", "httpx",
                              ["httpx", "-u", "http://app.acme.test/"], "EARLIER-OUTPUT",
                              "", exit_code, 12, args=args or ARGS)
        if age_s:
            with self.g.tx() as c:
                c.execute("UPDATE traces SET created_at=? WHERE id=?", (time.time() - age_s, tr))

    def _ntraces(self):
        return self.g._conn.execute("SELECT count(*) FROM traces WHERE task_id=?",
                                    (self.tid,)).fetchone()[0]

    def _run(self, args=None, source="llm"):
        return self.eng._exec_tool(self.tid, self.intent,
                                   {"tool": "httpx", "args": dict(args or ARGS)},
                                   self.disp, source=source)

    def test_identical_call_in_window_is_not_rerun(self):
        self._prior()
        # same args, different key order -> still identical
        out = self._run({"flags": "-title", "target": "http://app.acme.test/"})
        self.assertIn("NOT RUN", out)
        self.assertIn("EARLIER-OUTPUT", out)
        self.assertEqual(self._ntraces(), 1)          # nothing dispatched

    def test_rescan_after_window_runs(self):
        self._prior(age_s=31 * 60)
        self.assertNotIn("NOT RUN", self._run())
        self.assertEqual(self._ntraces(), 2)

    def test_different_args_failed_runs_other_tasks_rules_and_off_run(self):
        self._prior(args={"target": "http://app.acme.test/", "flags": "-sc"})
        self.assertNotIn("NOT RUN", self._run())                       # different args
        self._prior(exit_code=1)
        other = self.g.create_task(self.cid, "o", "g")
        self._prior(task=other)
        n = self._ntraces()
        # the only identical successful run is in ANOTHER task, the local one
        # failed (the agent here is dead, so the new attempt fails too)
        self.assertNotIn("NOT RUN", self._run())
        self.assertEqual(self._ntraces(), n + 1)
        self._prior()                                                  # now an OK one
        self.assertNotIn("NOT RUN", self._run(source="rule"))          # playbook rule
        self.assertNotIn("NOT RUN", self._run(source="retester"))
        self._window(0)
        self.assertNotIn("NOT RUN", self._run())                       # guard off

    def test_invalid_flags_refused_without_asking(self):
        uisettings.save_settings(self.eng.cfg_dict, {"approve_tool_calls": "all"})
        out = self._run({"target": "http://app.acme.test/", "flags": {"silent": True}})
        self.assertIn("INVALID ARGS", out)
        self.assertEqual(self.g.list_approvals(self.tid), [])           # never put to operator

    def test_planner_repeat_intent_skipped_and_reported(self):
        d = {"actions": [{"type": "dispatch_intent", "summary": "Fingerprint app.acme.test"},
                         {"type": "dispatch_intent", "summary": "  fingerprint APP.acme.test "}]}
        self.assertEqual(self.eng.apply_planner(self.tid, d), "dispatched")
        again = {"actions": [{"type": "dispatch_intent", "summary": "Fingerprint app.acme.test"}]}
        self.assertEqual(self.eng.apply_planner(self.tid, again), "idle")
        summaries = [r["summary"] for r in self.g.recent_intents(self.tid)]
        self.assertEqual(summaries.count("Fingerprint app.acme.test"), 1)
        self.assertEqual(len(summaries), 2)                             # + "probe"
        notes = self.eng._planner_notes_block(self.tid)
        self.assertIn("NOT dispatched (repeat)", notes)
        self.assertEqual(self.eng._planner_notes_block(self.tid), "")   # shown once
        self.assertIn("Fingerprint app.acme.test", self.eng._intents_block(self.tid))
        self._window(0)
        self.eng.apply_planner(self.tid, again)
        self.assertEqual([r["summary"] for r in self.g.recent_intents(self.tid)]
                         .count("Fingerprint app.acme.test"), 2)


class WebUIRepeatSetting(unittest.TestCase):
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

    def test_api_and_form(self):
        c = self.M.app.test_client()
        r = c.patch("/api/v1/settings/repeat-guard", json={"repeat_window_minutes": 90})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(uisettings.load_settings(self.M.CFG)["repeat_window_minutes"], 90)
        self.assertEqual(c.get("/api/v1/settings").get_json()["repeat_window_minutes"], 90)
        for bad in (-1, 99_999, "soon"):
            self.assertEqual(c.patch("/api/v1/settings/repeat-guard",
                                     json={"repeat_window_minutes": bad}).status_code, 400, bad)
        self.assertIn("Don't repeat identical tool calls", c.get("/settings").get_data(as_text=True))
        self.assertEqual(c.post("/settings/repeat", data={"repeat_window_minutes": "0"}).status_code, 302)
        self.assertEqual(uisettings.load_settings(self.M.CFG)["repeat_window_minutes"], 0)


if __name__ == "__main__":
    unittest.main()
