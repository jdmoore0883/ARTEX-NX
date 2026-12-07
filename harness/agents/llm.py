"""
The "no-API" reasoning driver.

ARTEX calls an LLM over an Anthropic/OpenAI-compatible HTTP API. ARTEX-NX does
NOT. Instead it drives the locally-installed `claude` CLI (Claude Code) in
headless/print mode, which uses the operator's existing Claude subscription
session rather than a metered API key. The harness stays in control of the
ReAct loop; the model only ever returns a JSON decision describing the next
action(s), which the harness then executes.

Alternatives: `reasoner = "local"` uses agents/local_llm.py (an
OpenAI-compatible llama.cpp server addressed by llm_url/llm_token, like the tool
agent); ARTEXNX_LLM_CMD runs any command that reads a prompt on stdin and writes
the model's text to stdout. The JSON protocol is identical for all of them.

No network client, no API key, lives in THIS module (see local_llm.py).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass


class LLMError(RuntimeError):
    pass


class LLMRateLimitError(LLMError):
    """The reasoning provider signalled a usage/rate limit (e.g. the Claude
    subscription quota), as opposed to a logic/parse error. Callers can pause and
    resume the task rather than marking it failed. Subclass of LLMError so existing
    `except LLMError` handlers still catch it."""


class LLMUnavailableError(LLMRateLimitError):
    """The reasoning backend could not be reached or is busy (e.g. the local
    llama-server is down). Handled like a rate limit: the task PAUSES
    ('interrupted', resumable) instead of failing, unless the operator chose
    Claude fallback (Settings -> llm_unavailable_action)."""


# Substrings that mark a provider-side usage/rate limit rather than a real error.
# Matched case-insensitively against the envelope subtype+result, stderr, stdout.
_RATE_LIMIT_MARKERS = (
    "usage limit", "rate limit", "rate_limit", "ratelimit",
    "too many requests", " 429", "429 ", "overloaded", "capacity",
    "quota", "usage_limit", "resets at",
)


def _looks_rate_limited(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _RATE_LIMIT_MARKERS)


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    backend: str = ""          # which reasoner served the call (recorded per call)


def _extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model response. Tolerates fenced code
    blocks and leading/trailing prose. String-aware: braces inside JSON strings
    (e.g. a path like /api/{id}) do not confuse it."""
    text = text.strip()
    # a fenced ```json ... ``` block, then the whole text, then the first "{"
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    for candidate in ([fence.group(1)] if fence else []) + [text]:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    if start == -1:
        raise LLMError(f"no JSON object in model output: {text[:300]!r}")
    # only the FIRST object: never fall back to an inner one, which would hide a
    # reply that was cut off mid-way
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid or incomplete JSON from model: {e}: "
                       f"{text[:200]!r} ... {text[-100:]!r}")
    if not isinstance(obj, dict):
        raise LLMError(f"no JSON object in model output: {text[:300]!r}")
    return obj


class ClaudeDriver:
    """Drives `claude -p` (headless). Each call is a fresh, stateless invocation;
    the harness passes the full context every turn, which keeps the audit trail
    explicit and avoids hidden session state."""

    @property
    def backend(self) -> str:
        return "cmd" if self.custom_cmd else "claude"

    @property
    def label(self) -> str:
        return "cmd" if self.custom_cmd else f"claude:{self.model or 'default'}"

    def __init__(self, model: str | None = None, extra_args: list[str] | None = None,
                 timeout: int = 1200):
        # ARTEXNX_LLM_CMD overrides everything (local model path).
        self.custom_cmd = os.environ.get("ARTEXNX_LLM_CMD", "").strip()
        self.claude_bin = os.environ.get("ARTEXNX_CLAUDE_BIN", "claude")
        self.model = model or os.environ.get("ARTEXNX_MODEL", "")
        self.extra_args = extra_args or []
        self.timeout = timeout
        # On a transient usage/rate limit, retry with exponential backoff instead
        # of failing the turn. Set ARTEXNX_LLM_RETRIES=0 to disable.
        self.max_retries = max(0, int(os.environ.get("ARTEXNX_LLM_RETRIES", "3")))
        self.retry_base = max(0.0, float(os.environ.get("ARTEXNX_LLM_BACKOFF", "5")))
        self.retry_cap = max(self.retry_base,
                             float(os.environ.get("ARTEXNX_LLM_BACKOFF_CAP", "120")))
        # Minimum seconds between the START of consecutive calls — staggers
        # back-to-back worker/planner turns so we don't hammer the subscription.
        self.min_interval = max(0.0, float(os.environ.get("ARTEXNX_LLM_MIN_INTERVAL", "0")))
        self._last_call = 0.0

    def _argv(self) -> list[str]:
        if self.custom_cmd:
            return shlex.split(self.custom_cmd)
        argv = [self.claude_bin, "-p", "--output-format", "json"]
        if self.model:
            argv += ["--model", self.model]
        argv += self.extra_args
        return argv

    def _throttle(self) -> None:
        """Stagger the START of consecutive calls by at least min_interval."""
        if self.min_interval <= 0:
            return
        wait = self._last_call + self.min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()

    def complete(self, system: str, user: str) -> LLMResult:
        """Run one reasoning turn, retrying transient rate limits with backoff.

        A persistent usage/rate limit (retries exhausted) surfaces as
        LLMRateLimitError so the orchestrator can pause rather than fail the task.
        """
        attempt = 0
        while True:
            self._throttle()
            try:
                return self._run_once(system, user)
            except LLMRateLimitError:
                if attempt >= self.max_retries:
                    raise
                delay = min(self.retry_cap, self.retry_base * (2 ** attempt))
                attempt += 1
                time.sleep(delay)

    def _run_once(self, system: str, user: str) -> LLMResult:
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

        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()

        # `claude -p --output-format json` wraps the reply in an envelope and reports
        # errors THERE (on stdout, with is_error/subtype/result) — often with an
        # empty stderr, and sometimes even with a zero exit code. Parse it so we can
        # see the real reason instead of logging a blank message.
        env = None
        if not self.custom_cmd and out:
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict):
                    env = parsed
            except json.JSONDecodeError:
                env = None

        env_error = bool(env.get("is_error")) if env else False
        env_subtype = str(env.get("subtype", "")) if env else ""
        env_result = str(env.get("result", "")) if env else ""

        if proc.returncode != 0 or env_error:
            # Best detail available: envelope result/subtype, else stderr, else stdout.
            detail = env_result or env_subtype or err or out or "(no output)"
            combined = " ".join(x for x in (env_subtype, env_result, err, out) if x)
            if _looks_rate_limited(combined):
                raise LLMRateLimitError(
                    f"reasoning provider usage/rate limit (rc={proc.returncode}): "
                    f"{detail[:500]}")
            raise LLMError(
                f"reasoning command failed (rc={proc.returncode}"
                f"{', is_error' if env_error else ''}): {detail[:500]}")

        # Success. claude wraps the reply; a custom command returns raw text.
        if not self.custom_cmd and env is not None:
            usage = env.get("usage", {}) or {}
            return LLMResult(
                text=str(env.get("result", "")),
                input_tokens=int(usage.get("input_tokens", 0) or 0),
                output_tokens=int(usage.get("output_tokens", 0) or 0),
                cost_usd=float(env.get("total_cost_usd", 0) or 0),
            )
        return LLMResult(text=out)

    def decide(self, system: str, user: str) -> tuple[dict, LLMResult]:
        """Return the parsed JSON decision plus accounting."""
        res = self.complete(system, user)
        res.backend = self.label
        return _extract_json(res.text), res
