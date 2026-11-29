#!/usr/bin/env bash
#
# ARTEX-NX unified installer — also the updater.
#
# One-liner (no checkout needed; the source is downloaded for you):
#
#   curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash
#   curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --all --yes
#
# From a checkout:
#
#   sudo ./install.sh --all      # all-in-one: agent + web/logic on THIS host
#   sudo ./install.sh --agent    # tool-execution agent only (a scanner/tools host)
#   sudo ./install.sh --web      # web + logic services only (connect to a remote agent)
#   sudo ./install.sh            # interactive menu (or update, if already installed)
#
# Updating: run the same one-liner again (or `sudo /opt/artexnx/install.sh --update`).
# An existing install is detected and updated in place: code is replaced, the
# services are restarted, and config.json, the database, the agent token, the
# WebUI bind/port/login and the run user are all KEPT unless you pass a flag
# that changes them.
#
# Run with --help for every option (source, update, WebUI, agent settings).
#
# Implementation note: everything below is function definitions; the only
# command that runs is `main` on the very last line. That makes `curl | bash`
# safe — bash has read the whole script before anything executes, so nothing
# can run half a script or have a child process swallow the rest of it.
#
set -euo pipefail

SCRIPT_PATH="${BASH_SOURCE[0]:-}"
DEFAULT_REPO="jdmoore0883/ARTEX-NX"
INSTALLED_MARKER=".artexnx-installed"
MIN_PYTHON="3.11"   # stdlib tomllib (harness/playbooks.py); keep in sync with docs/INSTALL.md

say()  { echo "==> $*"; }
warn() { echo "!! $*" >&2; }
die()  { echo "error: $*" >&2; exit 1; }

usage() { cat <<'EOF_USAGE'
ARTEX-NX unified installer — also the updater.

One-liner (no checkout needed; the source is downloaded for you):

  curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash
  curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --all --yes

From a checkout:

  sudo ./install.sh --all      # all-in-one: agent + web/logic on THIS host
  sudo ./install.sh --agent    # tool-execution agent only (a scanner/tools host)
  sudo ./install.sh --web      # web + logic services only (connect to a remote agent)
  sudo ./install.sh            # interactive menu (or update, if already installed)

Updating: run the same one-liner again (or `sudo /opt/artexnx/install.sh --update`).
An existing install is detected and updated in place: code is replaced, the
services are restarted, and config.json, the database, the agent token, the
WebUI bind/port/login and the run user are all KEPT unless you pass a flag
that changes them.

Common options:
  --update              update the existing install (mode auto-detected)
  --yes                 non-interactive; accept defaults, don't prompt
  --dry-run             print the plan and exit without changing anything
  --tools / --no-tools  (agent/all) install the scanner toolchain, or skip it
  --prefix DIR          install location (default /opt/artexnx; agent: /opt/artexnx-agent)
  --bind ADDR           WebUI bind address (default 127.0.0.1; off-loopback needs a password)
  --port N              WebUI port (default 8787)
  --agent-port N        agent port (default 8799)
  --user NAME           WebUI username (default operator)
  --password PASS       WebUI password (generated if binding off-loopback and unset)
  --agent-url URL       (web mode) URL of the remote tool agent, e.g. http://10.0.0.5:8799
  --agent-token TOKEN   (web mode) bearer token printed by the agent install
  --gh-token TOKEN      (agent/all) GitHub token for the github-dork tool
                        (or ARTEXNX_GH_TOKEN; falls back to GH_TOKEN/GITHUB_TOKEN)

Source options (where the code comes from):
  --ref REF             branch or tag to download (default main; e.g. dev, v0.24.0)
  --repo OWNER/NAME     GitHub repo to download from (default jdmoore0883/ARTEX-NX)
  --source DIR          use this local source tree, never download
  --fetch               always download, even when run from a checkout
  -h, --help            this help

Environment: ARTEXNX_* (see docs/INSTALL.md), ARTEXNX_REPO, ARTEXNX_REF.
`sudo` drops your environment — use flags, or `| sudo ARTEXNX_REF=dev bash`.
EOF_USAGE
}

