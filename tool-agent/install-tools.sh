#!/usr/bin/env bash
#
# Install the scanner toolchain the tool agent exposes. Safe to re-run.
#
#   sudo bash install-tools.sh                    # install / update the tools
#   bash install-tools.sh --check-kali            # list what would need the Kali repo
#   sudo bash install-tools.sh --no-kali-repo     # never add the Kali repo
#   sudo bash install-tools.sh --kali-repo        # add it even if not needed
#   sudo bash install-tools.sh --remove-kali-repo # remove it, then exit
#
# Works on any Debian-based host (Debian, Ubuntu, Kali). Which package comes
# from where is listed in tool-packages.conf next to this script; edit that to
# add tools. Packages the distro does not have are skipped and listed at the end
# instead of failing the whole run.
#
# Kali repo (non-Kali hosts): added automatically ONLY when needed — a `kali`
# tool is neither installed nor in the host's own repos, or a `kali-fallback`
# tool is missing and Go cannot build it. It gets its signing key checked by
# fingerprint and an apt pin that blocks EVERY Kali package except the `kali` /
# `kali-fallback` ones in tool-packages.conf; nothing else on the host is
# upgraded from Kali. Re-running regenerates the pin from the .conf.
#
# The ProjectDiscovery suite and dalfox come from `go install` (needs Go 1.21+);
# with an older Go they fall back to the Kali packages when the repo is on.
#
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="${ARTEXNX_TOOL_PACKAGES:-${HERE}/tool-packages.conf}"
OS_RELEASE="${ARTEXNX_OS_RELEASE:-/etc/os-release}"
KALI_REPO="${ARTEXNX_KALI_REPO:-}"     # "" (auto: only if needed) | yes | no | remove
KALI_MIRROR="${ARTEXNX_KALI_MIRROR:-https://http.kali.org/kali}"
KALI_KEY_URL="${ARTEXNX_KALI_KEY_URL:-https://archive.kali.org/archive-keyring.gpg}"
# Kali Linux Archive Automatic Signing Key (2025). If Kali rotates its key, apt
# reports a signature error: check https://www.kali.org/blog/ and set
# ARTEXNX_KALI_KEY_FPR to the new fingerprint.
KALI_KEY_FPR="${ARTEXNX_KALI_KEY_FPR:-827C8569F2518CC677FECA1AED65462EC8D5E4C5}"
KALI_KEYRING="${ARTEXNX_KALI_KEYRING:-/usr/share/keyrings/artexnx-kali-archive-keyring.gpg}"
KALI_SOURCES="${ARTEXNX_KALI_SOURCES:-/etc/apt/sources.list.d/artexnx-kali.sources}"
KALI_PIN="${ARTEXNX_KALI_PIN:-/etc/apt/preferences.d/artexnx-kali.pref}"
# Default ffuf wordlist, for hosts without the seclists package (pinned download).
SECLISTS_WORDLIST=/usr/share/seclists/Discovery/Web-Content/common.txt
WORDLIST_DIR="${ARTEXNX_WORDLIST_DIR:-/usr/local/share/artexnx/wordlists}"
WORDLIST_URL="https://raw.githubusercontent.com/danielmiessler/SecLists/2026.2/Discovery/Web-Content/common.txt"
WORDLIST_SHA256="47fb86ca6fb3f97e5491161581900d6d99851fb16764eacddf16aa85617c956a"
GO_MIN_MINOR=21

SKIPPED=()     # "package: reason" lines for the summary

say()  { echo "==> $*"; }
warn() { echo "!! $*" >&2; }

is_kali_host() { grep -qsE '^ID=("?)kali\1$' "${OS_RELEASE}"; }

read_conf() {   # $1 source — prints "package [binary]" for that source
  [[ -r "${CONF}" ]] || { warn "missing ${CONF}"; return 1; }
  awk -v s="$1" '!/^[[:space:]]*#/ && NF >= 2 && $1 == s { print $2, $3 }' "${CONF}"
}

apt_has() {   # $1 package — has an installable candidate (respecting pins)?
  local c
  c="$(apt-cache policy "$1" 2>/dev/null | awk '/Candidate:/{print $2; exit}')"
  [[ -n "${c}" && "${c}" != "(none)" ]]
}

