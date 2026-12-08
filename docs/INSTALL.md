# ARTEX-NX — Installation

ARTEX-NX is designed to run **entirely on one remotely-accessible tools host**: the
tool-execution agent, the harness, and the WebUI all live there. That is the
recommended deployment and the one documented first below. A split deployment
(harness on your laptop, agent on the tools host) is still supported — see
[Appendix B](#appendix-b--split-deployment).

> ⚠️ **Authorized testing only.** This runs live offensive tooling. Point it only
> at systems you are authorized to test.

---

## Prerequisites (the tools host)

| Requirement | Why | Install |
|-------------|-----|---------|
| **A Debian-based Linux** (Debian 12/13, Ubuntu 24.04+, Kali) | runs everything | see [Debian notes](#debian-and-other-non-kali-hosts) |
| **Python 3.11+** | harness, agent, WebUI (uses stdlib `tomllib`; the installer checks `/usr/bin/python3` and stops if it is older) | `apt install python3 python3-pip` — current Kali, Debian 12+ and Ubuntu 24.04+ ship 3.11+ |
| **Flask 2.2+** | WebUI | `apt install python3-flask` (installer handles it; Debian 12's 2.2 is fine) |
| **Node.js + npm** | to install the Claude Code CLI | `apt install nodejs npm` |
| **Claude Code CLI** | the **reasoning backend** — drives the agents with no API key, using your Claude subscription | **the installer installs this for you** (official native installer, with npm fallback); or manually `curl -fsSL https://claude.ai/install.sh \| bash` |
| **systemd** | runs the services (standard on Debian, Ubuntu, Kali) | — |
| **logrotate** | daily rotation + compression of the app log | installer runs `apt install logrotate` |
| **WeasyPrint** (optional) | PDF report export | installer runs `apt install weasyprint` (wkhtmltopdf only where WeasyPrint is not packaged; headless Chromium also works) |
| scanner toolchain (nmap, httpx, nuclei, ffuf, sqlmap, …) | the worker's tools | `tool-agent/install-tools.sh` (sources: `tool-agent/tool-packages.conf`) |
| **passt** (`pasta`) + **wireshark-common** (`editcap`) | per-command packet capture (0.48.0) | installed with the toolchain; needs unprivileged user namespaces (on by default on Debian, Ubuntu, Kali) |

### Packet capture on the tools host

Each command runs in its own unprivileged network namespace (`pasta`, from the
`passt` package) and its traffic comes back to the main server with the
result: a pcap, the TLS session keys, and a copy with the keys built in. The
agent stays a normal user. Check it as the agent's user with
`pasta --config-net -- true`; the agent's `/health` reports `capture`. Turn it
off on one agent with `ARTEXNX_CAPTURE=0`; cap what the agent will keep per
command with `ARTEXNX_PCAP_MAX_MB` (default 200). In Settings, the operator sets
on/off and the per-command cap (default 50 MB).

Inside the namespace the tool sees uid 0, so nmap uses SYN scans by default.
pasta re-originates each connection from the tools host, so the pcap shows the
tool's side of the traffic (TTLs, sequence numbers and spoofing options differ
from the wire), and a connect scan (`-sT`) reports closed ports as filtered.
A tools host can't target its own IP from inside the namespace.

If `/health` says capture is unavailable, the reason is in it. On Ubuntu 23.10+
unprivileged user namespaces are restricted by AppArmor
(`kernel.apparmor_restrict_unprivileged_userns`); the `passt` package ships a
profile that allows pasta. Commands still run without a capture.

### Debian and other non-Kali hosts

Everything installs on plain Debian/Ubuntu. Differences from Kali:

- **sudo**: a Debian install with a root password has no `sudo`. Either add it
  (`su -`, `apt install sudo`, `usermod -aG sudo <you>`, log in again) or run the
  installer from a root shell (`su -`); it falls back to `runuser` for the
  steps it runs as your user.
- **Missing packages are skipped, not fatal.** The installers check each apt
  package and list what this distro does not have.
- **Kali repo, only when needed.** When the toolchain is installed on a non-Kali
  host, the installer checks whether any tool can ONLY come from Kali (e.g. nikto,
  which Debian keeps in `non-free`; or nuclei/katana/subfinder/dalfox when Go is
  too old to build them). Nothing needed: no Kali repo. Needed: an interactive
  install lists the tools and offers it (default yes); an unattended install
  (`--yes`) adds it. It is **pinned**: every Kali package is blocked except the
  `kali` / `kali-fallback` entries in `tool-agent/tool-packages.conf`, so nothing
  else on the host is upgraded from Kali, and the Kali signing key is checked by
  fingerprint. See what it would need: `bash tool-agent/install-tools.sh --check-kali`.
  Overrides: `--no-kali-repo` (never) / `--kali-repo` (always). Add a tool later
  with one line in that file and re-run `install-tools.sh`. Remove the repo:
  `sudo bash install-tools.sh --remove-kali-repo` (uninstall.sh also removes it).
- **seclists on non-Kali hosts**: Kali's package depends on `kali-defaults` (Kali's
  system-wide settings), so it is installed on Kali hosts only (`kali-host`). `install-tools.sh` then
  downloads just the default ffuf wordlist (SecLists `common.txt`, pinned by
  SHA-256) to `/usr/local/share/artexnx/wordlists/`, which the agent uses
  automatically. Point `ARTEXNX_WORDLIST` at any other list if you want one.
- **Go tools** (httpx, nuclei, katana, subfinder, dalfox) need Go 1.21+. Debian 12
  ships 1.19, so there they come from the Kali packages (the repo is then needed)
  or from a newer Go you install yourself. httpx has no Kali fallback.
- **GPU / CUDA** (local model only): the plan says which case applies — no NVIDIA
  GPU (CUDA not needed); NVIDIA GPU without a driver; NVIDIA GPU + driver without
  the CUDA toolkit; or CUDA available. Unattended installs use CUDA (source build)
  when GPU, driver and toolkit are all present; otherwise they carry on without it
  (Vulkan/CPU build) and log why to the system journal
  (`journalctl -t artexnx-install`). NVIDIA drivers and the CUDA toolkit are in
  Debian's `non-free` component, which is off by default; installing them is up
  to you.

### Choosing / signing into the reasoning backend

The harness runs one reasoning command per turn and expects a JSON decision back.
By default that command is the **Claude Code CLI** (`claude -p`), which uses your
Claude **subscription** login — **no API key, no per-token billing**. You must
sign in once, interactively, as the user the services run as.

You have three practical ways to get that login onto a (possibly headless) tools host:

1. **Claude Code CLI over SSH (lightest, recommended for a server).**
   `claude` opens a browser-based login; on a headless box, forward the port it
   prints, complete the login in your laptop's browser, done. Nothing else needed.

2. **VS Code + the Claude Code / Claude Dev extension (nice if you edit on the box).**
   Install [VS Code](https://code.visualstudio.com/) (or use Remote-SSH from your
   laptop into the tools host) and the Claude Code extension; signing in there
   establishes the same CLI session. Good if you also want to tweak templates and
   prompts in an editor.

3. **Claude Desktop app (if the tools host has a desktop/GUI).**
   Install the Claude desktop app, sign in, and install the bundled Claude Code
   CLI from it. Best when you're working at the tools host directly rather than
   over SSH.

All three end in the same place: a signed-in `claude` CLI the harness can call.
If you'd rather run a **fully local model** instead, skip the Claude login and use
`"reasoner": "local"` with a llama.cpp `llama-server` — see
[USAGE.md](USAGE.md#reasoning-backend).

---

## A. All-in-one install (recommended)

One command, with no checkout needed. The installer downloads the source itself:

```bash
curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --all
# interactive menu instead:   curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash
# a branch or tag:            ... | sudo bash -s -- --all --ref dev     (or --ref v0.24.0)
# preview only:               ... | bash -s -- --all --dry-run
```

From a checkout it works the same way and uses the local tree:
`sudo ./install.sh --all`. You can always read the script before running it:
`curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh -o install.sh; less install.sh; sudo bash install.sh --all`.

### What the installer asks (all up front)

After a few quick read-only checks (RAM, disk, GPU, an existing install), the
installer asks **every** question first: the mode, the reasoner, the local model,
the llama.cpp build, the scanner toolchain, and the optional GitHub token. It
then prints the full plan and asks **one** `Proceed? [Y/n]`. After that it runs
to the end with no more prompts. `--yes` takes every default, and `--dry-run`
prints the plan.

### Choosing the reasoner: Claude or a local model

| Host RAM | Default (you can always choose the other) |
|---|---|
| 8 GB or less | **Claude** (the `claude` CLI on your subscription) |
| more than 8 GB | **Local model** on this host (llama.cpp `llama-server`, Bimo-7B-CyberAgent) |

The default local model is **Bimo-7B-CyberAgent**
([upstream model card](https://huggingface.co/iBimo-o/Bimo-7B-CyberAgent),
Apache-2.0), a 7B security-tuned model trained for tool calling. It is much smaller
than Claude, and its own card warns that it can invent CVEs, versions and flags.
ARTEX-NX's scope gate, tool allowlist, flag checks and retester apply to it as to
any reasoner. You may also want **Settings → Tasks → Approve each tool call**,
or Claude as the planner with local workers (Settings → Reasoner).

With the local model, the installer adds an `artexnx-llm` service. It runs as
its own locked-down system user, listens on `127.0.0.1:8798`, and needs a bearer
token from `<prefix>/llm/api-key`. The installer:
- picks the largest quantization and context that fit your RAM (or NVIDIA VRAM):
  Q4_K_M, Q5_K_M or Q8_0, at 8k/16k/32k context. `--llm-quant Q` fixes the size
  instead (Q4_0 too, once pinned; never picked automatically). Sizes can also
  be downloaded, switched or deleted in **Settings → Reasoner → Local model on
  this host**;
- downloads and SHA-256-verifies the model. The download is resumable: re-run the
  installer if it stops;
- installs llama.cpp. With an NVIDIA GPU and the CUDA toolkit it offers a
  **source build with CUDA**. With an NVIDIA GPU but no toolkit it defaults to the
  **prebuilt Vulkan** build, or can install the toolkit and build. Otherwise it
  uses the prebuilt CPU (or Vulkan) build. The plan says plainly when no NVIDIA
  GPU, driver or CUDA toolkit was found (none is needed for the CPU/Vulkan builds).

The Claude CLI is then optional (`--with-claude`). It is only needed for
**Settings → Reasoner → Fall back to Claude** or for a Claude planner.

```bash
sudo ./install.sh --all --reasoner local                    # Bimo-7B, sized for this host
sudo ./install.sh --all --reasoner local --llm-test-model   # tiny TEST model (small boxes)
sudo ./install.sh --all --reasoner local --llm-model-file ~/models/my.gguf
sudo ./install.sh --update --reasoner local                 # switch an existing install
sudo ./install.sh --update --llm-quant Q4_K_M               # switch Bimo's size (faster on CPU)
sudo ./install.sh --llm-fetch-only --llm-quant Q8_0         # only download a size (no restart)
sudo ./install.sh --llm-delete-model --llm-quant Q8_0       # delete a downloaded size (not the active one)
```

> **Status:** every download is pinned (exact version + SHA-256) in
> `scripts/llm-pins.conf`: llama.cpp (`b12374`, CPU and Vulkan builds), the
> Bimo-7B-CyberAgent GGUF (Q4_K_M ~4.5 GB, Q5_K_M ~5.2 GB, Q8_0 ~7.7 GB; the
> installer picks the one that fits) and the TEST model (Qwen2.5-0.5B-Instruct
> Q4_K_M, Apache-2.0). The reasoner talks to the model in `json_schema` format by
> default (see `llm_format` in docs/USAGE.md); keep it with `--llm-model-file`
> unless your model's chat template renders `tools`.

**Model server on another host** (`--llm`): the server listens on the network
and is protected by its token. Prompts carry target data, so firewall the port
to the harness host:

```bash
sudo ./install.sh --llm                       # on the GPU/model host; prints URL + token
sudo ./install.sh --update --reasoner local --llm-url http://<model-host>:8798 --llm-token <token>
```

### Updating

Run the **same one-liner again**, or use the copy the installer leaves in the
install folder:

```bash
curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash        # detects the install and updates it
sudo /opt/artexnx/install.sh --update        # same thing; always downloads fresh code
sudo /opt/artexnx/install.sh --update --ref dev
```

An update replaces the code and restarts the services. It **keeps**:

- `config.json`. New default keys are added; your values are never overwritten.
- The database. `init_db` applies schema additions.
- The agent token in `/etc/artexnx-agent.env`.
- The WebUI bind, port, username, password and theme.
- The run user.

A flag you pass (e.g. `--bind`, `--password`) overrides the kept value. Code is
copied over the old tree rather than wiped, so custom themes, custom bounty
importers and playbooks survive. The `artexnx-web` unit file is regenerated,
so put any extra environment you add by hand in a drop-in
(`sudo systemctl edit artexnx-web`), not in the unit itself. The scanner
toolchain is not re-run on update unless you pass `--tools`.

### Updating from the WebUI (Settings → Updates)

All-in-one and web installs can also update from the browser. **Settings →
Software updates** shows the running version, the branch it was installed
from, and — after **Check for updates** — every branch of the repo with the
version on it (newer / current / older). `main` and `dev` are listed first;
any other branch (an `alpha` or `beta`, say) appears automatically. Pick a
branch, then **Apply now** or **Schedule** a date/time (your browser's time
zone). A pending schedule can be cancelled. Running/queued tasks block
"apply now" unless you tick the box to interrupt them. With **Settings → Tasks →
Resume tasks after a restart** on (the default), the running task and the queue
are re-queued in the same order once the service is back, and continue where
they stopped. With it off, restart them yourself. `ARTEXNX_AUTO_RESUME=0` or `1`
in the `artexnx-web` service environment overrides the setting.

How it works: the WebUI runs unprivileged, so it only writes a request file to
`<prefix>/data/update/request.json`. The installer sets up a root-owned
updater that does the work:

| Piece | Role |
|---|---|
| `/usr/local/sbin/artexnx-updater` | downloads `github.com/<repo>/archive/refs/heads/<branch>.tar.gz` and runs that tree's `install.sh --update` (same as above: settings kept, services restarted) |
| `artexnx-update.path` | starts it the moment a request is written ("apply now") |
| `artexnx-update.timer` | starts it every minute, so a scheduled request runs within a minute of its time |
| `/etc/artexnx-update.conf` | repo, installed branch, prefix (written by `install.sh`; the repo is never taken from the request) |
| `/var/lib/artexnx-update/status.json` | last/current result + history, shown in the WebUI |
| `/var/log/artexnx-update.log` | full installer output (root-only: it contains the WebUI password) |

The updater never runs code from the install folder (the run user can write
there), only from the freshly downloaded tree, and it accepts only a strictly
validated branch name and a time from the request file. In web mode the
remote tool agent is not updated; update it on its own host. Installs made
before 0.27.0 get the updater the next time you run the installer. Diagnose a
failed update with `sudo tail -n 100 /var/log/artexnx-update.log` or
`journalctl -u artexnx-update`.

> **One unified installer.** `install.sh` has three modes — `--all` (this
> section), `--agent` (tools host only, §C), and `--web` (harness + WebUI pointing
> at a remote agent). Run it with no flags for an interactive menu, or add
> `--dry-run` to preview the plan without changing anything. (The old
> `install-allinone.sh` and `tool-agent/install.sh` remain as thin forwarders and
> can be deleted.)

The `--all` script:

- installs prerequisites (python, flask, node, Claude Code CLI),
- copies the project to **`/opt/artexnx`**,
- generates an agent **token** and writes `/etc/artexnx-agent.env` (agent bound to
  **127.0.0.1** — nothing tool-related is exposed to the network),
- writes `/opt/artexnx/config.json` (harness + CLI, pointing at the loopback agent),
- initialises the database at `/opt/artexnx/data/artexnx.db`,
- installs **logrotate**, writes `/opt/artexnx/logrotate.conf` (daily, compress,
  keep 14 days), and sets up a daily `artexnx-logrotate.timer`,
- installs and starts the **systemd** units:
  - `artexnx-agent` — the tool-execution agent (loopback only),
  - `artexnx-web` — the harness + WebUI,
  - `artexnx-logrotate.timer` — daily log rotation.

Then do the **one interactive step** — sign in the reasoning backend as the run user:

```bash
sudo -iu <run-user>        # the user the installer chose (your login user)
claude                     # complete the login in the browser, then /exit
exit
sudo systemctl restart artexnx-web
```

Install the scanner toolchain:

```bash
sudo /opt/artexnx/tool-agent/install-tools.sh   # adds the pinned Kali repo only if a tool needs it
sudo systemctl restart artexnx-agent
```

Check everything:

```bash
systemctl status artexnx-agent artexnx-web
curl -s -H "Authorization: Bearer $(sudo grep TOKEN /etc/artexnx-agent.env | cut -d= -f2)" \
     http://127.0.0.1:8799/health
```

### WebUI binding and authentication

The WebUI is controlled by three environment variables, read at install time and
baked into the `artexnx-web` service:

| Variable | Default | Meaning |
|----------|---------|---------|
| `ARTEXNX_WEB_BIND` | `127.0.0.1` | interface to listen on. `127.0.0.1` = loopback only (reach via SSH tunnel). `0.0.0.0` = all interfaces (remotely accessible). |
| `ARTEXNX_WEB_PORT` | `8787` | port |
| `ARTEXNX_WEB_USER` | `operator` | HTTP Basic Auth username |
| `ARTEXNX_WEB_PASSWORD` | *(unset)* | HTTP Basic Auth password |

**Auth rules (enforced by the app, not just docs):**

- **Loopback + no password** → auth is off (local-dev convenience).
- **A password is set** (any bind) → Basic Auth is required.
- **Off-loopback (`0.0.0.0`) + no password** → the app **refuses to start**, so you
  can never accidentally expose an unauthenticated control panel.

**Option 1 — loopback (default), reach over SSH tunnel:**

```bash
sudo ./install.sh --all
# from your laptop:
ssh -N -L 8787:127.0.0.1:8787 user@host
# open http://127.0.0.1:8787
```

**Option 2 — direct bind on a lab network, with authentication (your case):**

```bash
# supply your own password (flags or the matching ARTEXNX_* env vars both work):
sudo ./install.sh --all --bind 0.0.0.0 --user operator --password 'choose-a-strong-one'

# ...or let the installer generate one — it prints it at the end:
sudo ./install.sh --all --bind 0.0.0.0
```

The installer prints the final binding and the username/password, and also stores
them in the service file `/etc/systemd/system/artexnx-web.service` (mode 600).
Then open `http://<host-ip>:8787` and log in. Firewall the port to trusted source
IPs as well; the Basic Auth gate is a guard, not a substitute for network control.
For internet exposure, terminate TLS and add auth **upstream** (reverse proxy / VPN)
rather than putting this app directly on a public interface.

**Change the binding** on an existing install:

```bash
sudo systemctl edit --full artexnx-web      # edit the ARTEXNX_WEB_BIND line
sudo systemctl restart artexnx-web
```

**Change the username/password** (no restart needed — stored as a salted hash in
`web_auth.json` and read on each request):

```bash
# from the box:
python3 /opt/artexnx/scripts/reset-auth.py --config /opt/artexnx/config.json \
        --user operator --password 'new-strong-pass'
# or run it with no --password to be prompted; or use the WebUI Settings page.
```

The creds file takes precedence over the `ARTEXNX_WEB_PASSWORD` env var baked into
the service, so you don't need to touch the unit to rotate credentials.

### Service / config reference

| Thing | Location |
|-------|----------|
| Install root | `/opt/artexnx` |
| Harness config | `/opt/artexnx/config.json` |
| Database | `/opt/artexnx/data/artexnx.db` |
| Reports output | `/opt/artexnx/reports/` |
| Agent env (token, bind, bash toggle, timeout) | `/etc/artexnx-agent.env` |
| Agent service | `systemctl … artexnx-agent` |
| WebUI service | `systemctl … artexnx-web` |
| Logs | `journalctl -u artexnx-web -f` / `-u artexnx-agent -f` |

Agent env keys: `ARTEXNX_AGENT_TOKEN`, `ARTEXNX_AGENT_BIND`, `ARTEXNX_AGENT_PORT`,
`ARTEXNX_ALLOW_BASH` (`1` enables the guarded shell tool), `ARTEXNX_TOOL_TIMEOUT`,
`ARTEXNX_WORDLIST`, and `GH_TOKEN` (the GitHub token the `github-dork` tool hands
to the `gh` CLI; a fine-grained PAT with public-repo read is enough — leave it
unset to disable `github-dork`). Set it at install time with `--gh-token`
(or `ARTEXNX_GH_TOKEN`), or edit the file. Edit the file then
`sudo systemctl restart artexnx-agent`.

---

## Running as a service (systemd)

Both installers set ARTEX-NX up as systemd services and **enable them on boot** —
there's nothing extra to do. The all-in-one installer creates:

- `artexnx-agent.service` — the tool-execution agent
- `artexnx-web.service` — the harness + WebUI

```bash
systemctl status artexnx-agent artexnx-web
journalctl -u artexnx-web -f           # live engine / WebUI logs
sudo systemctl restart artexnx-web
```

Reference unit templates (with placeholders, for manual installs or customization)
ship in [`systemd/`](../systemd/) — see `systemd/README.md`. You only need those if
you want to install the units by hand or inspect exactly what the installer writes.

## Uninstalling

An uninstaller ships with the app (`uninstall.sh`, also copied to
`/opt/artexnx/uninstall.sh`):

```bash
# default: remove the application, systemd services, logrotate + agent env,
# but KEEP your engagement data (database + every target's scans/evidence/reports)
sudo /opt/artexnx/uninstall.sh

# purge: remove EVERYTHING, including all customer data (asks you to type PURGE)
sudo /opt/artexnx/uninstall.sh --purge

# non-interactive / custom prefix
sudo /opt/artexnx/uninstall.sh --yes
sudo /opt/artexnx/uninstall.sh --prefix /opt/artexnx --purge --yes
```

Default mode preserves the data directory (read from `config.json`'s `db_path`),
so you can reinstall over the same prefix and keep using your data.

## No systemd? Foreground launcher

If you'd rather run it in a `tmux`/`screen` session instead of as services:

```bash
cd artex-nx
cp config.example.json config.json     # edit agent_url (loopback) + a token
# loopback (default):
./run-all.sh
# or direct-bind on a lab net, with auth:
ARTEXNX_WEB_BIND=0.0.0.0 ARTEXNX_WEB_PASSWORD='choose-a-strong-one' ./run-all.sh
```

(Make sure `claude` is signed in for the user running it. `run-all.sh` passes the
`ARTEXNX_WEB_*` variables through to the WebUI, and the same auth rules apply —
binding `0.0.0.0` without a password is refused.)

---

## The Claude Code CLI install (handled for you)

The installers call `scripts/ensure-claude.sh`, which installs/repairs/locates the
CLI in a distro-agnostic way, **as the run user** (its login is per-user). It:

1. uses the CLI if it's already working;
2. otherwise runs the **official native installer**
   (`curl -fsSL https://claude.ai/install.sh | bash`) — this avoids npm entirely;
3. falls back to `npm install -g @anthropic-ai/claude-code --include=optional
   --foreground-scripts`;
4. as a last resort, repairs a half-installed npm copy by re-running its
   `install.cjs` postinstall;
5. verifies `claude --version` and wires the resolved path into the
   `artexnx-web` service (`ARTEXNX_CLAUDE_BIN` + `PATH`), so a per-user install in
   `~/.local/bin` is still found by the service.

### Troubleshooting: `Error: claude native binary not installed`

This means an earlier **npm** install skipped the platform-native binary, which
ships only as an npm *optional* dependency — caused by `--omit=optional` /
`--ignore-scripts`, or an `.npmrc` with `optional=false` / `ignore-scripts=true`.
Re-running the installer fixes it (it prefers the native installer). To fix by
hand, use any one of:

```bash
curl -fsSL https://claude.ai/install.sh | bash                 # native, recommended
npm install -g @anthropic-ai/claude-code --include=optional --foreground-scripts
node "$(npm root -g)/@anthropic-ai/claude-code/install.cjs"     # only if the pkg was downloaded
```

Install it as your normal user (not root/sudo) — the same user `artexnx-web`
runs as.

## Appendix A — verify the reasoning backend

```bash
echo 'Reply with the single word OK' | claude -p --output-format json
```

You should get a JSON envelope whose `result` is `OK`. If this fails, the harness
can't reason — fix the login (or switch to the local reasoner).

---

## Appendix B — split deployment (harness elsewhere, agent on the tools host)

If you want the harness/WebUI on a different host than the tools host:

**On the tools host** (agent only) — the same unified installer, `--agent` mode:

```bash
curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --agent
                            # installs + starts artexnx-agent (bind 0.0.0.0:8799),
                            # offers the scanner toolchain, and prints token + URL
sudo ufw allow from <HARNESS_HOST_IP> to any port 8799 proto tcp
```

**On the harness host** — `--web` mode, pointing at that agent (it sets up the
`artexnx-web` systemd service, installs the Claude Code CLI, and initialises the DB):

```bash
curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --web \
     --agent-url http://<tools-host-ip>:8799 \
     --agent-token <token-printed-by-the-agent-install>
# then sign the reasoning backend in once as the run user (see the printed steps).
```

Run `./install.sh` with no flags on either host for an interactive menu instead.
Everything else (usage, reporting) is identical — see [USAGE.md](USAGE.md).
