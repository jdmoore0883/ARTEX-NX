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
- The old `install-allinone.sh` + `tool-agent/install.sh` are deprecated forwarders.
- `scripts/ensure-claude.sh`: distro-agnostic install/repair/locate of the Claude
  Code CLI (native installer first, npm fallback, stub repair). Sourced by the
  installers; fixes the "native binary not installed" npm optional-dep stub.
- `run-all.sh`: no-systemd foreground launcher.
- Invariant 6: `claude` auth is per-OS-user, so the `artexnx-web` service runs as
  the invoking user. Credentials live in the service file (mode 600).
- Run `shellcheck` on changed `.sh` files.
