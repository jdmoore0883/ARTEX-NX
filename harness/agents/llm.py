"""
The "no-API" reasoning driver.

ARTEX calls an LLM over an Anthropic/OpenAI-compatible HTTP API. ARTEX-NX does
NOT. Instead it drives the locally-installed `claude` CLI (Claude Code) in
headless/print mode, which uses the operator's existing Claude subscription
session rather than a metered API key. The harness stays in control of the
ReAct loop; the model only ever returns a JSON decision describing the next
action(s), which the harness then executes.

If you prefer a fully local model, set ARTEXNX_LLM_CMD to any command that reads
a prompt on stdin and writes the model's text to stdout (e.g. `ollama run llama3`);
the JSON protocol is identical.

No network client, no API key, lives here.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass


class LLMError(RuntimeError):
    pass


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


def _extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model response. Tolerates fenced code
    blocks and leading prose."""
    text = text.strip()
    # fenced ```json ... ```
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        candidate = fence.group(1)
    else:
        start = text.find("{")
        if start == -1:
            raise LLMError(f"no JSON object in model output: {text[:300]!r}")
        # balance braces
        depth = 0
        end = None
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end is None:
            raise LLMError("unbalanced JSON in model output")
        candidate = text[start:end]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON from model: {e}: {candidate[:300]!r}")


class ClaudeDriver:
    """Drives `claude -p` (headless). Each call is a fresh, stateless invocation;
    the harness passes the full context every turn, which keeps the audit trail
    explicit and avoids hidden session state."""

    def __init__(self, model: str | None = None, extra_args: list[str] | None = None,
                 timeout: int = 1200):
        # ARTEXNX_LLM_CMD overrides everything (local model path).
        self.custom_cmd = os.environ.get("ARTEXNX_LLM_CMD", "").strip()
        self.claude_bin = os.environ.get("ARTEXNX_CLAUDE_BIN", "claude")
        self.model = model or os.environ.get("ARTEXNX_MODEL", "")
        self.extra_args = extra_args or []
        self.timeout = timeout

    def _argv(self) -> list[str]:
        if self.custom_cmd:
            return shlex.split(self.custom_cmd)
        argv = [self.claude_bin, "-p", "--output-format", "json"]
        if self.model:
            argv += ["--model", self.model]
        argv += self.extra_args
        return argv

    def complete(self, system: str, user: str) -> LLMResult:
        prompt = f"{system}\n\n=== INPUT ===\n{user}\n"
        argv = self._argv()
        try:
            proc = subprocess.run(
                argv, input=prompt, capture_output=True, text=True,
                timeout=self.timeout, check=False)   # non-zero exit handled below
        except FileNotFoundError:
            raise LLMError(
                f"could not find reasoning command {argv[0]!r}. Install the Claude "
                f"Code CLI (`npm i -g @anthropic-ai/claude-code`) and run `claude` "
                f"once to sign in, or set ARTEXNX_LLM_CMD to a local model command.")
        except subprocess.TimeoutExpired:
            raise LLMError(f"reasoning command timed out after {self.timeout}s")

        if proc.returncode != 0:
            raise LLMError(f"reasoning command failed ({proc.returncode}): "
                           f"{proc.stderr[:500]}")

        out = proc.stdout.strip()
        # claude --output-format json wraps the reply; a custom command returns raw text.
        if not self.custom_cmd:
            try:
                env = json.loads(out)
                text = env.get("result", "") if isinstance(env, dict) else out
                usage = env.get("usage", {}) if isinstance(env, dict) else {}
                return LLMResult(
                    text=text,
                    input_tokens=int(usage.get("input_tokens", 0) or 0),
                    output_tokens=int(usage.get("output_tokens", 0) or 0),
                    cost_usd=float(env.get("total_cost_usd", 0) or 0)
                    if isinstance(env, dict) else 0.0,
                )
            except json.JSONDecodeError:
                return LLMResult(text=out)
        return LLMResult(text=out)

    def decide(self, system: str, user: str) -> tuple[dict, LLMResult]:
        """Return the parsed JSON decision plus accounting."""
        res = self.complete(system, user)
        return _extract_json(res.text), res
