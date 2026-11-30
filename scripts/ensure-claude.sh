#!/usr/bin/env bash
#
# ensure-claude.sh — install / repair / locate the Claude Code CLI robustly,
# on any Linux distro. Sourced by the ARTEX-NX installers.
#
# The CLI is ARTEX-NX's reasoning backend (no API key). The common failure is
# "claude native binary not installed", which happens because the real binary
# ships only as an npm *optional* dependency: an npm install done with
# --omit=optional / --ignore-scripts (or an .npmrc that disables them) leaves a
# non-working stub. The official native installer avoids npm entirely, so we
# prefer it, and fall back to a corrected npm install, then to repairing a stub.
#
# Usage:
#   source scripts/ensure-claude.sh
#   if CLAUDE_BIN="$(ensure_claude "someuser")"; then
#       echo "claude at: $CLAUDE_BIN"
#   else
#       echo "could not install claude; see messages above"
#   fi
#
# Design notes:
#   * All progress/log output goes to STDERR. On success the ONLY thing printed
#     to STDOUT is the absolute path of a working `claude`, so the caller can do
#     CLAUDE_BIN="$(ensure_claude "$RUN_USER")".
#   * The CLI is installed for / verified as RUN_USER, because its login session
#     is per-user and the service must run as that same user.
#   * Nothing here is distro-specific.

_ec_log() { printf '    %s\n' "$*" >&2; }

# Run a command as RUN_USER with that user's environment/login profile.
# If we're already that user, run directly (avoids needing sudo).
_ec_as_user() {
    local user="$1"; shift
    if [ "$(id -un)" = "$user" ]; then
        bash -lc "$*"
    elif command -v sudo >/dev/null 2>&1; then
        sudo -u "$user" -H bash -lc "$*"
    elif [ "$(id -u)" -eq 0 ] && command -v runuser >/dev/null 2>&1; then
        # root without sudo (e.g. `su -` on a Debian box installed with a root password)
        runuser -l "$user" -s /bin/bash -c "$*"
    else
        # last resort: try su
        su - "$user" -c "$*"
    fi
}

_ec_user_home() {
    getent passwd "$1" 2>/dev/null | cut -d: -f6 || echo "/home/$1"
}

# Echo a working claude path for RUN_USER, or nothing. Tries, in order:
# a login-shell lookup, ~/.local/bin (native install), and the npm global bin.
_ec_find_working() {
    local user="$1" home cand
    home="$(_ec_user_home "$user")"
    local candidates=()
    # from the user's login PATH
    cand="$(_ec_as_user "$user" 'command -v claude 2>/dev/null' || true)"
    [ -n "$cand" ] && candidates+=("$cand")
    # native installer location
    candidates+=("$home/.local/bin/claude")
    # npm global bin
    local npmbin
    npmbin="$(_ec_as_user "$user" 'npm bin -g 2>/dev/null' || true)"
    [ -n "$npmbin" ] && candidates+=("$npmbin/claude")
    # common system locations
    candidates+=("/usr/local/bin/claude" "/usr/bin/claude")

    local seen=""
    for cand in "${candidates[@]}"; do
        [ -n "$cand" ] || continue
        case ":$seen:" in *":$cand:"*) continue;; esac
        seen="$seen:$cand"
        if [ -x "$cand" ] || _ec_as_user "$user" "command -v '$cand' >/dev/null 2>&1"; then
            _ec_claude_works "$user" "$cand" && { printf '%s\n' "$cand"; return 0; }
        fi
    done
    return 1
}

# A binary counts as working only if `--version` exits 0 AND its output does not
# contain the broken-stub message (which some stubs emit even on exit 0).
_ec_claude_works() {
    local user="$1" bin="$2" out
    out="$(_ec_as_user "$user" "'$bin' --version 2>&1")" || return 1
    printf '%s' "$out" | grep -qiE 'native binary not installed|not installed|cannot find' && return 1
    printf '%s' "$out" | grep -qE '[0-9]+\.[0-9]+' || return 1
    return 0
}

