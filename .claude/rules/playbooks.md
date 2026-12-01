---
paths:
  - "harness/playbooks.py"
  - "harness/learning.py"
  - "harness/agents/rules.py"
  - "harness/playbooks_default/**"
---

# Playbooks: deterministic token-reduction engine (0.17)

The whole point: handle the mechanical recon fan-out with rules instead of the
model, so tokens go to judgement. The insertion is deliberately minimal and keeps
every invariant.

- **RuleDriver is a reasoner, not a new power.** `agents/rules.py` returns the
  same `run_tool` JSON ClaudeDriver does; the harness executes it through the
  identical path (scope gate, budgets, trace/evidence, untrusted boundary). So a
  "learned" rule can only ever recombine already-catalogued tools/args — the tool
  agent still rejects any non-allowlisted binary at exec time. **Preserve this:**
  the model (and the rules) only ever emit a JSON action the harness interprets.
- **Where it runs:** `orchestrator.run_worker`. For `assist`/`auto`, before each
  model turn it asks `RuleDriver.next_action(assets, executed_fingerprints)` for
  the next unexecuted matching command and runs it with NO LLM call. Bounded by
  `pb_max_tool_execs` (per task) and `pb_max_chain_depth` (per intent) — the depth
  cap also hands the model periodic turns to interpret results. v1 is worker-level
  only; the planner/retester still use the LLM.
- **Modes** (`uisettings` global default, per-company override in
  `playbook_settings`, resolved by `uisettings.resolve_automation`): off / suggest
  (shadow: rules observe only, LLM drives) / assist (default) / auto. `pb_enabled_packs=[]`
  means all packs (and future ones).
- **A "decision" for accounting/learning** = `(signature, tool, args_sig)`.
  `signature` = normalized asset key (e.g. `service|http`); `args_sig` =
  canonicalized arg template. Every tool decision is a `rule_observations` row:
  `source='rule'` (handled locally; `est_tokens` = projected saving via
  `avg_llm_tokens`), or `source='llm'` (model decided; `est_tokens` = real turn
  tokens; `rule_id` set when a rule WOULD have covered it = would-save). Candidates
  = uncovered `llm` rows grouped (`graph.candidate_stats`); promotion writes a rule
  to the `learned` pack and marks the rows (`mark_candidate_promoted`).
- **Templating is boundary-aware.** `classify_llm_action` (agents/rules.py) picks
  the most specific asset whose value/url/host appears in `target`/`url`/`cmd`
  at a hostname boundary (`playbooks.bounded_in`: `acme.test` is NOT in
  `www.acme.test`); `canonicalize_args` substitutes tokens the same way and
  prefers `{host}` over a scheme-less `{url}`. No asset matched -> signature
  `unknown` with raw args.
- **Promotion gate: `playbooks.promotable(sig, args)`.** Refuses `unknown`, args
  with no token (fixed target), tokens glued into a bigger name (`www.{host}`,
  `{host}.evil`) and `://{url}`. `promote_candidate` raises, `auto_promote`
  skips, and `learning.candidates()` (used by the UI/API list) annotates
  `promotable`/`blocked_reason`. Don't bypass it: a learned rule fires on every
  matching asset of every engagement. `dump_pack_toml` re-parses its own output.
- **Never-promotable decisions aren't stored (0.42.0).** `run_worker` checks
  `promotable()` right after `classify_llm_action`; an uncovered decision that
  fails it goes to `Graph.count_unpromotable` (per company/UTC-day counters in
  `rule_obs_rollup`), not `record_observation`. `playbook_kpis` and
  `avg_llm_tokens` add the rollup in. `_migrate_unpromotable` folded pre-0.42
  rows once (`schema_marks`). Default `pb_mode` is `assist`.
- **Packs** live in `<db dir>/playbooks/` (NOT the source tree — RULE 0, and they
  survive upgrades). Default packs (web-recon, network-services, discovery) ship in
  `harness/playbooks_default/` and are seeded there as editable user packs on first
  use. Rule schema: `when` is AND-ed predicates (`asset_kind`, `service`, `port`,
  `scheme`, `value`, `has_param`); `then` is one `{tool, args}` with
  `{host}/{port}/{url}/{scheme}/{value}/{ip}` tokens. Adding a `when` field:
  extend `rule_matches` + `asset_vars`. Dedup: `playbooks.fingerprint` +
  `playbook_exec`.
- **WebUI:** Playbooks page + per-target automation block live in `webui/app.py`.
- **Default-pack upgrades (TODO):** seeding records version+checksum in
  `playbooks/.seeded.json`; a real upgrade reconciliation (update untouched packs,
  leave edited ones, offer new versions) is on the roadmap — see the memory file.
