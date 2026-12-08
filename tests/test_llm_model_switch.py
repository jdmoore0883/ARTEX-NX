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
    return {"REPO": "acme/artex-nx", "REF": "dev", "PREFIX": tmp, "REQUEST_DIR": req_dir,
            "STATUS_FILE": os.path.join(tmp, "status.json")}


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

    def test_llm_quant_written_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = _conf(tmp)
            req = updater.write_request("dev", 0, "operator", "0.51.0", conf=conf,
                                        llm_model="bimo", llm_quant="Q4_K_M")
            self.assertEqual(req["llm_quant"], "Q4_K_M")
            auto = updater.write_request("dev", 0, "operator", "0.51.0", conf=conf,
                                         llm_model="bimo")
            self.assertNotIn("llm_quant", auto)
            for model, quant in (("bimo", "Q2_K"), ("bimo", "--llm-ctx 1"),
                                 ("test", "Q8_0"), ("", "Q8_0")):
                with self.assertRaises(updater.UpdateError, msg=(model, quant)):
                    updater.write_request("dev", 0, "operator", "0.51.0", conf=conf,
                                          llm_model=model, llm_quant=quant)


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

    def test_read_request_whitelists_llm_quant(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok = root_updater.read_request(self._req(
                tmp, {"ref": "dev", "llm_model": "bimo", "llm_quant": "Q4_0"}))
            self.assertEqual(ok["llm_quant"], "Q4_0")
            plain = root_updater.read_request(self._req(tmp, {"ref": "dev"}))
            self.assertEqual(plain["llm_quant"], "")
            for data in ({"llm_model": "bimo", "llm_quant": "q8_0"},
                         {"llm_model": "bimo", "llm_quant": "Q8_0 --yes"},
                         {"llm_model": "bimo", "llm_quant": ["Q8_0"]},
                         {"llm_model": "test", "llm_quant": "Q8_0"},
                         {"llm_quant": "Q8_0"}):
                with self.assertRaises(ValueError, msg=repr(data)):
                    root_updater.read_request(self._req(tmp, {"ref": "dev", **data}))

    def test_run_install_appends_fixed_quant_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "update.log")
            with mock.patch.object(root_updater.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                root_updater.run_install(tmp, "acme/artex-nx", "dev", log, "bimo", "Q8_0")
                argv = run.call_args[0][0]
            self.assertEqual(argv[-6:], ["--reasoner", "local", "--llm-model", "bimo",
                                         "--llm-quant", "Q8_0"])
            with mock.patch.object(root_updater.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                root_updater.run_install(tmp, "acme/artex-nx", "dev", log, "bimo")
                self.assertNotIn("--llm-quant", run.call_args[0][0])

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
                self.assertIn("Switch to this model", html)
                self.assertEqual(c.post("/api/v1/settings/reasoner/model",
                                        json={"model": "evil"}).status_code, 400)

    def test_quants_listed_with_fit_and_installed_size(self):
        unit = os.path.join(_TMP, "artexnx-llm.service")
        with open(unit, "w") as f:
            f.write("[Service]\nExecStart=/opt/x/llm/bin/llama-server -m "
                    "/opt/x/llm/models/bimo-7b-cyberagent-Q8_0.gguf --port 8798 -c 32768\n")
        with mock.patch.object(self.M, "LLM_UNIT", unit), \
             mock.patch.dict(self.M._HOST_MEM, {"budget": 7500}):
            pins = self.M._llm_pins()
            self.assertEqual(self.M._llm_installed_quant(pins), "Q8_0")
            quants, auto = self.M._llm_quants(pins)
        by = {q["id"]: q for q in quants}
        self.assertEqual(list(by), ["Q8_0", "Q5_K_M", "Q4_K_M", "Q4_0"])
        self.assertTrue(by["Q8_0"]["available"])
        self.assertFalse(by["Q4_0"]["available"])         # not hosted yet
        # 7500 MB: Q8_0 never fits; Q5_K_M only at 8k; Q4_K_M up to 16k
        self.assertEqual(by["Q8_0"]["fits_ctx"], 0)
        self.assertEqual(by["Q5_K_M"]["fits_ctx"], 8192)
        self.assertEqual(by["Q4_K_M"]["fits_ctx"], 16384)
        self.assertEqual(auto, "Q4_K_M")

    def test_quant_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = _conf(tmp)
            with mock.patch.object(updater, "load_conf", return_value=conf):
                c = self.M.app.test_client()
                url = "/api/v1/settings/reasoner/model"
                r = c.post(url, json={"model": "bimo", "quant": "Q4_K_M"})
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                with open(updater.request_path(conf)) as f:
                    self.assertEqual(json.load(f)["llm_quant"], "Q4_K_M")
                r = c.post(url, json={"model": "bimo", "quant": "auto"})
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                with open(updater.request_path(conf)) as f:
                    self.assertNotIn("llm_quant", json.load(f))
                self.assertEqual(c.post(url, json={"model": "bimo", "quant": "Q4_0"})
                                 .status_code, 409)             # not hosted yet
                self.assertEqual(c.post(url, json={"model": "test", "quant": "Q8_0"})
                                 .status_code, 400)
                self.assertEqual(c.post(url, json={"model": "bimo", "quant": "Q2_K"})
                                 .status_code, 400)
                # the form ignores the size for the test model
                r = c.post("/settings/reasoner/model", data={"model": "test", "quant": "Q8_0"})
                self.assertEqual(r.status_code, 302)
                with open(updater.request_path(conf)) as f:
                    req = json.load(f)
                self.assertEqual((req["llm_model"], req.get("llm_quant")), ("test", None))
                html = c.get("/settings").get_data(as_text=True)
                self.assertIn("llm-choice", html)
                self.assertIn("Q4_0 (download not configured yet)", html)


if __name__ == "__main__":
    unittest.main()
