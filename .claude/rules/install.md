---
paths:
  - "install.sh"
  - "run-all.sh"
  - "scripts/*.sh"
  - "tool-agent/*.sh"
---

# Installers & launchers

- `install.sh` is THE unified installer. Modes: `--all` (agent+web on one box,
  loopback agent, two systemd services), `--agent` (tools host only, bind
  0.0.0.0), `--web` (harness+WebUI pointing at a remote `--agent-url` /
  `--agent-token`). No flags -> interactive menu. `--dry-run` prints the plan.
- **curl | bash safe** (0.24): the script is ONLY function definitions plus
  `main "$@"; exit $?` on the last line. Keep it that way: no top-level commands
  except simple assignments, or a pipe can run half a script. Children get
  `</dev/null`, and prompts read `/dev/tty`. `resolve_source` uses the local tree
  when run from a checkout; otherwise (piped, an installed copy marked by
  `.artexnx-installed`, or `--fetch`) it downloads `github.com/<repo>/archive/<ref>.tar.gz`
  (`--repo/--ref`, default `main`).
- **Re-run == update**: `detect_existing` reads the systemd units, and
  `resolve_settings` fills unset options from the existing install before the
  defaults. `write_config` MERGES into config.json, `write_agent_env` keeps the
  token, and `start_services` RESTARTS (not `enable --now`, which leaves old code
  running). Never regenerate a password or reset bind on update.
- **WebUI updater** (`setup_updater`, all/web modes): installs
  `scripts/artexnx-updater.py` as root-owned `/usr/local/sbin/artexnx-updater`,
  writes `/etc/artexnx-update.conf` (REPO, REF via `installed_ref`, PREFIX,
  REQUEST_DIR=`<prefix>/data/update`), and the `artexnx-update.{service,path,timer}`
  units. `start_services` must never restart `artexnx-update.service` (it is
  what runs install.sh during a WebUI update). uninstall.sh removes it all.
- The old `install-allinone.sh` + `tool-agent/install.sh` are deprecated forwarders.
- `scripts/ensure-claude.sh`: distro-agnostic install/repair/locate of the Claude
  Code CLI (native installer first, npm fallback, stub repair). Sourced by the
  installers; fixes the "native binary not installed" npm optional-dep stub.
- `run-all.sh`: no-systemd foreground launcher.
- Invariant 6: `claude` auth is per-OS-user, so the `artexnx-web` service runs as
  the invoking user. Credentials live in the service file (mode 600).
- **Python 3.11+** (stdlib `tomllib`): `install_base_pkgs` calls `ensure_python`, which
  checks `/usr/bin/python3` (what the units' `ExecStart` runs) against `MIN_PYTHON`
  and dies otherwise. Keep `MIN_PYTHON`, `ruff.toml` `target-version` and
  docs/INSTALL.md in sync.
- Run `shellcheck` on changed `.sh` files.
