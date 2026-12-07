"""Regression test: model/tool-controlled text is HTML-escaped in the WebUI (0.45.4).

Facts, findings, intents and assets carry text the model wrote, often copied
from a target. An XSS probe such as `<img src=x onerror=alert(1)>` saved as a
fact used to run in the operator's browser when the task page loaded (a popup
showing "1"). Every server-rendered page that shows those fields must escape them.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-esc-")
# setdefault, not update: under `discover` another test module may already have
# pointed the (shared, import-once) WebUI at its own temp DB.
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
ESCAPED = "&lt;img src=x onerror=alert(1)&gt;"


class WebUIEscaping(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.client = webapp.app.test_client()
        g = Graph(webapp.CFG["db_path"])
        cls.cid = g.create_company("Acme")
        cls.tid = g.create_task(cls.cid, "t " + XSS, "goal " + XSS)
        g.add_intent(cls.tid, "intent " + XSS)
        g.add_fact(cls.tid, "fact " + XSS)
        g.add_finding(cls.tid, "finding " + XSS, severity="high",
                      evidence="ev " + XSS, poe="observed " + XSS)
        g.upsert_asset(cls.cid, "url", "http://app.acme.test/" + XSS)

    def _check(self, path):
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200, path)
        body = r.get_data(as_text=True)
        self.assertNotIn(XSS, body, path)
        self.assertIn(ESCAPED, body, path)

    def test_task_view(self):
        self._check(f"/task/{self.tid}")

    def test_findings_page(self):
        self._check("/findings")

    def test_target_page(self):
        self._check(f"/target/{self.cid}")

    def test_tasks_page(self):
        self._check("/tasks")


if __name__ == "__main__":
    unittest.main()
