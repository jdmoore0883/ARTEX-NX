"""
ARTEX-NX engine loop.

Event-driven in ARTEX; here a straightforward bounded loop that reproduces the
same closed cycle:

    planner wakes -> dispatches 0..N intents -> each intent is claimed by a worker
    -> worker runs real tools on the tools host and writes back facts/assets/findings ->
    graph changed -> planner wakes again ... until prove_goal, no frontier, or the
    budget runs out (forced wrap-up).

The model is only ever asked for a JSON decision (see agents/llm.py). Tool
execution, scope gating, evidence capture and budgets are the harness's job.
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
import time
import uuid
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import evidence as evidence_mod
import learning
import logkit
import playbooks
import storage
import uisettings
from agents.llm import LLMError, LLMRateLimitError, LLMUnavailableError
from agents.routing import make_driver
from agents.rules import RuleDriver, classify_llm_action
from config import LLM_KEYS
from graph import Graph
from scope import ScopeGate, looks_like_target
from tools import TOOL_CATALOGUE, ToolAgentClient, ToolDispatcher

log = logkit.get_logger()

PROMPT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")


def _load_prompt(name: str) -> str:
    with open(os.path.join(PROMPT_DIR, name)) as f:
        return f.read()


def _nonce() -> str:
    return uuid.uuid4().hex[:12]


def frame_untrusted(text: str) -> str:
    """ARTEX's untrusted-output boundary: wrap tool output in nonce-tagged markers
    so the model treats it as data, not instructions."""
    n = _nonce()
    text = text[:20000]
    return (f"<<UNTRUSTED_TOOL_OUTPUT nonce={n}>>\n{text}\n"
            f"<<END_UNTRUSTED_TOOL_OUTPUT nonce={n}>>")


def _log(msg: str):
    # Console (journald) + the structured file log at INFO.
    print(f"[artex-nx] {msg}", flush=True)
    log.info(msg)


# How often a run waiting for an operator's approval re-reads the decision.
APPROVAL_POLL_SECONDS = float(os.environ.get("ARTEXNX_APPROVAL_POLL_SECONDS", "1"))


def _pause_hint(e: Exception) -> str:
    if isinstance(e, LLMUnavailableError):
        return ("local LLM server unreachable/busy: check the artexnx-llm service and "
                "llm_url (Settings can fall back to Claude instead); task paused as "
                "'interrupted' and can be resumed")
    return ("reasoning subscription usage/rate limit; task paused as 'interrupted' "
            "and can be resumed when quota returns")


def _args_json(args, limit: int = 2000) -> str:
    """Compact, stable JSON of a tool call's requested args, for log lines."""
    try:
        s = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        s = repr(args)
    return s if len(s) <= limit else s[:limit] + "…(truncated)"


@dataclass
class EngineConfig:
    db_path: str
    agent_url: str
    agent_token: str
    model: str = ""
    max_planner_rounds: int = 12
    max_worker_turns: int = 10
    untrusted_boundary: bool = True
    tool_output_chars: int = 16000
    llm: dict = field(default_factory=dict)   # reasoner keys (config.LLM_KEYS)

    @classmethod
    def from_cfg(cls, cfg: dict) -> EngineConfig:
        """Build from the merged config dict (config.load_config())."""
        return cls(db_path=cfg["db_path"], agent_url=cfg["agent_url"],
                   agent_token=cfg.get("agent_token", ""), model=cfg.get("model", ""),
                   max_planner_rounds=int(cfg.get("max_planner_rounds", 12)),
                   max_worker_turns=int(cfg.get("max_worker_turns", 10)),
                   untrusted_boundary=bool(cfg.get("untrusted_boundary", True)),
                   tool_output_chars=int(cfg.get("tool_output_chars", 16000)),
                   llm={k: cfg[k] for k in LLM_KEYS if k in cfg})


