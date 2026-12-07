"""Regression tests: WebUI + REST API reasoner settings (0.36.0) and the
task view's per-backend call summary.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-reasoner-")
_ENV = {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    # never the default 8798: a real artexnx-llm may be running on this host
    "ARTEXNX_LLM_URL": "http://127.0.0.1:9",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
}
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

import uisettings  # noqa: E402
from graph import Graph  # noqa: E402

webapp = None


class ReasonerSettings(unittest.TestCase):
    """The WebUI module binds its DB/settings paths from the environment at
    import. Other test modules import it with THEIR env, so import it here with
    ours and drop it (and restore the env) afterwards."""

    @classmethod
    def setUpClass(cls):
        global webapp
        cls._saved_env = {k: os.environ.get(k) for k in _ENV}
        cls._saved_mods = {m: sys.modules.pop(m) for m in ("app", "api") if m in sys.modules}
        os.environ.update(_ENV)
        import app
        webapp = app

    @classmethod
    def tearDownClass(cls):
        for m in ("app", "api"):
            sys.modules.pop(m, None)
        sys.modules.update(cls._saved_mods)
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def setUp(self):
        try:
            os.remove(_ENV["ARTEXNX_UI_SETTINGS"])
        except OSError:
            pass
        webapp.app.config["TESTING"] = True
        self.c = webapp.app.test_client()

    def test_api_get_defaults_to_claude(self):
        r = self.c.get("/api/v1/settings/reasoner")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()["data"] if "data" in r.get_json() else r.get_json()
        self.assertEqual(d["effective"], {"planner": "claude", "worker": "claude",
                                          "retester": "claude"})
        self.assertEqual(d["llm_unavailable_action"], "pause")
        self.assertNotIn("llm_token", d)
        self.assertIsNone(d["health"])          # no role uses local -> no probe

    def test_api_patch_per_role_and_validation(self):
        r = self.c.patch("/api/v1/settings/reasoner",
                         json={"reasoner_worker": "local",
                               "llm_unavailable_action": "fallback_claude"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        s = uisettings.load_settings(webapp.CFG)
        self.assertEqual(s["reasoner_worker"], "local")
        self.assertEqual(s["llm_unavailable_action"], "fallback_claude")
        st = webapp.svc_reasoner_state(check_health=False)
        self.assertEqual(st["effective"]["worker"], "local")
        self.assertEqual(st["effective"]["planner"], "claude")
        bad = self.c.patch("/api/v1/settings/reasoner", json={"reasoner": "gpt"})
        self.assertEqual(bad.status_code, 400)
        bad = self.c.patch("/api/v1/settings/reasoner", json={"llm_token": "x"})
        self.assertEqual(bad.status_code, 400)

    def test_settings_page_and_form(self):
        r = self.c.get("/settings")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("Reasoner", html)
        self.assertIn("When the local model is unavailable", html)
        r = self.c.post("/settings/reasoner", data={"reasoner": "local",
                                                     "llm_unavailable_action": "pause"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(uisettings.load_settings(webapp.CFG)["reasoner"], "local")
        # local in use now -> the card probes health (dead port -> unreachable)
        self.assertIn("unreachable", self.c.get("/settings").get_data(as_text=True))

    def test_task_view_shows_backends(self):
        g = Graph(webapp.CFG["db_path"])
        cid = g.create_company("Acme")
        tid = g.create_task(cid, "t", "explore acme.test")
        g.record_llm(tid, "planner", 10, 5, backend="local:default")
        g.record_llm(tid, "worker", 10, 5, backend="claude:default (fallback)")
        g.record_llm(tid, "worker", 1, 1, backend="local:default")
        summ = g.llm_backend_summary(tid)
        self.assertEqual(summ[0], {"backend": "local:default", "calls": 2, "tokens": 17})
        html = self.c.get(f"/task/{tid}").get_data(as_text=True)
        self.assertIn("local:default ×2", html)
        api = self.c.get(f"/api/v1/tasks/{tid}").get_json()
        d = api.get("data", api)
        self.assertEqual(len(d["llm_backends"]), 2)


if __name__ == "__main__":
    unittest.main()
