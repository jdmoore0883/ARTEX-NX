"""
Local reasoner: an OpenAI-compatible chat server (llama.cpp `llama-server`) on
this host or another one, addressed by `llm_url` / `llm_token` exactly like the
tool agent. Stdlib only (urllib).

The boundary is unchanged: the model only PROPOSES. Its reply is translated into
the same decision JSON ClaudeDriver returns ({"thought", "actions": [...]}) and
the orchestrator validates and executes it.

Formats (`llm_format`):
  json_schema  (default) constrain the reply to the decision JSON with a per-role
               schema built from role_tools() (response_format). Needed for
               models whose chat template ignores `tools` (Bimo-7B's does).
  hermes       declare the role's actions as functions (OpenAI `tools`) and read
               `tool_calls`, `<tool_call>{...}</tool_call>` blocks, or bare
               `{"name", "arguments"}` JSON in the text.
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

def _open_objects(schema):
    """Mark free-form objects (no `properties`) as open. llama.cpp's grammar
    builder treats a missing `additionalProperties` as false, so a bare
    {"type": "object"} would only ever match `{}` (e.g. run_tool's `args`)."""
    if isinstance(schema, dict):
        schema = {k: _open_objects(v) for k, v in schema.items()}
        if schema.get("type") == "object" and "properties" not in schema:
            schema.setdefault("additionalProperties", True)
    elif isinstance(schema, list):
        schema = [_open_objects(v) for v in schema]
    return schema


# Length caps for the json_schema grammar. A small local model can get stuck
# repeating text inside one string until it hits max_tokens, which cuts the JSON
# off mid-way (seen live: a planner reply ran 2048 tokens / 12 min). llama.cpp
# honours maxLength/maxItems, so the grammar forces each string and list to close
# and a whole decision stays well under max_tokens. Free-form tool `args` stay open.
_MAX_LEN = {"thought": 400, "summary": 200, "title": 200, "detail": 800,
            "description": 800, "evidence": 1500, "rationale": 600, "reason": 300,
            "note": 400, "value": 256, "asset_ids": 64}
_MAX_LEN_DEFAULT = 300
_MAX_ITEMS = {"actions": 4, "asset_ids": 20, "assets": 30}


def _cap_lengths(schema, name: str = ""):
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if out.get("type") == "string" and "enum" not in out and "const" not in out:
        out.setdefault("maxLength", _MAX_LEN.get(name, _MAX_LEN_DEFAULT))
    if out.get("type") == "array":
        if name in _MAX_ITEMS:
            out.setdefault("maxItems", _MAX_ITEMS[name])
        if "items" in out:
            out["items"] = _cap_lengths(out["items"], name)
    if "properties" in out:
        out["properties"] = {k: _cap_lengths(v, k) for k, v in out["properties"].items()}
    if "anyOf" in out:
        out["anyOf"] = [_cap_lengths(v, name) for v in out["anyOf"]]
    return out


def decision_schema(role: str, tool_names: list[str] | None = None) -> dict:
    """JSON schema of one decision for `role`: each action is one anyOf branch
    with `type` fixed to the action name and that action's real fields. Every
    property must be listed: llama.cpp drops undeclared keys from the grammar."""
    branches = []
    for t in role_tools(role, tool_names):
        fn = t["function"]
        params = fn["parameters"]
        branches.append(_open_objects({
            "type": "object",
            "properties": {"type": {"const": fn["name"]}, **params["properties"]},
            "required": ["type", *params.get("required", [])]}))
    return _cap_lengths({"type": "object",
                         "properties": {"thought": _STR,
                                        "actions": {"type": "array", "minItems": 1,
                                                    "items": {"anyOf": branches}}},
                         "required": ["thought", "actions"]})

REASK = """

## Your previous reply could not be used
Error: {error}
Reply again with ONE complete, valid JSON decision. Keep strings short and do
not repeat text."""

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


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


def _bare_calls(content: str) -> list[dict]:
    """Bare function-call JSON with no tags: `{"name", "arguments"}` or a list of
    them (what a model emits natively when its template ignores `tools`).
    Returns [] when the text is anything else."""
    text = content.strip()
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        try:
            obj = _extract_json(text)
        except LLMError:
            return []
    items = obj if isinstance(obj, list) else [obj]
    if not items or not all(isinstance(i, dict) and "name" in i and "actions" not in i
                            for i in items):
        return []
    return [_call_to_action(str(i["name"]), i.get("arguments", i.get("parameters", {})))
            for i in items]


def decision_from_reply(message: dict, role: str) -> dict:
    """Translate one OpenAI-style assistant message into the decision JSON.

    Order: structured `tool_calls` -> `<tool_call>` blocks in the text -> bare
    `{"name", "arguments"}` JSON -> a plain decision JSON object in the text.
    Unknown action names raise LLMError."""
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
    bare = False
    if not actions:
        actions = _bare_calls(content)
        bare = bool(actions)
    if actions:
        thought = "" if bare else _TOOL_CALL_RE.sub("", content).strip()[:500]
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
                 fmt: str = "json_schema", tool_names: list[str] | None = None,
                 max_tokens: int = 2048):
        self.url = url.rstrip("/")
        self.token = token
        self.model = model
        self.role = role
        self.timeout = timeout
        self.temperature = temperature
        self.top_p = top_p
        self.fmt = fmt if fmt in ("hermes", "json_schema") else "json_schema"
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
                "name": "decision",
                "schema": decision_schema(self.role, self.tool_names)}}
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

    def _call(self, system: str, user: str) -> tuple[dict, LLMResult, str]:
        resp = self._post(self._payload(system, user))
        try:
            choice = resp["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"unexpected local LLM response shape: {str(resp)[:300]}")
        usage = resp.get("usage") or {}
        res = LLMResult(text=msg.get("content") or json.dumps(msg.get("tool_calls") or []),
                        input_tokens=int(usage.get("prompt_tokens", 0) or 0),
                        output_tokens=int(usage.get("completion_tokens", 0) or 0),
                        backend=self.label)
        return msg, res, str(choice.get("finish_reason") or "")

    def complete(self, system: str, user: str) -> LLMResult:
        return self._call(system, user)[1]

    def _decision(self, msg: dict, finish: str) -> dict:
        try:
            return decision_from_reply(msg, self.role)
        except LLMError as e:
            if finish == "length":
                raise LLMError(f"model reply was cut off at max_tokens={self.max_tokens} "
                               f"(often a repetition loop): {e}")
            raise

    def decide(self, system: str, user: str) -> tuple[dict, LLMResult]:
        """One decision. A reply that can't be used (malformed, cut off, unknown
        action) is re-asked ONCE with the error appended; both calls' tokens are
        counted. Server errors (unavailable, HTTP) are not retried here."""
        msg, res, finish = self._call(system, user)
        try:
            return self._decision(msg, finish), res
        except LLMError as e:
            first = e
        msg, res2, finish = self._call(system, user + REASK.format(error=str(first)[:300]))
        res2.input_tokens += res.input_tokens
        res2.output_tokens += res.output_tokens
        try:
            return self._decision(msg, finish), res2
        except LLMError as e:
            raise LLMError(f"{e} (after one re-ask; first error: {first})")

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
