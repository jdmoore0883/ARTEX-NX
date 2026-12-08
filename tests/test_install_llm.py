"""Regression tests: install.sh local model server (0.37.0).

Runs the installer's own functions in bash with systemctl/useradd/chown/apt-get
stubbed, against a temp directory and file:// downloads, so nothing touches the
host, needs root, or uses the network. Also checks --dry-run plans per mode and
the quant/context fitting.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INSTALL = os.path.join(ROOT, "install.sh")

HARNESS = textwrap.dedent("""\
    set -euo pipefail
    source <(sed '$d' "$INSTALL")          # every function; not the trailing main call
    init_settings
    SRC="$ROOT"
    load_pins
    source "$T/pins-override.env"
    LLM_SVC="$T/artexnx-llm.service"
    systemctl() { echo "systemctl $*" >> "$T/calls"
                  [[ "$1" == is-active ]] && { [[ -f "$T/active" ]]; return; }
                  [[ "$1" == restart ]] && touch "$T/active"; return 0; }
    useradd() { echo "useradd $*" >> "$T/calls"; }
    id()      { return 1; }
    chown()   { echo "chown $*" >> "$T/calls"; }
    apt-get() { echo "apt-get $*" >> "$T/calls"; }
    LLM_DIR="$T/opt/artexnx-llm"; LLM_BIND=127.0.0.1; LLM_PORT=8798; LLM_CTX=8192
    LLM_MODEL=test; LLM_BUILD=prebuilt; RES_GPU=""; RES_CPUS=2
    setup_llm_server
    echo "TOKEN=${LLM_TOKEN}"
    echo "CHANGED=${LLM_CHANGED}"
