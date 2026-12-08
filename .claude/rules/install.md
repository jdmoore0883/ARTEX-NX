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
  `--agent-token`), `--llm` (model server only: llama-server on 0.0.0.0 +
  token). No flags -> interactive menu. `--dry-run` prints the plan.
- **UX RULE: ALL questions first, then ALL work.** `main`: quick read-only checks
  (`detect_existing`, `detect_resources`) -> every question (`select_mode`,
  `resolve_settings`, `resolve_llm`) -> `print_plan` -> ONE `confirm_plan` ->
  install with NO further prompts. Conflicts (e.g. a model that does not fit)
  are asked in `resolve_llm*`, never mid-run. Use `_interactive` / `_ask`.
  Updates and the WebUI updater (no tty) never prompt.
- **Local model server** (`setup_llm_server`, all/web with reasoner=local, and
  `--llm`): `artexnx-llm.service` (system user `artexnx-llm`, hardened unit,
  `--api-key-file <dir>/api-key`), llama.cpp in `<dir>/bin` (prebuilt CPU/Vulkan
  or CUDA source build), models in `<dir>/models`. `<dir>` = `<prefix>/llm`
  (all/web) or `/opt/artexnx-llm` (`--llm`). Every download is pinned (tag/URL +
  SHA-256) in `scripts/llm-pins.conf`; values starting `__REPLACE_ME_` are refused.
  Re-runs skip llama.cpp/model work unless pins or choices changed, and restart
  `artexnx-llm` only when something changed. Never `rm -rf` a variable path that
  could be empty; replace files in place (`install`, `cp -a`).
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
  A request may carry `llm_model` (only `test`|`bimo`, validated as a str in
  `read_request`) and, with `bimo`, `llm_quant` (Q4_0|Q4_K_M|Q5_K_M|Q8_0); the
  updater appends FIXED flags from `LLM_MODEL_FLAGS` / `LLM_QUANT_FLAGS`.
  `llm_action` (download|delete, 0.52.0; needs test, or bimo WITH a size) maps
  to `--llm-fetch-only` / `--llm-delete-model` (`LLM_ACTION_FLAGS`, no
  `--reasoner`): `main` runs `llm_model_action` right after `detect_existing`
  and returns, so ONE model file changes, no code is installed and nothing
  restarts; delete refuses the unit's active `-m` file. `fetch_model` writes
  `<file>.part.total` (bytes, from a HEAD) for the WebUI progress bar.
  `--llm-quant` implies `--llm-model bimo`. `choose_fit`'s auto order is
  mirrored in webui/app.py `_LLM_FIT_AUTO`: change both together. Never
  pass request content to install.sh any other way: the request dir is
  writable by the unprivileged WebUI user.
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
- **Debian-safe apt**: never one `apt-get install` for a list of names that may
  not all exist (it installs NOTHING if one is missing). Use `apt_install_avail`
  (install.sh) / `apt_install_each` (install-tools.sh). PDF engine: `pdf_pkg`
  (weasyprint, else wkhtmltopdf). Run-as-user steps use `_as_run_user` (sudo, else
  runuser). Kali repo: added ONLY when needed — `resolve_settings` runs
  `install-tools.sh --check-kali` (read-only) when tools are installed on a
  non-Kali host; needed -> offered (interactive, default yes) / added (unattended);
  `--kali-repo` / `--no-kali-repo` override. `gpu_notice` states the 4 NVIDIA/CUDA
  cases in the plan, and at model-server setup also to the journal
  (`logger -t artexnx-install`). Unattended + NVIDIA + nvcc -> CUDA source build.
- Run `shellcheck` on changed `.sh` files.
