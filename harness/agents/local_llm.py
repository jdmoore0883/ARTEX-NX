"""
Local reasoner: an OpenAI-compatible chat server (llama.cpp `llama-server`) on
this host or another one, addressed by `llm_url` / `llm_token` exactly like the
tool agent. Stdlib only (urllib).

The boundary is unchanged: the model only PROPOSES. Its reply is translated into
the same decision JSON ClaudeDriver returns ({"thought", "actions": [...]}) and
the orchestrator validates and executes it.

Formats (`llm_format`):
  hermes       (default) declare the role's actions as functions (OpenAI `tools`)
               and read `tool_calls`, or `<tool_call>{...}</tool_call>` blocks in
               the text (Hermes / Qwen format, what Bimo-7B was trained on).
  json_schema  constrain the reply to the decision JSON (response_format).
Either way a plain decision-JSON reply is accepted too.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from agents.llm import LLMError, LLMResult, LLMUnavailableError, _extract_json

# ---------- per-role action declarations (the JSON protocol, as functions) ----------

_STR = {"type": "string"}
_IDS = {"type": "array", "items": {"type": "string"}}


def _fn(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required}}}


def _run_tool_fn(tools: list[str]) -> dict:
    tool = {"type": "string", "enum": sorted(tools)} if tools else _STR
    return _fn("run_tool", "Run ONE allowlisted tool against an in-scope target. "
               "At most one run_tool per turn.",
               {"tool": tool, "args": {"type": "object",
                                       "description": "tool args, e.g. {\"target\": ...}"}},
               ["tool", "args"])


_DONE = _fn("done", "Finish: nothing more to do for now.", {"reason": _STR}, [])


def role_tools(role: str, tool_names: list[str] | None = None) -> list[dict]:
    tools = tool_names or []
    if role == "planner":
        return [
            _fn("dispatch_intent", "Dispatch one small, concrete testing direction "
                "for a worker.", {"summary": _STR, "detail": _STR, "asset_ids": _IDS},
                ["summary"]),
            _fn("prove_goal", "The goal is proven by the recorded evidence.",
                {"rationale": _STR}, ["rationale"]),
            _DONE,
        ]
    if role == "retester":
        return [
            _run_tool_fn(tools),
            _fn("record_finding_retest_result", "Record the retest verdict.",
                {"result": {"type": "string", "enum": ["still_reproducible", "fixed",
                                                       "cannot_confirm"]},
                 "note": _STR}, ["result"]),
        ]
    return [
        _run_tool_fn(tools),
        _fn("insert_assets", "Register discovered hosts/services/endpoints.",
            {"assets": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": ["root_domain", "subdomain", "ip",
                                                    "service", "app", "endpoint"]},
                "value": _STR}, "required": ["kind", "value"]}}}, ["assets"]),
        _fn("record_fact", "Record a durable observation.",
            {"summary": _STR, "detail": _STR, "asset_ids": _IDS}, ["summary"]),
        _fn("record_finding", "Record a real issue with verbatim evidence.",
            {"title": _STR,
             "severity": {"type": "string",
                          "enum": ["info", "low", "medium", "high", "critical"]},
             "poe": {"type": "string", "enum": ["asserted", "observed", "proven"]},
             "description": _STR, "evidence": _STR, "asset_ids": _IDS},
            ["title", "severity", "evidence"]),
        _DONE,
    ]


def allowed_actions(role: str) -> set[str]:
    return {t["function"]["name"] for t in role_tools(role)}


HERMES_ADDENDUM = """

