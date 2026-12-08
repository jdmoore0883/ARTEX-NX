"""Regression tests: one local model list, download only, delete, progress (0.52.0).

Covers:
  * install.sh --llm-fetch-only / --llm-delete-model (bash functions with
    systemctl stubbed, file:// downloads): only one model file changes and the
    model server is never restarted; the active model can't be deleted.
  * the harness request writer and the root updater (llm_action whitelist and
    the fixed installer flags it maps to).
  * the WebUI/API service: the option list (downloaded / partial / active /
    fits / recommended), the progress phases, and the download / delete rules.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INSTALL = os.path.join(ROOT, "install.sh")
_TMP = tempfile.mkdtemp(prefix="artexnx-llmmanage-")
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

Q8 = "bimo-7b-cyberagent-Q8_0.gguf"
Q5 = "bimo-7b-cyberagent-Q5_K_M.gguf"
Q4 = "bimo-7b-cyberagent-Q4_K_M.gguf"


def _conf(tmp: str) -> dict:
    req_dir = os.path.join(tmp, "req")
    os.makedirs(req_dir, exist_ok=True)
    return {"REPO": "acme/artex-nx", "REF": "dev", "PREFIX": tmp, "REQUEST_DIR": req_dir,
            "STATUS_FILE": os.path.join(tmp, "status.json")}


def _sha(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# --------------------------------------------------------------------------- #
#  install.sh
# --------------------------------------------------------------------------- #
ACTION_HARNESS = textwrap.dedent("""\
    set -euo pipefail
    source <(sed '$d' "$INSTALL")          # every function; not the trailing main call
    init_settings
    SRC="$ROOT"
    load_pins() { source "$ROOT/scripts/llm-pins.conf"; source "$T/pins-override.env"; }
    LLM_SVC="$T/artexnx-llm.service"
    systemctl() { echo "systemctl $*" >> "$T/calls"; return 0; }
    EXIST_LLM=1; EXIST_LLM_DIR="$T/opt/artexnx-llm"
    LLM_ACTION="$ACTION"; LLM_MODEL="$MODEL"; LLM_QUANT="${QUANT:-}"
    llm_model_action