# =============================================================================
#  settings — empty means "not given"; filled from the existing install, then
#  from defaults, in resolve_settings()
# =============================================================================
init_settings() {
  PREFIX="${ARTEXNX_PREFIX:-}"
  AGENT_PREFIX="${ARTEXNX_AGENT_PREFIX:-/opt/artexnx-agent}"
  ALLINONE_PREFIX="${ARTEXNX_ALLINONE_PREFIX:-/opt/artexnx}"
  AGENT_ENV=/etc/artexnx-agent.env
  AGENT_SVC=/etc/systemd/system/artexnx-agent.service
  WEB_SVC=/etc/systemd/system/artexnx-web.service
  UPDATER_BIN=/usr/local/sbin/artexnx-updater
  UPDATER_CONF=/etc/artexnx-update.conf
  UPDATER_STATE_DIR=/var/lib/artexnx-update
  AGENT_PORT="${ARTEXNX_AGENT_PORT:-}"
  WEB_BIND="${ARTEXNX_WEB_BIND:-}"
  WEB_PORT="${ARTEXNX_WEB_PORT:-}"
  WEB_USER="${ARTEXNX_WEB_USER:-}"
  WEB_PASSWORD="${ARTEXNX_WEB_PASSWORD:-}"
  WEB_THEME="${ARTEXNX_WEB_THEME:-}"
  AGENT_URL="${ARTEXNX_AGENT_URL:-}"
  AGENT_TOKEN="${ARTEXNX_AGENT_TOKEN:-}"
  # Token the agent hands to the `gh` CLI for the github-dork tool. Prefer an
  # explicit ARTEXNX_GH_TOKEN; fall back to a GH_TOKEN/GITHUB_TOKEN already in env.
  GH_TOKEN="${ARTEXNX_GH_TOKEN:-${GH_TOKEN:-${GITHUB_TOKEN:-}}}"
  RUN_USER="${ARTEXNX_RUN_USER:-}"
  REPO="${ARTEXNX_REPO:-${DEFAULT_REPO}}"
  REF="${ARTEXNX_REF:-main}"
  REF_GIVEN=0; [[ -n "${ARTEXNX_REF:-}" ]] && REF_GIVEN=1
  SOURCE_DIR=""
  FORCE_FETCH=0
  MODE=""
  WANT_UPDATE=0
  IS_UPDATE=0
  ASSUME_YES=0
  DRYRUN=0
  INSTALL_TOOLS=""          # "", "yes", "no"
  GEN_PASS=""
  SRC=""
  TMP_SRC=""
  EXIST_MODE=""
  EXIST_PREFIX=""
  OLD_VERSION=""
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --all|--allinone|--all-in-one) MODE="all" ;;
      --agent)                        MODE="agent" ;;
      --web|--services|--web-only)    MODE="web" ;;
      --update|--upgrade)             WANT_UPDATE=1 ;;
      --yes|-y)                       ASSUME_YES=1 ;;
      --dry-run)                      DRYRUN=1 ;;
      --tools)                        INSTALL_TOOLS="yes" ;;
      --no-tools)                     INSTALL_TOOLS="no" ;;
      --fetch)                        FORCE_FETCH=1 ;;
      --prefix)        PREFIX="${2:?--prefix needs a value}"; shift ;;
      --prefix=*)      PREFIX="${1#*=}" ;;
      --bind)          WEB_BIND="${2:?--bind needs a value}"; shift ;;
      --bind=*)        WEB_BIND="${1#*=}" ;;
      --port)          WEB_PORT="${2:?--port needs a value}"; shift ;;
      --port=*)        WEB_PORT="${1#*=}" ;;
      --agent-port)    AGENT_PORT="${2:?--agent-port needs a value}"; shift ;;
      --agent-port=*)  AGENT_PORT="${1#*=}" ;;
      --user)          WEB_USER="${2:?--user needs a value}"; shift ;;
      --user=*)        WEB_USER="${1#*=}" ;;
      --password)      WEB_PASSWORD="${2:?--password needs a value}"; shift ;;
      --password=*)    WEB_PASSWORD="${1#*=}" ;;
      --agent-url)     AGENT_URL="${2:?--agent-url needs a value}"; shift ;;
      --agent-url=*)   AGENT_URL="${1#*=}" ;;
      --agent-token)   AGENT_TOKEN="${2:?--agent-token needs a value}"; shift ;;
      --agent-token=*) AGENT_TOKEN="${1#*=}" ;;
      --gh-token)      GH_TOKEN="${2:?--gh-token needs a value}"; shift ;;
      --gh-token=*)    GH_TOKEN="${1#*=}" ;;
      --ref)           REF="${2:?--ref needs a value}"; REF_GIVEN=1; shift ;;
      --ref=*)         REF="${1#*=}"; REF_GIVEN=1 ;;
      --repo)          REPO="${2:?--repo needs a value}"; shift ;;
      --repo=*)        REPO="${1#*=}" ;;
      --source)        SOURCE_DIR="${2:?--source needs a value}"; shift ;;
      --source=*)      SOURCE_DIR="${1#*=}" ;;
      -h|--help)       usage; exit 0 ;;
      *) die "unknown option: $1 (try --help)" ;;
    esac
    shift
  done
}

# =============================================================================
#  source tree: local checkout, or download from GitHub
# =============================================================================
_have_tree() {
  [[ -f "$1/VERSION" && -d "$1/harness" && -d "$1/webui" \
     && -f "$1/tool-agent/agent_server.py" && -f "$1/scripts/ensure-claude.sh" ]]
}

