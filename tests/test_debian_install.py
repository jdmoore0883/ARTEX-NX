"""Regression tests: plain-Debian install support (0.41.0).

- install.sh installs apt packages one by one (a missing one never blocks the rest),
  picks WeasyPrint for PDF export, and explains the GPU/CUDA situation (CUDA is the
  unattended default when it is ready).
- tool-agent/install-tools.sh: the Kali repo is added ONLY when a tool needs it,
  pinned so only the tools in tool-packages.conf can come from it.
- the agent's default ffuf wordlist falls back to the downloaded copy.

Bash functions run with apt-get/apt-cache/dpkg-query stubbed against a temp dir:
no root, no network, nothing on the host changes.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INSTALL = os.path.join(ROOT, "install.sh")
TOOLS = os.path.join(ROOT, "tool-agent", "install-tools.sh")
CONF = os.path.join(ROOT, "tool-agent", "tool-packages.conf")

# Stubs. $T/avail: "package [candidate-version]" per line (has an apt candidate);
# $T/installed: one installed package per line.
APT_STUBS = textwrap.dedent("""\
    apt-cache() { awk -v p="$2" '$1 == p { print "  Candidate: " ($2 != "" ? $2 : "1.0"); f = 1 }
                  END { if (!f) print "  Candidate: (none)" }' "$T/avail"; }
    apt-get() { echo "apt-get $*" >> "$T/calls"
                [[ -f "$T/fail-batch" && $# -gt 3 ]] && return 100; return 0; }
    dpkg-query() { grep -qx "${@: -1}" "$T/installed" 2>/dev/null && echo "install ok installed"; }
""")


def _read(path: str) -> str:
    with open(path) as f:
        return f.read()


def _write(path: str, lines=()) -> None:
    with open(path, "w") as f:
        f.write("".join(f"{x}\n" for x in lines))


def _bash(script: str, t: str, **env) -> subprocess.CompletedProcess:
    e = dict(os.environ, T=t, **env)
    return subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True,
                          timeout=60, check=False)


class _Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="artexnx-deb-")
        self.addCleanup(shutil.rmtree, self.t, True)
        _write(os.path.join(self.t, "avail"))
        _write(os.path.join(self.t, "installed"))
        self.os_release = os.path.join(self.t, "os-release")
        _write(self.os_release, ["ID=debian"])

    def avail(self, *lines):
        _write(os.path.join(self.t, "avail"), lines)

    def calls(self) -> str:
        p = os.path.join(self.t, "calls")
        return _read(p) if os.path.exists(p) else ""

    def fake_bin(self, name: str, body: str) -> str:
        """Executable in $T/bin (also used as a PATH that hides the host's tools)."""
        d = os.path.join(self.t, "bin")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        _write(p, ["#!/bin/sh", body])
        os.chmod(p, 0o755)
        return d


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallShApt(_Base):
    def _run(self, body: str):
        script = ('set -euo pipefail\nsource <(sed \'$d\' "%s")\ninit_settings\n' % INSTALL
                  + APT_STUBS + body)
        return _bash(script, self.t, ARTEXNX_OS_RELEASE=self.os_release)

    def test_missing_package_does_not_block_the_rest(self):
        self.avail("python3", "python3-flask", "logrotate")
        r = self._run("apt_install_avail python3 python3-flask wkhtmltopdf logrotate")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("apt-get install -y python3 python3-flask logrotate", self.calls())
        self.assertNotIn("wkhtmltopdf", self.calls())
        self.assertIn("skipped: wkhtmltopdf", r.stderr)

    def test_failed_batch_retries_one_by_one(self):
        open(os.path.join(self.t, "fail-batch"), "w").close()
        self.avail("a", "b")
        r = self._run("apt_install_avail a b")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls().splitlines()
        self.assertIn("apt-get install -y a", calls)
        self.assertIn("apt-get install -y b", calls)

    def test_pdf_engine_prefers_weasyprint(self):
        self.avail("weasyprint", "wkhtmltopdf")
        self.assertIn("[weasyprint]", self._run('echo "[$(pdf_pkg)]"').stdout)
        self.avail("wkhtmltopdf")
        self.assertIn("[wkhtmltopdf]", self._run('echo "[$(pdf_pkg)]"').stdout)
        self.avail()
        self.assertIn("[]", self._run('echo "[$(pdf_pkg)]"').stdout)

    # --- Kali repo decision (resolve_settings, up front) ---------------------------
    def _decide(self, need: str, interactive: bool, kali_flag: str = "") -> str:
        src = os.path.join(self.t, "src", "tool-agent")
        os.makedirs(src, exist_ok=True)
        _write(os.path.join(self.t, "need"), [need] if need else [])
        _write(os.path.join(src, "install-tools.sh"), [f'cat "{self.t}/need"'])
        script = textwrap.dedent(f"""\
            SRC="$T/src"; MODE=agent; IS_UPDATE=0; INSTALL_TOOLS=yes; KALI_REPO="{kali_flag}"
            PREFIX="$T/p"; AGENT_SVC=/nonexistent; WEB_SVC=/nonexistent; AGENT_ENV=/nonexistent
            GH_TOKEN=x; ASSUME_YES={0 if interactive else 1}
            _interactive() {{ {"return 0" if interactive else "return 1"}; }}
            _ask() {{ printf -v "$1" '%s' "$3"; }}      # take the default answer
            _kali_repo_on() {{ return 1; }}
            resolve_settings
            echo "KALI_REPO=$KALI_REPO"; echo "PLAN=$(_kali_plan)"
        """)
        r = self._run(script)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_kali_repo_not_added_when_not_needed(self):
        out = self._decide("", interactive=False)
        self.assertIn("KALI_REPO=no", out)
        self.assertIn("not needed", out)

    def test_kali_repo_added_unattended_when_needed(self):
        out = self._decide("nikto: not in this host's repos", interactive=False)
        self.assertIn("KALI_REPO=yes", out)
        self.assertIn("needed for: nikto", out)

    def test_kali_repo_offered_interactively_default_yes(self):
        self.assertIn("KALI_REPO=yes", self._decide("nikto: x", interactive=True))

    def test_no_kali_repo_flag_wins(self):
        out = self._decide("nikto: x", interactive=False, kali_flag="no")
        self.assertIn("KALI_REPO=no", out)
        self.assertIn("skipped: nikto", out)

    def test_kali_host_never_needs_it(self):
        _write(self.os_release, ["ID=kali"])
        out = self._decide("nikto: x", interactive=False)
        self.assertIn("this host is Kali", out)

    # --- GPU / CUDA -----------------------------------------------------------------
    def _gpu(self, state: str) -> str:
        r = self._run(f'{state}; LLM_BUILD=prebuilt; gpu_notice')
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_gpu_notice_covers_every_case(self):
        self.assertIn("No NVIDIA GPU found: CUDA is not needed",
                      self._gpu('RES_GPU=""; RES_NVCC=0; RES_NVIDIA_PCI=0'))
        self.assertIn("NO NVIDIA driver (nvidia-smi) and NO CUDA",
                      self._gpu('RES_GPU=""; RES_NVCC=0; RES_NVIDIA_PCI=1'))
        self.assertIn("CUDA toolkit (nvcc) was NOT found",
                      self._gpu('RES_GPU=nvidia; RES_NVCC=0; RES_NVIDIA_PCI=1'))
        self.assertIn("CUDA is available",
                      self._gpu('RES_GPU=nvidia; RES_NVCC=1; RES_NVIDIA_PCI=1'))

    def test_gpu_notice_logs_to_journal_at_setup(self):
        d = self.fake_bin("logger", f'echo "$@" >> "{self.t}/logged"')
        r = self._run(f'PATH="{d}:$PATH"; RES_GPU=""; RES_NVCC=0; RES_NVIDIA_PCI=1; gpu_notice log')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-t artexnx-install", _read(os.path.join(self.t, "logged")))
        self.assertIn("journalctl -t artexnx-install", r.stdout)

    def test_sysfs_detects_nvidia_card(self):
        pci = os.path.join(self.t, "pci", "0000:01:00.0")
        os.makedirs(pci)
        _write(os.path.join(pci, "vendor"), ["0x10de"])
        _write(os.path.join(pci, "class"), ["0x030000"])
        r = self._run('ARTEXNX_SYSFS_PCI="$T/pci"; detect_resources; echo "PCI=$RES_NVIDIA_PCI"')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PCI=1", r.stdout)

    def test_unattended_uses_cuda_when_ready(self):
        self.fake_bin("nvidia-smi", "echo 8192")
        d = self.fake_bin("nvcc", "exit 0")
        r = subprocess.run(["bash", INSTALL, "--llm", "--llm-test-model", "--dry-run",
                            "--source", ROOT], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, PATH=f"{d}:{os.environ['PATH']}"), check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("from source with CUDA", r.stdout)
        self.assertIn("CUDA is available", r.stdout)

    def test_unattended_without_toolkit_carries_on(self):
        d = self.fake_bin("nvidia-smi", "echo 8192")
        r = subprocess.run(["bash", INSTALL, "--llm", "--llm-test-model", "--dry-run",
                            "--source", ROOT], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, PATH=f"{d}:{os.environ['PATH']}"), check=False)
        if shutil.which("nvcc") or os.path.exists("/usr/local/cuda/bin/nvcc"):
            self.skipTest("this host has a real CUDA toolkit")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("prebuilt", r.stdout)
        self.assertIn("Carrying on without CUDA", r.stdout)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallToolsKali(_Base):
    def _run(self, body: str, path: str | None = None):
        script = f'set -uo pipefail\nsource "{TOOLS}"\n' + APT_STUBS
        if path:
            script += f'PATH="{path}"\n'
        script += body
        return _bash(script, self.t, ARTEXNX_OS_RELEASE=self.os_release,
                     ARTEXNX_KALI_PIN=os.path.join(self.t, "kali.pref"))

    def _bare_path(self) -> str:
        """A PATH with only what kali_needed uses, so the host's own tools are hidden."""
        d = os.path.join(self.t, "bare")
        os.makedirs(d, exist_ok=True)
        for tool in ("awk", "cut", "grep", "sed", "cat"):
            src = shutil.which(tool)
            if src and not os.path.exists(os.path.join(d, tool)):
                os.symlink(src, os.path.join(d, tool))
        return d

    def test_pin_blocks_everything_but_listed_tools(self):
        r = self._run('write_kali_pin; cat "$ARTEXNX_KALI_PIN"')
        self.assertEqual(r.returncode, 0, r.stderr)
        stanzas = [s for s in r.stdout.split("\n\n") if "Pin:" in s]
        self.assertIn("Package: *\nPin: release o=Kali\nPin-Priority: -1", stanzas[0])
        allowed = stanzas[1].splitlines()[0].split(":", 1)[1].split()
        self.assertIn("nikto", allowed)
        self.assertIn("nuclei", allowed)
        self.assertNotIn("seclists", allowed)        # needs kali-defaults: Kali hosts only
        self.assertNotIn("nmap", allowed)            # distro packages never come from Kali
        self.assertTrue(all(not a.startswith("kali") for a in allowed))
        self.assertIn("Pin-Priority: 500", stanzas[1])

    def test_conf_never_lists_kali_meta_packages(self):
        srcs = {"apt", "kali", "kali-fallback", "kali-host"}
        for line in _read(CONF).splitlines():
            parts = line.split()
            if not parts or parts[0].startswith("#"):
                continue
            self.assertIn(parts[0], srcs, line)
            self.assertFalse(parts[1].startswith("kali"), line)
            if parts[0] == "kali-fallback":
                self.assertEqual(len(parts), 3, f"kali-fallback needs a binary: {line}")

    def test_kali_host_detection(self):
        self.assertIn("no", self._run("is_kali_host && echo yes || echo no").stdout)
        _write(self.os_release, ["ID=kali"])
        self.assertIn("yes", self._run("is_kali_host && echo yes || echo no").stdout)

    def test_not_needed_on_debian13_like_host(self):
        # nikto available (e.g. non-free enabled), Go 1.24 packaged -> nothing needs Kali
        self.avail("nikto", "golang-go 2:1.24~2")
        r = self._run("kali_needed", path=self._bare_path())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "")

    def test_needed_on_debian12_like_host(self):
        # no nikto, Go 1.19 only -> nikto and every Go-built tool need Kali
        self.avail("golang-go 2:1.19~1")
        out = self._run("kali_needed", path=self._bare_path()).stdout
        for p in ("nikto", "nuclei", "katana", "subfinder", "dalfox"):
            self.assertIn(f"{p}:", out)
        self.assertNotIn("seclists", out)

    def test_installed_tools_do_not_need_kali(self):
        _write(os.path.join(self.t, "installed"), ["nikto"])
        self.avail("golang-go 2:1.24~2")
        self.assertEqual(self._run("kali_needed", path=self._bare_path()).stdout.strip(), "")

    def test_usable_go_binary_counts(self):
        d = self._bare_path()
        _write(os.path.join(d, "go"), ["#!/bin/sh", "echo go1.22.5"])
        os.chmod(os.path.join(d, "go"), 0o755)
        self.avail("nikto", "golang-go 2:1.19~1")
        self.assertEqual(self._run("kali_needed", path=d).stdout.strip(), "")

    def test_kali_host_needs_nothing(self):
        _write(self.os_release, ["ID=kali"])
        self.assertEqual(self._run("kali_needed", path=self._bare_path()).stdout.strip(), "")

    def test_unavailable_package_is_reported_not_fatal(self):
        self.avail("nmap")
        r = self._run('apt_install_each nmap seclists; printf "%s\\n" "${SKIPPED[@]}"')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("seclists: not available", r.stdout)
        self.assertIn("apt-get install -y nmap", self.calls())


class AgentWordlist(unittest.TestCase):
    def test_falls_back_when_configured_file_is_missing(self):
        spec = importlib.util.spec_from_file_location(
            "agent_server_wl", os.path.join(ROOT, "tool-agent", "agent_server.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with tempfile.TemporaryDirectory() as d:
            fallback = os.path.join(d, "common.txt")
            open(fallback, "w").close()
            m.WORDLIST_CANDIDATES = ("/nonexistent/seclists/common.txt", fallback)
            os.environ["ARTEXNX_WORDLIST"] = "/nonexistent/seclists/common.txt"
            try:
                self.assertEqual(m.default_wordlist(), fallback)
                os.environ["ARTEXNX_WORDLIST"] = fallback
                self.assertEqual(m.default_wordlist(), fallback)
            finally:
                os.environ.pop("ARTEXNX_WORDLIST", None)


if __name__ == "__main__":
    unittest.main()
