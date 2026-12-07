"""Regression tests: finding retests as jobs (0.50.0).

Engine.run_retester: replay of the recorded command first (no model call when
the evidence reappears; replay never concludes "fixed"), then the model
retester with ONE run_tool per turn, `retest_max_turns`, model errors caught
(rate limit -> interrupted, other -> failed), traces recorded as role
"retester", verdict status effects (fixed / regressed / false_positive kept).
WebUI: queueing (409 when active), queue entries, restart reconcile, the
Retest section, the API and the CLI prefix lookup.

The reasoner and the tool agent are faked; no network, no claude.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-retest-")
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

import uisettings  # noqa: E402
from agents.llm import LLMError, LLMRateLimitError, LLMResult  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402
from tools import ToolResult  # noqa: E402

EVIDENCE = "X-Debug: stacktrace enabled"
HIT = f"HTTP/1.1 200 OK\n{EVIDENCE}\n<html>debug</html>"
MISS = "HTTP/1.1 200 OK\n<html>ok</html>"


class FakeDispatcher:
    """Answers each dispatch with the next canned output (last one repeats)."""

    def __init__(self, outputs, ok=True):
        self.outputs, self.ok, self.calls = list(outputs), ok, []

    def precheck(self, tool, args):
        return ""

    def dispatch(self, tool, args):
        self.calls.append((tool, args))
        out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if not self.ok:
            return ToolResult(False, tool, [], "", "", -1, 0, error="SCOPE DENIED: excluded")
        return ToolResult(True, tool, [tool, str(args.get("target", ""))], out, "", 0, 7)


class FakeDriver:
    """decide() returns the scripted decisions turn by turn, or raises."""

    def __init__(self, turns=(), raise_exc=None):
        self.turns, self.raise_exc, self.calls = list(turns), raise_exc, []

    def decide(self, system, user):
        self.calls.append(user)
        if self.raise_exc:
            raise self.raise_exc
        acts = self.turns.pop(0) if self.turns else []
        return {"thought": "t", "actions": acts}, LLMResult("x", 100, 20, 0.0, "fake")


def _run(target="http://app.acme.test/debug"):
    return {"type": "run_tool", "tool": "curl", "args": {"target": target}}


def _verdict(result, note="n"):
    return {"type": "record_finding_retest_result", "result": result, "note": note}


class EngineRetest(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(_TMP, f"{self._testMethodName}.db")
        self.g = Graph(self.db)
        self.cid = self.g.create_company("Acme")
        self.g.add_scope(self.cid, "include", "*.acme.test")
        self.tid = self.g.create_task(self.cid, "t", "g", budget_turns=1)
        self.iid = self.g.add_intent(self.tid, "probe")
        self.trace = self.g.add_trace(self.tid, "worker", "curl", ["curl", "x"], HIT, "", 0, 5,
                                      intent_id=self.iid,
                                      args={"target": "http://app.acme.test/debug"})
        self.fid = self.g.add_finding(self.tid, "Debug header", severity="low",
                                      intent_id=self.iid, evidence=EVIDENCE,
                                      trace_id=self.trace)
        self.eng = Engine(EngineConfig(db_path=self.db, agent_url="http://127.0.0.1:9",
                                       agent_token=""))
        uisettings.save_settings(self.eng.cfg_dict, {"approve_tool_calls": "off",
                                                     "retest_max_turns": 3})

    def tearDown(self):
        try:
            os.remove(uisettings.settings_path(self.eng.cfg_dict))
        except OSError:
            pass

    def _go(self, outputs, turns=(), raise_exc=None, ok=True, status=None):
        if status:
            self.g.set_finding_status(self.fid, status)
        self.fake = FakeDispatcher(outputs, ok)
        self.drv = FakeDriver(turns, raise_exc)
        self.eng._dispatcher = lambda cid: self.fake
        self.eng._llm = lambda role: self.drv
        rid = self.g.queue_retest(self.fid, "patched in the latest release", "jane")
        out = self.eng.run_retester(self.fid, retest_id=rid)
        return out, self.g.get_retest(rid)

    def test_replay_hit_needs_no_model(self):
        out, r = self._go([HIT])
        self.assertEqual((out["result"], r["source"], r["status"]),
                         ("still_reproducible", "replay", "done"))
        self.assertEqual(self.drv.calls, [])
        self.assertEqual(self.fake.calls, [("curl", {"target": "http://app.acme.test/debug"})])
        tids = json.loads(r["trace_ids"])
        self.assertEqual(len(tids), 1)
        self.assertEqual(self.g.get_trace(tids[0])["role"], "retester")
        self.assertEqual(self.g.get_finding(self.fid)["status"], "open")
        self.assertEqual(r["tokens"], 0)

    def test_miss_goes_to_model_one_tool_per_turn_then_fixed(self):
        out, r = self._go([MISS], turns=[[_run(), _run("http://app.acme.test/other")],
                                         [_verdict("fixed", "header gone")]])
        self.assertEqual((out["result"], r["source"]), ("fixed", "llm"))
        self.assertEqual(len(self.fake.calls), 2)          # replay + ONE of the two
        self.assertIn("REPLAY OUTPUT", self.drv.calls[0])
        self.assertIn("only ONE run_tool", self.drv.calls[1])
        self.assertIn("patched in the latest release", self.drv.calls[0])
        self.assertEqual(r["tokens"], 240)
        self.assertEqual(len(json.loads(r["trace_ids"])), 2)
        self.assertEqual(self.g.get_finding(self.fid)["status"], "fixed")
        roles = {x["role"] for x in self.g.q("SELECT role FROM traces WHERE id!=?",
                                              (self.trace,))}
        self.assertEqual(roles, {"retester"})

    def test_regressed_reopens_fixed_finding(self):
        out, r = self._go([HIT], status="fixed")
        self.assertEqual(out["result"], "still_reproducible")
        self.assertEqual(r["regressed"], 1)
        self.assertEqual(self.g.get_finding(self.fid)["status"], "open")

    def test_false_positive_status_kept(self):
        self._go([MISS], turns=[[_verdict("fixed")]], status="false_positive")
        self.assertEqual(self.g.get_finding(self.fid)["status"], "false_positive")

    def test_cannot_confirm_changes_nothing(self):
        self._go([MISS], turns=[[_verdict("cannot_confirm")]], status="verified")
        self.assertEqual(self.g.get_finding(self.fid)["status"], "verified")

    def test_rate_limit_interrupts_error_fails(self):
        out, r = self._go([MISS], raise_exc=LLMRateLimitError("usage limit reached"))
        self.assertEqual((out["status"], r["status"]), ("interrupted", "interrupted"))
        self.assertIn("usage limit", r["error"])
        self.assertEqual(r["result"], "")
        self.assertEqual(len(json.loads(r["trace_ids"])), 1)   # the replay is kept
        out, r = self._go([MISS], raise_exc=LLMError("no JSON in reply"))
        self.assertEqual(r["status"], "failed")

    def test_turn_limit_inconclusive(self):
        uisettings.save_settings(self.eng.cfg_dict, {"retest_max_turns": 2})
        out, r = self._go([MISS], turns=[[_run()], [_run()], [_verdict("fixed")]])
        self.assertEqual(out["result"], "cannot_confirm")
        self.assertIn("2 turns", r["note"])
        self.assertEqual(len(self.drv.calls), 2)

    def test_replay_refused_never_fixed_by_replay(self):
        _out, r = self._go([MISS], ok=False, turns=[[_verdict("cannot_confirm", "excluded")]])
        self.assertEqual(r["source"], "llm")
        self.assertEqual(len(self.drv.calls), 1)
        self.assertIn("SCOPE DENIED", self.drv.calls[0])

    def test_command_without_stored_args_not_replayed(self):
        with self.g.tx() as c:
            c.execute("UPDATE traces SET args='{}' WHERE id=?", (self.trace,))
        _out, r = self._go([HIT], turns=[[_verdict("cannot_confirm")]])
        self.assertEqual(self.fake.calls, [])
        self.assertIn("no stored arguments", self.drv.calls[0])
        self.assertEqual(r["source"], "llm")

    def test_cli_path_creates_job(self):
        self.eng._dispatcher = lambda cid: FakeDispatcher([HIT])
        self.eng._llm = lambda role: FakeDriver()
        out = self.eng.run_retester(self.fid, "note from cli")
        r = self.g.get_retest(out["retest_id"])
        self.assertEqual((r["status"], r["requested_by"], r["fix_note"]),
                         ("done", "cli", "note from cli"))

    def test_export_import_keeps_jobs_and_remaps_traces(self):
        self._go([HIT])
        rid_active = self.g.queue_retest(self.fid)
        data = self.g.export_target(self.cid)
        _new, idmap = self.g.import_target(data, new_name="Acme copy")
        rows = {r["id"]: r for r in self.g.list_retests(idmap[self.fid])}
        self.assertEqual(rows[idmap[rid_active]]["status"], "interrupted")
        done = next(r for r in rows.values() if r["status"] == "done")
        for t in json.loads(done["trace_ids"]):
            self.assertIsNotNone(self.g.get_trace(t))
            self.assertEqual(self.g.get_trace(t)["task_id"], idmap[self.tid])

    def test_migrates_old_retests_table(self):
        path = os.path.join(_TMP, "old.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE retests (id TEXT PRIMARY KEY, finding_id TEXT NOT NULL, "
                  "result TEXT NOT NULL, note TEXT DEFAULT '', created_at REAL NOT NULL)")
        c.execute("INSERT INTO retests VALUES ('r1','f1','fixed','',1.0)")
        c.commit()
        c.close()
        g = Graph(path)
        r = g.get_retest("r1")
        self.assertEqual((r["status"], r["trace_ids"], r["tokens"]), ("done", "[]", 0))


class WebRetest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.M = webapp
        cls.client = webapp.app.test_client()
        cls.g = Graph(webapp.CFG["db_path"])
        cls.cid = cls.g.create_company(f"Acme retest {os.getpid()}")
        cls.tid = cls.g.create_task(cls.cid, "t", "g")
        cls.queued = []
        cls._orig = webapp.enqueue_retest
        webapp.enqueue_retest = lambda rid: cls.queued.append(rid) or "queued"

    @classmethod
    def tearDownClass(cls):
        cls.M.enqueue_retest = cls._orig

    def _finding(self, title="Open redirect <b>x</b>"):
        return self.g.add_finding(self.tid, title, severity="medium", evidence="Location: //x")

    def test_queue_and_conflict(self):
        fid = self._finding()
        r = self.client.post(f"/api/v1/findings/{fid}/retests", json={"note": "fixed it"})
        self.assertEqual(r.status_code, 202, r.data)
        j = r.get_json()
        j = j.get("data", j)
        self.assertEqual((j["status"], j["fix_note"]), ("queued", "fixed it"))
        self.assertEqual(self.queued[-1], j["id"])
        r = self.client.post(f"/api/v1/findings/{fid}/retests", json={})
        self.assertEqual(r.status_code, 409)
        lst = self.client.get(f"/api/v1/findings/{fid}/retests").get_json()
        self.assertEqual(len(lst["data"] if isinstance(lst, dict) else lst), 1)
        self.assertEqual(self.client.post(f"/api/v1/findings/{fid}/retests",
                                          json={"note": "x" * 2001}).status_code, 400)

    def test_queue_entry_rendered(self):
        fid = self._finding("Queue me <i>now</i>")
        r = self.M.svc_retest_finding(fid)
        entry = self.M.RETEST_PREFIX + r["id"]
        with self.M._QLOCK:
            self.M.RUN_STATE[entry] = "queued"
            self.M._QUEUED.append(entry)
        try:
            items = self.M._queue_items(self.g)
            it = next(i for i in items if i["id"] == entry)
            self.assertEqual((it["kind"], it["href"]), ("retest", f"/finding/{fid}"))
            self.assertTrue(it["title"].startswith("Retest: Queue me"))
            html = self.M._render_queue_card(self.g) if hasattr(self.M, "_render_queue_card") \
                else ""
            self.assertNotIn("<i>now</i>", html)
            api = self.client.get("/api/tasks").get_json()
            self.assertTrue(any(x.get("kind") == "retest" and x["id"] == entry for x in api))
            self.assertEqual(self.M.reorder_queue([entry])[0], entry)
        finally:
            with self.M._QLOCK:
                self.M.RUN_STATE.pop(entry, None)
                if entry in self.M._QUEUED:
                    self.M._QUEUED.remove(entry)

    def test_restart_reconcile(self):
        f1, f2, f3 = self._finding("a"), self._finding("b"), self._finding("c")
        orphan = self.g.queue_retest(f1)
        clean = self.g.queue_retest(f2)
        self.g.set_retest_status(clean, "interrupted", self.M.RETEST_RESTART_NOTE)
        old = self.g.queue_retest(f3)
        self.g.set_retest_status(old, "interrupted", "usage limit")
        self.queued.clear()
        os.environ["ARTEXNX_AUTO_RESUME"] = "1"
        try:
            self.M._reconcile_retests()
        finally:
            os.environ.pop("ARTEXNX_AUTO_RESUME", None)
        self.assertEqual(self.g.get_retest(orphan)["status"], "interrupted")
        self.assertIn("uncleanly", self.g.get_retest(orphan)["error"])
        self.assertEqual(self.g.get_retest(clean)["status"], "queued")
        self.assertEqual(self.g.get_retest(old)["status"], "interrupted")
        self.assertEqual(self.queued, [clean])

    def test_run_retest_entry_marks_failed_on_crash(self):
        fid = self._finding()
        rid = self.g.queue_retest(fid)

        class Boom:
            def run_retester(self, *a, **k):
                raise RuntimeError("engine exploded")
        orig = self.M._engine
        self.M._engine = lambda: Boom()
        try:
            self.M._run_retest(self.M.RETEST_PREFIX + rid)
        finally:
            self.M._engine = orig
        r = self.g.get_retest(rid)
        self.assertEqual(r["status"], "failed")
        self.assertIn("engine exploded", r["error"])

    def test_details_section_and_table_column(self):
        fid = self._finding("Shown <script>x</script>")
        tr = self.g.add_trace(self.tid, "retester", "curl", ["curl", "http://a.acme.test"],
                              "o", "", 0, 3)
        rid = self.g.queue_retest(fid, "note <b>bold</b>")
        self.g.finish_retest(rid, "still_reproducible", "same <i>header</i>", "llm", [tr], 99)
        self.g.queue_retest(fid)
        html = self.client.get(f"/finding/{fid}/view").get_data(as_text=True)
        self.assertIn("<h3>Retest</h3>", html)
        self.assertIn("Retest queued…", html)          # button disabled while active
        self.assertIn('data-active=\'1\'', html)
        self.assertIn("Still reproducible", html)
        self.assertIn("note &lt;b&gt;bold&lt;/b&gt;", html)
        self.assertNotIn("<i>header</i>", html)
        self.assertIn(f"data-trace='{tr}'", html)
        frag = self.client.get(f"/finding/{fid}/retests/view").get_data(as_text=True)
        self.assertTrue(frag.startswith("<div class='fd-rt'"))
        rows, _ = self.g.query_findings({"task_id": [self.tid], "title": "Shown"},
                                        "found", True, 10, 0)
        self.assertEqual(rows[0]["retest"], "queued")

    def test_form_fallback_and_settings(self):
        fid = self._finding()
        r = self.client.post(f"/finding/{fid}/retest", data={"note": "n"})
        self.assertEqual(r.status_code, 302)
        self.assertIsNotNone(self.g.active_retest(fid))
        r = self.client.patch("/api/v1/settings/retest", json={"retest_max_turns": 6})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(uisettings.load_settings(self.M.CFG)["retest_max_turns"], 6)
        self.assertEqual(self.client.patch("/api/v1/settings/retest",
                                           json={"retest_max_turns": 0}).status_code, 400)


class CliPrefix(unittest.TestCase):
    def test_ambiguous_and_unknown_prefix(self):
        db = os.path.join(_TMP, "cli.db")
        g = Graph(db)
        cid = g.create_company("Acme cli")
        tid = g.create_task(cid, "t", "g")
        g.add_finding(tid, "f", severity="low")
        env = {**os.environ, "ARTEXNX_DB": db}
        r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "run_task.py"),
                            "retest", "zzzzzzzz"], capture_output=True, text=True, env=env,
                           check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no finding matches", r.stderr)


if __name__ == "__main__":
    unittest.main()