""")


def _sha(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


@unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum"), "needs bash + coreutils")
class SetupLlmServer(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="artexnx-inst-")
        # fake llama.cpp release: build/bin/llama-server + a library
        rel = os.path.join(self.t, "rel", "b9999")
        os.makedirs(os.path.join(self.t, "pkg", "build", "bin"))
        for name in ("llama-server", "libllama.so"):
            with open(os.path.join(self.t, "pkg", "build", "bin", name), "w") as f:
                f.write("#!/bin/sh\necho fake\n")
        os.makedirs(rel)
        self.asset = os.path.join(rel, "llama-b9999-bin-ubuntu-x64.tar.gz")
        with tarfile.open(self.asset, "w:gz") as tf:
            tf.add(os.path.join(self.t, "pkg", "build"), arcname="build")
        self.model = os.path.join(self.t, "model-src.gguf")
        with open(self.model, "wb") as f:
            f.write(os.urandom(4096))
        self._pins(_sha(self.asset), _sha(self.model))

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def _pins(self, asset_sha: str, model_sha: str):
        with open(os.path.join(self.t, "pins-override.env"), "w") as f:
            f.write(textwrap.dedent(f"""\
                ARTEXNX_LLAMACPP_BASE_URL="file://{self.t}/rel"
                ARTEXNX_LLAMACPP_TAG="b9999"
                ARTEXNX_LLAMACPP_ASSET_CPU="llama-b9999-bin-ubuntu-x64.tar.gz"
                ARTEXNX_LLAMACPP_SHA256_CPU="{asset_sha}"
                ARTEXNX_LLM_TEST_URL="file://{self.model}"
                ARTEXNX_LLM_TEST_SHA256="{model_sha}"
                ARTEXNX_LLM_TEST_MB="1"
                """))

    def _run(self):
        env = {**os.environ, "INSTALL": INSTALL, "ROOT": ROOT, "T": self.t}
        return subprocess.run(["bash", "-c", HARNESS], env=env, capture_output=True,
                              text=True, timeout=120, check=False)

    def test_fresh_install_then_idempotent_rerun(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr)
        d = os.path.join(self.t, "opt", "artexnx-llm")
        self.assertTrue(os.access(os.path.join(d, "bin", "llama-server"), os.X_OK))
        self.assertTrue(os.path.exists(os.path.join(d, "bin", "libllama.so")))
        self.assertTrue(os.path.exists(os.path.join(d, "models", "artexnx-test-model.gguf")))
        with open(os.path.join(d, "api-key")) as f:
            token = f.read().strip()
        self.assertIn(f"TOKEN={token}", r.stdout)
        with open(os.path.join(self.t, "artexnx-llm.service")) as f:
            unit = f.read()
        for needle in ("User=artexnx-llm", "--api-key-file", "--jinja", "--host 127.0.0.1",
                       "--port 8798", "-c 8192", "ProtectSystem=strict", "NoNewPrivileges=yes"):
            self.assertIn(needle, unit)
        self.assertNotIn(token, unit)              # the key never appears in the unit
        self.assertNotIn("-ngl", unit)             # CPU build: no GPU offload
        with open(os.path.join(self.t, "calls")) as f:
            self.assertIn("systemctl restart artexnx-llm.service", f.read())
        # second run: nothing re-downloaded, same token, service not restarted
        os.remove(os.path.join(self.t, "calls"))
        r2 = self._run()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn(f"TOKEN={token}", r2.stdout)
        self.assertIn("CHANGED=0", r2.stdout)
        with open(os.path.join(self.t, "calls")) as f:
            self.assertNotIn("restart", f.read())

    def test_checksum_mismatch_refuses_model(self):
        self._pins(_sha(self.asset), "0" * 64)
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SHA-256 mismatch", r.stderr)
        models = os.path.join(self.t, "opt", "artexnx-llm", "models")
        self.assertEqual([n for n in os.listdir(models) if n.endswith(".gguf")], [])

    def test_checksum_mismatch_refuses_llama_cpp(self):
        self._pins("f" * 64, _sha(self.model))
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing to install", r.stderr)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class DryRunPlans(unittest.TestCase):
    def _dry(self, *args):
        return subprocess.run(["bash", INSTALL, *args, "--dry-run", "--source", ROOT],
                              capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, "ARTEXNX_PREFIX": "/opt/artexnx-test-none"})

    def test_local_reasoner_with_model_file(self):
        with tempfile.NamedTemporaryFile(suffix=".gguf") as f:
            r = self._dry("--all", "--reasoner", "local", "--llm-model-file", f.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reasoner    : local", r.stdout)
        self.assertIn("model server: 127.0.0.1:8798", r.stdout)
        self.assertIn("Claude CLI  : not installed", r.stdout)

    def test_llm_mode_binds_network_and_has_no_webui(self):
        with tempfile.NamedTemporaryFile(suffix=".gguf") as f:
            r = self._dry("--llm", "--llm-model-file", f.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("model server: 0.0.0.0:8798", r.stdout)
        self.assertNotIn("WebUI", r.stdout)

    def test_remote_model_server(self):
        r = self._dry("--web", "--llm-url", "http://10.0.0.6:8798", "--llm-token", "t",
                      "--agent-url", "http://10.0.0.5:8799", "--agent-token", "a")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("remote model server http://10.0.0.6:8798", r.stdout)
        self.assertNotIn("model server: ", r.stdout)

    def test_unpinned_download_is_refused_up_front(self):
        # the shipped Bimo pins are filled in, so put a placeholder back for this test
        script = textwrap.dedent("""\
            source <(sed '$d' "$INSTALL"); init_settings; SRC="$ROOT"; load_pins
            _bimo_available && echo shipped=pinned
            ARTEXNX_LLM_GGUF_BASE_URL="__REPLACE_ME_GGUF_BASE_URL__"
            _bimo_available || echo placeholder=refused
            ARTEXNX_LLM_GGUF_BASE_URL=https://example.test
            ARTEXNX_LLM_GGUF_SHA256_Q4_K_M="__REPLACE_ME_X__"
            ARTEXNX_LLM_GGUF_SHA256_Q5_K_M="__REPLACE_ME_X__"
            ARTEXNX_LLM_GGUF_SHA256_Q8_0="__REPLACE_ME_X__"
            _bimo_available || echo sha=refused
        """)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                           env={**os.environ, "INSTALL": INSTALL, "ROOT": ROOT},
                           timeout=60, check=False)
        self.assertEqual(r.stdout.split(), ["shipped=pinned", "placeholder=refused",
                                            "sha=refused"], r.stderr)

    def test_pinned_bimo_plans_download(self):
        r = self._dry("--all", "--reasoner", "local", "--llm-model", "bimo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Bimo-7B-CyberAgent", r.stdout)

    def test_pinned_test_model_plans_download(self):
        r = self._dry("--all", "--reasoner", "local", "--llm-test-model")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("TEST ONLY", r.stdout)
        self.assertRegex(r.stdout, r"llama\.cpp   : prebuilt b\d+")

    def test_bad_flag_values(self):
        self.assertNotEqual(self._dry("--reasoner", "gpt").returncode, 0)
        self.assertNotEqual(self._dry("--llm-quant", "Q2").returncode, 0)

    def test_quant_implies_bimo(self):
        r = self._dry("--all", "--reasoner", "local", "--llm-quant", "Q4_K_M")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Bimo-7B-CyberAgent Q4_K_M", r.stdout)
        r = self._dry("--all", "--reasoner", "local", "--llm-test-model", "--llm-quant", "Q8_0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bimo only", r.stderr)

    def test_unhosted_quant_refused_up_front(self):
        r = self._dry("--all", "--reasoner", "local", "--llm-quant", "Q4_0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Q4_0 download is not configured yet", r.stderr)


class ShippedPins(unittest.TestCase):
    """The pins that ARE filled in must be well-formed (tag, asset, 64-hex SHA, pinned URL)."""

    def test_pins_well_formed(self):
        import re
        pins = {}
        with open(os.path.join(ROOT, "scripts", "llm-pins.conf")) as f:
            for line in f:
                m = re.match(r'^(ARTEXNX_\w+)="([^"]*)"', line)
                if m:
                    pins[m.group(1)] = m.group(2)
        self.assertRegex(pins["ARTEXNX_LLAMACPP_TAG"], r"^b\d+$")
        tag = pins["ARTEXNX_LLAMACPP_TAG"]
        for v in ("CPU", "VULKAN"):
            self.assertTrue(pins[f"ARTEXNX_LLAMACPP_ASSET_{v}"].startswith(f"llama-{tag}-bin-ubuntu-"))
            self.assertRegex(pins[f"ARTEXNX_LLAMACPP_SHA256_{v}"], r"^[0-9a-f]{64}$")
        self.assertRegex(pins["ARTEXNX_LLM_TEST_URL"], r"^https://huggingface\.co/.+/resolve/[0-9a-f]{40}/.+\.gguf$")
        self.assertRegex(pins["ARTEXNX_LLM_TEST_SHA256"], r"^[0-9a-f]{64}$")
        self.assertRegex(pins["ARTEXNX_LLM_GGUF_BASE_URL"],
                         r"^https://huggingface\.co/[^/]+/[^/]+/resolve/[0-9a-f]{40}$")
        for q in ("Q4_K_M", "Q5_K_M", "Q8_0"):
            self.assertRegex(pins[f"ARTEXNX_LLM_GGUF_FILE_{q}"], rf"^[\w.-]+-{q}\.gguf$")
            self.assertRegex(pins[f"ARTEXNX_LLM_GGUF_SHA256_{q}"], r"^[0-9a-f]{64}$")
            self.assertRegex(pins[f"ARTEXNX_LLM_GGUF_MB_{q}"], r"^\d+$")
        self.assertFalse([k for k, v in pins.items() if v.startswith("__REPLACE_ME_")])


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class QuantFit(unittest.TestCase):
    def test_fit_scales_with_memory(self):
        script = textwrap.dedent("""\
            source <(sed '$d' "$INSTALL"); init_settings; SRC="$ROOT"; load_pins
            ARTEXNX_LLM_GGUF_BASE_URL=https://example.test
            for q in Q4_K_M Q5_K_M Q8_0; do
              printf -v "ARTEXNX_LLM_GGUF_FILE_$q" '%s' "f-$q.gguf"
              printf -v "ARTEXNX_LLM_GGUF_SHA256_$q" '%s' abc
            done
            # fixed sizes: this tests the fitting, not the shipped pins
            ARTEXNX_LLM_GGUF_MB_Q4_K_M=4700; ARTEXNX_LLM_GGUF_MB_Q5_K_M=5450
            ARTEXNX_LLM_GGUF_MB_Q8_0=8100; ARTEXNX_LLM_KV_KIB_PER_TOKEN=56
            for ram in 8000 12000 16000; do
              RES_RAM_MB=$ram; RES_GPU=""; LLM_QUANT=""; LLM_CTX=""
              choose_fit && r=fit || r=nofit; echo "$ram $LLM_QUANT $LLM_CTX $r"
            done
            RES_GPU=nvidia; RES_VRAM_MB=8192; LLM_QUANT=""; LLM_CTX=""; choose_fit
            echo "vram $LLM_QUANT $LLM_CTX"
        """)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                           env={**os.environ, "INSTALL": INSTALL, "ROOT": ROOT}, timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.split("\n")
        self.assertEqual(lines[0], "8000 Q4_K_M 8192 nofit")      # 8 GB: does not fit
        self.assertEqual(lines[1], "12000 Q5_K_M 32768 fit")
        self.assertEqual(lines[2], "16000 Q8_0 32768 fit")
        self.assertEqual(lines[3], "vram Q4_K_M 16384")

    def test_explicit_quant_shrinks_context_and_q4_0_is_never_auto(self):
        script = textwrap.dedent("""\
            source <(sed '$d' "$INSTALL"); init_settings; SRC="$ROOT"; load_pins
            ARTEXNX_LLM_GGUF_BASE_URL=https://example.test
            for q in Q4_0 Q4_K_M Q5_K_M Q8_0; do
              printf -v "ARTEXNX_LLM_GGUF_FILE_$q" '%s' "f-$q.gguf"
              printf -v "ARTEXNX_LLM_GGUF_SHA256_$q" '%s' abc
            done
            ARTEXNX_LLM_GGUF_MB_Q4_0=4100; ARTEXNX_LLM_GGUF_MB_Q4_K_M=4700
            ARTEXNX_LLM_GGUF_MB_Q5_K_M=5450; ARTEXNX_LLM_GGUF_MB_Q8_0=8100
            ARTEXNX_LLM_KV_KIB_PER_TOKEN=56; RES_GPU=""
            RES_RAM_MB=13000; LLM_QUANT=Q8_0; LLM_CTX=""
            choose_fit && r=fit || r=nofit; echo "$LLM_QUANT $LLM_CTX $r"
            RES_RAM_MB=8700; LLM_QUANT=Q4_0; LLM_CTX=""
            choose_fit && r=fit || r=nofit; echo "$LLM_QUANT $LLM_CTX $r"
            RES_RAM_MB=8700; LLM_QUANT=""; LLM_CTX=""
            choose_fit && r=fit || r=nofit; echo "$LLM_QUANT $LLM_CTX $r"
        """)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                           env={**os.environ, "INSTALL": INSTALL, "ROOT": ROOT}, timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split("\n")[:3], [
            "Q8_0 16384 fit",          # explicit size: largest context that fits
            "Q4_0 8192 fit",
            "Q4_K_M 8192 nofit"])      # auto never falls to Q4_0


if __name__ == "__main__":
    unittest.main()