apt_install_each() {   # packages… — install what exists; one failure never blocks the rest
  local p ok=() out
  for p in "$@"; do
    if apt_has "${p}"; then ok+=("${p}")
    else SKIPPED+=("${p}: not available from this host's apt sources"); fi
  done
  [[ ${#ok[@]} -gt 0 ]] || return 0
  DEBIAN_FRONTEND=noninteractive apt-get install -y "${ok[@]}" </dev/null && return 0
  # the batch failed (a dependency problem somewhere) — retry one by one
  for p in "${ok[@]}"; do
    out="$(DEBIAN_FRONTEND=noninteractive apt-get install -y "${p}" </dev/null 2>&1)" \
      || SKIPPED+=("${p}: $(grep -E '^(E:| )' <<<"${out}" | grep -v '^ *$' | head -n 1 | sed 's/^ *//')")
  done
}

kali_repo_on() { [[ -f "${KALI_SOURCES}" ]]; }

write_kali_pin() {   # allow ONLY the kali/kali-fallback packages from Kali; block the rest
  local allowed
  allowed="$( { read_conf kali; read_conf kali-fallback; } | awk '{print $1}' | sort -u | tr '\n' ' ')"
  allowed="${allowed% }"
  mkdir -p "$(dirname "${KALI_PIN}")"
  {
    echo "# Managed by ARTEX-NX tool-agent/install-tools.sh — regenerated from tool-packages.conf."
    echo "# Blocks every Kali package, then allows only the listed tools. Do not edit."
    echo ""
    echo "Package: *"
    echo "Pin: release o=Kali"
    echo "Pin-Priority: -1"
    if [[ -n "${allowed}" ]]; then
      echo ""
      echo "Package: ${allowed}"
      echo "Pin: release o=Kali"
      echo "Pin-Priority: 500"
    fi
  } > "${KALI_PIN}"
  chmod 0644 "${KALI_PIN}"
}

enable_kali_repo() {
  local tmp fprs
  say "Adding the Kali repo (pinned: only the tools in $(basename "${CONF}"))"
  command -v gpg >/dev/null || apt_install_each gpg
  command -v gpg >/dev/null || { warn "gpg is required to verify the Kali key; Kali repo NOT added"; return 1; }
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/artexnx-kali.XXXXXX")" || return 1
  if ! curl -fsSL --retry 3 -o "${tmp}/key.gpg" "${KALI_KEY_URL}" </dev/null; then
    warn "could not download ${KALI_KEY_URL}; Kali repo NOT added"; rm -rf -- "${tmp:?}"; return 1
  fi
  fprs="$(gpg --show-keys --with-colons "${tmp}/key.gpg" 2>/dev/null | awk -F: '/^fpr/{print $10}')"
  if ! grep -qx "${KALI_KEY_FPR}" <<<"${fprs}"; then
    warn "the Kali key at ${KALI_KEY_URL} does not contain fingerprint ${KALI_KEY_FPR}; Kali repo NOT added"
    warn "hint: if Kali rotated its key, set ARTEXNX_KALI_KEY_FPR to the new fingerprint (see kali.org) and re-run"
    rm -rf -- "${tmp:?}"; return 1
  fi
  # keep ONLY the expected key, so apt trusts nothing else from that file
  mkdir -m 700 "${tmp}/gnupg"
  gpg --homedir "${tmp}/gnupg" --batch --quiet --import "${tmp}/key.gpg" 2>/dev/null
  mkdir -p "$(dirname "${KALI_KEYRING}")"
  gpg --homedir "${tmp}/gnupg" --batch --export "${KALI_KEY_FPR}" > "${KALI_KEYRING}"
  chmod 0644 "${KALI_KEYRING}"
  rm -rf -- "${tmp:?}"
  write_kali_pin   # pin BEFORE the source exists, so no Kali package is ever eligible unpinned
  mkdir -p "$(dirname "${KALI_SOURCES}")"
  cat > "${KALI_SOURCES}" <<EOF
# Managed by ARTEX-NX tool-agent/install-tools.sh. Only the packages allowed in
# ${KALI_PIN} can be installed from here. Remove with: install-tools.sh --remove-kali-repo
Types: deb
URIs: ${KALI_MIRROR}
Suites: kali-rolling
Components: main contrib non-free non-free-firmware
Signed-By: ${KALI_KEYRING}
EOF
  chmod 0644 "${KALI_SOURCES}"
  apt-get update -y </dev/null || warn "apt-get update reported errors (check the Kali repo: ${KALI_SOURCES})"
}

remove_kali_repo() {
  say "Removing the Kali repo, its key and its apt pin"
  rm -f -- "${KALI_SOURCES}" "${KALI_PIN}" "${KALI_KEYRING}"
  apt-get update -y </dev/null || true
  echo "   Packages already installed from Kali stay installed (remove them with apt if wanted)."
}

_minor_ok() {   # $1 version like 1.19 / 1.24.2 — at least 1.GO_MIN_MINOR?
  local maj min
  maj="$(cut -d. -f1 <<<"$1")"; min="$(cut -d. -f2 <<<"$1")"
  [[ "${maj}" =~ ^[0-9]+$ && "${min}" =~ ^[0-9]+$ ]] || return 1
  [[ "${maj}" -gt 1 || "${min}" -ge "${GO_MIN_MINOR}" ]]
}

go_will_work() {   # Go is usable now, or the distro's golang-go will be new enough
  local v
  if command -v go >/dev/null; then
    v="$(go env GOVERSION 2>/dev/null)"; _minor_ok "${v#go}" && return 0
  fi
  v="$(apt-cache policy golang-go 2>/dev/null | awk '/Candidate:/{print $2; exit}')"
  v="${v#*:}"                                   # drop the epoch: 2:1.24~2 -> 1.24~2
  _minor_ok "${v%%[~+-]*}"
}

dpkg_installed() { dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q 'install ok installed'; }

kali_needed() {   # prints "package: reason" for each tool only the Kali repo can provide
  is_kali_host && return 0
  local p b
  while read -r p _; do
    [[ -n "${p}" ]] || continue
    dpkg_installed "${p}" || apt_has "${p}" || echo "${p}: not in this host's repos"
  done < <(read_conf kali)
  go_will_work && return 0
  while read -r p b; do
    [[ -n "${p}" ]] || continue
    command -v "${b:-$p}" >/dev/null || dpkg_installed "${p}" || apt_has "${p}" \
      || echo "${p}: Go is too old/missing to build it (needs 1.${GO_MIN_MINOR}+)"
  done < <(read_conf kali-fallback)
  return 0
}

go_ok() {   # Go present and new enough for `go install …@latest`
  command -v go >/dev/null || return 1
  local v minor
  v="$(go env GOVERSION 2>/dev/null)"; v="${v#go}"
  minor="$(cut -d. -f2 <<<"${v}")"
  [[ "$(cut -d. -f1 <<<"${v}")" -gt 1 || "${minor:-0}" -ge "${GO_MIN_MINOR}" ]] && return 0
  warn "Go ${v} is too old for the ProjectDiscovery tools (needs 1.${GO_MIN_MINOR}+); skipping go install"
  return 1
}

ensure_wordlist() {   # the agent's default ffuf wordlist, when seclists is not installed
  local f="${WORDLIST_DIR}/common.txt" tmp
  [[ -f "${SECLISTS_WORDLIST}" || -f "${f}" ]] && return 0
  say "seclists is not installed: downloading the default ffuf wordlist (SecLists common.txt, pinned)"
  mkdir -p "${WORDLIST_DIR}"
  tmp="${f}.part"
  if curl -fsSL --retry 3 -o "${tmp}" "${WORDLIST_URL}" </dev/null \
     && [[ "$(sha256sum "${tmp}" | awk '{print $1}')" == "${WORDLIST_SHA256}" ]]; then
    chmod 0644 "${tmp}" && mv -f -- "${tmp}" "${f}"
    echo "   ${f}"
  else
    rm -f -- "${tmp}"
    SKIPPED+=("wordlist: download or SHA-256 check failed (${WORDLIST_URL}); set ARTEXNX_WORDLIST in /etc/artexnx-agent.env")
  fi
}

main() {
  local p b kali_ok=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --kali-repo)        KALI_REPO="yes" ;;
      --no-kali-repo)     KALI_REPO="no" ;;
      --remove-kali-repo) KALI_REPO="remove" ;;
      --check-kali)       kali_needed; return 0 ;;   # read-only; no root needed
      -h|--help)          sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; return 0 ;;
      *) warn "unknown option: $1"; return 2 ;;
    esac
    shift
  done
  [[ $EUID -eq 0 ]] || { warn "run as root: sudo bash $0"; return 1; }
  if [[ "${KALI_REPO}" == "remove" ]]; then remove_kali_repo; return 0; fi

  say "apt sources"
  apt-get update -y </dev/null || true
  local need=""
  if is_kali_host; then
    kali_ok=1
    [[ "${KALI_REPO}" == "yes" ]] && echo "   (this host is Kali: its own repos already provide the Kali tools)"
  elif kali_repo_on; then
    write_kali_pin; apt-get update -y </dev/null || true   # pick up tool-packages.conf changes
    kali_ok=1
  elif [[ "${KALI_REPO}" == "yes" ]]; then
    enable_kali_repo && kali_ok=1
  elif [[ "${KALI_REPO}" != "no" ]]; then
    need="$(kali_needed)"
    if [[ -n "${need}" ]]; then
      say "Only the Kali repo provides:"
      sed 's/^/     /' <<<"${need}"
      enable_kali_repo && kali_ok=1
    else
      echo "   Kali repo not needed: every tool is installed or in this host's repos"
    fi
  fi

  say "apt packages"
  # shellcheck disable=SC2046  # one package name per word
  apt_install_each $(read_conf apt | awk '{print $1}')
  # gh (GitHub CLI) powers the `github-dork` tool. It needs a token to search code:
  #   GH_TOKEN=... (or GITHUB_TOKEN) in the agent's environment (/etc/artexnx-agent.env)

  say "Kali packages"
  while read -r p _; do
    [[ -n "${p}" ]] || continue
    if [[ "${kali_ok}" -eq 1 ]] || apt_has "${p}"; then apt_install_each "${p}"
    else SKIPPED+=("${p}: only in the Kali repo (not added; re-run without --no-kali-repo)"); fi
  done < <(read_conf kali)
  if is_kali_host; then
    # shellcheck disable=SC2046
    apt_install_each $(read_conf kali-host | awk '{print $1}')
  fi

  # ProjectDiscovery + others via Go (httpx, nuclei, katana, subfinder, dalfox)
  if go_ok; then
    export GOBIN=/usr/local/bin
    say "go install projectdiscovery + dalfox (this can take a few minutes)"
    go install github.com/projectdiscovery/httpx/cmd/httpx@latest        || true
    go install github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest   || true
    go install github.com/projectdiscovery/katana/cmd/katana@latest      || true
    go install github.com/projectdiscovery/subfinder/v2/cmd/subfinder@latest || true
    go install github.com/hahwul/dalfox/v2@latest                        || true
  fi

  # Kali packages for whatever Go could not provide
  while read -r p b; do
    [[ -n "${p}" ]] || continue
    command -v "${b:-$p}" >/dev/null && continue
    if [[ "${kali_ok}" -eq 1 ]] || apt_has "${p}"; then apt_install_each "${p}"
    else SKIPPED+=("${p}: Go could not build it and the Kali repo was not added"); fi
  done < <(read_conf kali-fallback)

  if command -v nuclei >/dev/null; then
    say "updating nuclei templates"
    nuclei -update-templates >/dev/null 2>&1 || true
  fi

  ensure_wordlist

  echo
  say "installed tool check:"
  for t in nmap httpx nuclei katana ffuf dalfox sqlmap subfinder whatweb nikto curl; do
    if command -v "$t" >/dev/null; then echo "  [ok]   $t"; else echo "  [MISS] $t"; fi
  done
  if [[ ${#SKIPPED[@]} -gt 0 ]]; then
    echo
    say "skipped:"
    printf '  - %s\n' "${SKIPPED[@]}"
  fi
  echo
  echo "Restart the agent so /health reflects the new tools:"
  echo "  sudo systemctl restart artexnx-agent"
  return 0
}

# Sourcing this file (tests) defines the functions only.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; exit $?; fi