fetch_source() {
  [[ "${REPO}" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || die "bad --repo '${REPO}' (want OWNER/NAME)"
  [[ "${REF}" =~ ^[A-Za-z0-9._/-]+$ ]] || die "bad --ref '${REF}'"
  TMP_SRC="$(mktemp -d "${TMPDIR:-/tmp}/artexnx-src.XXXXXX")"
  trap 'rm -rf "${TMP_SRC}"' EXIT
  local url="https://github.com/${REPO}/archive/${REF}.tar.gz"
  local tgz="${TMP_SRC}/src.tar.gz" dest="${TMP_SRC}/src"
  mkdir -p "${dest}"
  say "Downloading ARTEX-NX source (${REPO} @ ${REF})"
  if command -v curl >/dev/null; then
    curl -fsSL --retry 3 "${url}" -o "${tgz}" </dev/null \
      || die "download failed: ${url} — check --ref/--repo and network access"
  elif command -v wget >/dev/null; then
    wget -qO "${tgz}" "${url}" </dev/null \
      || die "download failed: ${url} — check --ref/--repo and network access"
  elif command -v git >/dev/null; then
    rm -rf "${dest}"
    git clone -q --depth 1 --branch "${REF}" "https://github.com/${REPO}.git" "${dest}" </dev/null \
      || die "git clone failed for ${REPO}@${REF}"
  else
    die "need curl, wget or git to download the source"
  fi
  if [[ -f "${tgz}" ]]; then
    tar -xzf "${tgz}" -C "${dest}" --strip-components=1 || die "could not unpack ${url}"
  fi
  _have_tree "${dest}" || die "downloaded archive doesn't look like ARTEX-NX (${url})"
  SRC="${dest}"
}

resolve_source() {
  local here=""
  if [[ -n "${SCRIPT_PATH}" && -f "${SCRIPT_PATH}" ]]; then
    here="$(cd "$(dirname "${SCRIPT_PATH}")" && pwd)"
  fi
  if [[ -n "${SOURCE_DIR}" ]]; then
    SOURCE_DIR="$(cd "${SOURCE_DIR}" 2>/dev/null && pwd)" || die "--source: no such directory"
    _have_tree "${SOURCE_DIR}" || die "--source ${SOURCE_DIR} is not an ARTEX-NX source tree"
    SRC="${SOURCE_DIR}"
  elif [[ "${FORCE_FETCH}" -eq 0 && -n "${here}" ]] && _have_tree "${here}" \
       && [[ ! -f "${here}/${INSTALLED_MARKER}" ]]; then
    SRC="${here}"                       # running from a checkout
  else
    fetch_source                        # piped (curl | bash), an installed copy, or --fetch
  fi
  ARTEXNX_VERSION="$(cat "${SRC}/VERSION" 2>/dev/null || echo "unknown")"
}

# =============================================================================
#  existing install detection (makes re-running an update)
# =============================================================================
_svc_val() {   # $1 file  $2 key ("User", "WorkingDirectory", or "Environment=NAME")
  [[ -r "$1" ]] || return 0
  sed -n "s|^$2=||p" "$1" | tail -n 1
}

detect_existing() {
  local web_prefix="" agent_dir="" exec_line
  if [[ -f "${WEB_SVC}" && ! -r "${WEB_SVC}" ]]; then
    warn "existing service files are root-only; run with sudo to detect (and keep) the current install"
    return 0
  fi
  if [[ -f "${WEB_SVC}" ]]; then
    web_prefix="$(_svc_val "${WEB_SVC}" WorkingDirectory)"
  fi
  if [[ -f "${AGENT_SVC}" ]]; then
    exec_line="$(_svc_val "${AGENT_SVC}" ExecStart)"
    [[ -n "${exec_line}" ]] && agent_dir="$(dirname "${exec_line##* }")"
  fi
  if [[ -n "${web_prefix}" && -n "${agent_dir}" && "${agent_dir}" == "${web_prefix}/tool-agent" ]]; then
    EXIST_MODE="all";   EXIST_PREFIX="${web_prefix}"
  elif [[ -n "${web_prefix}" ]]; then
    EXIST_MODE="web";   EXIST_PREFIX="${web_prefix}"
  elif [[ -n "${agent_dir}" ]]; then
    EXIST_MODE="agent"; EXIST_PREFIX="${agent_dir}"
  fi
  if [[ -n "${EXIST_PREFIX}" ]]; then
    OLD_VERSION="$(cat "${EXIST_PREFIX}/VERSION" 2>/dev/null || echo "unknown")"
  fi
}

select_mode() {
  if [[ -z "${MODE}" && ( "${WANT_UPDATE}" -eq 1 || -n "${EXIST_MODE}" ) ]]; then
    [[ -n "${EXIST_MODE}" ]] || die "--update: no existing ARTEX-NX install found (no artexnx systemd units)"
    MODE="${EXIST_MODE}"
    say "Existing ${MODE} install found at ${EXIST_PREFIX} (${OLD_VERSION}) — updating it"
  fi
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
  if [[ -n "${EXIST_MODE}" && "${EXIST_MODE}" != "${MODE}" ]]; then
    warn "this host already has a '${EXIST_MODE}' install at ${EXIST_PREFIX}; installing '${MODE}' alongside it"
  fi
  [[ "${EXIST_MODE}" == "${MODE}" ]] && IS_UPDATE=1
  return 0
}

resolve_settings() {
  # prefix: flag/env > existing install of this mode > mode default
  if [[ -z "${PREFIX}" ]]; then
    if [[ "${IS_UPDATE}" -eq 1 ]]; then PREFIX="${EXIST_PREFIX}"
    elif [[ "${MODE}" == "agent" ]]; then PREFIX="${AGENT_PREFIX}"
    else PREFIX="${ALLINONE_PREFIX}"; fi
  fi
  # keep the existing WebUI settings / run user unless overridden
  if [[ -r "${WEB_SVC}" && "${MODE}" != "agent" ]]; then
    : "${WEB_BIND:=$(_svc_val "${WEB_SVC}" Environment=ARTEXNX_WEB_BIND)}"
    : "${WEB_PORT:=$(_svc_val "${WEB_SVC}" Environment=ARTEXNX_WEB_PORT)}"
    : "${WEB_USER:=$(_svc_val "${WEB_SVC}" Environment=ARTEXNX_WEB_USER)}"
    : "${WEB_PASSWORD:=$(_svc_val "${WEB_SVC}" Environment=ARTEXNX_WEB_PASSWORD)}"
    : "${WEB_THEME:=$(_svc_val "${WEB_SVC}" Environment=ARTEXNX_WEB_THEME)}"
    : "${RUN_USER:=$(_svc_val "${WEB_SVC}" User)}"
  fi
  if [[ -r "${AGENT_SVC}" ]]; then
    : "${RUN_USER:=$(_svc_val "${AGENT_SVC}" User)}"
  fi
  if [[ -r "${AGENT_ENV}" ]]; then
    : "${AGENT_PORT:=$(sed -n 's/^ARTEXNX_AGENT_PORT=//p' "${AGENT_ENV}" | tail -n 1)}"
  fi
  : "${AGENT_PORT:=8799}"
  : "${WEB_BIND:=127.0.0.1}"
  : "${WEB_PORT:=8787}"
  : "${WEB_USER:=operator}"
  : "${WEB_THEME:=dark}"
  : "${RUN_USER:=$(logname 2>/dev/null || echo "${SUDO_USER:-root}")}"

  # web mode needs the remote agent — unless an existing config already has it
  if [[ "${MODE}" == "web" && ! -f "${PREFIX}/config.json" ]]; then
    if [[ -z "${AGENT_URL}" && "${ASSUME_YES}" -eq 0 && "${DRYRUN}" -eq 0 ]]; then
      printf 'Remote tool-agent URL (e.g. http://10.0.0.5:%s): ' "${AGENT_PORT}" >&2
      read -r AGENT_URL </dev/tty 2>/dev/null || true
    fi
    if [[ -z "${AGENT_TOKEN}" && "${ASSUME_YES}" -eq 0 && "${DRYRUN}" -eq 0 ]]; then
      printf 'Remote tool-agent bearer token: ' >&2
      read -r AGENT_TOKEN </dev/tty 2>/dev/null || true
    fi
    if [[ "${DRYRUN}" -eq 0 ]]; then
      [[ -n "${AGENT_URL}"   ]] || die "web mode needs --agent-url (or ARTEXNX_AGENT_URL)"
      [[ -n "${AGENT_TOKEN}" ]] || die "web mode needs --agent-token (or ARTEXNX_AGENT_TOKEN)"
    fi
  fi

  # agent/all modes: optionally capture a GitHub token for the github-dork tool.
  # Skipped if one was given on the CLI/env or the existing agent env already has
  # a real one; blank answer leaves github-dork disabled (it just fails per-call).
  if [[ ( "${MODE}" == "agent" || "${MODE}" == "all" ) && -z "${GH_TOKEN}" \
        && "${ASSUME_YES}" -eq 0 && "${DRYRUN}" -eq 0 ]]; then
    if ! { [[ -r "${AGENT_ENV}" ]] && grep -q '^GH_TOKEN=.' "${AGENT_ENV}"; }; then
      printf 'GitHub token for the github-dork tool (optional, Enter to skip): ' >&2
      read -r GH_TOKEN </dev/tty 2>/dev/null || true
    fi
  fi
}

_loopback() { [[ "${WEB_BIND}" == "127.0.0.1" || "${WEB_BIND}" == "localhost" || "${WEB_BIND}" == "::1" ]]; }

print_plan() {
  local src_desc="${SRC}"
  [[ -n "${TMP_SRC}" ]] && src_desc="${REPO} @ ${REF} (downloaded)"
  cat <<PLAN

ARTEX-NX ${ARTEXNX_VERSION} — install plan
  action      : $( [[ "${IS_UPDATE}" -eq 1 ]] && echo "UPDATE ${OLD_VERSION} -> ${ARTEXNX_VERSION} (settings kept)" || echo "fresh install" )
  source      : ${src_desc}
  mode        : ${MODE}
  run user    : ${RUN_USER}
  prefix      : ${PREFIX}
$( [[ "${MODE}" != "agent" ]] && echo "  WebUI       : ${WEB_BIND}:${WEB_PORT}  (user ${WEB_USER})" )
$( [[ "${MODE}" == "all"   ]] && echo "  agent       : 127.0.0.1:${AGENT_PORT}  (local, loopback)" )
$( [[ "${MODE}" == "agent" ]] && echo "  agent bind  : 0.0.0.0:${AGENT_PORT}  (reachable by a remote harness)" )
$( [[ "${MODE}" == "web"   ]] && echo "  remote agent: ${AGENT_URL:-(kept from ${PREFIX}/config.json)}" )
$( [[ "${MODE}" != "agent" ]] && echo "  updater     : ${UPDATER_BIN} + artexnx-update.{service,path,timer} (WebUI updates)" )
PLAN
}

# =============================================================================
#  shared building blocks
# =============================================================================
install_base_pkgs() {
  say "Installing base packages (apt)"
  apt-get update -y </dev/null || true
  apt-get install -y python3 python3-pip git curl "$@" </dev/null 2>/dev/null || true
  ensure_python
}

# The services run /usr/bin/python3 (see the ExecStart lines), so that is the
# interpreter that must be new enough — not whatever `python3` is first on PATH.
ensure_python() {
  local py=/usr/bin/python3 ver
  [[ -x "${py}" ]] || die "${py} not found — install Python ${MIN_PYTHON}+ (apt install python3) and re-run"
  ver="$("${py}" -c 'import sys; print("%d.%d" % sys.version_info[:2])' </dev/null)" \
    || die "could not run ${py} — check the Python install and re-run"
  if ! "${py}" -c "import sys; sys.exit(sys.version_info < tuple(map(int, '${MIN_PYTHON}'.split('.'))))" </dev/null; then
    die "Python ${MIN_PYTHON}+ is required, but ${py} is ${ver}. Use a distro release that ships it (current Kali, Debian 12+, Ubuntu 24.04+) and re-run."
  fi
  say "Python ${ver} (>= ${MIN_PYTHON}) OK"
}

ensure_flask() {
  python3 -c "import flask" 2>/dev/null && return 0
  say "Installing Flask (WebUI dependency)"
  pip3 install --break-system-packages flask </dev/null || pip3 install flask </dev/null || true
}

ensure_cli() {
  if [[ -n "${ARTEXNX_LLM_CMD:-}" ]]; then
    say "ARTEXNX_LLM_CMD is set — skipping Claude Code CLI install (custom model command)"
    CLAUDE_BIN=""; CLAUDE_DIR=""; return 0
  fi
  say "Installing the Claude Code CLI (reasoning backend, no API key)"
  # shellcheck source=scripts/ensure-claude.sh
  source "${SRC}/scripts/ensure-claude.sh"
  if CLAUDE_BIN="$(ensure_claude "${RUN_USER}" </dev/null)"; then
    CLAUDE_DIR="$(dirname "${CLAUDE_BIN}")"
    say "Claude Code CLI ready: ${CLAUDE_BIN}"
  else
    warn "Could not auto-install the Claude Code CLI (see messages above)."
    warn "The stack still installs; fix the CLI then: sudo systemctl restart artexnx-web"
    CLAUDE_BIN=""; CLAUDE_DIR=""
  fi
}

mark_installed() {   # $1 prefix — marks an installed copy (so its install.sh re-downloads)
  echo "${ARTEXNX_VERSION}" > "${1}/${INSTALLED_MARKER}"
}

copy_project() {   # $1 = destination prefix (full harness+web+tools)
  local dest="$1" f
  if [[ "${IS_UPDATE}" -eq 1 ]]; then
    say "Updating ARTEX-NX in ${dest} (${OLD_VERSION} -> ${ARTEXNX_VERSION})"
  else
    say "Installing ARTEX-NX to ${dest}"
  fi
  mkdir -p "${dest}"
  # Code is copied OVER the existing tree (no deletion), so operator additions
  # survive an update: custom themes, custom bounty importers, playbooks, data.
  cp -r "${SRC}/harness" "${SRC}/webui" "${SRC}/scripts" "${SRC}/tool-agent" \
        "${SRC}/docs" "${dest}/" || die "copying the source to ${dest} failed"
  for f in README.md CLAUDE.md CHANGELOG.md VERSION LICENSE config.example.json \
           uninstall.sh install.sh run-all.sh; do
    [[ -f "${SRC}/${f}" ]] && cp "${SRC}/${f}" "${dest}/"
  done
  chmod +x "${dest}/uninstall.sh" "${dest}/install.sh" 2>/dev/null || true
  find "${dest}" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
  mkdir -p "${dest}/data" "${dest}/reports" "${dest}/logs" "${dest}/uploads" "${dest}/playbooks"
  mark_installed "${dest}"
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

upsert_gh_token() {   # keep/replace the GH_TOKEN line in AGENT_ENV without clobbering it
  [[ -n "${GH_TOKEN}" ]] || return 0
  if grep -q '^#*GH_TOKEN=' "${AGENT_ENV}"; then
    sed -i "s|^#*GH_TOKEN=.*|GH_TOKEN=${GH_TOKEN}|" "${AGENT_ENV}"
  else
    printf 'GH_TOKEN=%s\n' "${GH_TOKEN}" >> "${AGENT_ENV}"
  fi
  say "Set GH_TOKEN in ${AGENT_ENV} (github-dork enabled)"
}

write_agent_env() {   # $1 = bind address. Existing file is kept (port + gh-token synced).
  local bind="$1"
  if [[ -f "${AGENT_ENV}" ]] && grep -q ARTEXNX_AGENT_TOKEN "${AGENT_ENV}"; then
    sed -i "s/^ARTEXNX_AGENT_PORT=.*/ARTEXNX_AGENT_PORT=${AGENT_PORT}/" "${AGENT_ENV}"
    upsert_gh_token
    return 0
  fi
  cat > "${AGENT_ENV}" <<EOF
# ARTEX-NX tool-execution agent configuration
ARTEXNX_AGENT_TOKEN=${TOKEN}
ARTEXNX_AGENT_BIND=${bind}
ARTEXNX_AGENT_PORT=${AGENT_PORT}
# Set to 1 to enable the guarded (allowlisted) bash tool:
ARTEXNX_ALLOW_BASH=0
ARTEXNX_TOOL_TIMEOUT=900
ARTEXNX_WORDLIST=/usr/share/seclists/Discovery/Web-Content/common.txt
# Token the \`gh\` CLI uses for the github-dork tool (public-repo read is enough).
# Leave unset to disable github-dork; it then fails per-call without affecting
# any other tool.
$( [[ -n "${GH_TOKEN}" ]] && printf 'GH_TOKEN=%s' "${GH_TOKEN}" || printf '#GH_TOKEN=' )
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

write_config() {   # $1 prefix  $2 agent_url  $3 agent_token — merges into an existing config.json
  python3 - "${1}/config.json" "${1}" "${2}" "${3}" <<'PYEOF'
import json, os, sys
path, prefix, url, token = sys.argv[1:5]
cfg = {}
if os.path.exists(path):
    try:
        with open(path) as f:
            cfg = json.load(f)
    except ValueError:
        os.replace(path, path + ".bad")
        print(f"!! {path} was not valid JSON; saved as {path}.bad and rewrote it", file=sys.stderr)
defaults = {"db_path": f"{prefix}/data/artexnx.db", "agent_url": "", "agent_token": "",
            "model": "", "max_planner_rounds": 12, "max_worker_turns": 10,
            "untrusted_boundary": True}
for k, v in defaults.items():
    cfg.setdefault(k, v)
if url:
    cfg["agent_url"] = url
if token:
    cfg["agent_token"] = token
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PYEOF
  chown "${RUN_USER}":"${RUN_USER}" "${1}/config.json"
  chmod 600 "${1}/config.json"
}

init_db() {   # $1 prefix (idempotent; also applies schema additions on update)
  sudo -u "${RUN_USER}" ARTEXNX_CONFIG="${1}/config.json" \
    python3 "${1}/scripts/init_db.py" </dev/null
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
Environment=ARTEXNX_WEB_THEME=${WEB_THEME}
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

start_services() {   # names… — enable on boot and (re)start so updated code is loaded
  systemctl daemon-reload
  local s
  for s in "$@"; do
    systemctl enable "${s}" >/dev/null 2>&1 || true
    systemctl restart "${s}"
  done
  if command -v logrotate >/dev/null && [[ -f /etc/systemd/system/artexnx-logrotate.timer ]]; then
    systemctl enable --now artexnx-logrotate.timer >/dev/null 2>&1 || true
  fi
}

maybe_install_tools() {   # agent + all: offer the scanner toolchain
  local script="$1" want="${INSTALL_TOOLS}"
  if [[ -z "${want}" && "${IS_UPDATE}" -eq 1 ]]; then
    want="no"            # updates don't re-run the toolchain unless --tools
  elif [[ -z "${want}" && "${ASSUME_YES}" -eq 0 ]]; then
    printf 'Install the scanner toolchain now (nmap, nuclei, …)? [y/N]: ' >&2
    read -r _a </dev/tty 2>/dev/null || _a=""
    [[ "${_a}" =~ ^[Yy] ]] && want="yes" || want="no"
  fi
  if [[ "${want}" == "yes" ]]; then
    say "Installing the scanner toolchain"
    bash "${script}" </dev/null || warn "tool install reported errors; re-run ${script} later"
  else
    echo "   (scanner toolchain skipped — install later with: sudo bash ${script})"
  fi
}

installed_ref() {   # the branch this install came from (recorded for the WebUI updater)
  local r=""
  if [[ -n "${TMP_SRC}" || "${REF_GIVEN}" -eq 1 ]]; then
    r="${REF}"
  elif command -v git >/dev/null && [[ -d "${SRC}/.git" ]]; then
    r="$(git -c safe.directory='*' -C "${SRC}" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    [[ "${r}" == "HEAD" ]] && r=""
  fi
  [[ -z "${r}" && -r "${UPDATER_CONF}" ]] && r="$(sed -n 's/^REF=//p' "${UPDATER_CONF}" | tail -n 1)"
  echo "${r:-main}"
}

setup_updater() {   # $1 prefix — the root updater behind the WebUI's Settings → Updates
  local prefix="$1" req_dir="${1}/data/update"
  say "Installing the WebUI updater (${UPDATER_BIN})"
  install -o root -g root -m 0755 "${SRC}/scripts/artexnx-updater.py" "${UPDATER_BIN}"
  install -d -o root -g root -m 0755 "${UPDATER_STATE_DIR}"
  install -d -o "${RUN_USER}" -g "${RUN_USER}" -m 0750 "${req_dir}"
  cat > "${UPDATER_CONF}" <<EOF
# ARTEX-NX updater configuration — written by install.sh; re-run it to change.
# Read by the WebUI (Settings → Updates) and by ${UPDATER_BIN} (root).
REPO=${REPO}
REF=$(installed_ref)
MODE=${MODE}
PREFIX=${prefix}
REQUEST_DIR=${req_dir}
STATUS_FILE=${UPDATER_STATE_DIR}/status.json
LOG_FILE=/var/log/artexnx-update.log
EOF
  chmod 644 "${UPDATER_CONF}"
  cat > /etc/systemd/system/artexnx-update.service <<EOF
[Unit]
Description=ARTEX-NX updater (applies update requests made in the WebUI)

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I ${UPDATER_BIN}
TimeoutStartSec=45min
EOF
  cat > /etc/systemd/system/artexnx-update.path <<EOF
[Unit]
Description=ARTEX-NX updater trigger (WebUI "apply now")

[Path]
PathChanged=${req_dir}/request.json
Unit=artexnx-update.service

[Install]
WantedBy=multi-user.target
EOF
  cat > /etc/systemd/system/artexnx-update.timer <<EOF
[Unit]
Description=ARTEX-NX updater check for scheduled WebUI updates

[Timer]
OnCalendar=minutely
AccuracySec=5s
Unit=artexnx-update.service

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable artexnx-update.path artexnx-update.timer >/dev/null 2>&1 || true
  # restart (not just start) so a changed prefix re-arms the watch. Stopping a
  # .path/.timer never stops a running artexnx-update.service (i.e. this update).
  systemctl restart artexnx-update.path artexnx-update.timer \
    || warn "could not start the updater units; WebUI updates will not apply (systemctl status artexnx-update.path)"
}

# =============================================================================
#  per-mode installs
# =============================================================================
install_agent() {
  install_base_pkgs
  say "$( [[ "${IS_UPDATE}" -eq 1 ]] && echo "Updating" || echo "Installing" ) the tool-execution agent in ${PREFIX}"
  mkdir -p "${PREFIX}"
  install -m 0644 "${SRC}/tool-agent/agent_server.py" "${PREFIX}/agent_server.py"
  install -m 0755 "${SRC}/tool-agent/install-tools.sh" "${PREFIX}/install-tools.sh"
  install -m 0755 "${SRC}/install.sh" "${PREFIX}/install.sh"
  install -m 0644 "${SRC}/VERSION" "${PREFIX}/VERSION"
  mark_installed "${PREFIX}"
  make_agent_token
  write_agent_env "0.0.0.0"
  write_agent_service "${PREFIX}"
  start_services artexnx-agent.service
  maybe_install_tools "${PREFIX}/install-tools.sh"
  cat <<EOF

============================================================
 ARTEX-NX ${ARTEXNX_VERSION} tool-execution agent is $( [[ "${IS_UPDATE}" -eq 1 ]] && echo "updated and running" || echo "running" ).
   Service : systemctl status artexnx-agent
   Port    : ${AGENT_PORT}   (bind 0.0.0.0)
   Token   : ${TOKEN}
   github-dork : $( [[ -n "${GH_TOKEN}" ]] && echo "enabled (GH_TOKEN set)" || echo "disabled — add GH_TOKEN to ${AGENT_ENV} and restart" )

 On the harness/web host, install with:
   curl -fsSL https://raw.githubusercontent.com/${REPO}/${REF}/install.sh | sudo bash -s -- \\
     --web --agent-url http://$(hostname -I 2>/dev/null | awk '{print $1}'):${AGENT_PORT} --agent-token ${TOKEN}

 Health check:
   curl -H 'Authorization: Bearer ${TOKEN}' http://<THIS_HOST_IP>:${AGENT_PORT}/health

 Update later:  sudo ${PREFIX}/install.sh --update
============================================================
EOF
}

install_web() {   # harness + WebUI, pointing at a remote agent
  install_base_pkgs python3-flask logrotate wkhtmltopdf
  ensure_flask
  ensure_cli
  copy_project "${PREFIX}"
  write_config "${PREFIX}" "${AGENT_URL}" "${AGENT_TOKEN}"
  init_db "${PREFIX}"
  setup_logrotate "${PREFIX}"
  write_web_service "${PREFIX}"
  setup_updater "${PREFIX}"
  start_services artexnx-web.service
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
  setup_updater "${PREFIX}"
  start_services artexnx-agent.service artexnx-web.service
  maybe_install_tools "${PREFIX}/tool-agent/install-tools.sh"
  final_web_banner "all"
}

final_web_banner() {   # $1 = "all" to mention the local agent
  local is_all="${1:-}"
  cat <<EOF

============================================================
 ARTEX-NX ${ARTEXNX_VERSION} is $( [[ "${IS_UPDATE}" -eq 1 ]] && echo "updated (from ${OLD_VERSION})" || echo "installed" ) on this host ($( [[ "${is_all}" == "all" ]] && echo "all-in-one" || echo "web + logic" )).
$( [[ "${is_all}" == "all" ]] && echo "   Agent  : systemctl status artexnx-agent   (127.0.0.1:${AGENT_PORT})" )
   WebUI  : systemctl status artexnx-web      (http://${WEB_BIND}:${WEB_PORT})
   Install: ${PREFIX}
   Config : ${PREFIX}/config.json
   Logs   : ${PREFIX}/logs/artexnx.log  (view/download in WebUI → Logs)

   WebUI binding : ${WEB_BIND}:${WEB_PORT}$( _loopback && echo "  (loopback — reach via SSH tunnel)" || echo "  (listening on all interfaces)" )
   WebUI auth    : $( [[ -n "${WEB_PASSWORD}" ]] && echo "ON  — user: ${WEB_USER}  password: ${WEB_PASSWORD}${GEN_PASS:+  (generated)}" || echo "off (loopback only; set a password to enable)" )
   Change login  : python3 ${PREFIX}/scripts/reset-auth.py --config ${PREFIX}/config.json --user NAME --password PASS
                   (or the WebUI Settings page — no restart needed)
   Reasoning CLI : $( [[ -n "${CLAUDE_BIN:-}" ]] && echo "${CLAUDE_BIN}" || echo "not installed — install it, then restart artexnx-web" )
$( [[ "${IS_UPDATE}" -eq 1 ]] || printf '%s\n' "
 ONE interactive step remains — sign the reasoning backend in ONCE as ${RUN_USER}:
     sudo -iu ${RUN_USER}
     claude            # complete the login, then type /exit
     exit
     sudo systemctl restart artexnx-web

 Reach the WebUI without exposing a port:
     ssh -N -L ${WEB_PORT}:127.0.0.1:${WEB_PORT} ${RUN_USER}@<this-host>" )

 Update later from the WebUI (Settings → Updates), the same command as install, or:
     sudo ${PREFIX}/install.sh --update
 Uninstall:
     sudo ${PREFIX}/uninstall.sh            # remove the app, KEEP your data
     sudo ${PREFIX}/uninstall.sh --purge    # remove everything, including data
============================================================
EOF
}

# =============================================================================
#  main
# =============================================================================
main() {
  # When piped (curl | bash), stdin is the script itself; give children an
  # empty stdin. Prompts read /dev/tty directly.
  [[ -t 0 ]] || exec </dev/null
  init_settings
  parse_args "$@"
  resolve_source
  detect_existing
  select_mode
  resolve_settings
  print_plan | cat -s
  if [[ "${DRYRUN}" -eq 1 ]]; then
    echo "(dry run — nothing was changed)"
    return 0
  fi
  if [[ $EUID -ne 0 ]]; then
    if [[ -n "${TMP_SRC}" ]]; then
      die "run as root:  curl -fsSL https://raw.githubusercontent.com/${REPO}/${REF}/install.sh | sudo bash -s -- --${MODE}"
    fi
    die "run as root:  sudo ./install.sh --${MODE}"
  fi
  case "${MODE}" in
    all)   install_all ;;
    agent) install_agent ;;
    web)   install_web ;;
    *)     die "no mode selected" ;;
  esac
}

main "$@"; exit $?