# Best-effort removal of a broken GLOBAL npm claude so it can't shadow the native
# install on PATH. Uses sudo only if present and we're not already root.
_ec_purge_broken_npm() {
    local user="$1" gbin
    command -v npm >/dev/null 2>&1 || return 0
    gbin="$(npm bin -g 2>/dev/null)/claude"
    [ -e "$gbin" ] || gbin="$(_ec_as_user "$user" 'command -v claude 2>/dev/null' || true)"
    [ -n "$gbin" ] && [ -e "$gbin" ] || return 0
    # Only purge if it is actually broken.
    if ! _ec_claude_works "$user" "$gbin"; then
        _ec_log "Removing broken npm claude ($gbin) so it can't shadow the native install..."
        if [ "$(id -un)" = "root" ]; then
            npm uninstall -g @anthropic-ai/claude-code >/dev/null 2>&1 || true
        elif command -v sudo >/dev/null 2>&1; then
            sudo npm uninstall -g @anthropic-ai/claude-code >/dev/null 2>&1 || true
        fi
        rm -f "$gbin" 2>/dev/null || true
    fi
}

# Official native installer (per-user, no npm). Distro-agnostic.
_ec_try_native() {
    local user="$1"
    command -v curl >/dev/null 2>&1 || { _ec_log "curl not available; skipping native installer"; return 1; }
    _ec_log "Installing Claude Code via the official native installer (per-user)..."
    # Not piping through root; runs as the target user so the binary lands in
    # their ~/.local and the later login is for the right account.
    if _ec_as_user "$user" 'curl -fsSL https://claude.ai/install.sh | bash' >&2; then
        return 0
    fi
    _ec_log "Native installer did not complete."
    return 1
}

# Corrected npm global install (optional deps + scripts enabled).
_ec_try_npm() {
    command -v npm >/dev/null 2>&1 || { _ec_log "npm not available; skipping npm install"; return 1; }
    _ec_log "Installing Claude Code via npm with optional deps + scripts enabled..."
    # Remove any broken global copy first (ignore errors).
    npm uninstall -g @anthropic-ai/claude-code >/dev/null 2>&1 || true
    # Global installs usually need root; run as whoever we are (installer is root
    # in the all-in-one path). Force-enable the bits that cause the stub bug.
    if npm install -g @anthropic-ai/claude-code \
            --include=optional --foreground-scripts >&2; then
        return 0
    fi
    _ec_log "npm install did not complete."
    return 1
}

# Repair a downloaded-but-not-linked install by re-running its postinstall.
# Only helps when the platform package WAS downloaded (i.e. --ignore-scripts,
# not --omit=optional). Harmless if it can't.
_ec_try_repair_stub() {
    command -v npm >/dev/null 2>&1 || return 1
    local root; root="$(npm root -g 2>/dev/null)" || return 1
    local cjs="$root/@anthropic-ai/claude-code/install.cjs"
    [ -f "$cjs" ] || return 1
    _ec_log "Found an npm install; re-running its postinstall ($cjs)..."
    node "$cjs" >&2 2>&1 || true
}

# Main entry point.
ensure_claude() {
    local user="${1:-$(id -un)}"
    local bin

    _ec_log "Ensuring the Claude Code CLI is installed for user '$user'..."

    # 1) Already working?
    if bin="$(_ec_find_working "$user")"; then
        _ec_log "Claude Code already present and working: $bin"
        printf '%s\n' "$bin"; return 0
    fi

    # 2) Native installer (preferred, distro-agnostic, dodges the npm stub bug).
    #    First purge a broken npm global so it can't shadow the native binary.
    _ec_purge_broken_npm "$user" || true
    _ec_try_native "$user" || true
    if bin="$(_ec_find_working "$user")"; then
        _ec_log "Installed (native): $bin"
        printf '%s\n' "$bin"; return 0
    fi

    # 3) Corrected npm install.
    _ec_try_npm || true
    if bin="$(_ec_find_working "$user")"; then
        _ec_log "Installed (npm): $bin"
        printf '%s\n' "$bin"; return 0
    fi

    # 4) Repair a leftover stub, then re-check.
    _ec_try_repair_stub || true
    if bin="$(_ec_find_working "$user")"; then
        _ec_log "Repaired existing install: $bin"
        printf '%s\n' "$bin"; return 0
    fi

    _ec_log "Could not install a working Claude Code CLI automatically."
    _ec_log "Install it manually (any ONE of):"
    _ec_log "  curl -fsSL https://claude.ai/install.sh | bash        # native, recommended"
    _ec_log "  npm install -g @anthropic-ai/claude-code --include=optional --foreground-scripts"
    _ec_log "Then re-run this installer, or set ARTEXNX_CLAUDE_BIN to its path."
    return 1
}
