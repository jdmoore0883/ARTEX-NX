"""
Pick the reasoning driver for each role (planner / worker / retester).

  reasoner_<role> or reasoner -> "claude" (default) | "local"
  ARTEXNX_LLM_CMD replaces the Claude CLI inside the "claude" backend (tests,
  stubs, other CLIs); it does not affect "local".

A local driver is wrapped in FallbackDriver, which reads the operator's
`llm_unavailable_action` setting AT CALL TIME (so a WebUI change applies to a
running task): "pause" (default) re-raises LLMUnavailableError so the task pauses;
"fallback_claude" retries that one call on Claude and logs it loudly, because the
prompt (with target data) then goes to Anthropic. Never silent.
"""

from __future__ import annotations

from collections.abc import Callable

import logkit

from agents.llm import ClaudeDriver, LLMUnavailableError
from agents.local_llm import LocalLLMDriver

log = logkit.get_logger()

ROLES = ("planner", "worker", "retester")
REASONERS = ("claude", "local")
UNAVAILABLE_ACTIONS = ("pause", "fallback_claude")


def reasoner_for(role: str, cfg: dict) -> str:
    r = str(cfg.get(f"reasoner_{role}") or cfg.get("reasoner") or "claude").lower()
    return r if r in REASONERS else "claude"


class FallbackDriver:
    def __init__(self, primary: LocalLLMDriver, claude_factory: Callable[[], ClaudeDriver],
                 action_getter: Callable[[], str]):
        self.primary = primary
        self._claude_factory = claude_factory
        self._claude = None
        self._action = action_getter

    @property
    def label(self) -> str:
        return self.primary.label

    def decide(self, system: str, user: str):
        try:
            return self.primary.decide(system, user)
        except LLMUnavailableError as e:
            if self._action() != "fallback_claude":
                raise
            log.warning("local LLM unavailable, falling back to Claude — %s", logkit.kv(
                role=self.primary.role, error=str(e),
                hint="this call's prompt (incl. target data) was sent to Claude; set "
                     "Settings -> 'When the local model is unavailable' to pause to "
                     "keep data local"))
            if self._claude is None:
                self._claude = self._claude_factory()
            decision, res = self._claude.decide(system, user)
            res.backend = f"{res.backend} (fallback)"
            return decision, res


def make_driver(role: str, cfg: dict, tool_names: list[str] | None = None,
                action_getter: Callable[[], str] | None = None):
    """Build the driver for one role from the merged config dict."""
    claude = lambda: ClaudeDriver(model=cfg.get("model") or None)
    if reasoner_for(role, cfg) != "local":
        return claude()
    local = LocalLLMDriver(
        url=str(cfg.get("llm_url") or "http://127.0.0.1:8798"),
        token=str(cfg.get("llm_token") or ""),
        model=str(cfg.get("llm_model") or ""),
        role=role,
        timeout=int(cfg.get("llm_timeout") or 1200),
        temperature=float(cfg.get("llm_temperature", 0.1)),
        top_p=float(cfg.get("llm_top_p", 0.95)),
        fmt=str(cfg.get("llm_format") or "json_schema"),
        tool_names=tool_names)
    return FallbackDriver(local, claude, action_getter or (lambda: "pause"))