## How to answer (tool-calling mode)
Answer by CALLING the functions provided; each call is one action (same names
and fields as the JSON actions above). You may make several calls, but at most
ONE run_tool per turn. Put a one-line reason in plain text before the calls.
Do not invent function names."""

_DECISION_SCHEMA = {
    "type": "object",
    "properties": {"thought": _STR, "actions": {"type": "array", "items": {
        "type": "object", "properties": {"type": _STR}, "required": ["type"]}}},
    "required": ["actions"],
}

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)


# ---------- reply -> decision translation (pure, unit-tested) ----------

def _call_to_action(name: str, arguments) -> dict:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError as e:
            raise LLMError(f"tool call {name!r} has invalid JSON arguments: {e}")
    if not isinstance(arguments, dict):
        raise LLMError(f"tool call {name!r} arguments are not an object")
    return {"type": name, **arguments}


def decision_from_reply(message: dict, role: str) -> dict:
    """Translate one OpenAI-style assistant message into the decision JSON.

    Order: structured `tool_calls` -> `<tool_call>` blocks in the text -> a plain
    decision JSON object in the text. Unknown action names raise LLMError."""
    content = message.get("content") or ""
    actions: list[dict] = []
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        actions.append(_call_to_action(str(fn.get("name", "")), fn.get("arguments", {})))
    if not actions:
        for block in _TOOL_CALL_RE.findall(content):
            try:
                obj = json.loads(block)
            except json.JSONDecodeError as e:
                raise LLMError(f"invalid JSON inside <tool_call>: {e}: {block[:200]!r}")
            actions.append(_call_to_action(str(obj.get("name", "")),
                                           obj.get("arguments", obj.get("parameters", {}))))
    if actions:
        thought = _TOOL_CALL_RE.sub("", content).strip()[:500]
        decision = {"thought": thought, "actions": actions}
    else:
        decision = _extract_json(content)
        if not isinstance(decision.get("actions"), list):
            raise LLMError(f"model reply has no actions: {content[:300]!r}")
    ok = allowed_actions(role)
    for a in decision["actions"]:
        if a.get("type") not in ok:
            raise LLMError(f"model proposed unknown {role} action {a.get('type')!r}")
    return decision


# ---------- the driver ----------

class LocalLLMDriver:
    """Same decide()/complete() surface as ClaudeDriver, for one role."""

    backend = "local"

    def __init__(self, url: str, token: str = "", model: str = "", role: str = "worker",
                 timeout: int = 1200, temperature: float = 0.1, top_p: float = 0.95,
                 fmt: str = "hermes", tool_names: list[str] | None = None,
                 max_tokens: int = 2048):
        self.url = url.rstrip("/")
        self.token = token
        self.model = model
        self.role = role
        self.timeout = timeout
        self.temperature = temperature
        self.top_p = top_p
        self.fmt = fmt if fmt in ("hermes", "json_schema") else "hermes"
        self.tool_names = tool_names or []
        self.max_tokens = max_tokens

    @property
    def label(self) -> str:
        return f"local:{self.model or 'default'}"

    def _payload(self, system: str, user: str) -> dict:
        p = {
            "messages": [{"role": "system", "content": system +
                          (HERMES_ADDENDUM if self.fmt == "hermes" else "")},
                         {"role": "user", "content": user}],
            "temperature": self.temperature, "top_p": self.top_p,
            "max_tokens": self.max_tokens, "stream": False,
        }
        if self.model:
            p["model"] = self.model
        if self.fmt == "hermes":
            p["tools"] = role_tools(self.role, self.tool_names)
        else:
            p["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "decision", "schema": _DECISION_SCHEMA}}
        return p

    def _post(self, payload: dict) -> dict:
        req = urllib.request.Request(
            self.url + "/v1/chat/completions", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {self.token}"} if self.token else {})},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            e.close()
            if e.code in (502, 503, 504):
                raise LLMUnavailableError(f"local LLM server busy/unavailable "
                                          f"(HTTP {e.code}) at {self.url}: {body}")
            if e.code == 401:
                raise LLMError(f"local LLM server rejected the token (HTTP 401) at "
                               f"{self.url}; check llm_token")
            if "context" in body.lower() and ("exceed" in body.lower()
                                              or "too long" in body.lower()):
                raise LLMError(f"prompt exceeds the local model's context window: {body}. "
                               f"Lower tool_output_chars or start llama-server with a "
                               f"larger -c")
            raise LLMError(f"local LLM server error HTTP {e.code} at {self.url}: {body}")
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            raise LLMUnavailableError(f"local LLM server unreachable at {self.url}: {e}")
        except json.JSONDecodeError as e:
            raise LLMError(f"local LLM server returned non-JSON: {e}")

    def _call(self, system: str, user: str) -> tuple[dict, LLMResult]:
        resp = self._post(self._payload(system, user))
        try:
            msg = resp["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"unexpected local LLM response shape: {str(resp)[:300]}")
        usage = resp.get("usage") or {}
        res = LLMResult(text=msg.get("content") or json.dumps(msg.get("tool_calls") or []),
                        input_tokens=int(usage.get("prompt_tokens", 0) or 0),
                        output_tokens=int(usage.get("completion_tokens", 0) or 0),
                        backend=self.label)
        return msg, res

    def complete(self, system: str, user: str) -> LLMResult:
        return self._call(system, user)[1]

    def decide(self, system: str, user: str) -> tuple[dict, LLMResult]:
        msg, res = self._call(system, user)
        return decision_from_reply(msg, self.role), res

    def health(self) -> dict:
        req = urllib.request.Request(self.url + "/health", headers=(
            {"Authorization": f"Bearer {self.token}"} if self.token else {}))
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read().decode("utf-8", "replace")
            try:
                return {"ok": True, **json.loads(body)}
            except json.JSONDecodeError:
                return {"ok": True, "status": body[:100]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
