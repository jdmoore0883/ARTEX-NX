#!/usr/bin/env bash
#
# ARTEX-NX unified installer.
#
# One script, three roles. Pick one with a flag, or run it with no flags to be
# asked interactively:
#
#   sudo ./install.sh --all      # all-in-one: agent + web/logic on THIS host
#   sudo ./install.sh --agent    # tool-execution agent only (a scanner/tools host)
#   sudo ./install.sh --web      # web + logic services only (connect to a remote agent)
#   sudo ./install.sh            # interactive menu
#
# Common options:
#   --yes                 non-interactive; accept defaults, don't prompt
#   --dry-run             print the plan and exit without changing anything
#   --tools / --no-tools  (agent/all) install the scanner toolchain, or skip it
#   --prefix DIR          install location (default /opt/artexnx; agent: /opt/artexnx-agent)
#   --bind ADDR           WebUI bind address (default 127.0.0.1; off-loopback needs a password)
#   --port N              WebUI port (default 8787)
#   --agent-port N        agent port (default 8799)
#   --user NAME           WebUI username (default operator)
#   --password PASS       WebUI password (generated if binding off-loopback and unset)
#   --agent-url URL       (web mode) URL of the remote tool agent, e.g. http://10.0.0.5:8799
#   --agent-token TOKEN   (web mode) bearer token printed by the agent install
#   -h, --help            this help
#
# Everything is also configurable via the ARTEXNX_* environment variables the
# services already understand (ARTEXNX_WEB_BIND, ARTEXNX_WEB_PASSWORD, …).
#
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
ARTEXNX_VERSION="$(cat "${SRC}/VERSION" 2>/dev/null || echo "unknown")"

# ---- defaults (env-overridable, matching the previous installers) -----------
PREFIX="${ARTEXNX_PREFIX:-}"                       # resolved per-mode below
AGENT_PREFIX="${ARTEXNX_AGENT_PREFIX:-/opt/artexnx-agent}"
ALLINONE_PREFIX="${ARTEXNX_ALLINONE_PREFIX:-/opt/artexnx}"
AGENT_ENV=/etc/artexnx-agent.env
AGENT_SVC=/etc/systemd/system/artexnx-agent.service
WEB_SVC=/etc/systemd/system/artexnx-web.service
AGENT_PORT="${ARTEXNX_AGENT_PORT:-8799}"
WEB_BIND="${ARTEXNX_WEB_BIND:-127.0.0.1}"
WEB_PORT="${ARTEXNX_WEB_PORT:-8787}"
WEB_USER="${ARTEXNX_WEB_USER:-operator}"
WEB_PASSWORD="${ARTEXNX_WEB_PASSWORD:-}"
AGENT_URL="${ARTEXNX_AGENT_URL:-}"                 # web mode: remote agent
AGENT_TOKEN="${ARTEXNX_AGENT_TOKEN:-}"             # web mode: remote agent
RUN_USER="${ARTEXNX_RUN_USER:-$(logname 2>/dev/null || echo "${SUDO_USER:-root}")}"

MODE=""
ASSUME_YES=0
DRYRUN=0
INSTALL_TOOLS=""          # "", "yes", "no"
GEN_PASS=""

say()  { echo "==> $*"; }
warn() { echo "!! $*" >&2; }
die()  { echo "error: $*" >&2; exit 1; }

usage() { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; }

# ---- argument parsing -------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --all|--allinone|--all-in-one) MODE="all" ;;
    --agent)                        MODE="agent" ;;
    --web|--services|--web-only)    MODE="web" ;;
    --yes|-y)                       ASSUME_YES=1 ;;
    --dry-run)                      DRYRUN=1 ;;
    --tools)                        INSTALL_TOOLS="yes" ;;
    --no-tools)                     INSTALL_TOOLS="no" ;;
    --prefix)        PREFIX="$2"; shift ;;
    --prefix=*)      PREFIX="${1#*=}" ;;
    --bind)          WEB_BIND="$2"; shift ;;
    --bind=*)        WEB_BIND="${1#*=}" ;;
    --port)          WEB_PORT="$2"; shift ;;
    --port=*)        WEB_PORT="${1#*=}" ;;
    --agent-port)    AGENT_PORT="$2"; shift ;;
    --agent-port=*)  AGENT_PORT="${1#*=}" ;;
    --user)          WEB_USER="$2"; shift ;;
    --user=*)        WEB_USER="${1#*=}" ;;
    --password)      WEB_PASSWORD="$2"; shift ;;
    --password=*)    WEB_PASSWORD="${1#*=}" ;;
    --agent-url)     AGENT_URL="$2"; shift ;;
    --agent-url=*)   AGENT_URL="${1#*=}" ;;
    --agent-token)   AGENT_TOKEN="$2"; shift ;;
    --agent-token=*) AGENT_TOKEN="${1#*=}" ;;
    -h|--help)       usage; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
  shift
