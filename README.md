# ARTEX-NX

**Autonomous, multi-agent penetration testing — driven by the local Claude Code
CLI instead of a metered LLM API.**

ARTEX-NX is a from-scratch reimplementation of the ideas in
[ARTEX](https://github.com/BaaRai/ARTEX): a **planner** decomposes a goal into
intents, **workers** run real offensive tools and write results back into a
**dual graph** (asset graph + per-task exploration graph), a **retester**
re-checks findings, and every autonomous action passes through **scope rules and
budgets**. Findings carry the captured request/response that prove them.

The one deliberate difference: **there is no LLM API**. ARTEX calls an
Anthropic/OpenAI-compatible HTTP endpoint with a key. ARTEX-NX drives the
locally-installed `claude` CLI (Claude Code) in headless mode, which uses your
existing Claude subscription session. The harness stays in control of the
ReAct loop; the model only ever returns a JSON decision that the harness
executes. (You can point it at any local model instead — see
[Reasoning backend](#reasoning-backend).)

Real tools don't run in the harness. A lightweight **tool agent** runs on your
remotely-accessible tools host and executes nmap / httpx / nuclei / ffuf / sqlmap
/ dalfox / curl … under token auth, with on-box allowlisting; the harness calls
it over HTTP and stores every execution as evidence.

```
┌────────────┐   JSON decisions   ┌─────────────────────────┐   HTTP + token   ┌───────────────┐
│ claude CLI │◄──────────────────►│  Harness (orchestrator) │◄────────────────►│  tool agent   │
│ (no API)   │                    │  planner · worker ·     │                  │ (on tools host) │
└────────────┘                    │  retester · gates ·     │   runs real      │ nmap, nuclei, │
                                   │  dual-graph (SQLite)    │   tools, returns │ httpx, ffuf,  │
┌────────────┐   reads/writes      │                        │   evidence       │ sqlmap, curl… │
│  WebUI     │◄───────────────────►└─────────────────────────┘                  └───────────────┘
│ targets,   │       same DB
│ scope,tasks│
└────────────┘
```

> ⚠️ **Authorized testing only.** ARTEX-NX runs live offensive tools. Only point
> it at systems you own or are explicitly authorized to test. Scope rules are
> enforced, but they are a safety net, not permission.

---

## Components

| Path | What it is |
|------|------------|
| `harness/` | The engine. Dual-graph store (`graph.py`), scope/argv gates (`scope.py`), tool dispatch (`tools.py`), the no-API reasoning driver (`agents/llm.py`), the engine loop (`orchestrator.py`), reporting (`reports.py` + `report_templates/`), and the agent prompts (`prompts/`). |
| `tool-agent/` | The tool-execution server that runs on the tools host (`agent_server.py`) + the scanner-toolchain installer (`install-tools.sh`). |
| `webui/` | Flask UI: targets (client details, logos, contacts, scope), tasks (create/run any time, queued, restart/continue), findings, reports + template editor, logs, live pages, Help, Settings (login + org branding), themes, Playbooks (deterministic token-reduction rules). |
| `scripts/` | `run_task.py` (CLI), `init_db.py`. |
| `install.sh` | The one unified installer. `--all` (agent + web on one host), `--agent` (tools host only), `--web` (harness + WebUI pointing at a remote agent), `--llm` (local model server only), or no flags for an interactive menu. Asks every question up front, including Claude vs a local model (`--reasoner`). |
| `systemd/` | Reference systemd unit templates (`artexnx-agent`, `artexnx-web`) for manual installs. |
| `docs/` | INSTALL, USAGE, ARCHITECTURE. |
| `CLAUDE.md` | Condensed handoff notes for future Claude instances / maintainers. |

See **[docs/INSTALL.md](docs/INSTALL.md)** and **[docs/USAGE.md](docs/USAGE.md)**
for the full walkthrough; the quick version is below.

---

## Quick start (all on one tools host — recommended)

One command on your tools host. It downloads ARTEX-NX, installs the
prerequisites (python, flask, node, the Claude Code CLI), sets up the agent and
the WebUI as systemd services (agent on loopback), initialises the DB, and
prints the one remaining step. Run the same command again later to **update**.
Your config, data, token and login are kept.

```bash
curl -fsSL https://raw.githubusercontent.com/jdmoore0883/ARTEX-NX/main/install.sh | sudo bash -s -- --all
# (or from a checkout:  sudo ./install.sh --all)

# one interactive step — sign the reasoning backend in (no API key):
sudo -iu <run-user>; claude;  exit        # complete login, then /exit
sudo systemctl restart artexnx-web

# scanner toolchain:
sudo /opt/artexnx/tool-agent/install-tools.sh && sudo systemctl restart artexnx-agent
```

Reach the WebUI over an SSH tunnel: `ssh -N -L 8787:127.0.0.1:8787 user@host`
→ http://127.0.0.1:8787. Full detail (prerequisites, headless login via SSH / VS
Code / Claude Desktop, split deployment) is in **[docs/INSTALL.md](docs/INSTALL.md)**.

### Then: create a target and run

From the **WebUI**, or the **CLI** (on the box, from `/opt/artexnx`):

```bash
python3 scripts/run_task.py company add "Acme"
python3 scripts/run_task.py scope   add Acme include "*.acme.test"
python3 scripts/run_task.py asset   add Acme root_domain acme.test
TID=$(python3 scripts/run_task.py task add Acme "Recon" "Find and prove one web vuln on acme.test")
python3 scripts/run_task.py task run "$TID"
python3 scripts/run_task.py findings "$TID"
python3 scripts/run_task.py report "$TID" technical --html     # generate a report
```

> Prefer not to use systemd? `./run-all.sh` starts the agent + WebUI in the
> foreground (Ctrl-C stops both).

---

## Reasoning backend

The harness runs one command per reasoning turn and expects a JSON decision back.
By default that command is `claude -p --output-format json` (Claude Code,
no API key). Override it with environment variables:

| Variable | Meaning |
|----------|---------|
| `ARTEXNX_CLAUDE_BIN` | path to the `claude` binary (default `claude`) |
| `ARTEXNX_MODEL` | model name passed to `claude --model` (optional) |
| `ARTEXNX_REASONER` | `claude` (default) or `local` (a llama.cpp `llama-server` at `ARTEXNX_LLM_URL`). See [docs/USAGE.md](docs/USAGE.md#reasoning-backend). |
| `ARTEXNX_LLM_CMD` | replace the Claude CLI with any command that reads the prompt on stdin and writes the model's text to stdout. |

No path uses a billed API key.

## What maps to ARTEX

| ARTEX | ARTEX-NX |
|-------|----------|
| LLM over API | local `claude` CLI (or local model) via `agents/llm.py` |
| Planner / worker / retester | same roles, `prompts/` + `orchestrator.py` |
| Dual graph on PostgreSQL | dual graph on SQLite (`graph.py`) |
| Recording MITM proxy | tool agent captures tool I/O + curl request/response as evidence |
| Scope + target gate, argv-prefix interception | `scope.py` (harness) + on-box allowlist (`agent_server.py`) |
| Token / turn budgets (task ends `capped`) | `tasks.budget_*` + budget checks in the loop |
| Untrusted-output boundary | `frame_untrusted()` nonce-tagged tool output |
| Web UI | stripped-down Flask app (`webui/`) |

Not reimplemented (by design, for a stripped-down build): the browser capture
extension, multi-provider API failover/rotation, ScopeSentry sync, and the full
Next.js UI. Hooks for all of these exist in the schema if you want to grow them.

## Contributing convention — anonymous information only

Use **only anonymous / placeholder information** everywhere in this repository —
code, comments, docs, examples, tests, UI placeholders and report templates.
Never hard-code real people, companies, clients, domains, IPs, emails or tokens.
Use neutral placeholders (`Acme`, `example.com`, `Jane Doe`, `jane@acme.test`,
`Your organization name`). Real engagement details are entered by the operator at
runtime and live only in the database, never in the source tree.

## License / provenance

ARTEX-NX is an independent implementation inspired by ARTEX's architecture. It
ships none of ARTEX's code. Review ARTEX's own license for its terms.
