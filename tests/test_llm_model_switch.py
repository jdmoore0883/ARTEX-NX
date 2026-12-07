"""Regression tests: installing / switching the local model from the WebUI (0.38.0).

The WebUI is unprivileged: it writes an update request carrying a whitelisted
`llm_model`, and the ROOT updater maps it to fixed installer flags. Covers the
harness side (write_request), the root updater (read_request + argv), and the
WebUI/API service (pins not configured -> refused; configured -> request).

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-llmswitch-")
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

import updater  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "artexnx_updater", os.path.join(ROOT, "scripts", "artexnx-updater.py"))
root_updater = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(root_updater)


def _conf(tmp: str) -> dict:
    req_dir = os.path.join(tmp, "req")
    os.makedirs(req_dir, exist_ok=True)
    return {"REPO": "acme/artex-nx", "REF": "dev", "PREFIX": tmp, "REQUEST_DIR": req_dir}


class HarnessWriteRequest(unittest.TestCase):
    def test_llm_model_written_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = _conf(tmp)
            req = updater.write_request("dev", 0, "operator", "0.38.0", conf=conf,
                                        llm_model="test")
            self.assertEqual(req["llm_model"], "test")
            with open(updater.request_path(conf)) as f:
                self.assertEqual(json.load(f)["llm_model"], "test")
            with self.assertRaises(updater.UpdateError):
                updater.write_request("dev", 0, "operator", "0.38.0", conf=conf,
                                      llm_model="--source /tmp/evil")
            plain = updater.write_request("dev", 0, "operator", "0.38.0", conf=conf)
            self.assertNotIn("llm_model", plain)


class RootUpdater(unittest.TestCase):
    def _req(self, tmp, data):
        path = os.path.join(tmp, "request.json")
        with open(path, "w") as f:
            json.dump(data, f)
        return path

    def test_read_request_whitelists_llm_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok = root_updater.read_request(self._req(tmp, {"ref": "dev", "llm_model": "bimo"}))
            self.assertEqual(ok["llm_model"], "bimo")
            plain = root_updater.read_request(self._req(tmp, {"ref": "dev"}))
            self.assertEqual(plain["llm_model"], "")
            for bad in ("--reasoner claude", "file", ["test"], "TEST"):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    root_updater.read_request(self._req(tmp, {"ref": "dev", "llm_model": bad}))

    def test_run_install_appends_fixed_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "update.log")
            with mock.patch.object(root_updater.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                root_updater.run_install(tmp, "acme/artex-nx", "dev", log, "test")
                argv = run.call_args[0][0]
            self.assertEqual(argv[-4:], ["--reasoner", "local", "--llm-model", "test"])
            self.assertIn("--update", argv)
            with mock.patch.object(root_updater.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                root_updater.run_install(tmp, "acme/artex-nx", "dev", log)
                self.assertNotIn("--llm-model", run.call_args[0][0])


class WebUIModelSwitch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_env = {k: os.environ.get(k) for k in _ENV}
        cls._saved_mods = {m: sys.modules.pop(m) for m in ("app", "api") if m in sys.modules}
        os.environ.update(_ENV)
        import app
        cls.M = app
        app.app.config["TESTING"] = True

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

    def test_shipped_pins_offer_both_models(self):
        info = self.M.svc_llm_models()
        self.assertEqual({m["id"]: m["available"] for m in info["models"]},
                         {"bimo": True, "test": True})

    def test_placeholder_pins_refuse(self):
        pins = {**self.M._llm_pins(),
                "ARTEXNX_LLM_GGUF_BASE_URL": "__REPLACE_ME_GGUF_BASE_URL__"}
        with mock.patch.object(self.M, "_llm_pins", return_value=pins):
            info = self.M.svc_llm_models()
            r = self.M.app.test_client().post("/api/v1/settings/reasoner/model",
                                              json={"model": "bimo"})
        self.assertEqual({m["id"]: m["available"] for m in info["models"]},
                         {"bimo": False, "test": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("not configured", r.get_data(as_text=True))

    def test_configured_pin_writes_request(self):
        pins = {"ARTEXNX_LLM_TEST_URL": "https://example.test/m.gguf",
                "ARTEXNX_LLM_TEST_SHA256": "ab" * 32, "ARTEXNX_LLAMACPP_TAG": "b1"}
        with tempfile.TemporaryDirectory() as tmp:
            conf = _conf(tmp)
            with mock.patch.object(self.M, "_llm_pins", return_value=pins), \
                 mock.patch.object(updater, "load_conf", return_value=conf):
                c = self.M.app.test_client()
                self.assertEqual(c.post("/api/v1/settings/reasoner/model",
                                        json={"model": "bimo"}).status_code, 409)
                r = c.post("/api/v1/settings/reasoner/model", json={"model": "test"})
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                with open(updater.request_path(conf)) as f:
                    self.assertEqual(json.load(f)["llm_model"], "test")
                html = c.get("/settings").get_data(as_text=True)
                self.assertIn("Install / switch", html)
                self.assertEqual(c.post("/api/v1/settings/reasoner/model",
                                        json={"model": "evil"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
