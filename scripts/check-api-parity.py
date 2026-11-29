#!/usr/bin/env python3
"""
Check that the REST API (/api/v1) covers every WebUI route.

Each API operation in webui/api.py declares the WebUI endpoints it covers
(`@op(..., ui=[...])`). This walks the Flask URL map and fails (exit 1) if any
WebUI endpoint is not covered, or if an API operation names a WebUI endpoint
that no longer exists. Run it after adding or renaming a WebUI route.

  python3 scripts/check-api-parity.py          # summary
  python3 scripts/check-api-parity.py -v       # full mapping
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "webui"))

# Import the app against a throwaway DB/settings so this never touches real data.
_tmp = tempfile.mkdtemp(prefix="artexnx-parity-")
os.environ["ARTEXNX_DB"] = os.path.join(_tmp, "artexnx.db")
os.environ.setdefault("ARTEXNX_UI_SETTINGS", os.path.join(_tmp, "webui_settings.json"))

import app as webapp  # noqa: E402
import api  # noqa: E402

# Not WebUI features: Flask's static route and the API's own endpoints.
IGNORE = {"static", "api_docs", "api_openapi"}


def main() -> int:
    verbose = "-v" in sys.argv[1:]
    ui_endpoints = sorted({r.endpoint for r in webapp.app.url_map.iter_rules()
                           if not r.endpoint.startswith("api_v1.")
                           and r.endpoint not in IGNORE})
    missing = [e for e in ui_endpoints if e not in api.UI_PARITY]
    stale = sorted(set(api.UI_PARITY) - set(ui_endpoints))
    n_ops = sum(len(v) for v in api._PATHS.values())

    if verbose:
        for e in ui_endpoints:
            print(f"  {e:34} -> {', '.join(api.UI_PARITY.get(e, ['(MISSING)']))}")
        print()
    print(f"WebUI endpoints: {len(ui_endpoints)}   API operations: {n_ops}   "
          f"covered: {len(ui_endpoints) - len(missing)}/{len(ui_endpoints)}")
    if missing:
        print("NOT covered by the API:\n  " + "\n  ".join(missing))
    if stale:
        print("API declares unknown WebUI endpoints (renamed/removed?):\n  "
              + "\n  ".join(stale))
    if missing or stale:
        return 1
    print("OK: 100% WebUI/API feature parity.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