""")


@unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum") and
                     shutil.which("curl"), "needs bash + coreutils + curl")
class InstallerModelActions(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="artexnx-inst-")
        self.models = os.path.join(self.t, "opt", "artexnx-llm", "models")
        os.makedirs(self.models)
        os.makedirs(os.path.join(self.t, "hf"))
        self.src = os.path.join(self.t, "hf", Q8)
        with open(self.src, "wb") as f:
            f.write(os.urandom(8192))
        with open(os.path.join(self.models, "artexnx-test-model.gguf"), "wb") as f:
            f.write(b"active test model")
        with open(os.path.join(self.t, "artexnx-llm.service"), "w") as f:
            f.write(f"[Service]\nWorkingDirectory={self.t}/opt/artexnx-llm\n"
                    f"ExecStart={self.t}/opt/artexnx-llm/bin/llama-server -m "
                    f"{self.models}/artexnx-test-model.gguf --port 8798 -c 8192\n")
        with open(os.path.join(self.t, "pins-override.env"), "w") as f:
            f.write(textwrap.dedent(f"""\
                ARTEXNX_LLM_GGUF_BASE_URL="file://{self.t}/hf"
                ARTEXNX_LLM_GGUF_FILE_Q8_0="{Q8}"
                ARTEXNX_LLM_GGUF_SHA256_Q8_0="{_sha(self.src)}"
                ARTEXNX_LLM_GGUF_MB_Q8_0="1"
                """))

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def _run(self, action, model, quant=""):
        env = {**os.environ, "INSTALL": INSTALL, "ROOT": ROOT, "T": self.t,
               "ACTION": action, "MODEL": model, "QUANT": quant}
        return subprocess.run(["bash", "-c", ACTION_HARNESS], env=env, capture_output=True,
                              text=True, timeout=120, check=False)

    def _calls(self) -> str:
        try:
            with open(os.path.join(self.t, "calls")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def test_fetch_only_then_delete(self):
        with open(os.path.join(self.t, "artexnx-llm.service")) as f:
            unit = f.read()
        r = self._run("fetch", "bimo", "Q8_0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(_sha(os.path.join(self.models, Q8)), _sha(self.src))
        self.assertEqual(sorted(os.listdir(self.models)),
                         sorted([Q8, "artexnx-test-model.gguf"]))   # no .part leftovers
        self.assertEqual(self._calls(), "")                         # nothing (re)started
        with open(os.path.join(self.t, "artexnx-llm.service")) as f:
            self.assertEqual(f.read(), unit)                        # server unchanged
        r = self._run("delete", "bimo", "Q8_0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.models, Q8)))
        self.assertEqual(self._calls(), "")

    def test_delete_removes_partial_download(self):
        for suffix in (".part", ".part.total"):
            with open(os.path.join(self.models, Q8 + suffix), "w") as f:
                f.write("x")
        r = self._run("delete", "bimo", "Q8_0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.listdir(self.models), ["artexnx-test-model.gguf"])

    def test_active_model_is_never_deleted(self):
        r = self._run("delete", "test")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("switch to another model first", r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.models, "artexnx-test-model.gguf")))

    def test_checksum_mismatch_keeps_nothing(self):
        with open(os.path.join(self.t, "pins-override.env"), "a") as f:
            f.write('ARTEXNX_LLM_GGUF_SHA256_Q8_0="' + "0" * 64 + '"\n')
        r = self._run("fetch", "bimo", "Q8_0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SHA-256 mismatch", r.stderr)
        self.assertEqual(os.listdir(self.models), ["artexnx-test-model.gguf"])

    def test_flags_need_a_concrete_model(self):
        for args, msg in ((["--llm-fetch-only", "--llm-model", "bimo"], "need --llm-quant"),
                          (["--llm-delete-model"], "need --llm-model"),
                          (["--llm-fetch-only", "--llm-model-file", "/x.gguf"],
                           "need --llm-model")):
            r = subprocess.run(["bash", INSTALL, *args, "--dry-run", "--source", ROOT],
                               capture_output=True, text=True, timeout=60, check=False)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn(msg, r.stderr, args)


# --------------------------------------------------------------------------- #
#  request writer + root updater
# --------------------------------------------------------------------------- #
class Requests(unittest.TestCase):
    def test_write_request_llm_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = _conf(tmp)
            req = updater.write_request("dev", 0, "operator", "0.52.0", conf=conf,
                                        llm_model="bimo", llm_quant="Q8_0",
                                        llm_action="download")
            self.assertEqual(req["llm_action"], "download")
            ok = updater.write_request("dev", 0, "operator", "0.52.0", conf=conf,
                                       llm_model="test", llm_action="delete")
            self.assertEqual(ok["llm_action"], "delete")
            for model, quant, action in (("bimo", "", "download"), ("", "", "delete"),
                                         ("test", "", "rm -rf"), ("test", "", "switch")):
                with self.assertRaises(updater.UpdateError, msg=(model, action)):
                    updater.write_request("dev", 0, "operator", "0.52.0", conf=conf,
                                          llm_model=model, llm_quant=quant,
                                          llm_action=action)

    def _req(self, tmp, data):
        path = os.path.join(tmp, "request.json")
        with open(path, "w") as f:
            json.dump({"ref": "dev", **data}, f)
        return path

    def test_root_read_request_whitelists_llm_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = root_updater.read_request(self._req(
                tmp, {"llm_model": "bimo", "llm_quant": "Q5_K_M", "llm_action": "delete"}))
            self.assertEqual(r["llm_action"], "delete")
            self.assertEqual(root_updater.read_request(self._req(tmp, {}))["llm_action"], "")
            for data in ({"llm_model": "bimo", "llm_action": "download"},     # no size
                         {"llm_action": "download"},
                         {"llm_model": "test", "llm_action": "--yes"},
                         {"llm_model": "test", "llm_action": ["delete"]}):
                with self.assertRaises(ValueError, msg=repr(data)):
                    root_updater.read_request(self._req(tmp, data))

    def test_run_install_action_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "update.log")
            with mock.patch.object(root_updater.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                root_updater.run_install(tmp, "acme/artex-nx", "dev", log, "bimo", "Q8_0",
                                         "download")
                argv = run.call_args[0][0]
            self.assertEqual(argv[-5:], ["--llm-fetch-only", "--llm-model", "bimo",
                                         "--llm-quant", "Q8_0"])
            self.assertNotIn("--reasoner", argv)
            with mock.patch.object(root_updater.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0)
                root_updater.run_install(tmp, "acme/artex-nx", "dev", log, "test", "",
                                         "delete")
                self.assertEqual(run.call_args[0][0][-3:],
                                 ["--llm-delete-model", "--llm-model", "test"])


# --------------------------------------------------------------------------- #
#  WebUI / API
# --------------------------------------------------------------------------- #
class WebUIModels(unittest.TestCase):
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

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="artexnx-llmui-")
        self.models = os.path.join(self.tmp, "llm", "models")
        os.makedirs(self.models)
        for name in (Q8, Q5):
            with open(os.path.join(self.models, name), "w") as f:
                f.write("gguf")
        with open(os.path.join(self.models, Q4 + ".part"), "wb") as f:
            f.write(b"x" * 1024)
        with open(os.path.join(self.models, Q4 + ".part.total"), "w") as f:
            f.write("4096\n")
        self.unit = os.path.join(self.tmp, "artexnx-llm.service")
        with open(self.unit, "w") as f:
            f.write(f"[Service]\nWorkingDirectory={self.tmp}/llm\nExecStart={self.tmp}/llm/"
                    f"bin/llama-server -m {self.models}/{Q8} --port 8798 -c 32768\n")
        self.conf = _conf(self.tmp)
        self._patches = [mock.patch.object(self.M, "LLM_UNIT", self.unit),
                         mock.patch.dict(self.M._HOST_MEM, {"budget": 20000}),
                         mock.patch.object(updater, "load_conf", return_value=self.conf),
                         mock.patch.object(self.M, "_active_runs", return_value=[])]
        for p in self._patches:
            p.start()
        self.c = self.M.app.test_client()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _status(self, **st):
        with open(self.conf["STATUS_FILE"], "w") as f:
            json.dump(st, f)

    def _post(self, **body):
        return self.c.post("/api/v1/settings/reasoner/model", json=body)

    def _request(self) -> dict:
        with open(updater.request_path(self.conf)) as f:
            return json.load(f)

    def test_options_show_download_state(self):
        info = self.M.svc_llm_models()
        by = {o["id"]: o for o in info["options"]}
        self.assertEqual(list(by), ["bimo:Q8_0", "bimo:Q5_K_M", "bimo:Q4_K_M",
                                    "bimo:Q4_0", "test"])
        self.assertTrue(by["bimo:Q8_0"]["active"] and by["bimo:Q8_0"]["downloaded"])
        self.assertTrue(by["bimo:Q8_0"]["recommended"])
        self.assertTrue(by["bimo:Q5_K_M"]["downloaded"])
        self.assertFalse(by["bimo:Q5_K_M"]["active"])
        self.assertEqual(by["bimo:Q4_K_M"]["partial_pct"], 25)
        self.assertFalse(by["bimo:Q4_K_M"]["downloaded"])
        self.assertFalse(by["test"]["downloaded"])
        self.assertIsNone(by["test"]["partial_pct"])
        self.assertTrue(info["has_server"])
        html = self.c.get("/settings").get_data(as_text=True)
        self.assertIn("● active", html)
        self.assertIn("✓ downloaded", html)
        self.assertIn("◐ partial 25%", html)
        self.assertIn("★ recommended", html)
        self.assertIn("<optgroup label='Bimo-7B-CyberAgent'>", html)
        self.assertNotIn("Bimo size", html)                  # one select, not two

    def test_too_big_stays_selectable_with_warning(self):
        with mock.patch.dict(self.M._HOST_MEM, {"budget": 6000}):
            html = self.c.get("/settings").get_data(as_text=True)
            by = {o["id"]: o for o in self.M.svc_llm_models()["options"]}
        self.assertFalse(by["bimo:Q8_0"]["fits"])
        self.assertIn("⚠ may not fit this host", html)
        opt = next(x for x in html.split("<option") if "value='bimo:Q8_0'" in x)
        self.assertNotIn("disabled", opt.split(">")[0])

    def test_progress_phases(self):
        p = self.M.svc_llm_progress
        self.assertEqual(p()["state"], "idle")
        self._status(state="running", llm_model="bimo", llm_quant="Q4_K_M",
                     llm_action="download")
        got = p()
        self.assertEqual((got["state"], got["phase"], got["pct"], got["total"]),
                         ("running", "downloading", 25, 4096))
        with open(os.path.join(self.models, Q4 + ".part"), "wb") as f:
            f.write(b"x" * 4096)
        self.assertEqual(p()["phase"], "verifying")
        os.rename(os.path.join(self.models, Q4 + ".part"), os.path.join(self.models, Q4))
        self.assertEqual(p()["phase"], "finishing")
        self._status(state="running", llm_model="test", llm_quant="", llm_action="")
        self.assertEqual((p()["phase"], p()["action"]), ("preparing", "switch"))
        self._status(state="success", llm_model="test", llm_action="delete",
                     message="local model test deleted")
        self.assertEqual(p()["last"]["message"], "local model test deleted")
        updater.write_request("dev", 0, "operator", "0.52.0", conf=self.conf,
                              llm_model="test", llm_action="download")
        self.assertEqual(p()["state"], "queued")
        r = self.c.get("/api/v1/settings/reasoner/model/progress")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["data"]["state"] if "data" in r.get_json()
                         else r.get_json()["state"], "queued")

    def test_download_request(self):
        with mock.patch.object(self.M, "_active_runs", return_value=["t1"]):
            r = self._post(model="bimo", quant="Q4_K_M", action="download")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))   # no force needed
        req = self._request()
        self.assertEqual((req["llm_model"], req["llm_quant"], req["llm_action"]),
                         ("bimo", "Q4_K_M", "download"))
        # a pending request is never silently replaced by a download / delete
        self.assertEqual(self._post(model="test", action="download").status_code, 409)

    def test_download_refusals(self):
        self.assertEqual(self._post(model="bimo", quant="Q5_K_M", action="download")
                         .status_code, 409)                       # already downloaded
        self.assertEqual(self._post(model="bimo", quant="Q4_0", action="download")
                         .status_code, 409)                       # not hosted
        self.assertEqual(self._post(model="test", action="upgrade").status_code, 400)
        self._status(state="running", llm_model="", ref="dev")
        self.assertEqual(self._post(model="test", action="download").status_code, 409)
        os.unlink(self.conf["STATUS_FILE"])
        os.unlink(self.unit)                                      # no server here
        r = self._post(model="test", action="download")
        self.assertEqual(r.status_code, 409)
        self.assertIn("no local model server", r.get_data(as_text=True))

    def test_download_without_size_uses_recommended(self):
        os.unlink(os.path.join(self.models, Q8))
        self.assertEqual(self._post(model="bimo", action="download").status_code, 200)
        self.assertEqual(self._request()["llm_quant"], "Q8_0")

    def test_delete_rules(self):
        self.assertEqual(self._post(model="bimo", quant="Q8_0", action="delete")
                         .status_code, 409)                       # active
        self.assertEqual(self._post(model="bimo", action="delete").status_code, 400)
        self.assertEqual(self._post(model="test", action="delete").status_code, 409)
        r = self._post(model="bimo", quant="Q5_K_M", action="delete")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self._request()["llm_action"], "delete")

    def test_delete_partial(self):
        r = self._post(model="bimo", quant="Q4_K_M", action="delete")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    def test_switch_still_needs_force_with_tasks(self):
        with mock.patch.object(self.M, "_active_runs", return_value=["t1"]):
            self.assertEqual(self._post(model="bimo", quant="Q5_K_M").status_code, 409)
            r = self._post(model="bimo", quant="Q5_K_M", force=True)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertNotIn("llm_action", self._request())

    def test_form_single_choice(self):
        r = self.c.post("/settings/reasoner/model",
                        data={"choice": "bimo:Q4_K_M", "action": "download"})
        self.assertEqual(r.status_code, 302)
        req = self._request()
        self.assertEqual((req["llm_quant"], req["llm_action"]), ("Q4_K_M", "download"))


if __name__ == "__main__":
    unittest.main()
