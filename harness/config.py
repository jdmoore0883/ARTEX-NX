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
}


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
    }
    for env, key in env_map.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg
