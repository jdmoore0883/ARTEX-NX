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
#   sudo ./install.sh --llm      # local model server only (llama.cpp; a remote harness uses it)
#   sudo ./install.sh            # interactive menu (or update, if already installed)
#
# Every question is asked up front (after quick read-only checks); then one
# "Proceed?" and everything runs with no further prompts.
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
  sudo ./install.sh --llm      # local model server only (llama.cpp llama-server)
  sudo ./install.sh            # interactive menu (or update, if already installed)

All questions are asked first; then one "Proceed?" and the install runs unattended.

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
                        On a non-Kali host the Kali repo is added ONLY if some tool
                        needs it (asked interactively; added automatically with
                        --yes), pinned so only tool-agent/tool-packages.conf tools
                        can come from it
  --no-kali-repo        never add the Kali repo (an existing one is kept)
  --kali-repo           add it even if no tool needs it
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

Reasoner / local model options (all, web, llm):
  --reasoner R          claude | local (default: Claude on hosts with 8 GB RAM or
                        less, the local model above that; always asked interactively)
  --llm-url URL         (web/all) use a model server on ANOTHER host, e.g.
                        http://10.0.0.6:8798 (with --llm-token); nothing installed here
  --llm-token TOKEN     bearer token printed by that host's --llm install
  --llm-port N          local model server port (default 8798)
  --llm-model M         bimo (default) | test; on an existing install this switches model
  --llm-test-model      same as --llm-model test: the tiny TEST model (small boxes)
  --llm-model-file F    use this GGUF file (copied into place) instead of downloading
  --llm-quant Q         Bimo size: Q4_0 | Q4_K_M | Q5_K_M | Q8_0 (default: largest
                        that fits RAM/VRAM; Q4_0 only when asked for). Implies
                        --llm-model bimo; on an existing install this switches size
  --llm-ctx N           context length (default: largest of 32768/16384/8192 that fits)
  --llm-build B         prebuilt (default) | source (CUDA build; needs nvcc) |
                        cuda-toolkit (apt-install the CUDA toolkit, then build)
  --llm-fetch-only      with --llm-model (and --llm-quant for bimo): ONLY download +
                        verify that model into the existing model server's models
                        dir. Nothing else changes; no service is restarted
  --llm-delete-model    with --llm-model (and --llm-quant for bimo): delete that
                        downloaded model (refused while the model server uses it)
  --with-claude         also install the Claude CLI when the reasoner is local
                        (needed for "fall back to Claude" or a Claude planner)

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
  LLM_SVC=/etc/systemd/system/artexnx-llm.service
  LLM_USER=artexnx-llm
  LLM_PREFIX_DEFAULT="${ARTEXNX_LLM_PREFIX:-/opt/artexnx-llm}"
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
  KALI_REPO=""              # "" (decide), "yes", "no" — Kali repo for the toolchain
  KALI_NEED=""              # what only the Kali repo provides on this host ("" = nothing)
  GEN_PASS=""
  SRC=""
  TMP_SRC=""
  EXIST_MODE=""
  EXIST_PREFIX=""
  OLD_VERSION=""
  # ----- reasoner / local model server -----
  REASONER="${ARTEXNX_REASONER:-}"      # "" (ask) | claude | local
  LLM_URL="${ARTEXNX_LLM_URL:-}"        # remote model server (nothing installed here)
  LLM_TOKEN="${ARTEXNX_LLM_TOKEN:-}"
  LLM_PORT="${ARTEXNX_LLM_PORT:-}"
  LLM_MODEL=""                          # "" (ask) | bimo | test | file | keep
  LLM_MODEL_FILE=""
  LLM_QUANT=""
  LLM_CTX=""
  LLM_BUILD=""                          # "" | prebuilt | source | cuda-toolkit
  LLM_LOCAL=0                           # 1 = install/keep the model server on THIS host
  LLM_DIR=""                            # where llama-server + models live
  LLM_BIND=""
  LLM_MODEL_PATH=""                     # resolved .gguf path the service loads
  LLM_GPU_LAYERS=""                     # -ngl value ("" = CPU)
  WANT_CLAUDE=""                        # "" | yes | no
  EXIST_LLM=0
  EXIST_LLM_DIR=""
  RES_RAM_MB=0; RES_DISK_MB=0; RES_CPUS=1; RES_GPU=""; RES_VRAM_MB=0; RES_NVCC=0; RES_NVIDIA_PCI=0
  LLM_CHANGED=0                         # something about the model server changed -> restart it
  LLM_BIN_MISSING=0
  LLM_ACTION=""                         # "" | fetch (--llm-fetch-only) | delete (--llm-delete-model)
  REASONER_GIVEN=0                      # --reasoner / ARTEXNX_REASONER / --llm-url given explicitly
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --all|--allinone|--all-in-one) MODE="all" ;;
      --agent)                        MODE="agent" ;;
      --llm|--llm-only|--model-server) MODE="llm" ;;
      --llm-test-model)               LLM_MODEL="test" ;;
      --llm-model)     LLM_MODEL="${2:?--llm-model needs a value}"; shift ;;
      --llm-model=*)   LLM_MODEL="${1#*=}" ;;
      --with-claude)                  WANT_CLAUDE="yes" ;;
      --reasoner)      REASONER="${2:?--reasoner needs a value}"; shift ;;
      --reasoner=*)    REASONER="${1#*=}" ;;
      --llm-url)       LLM_URL="${2:?--llm-url needs a value}"; shift ;;
      --llm-url=*)     LLM_URL="${1#*=}" ;;
      --llm-token)     LLM_TOKEN="${2:?--llm-token needs a value}"; shift ;;
      --llm-token=*)   LLM_TOKEN="${1#*=}" ;;
      --llm-port)      LLM_PORT="${2:?--llm-port needs a value}"; shift ;;
      --llm-port=*)    LLM_PORT="${1#*=}" ;;
      --llm-model-file)   LLM_MODEL_FILE="${2:?--llm-model-file needs a value}"; LLM_MODEL="file"; shift ;;
      --llm-model-file=*) LLM_MODEL_FILE="${1#*=}"; LLM_MODEL="file" ;;
      --llm-quant)     LLM_QUANT="${2:?--llm-quant needs a value}"; shift ;;
      --llm-quant=*)   LLM_QUANT="${1#*=}" ;;
      --llm-ctx)       LLM_CTX="${2:?--llm-ctx needs a value}"; shift ;;
      --llm-ctx=*)     LLM_CTX="${1#*=}" ;;
      --llm-build)     LLM_BUILD="${2:?--llm-build needs a value}"; shift ;;
      --llm-build=*)   LLM_BUILD="${1#*=}" ;;
      --llm-fetch-only)   LLM_ACTION="fetch" ;;
      --llm-delete-model) LLM_ACTION="delete" ;;
      --web|--services|--web-only)    MODE="web" ;;
      --update|--upgrade)             WANT_UPDATE=1 ;;
      --yes|-y)                       ASSUME_YES=1 ;;
      --dry-run)                      DRYRUN=1 ;;
      --tools)                        INSTALL_TOOLS="yes" ;;
      --no-tools)                     INSTALL_TOOLS="no" ;;
      --kali-repo)                    KALI_REPO="yes" ;;
      --no-kali-repo)                 KALI_REPO="no" ;;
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
  case "${REASONER}" in ""|claude|local) ;; *) die "--reasoner must be claude or local" ;; esac
  case "${LLM_MODEL}" in ""|bimo|test|file) ;; *) die "--llm-model must be bimo or test (or use --llm-model-file)" ;; esac
  case "${LLM_QUANT}" in ""|Q4_0|Q4_K_M|Q5_K_M|Q8_0) ;; *) die "--llm-quant must be Q4_0, Q4_K_M, Q5_K_M or Q8_0" ;; esac
  # A size only means something for Bimo: imply it, so `--update --llm-quant X`
  # switches the size instead of being ignored (an update otherwise keeps the model).
  if [[ -n "${LLM_QUANT}" ]]; then
    case "${LLM_MODEL}" in ""|bimo) LLM_MODEL="bimo" ;; *) die "--llm-quant applies to --llm-model bimo only" ;; esac
  fi
  case "${LLM_BUILD}" in ""|prebuilt|source|cuda-toolkit) ;; *) die "--llm-build must be prebuilt, source or cuda-toolkit" ;; esac
  [[ -z "${LLM_CTX}" || "${LLM_CTX}" =~ ^[0-9]+$ ]] || die "--llm-ctx must be a number"
  [[ -z "${LLM_PORT}" || "${LLM_PORT}" =~ ^[0-9]+$ ]] || die "--llm-port must be a number"
  [[ -n "${LLM_URL}" ]] && REASONER="local"
  [[ -n "${REASONER}" ]] && REASONER_GIVEN=1
  if [[ -n "${LLM_ACTION}" ]]; then
    case "${LLM_MODEL}" in
      bimo) [[ -n "${LLM_QUANT}" ]] || die "--llm-fetch-only / --llm-delete-model with bimo need --llm-quant" ;;
      test) ;;
      *) die "--llm-fetch-only / --llm-delete-model need --llm-model bimo (with --llm-quant) or test" ;;
    esac
  fi
  return 0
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
  if [[ -r "${LLM_SVC}" ]]; then
    EXIST_LLM=1
    EXIST_LLM_DIR="$(_svc_val "${LLM_SVC}" WorkingDirectory)"
  fi
  if [[ -n "${web_prefix}" && -n "${agent_dir}" && "${agent_dir}" == "${web_prefix}/tool-agent" ]]; then
    EXIST_MODE="all";   EXIST_PREFIX="${web_prefix}"
  elif [[ -n "${web_prefix}" ]]; then
    EXIST_MODE="web";   EXIST_PREFIX="${web_prefix}"
  elif [[ -n "${agent_dir}" ]]; then
    EXIST_MODE="agent"; EXIST_PREFIX="${agent_dir}"
  elif [[ "${EXIST_LLM}" -eq 1 && -n "${EXIST_LLM_DIR}" ]]; then
    EXIST_MODE="llm";   EXIST_PREFIX="${EXIST_LLM_DIR}"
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
      echo "  4) Model server    — local LLM only (llama.cpp); a remote harness reasons with it"
      printf 'Select [1-4] (1): ' >&2
      read -r _choice </dev/tty 2>/dev/null || _choice=""
      case "${_choice:-1}" in
        1|"") MODE="all" ;;
        2)    MODE="agent" ;;
        3)    MODE="web" ;;
        4)    MODE="llm" ;;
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
    elif [[ "${MODE}" == "llm" ]]; then PREFIX="${LLM_PREFIX_DEFAULT}"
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

  # agent/all: the scanner toolchain question is asked HERE, up front (never
  # mid-install). Updates don't re-run the toolchain unless --tools.
  if [[ ( "${MODE}" == "agent" || "${MODE}" == "all" ) && -z "${INSTALL_TOOLS}" ]]; then
    if [[ "${IS_UPDATE}" -eq 1 ]] || ! _interactive; then
      INSTALL_TOOLS="no"
    else
      local _a=""
      _ask _a 'Install the scanner toolchain now (nmap, nuclei, …)? [y/N]: ' "n"
      [[ "${_a}" =~ ^[Yy] ]] && INSTALL_TOOLS="yes" || INSTALL_TOOLS="no"
    fi
  fi

  # Kali repo for the toolchain: decided HERE, up front, and only if NEEDED (a tool
  # that is neither installed nor in this host's own repos; read-only check by
  # install-tools.sh --check-kali). Interactive: offered. Unattended: added.
  if [[ "${INSTALL_TOOLS}" == "yes" ]] && ! _is_kali_host && ! _kali_repo_on; then
    KALI_NEED="$(bash "${SRC}/tool-agent/install-tools.sh" --check-kali </dev/null 2>/dev/null || true)"
    if [[ -z "${KALI_REPO}" ]]; then
      if [[ -z "${KALI_NEED}" ]]; then
        KALI_REPO="no"
      elif _interactive; then
        local _k=""
        echo "" >&2
        echo "These tools are only available from the Kali repo on this host:" >&2
        sed 's/^/  - /' <<<"${KALI_NEED}" >&2
        echo "The Kali repo can be added with an apt pin that allows ONLY the tools in" >&2
        echo "tool-agent/tool-packages.conf; nothing else on this host is upgraded from Kali." >&2
        _ask _k 'Add the pinned Kali repo? [Y/n]: ' "y"
        [[ "${_k}" =~ ^[Nn] ]] && KALI_REPO="no" || KALI_REPO="yes"
      else
        KALI_REPO="yes"
      fi
    fi
  fi
}

_is_kali_host() { grep -qsE '^ID=("?)kali\1$' "${ARTEXNX_OS_RELEASE:-/etc/os-release}"; }
_kali_repo_on() { [[ -f /etc/apt/sources.list.d/artexnx-kali.sources ]]; }
_kali_plan() {
  local need="${KALI_NEED//$'\n'/; }"
  if _is_kali_host; then echo "not needed (this host is Kali)"
  elif _kali_repo_on; then echo "already added (pin refreshed from tool-packages.conf)"
  elif [[ "${KALI_REPO}" == "yes" ]]; then echo "add, pinned to the listed tools — needed for: ${need:-(forced by --kali-repo)}"
  elif [[ -n "${KALI_NEED}" ]]; then echo "no — these are skipped: ${need}"
  else echo "not needed (every tool is installed or in this host's repos)"; fi
}

# =============================================================================
#  up-front questions: helpers, resource checks, reasoner / local model
# =============================================================================
_interactive() {   # may we ask questions? (not --yes / --dry-run, and a tty exists)
  [[ "${ASSUME_YES}" -eq 0 && "${DRYRUN}" -eq 0 ]] || return 1
  { : </dev/tty; } 2>/dev/null
}

_ask() {   # _ask VAR "prompt" "default" — reads /dev/tty; empty answer = default
  local __ans=""
  printf '%s' "$2" >&2
  read -r __ans </dev/tty 2>/dev/null || __ans=""
  printf -v "$1" '%s' "${__ans:-$3}"
}

detect_resources() {   # quick, read-only
  RES_RAM_MB="$(awk '/^MemTotal:/{print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
  RES_CPUS="$(nproc 2>/dev/null || echo 1)"
  local d="${PREFIX:-/opt}"
  while [[ ! -d "${d}" && "${d}" != "/" ]]; do d="$(dirname "${d}")"; done
  RES_DISK_MB="$(df -Pm "${d}" 2>/dev/null | awk 'NR==2{print $4}')"
  RES_DISK_MB="${RES_DISK_MB:-0}"
  RES_GPU=""; RES_VRAM_MB=0; RES_NVCC=0; RES_NVIDIA_PCI=0
  if command -v nvidia-smi >/dev/null 2>&1 \
     && RES_VRAM_MB="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null </dev/null | head -n 1 | tr -dc 0-9)" \
     && [[ -n "${RES_VRAM_MB}" ]]; then
    RES_GPU="nvidia"
  elif command -v lspci >/dev/null 2>&1 \
       && lspci 2>/dev/null </dev/null | grep -Ei 'vga|3d|display' | grep -Eiq 'amd|radeon|intel.*arc'; then
    RES_GPU="other"; RES_VRAM_MB=0
  fi
  RES_VRAM_MB="${RES_VRAM_MB:-0}"
  if command -v nvcc >/dev/null 2>&1 || [[ -x /usr/local/cuda/bin/nvcc ]]; then RES_NVCC=1; fi
  # An NVIDIA card is visible in sysfs even without its driver (or lspci).
  local dev
  for dev in "${ARTEXNX_SYSFS_PCI:-/sys/bus/pci/devices}"/*; do
    [[ "$(cat "${dev}/vendor" 2>/dev/null)" == "0x10de" && "$(cat "${dev}/class" 2>/dev/null)" == 0x03* ]] \
      && { RES_NVIDIA_PCI=1; break; }
  done
  return 0
}

gpu_notice() {   # $1 = "log" to also write it to the system journal (artexnx-install)
  # The GPU / CUDA situation for a model server on THIS host, in plain words. On
  # stdout, not warn(): it is part of the plan, which is piped through `cat -s`.
  local n='  !! ' msg=() l
  if [[ "${RES_GPU}" == "nvidia" && "${RES_NVCC}" -eq 1 ]]; then
    n='  ** '
    msg=("NVIDIA GPU, driver and CUDA toolkit found: CUDA is available."
         "$( case "${LLM_BUILD}" in source|cuda-toolkit) echo "  llama.cpp is built from source with CUDA." ;;
             *) echo "  This install uses the prebuilt Vulkan build (--llm-build source for CUDA)." ;; esac )")
  elif [[ "${RES_GPU}" == "nvidia" ]]; then
    msg=("NVIDIA GPU and driver found, but the CUDA toolkit (nvcc) was NOT found."
         "  Carrying on without CUDA: llama.cpp uses the prebuilt Vulkan build. For CUDA,"
         "  install the toolkit (Debian: nvidia-cuda-toolkit, in the non-free component;"
         "  or NVIDIA's repo), then: sudo ${PREFIX:-/opt/artexnx}/install.sh --update --llm-build source")
  elif [[ "${RES_NVIDIA_PCI}" -eq 1 ]]; then
    msg=("NVIDIA GPU found, but NO NVIDIA driver (nvidia-smi) and NO CUDA were found."
         "  Carrying on without CUDA: the model runs on the CPU. Install the driver"
         "  (Debian: nvidia-driver, in the non-free component), then re-run with --update.")
  else
    msg=("No NVIDIA GPU found: CUDA is not needed here. llama.cpp uses the"
         "  $( [[ "${RES_GPU}" == "other" ]] && echo "prebuilt Vulkan build (AMD/Intel GPU)" || echo "prebuilt CPU build" ).")
  fi
  for l in "${msg[@]}"; do
    echo "${n}${l}"
    [[ "${1:-}" == "log" ]] && command -v logger >/dev/null 2>&1 \
      && logger -t artexnx-install -- "${l# }" 2>/dev/null
  done
  [[ "${1:-}" == "log" ]] && command -v logger >/dev/null 2>&1 \
    && echo "${n}(also logged: journalctl -t artexnx-install)"
  return 0
}

_res_summary() {
  printf 'RAM %s MB · %s CPU(s) · %s MB free disk · GPU: %s' "${RES_RAM_MB}" "${RES_CPUS}" \
    "${RES_DISK_MB}" "$( case "${RES_GPU}" in
        nvidia) echo "NVIDIA ${RES_VRAM_MB} MB VRAM$( [[ "${RES_NVCC}" -eq 1 ]] && echo ", CUDA toolkit" || echo ", no CUDA toolkit")" ;;
        other)  echo "AMD/Intel (Vulkan)" ;;
        *)      echo "none" ;; esac )"
}

load_pins() {
  local f="${SRC}/scripts/llm-pins.conf"
  [[ -r "${f}" ]] || die "missing ${f} (source tree incomplete)"
  # shellcheck source=scripts/llm-pins.conf
  source "${f}"
}

_pinned() { [[ -n "${1:-}" && "${1}" != __REPLACE_ME_* ]]; }

_bimo_file()   { local v="ARTEXNX_LLM_GGUF_FILE_$1";   echo "${!v:-}"; }
_bimo_sha()    { local v="ARTEXNX_LLM_GGUF_SHA256_$1"; echo "${!v:-}"; }
_bimo_mb()     { local v="ARTEXNX_LLM_GGUF_MB_$1";     echo "${!v:-0}"; }
_bimo_available() {   # $1 quant (optional): hosted GGUF pinned for that quant (or any)
  _pinned "${ARTEXNX_LLM_GGUF_BASE_URL}" || return 1
  local q
  for q in ${1:-Q4_K_M Q5_K_M Q8_0}; do
    _pinned "$(_bimo_file "${q}")" && _pinned "$(_bimo_sha "${q}")" && return 0
  done
  return 1
}
_test_available() { _pinned "${ARTEXNX_LLM_TEST_URL}" && _pinned "${ARTEXNX_LLM_TEST_SHA256}"; }
_llamacpp_pinned() {   # $1 = cpu | vulkan | source
  _pinned "${ARTEXNX_LLAMACPP_TAG}" || return 1
  [[ "$1" == "source" ]] && return 0
  local a="ARTEXNX_LLAMACPP_ASSET_${1^^}" s="ARTEXNX_LLAMACPP_SHA256_${1^^}"
  _pinned "${!a:-}" && _pinned "${!s:-}"
}

_mem_budget_mb() {   # memory the model may use: VRAM on an NVIDIA GPU, else RAM minus the rest of the stack
  if [[ "${RES_GPU}" == "nvidia" && "${RES_VRAM_MB}" -gt 0 ]]; then
    echo $(( RES_VRAM_MB - 500 ))
  else
    echo $(( RES_RAM_MB - 2500 ))
  fi
}

choose_fit() {   # sets LLM_QUANT/LLM_CTX for Bimo (unless given); returns 1 if nothing fits
  local budget kv cand q c need cands
  budget="$(_mem_budget_mb)"
  kv="${ARTEXNX_LLM_KV_KIB_PER_TOKEN:-56}"
  # Auto: the largest that fits (Q4_0 is never auto-picked: lower quality, for
  # slow dev boxes). An explicit size: that size at the largest context that fits.
  # Keep in sync with webui/app.py _LLM_FIT_AUTO.
  cands="Q8_0:32768 Q5_K_M:32768 Q4_K_M:32768 Q5_K_M:16384 Q4_K_M:16384 Q4_K_M:8192"
  [[ -n "${LLM_QUANT}" ]] && cands="${LLM_QUANT}:32768 ${LLM_QUANT}:16384 ${LLM_QUANT}:8192"
  for cand in ${cands}; do
    q="${cand%%:*}"; c="${cand##*:}"
    [[ -n "${LLM_CTX}" && "${c}" != "${LLM_CTX}" ]] && continue
    _bimo_available "${q}" || continue
    need=$(( $(_bimo_mb "${q}") + c * kv / 1024 + 1500 ))
    if [[ "${need}" -le "${budget}" ]]; then
      LLM_QUANT="${q}"; LLM_CTX="${c}"; return 0
    fi
  done
  : "${LLM_QUANT:=Q4_K_M}"; : "${LLM_CTX:=8192}"
  return 1
}

_cfg_get() {   # $1 key — value from an existing ${PREFIX}/config.json ("" if none)
  [[ -r "${PREFIX}/config.json" ]] || return 0
  python3 -I - "${PREFIX}/config.json" "$1" <<'PYEOF' 2>/dev/null || true
import json, sys
try:
    v = json.load(open(sys.argv[1])).get(sys.argv[2], "")
except (OSError, ValueError):
    v = ""
print(v if v is not None else "")
PYEOF
}

_unit_flag() {   # $1 flag (e.g. --port) — its value in the existing artexnx-llm ExecStart
  [[ -r "${LLM_SVC}" ]] || return 0
  _svc_val "${LLM_SVC}" ExecStart | tr ' ' '\n' | awk -v f="$1" 'p{print; exit} $0==f{p=1}'
}

resolve_llm() {   # every reasoner / model question, asked up front
  [[ "${MODE}" == "agent" ]] && return 0
  load_pins
  local cfg_reasoner="" c=""
  [[ "${MODE}" != "llm" ]] && cfg_reasoner="$(_cfg_get reasoner)"

  if [[ "${MODE}" == "llm" ]]; then
    REASONER="local"; LLM_LOCAL=1; LLM_DIR="${PREFIX}"; LLM_BIND="0.0.0.0"
  else
    if [[ -z "${REASONER}" && "${IS_UPDATE}" -eq 1 ]]; then REASONER="${cfg_reasoner:-claude}"; fi
    if [[ -z "${REASONER}" ]]; then
      local def=1
      [[ "${RES_RAM_MB}" -gt 8704 ]] && def=2      # "more than 8 GB" (an 8 GB box reports ~7.6 GiB)
      if _interactive; then
        echo "" >&2
        echo "Reasoning backend — this host: $(_res_summary)" >&2
        echo "  1) Claude (claude CLI on your subscription; prompts incl. target data go to Anthropic)" >&2
        echo "  2) Local model on THIS host (llama.cpp; data stays here)" >&2
        echo "  3) Local model server on ANOTHER host (URL + token from its --llm install)" >&2
        echo "  (recommended for this host: ${def} — $( [[ "${def}" -eq 1 ]] && echo "8 GB RAM or less" || echo "more than 8 GB RAM" ))" >&2
        _ask c "Select [1-3] (${def}): " "${def}"
      else
        c="${def}"
      fi
      case "${c}" in
        1) REASONER="claude" ;;
        2) REASONER="local" ;;
        3) REASONER="local"
           _ask LLM_URL 'Model server URL (e.g. http://10.0.0.6:8798): ' ""
           _ask LLM_TOKEN 'Model server bearer token: ' ""
           [[ -n "${LLM_URL}" && -n "${LLM_TOKEN}" ]] || die "a remote model server needs both a URL and a token" ;;
        *) die "invalid selection: ${c}" ;;
      esac
    fi
    if [[ "${REASONER}" == "local" ]]; then
      if [[ -n "${LLM_URL}" ]]; then
        LLM_LOCAL=0                                   # remote server: nothing installed here
      elif [[ "${IS_UPDATE}" -eq 1 && "${EXIST_LLM}" -eq 0 && "${REASONER_GIVEN}" -eq 0 \
               && -z "${LLM_MODEL}" ]]; then
        LLM_LOCAL=0                                   # update: keep a remote / self-managed server as is
      else
        LLM_LOCAL=1; LLM_DIR="${PREFIX}/llm"; LLM_BIND="127.0.0.1"
      fi
    fi
  fi
  [[ "${LLM_LOCAL}" -eq 1 ]] && resolve_llm_local

  # Claude CLI: always for reasoner=claude; with a local reasoner only on request
  # (needed for "fall back to Claude" or a Claude planner).
  if [[ "${MODE}" != "llm" && -z "${WANT_CLAUDE}" ]]; then
    if [[ "${REASONER}" == "claude" ]]; then
      WANT_CLAUDE="yes"
    elif [[ "${IS_UPDATE}" -eq 1 ]]; then
      WANT_CLAUDE="$( [[ -n "$(_svc_val "${WEB_SVC}" Environment=ARTEXNX_CLAUDE_BIN)" ]] && echo yes || echo no )"
    elif _interactive; then
      _ask c 'Also install the Claude CLI (for "fall back to Claude" or a Claude planner)? [y/N]: ' "n"
      [[ "${c}" =~ ^[Yy] ]] && WANT_CLAUDE="yes" || WANT_CLAUDE="no"
    else
      WANT_CLAUDE="no"
    fi
  fi
  return 0
}

resolve_llm_local() {   # model, size and llama.cpp build for a server on THIS host
  local c=""
  # Update: keep the running server's settings unless a flag changes them.
  if [[ "${EXIST_LLM}" -eq 1 ]]; then
    : "${LLM_PORT:=$(_unit_flag --port)}"
    # A model/size switch re-sizes the context unless --llm-ctx says otherwise.
    [[ -z "${LLM_MODEL}" ]] && : "${LLM_CTX:=$(_unit_flag -c)}"
    if [[ -z "${LLM_MODEL}" ]]; then
      LLM_MODEL="keep"; LLM_MODEL_PATH="$(_unit_flag -m)"
    fi
    [[ -z "${LLM_BUILD}" && -r "${LLM_DIR}/bin/.llamacpp-build" ]] \
      && LLM_BUILD="$(awk '{print $2}' "${LLM_DIR}/bin/.llamacpp-build")"
    [[ "${LLM_BUILD}" == "prebuilt-"* ]] && LLM_BUILD="prebuilt"
  fi
  : "${LLM_PORT:=8798}"

  if [[ -z "${LLM_MODEL}" ]]; then
    local def=1
    _bimo_available || def=2
    if [[ "${def}" -eq 2 ]] && ! _test_available; then def=3; fi
    if _interactive; then
      echo "" >&2
      echo "Local model:" >&2
      echo "  1) ${ARTEXNX_LLM_MODEL_NAME} (hosted GGUF, size picked for this host)$( _bimo_available || echo '  [not available yet: download not configured]')" >&2
      echo "  2) ${ARTEXNX_LLM_TEST_NAME}$( _test_available || echo '  [not available yet: download not configured]')" >&2
      echo "  3) A GGUF file already on this host" >&2
      while :; do
        _ask c "Select [1-3] (${def}): " "${def}"
        case "${c}" in
          1) _bimo_available && { LLM_MODEL="bimo"; break; }; echo "   that download is not configured yet — pick 2 or 3" >&2 ;;
          2) _test_available && { LLM_MODEL="test"; break; }; echo "   that download is not configured yet — pick 1 or 3" >&2 ;;
          3) _ask LLM_MODEL_FILE 'Path to the .gguf file: ' ""
             [[ -f "${LLM_MODEL_FILE}" ]] && { LLM_MODEL="file"; break; }
             echo "   no such file: ${LLM_MODEL_FILE}" >&2 ;;
          *) echo "   invalid selection" >&2 ;;
        esac
      done
    else
      case "${def}" in
        1) LLM_MODEL="bimo" ;;
        2) LLM_MODEL="test" ;;
        *) die "no local model download is configured yet (scripts/llm-pins.conf); pass --llm-model-file /path/to/model.gguf, or --reasoner claude" ;;
      esac
    fi
  fi
  case "${LLM_MODEL}" in
    bimo) _bimo_available || die "${ARTEXNX_LLM_MODEL_NAME} download is not configured yet (scripts/llm-pins.conf); use --llm-model-file or --llm-test-model"
          [[ -z "${LLM_QUANT}" ]] || _bimo_available "${LLM_QUANT}" \
            || die "the ${ARTEXNX_LLM_MODEL_NAME} ${LLM_QUANT} download is not configured yet (scripts/llm-pins.conf); pick another --llm-quant" ;;
    test) _test_available || die "the test model download is not configured yet (scripts/llm-pins.conf); use --llm-model-file" ;;
    file) [[ -f "${LLM_MODEL_FILE}" ]] || die "--llm-model-file: no such file: ${LLM_MODEL_FILE}" ;;
  esac

  # Size: Bimo -> the largest quant/context that fits; others -> a safe context.
  if [[ "${LLM_MODEL}" == "bimo" ]]; then
    if ! choose_fit; then
      warn "${ARTEXNX_LLM_MODEL_NAME} does not comfortably fit this host ($(_res_summary)); even ${LLM_QUANT} at ${LLM_CTX} context needs more memory."
      if _interactive; then
        echo "  1) Continue anyway (${LLM_QUANT}, ${LLM_CTX} context; expect it to be very slow or to swap)" >&2
        _test_available && echo "  2) Use the ${ARTEXNX_LLM_TEST_NAME} instead" >&2
        echo "  3) Use Claude instead" >&2
        _ask c "Select [1-3] (3): " "3"
        case "${c}" in
          1) ;;
          2) _test_available || die "test model not configured"; LLM_MODEL="test"; LLM_QUANT=""; LLM_CTX="" ;;
          *) REASONER="claude"; LLM_LOCAL=0; return 0 ;;
        esac
      fi
    fi
  fi
  [[ "${LLM_MODEL}" == "test" ]] && : "${LLM_CTX:=16384}"
  : "${LLM_CTX:=8192}"

  # llama.cpp build: NVIDIA + CUDA toolkit -> CUDA source build (offered when
  # interactive, the default when unattended); NVIDIA without the toolkit ->
  # Vulkan prebuilt (default) or install the toolkit. No NVIDIA -> CPU/Vulkan.
  if [[ -z "${LLM_BUILD}" ]]; then
    LLM_BUILD="prebuilt"
    if [[ "${RES_GPU}" == "nvidia" && "${RES_NVCC}" -eq 1 ]] && ! _interactive; then
      LLM_BUILD="source"
    elif [[ "${RES_GPU}" == "nvidia" ]] && _interactive; then
      if [[ "${RES_NVCC}" -eq 1 ]]; then
        _ask c 'NVIDIA GPU + CUDA toolkit found. Build llama.cpp from source with CUDA (faster; takes 10-30 min)? [Y/n]: ' "y"
        [[ "${c}" =~ ^[Nn] ]] || LLM_BUILD="source"
      else
        echo "NVIDIA GPU found, but no CUDA toolkit (nvcc):" >&2
        echo "  1) Download the prebuilt Vulkan llama.cpp (default)" >&2
        echo "  2) Install the CUDA toolkit (apt; Debian: needs the non-free component) and build with CUDA" >&2
        _ask c "Select [1-2] (1): " "1"
        [[ "${c}" == "2" ]] && LLM_BUILD="cuda-toolkit"
      fi
    fi
  fi
  # Checked HERE, up front: never die on a missing package half-way through the install.
  if [[ "${LLM_BUILD}" == "cuda-toolkit" ]] && ! _apt_has nvidia-cuda-toolkit; then
    die "nvidia-cuda-toolkit is not available from this host's apt sources (Debian: enable the non-free component, then apt-get update), or install CUDA yourself and use --llm-build source; --llm-build prebuilt needs neither"
  fi
  if [[ "${LLM_BUILD}" == "source" || "${LLM_BUILD}" == "cuda-toolkit" || -n "${RES_GPU}" ]]; then
    LLM_GPU_LAYERS="99"
  fi
}

confirm_plan() {   # the ONE confirmation, after every question and the full plan
  _interactive || return 0
  local c=""
  _ask c 'Proceed? [Y/n]: ' "y"
  [[ "${c}" =~ ^[Nn] ]] && { echo "Aborted; nothing was changed."; exit 0; }
  return 0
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
$( [[ "${MODE}" != "agent" && "${MODE}" != "llm" ]] && echo "  WebUI       : ${WEB_BIND}:${WEB_PORT}  (user ${WEB_USER})" )
$( [[ "${MODE}" == "all"   ]] && echo "  agent       : 127.0.0.1:${AGENT_PORT}  (local, loopback)" )
$( [[ "${MODE}" == "agent" ]] && echo "  agent bind  : 0.0.0.0:${AGENT_PORT}  (reachable by a remote harness)" )
$( [[ "${MODE}" == "web"   ]] && echo "  remote agent: ${AGENT_URL:-(kept from ${PREFIX}/config.json)}" )
$( [[ "${MODE}" != "agent" && "${MODE}" != "llm" ]] && echo "  updater     : ${UPDATER_BIN} + artexnx-update.{service,path,timer} (WebUI updates)" )
$( [[ "${MODE}" == "agent" || "${MODE}" == "all" ]] && echo "  scanner tools: ${INSTALL_TOOLS:-no}" )
$( [[ "${INSTALL_TOOLS}" == "yes" ]] && echo "  Kali repo   : $(_kali_plan)" )
PLAN
  print_llm_plan
}

print_llm_plan() {
  [[ "${MODE}" == "agent" ]] && return 0
  echo "  this host   : $(_res_summary)"
  if [[ "${MODE}" != "llm" ]]; then
    echo "  reasoner    : ${REASONER}$( [[ "${REASONER}" == "local" && "${LLM_LOCAL}" -eq 0 ]] && echo "  (remote model server ${LLM_URL:-$(_cfg_get llm_url)})" )"
    echo "  Claude CLI  : $( [[ "${WANT_CLAUDE}" == "yes" ]] && echo "install / keep" || echo "not installed" )"
  fi
  [[ "${LLM_LOCAL}" -eq 1 ]] || return 0
  local model="" build=""
  case "${LLM_MODEL}" in
    bimo) model="${ARTEXNX_LLM_MODEL_NAME} ${LLM_QUANT} (~$(_bimo_mb "${LLM_QUANT}") MB download)" ;;
    test) model="${ARTEXNX_LLM_TEST_NAME} (~${ARTEXNX_LLM_TEST_MB} MB download)" ;;
    file) model="${LLM_MODEL_FILE} (copied in)" ;;
    keep) model="keep ${LLM_MODEL_PATH:-current model}" ;;
  esac
  case "${LLM_BUILD}" in
    source)       build="build ${ARTEXNX_LLAMACPP_TAG} from source with CUDA" ;;
    cuda-toolkit) build="apt-install the CUDA toolkit, then build ${ARTEXNX_LLAMACPP_TAG} with CUDA" ;;
    *)            build="prebuilt ${ARTEXNX_LLAMACPP_TAG} ($( [[ -n "${RES_GPU}" ]] && echo vulkan || echo cpu ))" ;;
  esac
  _pinned "${ARTEXNX_LLAMACPP_TAG}" || build="NOT PINNED YET: install skipped; provide ${LLM_DIR}/bin/llama-server yourself"
  echo "  model server: ${LLM_BIND}:${LLM_PORT}  (artexnx-llm service, user ${LLM_USER}, dir ${LLM_DIR})"
  echo "  model       : ${model}, context ${LLM_CTX}$( [[ -n "${LLM_GPU_LAYERS}" ]] && echo ", GPU offload" )"
  echo "  llama.cpp   : ${build}"
  gpu_notice
}

# =============================================================================
#  shared building blocks
# =============================================================================
_apt_has() {   # $1 package — does apt have an installable candidate for it?
  local c
  c="$(apt-cache policy "$1" 2>/dev/null </dev/null | awk '/Candidate:/{print $2; exit}')"
  [[ -n "${c}" && "${c}" != "(none)" ]]
}

apt_install_avail() {   # packages… — install what this distro has; skip (and say) the rest.
  # One apt-get call for everything is all-or-nothing: a single name the distro
  # lacks (e.g. wkhtmltopdf on Debian 13) would silently install NOTHING.
  local p ok=() miss=()
  for p in "$@"; do
    if _apt_has "${p}"; then ok+=("${p}"); else miss+=("${p}"); fi
  done
  [[ ${#miss[@]} -gt 0 ]] && warn "not available from this host's apt sources, skipped: ${miss[*]}"
  [[ ${#ok[@]} -gt 0 ]] || return 0
  DEBIAN_FRONTEND=noninteractive apt-get install -y "${ok[@]}" </dev/null && return 0
  warn "apt-get could not install the set together; retrying one by one"
  for p in "${ok[@]}"; do
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${p}" </dev/null || warn "could not install ${p}"
  done
}

install_base_pkgs() {
  say "Installing base packages (apt)"
  apt-get update -y </dev/null || true
  apt_install_avail python3 python3-pip git curl "$@"
  ensure_python
}

# PDF report export: WeasyPrint is what harness/reports.py tries first and is
# packaged by Debian 12/13, Ubuntu and Kali; wkhtmltopdf (gone from Debian 13)
# only where WeasyPrint is not available.
pdf_pkg() {
  if _apt_has weasyprint; then echo weasyprint
  elif _apt_has wkhtmltopdf; then echo wkhtmltopdf
  fi
}

_as_run_user() {   # command… — run as RUN_USER. sudo when present (resets the env, as
  # before); otherwise util-linux runuser with a clean env, e.g. a Debian host
  # installed without sudo where the installer runs from `su -`.
  if command -v sudo >/dev/null 2>&1; then
    sudo -u "${RUN_USER}" "$@"
  else
    local home
    home="$(getent passwd "${RUN_USER}" | cut -d: -f6)"
    runuser -u "${RUN_USER}" -- env -i PATH=/usr/local/bin:/usr/bin:/bin \
      HOME="${home:-/}" USER="${RUN_USER}" LANG="${LANG:-C.UTF-8}" "$@"
  fi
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
  if [[ "${WANT_CLAUDE}" != "yes" ]]; then
    say "Reasoner is the local model: skipping the Claude Code CLI (re-run with --with-claude to add it)"
    CLAUDE_BIN=""; CLAUDE_DIR=""; return 0
  fi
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
# Default ffuf wordlist. Unset = seclists' common.txt if installed, else the
# copy tool-agent/install-tools.sh downloads to /usr/local/share/artexnx/wordlists/.
#ARTEXNX_WORDLIST=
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
  local llm_url="${LLM_URL}"
  [[ "${LLM_LOCAL}" -eq 1 ]] && llm_url="http://127.0.0.1:${LLM_PORT}"
  CFG_REASONER="${REASONER}" CFG_LLM_URL="${llm_url}" CFG_LLM_TOKEN="${LLM_TOKEN}" \
  python3 - "${1}/config.json" "${1}" "${2}" "${3}" <<'PYEOF'
import json, os, sys
path, prefix, url, token = sys.argv[1:5]
reasoner = os.environ.get("CFG_REASONER", "")
llm_url = os.environ.get("CFG_LLM_URL", "")
llm_token = os.environ.get("CFG_LLM_TOKEN", "")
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
if reasoner:
    cfg["reasoner"] = reasoner
if reasoner == "local":
    # a small-context local model sees less tool output per turn (full output is
    # always kept); set once so an operator's own value survives updates
    cfg.setdefault("tool_output_chars", 6000)
if llm_url:
    cfg["llm_url"] = llm_url
if llm_token:
    cfg["llm_token"] = llm_token
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PYEOF
  chown "${RUN_USER}":"${RUN_USER}" "${1}/config.json"
  chmod 600 "${1}/config.json"
}

init_db() {   # $1 prefix (idempotent; also applies schema additions on update)
  _as_run_user ARTEXNX_CONFIG="${1}/config.json" \
    python3 "${1}/scripts/init_db.py" </dev/null
}

setup_logrotate() {   # $1 prefix
  local prefix="$1" conf="${1}/logrotate.conf"
  _as_run_user python3 - "$conf" "${RUN_USER}" "$prefix" <<'PYEOF'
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
After=network-online.target$( [[ "${MODE}" == "all" ]] && echo " artexnx-agent.service" )$( [[ "${LLM_LOCAL}" -eq 1 ]] && echo " artexnx-llm.service" )
$( [[ "${MODE}" == "all" ]] && echo "Wants=artexnx-agent.service" )
$( [[ "${LLM_LOCAL}" -eq 1 ]] && echo "Wants=artexnx-llm.service" )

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

maybe_install_tools() {   # agent + all: the answer was collected up front (resolve_settings)
  local script="$1"
  if [[ "${INSTALL_TOOLS}" == "yes" ]]; then
    say "Installing the scanner toolchain"
    local args=()
    case "${KALI_REPO}" in yes) args+=(--kali-repo) ;; no) args+=(--no-kali-repo) ;; esac
    bash "${script}" "${args[@]}" </dev/null || warn "tool install reported errors; re-run ${script} later"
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
#  local model server (llama.cpp llama-server) — artexnx-llm.service
# =============================================================================
_sha_ok() { [[ -f "$1" && "$(sha256sum "$1" | awk '{print $1}')" == "${2,,}" ]]; }

_llamacpp_kind() {   # source | prebuilt-cpu | prebuilt-vulkan
  case "${LLM_BUILD}" in
    source|cuda-toolkit) echo "source" ;;
    *) [[ -n "${RES_GPU}" ]] && echo "prebuilt-vulkan" || echo "prebuilt-cpu" ;;
  esac
}

install_llama_cpp() {   # $1 bin dir — skipped when the pinned build is already installed
  local bin="$1" kind want have="" tmp
  kind="$(_llamacpp_kind)"
  want="${ARTEXNX_LLAMACPP_TAG} ${kind}"
  [[ -r "${bin}/.llamacpp-build" ]] && have="$(cat "${bin}/.llamacpp-build")"
  if [[ -x "${bin}/llama-server" && "${have}" == "${want}" ]]; then
    say "llama.cpp ${ARTEXNX_LLAMACPP_TAG} (${kind}) already installed"; return 0
  fi
  if ! _llamacpp_pinned "$( [[ "${kind}" == "source" ]] && echo source || echo "${kind#prebuilt-}" )"; then
    if [[ -x "${bin}/llama-server" ]]; then
      warn "llama.cpp is not pinned in scripts/llm-pins.conf; keeping the installed llama-server"
    else
      warn "llama.cpp is not pinned in scripts/llm-pins.conf yet, so it was NOT installed."
      warn "Put a llama-server binary (and its libraries) in ${bin}/, then: sudo systemctl restart artexnx-llm"
      LLM_BIN_MISSING=1
    fi
    return 0
  fi
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/artexnx-llama.XXXXXX")" || die "mktemp failed"
  install -d -m 0755 "${bin}"   # files are replaced in place; the directory is never deleted
  if [[ "${kind}" == "source" ]]; then
    say "Building llama.cpp ${ARTEXNX_LLAMACPP_TAG} from source with CUDA (this takes a while)"
    apt-get install -y build-essential cmake git </dev/null || die "could not install the build tools (build-essential cmake git)"
    if [[ "${LLM_BUILD}" == "cuda-toolkit" ]]; then
      apt-get install -y nvidia-cuda-toolkit </dev/null \
        || die "could not install nvidia-cuda-toolkit (Debian: it is in the non-free component); re-run with --llm-build prebuilt for the Vulkan build"
    fi
    git clone -q --depth 1 --branch "${ARTEXNX_LLAMACPP_TAG}" https://github.com/ggml-org/llama.cpp.git "${tmp}/src" </dev/null \
      || die "git clone of llama.cpp ${ARTEXNX_LLAMACPP_TAG} failed"
    PATH="/usr/local/cuda/bin:${PATH}" cmake -S "${tmp}/src" -B "${tmp}/src/build" -DGGML_CUDA=ON \
      -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DCMAKE_BUILD_TYPE=Release </dev/null \
      || die "llama.cpp cmake configure failed (is the CUDA toolkit installed? nvcc --version)"
    PATH="/usr/local/cuda/bin:${PATH}" cmake --build "${tmp}/src/build" --config Release \
      -j "${RES_CPUS}" --target llama-server </dev/null || die "llama.cpp build failed"
    install -m 0755 "${tmp}/src/build/bin/llama-server" "${bin}/llama-server"
  else
    local v="${kind#prebuilt-}" asset sha url server
    asset="ARTEXNX_LLAMACPP_ASSET_${v^^}"; asset="${!asset}"
    sha="ARTEXNX_LLAMACPP_SHA256_${v^^}"; sha="${!sha}"
    url="${ARTEXNX_LLAMACPP_BASE_URL%/}/${ARTEXNX_LLAMACPP_TAG}/${asset}"
    say "Downloading prebuilt llama.cpp ${ARTEXNX_LLAMACPP_TAG} (${v})"
    curl -fL --retry 3 -o "${tmp}/${asset}" "${url}" </dev/null || die "download failed: ${url}"
    _sha_ok "${tmp}/${asset}" "${sha}" || die "SHA-256 mismatch for ${asset}; refusing to install it"
    mkdir -p "${tmp}/x"
    case "${asset}" in
      *.zip)          unzip -q "${tmp}/${asset}" -d "${tmp}/x" </dev/null || die "could not unpack ${asset} (is unzip installed?)" ;;
      *.tar.gz|*.tgz) tar -xzf "${tmp}/${asset}" -C "${tmp}/x" || die "could not unpack ${asset}" ;;
      *)              die "unknown archive type: ${asset}" ;;
    esac
    server="$(find "${tmp}/x" -type f -name llama-server | head -n 1)"
    [[ -n "${server}" ]] || die "${asset} has no llama-server binary"
    cp -a "$(dirname "${server}")/." "${bin}/"
    chmod 0755 "${bin}/llama-server"
    [[ "${v}" == "vulkan" ]] && { apt-get install -y libvulkan1 </dev/null || warn "could not install libvulkan1"; }
  fi
  echo "${want}" > "${bin}/.llamacpp-build"
  rm -rf -- "${tmp:?}"
  LLM_CHANGED=1
}

fetch_model() {   # $1 models dir — sets LLM_MODEL_PATH; downloads (resumable) + verifies, or copies a given file
  local mdir="$1" url="" sha="" name="" mb=0 avail part
  case "${LLM_MODEL}" in
    keep)
      [[ -f "${LLM_MODEL_PATH}" ]] || die "the installed model ${LLM_MODEL_PATH:-?} is missing; re-run with --llm-test-model, --llm-model-file or --reasoner claude"
      return 0 ;;
    file)
      name="$(basename "${LLM_MODEL_FILE}")"; LLM_MODEL_PATH="${mdir}/${name}"
      if [[ "$(readlink -f "${LLM_MODEL_FILE}")" != "$(readlink -f "${LLM_MODEL_PATH}" 2>/dev/null)" ]]; then
        say "Copying ${LLM_MODEL_FILE} into ${mdir}/"
        install -m 0644 "${LLM_MODEL_FILE}" "${LLM_MODEL_PATH}" || die "could not copy the model file"
        LLM_CHANGED=1
      fi
      return 0 ;;
    test) url="${ARTEXNX_LLM_TEST_URL}"; sha="${ARTEXNX_LLM_TEST_SHA256}"
          name="${ARTEXNX_LLM_TEST_FILE}"; mb="${ARTEXNX_LLM_TEST_MB}" ;;
    bimo) name="$(_bimo_file "${LLM_QUANT}")"; sha="$(_bimo_sha "${LLM_QUANT}")"
          url="${ARTEXNX_LLM_GGUF_BASE_URL%/}/${name}"; mb="$(_bimo_mb "${LLM_QUANT}")" ;;
    *) die "no model selected" ;;
  esac
  LLM_MODEL_PATH="${mdir}/${name}"; part="${LLM_MODEL_PATH}.part"
  if _sha_ok "${LLM_MODEL_PATH}" "${sha}"; then
    say "Model ${name} already present (checksum OK)"; return 0
  fi
  if ! _sha_ok "${part}" "${sha}"; then
    avail="$(df -Pm "${mdir}" | awk 'NR==2{print $4}')"
    [[ "${avail:-0}" -gt $(( mb + 200 )) ]] || die "not enough disk in ${mdir} (${avail} MB free, ~${mb} MB needed)"
    say "Downloading the model ${name} (~${mb} MB, resumable: re-run the installer if it stops)"
    _part_total "${url}" > "${part}.total" || rm -f -- "${part}.total"
    chmod 0644 "${part}.total" 2>/dev/null || true
    curl -fL --retry 5 -C - -o "${part}" "${url}" </dev/null \
      || die "model download failed (re-run the same command to resume): ${url}"
    chmod 0644 "${part}" 2>/dev/null || true
    say "Verifying the SHA-256 of ${name}"
    _sha_ok "${part}" "${sha}" || { rm -f -- "${part}" "${part}.total"; die "SHA-256 mismatch for ${name}; deleted the download"; }
  fi
  mv -f "${part}" "${LLM_MODEL_PATH}"; chmod 0644 "${LLM_MODEL_PATH}"
  rm -f -- "${part}.total"
  LLM_CHANGED=1
}

_part_total() {   # $1 url — the download's size in bytes (for the WebUI progress bar); fails if unknown
  local n
  n="$(curl -fsIL --max-time 30 "$1" </dev/null | tr -d '\r' \
       | awk 'tolower($1)=="content-length:"{v=$2} END{print v}')"
  [[ "${n}" =~ ^[0-9]+$ && "${n}" -gt 0 ]] && echo "${n}"
}

_model_name() {   # file name of LLM_MODEL (bimo + LLM_QUANT | test) from the pins
  case "${LLM_MODEL}" in
    bimo) _bimo_file "${LLM_QUANT}" ;;
    test) echo "${ARTEXNX_LLM_TEST_FILE}" ;;
  esac
}

llm_model_action() {   # --llm-fetch-only / --llm-delete-model: touch ONE model file, nothing else
  local dir="${EXIST_LLM_DIR}" name active
  [[ "${EXIST_LLM}" -eq 1 && -n "${dir}" ]] \
    || die "no local model server on this host (artexnx-llm.service); install one first"
  [[ "${dir}" == /?*/?* && -d "${dir}/models" ]] \
    || die "refusing an unsafe model server directory: '${dir}'"
  load_pins
  case "${LLM_MODEL}" in
    bimo) _bimo_available "${LLM_QUANT}" \
            || die "the ${ARTEXNX_LLM_MODEL_NAME} ${LLM_QUANT} download is not configured (scripts/llm-pins.conf)" ;;
    test) _test_available || die "the test model download is not configured (scripts/llm-pins.conf)" ;;
  esac
  name="$(_model_name)"
  [[ -n "${name}" && "${name}" != */* && "${name}" != .* ]] || die "invalid model file name in the pins: '${name}'"
  active="$(basename "$(_unit_flag -m)")"
  if [[ "${DRYRUN}" -eq 1 ]]; then
    echo "(dry run) would ${LLM_ACTION} ${dir}/models/${name}"; return 0
  fi
  case "${LLM_ACTION}" in
    fetch)
      say "Downloading only (the model server is not changed or restarted)"
      fetch_model "${dir}/models"
      say "Model ready: ${LLM_MODEL_PATH}" ;;
    delete)
      [[ "${name}" != "${active}" ]] \
        || die "${name} is the model the server runs now; switch to another model first"
      rm -f -- "${dir}/models/${name}" "${dir}/models/${name}.part" "${dir}/models/${name}.part.total"
      say "Deleted ${dir}/models/${name} (and any partial download)" ;;
  esac
}

write_llm_service() {   # writes artexnx-llm.service; sets LLM_CHANGED when it differs
  local dir="${LLM_DIR}" extra="" unit kind=""
  [[ -r "${dir}/models/.active" ]] && kind="$(cat "${dir}/models/.active")"
  [[ "${LLM_MODEL}" != "keep" ]] && kind="${LLM_MODEL}"
  [[ "${kind}" == "bimo" ]] && extra="${ARTEXNX_LLM_EXTRA_FLAGS}"
  echo "${kind}" > "${dir}/models/.active"
  unit="[Unit]
Description=ARTEX-NX local model server (llama.cpp llama-server)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${LLM_USER}
Group=${LLM_USER}
WorkingDirectory=${dir}
Environment=LD_LIBRARY_PATH=${dir}/bin
ExecStart=${dir}/bin/llama-server -m ${LLM_MODEL_PATH} --host ${LLM_BIND} --port ${LLM_PORT} -c ${LLM_CTX} --jinja --api-key-file ${dir}/api-key --alias artexnx-local${LLM_GPU_LAYERS:+ -ngl ${LLM_GPU_LAYERS}}${extra:+ ${extra}}
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes

[Install]
WantedBy=multi-user.target"
  if [[ ! -f "${LLM_SVC}" || "$(cat "${LLM_SVC}")" != "${unit}" ]]; then
    printf '%s\n' "${unit}" > "${LLM_SVC}"
    LLM_CHANGED=1
  fi
}

setup_llm_server() {   # llama.cpp + model + key + hardened service, in ${LLM_DIR}
  gpu_notice log
  local dir="${LLM_DIR}"
  [[ "${dir}" == /?*/?* ]] || die "refusing an unsafe model server directory: '${dir}' (need an absolute path at least two levels deep)"
  say "Setting up the local model server in ${dir}"
  id -u "${LLM_USER}" >/dev/null 2>&1 \
    || useradd --system --home-dir "${dir}" --no-create-home --shell /usr/sbin/nologin "${LLM_USER}" \
    || die "could not create the ${LLM_USER} system user"
  install -d -m 0755 "${dir}" "${dir}/bin" "${dir}/models"
  install_llama_cpp "${dir}/bin"
  fetch_model "${dir}/models"
  if [[ -s "${dir}/api-key" ]]; then
    LLM_TOKEN="$(head -n 1 "${dir}/api-key")"
  else
    LLM_TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"
    printf '%s\n' "${LLM_TOKEN}" > "${dir}/api-key"
    LLM_CHANGED=1
  fi
  # (re)applied every run: copy_project's chown -R of an all-in-one prefix covers llm/ too
  chown root:"${LLM_USER}" "${dir}/api-key"; chmod 0640 "${dir}/api-key"
  write_llm_service
  systemctl daemon-reload
  systemctl enable artexnx-llm.service >/dev/null 2>&1 || true
  if [[ "${LLM_BIN_MISSING}" -eq 1 ]]; then
    warn "artexnx-llm not started (no llama-server binary yet)"
  elif [[ "${LLM_CHANGED}" -eq 1 ]] || ! systemctl is-active --quiet artexnx-llm.service; then
    systemctl restart artexnx-llm.service \
      || warn "artexnx-llm failed to start: journalctl -u artexnx-llm -n 50"
  else
    say "artexnx-llm unchanged and running (not restarted)"
  fi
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
  install -m 0644 "${SRC}/tool-agent/tool-packages.conf" "${PREFIX}/tool-packages.conf"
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
  # shellcheck disable=SC2046  # pdf_pkg prints one word or nothing
  install_base_pkgs python3-flask logrotate unzip $(pdf_pkg)
  [[ -n "$(pdf_pkg)" ]] || warn "no PDF engine package found (weasyprint / wkhtmltopdf); reports export as HTML/Markdown only"
  ensure_flask
  ensure_cli
  copy_project "${PREFIX}"
  [[ "${LLM_LOCAL}" -eq 1 ]] && setup_llm_server
  write_config "${PREFIX}" "${AGENT_URL}" "${AGENT_TOKEN}"
  init_db "${PREFIX}"
  setup_logrotate "${PREFIX}"
  write_web_service "${PREFIX}"
  setup_updater "${PREFIX}"
  start_services artexnx-web.service
  final_web_banner
}