done

# ---- interactive mode selection ---------------------------------------------
if [[ -z "${MODE}" ]]; then
  if [[ "${ASSUME_YES}" -eq 1 ]]; then
    MODE="all"
  else
    echo "ARTEX-NX ${ARTEXNX_VERSION} installer"
    echo "What would you like to install on this host?"
    echo "  1) All-in-one      — tool agent + web/logic services (single box; default)"
    echo "  2) Tool agent only — this is a scanner/tools host a remote harness reaches"
    echo "  3) Web + logic     — the harness + WebUI only; connects to a remote agent"
    printf 'Select [1-3] (1): ' >&2
    read -r _choice </dev/tty 2>/dev/null || _choice=""
    case "${_choice:-1}" in
      1|"") MODE="all" ;;
      2)    MODE="agent" ;;
      3)    MODE="web" ;;
      *)    die "invalid selection: ${_choice}" ;;
    esac
  fi
fi

# Resolve the install prefix for the chosen mode (unless -prefix overrode it).
if [[ -z "${PREFIX}" ]]; then
  [[ "${MODE}" == "agent" ]] && PREFIX="${AGENT_PREFIX}" || PREFIX="${ALLINONE_PREFIX}"
fi

# Web mode needs to know where the remote agent is. Prompt if interactive.
if [[ "${MODE}" == "web" ]]; then
  if [[ -z "${AGENT_URL}" && "${ASSUME_YES}" -eq 0 && "${DRYRUN}" -eq 0 ]]; then
    printf 'Remote tool-agent URL (e.g. http://10.0.0.5:%s): ' "${AGENT_PORT}" >&2
    read -r AGENT_URL </dev/tty 2>/dev/null || true
  fi
  if [[ -z "${AGENT_TOKEN}" && "${ASSUME_YES}" -eq 0 && "${DRYRUN}" -eq 0 ]]; then
    printf 'Remote tool-agent bearer token: ' >&2
    read -r AGENT_TOKEN </dev/tty 2>/dev/null || true
  fi
  [[ -n "${AGENT_URL}"   ]] || die "web mode needs --agent-url (or ARTEXNX_AGENT_URL)"
  [[ -n "${AGENT_TOKEN}" ]] || die "web mode needs --agent-token (or ARTEXNX_AGENT_TOKEN)"
fi

_loopback() { [[ "${WEB_BIND}" == "127.0.0.1" || "${WEB_BIND}" == "localhost" || "${WEB_BIND}" == "::1" ]]; }

# ---- plan / dry-run ---------------------------------------------------------
cat <<PLAN

ARTEX-NX ${ARTEXNX_VERSION} — install plan
  mode        : ${MODE}
  run user    : ${RUN_USER}
  prefix      : ${PREFIX}
$( [[ "${MODE}" != "agent" ]] && echo "  WebUI       : ${WEB_BIND}:${WEB_PORT}  (user ${WEB_USER})" )
$( [[ "${MODE}" == "all"   ]] && echo "  agent       : 127.0.0.1:${AGENT_PORT}  (local, loopback)" )
$( [[ "${MODE}" == "agent" ]] && echo "  agent bind  : 0.0.0.0:${AGENT_PORT}  (reachable by a remote harness)" )
$( [[ "${MODE}" == "web"   ]] && echo "  remote agent: ${AGENT_URL}" )
PLAN

if [[ "${DRYRUN}" -eq 1 ]]; then
  echo "(dry run — nothing was changed)"
  exit 0
fi

[[ $EUID -eq 0 ]] || die "run as root: sudo ./install.sh ${MODE:+--$MODE}"

# =============================================================================
#  shared building blocks
# =============================================================================
install_base_pkgs() {
  say "Installing base packages (apt)"
  apt-get update -y || true
  apt-get install -y python3 python3-pip git curl "$@" 2>/dev/null || true
}

