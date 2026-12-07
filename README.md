# ARTEX-NX

**An autonomous, multi-agent penetration-testing harness that runs on your own
infrastructure, reasons with the Claude Code CLI or a local model, and works
without a metered LLM API.**

> **Status: in active development, not yet released.** This branch holds a short
> overview only. Code, documentation and install instructions will be published
> here when the first release is ready. Watch the repository to be notified.

---

## Where it comes from

ARTEX-NX is an independent, from-scratch implementation of the architecture
described by [ARTEX](https://github.com/BaaRai/ARTEX). It adopts ARTEX's core
ideas:

- a **planner** that splits an engagement goal into focused intents,
- **workers** that each take one intent and run real tools against it,
- a **retester** that re-checks findings before they are reported,
- a **dual graph**: a shared asset graph (what exists) and a per-task
  exploration graph (what was tried, and why),
- **scope rules, budgets and an untrusted-output boundary** that gate every
  autonomous action.

ARTEX-NX contains no ARTEX code. Where it differs, the aim is the same: make
autonomous testing cheaper to run, easier to audit, and practical to operate
on your own hardware.

## What makes it different

### No metered API: Claude Code CLI or a local model

Each reasoning turn goes either to the locally installed **Claude Code CLI**
(`claude -p`), which uses the operator's existing subscription, or to a
**local model** served by llama.cpp `llama-server`. You can choose the
reasoner per role, for example Claude for planning and a local model for worker
turns. If the local model is unavailable, a task can either pause or fall back
to Claude. No path requires a billed API key.

For local reasoning, the installer can download a pinned, checksum-verified
security-focused 7B model. It picks the quantization to fit the host's memory,
and you can install or switch models from the WebUI.

### The model decides, the harness acts

The model only ever returns a **JSON decision**, such as "run this tool with
these arguments" or "record this finding". The harness validates and executes
it. The model never touches tools, the database, scope or budgets directly.
Local-model replies are constrained to the same decision schema, so every
backend follows the same contract and leaves the same audit trail.

### Playbooks and rule learning to cut token use

A lot of reconnaissance is mechanical: when you see an HTTP service, probe it;
when you find a new subdomain, resolve and fingerprint it. ARTEX-NX handles
these steps with **deterministic playbook rules** instead of model calls, and
saves the model's tokens for judgement.

- **Rule packs** ship for web recon, network services, discovery, API recon and
  secrets recon. They are plain, editable TOML.
- **Modes:** off, suggest (rules observe and the model drives), assist, or
  auto. You can set them globally or per target.
- **Learning:** every model decision is recorded as a candidate. Decisions that
  recur can be promoted into rules, through a safety gate that refuses
  anything that isn't properly templated to the target.
- Rules can only use tools and arguments that are already allowed. They go
  through the same scope gate, budgets and evidence capture as model decisions.

### Token usage and savings you can see

Every reasoning call is counted, per turn, per task and per backend. The
Playbooks view reports **tokens saved by rules**, the **share of decisions
handled locally**, and the **projected saving** from candidate rules that
haven't been promoted yet. Each task has a token budget and a turn budget, and
it stops cleanly (`capped`) when either runs out.

### Distributed by design

You can run the whole stack on one host or split it across three roles:

| Role | What it does |
|------|--------------|
| **Main server** | Harness, WebUI, REST API, database, reports |
| **Tools host** | A lightweight, token-authenticated agent that runs the scanners (nmap, httpx, nuclei, ffuf, sqlmap, curl and others) behind its own binary allowlist |
| **Model host** | An optional llama.cpp model server, token-protected, ideally on a GPU machine |

Each remote component is addressed by URL and bearer token. Before a command
leaves the harness, the harness checks that the target is in scope. The tools
host then independently checks that the binary is allowed. A command has to
pass both checks.

### Evidence you can hand to someone

- Every tool run is stored with its argv, output, exit code and duration. It is
  also written to disk in a per-target, per-task folder of scans, evidence and
  reports.
- HTTP tools capture structured request/response pairs, which can back a
  finding directly. Each finding records its strength of proof: asserted,
  observed or proven.
- A whole target can be **exported** as a navigable `.tar.gz` bundle and
  imported elsewhere. The whole instance can be backed up and restored.

### Templated reports

The built-in templates are **technical**, **executive** and **bug-bounty**
(one submission-ready block per finding). They're Markdown with a small
template syntax, and you can edit them in the WebUI. Reports can carry your
organization's and the client's branding, and can be exported to HTML or PDF.

### Operator control

- **Optional per-call approval** of tool runs, and a repeat guard against
  loops.
- **Bug-bounty program import**, with scope mapping into targets.
- **Full REST API** at parity with the WebUI, with OpenAPI / Swagger
  documentation.
- A single installer for all-in-one, tools-host-only, web-only or
  model-server-only deployments, with scheduled update checks.

## Responsible use

ARTEX-NX runs live offensive tools. Use it only against systems you own or are
explicitly authorized to test. Scope enforcement is a safety net. It doesn't
grant permission.

## Stay tuned

The first public release will include the full source, documentation, and
install guides for single-host and distributed setups. Until then, watch or
star the repository for updates.