install_all() {   # agent (loopback) + harness + WebUI on one host
  # shellcheck disable=SC2046  # pdf_pkg prints one word or nothing
  install_base_pkgs python3-flask logrotate unzip $(pdf_pkg)
  [[ -n "$(pdf_pkg)" ]] || warn "no PDF engine package found (weasyprint / wkhtmltopdf); reports export as HTML/Markdown only"
  ensure_flask
  ensure_cli
  copy_project "${PREFIX}"
  [[ "${LLM_LOCAL}" -eq 1 ]] && setup_llm_server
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

install_llm() {   # model server only: llama-server on the network, token-protected
  install_base_pkgs unzip
  say "$( [[ "${IS_UPDATE}" -eq 1 ]] && echo "Updating" || echo "Installing" ) the local model server in ${PREFIX}"
  install -d -m 0755 "${PREFIX}" "${PREFIX}/scripts"
  install -m 0755 "${SRC}/install.sh" "${PREFIX}/install.sh"
  install -m 0755 "${SRC}/uninstall.sh" "${PREFIX}/uninstall.sh"
  install -m 0644 "${SRC}/VERSION" "${PREFIX}/VERSION"
  install -m 0644 "${SRC}/scripts/llm-pins.conf" "${PREFIX}/scripts/llm-pins.conf"
  mark_installed "${PREFIX}"
  setup_llm_server
  local ip
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  cat <<EOF

============================================================
 ARTEX-NX ${ARTEXNX_VERSION} local model server is $( [[ "${IS_UPDATE}" -eq 1 ]] && echo "updated" || echo "installed" ).
   Service : systemctl status artexnx-llm   (journalctl -u artexnx-llm)
   Listen  : ${LLM_BIND}:${LLM_PORT}   model: $(basename "${LLM_MODEL_PATH}")   context: ${LLM_CTX}
   Token   : ${LLM_TOKEN}
$( [[ "${LLM_BIN_MISSING}" -eq 1 ]] && echo "   !! llama-server is not installed yet (llama.cpp not pinned): put it in ${PREFIX}/bin/" )

 Prompts sent to this server contain target data: keep the port firewalled to
 the harness host (e.g. ufw allow from <harness-ip> to any port ${LLM_PORT}).

 On the harness/web host:
   sudo ${ALLINONE_PREFIX}/install.sh --update --reasoner local \\
     --llm-url http://${ip:-<THIS_HOST_IP>}:${LLM_PORT} --llm-token ${LLM_TOKEN}

 Health check:  curl http://${ip:-<THIS_HOST_IP>}:${LLM_PORT}/health
 Update later:  sudo ${PREFIX}/install.sh --update
============================================================
EOF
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
   Reasoner      : ${REASONER:-claude}$( [[ "${LLM_LOCAL}" -eq 1 ]] && echo "  (local model server: systemctl status artexnx-llm, 127.0.0.1:${LLM_PORT})" )$( [[ "${REASONER}" == "local" && "${LLM_LOCAL}" -eq 0 ]] && echo "  (remote model server)" )
$( [[ "${LLM_BIN_MISSING}" -eq 1 ]] && echo "   !! llama-server is not installed yet (llama.cpp not pinned): put it in ${LLM_DIR}/bin/ and restart artexnx-llm" )
   Reasoning CLI : $( [[ -n "${CLAUDE_BIN:-}" ]] && echo "${CLAUDE_BIN}" || echo "not installed$( [[ "${REASONER}" == "local" ]] && echo " (local reasoner; add it with --with-claude)" || echo ": install it, then restart artexnx-web" )" )
$( [[ "${IS_UPDATE}" -eq 1 || "${WANT_CLAUDE}" != "yes" ]] || printf '%s\n' "
 ONE interactive step remains — sign the reasoning backend in ONCE as ${RUN_USER}:
     sudo -iu ${RUN_USER}      (no sudo? as root: su - ${RUN_USER})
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
  # Root check BEFORE any question, so nobody answers everything and then fails.
  if [[ "${DRYRUN}" -eq 0 && $EUID -ne 0 ]]; then
    if [[ -n "${TMP_SRC}" ]]; then
      die "run as root:  curl -fsSL https://raw.githubusercontent.com/${REPO}/${REF}/install.sh | sudo bash -s -- ${MODE:+--${MODE}}"
    fi
    die "run as root:  sudo ./install.sh ${MODE:+--${MODE}}"
  fi
  # 1) quick read-only checks  2) ALL questions  3) the plan + one "Proceed?"  4) run
  detect_existing
  if [[ -n "${LLM_ACTION}" ]]; then   # one model file only: no questions, no plan, no restarts
    llm_model_action
    return 0
  fi
  detect_resources
  select_mode
  resolve_settings
  resolve_llm
  print_plan | cat -s
  if [[ "${DRYRUN}" -eq 1 ]]; then
    echo "(dry run — nothing was changed)"
    return 0
  fi
  confirm_plan
  case "${MODE}" in
    all)   install_all ;;
    agent) install_agent ;;
    web)   install_web ;;
    llm)   install_llm ;;
    *)     die "no mode selected" ;;
  esac
}

main "$@"; exit $?