ensure_flask() {
  python3 -c "import flask" 2>/dev/null && return 0
  say "Installing Flask (WebUI dependency)"
  pip3 install --break-system-packages flask || pip3 install flask || true
}

ensure_cli() {
  if [[ -n "${ARTEXNX_LLM_CMD:-}" ]]; then
    say "ARTEXNX_LLM_CMD is set — skipping Claude Code CLI install (custom model command)"
    CLAUDE_BIN=""; CLAUDE_DIR=""; return 0
  fi
  say "Installing the Claude Code CLI (reasoning backend, no API key)"
  # shellcheck source=scripts/ensure-claude.sh
  source "${SRC}/scripts/ensure-claude.sh"
  if CLAUDE_BIN="$(ensure_claude "${RUN_USER}")"; then
    CLAUDE_DIR="$(dirname "${CLAUDE_BIN}")"
    say "Claude Code CLI ready: ${CLAUDE_BIN}"
  else
    warn "Could not auto-install the Claude Code CLI (see messages above)."
    warn "The stack still installs; fix the CLI then: sudo systemctl restart artexnx-web"
    CLAUDE_BIN=""; CLAUDE_DIR=""
  fi
}

copy_project() {   # $1 = destination prefix (full harness+web+tools)
  local dest="$1"
  say "Installing ARTEX-NX to ${dest}"
  mkdir -p "${dest}"
  cp -r "${SRC}/harness" "${SRC}/webui" "${SRC}/scripts" "${SRC}/tool-agent" \
        "${SRC}/docs" "${SRC}/README.md" "${SRC}/CLAUDE.md" "${SRC}/CHANGELOG.md" \
        "${SRC}/VERSION" "${SRC}/config.example.json" "${SRC}/uninstall.sh" \
        "${dest}/" 2>/dev/null || true
  chmod +x "${dest}/uninstall.sh" 2>/dev/null || true
  mkdir -p "${dest}/data" "${dest}/reports" "${dest}/logs" "${dest}/uploads" "${dest}/playbooks"
  chown -R "${RUN_USER}":"${RUN_USER}" "${dest}"
}

make_agent_token() {   # sets TOKEN; reuses the one in AGENT_ENV if present
  if [[ -f "${AGENT_ENV}" ]] && grep -q ARTEXNX_AGENT_TOKEN "${AGENT_ENV}"; then
    TOKEN="$(grep ARTEXNX_AGENT_TOKEN "${AGENT_ENV}" | cut -d= -f2-)"
    say "Reusing existing agent token in ${AGENT_ENV}"
  else
    TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"
  fi
}

write_agent_env() {   # $1 = bind address
  local bind="$1"
  [[ -f "${AGENT_ENV}" ]] && grep -q ARTEXNX_AGENT_TOKEN "${AGENT_ENV}" && return 0
  cat > "${AGENT_ENV}" <<EOF
# ARTEX-NX tool-execution agent configuration
ARTEXNX_AGENT_TOKEN=${TOKEN}
ARTEXNX_AGENT_BIND=${bind}
ARTEXNX_AGENT_PORT=${AGENT_PORT}
# Set to 1 to enable the guarded (allowlisted) bash tool:
ARTEXNX_ALLOW_BASH=0
ARTEXNX_TOOL_TIMEOUT=900
ARTEXNX_WORDLIST=/usr/share/seclists/Discovery/Web-Content/common.txt
EOF
  chmod 600 "${AGENT_ENV}"
  say "Wrote ${AGENT_ENV}"
}

write_agent_service() {   # $1 = path to agent_server.py's directory
  local agent_dir="$1"
  cat > "${AGENT_SVC}" <<EOF
[Unit]
Description=ARTEX-NX tool-execution agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
EnvironmentFile=${AGENT_ENV}
ExecStart=/usr/bin/python3 ${agent_dir}/agent_server.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF
}

write_config() {   # $1 prefix  $2 agent_url  $3 agent_token
  cat > "${1}/config.json" <<EOF
{
  "db_path": "${1}/data/artexnx.db",
  "agent_url": "${2}",
  "agent_token": "${3}",
  "model": "",
  "max_planner_rounds": 12,
  "max_worker_turns": 10,
  "untrusted_boundary": true
}
EOF
  chown "${RUN_USER}":"${RUN_USER}" "${1}/config.json"
  chmod 600 "${1}/config.json"
}

init_db() {   # $1 prefix
  sudo -u "${RUN_USER}" ARTEXNX_CONFIG="${1}/config.json" \
    python3 "${1}/scripts/init_db.py"
}

