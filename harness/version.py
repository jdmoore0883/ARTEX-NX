"""Single source of truth for the ARTEX-NX version.

Reads the top-level VERSION file. Everything that needs to show a version
(WebUI, CLI, tool agent /health) imports get_version() from here, so bumping the
VERSION file is the only edit needed for a release.
"""

from __future__ import annotations

import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_VERSION_FILE = os.path.join(os.path.dirname(_HERE), "VERSION")

__all__ = ["VERSION", "get_version"]


def get_version() -> str:
    try:
        with open(_VERSION_FILE) as f:
            return f.read().strip() or "0.0.0"
    except OSError:
        return "0.0.0"


VERSION = get_version()
