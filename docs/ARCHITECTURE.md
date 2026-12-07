# ARTEX-NX — Architecture

## The closed loop

```
 graph change ──► PLANNER ──► dispatch 0..N intents ──► frontier queue
      ▲                                                      │
      │                                                   claim one
      │                                                      ▼
   write-back ◄── WORKER ◄── tool output ◄── tool agent ◄── run real tool
 (assets/facts/
  findings/traffic)
```

The planner never runs tools; it reasons over the graph and decides directions.
Workers each own exactly one intent, run tools on the tools host, and write back. A graph
change wakes the planner again. The task ends on `prove_goal`, an empty frontier,
or when its budget or planner-round limit runs out (status `capped`).

## Why "no API" works

ARTEX issues HTTP calls to an LLM provider for every planner/worker turn.
ARTEX-NX instead invokes the local `claude` CLI headlessly
(`claude -p --output-format json`) once per turn. Each invocation is stateless;
the harness passes the full, explicit context every time, which keeps the audit
trail clean and avoids hidden session state. Because the model only ever returns
a **JSON decision** that the harness executes, the harness — not the model —
owns tool execution, scope checks, evidence capture and budgets.

A **local reasoner** (`reasoner = "local"`, per role if wanted) talks to a
llama.cpp `llama-server` over its OpenAI-compatible API instead
(`harness/agents/local_llm.py`, routed by `agents/routing.py`). By default the
reply is constrained to the decision JSON by a per-role JSON schema built from
the role's actions (`llm_format = "json_schema"`); `hermes` instead declares the
actions as functions and translates the calls back. Either way the result is
the same decision JSON, validated as usual, so the contract is unchanged.
`ARTEXNX_LLM_CMD` can still replace the Claude CLI with any stdin/stdout command.

## Dual graph (SQLite)

**Asset graph (shared across tasks)** — source of truth for *what exists*:
`companies → scopes → assets(root_domain|subdomain|ip|service|app|endpoint)`,
deduplicated by `(company, kind, value)`.

**Exploration graph (per task)** — *what was tried and why*:
`tasks → intents → facts / findings`, plus `traces` (every tool execution),
`traffic` (captured request/response evidence), `retests`, and `llm_calls`
(turn/token accounting).

**Anchors** (`node_kind, node_id, asset_id`) tie intents/facts/findings to
concrete assets, which powers coverage (`graph_overview()` computes tested vs.
total in-scope assets).

## Components and boundaries

| Concern | Module | Trust boundary |
|---------|--------|----------------|
| Reasoning | `harness/agents/llm.py` | returns JSON only; no side effects |
| Loop / write-back | `harness/orchestrator.py` | the only place that mutates the graph from decisions |
| Scope + argv gates | `harness/scope.py` | deterministic, pre-execution |
| Tool dispatch | `harness/tools.py` | scope-checks, then HTTP to the tool agent |
| Execution | `tool-agent/agent_server.py` | on a separate host; token auth + on-box allowlist |
| State | `harness/graph.py` | SQLite (WAL), shared with WebUI |
| UI | `webui/app.py` | reads/writes the same DB; launches the engine |

Two independent safety layers guard execution: the **harness scope gate** (is
this target in scope for this engagement?) and the **tool-agent allowlist** (is
this even a tool/binary I'm allowed to run?). A request must pass both.

## Evidence

Every tool call becomes a `traces` row (argv, stdout, stderr, exit, duration).
HTTP tools (`curl`) additionally return structured `traffic`
(method/url/status/headers/body) that is stored and can back a finding — the
stripped-down stand-in for ARTEX's recording MITM proxy. A finding's strength
(`poe`: asserted → observed → proven) is meant to reflect whether a captured
request/response supports it.

## Budgets and final status

`tasks.budget_turns` / `budget_tokens` cap the whole task; the loop checks
remaining budget before each planner round and each worker turn, and will not
start a worker it can't afford. A task stopped by its budget (or by
`max_planner_rounds`) ends as `capped`, while one that proves its goal or runs out of
things to test ends as `done`. Spend is recorded per turn in `llm_calls` and
accumulated on the task, so it survives process restarts.

## Extension points (schema already supports)

- **Browser/authenticated capture**: ingest batches into `traffic` (an endpoint
  like ARTEX's `/api/traffic/ingest` could post here).
- **Multi-backend reasoning**: per-role `reasoner_*` keys already mix Claude and a
  local model; a rotation policy could alternate per turn.
- **ScopeSentry / external asset import**: bulk `upsert_asset()` by company.
- **Coverage graph**: `anchors` + `graph_overview()` already expose tested/untested.
