"""Regression tests: promoting a learned candidate must always leave a pack
that parses, even when the model's args contain control characters (e.g.
newline-separated curl headers) or keys that aren't TOML bare keys.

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
sys.path.insert(0, os.path.join(ROOT, "harness"))

import learning  # noqa: E402
import playbooks  # noqa: E402
from agents.rules import classify_llm_action  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "agent_server", os.path.join(ROOT, "tool-agent", "agent_server.py"))
agent_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_server)


class PromoteRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="artexnx-pb-")
        os.environ["ARTEXNX_PLAYBOOKS_DIR"] = self.tmp
        self.cfg = {"db_path": os.path.join(self.tmp, "x.db")}

    def tearDown(self):
        os.environ.pop("ARTEXNX_PLAYBOOKS_DIR", None)

    def _promote(self, sig, tool, args):
        return playbooks.promote_candidate(
            self.cfg, {"signature": sig, "tool": tool,
                       "args_sig": json.dumps(args, sort_keys=True)})

    def test_unknown_or_fixed_target_refused(self):
        with self.assertRaises(ValueError):
            self._promote("unknown", "curl", {"target": "https://www.acme.test"})
        with self.assertRaises(ValueError):
            self._promote("host|any", "curl", {"target": "https://www.{url}"})
        self.assertIsNone(playbooks._pack_path(self.cfg, playbooks.LEARNED_PACK))

    def test_auto_promote_skips_unpromotable(self):
        class DB:
            def candidate_stats(self, min_recurrence=1):
                base = {"times_seen": 5, "distinct_targets": 3, "scope_blocks": 0}
                return [dict(base, signature="unknown", tool="curl",
                             args_sig='{"target": "https://acme.test"}'),
                        dict(base, signature="host|any", tool="httpx",
                             args_sig='{"target": "https://{host}"}')]

            def mark_candidate_promoted(self, *a):
                return 1
        got = learning.auto_promote(self.cfg, DB(), {"pb_mode": "auto"})
        self.assertEqual(got, ["learned-host-any-httpx"])

    def test_newline_in_arg_survives(self):
        hdr = "Content-Type: application/json\nX-Requested-With: XMLHttpRequest"
        self._promote("endpoint|path", "curl",
                      {"headers": hdr, "method": "POST", "target": "{value}x"})
        # a second promote re-reads the pack -- this is where it used to fail
        self._promote("host|any", "httpx", {"target": "https://{host}"})
        pack = playbooks.parse_pack(
            playbooks.read_pack_text(self.cfg, playbooks.LEARNED_PACK), "toml")
        curl = next(r for r in pack["rules"] if r["then"]["tool"] == "curl")
        self.assertEqual(curl["then"]["args"]["headers"], hdr)
        self.assertEqual(len(pack["rules"]), 2)

    def test_awkward_strings_and_keys(self):
        args = {"cmd": 'a\tb\r\x00\x7f"\\c',
                "headers": {"X Custom.Key": "v", "Content-Type": "t"},
                "n": None}
        text = playbooks.dump_pack_toml({"name": "t", "rules": [
            {"id": "r", "when": {"asset_kind": "host"},
             "then": {"tool": "bash", "args": args}}]})
        got = playbooks.parse_pack(text, "toml")["rules"][0]["then"]["args"]
        self.assertEqual(got["cmd"], args["cmd"])
        self.assertEqual(got["headers"], args["headers"])
        self.assertEqual(got["n"], "")


HOST = {"kind": "host", "value": "acme.test"}


class Templating(unittest.TestCase):
    def canon(self, asset, args):
        return json.loads(playbooks.canonicalize_args(
            args, playbooks.asset_vars(asset)))

    def test_host_prefers_host_token_and_respects_boundaries(self):
        self.assertEqual(self.canon(HOST, {"target": "https://acme.test/"}),
                         {"target": "https://{host}/"})
        # a subdomain / longer name is NOT the asset -> left concrete
        self.assertEqual(self.canon(HOST, {"target": "https://www.acme.test"}),
                         {"target": "https://www.acme.test"})
        self.assertEqual(self.canon(HOST, {"cmd": "dig acme.test.example"}),
                         {"cmd": "dig acme.test.example"})

    def test_endpoint_value_path_suffix(self):
        ep = {"kind": "endpoint", "value": "https://acme.test/api/"}
        args = self.canon(ep, {"target": "https://acme.test/api/FUZZ"})
        self.assertEqual(args, {"target": "{value}FUZZ"})
        self.assertTrue(playbooks.promotable("endpoint|path", args)[0])

    def test_promotable(self):
        P = playbooks.promotable
        for good in ("{host}", "https://{host}/", "{host}:{port}", "{value}FUZZ", "{url}"):
            self.assertTrue(P("host|any", {"target": good})[0], good)
        for bad in ("acme.test", "https://www.{url}", "https://{url}", "x.{host}",
                    "{host}.evil", "{url}.evil"):
            self.assertFalse(P("host|any", {"target": bad})[0], bad)
        self.assertFalse(P("unknown", {"target": "{host}"})[0])

    def test_classify_picks_most_specific_asset(self):
        assets = [{"kind": "host", "value": "acme.test"},
                  {"kind": "host", "value": "www.acme.test"}]
        c = classify_llm_action([], assets, "curl", {"target": "https://www.acme.test"})
        self.assertEqual((c["signature"], json.loads(c["args_sig"])),
                         ("host|any", {"target": "https://{host}"}))
        # bash aims through `cmd`
        c = classify_llm_action([], assets, "bash", {"cmd": "dig +short acme.test"})
        self.assertEqual(json.loads(c["args_sig"]), {"cmd": "dig +short {host}"})
        # names no known asset -> unknown, not a substring match on acme.test
        c = classify_llm_action([], assets, "curl", {"target": "https://api.acme.test"})
        self.assertEqual(c["signature"], "unknown")


class CurlHeaders(unittest.TestCase):
    def test_header_forms(self):
        want = {"A": "1", "B": "x: y"}
        for h in (want, "A: 1\nB: x: y", ["A: 1", "B: x: y"]):
            argv, meta = agent_server.build_argv(
                "curl", {"target": "http://acme.test/", "headers": h})
            self.assertEqual(meta["req_headers"], want)
            self.assertIn("A: 1", argv)
            self.assertIn("B: x: y", argv)


if __name__ == "__main__":
    unittest.main()
