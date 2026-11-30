#!/usr/bin/env bash
#
# ARTEX-NX uninstaller.
#
#   sudo ./uninstall.sh            # remove the application, KEEP customer data
#   sudo ./uninstall.sh --purge    # remove EVERYTHING, including customer data
#   sudo ./uninstall.sh --yes      # don't prompt for confirmation
#   sudo ./uninstall.sh --prefix /opt/artexnx
#
# Default mode removes all application files, the systemd services, the logrotate
# timer/config and the agent env — but leaves your engagement data (the database
# and every target's scans / evidence / reports) in place so you can reinstall
# and keep going. --purge deletes that too.
#
set -uo pipefail

PREFIX="${ARTEXNX_PREFIX:-/opt/artexnx}"
AGENT_PREFIX="/opt/artexnx-agent"          # split-deployment agent install
LLM_PREFIX="/opt/artexnx-llm"              # model-server-only install (--llm)
LLM_USER="artexnx-llm"
AGENT_ENV="/etc/artexnx-agent.env"
PURGE=0
ASSUME_YES=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge) PURGE=1 ;;
    --yes|-y) ASSUME_YES=1 ;;
    --prefix) shift; PREFIX="$1" ;;
    -h|--help) grep -E '^#( |$)' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1"; exit 2 ;;
  esac
  shift
done

[[ $EUID -eq 0 ]] || { echo "Please run as root: sudo ./uninstall.sh [--purge]"; exit 1; }

# Work out where the data actually lives (config may point elsewhere).
DATA_DIR="${PREFIX}/data"
if [[ -f "${PREFIX}/config.json" ]]; then
  db="$(python3 - "${PREFIX}/config.json" <<'PY' 2>/dev/null || true
import json,sys
try: print(json.load(open(sys.argv[1])).get("db_path",""))
except Exception: print("")
PY
)"
  [[ -n "$db" ]] && DATA_DIR="$(dirname "$db")"
fi

echo "============================================================"
echo " ARTEX-NX uninstall"
echo "   Install prefix : ${PREFIX}"
echo "   Data directory : ${DATA_DIR}"
if [[ $PURGE -eq 1 ]]; then
  echo "   Mode           : PURGE — removes EVERYTHING, INCLUDING customer data"
else
  echo "   Mode           : default — removes the application, KEEPS customer data"
fi
echo "============================================================"

# Downloaded local models (5-15 GB) are kept unless the operator says otherwise
# (asked here, up front; --yes keeps them; --purge removes them).
MODEL_DIRS=()
for d in "${PREFIX}/llm/models" "${LLM_PREFIX}/models"; do
  [[ -d "$d" ]] && MODEL_DIRS+=("$d")
