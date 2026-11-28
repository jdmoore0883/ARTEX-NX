#!/usr/bin/env bash
# DEPRECATED — the installers are unified in the repo-root ./install.sh.
# This forwarder remains only so old commands keep working; you can delete it.
echo "note: tool-agent/install.sh is deprecated — use:  sudo ./install.sh --agent" >&2
exec bash "$(cd "$(dirname "$0")/.." && pwd)/install.sh" --agent "$@"