setup_logrotate() {   # $1 prefix
  local prefix="$1" conf="${1}/logrotate.conf"
  sudo -u "${RUN_USER}" python3 - "$conf" "${RUN_USER}" "$prefix" <<'PYEOF'
import sys
sys.path.insert(0, sys.argv[3] + "/harness")
import logkit
logkit.write_logrotate_conf({"db_path": sys.argv[3] + "/data/artexnx.db"},
                            14, run_user=sys.argv[2], path=sys.argv[1])
print("wrote", sys.argv[1])
PYEOF
  command -v logrotate >/dev/null || { warn "logrotate not installed; skipping timer"; return 0; }
  cat > /etc/systemd/system/artexnx-logrotate.service <<EOF
[Unit]
Description=ARTEX-NX log rotation (runs the ARTEX-NX logrotate conf)

[Service]
Type=oneshot
User=${RUN_USER}
ExecStart=/usr/sbin/logrotate --state ${prefix}/logs/.logrotate.state ${conf}
EOF
  cat > /etc/systemd/system/artexnx-logrotate.timer <<EOF
[Unit]
Description=Daily ARTEX-NX log rotation

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
EOF
}

write_web_service() {   # $1 prefix
  local prefix="$1"
  if ! _loopback && [[ -z "${WEB_PASSWORD}" ]]; then
    WEB_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')"
    GEN_PASS=1
  fi
  cat > "${WEB_SVC}" <<EOF
[Unit]
Description=ARTEX-NX harness + WebUI
After=network-online.target${MODE:+ }$( [[ "${MODE}" == "all" ]] && echo "artexnx-agent.service" )
$( [[ "${MODE}" == "all" ]] && echo "Wants=artexnx-agent.service" )

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${prefix}
Environment=ARTEXNX_CONFIG=${prefix}/config.json
Environment=ARTEXNX_WEB_BIND=${WEB_BIND}
Environment=ARTEXNX_WEB_PORT=${WEB_PORT}
Environment=ARTEXNX_WEB_USER=${WEB_USER}
Environment=ARTEXNX_WEB_PASSWORD=${WEB_PASSWORD}
Environment=ARTEXNX_WEB_THEME=dark
Environment=ARTEXNX_RUN_USER=${RUN_USER}
$( [[ -n "${CLAUDE_BIN:-}" ]] && echo "Environment=ARTEXNX_CLAUDE_BIN=${CLAUDE_BIN}" )
Environment=PATH=${CLAUDE_DIR:+${CLAUDE_DIR}:}/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/python3 ${prefix}/webui/app.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  chmod 600 "${WEB_SVC}"   # holds the WebUI password
}

maybe_install_tools() {   # agent + all: offer the scanner toolchain
  local script="$1" want="${INSTALL_TOOLS}"
  if [[ -z "${want}" && "${ASSUME_YES}" -eq 0 ]]; then
    printf 'Install the scanner toolchain now (nmap, nuclei, …)? [y/N]: ' >&2
    read -r _a </dev/tty 2>/dev/null || _a=""
    [[ "${_a}" =~ ^[Yy] ]] && want="yes" || want="no"
  fi
  if [[ "${want}" == "yes" ]]; then
    say "Installing the scanner toolchain"
    bash "${script}" || warn "tool install reported errors; re-run ${script} later"
  else
    echo "   (skipped — install later with: sudo bash ${script})"
  fi
}

# =============================================================================
#  per-mode installs
# =============================================================================
install_agent() {
  install_base_pkgs
  say "Installing the tool-execution agent to ${PREFIX}"
  mkdir -p "${PREFIX}"
  install -m 0644 "${SRC}/tool-agent/agent_server.py" "${PREFIX}/agent_server.py"
  install -m 0644 "${SRC}/VERSION" "${PREFIX}/VERSION"
  make_agent_token
  write_agent_env "0.0.0.0"
  write_agent_service "${PREFIX}"
  systemctl daemon-reload
  systemctl enable --now artexnx-agent.service
  maybe_install_tools "${SRC}/tool-agent/install-tools.sh"
  cat <<EOF

============================================================
 ARTEX-NX ${ARTEXNX_VERSION} tool-execution agent is running.
   Service : systemctl status artexnx-agent
   Port    : ${AGENT_PORT}   (bind 0.0.0.0)
   Token   : ${TOKEN}

 On the harness/web host, install with:
   sudo ./install.sh --web --agent-url http://$(hostname -I 2>/dev/null | awk '{print $1}'):${AGENT_PORT} --agent-token ${TOKEN}

 Health check:
   curl -H 'Authorization: Bearer ${TOKEN}' http://<THIS_HOST_IP>:${AGENT_PORT}/health
============================================================
EOF
}

