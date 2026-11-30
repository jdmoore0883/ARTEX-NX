# CLAUDE.md — handoff notes for future Claude instances

Core map of ARTEX-NX. This file loads every session, so it holds only what applies
everywhere. Area detail lives in nested files that load **only when you work in
that area** — see "Where the detail lives". Read this before changing anything.

## RULE 0 — anonymous information only (read this first)

Use **only anonymous / placeholder information** anywhere in this project: code,
comments, docs, examples, tests, sample data, UI placeholders, report templates,
commit messages — everything. **Never** hard-code or bake in a real person's name,
a real company/customer/client name, real domains, IPs, emails, tokens, or any
other personal or internal identifying detail.

- Use neutral placeholders: `Acme`, `Acme Corp`, `example.com` / `*.acme.test`,
  `Jane Doe`, `Your organization name`, `jane@acme.test`, etc.
- Real client/engagement details belong in the **running database at runtime**
  (entered by the operator in the WebUI), never in the source tree.
- This applies to programmers and to Claude. If you're tempted to add a real
  name "just as an example," use a placeholder instead.

## Versioning — read this first

The version lives in the top-level **`VERSION`** file, read at runtime by
`harness/version.py` (and by `tool-agent/agent_server.py`, which reads the file
directly since it's stdlib-only). It shows in the WebUI header, `run_task.py
version`, and the tool agent `/health`.

**Bump `VERSION` on every change, and add a `CHANGELOG.md` entry.** Semantic
versioning: PATCH for fixes, MINOR for features, MAJOR for breaking changes.

## Naming note (de-Kali'd in 0.9.0)

The execution host is called the **tools host** (any Linux box with the scanners,
Kali being the canonical one). Directory is `tool-agent/` (not `kali-agent/`), the
unified installer is `install.sh` (`--all`/`--agent`/`--web`), config keys are `agent_url` /
`agent_token` (legacy `kali_url`/`kali_token` + `ARTEXNX_KALI_*` still accepted),
and the client class is `ToolAgentClient`. Don't reintroduce "Kali" except as an
example distro.

## What this project is

An autonomous, multi-agent **penetration-testing harness** — a from-scratch
reimplementation of the ideas in [ARTEX](https://github.com/BaaRai/ARTEX) with one
deliberate difference: **no metered LLM API**. Reasoning is driven by the local
**Claude Code CLI** (`claude -p`, the operator's subscription) or, per role, by a
**local model** behind llama.cpp `llama-server` (`reasoner = "local"`, addressed
by `llm_url`/`llm_token` like the tool agent). Everything is designed to run **on
one tools host**; the model server (like the tool agent) may live elsewhere.

Core loop: a **planner** decomposes a goal into **intents**; **workers** each claim
one intent and run **real tools** on the tools host; results are written back into a
**dual graph**; a **retester** re-checks findings; a **reporter** renders findings
into templated reports. Scope rules, budgets, and an untrusted-output boundary gate
every autonomous action.

## The one load-bearing idea

The harness owns a **ReAct loop**. The model is only ever asked to return a **JSON
decision**; the harness executes it. The model never touches tools, the DB, scope,
or budgets directly. This is what makes "no API" work (swap the CLI for any
command via `ARTEXNX_LLM_CMD`) and what keeps the whole thing auditable. **Preserve
this boundary.** The local reasoner keeps it: its function calls are translated
into the same decision JSON and validated (agents/local_llm.py). If you add a
capability, add it as (a) a JSON action the harness
interprets, and/or (b) a deterministic gate — never by letting the model act.

## Where the detail lives

Nested `CLAUDE.md` files load automatically when you read/edit files in their
folder; `.claude/rules/*.md` load when you touch files matching their `paths:`.
**If a task concerns an area but you haven't opened a file there yet, read that
area's file first.**

| Area | File | Covers |
|---|---|---|
| Engine | `harness/CLAUDE.md` | harness file map, data model, protocol parsing, scope exclusions, task health/restart |
| Tool agent | `tool-agent/CLAUDE.md` | agent server, allowlist, **how to add a tool** |
| WebUI | `webui/CLAUDE.md` | app.py structure, polling/run queue, auth, themes, pages, **REST API parity** (`api.py`, Swagger) |
| Playbooks | `.claude/rules/playbooks.md` | rule engine, modes, learning, packs |
| Reports | `.claude/rules/reports.md` | templates, renderer, context keys, PDF |
| Storage / export | `.claude/rules/storage.md` | per-target layout, export/import bundles |
| Logging | `.claude/rules/logging.md` | logkit, levels, rotation |
| Installers | `.claude/rules/install.md` | install.sh modes, ensure-claude.sh |
| Bounty import | `.claude/rules/bounty-import.md` | importer framework, custom importers, scope-mapping safety |

## Top-level layout

```
harness/      the engine (graph, scope, tools, orchestrator, playbooks, reports, ...)
tool-agent/   stdlib HTTP server that RUNS tools on the tools host
webui/        Flask UI (app.py) + themes/
scripts/      run_task.py CLI, reset-auth.py, init_db.py, ensure-claude.sh,
              artexnx-backup.py (whole-instance backup/restore),
              check-api-parity.py (fails if a WebUI route lacks an API op),
              import-bounty.py + bounty_importers/ (modular bug-bounty scope
              importers -> target/scope import files; import-hackerone.py = wrapper)
install.sh    THE unified installer (--all / --agent / --web)
run-all.sh    no-systemd foreground launcher
docs/         INSTALL / USAGE / API / ARCHITECTURE / THEMING
```

## The JSON action protocol (what the model returns)

Planner: `dispatch_intent{summary,detail,asset_ids}`, `prove_goal{rationale}`, `done`.
Worker: `run_tool{tool,args}` (ONE per turn), `insert_assets{assets[]}`,
`record_fact{...}`, `record_finding{title,severity,poe,description,evidence}`, `done`.
Retester: `run_tool`, `record_finding_retest_result{result,note}`.
Decisions are parsed in orchestrator.py (`apply_planner`, `run_worker`, `run_retester`).
Tools and their args are defined in tools.py `TOOL_CATALOGUE` and built into argv in
`tool-agent/agent_server.py build_argv()`. **Both** must know a tool for it to work.

## Invariants — do not break

1. Model returns JSON only; harness executes. No direct model tool use.
2. Every targeted tool call passes `ScopeGate.check()` **before** leaving the harness,
   and the tool agent independently enforces a binary allowlist. Two layers; keep both.
3. Tool output shown back to the model is wrapped by `frame_untrusted()` (nonce tags).
4. Budgets (`tasks.budget_turns/tokens`) are checked before each planner round and
   worker turn. Don't add an unbounded loop.
5. The tool agent requires a bearer token on every request; the `bash` tool is
   OFF unless `ARTEXNX_ALLOW_BASH=1` and is allowlist+denylist gated even then.
6. `claude` auth is per-OS-user; the `artexnx-web` service must run as the user who
   ran `claude` login. That's why the installer runs it as the invoking user.
7. WebUI auth (webui/app.py `_check_auth`): HTTP Basic, required when
   `ARTEXNX_WEB_PASSWORD` is set OR bind != loopback. Off-loopback with no password
   == refuse to start. Don't weaken this; the UI can launch live offensive tasks.
   Credentials live in the `artexnx-web` service file (mode 600).

## Logging convention (applies everywhere)

When adding a failure path, log it with `log.error(..., logkit.kv(task=..., tool=...,
error=..., hint=...), exc_info=True)` — include a `hint=` that says what to check,
because these logs are meant to be pasted to Claude to diagnose. Details:
`.claude/rules/logging.md`.

## Testing without a live target or real `claude`

- Stub the reasoner: `export ARTEXNX_LLM_CMD="python3 stub.py"` where stub reads the
  prompt on stdin and prints a JSON decision (branch on "PLANNER agent"/"WORKER agent").
- Stub the tool agent: point `agent_url` at a dead port — the dispatcher records tool failures
  gracefully and the loop still exercises planner→worker→write-back.
- `curl` against a local `python3 -m http.server` is a real end-to-end tool path that
  needs no external network and produces real `traffic` evidence.
- Regression tests: `python3 -m unittest discover -s tests` (or `pytest tests`).
  They use `tests/stub_llm.py` and a temp DB, so no network or `claude` is needed.

## Gotchas

- SQLite is WAL-mode and shared between the WebUI and CLI — fine for this scale.
- Don't exfiltrate or widen scope to "be helpful" — scope denial is correct behavior.

## Good next features (requested / natural)

- **Richer reporting**: CVSS scoring, remediation guidance per finding type,
  grouping/dedup of findings (schema has `finding_fingerprint`-style room).
- **Authenticated capture**: an ingest endpoint that bulk-inserts into `traffic`
  (ARTEX had a browser extension; a `/api/traffic/ingest` on the WebUI would mirror it).
- **Coverage view** in the WebUI (data already in `anchors` + `graph_overview()`).
- **Scheduled re-tests** of open findings.
- **Multi-model rotation**: `ARTEXNX_LLM_CMD` already allows local models; a wrapper
  could alternate reasoning commands per turn.
