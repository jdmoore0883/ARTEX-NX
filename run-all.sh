#!/usr/bin/env bash
#
# Foreground all-in-one launcher (no systemd) — handy for a quick run in tmux.
# Starts the tool agent (loopback) and the WebUI in this terminal; Ctrl-C stops both.
#
#   ./run-all.sh
#
set -euo pipefail
cd "$(dirname "$0")"

CONFIG="${ARTEXNX_CONFIG:-config.json}"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || { echo "ARTEX-NX needs Python 3.11+ (found $(python3 -V 2>&1))"; exit 1; }
[[ -f "$CONFIG" ]] || { echo "No $CONFIG — copy config.example.json and edit it, or run ./install.sh"; exit 1; }

# pull values out of config.json with python (stdlib)
read -r AGENT_PORT TOKEN < <(python3 - "$CONFIG" <<'PY'
import json,sys,urllib.parse
c=json.load(open(sys.argv[1]))
port=urllib.parse.urlparse(c.get("agent_url", c.get("kali_url","http://127.0.0.1:8799"))).port or 8799
print(port, c.get("agent_token", c.get("kali_token","")))
PY
)

export ARTEXNX_AGENT_TOKEN="$TOKEN" ARTEXNX_AGENT_BIND=127.0.0.1 ARTEXNX_AGENT_PORT="$AGENT_PORT"
export ARTEXNX_CONFIG="$CONFIG"
export ARTEXNX_WEB_BIND="${ARTEXNX_WEB_BIND:-127.0.0.1}" ARTEXNX_WEB_PORT="${ARTEXNX_WEB_PORT:-8787}"

python3 scripts/init_db.py

echo "==> starting tool agent on 127.0.0.1:${AGENT_PORT}"
python3 tool-agent/agent_server.py &
AGENT_PID=$!
trap 'echo; echo "stopping"; kill $AGENT_PID 2>/dev/null; exit 0' INT TERM

sleep 1
echo "==> starting WebUI on http://${ARTEXNX_WEB_BIND}:${ARTEXNX_WEB_PORT}"
python3 webui/app.py
kill $AGENT_PID 2>/dev/null || true