done
KEEP_MODELS=1
[[ $PURGE -eq 1 ]] && KEEP_MODELS=0
if [[ ${#MODEL_DIRS[@]} -gt 0 && $PURGE -ne 1 ]]; then
  echo "   Local models   : ${MODEL_DIRS[*]} ($(du -sch "${MODEL_DIRS[@]}" 2>/dev/null | tail -n 1 | cut -f1))"
  if [[ $ASSUME_YES -ne 1 ]]; then
    read -r -p "Also delete the downloaded local models? [y/N] " ans
    [[ "$ans" =~ ^[Yy] ]] && KEEP_MODELS=0
  fi
fi

if [[ $ASSUME_YES -ne 1 ]]; then
  if [[ $PURGE -eq 1 ]]; then
    echo "This will PERMANENTLY DELETE all ARTEX-NX data (database, targets,"
    echo "scans, evidence, reports). This cannot be undone."
    read -r -p "Type PURGE to confirm: " ans
    [[ "$ans" == "PURGE" ]] || { echo "Aborted."; exit 1; }
  else
    read -r -p "Proceed with uninstall (keeping data)? [y/N] " ans
    [[ "$ans" =~ ^[Yy] ]] || { echo "Aborted."; exit 1; }
  fi
fi

# --- 1. services ---------------------------------------------------------------
have_systemd() { command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; }

echo "==> Stopping and removing systemd services"
if have_systemd; then
  for unit in artexnx-web.service artexnx-agent.service artexnx-llm.service \
              artexnx-logrotate.timer artexnx-logrotate.service \
              artexnx-update.path artexnx-update.timer artexnx-update.service; do
    systemctl stop "$unit" 2>/dev/null || true
    systemctl disable "$unit" 2>/dev/null || true
    rm -f "/etc/systemd/system/${unit}"
  done
  systemctl daemon-reload 2>/dev/null || true
  systemctl reset-failed 2>/dev/null || true
else
  echo "   (systemd not active here; removing any unit files directly)"
  rm -f /etc/systemd/system/artexnx-web.service \
        /etc/systemd/system/artexnx-agent.service \
        /etc/systemd/system/artexnx-llm.service \
        /etc/systemd/system/artexnx-logrotate.timer \
        /etc/systemd/system/artexnx-logrotate.service \
        /etc/systemd/system/artexnx-update.path \
        /etc/systemd/system/artexnx-update.timer \
        /etc/systemd/system/artexnx-update.service
fi

# stray foreground processes (e.g. run-all.sh). Require the python3 interpreter
# in the match so this can't hit an unrelated shell that just mentions the path.
pkill -f "python3 .*webui/app.py" 2>/dev/null || true
pkill -f "python3 .*agent_server.py" 2>/dev/null || true

# --- 2. system-level config ----------------------------------------------------
echo "==> Removing agent env + logrotate config"
rm -f "${AGENT_ENV}"
echo "==> Removing the WebUI updater"
rm -f /usr/local/sbin/artexnx-updater /etc/artexnx-update.conf /var/log/artexnx-update.log
rm -rf /var/lib/artexnx-update
if [[ -f /etc/apt/sources.list.d/artexnx-kali.sources ]]; then
  echo "==> Removing the pinned Kali repo added by install-tools.sh --kali-repo"
  rm -f /etc/apt/sources.list.d/artexnx-kali.sources /etc/apt/preferences.d/artexnx-kali.pref \
        /usr/share/keyrings/artexnx-kali-archive-keyring.gpg
  apt-get update -y </dev/null >/dev/null 2>&1 || true
  echo "   (tools already installed from it stay installed; remove them with apt if wanted)"
fi

# --- 3. files ------------------------------------------------------------------
# remove_except DIR KEEP... : delete DIR's contents except the KEEP paths (and
# DIR itself when nothing is kept). Recurses one level so DIR/llm/models can be
# kept while DIR/llm/bin goes.
remove_except() {
  local dir="$1"; shift
  [[ -d "$dir" && "$dir" == /?*/?* ]] || return 0
  local entry k keep_it inside
  shopt -s dotglob nullglob
  for entry in "$dir"/*; do
    keep_it=0; inside=0
    for k in "$@"; do
      [[ "$entry" == "$k" ]] && keep_it=1
      [[ "$k" == "$entry"/* ]] && inside=1
    done
    if [[ $keep_it -eq 1 ]]; then continue; fi
    if [[ $inside -eq 1 ]]; then remove_except "$entry" "$@"; continue; fi
    rm -rf -- "$entry"
  done
  shopt -u dotglob nullglob
  rmdir -- "$dir" 2>/dev/null || true
}

KEEP_PATHS=()
[[ $KEEP_MODELS -eq 1 ]] && KEEP_PATHS=("${MODEL_DIRS[@]}")

if [[ $PURGE -eq 1 ]]; then
  echo "==> Purging all ARTEX-NX files (including data and local models)"
  rm -rf -- "${PREFIX:?}" "${AGENT_PREFIX:?}" "${LLM_PREFIX:?}"
  userdel "${LLM_USER}" 2>/dev/null || true
  echo
  echo "ARTEX-NX fully removed. Nothing remains."
else
  echo "==> Removing application files (preserving ${DATA_DIR})"
  # remove the agent-only install entirely (it holds no customer data)
  rm -rf -- "${AGENT_PREFIX:?}"
  # model-server-only install: everything except (if kept) its models
  remove_except "${LLM_PREFIX}" "${KEEP_PATHS[@]}"
  # delete everything under the prefix EXCEPT the data directory (and kept models)
  remove_except "${PREFIX}" "${DATA_DIR}" "${KEEP_PATHS[@]}"
  userdel "${LLM_USER}" 2>/dev/null || true
  if [[ $KEEP_MODELS -eq 1 && ${#MODEL_DIRS[@]} -gt 0 ]]; then
    echo "   Local models kept (delete them yourself when no longer needed):"
    printf '     %s\n' "${MODEL_DIRS[@]}"
  fi
  echo
  echo "ARTEX-NX application removed. Your data was kept:"
  echo "   ${DATA_DIR}"
  echo "   (database + each target's scans / evidence / reports)"
  echo
  echo "To remove it too, run:  sudo ./uninstall.sh --purge"
  echo "To reinstall and keep using this data, run  ./install.sh --all  (or --web)"
  echo "with the same prefix; it will reuse the existing database."
fi
echo "============================================================"
