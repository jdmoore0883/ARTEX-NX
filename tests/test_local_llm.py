"""Regression tests: local reasoner (llama.cpp-style OpenAI server) + Hermes adapter.

A stub HTTP server plays llama-server; no model, network or `claude` needed.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-llm-")
os.environ.update({
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    # the "claude" backend is the stub (used by the fallback test)
    "ARTEXNX_LLM_CMD": f"{sys.executable} {os.path.join(HERE, 'stub_llm.py')}",
})
sys.path.insert(0, os.path.join(ROOT, "harness"))

import uisettings  # noqa: E402
from agents.llm import LLMError, LLMUnavailableError  # noqa: E402
from agents.local_llm import (  # noqa: E402
    LocalLLMDriver,
    decision_from_reply,
    decision_schema,
    role_tools,
)
from agents.routing import FallbackDriver, make_driver  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402


class _Stub(BaseHTTPRequestHandler):
    reply: ClassVar[dict] = {}
    status = 200
    seen: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Stub.seen.append({"body": body, "auth": self.headers.get("Authorization")})
        data = json.dumps(_Stub.reply).encode()
        self.send_response(_Stub.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')


def _msg(content="", tool_calls=None):
    m = {"role": "assistant", "content": content}
    if tool_calls is not None:
        m["tool_calls"] = tool_calls
    return {"choices": [{"message": m}], "usage": {"prompt_tokens": 120, "completion_tokens": 30}}


def _tc(name, args):
    return {"type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class StubServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _Stub)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        _Stub.seen.clear()
        _Stub.status = 200


class Translation(unittest.TestCase):
    def test_structured_tool_calls(self):
        d = decision_from_reply({"content": "scan it", "tool_calls": [
            _tc("run_tool", {"tool": "nmap", "args": {"target": "app.acme.test"}}),
            _tc("record_fact", {"summary": "s"})]}, "worker")
        self.assertEqual([a["type"] for a in d["actions"]], ["run_tool", "record_fact"])
        self.assertEqual(d["actions"][0]["args"]["target"], "app.acme.test")
        self.assertEqual(d["thought"], "scan it")

    def test_hermes_text_blocks(self):
        content = ('Probe the web port.\n<tool_call>\n{"name": "run_tool", "arguments": '
                   '{"tool": "httpx", "args": {"target": "https://app.acme.test"}}}\n</tool_call>')
        d = decision_from_reply({"content": content}, "worker")
        self.assertEqual(d["actions"][0], {"type": "run_tool", "tool": "httpx",
                                           "args": {"target": "https://app.acme.test"}})
        self.assertEqual(d["thought"], "Probe the web port.")

    def test_plain_decision_json_accepted(self):
        d = decision_from_reply({"content": '{"thought":"t","actions":[{"type":"done"}]}'},
                                "planner")
        self.assertEqual(d["actions"], [{"type": "done"}])

    def test_unknown_action_rejected(self):
        with self.assertRaises(LLMError):
            decision_from_reply({"tool_calls": [_tc("run_terminal_command",
                                                    {"command": "id"})]}, "worker")
        with self.assertRaises(LLMError):   # a worker action is not a planner action
            decision_from_reply({"tool_calls": [_tc("run_tool", {"tool": "nmap"})]}, "planner")

    def test_bad_arguments_rejected(self):
        with self.assertRaises(LLMError):
            decision_from_reply({"tool_calls": [{"function": {"name": "done",
                                                              "arguments": "{oops"}}]}, "worker")
        with self.assertRaises(LLMError):
            decision_from_reply({"content": "<tool_call>{nope</tool_call>"}, "worker")
        with self.assertRaises(LLMError):
            decision_from_reply({"content": "I think we should scan."}, "worker")

    def test_bare_function_call_json(self):
        # what Bimo-7B emits natively when its chat template ignores `tools`
        d = decision_from_reply({"content": '{"name": "run_tool", "arguments": '
                                 '{"tool": "nmap", "args": {"target": "app.acme.test"}}}'},
                                "worker")
        self.assertEqual(d["actions"], [{"type": "run_tool", "tool": "nmap",
                                         "args": {"target": "app.acme.test"}}])
        d = decision_from_reply({"content": '```json\n[{"name": "record_fact", "arguments": '
                                 '{"summary": "s"}}, {"name": "done", "parameters": {}}]\n```'},
                                "worker")
        self.assertEqual([a["type"] for a in d["actions"]], ["record_fact", "done"])

    def test_bare_call_with_invented_name_rejected(self):
        with self.assertRaises(LLMError):
            decision_from_reply({"content": '{"name": "port_scan", "arguments": '
                                 '{"target": "app.acme.test"}}'}, "worker")

    def test_decision_schema_lists_every_field(self):
        sch = decision_schema("worker", ["nmap", "curl"])
        self.assertEqual(sch["required"], ["thought", "actions"])
        self.assertEqual(sch["properties"]["actions"]["minItems"], 1)
        branches = {b["properties"]["type"]["const"]: b
                    for b in sch["properties"]["actions"]["items"]["anyOf"]}
        self.assertEqual(set(branches), {t["function"]["name"]
                                         for t in role_tools("worker")})
        run = branches["run_tool"]
        self.assertEqual(run["required"], ["type", "tool", "args"])
        self.assertEqual(run["properties"]["tool"]["enum"], ["curl", "nmap"])
        # llama.cpp treats a missing additionalProperties as false: free-form
        # args must be opened or the grammar only allows {}
        self.assertIs(run["properties"]["args"]["additionalProperties"], True)
        self.assertNotIn("additionalProperties",
                         branches["insert_assets"]["properties"]["assets"]["items"])
        self.assertEqual(set(branches["record_finding"]["properties"]),
                         {"type", "title", "severity", "poe", "description",
                          "evidence", "asset_ids"})
        planner = {b["properties"]["type"]["const"] for b in
                   decision_schema("planner")["properties"]["actions"]["items"]["anyOf"]}
        self.assertEqual(planner, {"dispatch_intent", "prove_goal", "done"})

    def test_role_tools_enum(self):
        names = {t["function"]["name"] for t in role_tools("worker", ["nmap", "curl"])}
        self.assertIn("run_tool", names)
        run = next(t for t in role_tools("worker", ["nmap", "curl"])
                   if t["function"]["name"] == "run_tool")
        self.assertEqual(run["function"]["parameters"]["properties"]["tool"]["enum"],
                         ["curl", "nmap"])


class Driver(StubServer):
    def test_default_format_is_json_schema(self):
        _Stub.reply = _msg('{"thought":"t","actions":[{"type":"done"}]}')
        LocalLLMDriver(self.url, role="worker", tool_names=["nmap"]).decide("SYS", "USER")
        body = _Stub.seen[-1]["body"]
        self.assertNotIn("tools", body)
        self.assertEqual(body["response_format"]["json_schema"]["schema"],
                         decision_schema("worker", ["nmap"]))
        make_driver("worker", {"reasoner": "local", "llm_url": self.url}).decide("S", "U")
        self.assertIn("response_format", _Stub.seen[-1]["body"])

    def test_decide_sends_tools_token_and_sampling(self):
        _Stub.reply = _msg("", [_tc("done", {"reason": "x"})])
        drv = LocalLLMDriver(self.url, token="t0ken", role="worker", tool_names=["nmap"],
                             fmt="hermes")
        decision, res = drv.decide("SYS", "USER")
        self.assertEqual(decision["actions"], [{"type": "done", "reason": "x"}])
        self.assertEqual((res.input_tokens, res.output_tokens), (120, 30))
        self.assertTrue(res.backend.startswith("local"))
        sent = _Stub.seen[-1]
        self.assertEqual(sent["auth"], "Bearer t0ken")
        self.assertEqual(sent["body"]["temperature"], 0.1)
        self.assertEqual(sent["body"]["top_p"], 0.95)
        self.assertEqual(sent["body"]["messages"][0]["role"], "system")
        self.assertIn("tools", sent["body"])

    def test_json_schema_mode(self):
        _Stub.reply = _msg('{"thought":"t","actions":[{"type":"done"}]}')
        drv = LocalLLMDriver(self.url, role="planner", fmt="json_schema")
        drv.decide("SYS", "USER")
        body = _Stub.seen[-1]["body"]
        self.assertNotIn("tools", body)
        self.assertEqual(body["response_format"]["type"], "json_schema")

    def test_503_is_unavailable(self):
        _Stub.status = 503
        _Stub.reply = {"error": "loading model"}
        with self.assertRaises(LLMUnavailableError):
            LocalLLMDriver(self.url).decide("S", "U")

    def test_unreachable_is_unavailable(self):
        with self.assertRaises(LLMUnavailableError):
            LocalLLMDriver("http://127.0.0.1:9", timeout=2).decide("S", "U")

    def test_health(self):
        self.assertTrue(LocalLLMDriver(self.url).health()["ok"])


class Routing(unittest.TestCase):
    def test_default_is_claude(self):
        self.assertEqual(make_driver("worker", {}).backend, "cmd")   # stub replaces the CLI

    def test_per_role_override(self):
        cfg = {"reasoner": "claude", "reasoner_worker": "local"}
        self.assertIsInstance(make_driver("worker", cfg), FallbackDriver)
        self.assertNotIsInstance(make_driver("planner", cfg), FallbackDriver)

    def test_pause_reraises(self):
        drv = make_driver("planner", {"reasoner": "local", "llm_url": "http://127.0.0.1:9",
                                      "llm_timeout": 2}, action_getter=lambda: "pause")
        with self.assertRaises(LLMUnavailableError):
            drv.decide("You are the PLANNER agent", "u")

    def test_fallback_uses_claude_and_labels_it(self):
        drv = make_driver("planner", {"reasoner": "local", "llm_url": "http://127.0.0.1:9",
                                      "llm_timeout": 2},
                          action_getter=lambda: "fallback_claude")
        decision, res = drv.decide("You are the PLANNER agent", "u")
        self.assertEqual(decision["actions"][0]["type"], "dispatch_intent")
        self.assertIn("fallback", res.backend)

    def test_ui_settings_override_config(self):
        eff = uisettings.effective_llm_cfg({"reasoner": "claude"},
                                           {**uisettings.DEFAULTS, "reasoner": "local"})
        self.assertEqual(eff["reasoner"], "local")


class EngineEndToEnd(StubServer):
    def tearDown(self):
        try:
            os.remove(os.environ["ARTEXNX_UI_SETTINGS"])
        except OSError:
            pass

    def _task(self, db):
        g = Graph(db)
        cid = g.create_company("Acme")
        g.add_scope(cid, "include", "*.acme.test")
        return g, g.create_task(cid, "t", "explore acme.test", budget_turns=10)

    def test_local_planner_proves_goal_and_records_backend(self):
        db = os.path.join(_TMP, "e2e.db")
        g, tid = self._task(db)
        _Stub.reply = _msg("", [_tc("prove_goal", {"rationale": "stub"})])
        cfg = {"db_path": db, "agent_url": "http://127.0.0.1:9",
               "reasoner": "local", "llm_url": self.url}
        out = Engine(EngineConfig.from_cfg(cfg)).run_task(tid)
        self.assertEqual(out["status"], "done")
        rows = g._conn.execute("SELECT backend, input_tokens FROM llm_calls "
                               "WHERE task_id=?", (tid,)).fetchall()
        self.assertTrue(rows and rows[0][0].startswith("local"))
        self.assertEqual(rows[0][1], 120)

    def test_local_down_pauses_task(self):
        db = os.path.join(_TMP, "down.db")
        g, tid = self._task(db)
        cfg = {"db_path": db, "agent_url": "http://127.0.0.1:9", "reasoner": "local",
               "llm_url": "http://127.0.0.1:9", "llm_timeout": 2}
        out = Engine(EngineConfig.from_cfg(cfg)).run_task(tid)
        self.assertEqual(out["status"], "interrupted")
        self.assertEqual(g.get_task(tid)["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
