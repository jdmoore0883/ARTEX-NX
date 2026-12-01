"""Regression tests (0.42.0): LLM decisions that can never become a rule are
counted in rule_obs_rollup instead of being stored as rule_observations rows;
the one-time migration folds existing ones; KPIs and averages stay exact; the
default automation mode is assist.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import learning  # noqa: E402
import uisettings  # noqa: E402
from graph import Graph  # noqa: E402

GOOD = ("host|any", "httpx", '{"target": "https://{host}"}')        # promotable
UNKNOWN = ("unknown", "curl", '{"target": "https://www.acme.test"}')  # not
FIXED = ("host|any", "curl", '{"target": "https://acme.test"}')       # no token


class RollupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="artexnx-rollup-")
        self.path = os.path.join(self.tmp, "x.db")

    def test_count_unpromotable_stores_no_decision(self):
        g = Graph(self.path)
        g.record_observation(*GOOD, "llm", company_id="c1", est_tokens=1000)
        g.record_observation(*GOOD, "rule", company_id="c1", est_tokens=1000)
        g.count_unpromotable("c1", 3000)
        g.count_unpromotable("c1", 0)
        self.assertEqual(g.one("SELECT COUNT(*) n FROM rule_observations")["n"], 2)
        k = g.playbook_kpis()
        self.assertEqual(k["decisions_llm"], 3)        # 1 row + 2 counted
        self.assertEqual(k["local_pct"], 25)           # 1 / (1 + 3)
        self.assertEqual(g.avg_llm_tokens(), 2000)     # (1000+3000)/2, 0-token excluded
        self.assertEqual(g.avg_llm_tokens("host|any"), 1000)
        self.assertEqual([c["signature"] for c in learning.candidates(g)], ["host|any"])

    def test_migration_folds_and_runs_once(self):
        g = Graph(self.path)
        # simulate a pre-0.42.0 DB: rows already stored, migration not yet run
        g._conn.execute("DELETE FROM schema_marks")
        t0 = time.mktime((2026, 11, 1, 12, 0, 0, 0, 0, 0)) - time.timezone
        for i, (sig, est) in enumerate(((UNKNOWN, 500), (UNKNOWN, 700),
                                        (FIXED, 0), (GOOD, 900))):
            g._conn.execute(
                "INSERT INTO rule_observations(id,created_at,company_id,signature,tool,"
                "args_sig,source,rule_id,est_tokens) VALUES(?,?,?,?,?,?,'llm','',?)",
                (f"o{i}", t0, "c1", *sig, est))
        # covered by a rule: must be kept even though it is not promotable
        g._conn.execute(
            "INSERT INTO rule_observations(id,created_at,company_id,signature,tool,"
            "args_sig,source,rule_id,est_tokens) VALUES('ok',?,?,?,?,?,'llm','r1',100)",
            (t0, "c1", *FIXED))
        g._conn.commit()
        before = g.playbook_kpis()
        avg_before = g.avg_llm_tokens()
        g.close()

        g = Graph(self.path)
        left = {r["id"] for r in g.q("SELECT id FROM rule_observations")}
        self.assertEqual(left, {"o3", "ok"})
        roll = dict(g.one("SELECT * FROM rule_obs_rollup"))
        self.assertEqual(roll, {"company_id": "c1", "day": "2026-11-01", "llm_decisions": 3,
                                "llm_tokens": 1200, "tokened_decisions": 2})
        self.assertEqual(g.playbook_kpis(), before)
        self.assertEqual(g.avg_llm_tokens(), avg_before)
        g.close()

        # second open: marker present, nothing re-folded
        g = Graph(self.path)
        self.assertEqual(g.one("SELECT llm_decisions n FROM rule_obs_rollup")["n"], 3)
        self.assertEqual(g.one("SELECT COUNT(*) n FROM schema_marks")["n"], 1)

    def test_migration_failure_leaves_db_unchanged(self):
        g = Graph(self.path)
        g._conn.execute("DELETE FROM schema_marks")
        g._conn.execute(
            "INSERT INTO rule_observations(id,created_at,company_id,signature,tool,"
            "args_sig,source,est_tokens) VALUES('u',0,'c1',?,?,?,'llm',5)", UNKNOWN)
        g._conn.commit()
        g.close()
        lock = sqlite3.connect(self.path, timeout=0)
        lock.execute("BEGIN IMMEDIATE")  # hold the write lock
        try:
            orig = sqlite3.connect

            def short(*a, **kw):
                kw["timeout"] = 0.1
                return orig(*a, **kw)
            sqlite3.connect = short
            try:
                g = Graph(self.path)
            finally:
                sqlite3.connect = orig
        except sqlite3.OperationalError:
            g = None  # the schema/ALTER step itself may hit the lock; also fine
        finally:
            lock.rollback()
            lock.close()
        if g is not None:
            g.close()
        g = Graph(self.path)  # retries and succeeds once the lock is gone
        self.assertEqual(g.one("SELECT COUNT(*) n FROM rule_observations")["n"], 0)
        self.assertEqual(g.one("SELECT llm_decisions n FROM rule_obs_rollup")["n"], 1)


class WorkerPath(unittest.TestCase):
    """run_worker end to end (stub LLM, dead tool agent): an unattributable
    decision is counted, a templatable one is stored as before."""

    def _run(self, target, with_asset):
        import json
        tmp = tempfile.mkdtemp(prefix="artexnx-wk-")
        env = {"ARTEXNX_CONFIG": os.path.join(tmp, "none.json"),
               "ARTEXNX_DB": os.path.join(tmp, "x.db"),
               "ARTEXNX_UI_SETTINGS": os.path.join(tmp, "ui.json"),
               "ARTEXNX_LOG_DIR": os.path.join(tmp, "logs"),
               "ARTEXNX_PLAYBOOKS_DIR": os.path.join(tmp, "pb"),
               "ARTEXNX_LLM_CMD": f"{sys.executable} {os.path.join(HERE, 'stub_llm.py')}",
               "STUB_WORKER_ACTIONS": json.dumps([{"type": "run_tool", "tool": "httpx",
                                                   "args": {"target": target}}])}
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            from orchestrator import Engine, EngineConfig
            g = Graph(env["ARTEXNX_DB"])
            cid = g.create_company("Acme")
            g.add_scope(cid, "include", "*.acme.test")
            if with_asset:
                g.upsert_asset(cid, "subdomain", "app.acme.test")
            tid = g.create_task(cid, "t", "explore acme.test", budget_turns=5)
            g.add_intent(tid, "probe", "")
            intent = g.claim_next_intent(tid)
            eng = Engine(EngineConfig(db_path=env["ARTEXNX_DB"],
                                      agent_url="http://127.0.0.1:9", agent_token=""))
            uisettings.save_settings(eng.cfg_dict, {"pb_mode": "suggest",
                                                    "approve_tool_calls": "off"})
            eng.run_worker(tid, intent)
            return (g.one("SELECT COUNT(*) n FROM rule_observations WHERE source='llm'")["n"],
                    g.one("SELECT COALESCE(SUM(llm_decisions),0) n FROM rule_obs_rollup")["n"])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_unattributable_is_counted_not_stored(self):
        self.assertEqual(self._run("https://nowhere.acme.test", False), (0, 1))

    def test_templatable_is_stored(self):
        self.assertEqual(self._run("https://app.acme.test", True), (1, 0))


class DefaultModeTests(unittest.TestCase):
    def test_default_and_fallback_are_assist(self):
        tmp = tempfile.mkdtemp(prefix="artexnx-ui-")
        cfg = {"db_path": os.path.join(tmp, "x.db")}
        self.assertEqual(uisettings.load_settings(cfg)["pb_mode"], "assist")
        self.assertEqual(uisettings.sanitize_pb({"pb_mode": "bogus"})["pb_mode"], "assist")
        self.assertEqual(uisettings.save_settings(cfg, {"pb_mode": "suggest"})["pb_mode"],
                         "suggest")


if __name__ == "__main__":
    unittest.main()
