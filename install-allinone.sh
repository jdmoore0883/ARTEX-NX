#!/usr/bin/env bash
# DEPRECATED — the installers are unified in ./install.sh.
# This forwarder remains only so old commands keep working; you can delete it.
echo "note: install-allinone.sh is deprecated — use:  sudo ./install.sh --all" >&2
exec bash "$(cd "$(dirname "$0")" && pwd)/install.sh" --all "$@"