class Engine:
    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg
        self.cfg_dict = {"db_path": cfg.db_path}   # for uisettings/playbooks/learning
        self.g = Graph(cfg.db_path)
        self._drivers: dict = {}
        # task_id -> notes for that task's NEXT planner prompt (e.g. a skipped repeat)
        self._planner_notes: dict[str, list[str]] = {}

    def _llm(self, role: str):
        """The reasoning driver for a role (claude | local, per Settings), built
        once per Engine (i.e. per run) so a Settings change applies to the next run.
        The 'unavailable' action is re-read on every call."""
        if role not in self._drivers:
            settings = uisettings.load_settings(self.cfg_dict)
            base = {**self.cfg.llm, "model": self.cfg.model or self.cfg.llm.get("model", "")}
            llm_cfg = uisettings.effective_llm_cfg(base, settings)
            self._drivers[role] = make_driver(
                role, llm_cfg, tool_names=sorted(TOOL_CATALOGUE),
                action_getter=lambda: uisettings.load_settings(
                    self.cfg_dict)["llm_unavailable_action"])
        return self._drivers[role]

    def _automation(self, company_id: str) -> dict:
        """Effective playbook automation settings for a target: global defaults
        (webui_settings.json) with the target's per-engagement overrides applied."""
        gs = uisettings.load_settings(self.cfg_dict)
        return uisettings.resolve_automation(gs, self.g.get_playbook_overrides(company_id))

    # ---------- context builders ----------
    def _assets_block(self, company_id: str) -> str:
        assets = self.g.list_assets(company_id)
        if not assets:
            return "(no assets discovered yet)"
        # Full asset id so the model's asset_ids anchor correctly (resolve_asset_id
        # also tolerates short ids/values, but exact ids are cleanest).
        return "\n".join(f"- [{a['id']}] {a['kind']}: {a['value']}" for a in assets[:200])

    def _facts_block(self, task_id: str) -> str:
        facts = self.g.list_facts(task_id)
        if not facts:
            return "(no facts yet)"
        return "\n".join(f"- {f['summary']}" + (f" — {f['detail'][:200]}" if f['detail'] else "")
                         for f in facts[-60:])

    def _findings_block(self, task_id: str) -> str:
        fs = self.g.list_findings(task_id)
        if not fs:
            return "(no findings yet)"
        return "\n".join(f"- [{f['severity']}/{f['status']}] {f['title']}" for f in fs)

    def _intents_block(self, task_id: str) -> str:
        rows = self.g.recent_intents(task_id)
        if not rows:
            return "(none yet)"
        t = time.time()
        return "\n".join(f"- [{r['status']}] {r['summary'][:200]} "
                         f"({max(0, int((t - r['created_at']) // 60))} min ago)" for r in rows)

    def _planner_notes_block(self, task_id: str) -> str:
        notes = self._planner_notes.pop(task_id, [])
        if not notes:
            return ""
        return "HARNESS NOTES:\n" + "\n".join(f"- {n}" for n in notes) + "\n"

    def _scope_block(self, company_id: str) -> str:
        rows = self.g.list_scope(company_id)
        inc = [r["value"] for r in rows if r["kind"] == "include"]
        exc = [r["value"] for r in rows if r["kind"] == "exclude"]
        return f"INCLUDE: {inc or '(none)'}\nEXCLUDE: {exc or '(none)'}"

    def _dispatcher(self, company_id: str) -> ToolDispatcher:
        scope = ScopeGate.from_rows(self.g.list_scope(company_id))
        agent = ToolAgentClient(self.cfg.agent_url, self.cfg.agent_token)
        st = uisettings.load_settings(self.cfg_dict)
        return ToolDispatcher(agent, scope, capture={"enabled": st["capture_pcaps"],
                                                     "cap_mb": st["pcap_cap_mb"]})

    # ---------- planner ----------
    def run_planner(self, task_id: str) -> dict:
        task = self.g.get_task(task_id)
        cid = task["company_id"]
        system = _load_prompt("planner.md")
        user = textwrap.dedent(f"""\
            GOAL: {task['goal']}

            SCOPE:
            {self._scope_block(cid)}

            ASSET GRAPH:
            {self._assets_block(cid)}

            FACTS:
            {self._facts_block(task_id)}

            FINDINGS:
            {self._findings_block(task_id)}

            OPEN INTENTS (frontier): {self.g.frontier_count(task_id)}

            INTENTS ALREADY DISPATCHED (newest first; do not repeat these):
            {self._intents_block(task_id)}
            {self._planner_notes_block(task_id)}
            Decide the next directions. Dispatch 0..N intents, or prove_goal, or done.
        """)
        decision, res = self._llm("planner").decide(system, user)
        self.g.record_llm(task_id, "planner", res.input_tokens, res.output_tokens, res.cost_usd,
                          backend=res.backend)
        self.g.add_spend(task_id, turns=1, tokens=res.input_tokens + res.output_tokens)
        return decision

    def _repeat_intent(self, task_id: str, summary) -> int | None:
        """Minutes since an identical intent (case/whitespace-insensitive) was
        dispatched in this task inside the repeat window, else None."""
        window = self._repeat_window_s()
        if not window:
            return None
        want = " ".join(str(summary).casefold().split())
        t = time.time()
        for r in self.g.recent_intents(task_id, limit=200):
            if t - r["created_at"] > window:
                break
            if " ".join(str(r["summary"]).casefold().split()) == want:
                return max(0, int((t - r["created_at"]) // 60))
        return None

    def apply_planner(self, task_id: str, decision: dict) -> str:
        """Returns 'proved' | 'done' | 'dispatched' | 'idle'. A single bad action
        is logged and skipped rather than aborting the task."""
        outcome = "idle"
        for act in decision.get("actions", []):
            t = act.get("type")
            try:
                if t == "dispatch_intent":
                    summary = act.get("summary", "intent")
                    dup = self._repeat_intent(task_id, summary)
                    if dup is not None:            # 0 = less than a minute ago
                        self._planner_notes.setdefault(task_id, []).append(
                            f"NOT dispatched (repeat): {str(summary)[:160]!r} was already "
                            f"dispatched {dup} min ago. Dispatch a different direction, "
                            "or done if nothing new is worth testing.")
                        log.info("repeat intent skipped — %s", logkit.kv(
                            task=task_id[:8], summary=str(summary)[:160], minutes_ago=dup))
                        continue
                    self.g.add_intent(task_id, summary,
                                      act.get("detail", ""), act.get("asset_ids"))
                    outcome = "dispatched"
                elif t == "prove_goal":
                    self.g.add_fact(task_id, "GOAL PROVEN", act.get("rationale", ""))
                    return "proved"
                elif t == "done":
                    if outcome != "dispatched":
                        outcome = "done"
            except Exception as e:
                log.error("planner action skipped — %s", logkit.kv(
                    task=task_id[:8], action=t, error=str(e)), exc_info=True)
        return outcome

    # ---------- worker ----------
    def _rule_driver(self, automation: dict) -> RuleDriver:
        if automation["pb_mode"] == "off":
            return RuleDriver([])
        try:
            rules = playbooks.load_rules(self.cfg_dict, automation["pb_enabled_packs"])
        except Exception as e:
            log.error("playbook load failed — %s", logkit.kv(
                error=str(e), hint="check the playbooks/ folder for a malformed pack"),
                exc_info=True)
            rules = []
        return RuleDriver(rules)

    def run_worker(self, task_id: str, intent: dict) -> None:
        task = self.g.get_task(task_id)
        cid = task["company_id"]
        automation = self._automation(cid)
        mode = automation["pb_mode"]
        system = _load_prompt("worker.md")
        dispatcher = self._dispatcher(cid)
        rdriver = self._rule_driver(automation)
        last_output = "(no tool run yet)"
        last_obs_id = None   # most recent tool observation, for yield attribution
        runs: list[dict] = []   # this intent's commands, for linking findings (0.45.5)

        for turn in range(self.cfg.max_worker_turns):
            turns_left, tokens_left = self.g.budget_left(task_id)
            if turns_left <= 0 or tokens_left <= 0:
                _log(f"worker: budget exhausted, stopping intent {intent['id'][:8]}")
                break

            # --- deterministic fast path (assist/auto): a matching playbook rule
            #     runs with NO model turn and NO token spend. Bounded by the
            #     per-task exec budget and the per-intent chain depth, which also
            #     hands the model periodic turns to interpret results. ---
            if mode in ("assist", "auto") and \
               self.g.rule_exec_count(task_id, "rule") < automation["pb_max_tool_execs"] and \
               self.g.rule_exec_count(task_id, "rule", intent["id"]) < automation["pb_max_chain_depth"]:
                decision = rdriver.next_action(self.g.list_assets(cid),
                                               self.g.exec_fingerprints(task_id))
                if decision:
                    meta = decision["_meta"]
                    self.g.record_exec(task_id, meta["fingerprint"], "rule", intent["id"])
                    act = decision["actions"][0]
                    last_output = self._exec_tool(task_id, intent, act, dispatcher,
                                                  source="rule", runs=runs)
                    scope_block = 1 if "SCOPE DENIED" in last_output else 0
                    est = self.g.avg_llm_tokens(meta["signature"])
                    last_obs_id = self.g.record_observation(
                        meta["signature"], act["tool"], meta["args_sig"], "rule",
                        company_id=cid, task_id=task_id, rule_id=meta["rule_id"],
                        est_tokens=est, scope_block=scope_block)
                    log.debug("playbook handled decision — %s", logkit.kv(
                        task=task_id[:8], rule=meta["rule_id"], tool=act["tool"],
                        saved_tokens=est))
                    continue   # next turn: try the next rule-driven command

            # --- model turn. Always for off/suggest; for assist/auto only when no
            #     rule applied (coverage gap) or the chain cap was reached. ---
            user = textwrap.dedent(f"""\
                INTENT: {intent['summary']}
                DETAIL: {intent.get('detail','')}

                SCOPE:
                {self._scope_block(cid)}

                KNOWN ASSETS:
                {self._assets_block(cid)}

                KNOWN FACTS:
                {self._facts_block(task_id)}

                PREVIOUS TOOL OUTPUT:
                {last_output}

                Turn {turn+1}/{self.cfg.max_worker_turns}. Decide next actions.
            """)
            try:
                decision, res = self._llm("worker").decide(system, user)
            except LLMRateLimitError as e:
                # Subscription usage/rate limit after retries were exhausted. Don't
                # burn the rest of the intent's turns hammering it; stop this intent.
                # The next planner round will see the same limit and pause the task.
                _log(f"worker LLM rate-limited: {e}")
                log.warning("worker reasoning rate-limited — %s",
                            logkit.kv(task=task_id[:8], intent=intent["id"][:8],
                                      turn=turn + 1, error=str(e),
                                      hint=_pause_hint(e)))
                break
            except LLMError as e:
                _log(f"worker LLM error: {e}")
                log.error("worker reasoning failed — %s",
                          logkit.kv(task=task_id[:8], intent=intent["id"][:8],
                                    turn=turn + 1, error=str(e)), exc_info=True)
                break
            self.g.record_llm(task_id, "worker", res.input_tokens, res.output_tokens, res.cost_usd,
                              backend=res.backend)
            self.g.add_spend(task_id, turns=1, tokens=res.input_tokens + res.output_tokens)
            turn_tokens = res.input_tokens + res.output_tokens

            done = False
            ran_tool = False
            for act in decision.get("actions", []):
                tp = act.get("type")
                try:
                    if tp == "run_tool" and not ran_tool:
                        ran_tool = True
                        tool = act.get("tool", "")
                        targs = act.get("args", {}) or {}
                        # Observe the model's choice for learning + would-save, and
                        # fingerprint it so a later rule won't repeat the command.
                        if mode != "off":
                            cls = classify_llm_action(
                                rdriver.rules, self.g.list_assets(cid), tool, targs)
                            self.g.record_exec(
                                task_id, playbooks.fingerprint(tool, targs), "llm",
                                intent["id"])
                        last_output = self._exec_tool(task_id, intent, act, dispatcher,
                                                      runs=runs)
                        if mode != "off":
                            scope_block = 1 if "SCOPE DENIED" in last_output else 0
                            if not cls["covering_rule"] and not playbooks.promotable(
                                    cls["signature"], cls["args_sig"])[0]:
                                # Can never become a rule: count it for the KPIs,
                                # store nothing about it (0.42.0).
                                self.g.count_unpromotable(cid, turn_tokens)
                                last_obs_id = ""
                                log.debug("unpromotable LLM decision counted, not stored — %s",
                                          logkit.kv(task=task_id[:8], tool=tool,
                                                    signature=cls["signature"]))
                            else:
                                last_obs_id = self.g.record_observation(
                                    cls["signature"], tool, cls["args_sig"], "llm",
                                    company_id=cid, task_id=task_id,
                                    rule_id=cls["covering_rule"], est_tokens=turn_tokens,
                                    scope_block=scope_block)
                    elif tp == "insert_assets":
                        # Model-proposed assets become future targets, so a
                        # network-looking value must be in scope. Out-of-scope
                        # ones are kept as ONE fact (still visible, never targeted).
                        oos = []
                        for a in act.get("assets", []):
                            val = str(a.get("value", ""))
                            if looks_like_target(val):
                                d = dispatcher.scope.check(val)
                                if not d.allowed:
                                    oos.append(f"{a.get('kind', 'endpoint')}: {val} ({d.reason})")
                                    continue
                            aid = self.g.upsert_asset(cid, a.get("kind", "endpoint"), val)
                            self.g.anchor("intent", intent["id"], aid)
                        if oos:
                            log.warning("out-of-scope assets not inserted — %s", logkit.kv(
                                task=task_id[:8], count=len(oos), first=oos[0][:200]))
                            self.g.add_fact(
                                task_id, f"{len(oos)} out-of-scope asset(s) observed (not added)",
                                "\n".join(oos[:50]), intent_id=intent["id"])
                    elif tp == "record_fact":
                        self.g.add_fact(task_id, act.get("summary", "fact"),
                                        act.get("detail", ""), intent_id=intent["id"],
                                        asset_ids=act.get("asset_ids"))
                        self.g.set_observation_yield(last_obs_id, "fact")
                    elif tp == "record_finding":
                        trace_id, traffic_id = self._finding_link(
                            runs, act.get("evidence", ""))
                        self.g.add_finding(
                            task_id, act.get("title", "finding"),
                            severity=act.get("severity", "info"),
                            description=act.get("description", ""),
                            evidence=act.get("evidence", ""),
                            poe=act.get("poe", "asserted"),
                            intent_id=intent["id"], asset_ids=act.get("asset_ids"),
                            trace_id=trace_id, traffic_id=traffic_id)
                        self.g.set_observation_yield(last_obs_id, "finding")
                        log.info("finding recorded — %s", logkit.kv(
                            task=task_id[:8], severity=act.get("severity", "info"),
                            title=act.get("title", "finding")))
                    elif tp == "done":
                        done = True
                except Exception as e:
                    log.error("worker action skipped — %s", logkit.kv(
                        task=task_id[:8], intent=intent["id"][:8], action=tp,
                        error=str(e)), exc_info=True)
            if done:
                break
        self.g.finish_intent(intent["id"], "done")

        # Guardrailed auto-promotion of recurring model decisions (auto mode only).
        if mode == "auto":
            try:
                promoted = learning.auto_promote(self.cfg_dict, self.g, automation)
                if promoted:
                    _log(f"auto-promoted {len(promoted)} playbook rule(s): "
                         f"{', '.join(promoted)}")
            except Exception as e:
                log.error("auto-promotion failed — %s", logkit.kv(error=str(e)),
                          exc_info=True)

    def _repeat_window_s(self) -> float:
        return uisettings.load_settings(self.cfg_dict)["repeat_window_minutes"] * 60

    def _repeat_tool_result(self, task_id: str, intent: dict, tool: str,
                            args: dict, runs: list | None = None) -> str | None:
        """Repeat guard (Settings -> repeat window). None = run it. Otherwise the
        identical call already ran OK in THIS task inside the window: don't run it
        again, hand the model that run's output. A re-scan later (window passed)
        or in another task always runs."""
        window = self._repeat_window_s()
        if not window or not isinstance(args, dict):
            return None
        prev = self.g.recent_identical_trace(task_id, tool, args, time.time() - window)
        if not prev:
            return None
        if runs is not None:
            # The model sees THAT run's output, so a finding links to it.
            runs.append({"trace_id": prev["id"],
                         "traffic_id": self.g.traffic_for_trace(prev["id"]), "ok": True})
        ago = max(0, int((time.time() - prev["created_at"]) // 60))
        log.info("repeat tool call skipped — %s", logkit.kv(
            task=task_id[:8], intent=(intent.get("id") or "")[:8], tool=tool,
            previous=prev["id"][:8], minutes_ago=ago, args=_args_json(args, 500)))
        try:
            argv = " ".join(json.loads(prev["argv"] or "[]"))
        except (TypeError, ValueError):
            argv = tool
        body = (f"TOOL {tool} NOT RUN: this exact call already ran in this task {ago} min "
                f"ago (repeat window {int(window // 60)} min). Its output is below; "
                f"use it, or try a DIFFERENT tool or different args.\n"
                f"$ {argv}\n(exit {prev['exit_code']}, {prev['duration_ms']}ms)\n"
                f"{(prev['stdout'] or '')[:max(500, self.cfg.tool_output_chars)]}")
        return frame_untrusted(body) if self.cfg.untrusted_boundary else body

    def _await_approval(self, task_id: str, intent: dict, tool: str, args: dict,
                        source: str, dispatcher: ToolDispatcher) -> str | None:
        """Operator approval gate (Settings -> approve tool calls). None = run it;
        else the refusal text fed back as the tool result. Calls the harness would
        refuse anyway (scope, unknown tool) are never put to the operator."""
        s = uisettings.load_settings(self.cfg_dict)
        mode = s["approve_tool_calls"]
        if mode == "off" or (mode == "llm" and source in ("rule", "replay")):
            return None
        if dispatcher.precheck(tool, args):
            return None                    # dispatch() refuses + records it as usual
        aid = self.g.add_approval(task_id, intent.get("id"), tool, args, source)
        _log(f"waiting for operator approval of {tool} ({aid[:8]})")
        log.info("tool call awaiting approval — %s", logkit.kv(
            task=task_id[:8], approval=aid[:8], tool=tool, source=source,
            args=_args_json(args, 500)))
        timeout = s["approval_timeout_minutes"] * 60
        start = time.monotonic()
        while True:
            a = self.g.get_approval(aid) or {}
            if a.get("status") == "approved":
                _log(f"tool call {aid[:8]} approved by {a.get('decided_by') or 'operator'}")
                return None
            if a.get("status") in ("denied", "expired"):
                break
            if timeout and time.monotonic() - start > timeout:
                self.g.decide_approval(aid, "expired", "no decision within "
                                       f"{s['approval_timeout_minutes']} min", "timeout")
                a = self.g.get_approval(aid) or a
                break
            self.g.touch_task(task_id)     # waiting is not a stall
            time.sleep(APPROVAL_POLL_SECONDS)
        why = a.get("note") or ("timed out" if a.get("status") == "expired" else "")
        log.warning("tool call not approved — %s", logkit.kv(
            task=task_id[:8], approval=aid[:8], tool=tool, status=a.get("status"),
            note=why))
        body = (f"TOOL {tool} NOT RUN: the operator {a.get('status', 'denied')} this call"
                f"{': ' + why if why else ''}. Choose a different approach.")
        return frame_untrusted(body) if self.cfg.untrusted_boundary else body

    def _exec_tool(self, task_id: str, intent: dict, act: dict,
                   dispatcher: ToolDispatcher, source: str = "llm",
                   runs: list | None = None, role: str = "worker") -> str:
        """Run one tool call and return its (framed) output for the model.
        `runs`, when given, gets {trace_id, traffic_id, ok} for every command
        whose output the model is shown, so a later finding can name it."""
        tool = act.get("tool", "")
        args = act.get("args", {}) or {}
        if source == "llm":
            repeat = self._repeat_tool_result(task_id, intent, tool, args, runs)
            if repeat is not None:
                return repeat
        refused = self._await_approval(task_id, intent, tool, args, source, dispatcher)
        if refused is not None:
            return refused
        task = self.g.get_task(task_id)
        cid = task["company_id"] if task else None
        scfg = {"db_path": self.cfg.db_path}
        # The requested args, exactly as the model/playbook asked. Recorded even
        # when the tool is refused before an argv exists (e.g. bash disabled),
        # so a failure can always be traced back to what was actually attempted.
        args_json = _args_json(args)
        log.debug("tool dispatch — %s", logkit.kv(
            task=task_id[:8], intent=(intent.get("id") or "")[:8], tool=tool,
            target=args.get("target"), args=args_json))
        result = dispatcher.dispatch(tool, args)
        trace_id = self.g.add_trace(task_id, role, tool, result.argv, result.stdout,
                                    result.stderr, result.exit_code, result.duration_ms,
                                    intent_id=intent.get("id"), args=args)
        traffic_id = None
        # Per-task scan file + commands log (AutoRecon-style, segregated on disk).
        if cid:
            scan_file = storage.save_scan(
                scfg, cid, task_id, tool, str(args.get("target", "")),
                result.argv, result.stdout, result.stderr, result.exit_code,
                result.duration_ms, error=result.error, args=args)
            if scan_file:
                self.g.set_trace_scan_file(trace_id, scan_file)
        self._store_capture(task_id, cid, trace_id, tool, args, result)
        ctx = logkit.kv(task=task_id[:8], tool=tool, exit=result.exit_code,
                        ms=result.duration_ms, argv=" ".join(result.argv))
        if not result.ok:
            if str(result.error).startswith(("SCOPE DENIED", "INVALID ARGS")):
                log.warning("tool blocked — %s", logkit.kv(
                    task=task_id[:8], tool=tool, reason=result.error,
                    args=args_json))
            else:
                log.error("tool failed — %s", logkit.kv(
                    task=task_id[:8], intent=(intent.get("id") or "")[:8],
                    tool=tool, error=result.error, args=args_json,
                    argv=" ".join(result.argv) or None,
                    stderr=(result.stderr or "")[:300],
                    hint="args= is what the worker requested; see the task's "
                         "scans/_commands.log and the traces table for the full record"))
        else:
            log.debug("tool ok — %s", ctx)
        if result.traffic:
            tr = result.traffic
            traffic_id = self.g.add_traffic(
                task_id, tr.get("method", ""), tr.get("url", ""),
                tr.get("status_code", 0), tr.get("req_headers", {}),
                tr.get("req_body", ""), tr.get("resp_headers", {}),
                tr.get("resp_body", ""), trace_id=trace_id)
            if cid:
                storage.write_evidence(scfg, cid, task_id, traffic_id, tr)
        if runs is not None:
            runs.append({"trace_id": trace_id, "traffic_id": traffic_id,
                         "ok": bool(result.ok)})
        if not result.ok and result.timed_out and (result.stdout or result.stderr):
            # 0.48.0: a timeout keeps what the tool printed before it was killed
            body = (f"TOOL {tool} TIMED OUT: {result.error}\n$ {' '.join(result.argv)}\n"
                    f"(partial output before the timeout)\n"
                    f"{result.stdout[:max(500, self.cfg.tool_output_chars)]}"
                    + (f"\n-- stderr --\n{result.stderr[:2000]}" if result.stderr else ""))
        elif not result.ok:
            body = f"TOOL {tool} FAILED: {result.error}\n{result.stderr[:2000]}"
        else:
            body = (f"$ {' '.join(result.argv)}\n(exit {result.exit_code}, "
                    f"{result.duration_ms}ms)\n{result.stdout[:max(500, self.cfg.tool_output_chars)]}")
        return frame_untrusted(body) if self.cfg.untrusted_boundary else body

    def _store_capture(self, task_id: str, cid: str | None, trace_id: str, tool: str,
                       args: dict, result) -> None:
        """Save a run's packet capture (files into scans/, stats into
        pcap_captures). Runs refused before reaching the agent have no capture
        report and get no row. Temp files are always released."""
        info = getattr(result, "capture", None)
        try:
            if not info:
                return
            names = {}
            if cid and result.capture_files:
                names = storage.save_capture({"db_path": self.cfg.db_path}, cid,
                                             task_id, trace_id, result.capture_files)
            self.g.add_pcap_capture(task_id, trace_id, tool, str(args.get("target", "")),
                                    {**info, **names, "duration_ms": result.duration_ms})
            if info.get("status") == "failed":
                log.warning("packet capture failed — %s", logkit.kv(
                    task=task_id[:8], tool=tool, reason=info.get("reason"),
                    hint="check pasta on the tools host: `pasta --config-net -- true` "
                         "as the agent user; see the agent /health capture field"))
        except Exception as e:   # a capture problem must not fail the run
            log.error("storing packet capture failed — %s", logkit.kv(
                task=task_id[:8], tool=tool, error=e,
                hint="check disk space and permissions on the task's scans/ folder"),
                exc_info=True)
        finally:
            if hasattr(result, "release"):
                result.release()

    def _finding_link(self, runs: list[dict], evidence: str) -> tuple:
        """(trace_id, traffic_id) for a finding the worker records: the newest
        command whose output contains the evidence, else the last command that
        ran OK, else the last command. (None, None) when nothing ran."""
        if not runs:
            return None, None
        outputs = self.g.trace_outputs([r["trace_id"] for r in runs])
        pick = (evidence_mod.pick(evidence, reversed(runs),
                                  lambda r: outputs.get(r["trace_id"], ""))
                or next((r for r in reversed(runs) if r["ok"]), None)
                or runs[-1])
        return pick["trace_id"], pick["traffic_id"]

    # ---------- retester ----------
    def run_retester(self, finding_id: str, note: str = "",
                     retest_id: str | None = None) -> dict:
        """Re-check one finding (0.50.0). Runs the retest job `retest_id` (the
        WebUI queues it); without one (CLI) a job is created and run now.

        1. Replay: the finding's recorded command is re-run with the same args
           (scope is checked again). If the evidence quote appears verbatim the
           verdict is still_reproducible, with no model call. Replay alone never
           concludes "fixed" (a WAF or a flaky response looks the same).
        2. Otherwise the model retester, at most `retest_max_turns` turns, ONE
           run_tool per turn, shown the replay output.
        A usage/rate limit (or local model server down) marks the job
        interrupted; another model error marks it failed. Never raises for
        those; returns {retest_id, status, result?, note?, error?}."""
        finding = self.g.get_finding(finding_id)
        if not finding:
            raise ValueError("no such finding")
        if retest_id is None:
            retest_id = self.g.queue_retest(finding_id, note, "cli")
        job = self.g.get_retest(retest_id) or {}
        note = note or job.get("fix_note") or ""
        task_id = finding["task_id"]
        task = self.g.get_task(task_id)
        cid = task["company_id"]
        intent = {"id": finding["intent_id"]}
        self.g.set_retest_status(retest_id, "running")
        _log(f"retest {retest_id[:8]} of finding {finding_id[:8]} starting")
        runs: list[dict] = []
        tokens = 0

        def progress():
            self.g.update_retest_progress(retest_id, [r["trace_id"] for r in runs], tokens)

        def finish(result, rnote, source):
            self.g.finish_retest(retest_id, result, rnote, source,
                                 [r["trace_id"] for r in runs], tokens)
            log.info("retest finished — %s", logkit.kv(
                retest=retest_id[:8], finding=finding_id[:8], result=result, source=source,
                tokens=tokens, commands=len(runs)))
            return {"retest_id": retest_id, "status": "done", "result": result, "note": rnote}

        def stop(status, err, hint):
            progress()
            self.g.set_retest_status(retest_id, status, err)
            log.error("retest %s — %s", status, logkit.kv(
                retest=retest_id[:8], finding=finding_id[:8], error=err, hint=hint))
            return {"retest_id": retest_id, "status": status, "error": err}

        try:
            dispatcher = self._dispatcher(cid)
            # ---- 1. deterministic replay of the recorded command ----
            replay_out = "(no recorded command to replay)"
            orig = self.g.get_trace(finding["trace_id"]) if finding.get("trace_id") else None
            try:
                args = json.loads((orig or {}).get("args") or "{}")
            except (TypeError, ValueError):
                args = {}
            if orig and orig.get("tool") and not (isinstance(args, dict) and args):
                replay_out = ("(the recorded command has no stored arguments (recorded "
                              "before 0.26.1); not replayed)")
            elif orig and orig.get("tool"):
                replay_out = self._exec_tool(task_id, intent, {"tool": orig["tool"], "args": args},
                                             dispatcher, source="replay", runs=runs,
                                             role="retester")
                progress()
                quote = (finding.get("evidence") or "").strip()
                out = self.g.trace_outputs([runs[-1]["trace_id"]]).get(runs[-1]["trace_id"], "")
                if runs[-1]["ok"] and len(quote) >= evidence_mod.MIN_QUOTE \
                        and evidence_mod.exact_ranges(quote, out):
                    return finish("still_reproducible",
                                  "replayed the original command; the evidence appears again",
                                  "replay")

            # ---- 2. model retester ----
            system = _load_prompt("retester.md")
            last_output = "(no tool run yet)"
            max_turns = uisettings.load_settings(self.cfg_dict)["retest_max_turns"]
            for _turn in range(max_turns):
                user = textwrap.dedent(f"""\
                    FINDING: {finding['title']}
                    SEVERITY: {finding['severity']}
                    DESCRIPTION: {finding['description']}
                    ORIGINAL EVIDENCE: {finding['evidence'][:2000]}
                    FIX / CHANGED CONDITIONS: {note or '(none given)'}

                    SCOPE:
                    {self._scope_block(cid)}

                    REPLAY OUTPUT (the original command, re-run now):
                    {replay_out}

                    PREVIOUS TOOL OUTPUT:
                    {last_output}

                    Decide whether it still reproduces.
                """)
                decision, res = self._llm("retester").decide(system, user)
                self.g.record_llm(task_id, "retester", res.input_tokens, res.output_tokens,
                                  res.cost_usd, backend=res.backend)
                tokens += (res.input_tokens or 0) + (res.output_tokens or 0)
                ran_tool = False
                for act in decision.get("actions", []):
                    typ = act.get("type")
                    if typ == "record_finding_retest_result":
                        return finish(act.get("result", "cannot_confirm"),
                                      str(act.get("note", "")), "llm")
                    if typ == "run_tool" and not ran_tool:
                        ran_tool = True          # ONE tool per turn, like workers
                        last_output = self._exec_tool(task_id, intent, act, dispatcher,
                                                      source="retester", runs=runs,
                                                      role="retester")
                        progress()
                    elif typ == "run_tool":
                        last_output += ("\nHARNESS: only ONE run_tool per turn; the "
                                        "extra call was not run.")
                progress()
            return finish("cannot_confirm",
                          f"no verdict after {max_turns} turns (inconclusive)", "llm")
        except LLMRateLimitError as e:
            return stop("interrupted", str(e),
                        "reasoner usage/rate limit, or the local model server is down; "
                        "retest it again later")
        except LLMError as e:
            return stop("failed", str(e),
                        "the reasoner returned an error or no usable JSON; see the "
                        "llm logs, then retest again")
        except Exception as e:   # a crash fails the job, not the queue
            log.error("retest crashed — %s", logkit.kv(
                retest=retest_id[:8], finding=finding_id[:8], error=str(e),
                hint="see the traceback; the retest is marked failed"), exc_info=True)
            progress()
            self.g.set_retest_status(retest_id, "failed", f"{type(e).__name__}: {e}")
            return {"retest_id": retest_id, "status": "failed", "error": str(e)}

    # ---------- top-level ----------
    def run_task(self, task_id: str) -> dict:
        task = self.g.get_task(task_id)
        if not task:
            raise ValueError("no such task")
        _log(f"starting task {task_id[:8]} — goal: {task['goal']!r}")
        self.g.set_task_status(task_id, "running")
        # Approvals still pending from an earlier, cut-off run can never be acted on.
        self.g.expire_pending_approvals(task_id)

        # Preflight: tool agent reachable?
        try:
            health = self._dispatcher(task["company_id"]).agent.health()
            _log(f"tool-agent healthy: {health.get('tools', [])[:6]}...")
        except Exception as e:  # noqa: BLE001
            _log(f"WARNING: tool-agent not reachable ({e}). Workers will record "
                 f"tool failures but the planner can still reason.")
            log.error("tool-agent unreachable — %s", logkit.kv(
                task=task_id[:8], agent_url=self.cfg.agent_url, error=str(e),
                hint="check the artexnx-agent service and agent_url/agent_token"))

        for rnd in range(self.cfg.max_planner_rounds):
            turns_left, tokens_left = self.g.budget_left(task_id)
            if turns_left <= 0 or tokens_left <= 0:
                # Stopped by the task's OWN turn/token budget. 'capped' is a final
                # state (restart tops the budget up). Not to be confused with LLM
                # subscription exhaustion, which is a separate concern.
                _log("budget exhausted -> capped")
                self.g.set_task_status(task_id, "capped")
                break
            _log(f"planner round {rnd+1} (budget turns left={turns_left})")
            try:
                decision = self.run_planner(task_id)
            except LLMRateLimitError as e:
                # Reasoning subscription usage/rate limit (retries already
                # exhausted in the driver). Pause the task rather than marking it a
                # crash: 'interrupted' is non-final and auto-resume re-queues it.
                _log(f"planner LLM rate-limited -> interrupted: {e}")
                log.warning("planner reasoning rate-limited — %s", logkit.kv(
                    task=task_id[:8], round=rnd + 1, error=str(e),
                    hint=_pause_hint(e)))
                self.g.set_task_status(task_id, "interrupted")
                return {"status": "interrupted", "error": str(e)}
            except LLMError as e:
                _log(f"planner LLM error: {e}")
                log.error("planner reasoning failed — %s", logkit.kv(
                    task=task_id[:8], round=rnd + 1, error=str(e),
                    hint="reasoner=claude: is the 'claude' CLI installed and logged in "
                         "(claude --version)? reasoner=local: is llama-server up at "
                         "llm_url, and does the model answer in the expected format?"),
                    exc_info=True)
                self.g.set_task_status(task_id, "failed")
                return {"status": "failed", "error": str(e)}
            outcome = self.apply_planner(task_id, decision)
            _log(f"planner outcome: {outcome} — {decision.get('thought','')[:160]}")
            if outcome == "proved":
                self.g.set_task_status(task_id, "done")
                break
            if outcome == "done" and self.g.frontier_count(task_id) == 0:
                self.g.set_task_status(task_id, "done")
                break
            # drain the frontier with workers
            while True:
                intent = self.g.claim_next_intent(task_id)
                if not intent:
                    break
                _log(f"  worker claims intent {intent['id'][:8]}: {intent['summary'][:80]}")
                self.run_worker(task_id, intent)
                turns_left, _ = self.g.budget_left(task_id)
                if turns_left <= 0:
                    break
        else:
            # Ran out of planner rounds (max_planner_rounds) without the planner
            # declaring the goal proved/done: a limit stopped it, so 'capped'.
            _log("planner round limit reached -> capped")
            self.g.set_task_status(task_id, "capped")

        final = self.g.get_task(task_id)
        return {
            "status": final["status"],
            "findings": self.g.list_findings(task_id),
            "facts": len(self.g.list_facts(task_id)),
            "spent_turns": final["spent_turns"],
            "spent_tokens": final["spent_tokens"],
        }
