"""Regression tests: task final statuses, DB-as-source-of-truth, clean-shutdown
resume and the 'capped' repair migration.

Run:  python3 -m unittest discover -s tests      (or: pytest tests)

No live target, tool agent or `claude` needed: the reasoner is tests/stub_llm.py
(ARTEXNX_LLM_CMD) and the tool agent URL points at a dead port.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-test-")

# Everything the harness/WebUI reads at import time must point into _TMP.
os.environ.update({
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_LLM_CMD": f"{sys.executable} {os.path.join(HERE, 'stub_llm.py')}",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
})
os.environ.pop("ARTEXNX_AUTO_RESUME", None)
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402

DB = os.environ["ARTEXNX_DB"]


def _new_task(g: Graph, budget_turns: int = 40) -> str:
    cid = g.create_company("Acme")
    return g.create_task(cid, "test", "explore acme.test", budget_turns=budget_turns)


def _engine(rounds: int = 12) -> Engine:
    return Engine(EngineConfig(db_path=DB, agent_url=os.environ["ARTEXNX_AGENT_URL"],
                               agent_token="", max_planner_rounds=rounds))


class EngineFinalStatus(unittest.TestCase):
    """orchestrator.run_task must always leave a FINAL status in the DB."""

    def tearDown(self):
        os.environ.pop("STUB_PLANNER", None)

    def test_budget_exhaustion_is_capped_not_wrapup(self):
        g = Graph(DB)
        tid = _new_task(g, budget_turns=2)
        os.environ["STUB_PLANNER"] = "dispatch"
        res = _engine().run_task(tid)
        self.assertEqual(res["status"], "capped")
        self.assertEqual(g.get_task(tid)["status"], "capped")

    def test_planner_round_limit_is_capped(self):
        g = Graph(DB)
        tid = _new_task(g, budget_turns=100)
        os.environ["STUB_PLANNER"] = "idle"
        self.assertEqual(_engine(rounds=2).run_task(tid)["status"], "capped")

    def test_proved_goal_is_done(self):
        g = Graph(DB)
        tid = _new_task(g)
        os.environ["STUB_PLANNER"] = "prove"
        self.assertEqual(_engine().run_task(tid)["status"], "done")


class CappedMigration(unittest.TestCase):
    """Rows left behind by older versions are repaired to 'capped'."""

    def test_repairs_wrapup_and_budget_spent_interrupted(self):
        g = Graph(DB)
        wrap = _new_task(g, budget_turns=5)
        spent = _new_task(g, budget_turns=5)
        midrun = _new_task(g, budget_turns=5)
        g.set_task_status(wrap, "wrapup")
        g.set_task_status(spent, "interrupted")
        g.add_spend(spent, turns=5)
        g.set_task_status(midrun, "interrupted")
        g.add_spend(midrun, turns=2)

        g2 = Graph(DB)   # migration runs on open
        self.assertGreaterEqual(g2.migrated_capped, 2)
        self.assertEqual(g2.get_task(wrap)["status"], "capped")
        self.assertEqual(g2.get_task(spent)["status"], "capped")
        self.assertEqual(g2.get_task(midrun)["status"], "interrupted")
        self.assertEqual(Graph(DB).migrated_capped, 0)   # idempotent


class WebUIStatusAndResume(unittest.TestCase):
    """WebUI: DB is the source of truth; clean stop records + resumes tasks."""

    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.app = webapp

    def setUp(self):
        a = self.app
        a.RUN_STATE.clear()
        with a._QLOCK:
            a._QUEUED.clear()
        a._SHUTTING_DOWN.clear()
        a.uisettings.save_settings(a.CFG, {"auto_resume_tasks": True})
        os.environ.pop("STUB_PLANNER", None)
        os.environ.pop("ARTEXNX_AUTO_RESUME", None)
        # Don't start the real worker thread; enqueue_task only needs the queue.
        self._orig_worker = a._ensure_worker
        a._ensure_worker = lambda: None

    def tearDown(self):
        self.app._ensure_worker = self._orig_worker
        while not self.app._RUN_QUEUE.empty():
            self.app._RUN_QUEUE.get_nowait()

    # --- source of truth -------------------------------------------------
    def test_finished_run_shows_db_status_not_memory(self):
        a = self.app
        g = Graph(DB)
        tid = _new_task(g, budget_turns=2)
        a.RUN_STATE[tid] = "running"
        os.environ["STUB_PLANNER"] = "dispatch"
        a._run_one(tid)
        self.assertNotIn(tid, a.RUN_STATE)
        self.assertEqual(a._task_state(g.get_task(tid)), "capped")

    def test_crashing_run_marks_db_failed(self):
        a = self.app
        g = Graph(DB)
        tid = _new_task(g)
        a.RUN_STATE[tid] = "running"
        g.set_task_status(tid, "running")
        orig = a._engine

        class Boom:
            def run_task(self, _tid):
                raise RuntimeError("boom")
        a._engine = Boom
        try:
            a._run_one(tid)
        finally:
            a._engine = orig
        self.assertEqual(g.get_task(tid)["status"], "failed")
        self.assertNotIn(tid, a.RUN_STATE)

    def test_stale_memory_state_cannot_override_db(self):
        a = self.app
        g = Graph(DB)
        tid = _new_task(g)
        g.set_task_status(tid, "capped")
        a.RUN_STATE[tid] = "done"          # e.g. a leftover from older code
        self.assertEqual(a._task_state(g.get_task(tid)), "capped")
        a.RUN_STATE[tid] = "running"       # live states still win
        self.assertEqual(a._task_state(g.get_task(tid)), "running")

    # --- clean shutdown + resume -----------------------------------------
    def _simulate_stop(self):
        """Running task + two queued, then a clean stop."""
        a = self.app
        g = Graph(DB)
        run, q1, q2 = _new_task(g), _new_task(g), _new_task(g)
        g.set_task_status(run, "running")
        a.RUN_STATE[run] = "running"
        for t in (q1, q2):
            a.RUN_STATE[t] = "queued"
            a._QUEUED.append(t)
        recorded = a._mark_active_for_resume()
        self.assertEqual(recorded, [run, q1, q2])
        self.assertEqual(g.get_task(run)["status"], "interrupted")
        # the process restarts: memory is gone
        a.RUN_STATE.clear()
        a._QUEUED.clear()
        return g, run, q1, q2

    def test_restart_requeues_in_previous_order(self):
        a = self.app
        g, run, q1, q2 = self._simulate_stop()
        a._reconcile_orphans()
        resumed = a._resume_after_restart()
        self.assertEqual(resumed, [run, q1, q2])
        self.assertEqual(list(a._QUEUED), [run, q1, q2])
        self.assertEqual(g.pending_resumes(), [])
        self.assertEqual(a._resume_after_restart(), [])   # never twice

    def test_auto_resume_off_leaves_tasks_interrupted(self):
        a = self.app
        a.uisettings.save_settings(a.CFG, {"auto_resume_tasks": False})
        g, run, _q1, _q2 = self._simulate_stop()
        self.assertEqual(a._resume_after_restart(), [])
        self.assertEqual(list(a._QUEUED), [])
        self.assertEqual(g.get_task(run)["status"], "interrupted")
        self.assertEqual(g.pending_resumes(), [])

    def test_env_var_overrides_setting(self):
        a = self.app
        os.environ["ARTEXNX_AUTO_RESUME"] = "0"
        self.assertFalse(a._auto_resume_enabled())
        os.environ["ARTEXNX_AUTO_RESUME"] = "1"
        a.uisettings.save_settings(a.CFG, {"auto_resume_tasks": False})
        self.assertTrue(a._auto_resume_enabled())

    def test_shutdown_killed_llm_failure_is_resumed_as_interrupted(self):
        """systemd SIGTERMs the claude subprocess too, so the engine may record
        'failed' around the stop; the resume marker wins."""
        a = self.app
        g, run, _q1, _q2 = self._simulate_stop()
        g.set_task_status(run, "failed")
        self.assertIn(run, a._resume_after_restart())

    def test_task_finished_just_before_stop_is_not_rerun(self):
        a = self.app
        g, run, q1, q2 = self._simulate_stop()
        g.set_task_status(run, "done")
        self.assertEqual(a._resume_after_restart(), [q1, q2])
        self.assertEqual(g.get_task(run)["status"], "done")

    def test_unclean_stop_is_not_auto_resumed(self):
        a = self.app
        g = Graph(DB)
        crashed = _new_task(g, budget_turns=10)
        g.set_task_status(crashed, "running")     # no resume marker (crash/kill)
        a._reconcile_orphans()
        self.assertEqual(g.get_task(crashed)["status"], "interrupted")
        self.assertNotIn(crashed, a._resume_after_restart())

    def test_unclean_stop_with_spent_budget_is_capped(self):
        a = self.app
        g = Graph(DB)
        tid = _new_task(g, budget_turns=3)
        g.add_spend(tid, turns=3)
        g.set_task_status(tid, "running")
        a._reconcile_orphans()
        self.assertEqual(g.get_task(tid)["status"], "capped")


if __name__ == "__main__":
    unittest.main()
