"""Regression tests: free-form `flags` can't widen scope, and model-inserted
assets are scope-checked.

Before 0.35.0 only `args["target"]` was scope-checked, so a bare host in nmap
`flags`, or a second `-u`/`-l` for httpx/nuclei, reached argv unchecked, and
`insert_assets` put out-of-scope hosts into the asset graph.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-flags-")
os.environ.update({
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_LLM_CMD": f"{sys.executable} {os.path.join(HERE, 'stub_llm.py')}",
})
sys.path.insert(0, os.path.join(ROOT, "harness"))

import scope  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402
from scope import ScopeGate, looks_like_target  # noqa: E402
from tools import ToolDispatcher, ToolResult  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "agent_server", os.path.join(ROOT, "tool-agent", "agent_server.py"))
agent_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_server)

GATE = ScopeGate(includes=["*.acme.test", "10.0.0.0/24"], excludes=["admin.acme.test"])


class _RecordingAgent:
    def __init__(self):
        self.calls = []

    def run(self, tool, args):
        self.calls.append((tool, args))
        return ToolResult(True, tool, [tool], "ok", "", 0, 1)


def _dispatch(tool, args):
    agent = _RecordingAgent()
    res = ToolDispatcher(agent, GATE).dispatch(tool, args)
    return res, agent.calls


class LooksLikeTarget(unittest.TestCase):
    def test_destinations(self):
        for tok in ["10.9.9.9", "10.9.9.0/24", "evil.example.com", "https://x.example.com/a",
                    "evil.example.com:8443", "evil.example.com/path", "[::1]", "@8.8.8.8"]:
            self.assertTrue(looks_like_target(tok), tok)

    def test_non_destinations(self):
        for tok in ["80,443", "1-1000", "-sV", "/usr/share/wordlists/x.txt", "out.txt",
                    "cves/2021/x.yaml", "T4", "200,301", "http.useragent=x", "1.5", "x.nse"]:
            self.assertFalse(looks_like_target(tok), tok)


class CheckFlags(unittest.TestCase):
    def test_nmap_bare_out_of_scope_host_denied(self):
        res, calls = _dispatch("nmap", {"target": "app.acme.test", "flags": "-sV 10.9.9.9"})
        self.assertFalse(res.ok)
        self.assertIn("SCOPE DENIED", res.error)
        self.assertEqual(calls, [])

    def test_nmap_input_list_denied(self):
        res, calls = _dispatch("nmap", {"target": "app.acme.test", "flags": "-iL hosts.txt"})
        self.assertIn("-iL", res.error)
        self.assertEqual(calls, [])

    def test_httpx_second_target_denied(self):
        for flags in ["-u https://evil.example.com", "-u=https://app.acme.test", "-l list"]:
            res, calls = _dispatch("httpx", {"target": "https://app.acme.test", "flags": flags})
            self.assertFalse(res.ok, flags)
            self.assertEqual(calls, [])

    def test_excluded_host_in_flags_denied(self):
        res, _ = _dispatch("nmap", {"target": "app.acme.test", "flags": "admin.acme.test"})
        self.assertIn("exclude", res.error)

    def test_opt_value_destination_checked(self):
        res, _ = _dispatch("sqlmap", {"target": "https://app.acme.test/?id=1",
                                      "flags": "--proxy=http://evil.example.com:8080"})
        self.assertFalse(res.ok)

    def test_in_scope_extra_tokens_allowed(self):
        res, calls = _dispatch("nmap", {"target": "app.acme.test",
                                        "flags": "-sV -p 80,443 -oN out.txt 10.0.0.7"})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(calls), 1)

    def test_dig_resolver_allowed(self):
        res, _ = _dispatch("dig", {"target": "acme.test", "flags": "@1.1.1.1 +short"})
        self.assertTrue(res.ok, res.error)

    def test_bash_cmd_destinations_checked(self):
        res, _ = _dispatch("bash", {"cmd": "curl -s http://evil.example.com"})
        self.assertFalse(res.ok)
        res, _ = _dispatch("bash", {"cmd": "curl -s http://app.acme.test"})
        self.assertTrue(res.ok, res.error)


class AgentDefenceInDepth(unittest.TestCase):
    def test_tables_match(self):
        self.assertEqual(scope.FLAG_TARGET_OPTS, agent_server.FLAG_TARGET_OPTS)

    def test_agent_refuses_target_options(self):
        with self.assertRaises(PermissionError):
            agent_server.build_argv("nuclei", {"target": "https://app.acme.test",
                                               "flags": "-l targets.txt"})
        with self.assertRaises(PermissionError):
            agent_server.build_argv("ffuf", {"target": "https://app.acme.test",
                                             "flags": ["-input-cmd", "id"]})

    def test_agent_allows_ordinary_flags(self):
        argv, _ = agent_server.build_argv("nmap", {"target": "app.acme.test",
                                                   "flags": "-sV -p 80"})
        self.assertEqual(argv[-1], "app.acme.test")


class NmapTargetNormalization(unittest.TestCase):
    """nmap rejects host:port and URLs (local models send both)."""

    def _argv(self, target, flags=""):
        return agent_server.build_argv("nmap", {"target": target, "flags": flags})[0]

    def test_host_port_becomes_dash_p(self):
        self.assertEqual(self._argv("127.0.0.1:8000"),
                         ["nmap", "-Pn", "-T3", "-p", "8000", "127.0.0.1"])
        self.assertEqual(self._argv("app.acme.test:8443")[-3:],
                         ["-p", "8443", "app.acme.test"])

    def test_urls(self):
        self.assertEqual(self._argv("http://127.0.0.1:8000/login")[-3:],
                         ["-p", "8000", "127.0.0.1"])
        self.assertEqual(self._argv("https://app.acme.test/")[-3:],
                         ["-p", "443", "app.acme.test"])
        self.assertEqual(self._argv("http://app.acme.test")[-3:],
                         ["-p", "80", "app.acme.test"])
        self.assertEqual(self._argv("http://[2001:db8::1]:8080/")[-3:],
                         ["-p", "8080", "2001:db8::1"])

    def test_flags_that_choose_ports_win(self):
        for flags in ("-p 22,80", "-p80", "--top-ports 100", "--top-ports=100", "-F"):
            argv = self._argv("127.0.0.1:8000", flags)
            self.assertEqual(argv[-1], "127.0.0.1", flags)
            self.assertNotIn("8000", argv, flags)

    def test_untouched_shapes(self):
        for t in ("app.acme.test", "192.0.2.10", "192.0.2.0/24", "2001:db8::1",
                  "app.acme.test:99999"):
            argv = self._argv(t)
            self.assertNotIn("-p", argv, t)
        self.assertEqual(self._argv("192.0.2.0/24")[-1], "192.0.2.0/24")

    def test_host_matches_what_scope_checked(self):
        # the agent must never scan a different host than ScopeGate approved
        gate = scope.ScopeGate(["*.acme.test"], [])
        for t in ("http://app.acme.test@evil.test:8000/", "evil.test:80",
                  "app.acme.test:80"):
            host = self._argv(t)[-1]
            self.assertEqual(gate.check(t).allowed, gate.check(host).allowed, t)


class InsertAssetsScope(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("STUB_WORKER_ACTIONS", None)

    def test_out_of_scope_assets_become_a_fact(self):
        db = os.path.join(_TMP, "assets.db")
        g = Graph(db)
        cid = g.create_company("Acme")
        g.add_scope(cid, "include", "*.acme.test")
        tid = g.create_task(cid, "t", "explore acme.test", budget_turns=10)
        g.add_intent(tid, "probe", "")
        intent = g.claim_next_intent(tid)
        os.environ["STUB_WORKER_ACTIONS"] = json.dumps([{"type": "insert_assets", "assets": [
            {"kind": "subdomain", "value": "api.acme.test"},
            {"kind": "subdomain", "value": "evil.example.com"},
            {"kind": "app", "value": "nginx/1.18"}]}])
        eng = Engine(EngineConfig(db_path=db, agent_url="http://127.0.0.1:9", agent_token=""))
        eng.run_worker(tid, intent)
        values = {a["value"] for a in g.list_assets(cid)}
        self.assertIn("api.acme.test", values)
        self.assertIn("nginx/1.18", values)
        self.assertNotIn("evil.example.com", values)
        facts = g.list_facts(tid)
        self.assertTrue(any("out-of-scope" in f["summary"] and "evil.example.com" in f["detail"]
                            for f in facts))


if __name__ == "__main__":
    unittest.main()
