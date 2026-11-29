"""Regression tests for the github-dork tool + secrets-recon playbook pack.

github-dork searches public GitHub code for leaked secrets referencing an
in-scope domain. Its `target` is that domain, so it is scope-gated like any host;
`pattern` tokens are charset-validated and can never become a gh flag.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "harness"))

import playbooks  # noqa: E402
from agents.rules import RuleDriver  # noqa: E402
from scope import ScopeGate  # noqa: E402
from tools import (  # noqa: E402
    TARGETED_TOOLS,
    TOOL_CATALOGUE,
    ToolDispatcher,
    ToolResult,
)

_spec = importlib.util.spec_from_file_location(
    "agent_server", os.path.join(ROOT, "tool-agent", "agent_server.py"))
agent_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_server)
build_argv = agent_server.build_argv


class BuildArgvTests(unittest.TestCase):
    def test_basic_query(self):
        argv, traffic = build_argv("github-dork",
                                   {"target": "acme.test", "pattern": "filename:.env"})
        self.assertIsNone(traffic)
        self.assertEqual(argv[:4], ["gh", "search", "code", "acme.test"])
        self.assertIn("filename:.env", argv)
        self.assertIn("--limit", argv)
        self.assertIn("--json", argv)

    def test_default_and_capped_limit(self):
        argv = build_argv("github-dork", {"target": "acme.test"})[0]
        self.assertEqual(argv[argv.index("--limit") + 1], "30")
        argv = build_argv("github-dork", {"target": "acme.test", "limit": 99999})[0]
        self.assertEqual(argv[argv.index("--limit") + 1],
                         str(agent_server.GITHUB_DORK_MAX_LIMIT))

    def test_multi_token_pattern_splits_into_terms(self):
        argv = build_argv("github-dork",
                          {"target": "acme.test", "pattern": "api_key extension:json"})[0]
        self.assertIn("api_key", argv)
        self.assertIn("extension:json", argv)

    def test_flag_smuggling_rejected(self):
        with self.assertRaises(PermissionError):
            build_argv("github-dork", {"target": "acme.test", "pattern": "--help"})

    def test_shell_metachars_rejected(self):
        for bad in ["foo;rm", "a`b`", "$(id)", "a|b", "x>y"]:
            with self.assertRaises(PermissionError):
                build_argv("github-dork", {"target": "acme.test", "pattern": bad})

    def test_missing_target_rejected(self):
        with self.assertRaises(ValueError):
            build_argv("github-dork", {"pattern": "filename:.env"})

    def test_registered_everywhere(self):
        self.assertIn("github-dork", TOOL_CATALOGUE)
        self.assertIn("github-dork", TARGETED_TOOLS)
        self.assertIn("github-dork", agent_server.AVAILABLE_TOOLS)


class _FakeAgent:
    """Records the last dispatched tool call instead of hitting a real agent."""
    def __init__(self):
        self.calls = []

    def run(self, tool, args):
        self.calls.append((tool, args))
        return ToolResult(True, tool, [], "", "", 0, 1)


class ScopeGatingTests(unittest.TestCase):
    def setUp(self):
        self.agent = _FakeAgent()
        self.disp = ToolDispatcher(self.agent, ScopeGate(includes=["acme.test"]))

    def test_in_scope_domain_dispatched(self):
        res = self.disp.dispatch("github-dork",
                                 {"target": "acme.test", "pattern": "filename:.env"})
        self.assertTrue(res.ok)
        self.assertEqual(self.agent.calls[0][0], "github-dork")

    def test_out_of_scope_domain_denied(self):
        res = self.disp.dispatch("github-dork",
                                 {"target": "evil.test", "pattern": "filename:.env"})
        self.assertFalse(res.ok)
        self.assertIn("SCOPE DENIED", res.error)
        self.assertEqual(self.agent.calls, [])   # never left the harness


class SecretsReconPackTests(unittest.TestCase):
    def _rules(self):
        path = os.path.join(ROOT, "harness", "playbooks_default", "secrets-recon.toml")
        with open(path) as f:
            pack = playbooks.parse_pack(f.read(), "toml")
        return pack, [playbooks.Rule(id=r["id"], name=r["name"], when=r["when"],
                                     then=r["then"], enabled=r["enabled"],
                                     origin=r["origin"], pack="secrets-recon")
                      for r in pack["rules"]]

    def test_pack_parses(self):
        pack, rules = self._rules()
        self.assertEqual(pack["name"], "secrets-recon")
        self.assertTrue(rules)
        self.assertTrue(all(r.tool == "github-dork" for r in rules))

    def test_fires_on_root_domain_with_host_token(self):
        _, rules = self._rules()
        driver = RuleDriver(rules)
        asset = {"kind": "root_domain", "value": "acme.test", "attrs": {}}
        action = driver.next_action([asset], executed=set())
        self.assertIsNotNone(action)
        call = action["actions"][0]
        self.assertEqual(call["tool"], "github-dork")
        self.assertEqual(call["args"]["target"], "acme.test")

    def test_also_fires_on_subdomain(self):
        _, rules = self._rules()
        self.assertTrue(RuleDriver(rules).would_cover(
            [{"kind": "subdomain", "value": "api.acme.test", "attrs": {}}]))

    def test_ignores_non_domain_assets(self):
        _, rules = self._rules()
        self.assertFalse(RuleDriver(rules).would_cover(
            [{"kind": "service", "value": "https://acme.test", "attrs": {}}]))


if __name__ == "__main__":
    unittest.main()
