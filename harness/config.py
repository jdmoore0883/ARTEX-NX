"""Config loading for ARTEX-NX. JSON file + environment overrides, stdlib only.

The tool-execution agent is addressed by `agent_url` / `agent_token`. The older
`kali_url` / `kali_token` keys (and ARTEXNX_KALI_* env vars) are still accepted as
fallbacks so existing deployments keep working.
"""

from __future__ import annotations

import json
import os

DEFAULTS = {
    "db_path": "data/artexnx.db",
    "agent_url": "http://127.0.0.1:8799",
    "agent_token": "",
    "model": "",
    "max_planner_rounds": 12,
    "max_worker_turns": 10,
    "untrusted_boundary": True,
    # ----- reasoner (see harness/agents/routing.py) -----
    "reasoner": "claude",              # claude | local
    "reasoner_planner": "",            # per-role override; "" = use `reasoner`
    "reasoner_worker": "",
    "reasoner_retester": "",
    "llm_url": "http://127.0.0.1:8798",  # local llama-server (OpenAI-compatible)
    "llm_token": "",
    "llm_model": "",
    "llm_timeout": 1200,
    "llm_temperature": 0.1,
    "llm_top_p": 0.95,
    "llm_format": "json_schema",       # json_schema | hermes
    # Max chars of a tool's stdout shown to the model per turn (full output is
    # always kept in traces/scans). Lower it for small-context local models.
    "tool_output_chars": 16000,
}

# Reasoner keys the Engine passes to agents/routing.py (also overridable at
# runtime from WebUI Settings, see uisettings.REASONER_KEYS).
LLM_KEYS = ("reasoner", "reasoner_planner", "reasoner_worker", "reasoner_retester",
            "llm_url", "llm_token", "llm_model", "llm_timeout", "llm_temperature",
            "llm_top_p", "llm_format", "model")


def load_config(path: str | None = None) -> dict:
    cfg = dict(DEFAULTS)
    path = path or os.environ.get("ARTEXNX_CONFIG", "config.json")
    if path and os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
        # legacy key fallback
        if "agent_url" not in data and "kali_url" in data:
            data["agent_url"] = data["kali_url"]
        if "agent_token" not in data and "kali_token" in data:
            data["agent_token"] = data["kali_token"]
        cfg.update({k: v for k, v in data.items() if k in DEFAULTS})

    # env overrides (new names win; legacy names accepted)
    env_map = {
        "ARTEXNX_DB": "db_path",
        "ARTEXNX_AGENT_URL": "agent_url",
        "ARTEXNX_AGENT_TOKEN": "agent_token",
        "ARTEXNX_KALI_URL": "agent_url",      # legacy
        "ARTEXNX_KALI_TOKEN": "agent_token",  # legacy
        "ARTEXNX_MODEL": "model",
        "ARTEXNX_REASONER": "reasoner",
        "ARTEXNX_LLM_URL": "llm_url",
        "ARTEXNX_LLM_TOKEN": "llm_token",
        "ARTEXNX_LLM_MODEL": "llm_model",
        "ARTEXNX_TOOL_OUTPUT_CHARS": "tool_output_chars",
    }
    for env, key in env_map.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    # numeric keys may arrive as strings (env, hand-edited JSON)
    for key, typ in (("llm_timeout", int), ("tool_output_chars", int),
                     ("llm_temperature", float), ("llm_top_p", float)):
        try:
            cfg[key] = typ(cfg[key])
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    return cfg