install_web() {   # harness + WebUI, pointing at a remote agent
  install_base_pkgs python3-flask
  ensure_flask
  ensure_cli
  copy_project "${PREFIX}"
  write_config "${PREFIX}" "${AGENT_URL}" "${AGENT_TOKEN}"
  init_db "${PREFIX}"
  install_base_pkgs logrotate wkhtmltopdf
  setup_logrotate "${PREFIX}"
  write_web_service "${PREFIX}"
  systemctl daemon-reload
  systemctl enable --now artexnx-web.service
  command -v logrotate >/dev/null && systemctl enable --now artexnx-logrotate.timer
  final_web_banner
}

install_all() {   # agent (loopback) + harness + WebUI on one host
  install_base_pkgs python3-flask logrotate wkhtmltopdf
  ensure_flask
  ensure_cli
  copy_project "${PREFIX}"
  make_agent_token
  write_agent_env "127.0.0.1"
  write_config "${PREFIX}" "http://127.0.0.1:${AGENT_PORT}" "${TOKEN}"
  init_db "${PREFIX}"
  setup_logrotate "${PREFIX}"
  write_agent_service "${PREFIX}/tool-agent"
  write_web_service "${PREFIX}"
  systemctl daemon-reload
  systemctl enable --now artexnx-agent.service
  systemctl enable --now artexnx-web.service
  command -v logrotate >/dev/null && systemctl enable --now artexnx-logrotate.timer
  maybe_install_tools "${PREFIX}/tool-agent/install-tools.sh"
  final_web_banner "all"
}

final_web_banner() {   # $1 = "all" to mention the local agent
  local is_all="${1:-}"
  cat <<EOF

============================================================
 ARTEX-NX ${ARTEXNX_VERSION} is installed on this host ($( [[ "${is_all}" == "all" ]] && echo "all-in-one" || echo "web + logic" )).
$( [[ "${is_all}" == "all" ]] && echo "   Agent  : systemctl status artexnx-agent   (127.0.0.1:${AGENT_PORT})" )
   WebUI  : systemctl status artexnx-web      (http://${WEB_BIND}:${WEB_PORT})
   Install: ${PREFIX}
   Config : ${PREFIX}/config.json$( [[ "${is_all}" != "all" ]] && echo "   (agent_url ${AGENT_URL})" )
   Logs   : ${PREFIX}/logs/artexnx.log  (view/download in WebUI → Logs)

   WebUI binding : ${WEB_BIND}:${WEB_PORT}$( _loopback && echo "  (loopback — reach via SSH tunnel)" || echo "  (listening on all interfaces)" )
   WebUI auth    : $( [[ -n "${WEB_PASSWORD}" ]] && echo "ON  — user: ${WEB_USER}  password: ${WEB_PASSWORD}${GEN_PASS:+  (generated)}" || echo "off (loopback only; set a password to enable)" )
   Change login  : python3 ${PREFIX}/scripts/reset-auth.py --config ${PREFIX}/config.json --user NAME --password PASS
                   (or the WebUI Settings page — no restart needed)
   Reasoning CLI : $( [[ -n "${CLAUDE_BIN:-}" ]] && echo "${CLAUDE_BIN}" || echo "not installed — install it, then restart artexnx-web" )

 ONE interactive step remains — sign the reasoning backend in ONCE as ${RUN_USER}:
     sudo -iu ${RUN_USER}
     claude            # complete the login, then type /exit
     exit
     sudo systemctl restart artexnx-web

 Reach the WebUI without exposing a port:
     ssh -N -L ${WEB_PORT}:127.0.0.1:${WEB_PORT} ${RUN_USER}@<this-host>

 Uninstall later:
     sudo ${PREFIX}/uninstall.sh            # remove the app, KEEP your data
     sudo ${PREFIX}/uninstall.sh --purge    # remove everything, including data
============================================================
EOF
}

# ---- dispatch ---------------------------------------------------------------
case "${MODE}" in
  all)   install_all ;;
  agent) install_agent ;;
  web)   install_web ;;
  *)     die "no mode selected" ;;
esac
