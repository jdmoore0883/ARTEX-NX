"""
Dual-graph store for ARTEX-NX.

Two linked graphs, exactly like ARTEX, but on SQLite instead of PostgreSQL:

  * Asset graph (shared across tasks): company -> root_domain -> subdomain ->
    service -> endpoint. The source of truth for "what exists".
  * Exploration graph (per task): goal -> intent -> fact -> finding -> hint,
    connected by spawns / yields / derived_from / proves edges.

Anchors tie exploration nodes to concrete assets, which powers coverage.

The store is deliberately dependency-free (stdlib sqlite3) so it runs anywhere
the harness or the WebUI runs.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any, ClassVar

SCHEMA = r"""
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- ---------- Asset graph (shared) ----------
CREATE TABLE IF NOT EXISTS companies (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    client_name TEXT DEFAULT '',
    logo_path   TEXT DEFAULT '',
    logo_mime   TEXT DEFAULT '',
    created_at  REAL NOT NULL
);

-- Client contacts (people) for an engagement
CREATE TABLE IF NOT EXISTS contacts (
    id          TEXT PRIMARY KEY,
    company_id  TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    role        TEXT DEFAULT '',
    is_primary  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);

-- Contact methods for a person (one preferred, others alternate)
CREATE TABLE IF NOT EXISTS contact_methods (
    id          TEXT PRIMARY KEY,
    contact_id  TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,         -- email | phone | slack | signal | other
    value       TEXT NOT NULL,
    preferred   INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);

-- Scope rows define the coverage denominator; assets outside declared scope
-- are not explored.
CREATE TABLE IF NOT EXISTS scopes (
    id          TEXT PRIMARY KEY,
    company_id  TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,              -- include | exclude
    value       TEXT NOT NULL,              -- domain / cidr / url pattern
    note        TEXT DEFAULT '',
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS assets (
    id          TEXT PRIMARY KEY,
    company_id  TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,              -- root_domain|subdomain|ip|service|app|endpoint
    value       TEXT NOT NULL,             -- the dedup key (host, host:port, url ...)
    parent_id   TEXT REFERENCES assets(id) ON DELETE SET NULL,
    attrs       TEXT DEFAULT '{}',          -- JSON blob of extra observations
    created_at  REAL NOT NULL,
    UNIQUE(company_id, kind, value)
);

-- ---------- Exploration graph (per task) ----------
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    company_id  TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    goal        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'created',  -- created|running|done|capped|failed|stopped|interrupted
    budget_turns   INTEGER NOT NULL DEFAULT 40,
    budget_tokens  INTEGER NOT NULL DEFAULT 1500000,
    spent_turns    INTEGER NOT NULL DEFAULT 0,
    spent_tokens   INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

-- intents are the planner's dispatched directions
CREATE TABLE IF NOT EXISTS intents (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    summary     TEXT NOT NULL,
    detail      TEXT DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'frontier',  -- frontier|claimed|done|failed
    created_at  REAL NOT NULL,
    claimed_at  REAL,
    done_at     REAL
);

CREATE TABLE IF NOT EXISTS facts (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    intent_id   TEXT REFERENCES intents(id) ON DELETE SET NULL,
    summary     TEXT NOT NULL,
    detail      TEXT DEFAULT '',
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS findings (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    intent_id   TEXT REFERENCES intents(id) ON DELETE SET NULL,
    title       TEXT NOT NULL,
    severity    TEXT NOT NULL DEFAULT 'info',   -- info|low|medium|high|critical
    status      TEXT NOT NULL DEFAULT 'open',   -- open|verified|fixed|false_positive
    poe         TEXT NOT NULL DEFAULT 'asserted', -- asserted|observed|proven
    description TEXT DEFAULT '',
    evidence    TEXT DEFAULT '',                -- verbatim quote(s)
    traffic_id  TEXT REFERENCES traffic(id) ON DELETE SET NULL,
    trace_id    TEXT REFERENCES traces(id) ON DELETE SET NULL, -- command that produced it (0.45.5)
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

-- anchors link exploration nodes to assets (node_id can be intent/fact/finding)
CREATE TABLE IF NOT EXISTS anchors (
    id          TEXT PRIMARY KEY,
    node_kind   TEXT NOT NULL,     -- intent|fact|finding
    node_id     TEXT NOT NULL,
    asset_id    TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    UNIQUE(node_kind, node_id, asset_id)
);

-- Captured HTTP evidence (what the recording proxy produced in ARTEX)
CREATE TABLE IF NOT EXISTS traffic (
    id          TEXT PRIMARY KEY,
    task_id     TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    method      TEXT,
    url         TEXT,
    req_headers TEXT DEFAULT '{}',
    req_body    TEXT DEFAULT '',
    status_code INTEGER,
    resp_headers TEXT DEFAULT '{}',
    resp_body   TEXT DEFAULT '',
    trace_id    TEXT REFERENCES traces(id) ON DELETE SET NULL, -- command that produced it (0.45.5)
    created_at  REAL NOT NULL
);

-- Worker execution traces: every tool call, raw I/O, shared across workers
CREATE TABLE IF NOT EXISTS traces (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    intent_id   TEXT REFERENCES intents(id) ON DELETE SET NULL,
    role        TEXT NOT NULL,     -- planner|worker|retester
    tool        TEXT,
    argv        TEXT DEFAULT '[]',
    args        TEXT DEFAULT '{}', -- requested tool args (kept even if never executed)
    scan_file   TEXT DEFAULT '',   -- output file in the task's scans/ (0.47.0; full copy)
    stdout      TEXT DEFAULT '',
    stderr      TEXT DEFAULT '',
    exit_code   INTEGER,
    duration_ms INTEGER,
    created_at  REAL NOT NULL
);

-- per-command packet captures (0.48.0): one row per traced run that asked for
-- one, whatever happened (captured / unavailable / failed / disabled), so pcap
-- sizes can be analysed. Files live in the task's scans/ folder.
CREATE TABLE IF NOT EXISTS pcap_captures (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    trace_id      TEXT REFERENCES traces(id) ON DELETE CASCADE,
    tool          TEXT DEFAULT '',
    target        TEXT DEFAULT '',
    status        TEXT NOT NULL,
    reason        TEXT DEFAULT '',
    bytes_total   INTEGER DEFAULT 0,
    packets_total INTEGER DEFAULT 0,
    bytes_kept    INTEGER DEFAULT 0,
    packets_kept  INTEGER DEFAULT 0,
    truncated     INTEGER DEFAULT 0,
    cap_bytes     INTEGER DEFAULT 0,
    keys_bytes    INTEGER DEFAULT 0,
    dsb_bytes     INTEGER DEFAULT 0,
    pcap_file     TEXT DEFAULT '',
    keys_file     TEXT DEFAULT '',
    dsb_file      TEXT DEFAULT '',
    duration_ms   INTEGER DEFAULT 0,
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pcap_trace ON pcap_captures(trace_id);
CREATE INDEX IF NOT EXISTS idx_pcap_task ON pcap_captures(task_id);

-- LLM accounting (turns driven through the local claude CLI, not an API)
CREATE TABLE IF NOT EXISTS llm_calls (
    id          TEXT PRIMARY KEY,
    task_id     TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cost_usd    REAL DEFAULT 0,
    created_at  REAL NOT NULL,
    backend     TEXT DEFAULT ''
);

-- operator approval of individual tool calls (Settings -> approve tool calls)
CREATE TABLE IF NOT EXISTS tool_approvals (
    id          TEXT PRIMARY KEY,
    task_id     TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    intent_id   TEXT,
    tool        TEXT NOT NULL,
    args        TEXT DEFAULT '{}',
    source      TEXT DEFAULT 'llm',        -- llm | rule | retester
    status      TEXT DEFAULT 'pending',    -- pending | approved | denied | expired
    note        TEXT DEFAULT '',
    decided_by  TEXT DEFAULT '',
    created_at  REAL NOT NULL,
    decided_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_tool_approvals_task ON tool_approvals(task_id, status);

-- retest results for the retester loop
CREATE TABLE IF NOT EXISTS retests (
    id          TEXT PRIMARY KEY,
    finding_id  TEXT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
    result      TEXT NOT NULL,     -- still_reproducible|fixed|cannot_confirm ('' until done)
    note        TEXT DEFAULT '',
    created_at  REAL NOT NULL,
    -- retest jobs (0.50.0)
    status      TEXT DEFAULT 'done',   -- queued|running|done|failed|interrupted
    source      TEXT DEFAULT 'llm',    -- replay|llm|manual
    fix_note    TEXT DEFAULT '',       -- the operator's "what changed" note
    requested_by TEXT DEFAULT '',
    trace_ids   TEXT DEFAULT '[]',     -- the commands this retest ran
    tokens      INTEGER DEFAULT 0,
    error       TEXT DEFAULT '',
    regressed   INTEGER DEFAULT 0,     -- still reproducible on a finding marked fixed
    started_at  REAL,
    finished_at REAL
);

-- ---------- Playbooks engine (deterministic token-reduction layer) ----------
-- Per-engagement automation overrides. GLOBAL defaults live in
-- webui_settings.json (uisettings.py); this table only holds the keys a target
-- overrides. Resolution = {**global_defaults, **overrides}.
CREATE TABLE IF NOT EXISTS playbook_settings (
    company_id  TEXT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    overrides   TEXT NOT NULL DEFAULT '{}',   -- JSON subset of the automation keys
    updated_at  REAL NOT NULL
);

-- Every tool decision the engine makes, abstracted to (signature -> action) so
-- recurring LLM choices can be distilled into rule candidates. Anonymous by
-- construction: a normalized pattern + counters, never target-identifying values
-- (company_id is an opaque uuid kept only for distinct-target counting, and is
-- NOT written into exported packs).
CREATE TABLE IF NOT EXISTS rule_observations (
    id          TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    company_id  TEXT,                 -- opaque; for the distinct-target (M) threshold
    task_id     TEXT,
    signature   TEXT NOT NULL,        -- normalized context key, e.g. "service|http"
    tool        TEXT NOT NULL,
    args_sig    TEXT NOT NULL DEFAULT '{}',  -- canonicalized arg template (JSON)
    source      TEXT NOT NULL,        -- 'rule' (handled locally) | 'llm' (model decided)
    rule_id     TEXT DEFAULT '',      -- set when a rule handled OR would have handled it
    est_tokens  INTEGER DEFAULT 0,    -- rule: projected saving; llm: real turn tokens
    scope_block INTEGER DEFAULT 0,    -- 1 if the chosen command was scope-denied
    yielded     TEXT DEFAULT 'none',  -- finding | fact | none (best-effort outcome)
    promoted    INTEGER DEFAULT 0     -- 1 once this (sig,tool,args_sig) is promoted/dismissed
);

-- LLM tool decisions that can never become a rule (playbooks.promotable() says
-- no: not tied to an asset, fixed target, badly templated) are NOT stored as
-- rule_observations rows (0.42.0). Only these per-company, per-UTC-day counters
-- are kept, so the playbook KPIs and the avg-LLM-turn estimate stay exact.
CREATE TABLE IF NOT EXISTS rule_obs_rollup (
    company_id        TEXT NOT NULL DEFAULT '',  -- opaque, as in rule_observations
    day               TEXT NOT NULL,             -- YYYY-MM-DD (UTC)
    llm_decisions     INTEGER NOT NULL DEFAULT 0,
    llm_tokens        INTEGER NOT NULL DEFAULT 0,
    tokened_decisions INTEGER NOT NULL DEFAULT 0, -- decisions with tokens > 0 (for averages)
    PRIMARY KEY (company_id, day)
);

-- One-shot data migrations that have run (name -> time). Checked per Graph().
CREATE TABLE IF NOT EXISTS schema_marks (
    name    TEXT PRIMARY KEY,
    done_at REAL NOT NULL
);

-- Executed-command fingerprints per task, so chains and restart/continue never
-- re-run an identical command.
CREATE TABLE IF NOT EXISTS playbook_exec (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    intent_id   TEXT,
    fingerprint TEXT NOT NULL,
    source      TEXT NOT NULL,        -- rule | llm
    created_at  REAL NOT NULL,
    UNIQUE(task_id, fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_assets_company ON assets(company_id);
CREATE INDEX IF NOT EXISTS idx_intents_task ON intents(task_id, status);
CREATE INDEX IF NOT EXISTS idx_facts_task ON facts(task_id);
CREATE INDEX IF NOT EXISTS idx_findings_task ON findings(task_id);
CREATE INDEX IF NOT EXISTS idx_traces_task ON traces(task_id);
CREATE INDEX IF NOT EXISTS idx_anchors_node ON anchors(node_kind, node_id);
CREATE INDEX IF NOT EXISTS idx_obs_sig ON rule_observations(signature, tool, args_sig);
CREATE INDEX IF NOT EXISTS idx_obs_company ON rule_observations(company_id);
CREATE INDEX IF NOT EXISTS idx_pexec_task ON playbook_exec(task_id);
"""


def _id() -> str:
    return uuid.uuid4().hex


def now() -> float:
    return time.time()


def canonical_args(args) -> str:
    """Stable text form of tool args for equality checks (key order ignored)."""
    return json.dumps(args or {}, sort_keys=True, default=str)


RETEST_JOB_COLUMNS = (
    ("status", "TEXT DEFAULT 'done'"), ("source", "TEXT DEFAULT 'llm'"),
    ("fix_note", "TEXT DEFAULT ''"), ("requested_by", "TEXT DEFAULT ''"),
    ("trace_ids", "TEXT DEFAULT '[]'"), ("tokens", "INTEGER DEFAULT 0"),
    ("error", "TEXT DEFAULT ''"), ("regressed", "INTEGER DEFAULT 0"),
    ("started_at", "REAL"), ("finished_at", "REAL"))
RETEST_ACTIVE = ("queued", "running")
RETEST_RESULTS = ("still_reproducible", "fixed", "cannot_confirm")

class Graph:
    """Thin SQLite wrapper exposing the dual-graph operations the harness and
    WebUI need. One Graph per process; sqlite3 handles concurrency with WAL."""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self):
        """Add columns introduced after a DB was first created (SQLite has no
        ADD COLUMN IF NOT EXISTS, so check pragma table_info first)."""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(companies)")}
        for name, ddl in (("client_name", "TEXT DEFAULT ''"),
                          ("logo_path", "TEXT DEFAULT ''"),
                          ("logo_mime", "TEXT DEFAULT ''")):
            if name not in cols:
                self._conn.execute(f"ALTER TABLE companies ADD COLUMN {name} {ddl}")
        tcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(traces)")}
        if "args" not in tcols:
            self._conn.execute("ALTER TABLE traces ADD COLUMN args TEXT DEFAULT '{}'")
        if "scan_file" not in tcols:   # 0.47.0
            self._conn.execute("ALTER TABLE traces ADD COLUMN scan_file TEXT DEFAULT ''")
        rcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(retests)")}
        for name, ddl in RETEST_JOB_COLUMNS:          # retest jobs (0.50.0)
            if name not in rcols:
                self._conn.execute(f"ALTER TABLE retests ADD COLUMN {name} {ddl}")
        # Which reasoner served each LLM call (0.35.0: claude | local | fallback).
        lcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(llm_calls)")}
        if "backend" not in lcols:
            self._conn.execute("ALTER TABLE llm_calls ADD COLUMN backend TEXT DEFAULT ''")
        # Resume-after-restart markers (set on a clean service stop; see the WebUI).
        kcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(tasks)")}
        for name, ddl in (("resume_pending", "INTEGER NOT NULL DEFAULT 0"),
                          ("resume_rank", "INTEGER NOT NULL DEFAULT 0")):
            if name not in kcols:
                self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")
        # Before 0.29.0 a budget-exhausted task was left in 'wrapup' forever, and
        # a restart then turned it into 'interrupted'. Both mean "stopped by its
        # own budget" -> 'capped'. Idempotent: only budget-spent rows match.
        # Graph() is built per request, so read first and only write when needed.
        cond = ("status='wrapup' OR (status='interrupted' AND "
                "(spent_turns>=budget_turns OR spent_tokens>=budget_tokens))")
        self.migrated_capped = 0
        if self._conn.execute(f"SELECT 1 FROM tasks WHERE {cond} LIMIT 1").fetchone():
            cur = self._conn.execute(f"UPDATE tasks SET status='capped' WHERE {cond}")
            self.migrated_capped = cur.rowcount or 0
        if self.migrated_capped:
            import logkit  # local: graph.py is otherwise logging-free
            logkit.get_logger().warning("repaired task statuses — %s", logkit.kv(
                capped=self.migrated_capped,
                note="budget-exhausted tasks left as 'wrapup'/'interrupted' by "
                     "older versions are now 'capped'"))
        # 0.45.5: link findings and traffic rows to the command (trace) that
        # produced them. NULL on older rows = no command was recorded.
        for tbl in ("findings", "traffic"):
            have = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})")}
            if "trace_id" not in have:
                self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN trace_id TEXT "
                                   "REFERENCES traces(id) ON DELETE SET NULL")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_traffic_trace ON traffic(trace_id)")
        self._migrate_unpromotable()

    _UNPROMOTABLE_MARK = "0.42.0-unpromotable-rollup"

    def _migrate_unpromotable(self):
        """One-time (0.42.0): fold existing LLM observations that can never be
        promoted into rule_obs_rollup and delete them. Rows a rule covers
        (rule_id set) are kept -- they feed would_save. Guarded by a
        schema_marks row written in the same transaction, so it runs once even
        with the WebUI and CLI opening the DB concurrently."""
        mark = self._UNPROMOTABLE_MARK
        if self._conn.execute("SELECT 1 FROM schema_marks WHERE name=?", (mark,)).fetchone():
            return
        import playbooks  # local: graph.py stays import-light; playbooks imports nothing of ours
        self._conn.commit()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            if self._conn.execute("SELECT 1 FROM schema_marks WHERE name=?",
                                  (mark,)).fetchone():
                self._conn.rollback()
                return
            groups = self._conn.execute(
                "SELECT DISTINCT signature, tool, args_sig FROM rule_observations"
                " WHERE source='llm' AND (rule_id='' OR rule_id IS NULL)").fetchall()
            moved = 0
            for g in groups:
                if playbooks.promotable(g["signature"], g["args_sig"])[0]:
                    continue
                key = (g["signature"], g["tool"], g["args_sig"])
                where = (" WHERE source='llm' AND (rule_id='' OR rule_id IS NULL)"
                         " AND signature=? AND tool=? AND args_sig=?")
                for r in self._conn.execute(
                        "SELECT COALESCE(company_id,'') cid,"
                        " strftime('%Y-%m-%d', created_at, 'unixepoch') day,"
                        " COUNT(*) n, COALESCE(SUM(est_tokens),0) tok,"
                        " SUM(CASE WHEN est_tokens>0 THEN 1 ELSE 0 END) tn"
                        " FROM rule_observations" + where + " GROUP BY 1, 2", key).fetchall():
                    self._rollup_add(self._conn, r["cid"], r["day"], r["n"], r["tok"], r["tn"])
                moved += self._conn.execute(
                    "DELETE FROM rule_observations" + where, key).rowcount or 0
            self._conn.execute("INSERT INTO schema_marks(name, done_at) VALUES(?,?)",
                               (mark, now()))
            self._conn.commit()
        except Exception as e:  # noqa: BLE001 — a start-up migration must never stop the DB opening
            self._conn.rollback()
            import logkit
            logkit.get_logger().error("unpromotable-observation migration failed — %s",
                logkit.kv(error=str(e), hint="the DB is unchanged and the migration "
                          "retries on next start; check the DB is writable and not locked"),
                exc_info=True)
            return
        if moved:
            import logkit
            logkit.get_logger().warning("folded never-promotable LLM observations into "
                "counters — %s", logkit.kv(rows=moved, note="stats unchanged; the file "
                "shrinks only after VACUUM, freed pages are reused otherwise"))

    @staticmethod
    def _rollup_add(c, company_id, day, decisions, tokens, tokened):
        c.execute(
            "INSERT INTO rule_obs_rollup(company_id, day, llm_decisions, llm_tokens,"
            " tokened_decisions) VALUES(?,?,?,?,?)"
            " ON CONFLICT(company_id, day) DO UPDATE SET"
            " llm_decisions=llm_decisions+excluded.llm_decisions,"
            " llm_tokens=llm_tokens+excluded.llm_tokens,"
            " tokened_decisions=tokened_decisions+excluded.tokened_decisions",
            (company_id or "", day, int(decisions or 0), int(tokens or 0), int(tokened or 0)))

    # ------- low level -------
    @contextmanager
    def tx(self):
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return list(self._conn.execute(sql, tuple(args)))

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    # ------- companies / scope -------
    def create_company(self, name: str) -> str:
        existing = self.one("SELECT id FROM companies WHERE name=?", (name,))
        if existing:
            return existing["id"]
        cid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO companies(id,name,created_at) VALUES(?,?,?)",
                      (cid, name, now()))
        return cid

    def list_companies(self) -> list[dict]:
        return [dict(r) for r in self.q("SELECT * FROM companies ORDER BY name")]

    def get_company(self, cid: str) -> dict | None:
        r = self.one("SELECT * FROM companies WHERE id=?", (cid,))
        return dict(r) if r else None

    def set_company_details(self, cid: str, client_name: str | None = None,
                            logo_path: str | None = None,
                            logo_mime: str | None = None) -> None:
        sets, vals = [], []
        if client_name is not None:
            sets.append("client_name=?"); vals.append(client_name)
        if logo_path is not None:
            sets.append("logo_path=?"); vals.append(logo_path)
        if logo_mime is not None:
            sets.append("logo_mime=?"); vals.append(logo_mime)
        if not sets:
            return
        vals.append(cid)
        with self.tx() as c:
            c.execute(f"UPDATE companies SET {', '.join(sets)} WHERE id=?", vals)

    # ------- contacts -------
    def add_contact(self, company_id: str, name: str, role: str = "",
                    is_primary: bool = False) -> str:
        cid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO contacts(id,company_id,name,role,is_primary,created_at)"
                      " VALUES(?,?,?,?,?,?)",
                      (cid, company_id, name, role, 1 if is_primary else 0, now()))
        return cid

    def update_contact(self, contact_id: str, name: str | None = None,
                       role: str | None = None, is_primary: bool | None = None) -> None:
        sets, vals = [], []
        if name is not None:
            sets.append("name=?"); vals.append(name)
        if role is not None:
            sets.append("role=?"); vals.append(role)
        if is_primary is not None:
            sets.append("is_primary=?"); vals.append(1 if is_primary else 0)
        if not sets:
            return
        vals.append(contact_id)
        with self.tx() as c:
            c.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE id=?", vals)

    def delete_contact(self, contact_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM contacts WHERE id=?", (contact_id,))

    def add_contact_method(self, contact_id: str, kind: str, value: str,
                           preferred: bool = False) -> str:
        mid = _id()
        with self.tx() as c:
            if preferred:
                c.execute("UPDATE contact_methods SET preferred=0 WHERE contact_id=?",
                          (contact_id,))
            c.execute("INSERT INTO contact_methods(id,contact_id,kind,value,preferred,created_at)"
                      " VALUES(?,?,?,?,?,?)",
                      (mid, contact_id, kind, value, 1 if preferred else 0, now()))
        return mid

    def set_preferred_method(self, method_id: str) -> None:
        row = self.one("SELECT contact_id FROM contact_methods WHERE id=?", (method_id,))
        if not row:
            return
        with self.tx() as c:
            c.execute("UPDATE contact_methods SET preferred=0 WHERE contact_id=?",
                      (row["contact_id"],))
            c.execute("UPDATE contact_methods SET preferred=1 WHERE id=?", (method_id,))

    def delete_contact_method(self, method_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM contact_methods WHERE id=?", (method_id,))

    def list_contacts(self, company_id: str) -> list[dict]:
        contacts = [dict(r) for r in self.q(
            "SELECT * FROM contacts WHERE company_id=? ORDER BY is_primary DESC, created_at",
            (company_id,))]
        for ct in contacts:
            ct["methods"] = [dict(r) for r in self.q(
                "SELECT * FROM contact_methods WHERE contact_id=?"
                " ORDER BY preferred DESC, created_at", (ct["id"],))]
            pref = [m for m in ct["methods"] if m["preferred"]]
            ct["preferred_method"] = pref[0] if pref else (
                ct["methods"][0] if ct["methods"] else None)
        return contacts

    def add_scope(self, company_id: str, kind: str, value: str, note: str = "") -> str:
        sid = _id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO scopes(id,company_id,kind,value,note,created_at) VALUES(?,?,?,?,?,?)",
                (sid, company_id, kind, value.strip(), note, now()))
        return sid

    def delete_scope(self, scope_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM scopes WHERE id=?", (scope_id,))

    def list_scope(self, company_id: str) -> list[dict]:
        return [dict(r) for r in self.q(
            "SELECT * FROM scopes WHERE company_id=? ORDER BY kind,value", (company_id,))]

    # ------- assets -------
    def upsert_asset(self, company_id: str, kind: str, value: str,
                     parent_id: str | None = None, attrs: dict | None = None) -> str:
        value = value.strip()
        row = self.one(
            "SELECT id,attrs FROM assets WHERE company_id=? AND kind=? AND value=?",
            (company_id, kind, value))
        if row:
            if attrs:
                merged = {**json.loads(row["attrs"] or "{}"), **attrs}
                with self.tx() as c:
                    c.execute("UPDATE assets SET attrs=? WHERE id=?",
                              (json.dumps(merged), row["id"]))
            return row["id"]
        aid = _id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO assets(id,company_id,kind,value,parent_id,attrs,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (aid, company_id, kind, value, parent_id, json.dumps(attrs or {}), now()))
        return aid

    def list_assets(self, company_id: str) -> list[dict]:
        return [dict(r) for r in self.q(
            "SELECT * FROM assets WHERE company_id=? ORDER BY kind,value", (company_id,))]

    # ------- tasks -------
    def create_task(self, company_id: str, title: str, goal: str,
                    budget_turns: int = 40, budget_tokens: int = 1_500_000) -> str:
        tid = _id()
        t = now()
        with self.tx() as c:
            c.execute(
                "INSERT INTO tasks(id,company_id,title,goal,budget_turns,budget_tokens,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (tid, company_id, title, goal, budget_turns, budget_tokens, t, t))
        return tid

    def get_task(self, task_id: str) -> dict | None:
        r = self.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        return dict(r) if r else None

    def list_tasks(self, company_id: str | None = None) -> list[dict]:
        if company_id:
            rows = self.q("SELECT * FROM tasks WHERE company_id=? ORDER BY created_at DESC",
                          (company_id,))
        else:
            rows = self.q("SELECT * FROM tasks ORDER BY created_at DESC")
        return [dict(r) for r in rows]

    def set_task_status(self, task_id: str, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?",
                      (status, now(), task_id))

    def add_spend(self, task_id: str, turns: int = 0, tokens: int = 0) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET spent_turns=spent_turns+?,"
                      "spent_tokens=spent_tokens+?,updated_at=? WHERE id=?",
                      (turns, tokens, now(), task_id))

    def budget_left(self, task_id: str) -> tuple[int, int]:
        t = self.get_task(task_id)
        if not t:
            return (0, 0)
        return (t["budget_turns"] - t["spent_turns"],
                t["budget_tokens"] - t["spent_tokens"])

    # ------- intents -------
    def add_intent(self, task_id: str, summary: str, detail: str = "",
                   asset_ids: list[str] | None = None) -> str:
        iid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO intents(id,task_id,summary,detail,created_at)"
                      " VALUES(?,?,?,?,?)", (iid, task_id, summary, detail, now()))
        for aid in asset_ids or []:
            self.anchor("intent", iid, aid)
        return iid

    def claim_next_intent(self, task_id: str) -> dict | None:
        row = self.one("SELECT * FROM intents WHERE task_id=? AND status='frontier'"
                       " ORDER BY created_at LIMIT 1", (task_id,))
        if not row:
            return None
        with self.tx() as c:
            c.execute("UPDATE intents SET status='claimed',claimed_at=? WHERE id=?",
                      (now(), row["id"]))
        return dict(row)

    def finish_intent(self, intent_id: str, status: str = "done") -> None:
        with self.tx() as c:
            c.execute("UPDATE intents SET status=?,done_at=? WHERE id=?",
                      (status, now(), intent_id))

    def reset_claimed_intents(self, task_id: str) -> int:
        """Return claimed-but-unfinished intents to the frontier so a restarted
        task re-runs the work it was interrupted mid-flight on."""
        n = self.one("SELECT COUNT(*) c FROM intents WHERE task_id=? AND status='claimed'",
                     (task_id,))["c"]
        with self.tx() as c:
            c.execute("UPDATE intents SET status='frontier', claimed_at=NULL"
                      " WHERE task_id=? AND status='claimed'", (task_id,))
        return n

    def extend_budget(self, task_id: str, add_turns: int = 0, add_tokens: int = 0) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET budget_turns=budget_turns+?,"
                      "budget_tokens=budget_tokens+?,updated_at=? WHERE id=?",
                      (add_turns, add_tokens, now(), task_id))

    def tasks_by_status(self, statuses: list[str]) -> list[dict]:
        if not statuses:
            return []
        q = ",".join("?" * len(statuses))
        return [dict(r) for r in self.q(
            f"SELECT * FROM tasks WHERE status IN ({q})", statuses)]

    @staticmethod
    def budget_spent(task: dict) -> bool:
        """True if the task has used up its own turn or token budget."""
        return (task.get("spent_turns", 0) >= task.get("budget_turns", 0)
                or task.get("spent_tokens", 0) >= task.get("budget_tokens", 0))

    # ------- resume after a service restart -------
    def mark_for_resume(self, task_id: str, rank: int) -> None:
        """Remember that a clean shutdown stopped this task (rank 0 = the one that
        was running, 1..n = queue order) so the next start can re-queue it."""
        with self.tx() as c:
            c.execute("UPDATE tasks SET resume_pending=1,resume_rank=? WHERE id=?",
                      (int(rank), task_id))

    def pending_resumes(self) -> list[dict]:
        return [dict(r) for r in self.q(
            "SELECT * FROM tasks WHERE resume_pending=1 ORDER BY resume_rank, updated_at")]

    def clear_resume(self, task_id: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET resume_pending=0,resume_rank=0 WHERE id=?",
                      (task_id,))

    def frontier_count(self, task_id: str) -> int:
        r = self.one("SELECT COUNT(*) n FROM intents WHERE task_id=? AND status='frontier'",
                     (task_id,))
        return r["n"] if r else 0

    def list_intents(self, task_id: str) -> list[dict]:
        return [dict(r) for r in self.q(
            "SELECT * FROM intents WHERE task_id=? ORDER BY created_at", (task_id,))]

    # ------- facts / findings -------
    def add_fact(self, task_id: str, summary: str, detail: str = "",
                 intent_id: str | None = None,
                 asset_ids: list[str] | None = None) -> str:
        fid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO facts(id,task_id,intent_id,summary,detail,created_at)"
                      " VALUES(?,?,?,?,?,?)", (fid, task_id, intent_id, summary, detail, now()))
        for aid in asset_ids or []:
            self.anchor("fact", fid, aid)
        return fid

    def list_facts(self, task_id: str) -> list[dict]:
        return [dict(r) for r in self.q(
            "SELECT * FROM facts WHERE task_id=? ORDER BY created_at", (task_id,))]

    def add_finding(self, task_id: str, title: str, severity: str = "info",
                    description: str = "", evidence: str = "", poe: str = "asserted",
                    status: str = "open", intent_id: str | None = None,
                    traffic_id: str | None = None,
                    asset_ids: list[str] | None = None,
                    trace_id: str | None = None) -> str:
        fid = _id()
        t = now()
        with self.tx() as c:
            c.execute("INSERT INTO findings(id,task_id,intent_id,title,severity,status,poe,"
                      "description,evidence,traffic_id,trace_id,created_at,updated_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (fid, task_id, intent_id, title, severity, status, poe,
                       description, evidence, traffic_id, trace_id, t, t))
        for aid in asset_ids or []:
            self.anchor("finding", fid, aid)
        return fid

    def set_finding_status(self, finding_id: str, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE findings SET status=?,updated_at=? WHERE id=?",
                      (status, now(), finding_id))

    def get_finding(self, finding_id: str) -> dict | None:
        r = self.one("SELECT * FROM findings WHERE id=?", (finding_id,))
        return dict(r) if r else None

    # ---- findings table: server-side filter / sort / page / facets (0.47.0) ----
    # One row per finding with the columns the table shows. `tool` / `retest`
    # are '-' when there is no recorded command / no retest yet.
    _FINDINGS_BASE = """
        SELECT f.id, f.title, f.severity, f.status, f.poe, f.created_at, f.evidence,
               f.description, f.task_id, f.intent_id, f.trace_id, f.traffic_id,
               t.title AS task_title, t.company_id, c.name AS company_name,
               COALESCE(tr.tool, '-') AS tool,
               COALESCE((SELECT CASE WHEN r.status IN ('queued','running') THEN r.status
                                     WHEN r.status IN ('failed','interrupted')
                                          AND r.result='' THEN r.status
                                     ELSE r.result END
                           FROM retests r WHERE r.finding_id=f.id
                         ORDER BY r.created_at DESC LIMIT 1), '-') AS retest,
               (SELECT a.value FROM anchors n JOIN assets a ON a.id=n.asset_id
                 WHERE n.node_kind='finding' AND n.node_id=f.id
                 ORDER BY a.value LIMIT 1) AS asset,
               (SELECT COUNT(*) FROM anchors n JOIN assets a ON a.id=n.asset_id
                 WHERE n.node_kind='finding' AND n.node_id=f.id) AS asset_count
          FROM findings f
          JOIN tasks t ON t.id=f.task_id
          JOIN companies c ON c.id=t.company_id
          LEFT JOIN traces tr ON tr.id=f.trace_id"""
    # multi-value equality filters: request key -> column of the base row
    FINDING_FACETS: ClassVar[dict[str, str]] = {"severity": "severity", "status": "status", "company_id": "company_id",
                      "task_id": "task_id", "tool": "tool", "poe": "poe", "retest": "retest"}
    _SEV_SQL = ("CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' "
                "THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 9 END")
    FINDING_SORTS: ClassVar[dict[str, str]] = {"severity": _SEV_SQL, "title": "title COLLATE NOCASE",
                     "status": "status", "target": "company_name COLLATE NOCASE",
                     "task": "task_title COLLATE NOCASE", "tool": "tool", "poe": "poe",
                     "found": "created_at", "retest": "retest",
                     "asset": "asset COLLATE NOCASE"}

    @staticmethod
    def _like(s: str) -> str:
        return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    def _findings_where(self, flt: dict, skip: str | None = None) -> tuple[str, list]:
        """WHERE clause for the findings base. `skip` leaves one facet out (its
        own counts ignore its own filter, like a spreadsheet filter list)."""
        conds, args = [], []
        for key, col in self.FINDING_FACETS.items():
            vals = [v for v in (flt.get(key) or []) if v is not None]
            if key == skip or not vals:
                continue
            conds.append(f"{col} IN ({','.join('?' * len(vals))})")
            args.extend(vals)
        if flt.get("q"):
            conds.append("(title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\'"
                         " OR evidence LIKE ? ESCAPE '\\')")
            args.extend([self._like(flt["q"])] * 3)
        if flt.get("title"):
            conds.append("title LIKE ? ESCAPE '\\'")
            args.append(self._like(flt["title"]))
        if flt.get("asset"):
            conds.append("EXISTS (SELECT 1 FROM anchors n JOIN assets a ON a.id=n.asset_id"
                         " WHERE n.node_kind='finding' AND n.node_id=x.id"
                         " AND a.value LIKE ? ESCAPE '\\')")
            args.append(self._like(flt["asset"]))
        if flt.get("from") is not None:
            conds.append("created_at >= ?")
            args.append(flt["from"])
        if flt.get("to") is not None:
            conds.append("created_at < ?")
            args.append(flt["to"])
        return (" WHERE " + " AND ".join(conds)) if conds else "", args

    def query_findings(self, flt: dict, sort: str = "severity", desc: bool = False,
                       limit: int = 25, offset: int = 0) -> tuple[list[dict], int]:
        """(rows, total) for the findings table. `sort` is a FINDING_SORTS key;
        ties fall back to newest first."""
        where, args = self._findings_where(flt)
        base = f"SELECT * FROM ({self._FINDINGS_BASE}) x{where}"
        total = self.one(f"SELECT COUNT(*) n FROM ({base})", args)["n"]
        order = self.FINDING_SORTS.get(sort, self._SEV_SQL) + (" DESC" if desc else "")
        rows = self.q(f"{base} ORDER BY {order}, created_at DESC, id LIMIT ? OFFSET ?",
                      [*args, int(limit), int(offset)])
        return [dict(r) for r in rows], total

    def finding_facets(self, flt: dict) -> dict[str, list[dict]]:
        """Per facet column: [{value, label, count}] under every OTHER filter.
        Values the filter currently selects stay listed (count 0) so they can
        be unticked."""
        labels = {"company_id": "company_name", "task_id": "task_title"}
        out = {}
        for key, col in self.FINDING_FACETS.items():
            where, args = self._findings_where(flt, skip=key)
            lab = labels.get(key, col)
            rows = self.q(f"SELECT {col} v, MAX({lab}) l, COUNT(*) n FROM "
                          f"({self._FINDINGS_BASE}) x{where} GROUP BY {col}", args)
            items = [{"value": r["v"], "label": r["l"], "count": r["n"]} for r in rows]
            have = {i["value"] for i in items}
            items += [{"value": v, "label": v, "count": 0}
                      for v in (flt.get(key) or []) if v not in have]
            out[key] = items
        return out

    def finding_assets(self, finding_id: str) -> list[dict]:
        """Assets anchored to a finding (kind, value), in value order."""
        rows = self.q("SELECT a.id,a.kind,a.value FROM anchors n JOIN assets a"
                      " ON a.id=n.asset_id WHERE n.node_kind='finding' AND n.node_id=?"
                      " ORDER BY a.value", (finding_id,))
        return [dict(r) for r in rows]

    def list_retests(self, finding_id: str) -> list[dict]:
        rows = self.q("SELECT * FROM retests WHERE finding_id=? ORDER BY created_at DESC",
                      (finding_id,))
        return [dict(r) for r in rows]

    def get_trace(self, trace_id: str) -> dict | None:
        r = self.one("SELECT * FROM traces WHERE id=?", (trace_id,))
        return dict(r) if r else None

    def intent_traces(self, intent_id: str, with_output: bool = False) -> list[dict]:
        """An intent's commands, oldest first. Output columns only on request."""
        cols = ("*" if with_output else
                "id,task_id,intent_id,role,tool,argv,args,exit_code,duration_ms,created_at")
        rows = self.q(f"SELECT {cols} FROM traces WHERE intent_id=? ORDER BY created_at",
                      (intent_id,))
        return [dict(r) for r in rows]

    def get_traffic(self, traffic_id: str) -> dict | None:
        r = self.one("SELECT * FROM traffic WHERE id=?", (traffic_id,))
        return dict(r) if r else None

    def get_intent(self, intent_id: str) -> dict | None:
        r = self.one("SELECT * FROM intents WHERE id=?", (intent_id,))
        return dict(r) if r else None

    def list_findings(self, task_id: str | None = None) -> list[dict]:
        if task_id:
            rows = self.q("SELECT * FROM findings WHERE task_id=? ORDER BY created_at DESC",
                          (task_id,))
        else:
            rows = self.q("SELECT * FROM findings ORDER BY created_at DESC")
        return [dict(r) for r in rows]

    def add_retest(self, finding_id: str, result: str, note: str = "") -> str:
        """A finished retest in one step (manual / legacy). Applies the status
        effect like finish_retest."""
        rid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO retests(id,finding_id,result,note,created_at,status,source,"
                      "started_at,finished_at) VALUES(?,?,?,?,?,'done','manual',?,?)",
                      (rid, finding_id, result, note, now(), now(), now()))
        if self._apply_retest_effect(finding_id, result):
            with self.tx() as c:
                c.execute("UPDATE retests SET regressed=1 WHERE id=?", (rid,))
        return rid

    # ------- retest jobs (0.50.0) -------
    def _apply_retest_effect(self, finding_id: str, result: str) -> bool:
        """fixed -> finding fixed; still_reproducible on a fixed finding -> open
        again (returns True: regressed); cannot_confirm changes nothing; a
        false_positive finding keeps its status (the operator's call)."""
        f = self.get_finding(finding_id)
        if not f or f["status"] == "false_positive":
            return False
        if result == "fixed":
            self.set_finding_status(finding_id, "fixed")
        elif result == "still_reproducible" and f["status"] == "fixed":
            self.set_finding_status(finding_id, "open")
            return True
        return False

    def queue_retest(self, finding_id: str, fix_note: str = "", requested_by: str = "") -> str:
        rid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO retests(id,finding_id,result,note,created_at,status,"
                      "fix_note,requested_by) VALUES(?,?,'','',?,'queued',?,?)",
                      (rid, finding_id, now(), fix_note or "", requested_by or ""))
        return rid

    def get_retest(self, retest_id: str) -> dict | None:
        r = self.one("SELECT * FROM retests WHERE id=?", (retest_id,))
        return dict(r) if r else None

    def active_retest(self, finding_id: str) -> dict | None:
        r = self.one("SELECT * FROM retests WHERE finding_id=? AND status IN ('queued','running')"
                     " ORDER BY created_at DESC LIMIT 1", (finding_id,))
        return dict(r) if r else None

    def retests_with_status(self, statuses: tuple) -> list[dict]:
        rows = self.q("SELECT * FROM retests WHERE status IN (%s) ORDER BY created_at"
                      % ",".join("?" * len(statuses)), tuple(statuses))
        return [dict(r) for r in rows]

    def set_retest_status(self, retest_id: str, status: str, error: str = "") -> None:
        with self.tx() as c:
            if status == "running":
                c.execute("UPDATE retests SET status='running',started_at=?,error='' WHERE id=?",
                          (now(), retest_id))
            elif status == "queued":
                c.execute("UPDATE retests SET status='queued',error='' WHERE id=?", (retest_id,))
            else:
                c.execute("UPDATE retests SET status=?,error=?,finished_at=? WHERE id=?",
                          (status, error or "", now(), retest_id))

    def update_retest_progress(self, retest_id: str, trace_ids: list, tokens: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE retests SET trace_ids=?,tokens=? WHERE id=?",
                      (json.dumps(list(trace_ids)), int(tokens or 0), retest_id))

    def finish_retest(self, retest_id: str, result: str, note: str, source: str,
                      trace_ids: list, tokens: int) -> dict:
        """Record the verdict, then apply its status effect on the finding."""
        if result not in RETEST_RESULTS:
            result = "cannot_confirm"
        r = self.get_retest(retest_id)
        if not r:
            raise ValueError("no such retest")
        with self.tx() as c:
            c.execute("UPDATE retests SET result=?,note=?,source=?,trace_ids=?,tokens=?,"
                      "status='done',error='',finished_at=? WHERE id=?",
                      (result, note or "", source, json.dumps(list(trace_ids)),
                       int(tokens or 0), now(), retest_id))
        if self._apply_retest_effect(r["finding_id"], result):
            with self.tx() as c:
                c.execute("UPDATE retests SET regressed=1 WHERE id=?", (retest_id,))
        return self.get_retest(retest_id)

    # ------- anchors / traffic / traces / llm -------
    def resolve_asset_id(self, ref: str) -> str | None:
        """Map an asset reference to a real asset id. Accepts a full id, a short
        id prefix (the planner is shown 8-char ids), or an asset value. Returns
        None if it can't be resolved to exactly one asset."""
        if not ref:
            return None
        ref = str(ref).strip()
        row = self.one("SELECT id FROM assets WHERE id=?", (ref,))
        if row:
            return row["id"]
        if len(ref) < 32 and all(c in "0123456789abcdef" for c in ref.lower()):
            rows = self.q("SELECT id FROM assets WHERE id LIKE ?", (ref + "%",))
            if len(rows) == 1:
                return rows[0]["id"]
        row = self.one("SELECT id FROM assets WHERE value=?", (ref,))
        if row:
            return row["id"]
        return None

    def anchor(self, node_kind: str, node_id: str, asset_id: str) -> None:
        # Resolve and verify the asset exists; skip unknown references rather than
        # letting a foreign-key failure crash the run (the planner/worker may echo
        # a short id, a stale id, or a value).
        aid = self.resolve_asset_id(asset_id)
        if not aid:
            return
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO anchors(id,node_kind,node_id,asset_id)"
                      " VALUES(?,?,?,?)", (_id(), node_kind, node_id, aid))

    def add_traffic(self, task_id: str, method: str, url: str, status_code: int,
                    req_headers: dict, req_body: str, resp_headers: dict,
                    resp_body: str, trace_id: str | None = None) -> str:
        tid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO traffic(id,task_id,method,url,req_headers,req_body,"
                      "status_code,resp_headers,resp_body,trace_id,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (tid, task_id, method, url, json.dumps(req_headers), req_body,
                       status_code, json.dumps(resp_headers), resp_body, trace_id, now()))
        return tid

    PCAP_FIELDS: ClassVar[tuple] = (
        "status", "reason", "bytes_total", "packets_total", "bytes_kept",
        "packets_kept", "truncated", "cap_bytes", "keys_bytes", "dsb_bytes",
        "pcap_file", "keys_file", "dsb_file", "duration_ms")

    def add_pcap_capture(self, task_id: str, trace_id: str, tool: str, target: str,
                         info: dict) -> str:
        cid = _id()
        vals = [info.get(k, "" if k in ("status", "reason") or k.endswith("_file") else 0)
                for k in self.PCAP_FIELDS]
        vals[self.PCAP_FIELDS.index("truncated")] = 1 if info.get("truncated") else 0
        with self.tx() as c:
            c.execute("INSERT INTO pcap_captures(id,task_id,trace_id,tool,target,"
                      + ",".join(self.PCAP_FIELDS) + ",created_at) VALUES("
                      + ",".join("?" * (len(self.PCAP_FIELDS) + 6)) + ")",
                      (cid, task_id, trace_id, tool or "", target or "",
                       *[str(v or "") if isinstance(v, str) else int(v or 0) for v in vals],
                       now()))
        return cid

    def get_pcap_capture(self, trace_id: str) -> dict | None:
        r = self.one("SELECT * FROM pcap_captures WHERE trace_id=? ORDER BY created_at DESC"
                     " LIMIT 1", (trace_id,))
        return dict(r) if r else None

    def set_trace_scan_file(self, trace_id: str, name: str) -> None:
        """Remember which scans/ file holds this command's full output."""
        with self.tx() as c:
            c.execute("UPDATE traces SET scan_file=? WHERE id=?", (name or "", trace_id))

    def traffic_for_trace(self, trace_id: str) -> str | None:
        """Id of the traffic row a command (trace) produced, if any."""
        r = self.one("SELECT id FROM traffic WHERE trace_id=? ORDER BY created_at DESC"
                     " LIMIT 1", (trace_id,))
        return r["id"] if r else None

    def trace_outputs(self, trace_ids: list[str]) -> dict[str, str]:
        """stdout + stderr of each given trace, keyed by id."""
        if not trace_ids:
            return {}
        rows = self.q("SELECT id,stdout,stderr FROM traces WHERE id IN (%s)" %
                      ",".join("?" * len(trace_ids)), list(trace_ids))
        return {r["id"]: f"{r['stdout'] or ''}\n{r['stderr'] or ''}" for r in rows}

    def add_trace(self, task_id: str, role: str, tool: str, argv: list,
                  stdout: str, stderr: str, exit_code: int, duration_ms: int,
                  intent_id: str | None = None,
                  args: dict | None = None) -> str:
        tid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO traces(id,task_id,intent_id,role,tool,argv,args,stdout,"
                      "stderr,exit_code,duration_ms,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tid, task_id, intent_id, role, tool, json.dumps(argv),
                       json.dumps(args or {}, default=str)[:50_000],
                       stdout[:200_000], stderr[:50_000], exit_code, duration_ms, now()))
        return tid

    def recent_identical_trace(self, task_id: str, tool: str, args: dict,
                               since: float) -> dict | None:
        """Most recent SUCCESSFUL trace in this task, created at/after `since`
        (epoch seconds), of the same tool with the same args (key order ignored).
        Repeat guard; failed runs never count, so a failed call can be retried."""
        want = canonical_args(args)
        for r in self.q("SELECT id,argv,args,stdout,exit_code,duration_ms,created_at"
                        " FROM traces WHERE task_id=? AND tool=? AND exit_code=0"
                        " AND created_at>=? ORDER BY created_at DESC LIMIT 200",
                        (task_id, tool, since)):
            try:
                got = canonical_args(json.loads(r["args"] or "{}"))
            except (TypeError, ValueError):
                continue
            if got == want:
                return dict(r)
        return None

    def recent_intents(self, task_id: str, limit: int = 15) -> list[dict]:
        return [dict(r) for r in self.q(
            "SELECT id,summary,status,created_at FROM intents WHERE task_id=?"
            " ORDER BY created_at DESC LIMIT ?", (task_id, limit))]

    def search_traces(self, task_id: str, needle: str, limit: int = 20) -> list[dict]:
        like = f"%{needle}%"
        return [dict(r) for r in self.q(
            "SELECT id,role,tool,substr(stdout,1,500) AS snippet,created_at FROM traces"
            " WHERE task_id=? AND (stdout LIKE ? OR stderr LIKE ? OR tool LIKE ?)"
            " ORDER BY created_at DESC LIMIT ?",
            (task_id, like, like, like, limit))]

    def record_llm(self, task_id: str, role: str, input_tokens: int,
                   output_tokens: int, cost_usd: float = 0.0, backend: str = "") -> None:
        with self.tx() as c:
            c.execute("INSERT INTO llm_calls(id,task_id,role,input_tokens,output_tokens,"
                      "cost_usd,created_at,backend) VALUES(?,?,?,?,?,?,?,?)",
                      (_id(), task_id, role, input_tokens, output_tokens, cost_usd, now(),
                       backend))

    def touch_task(self, task_id: str) -> None:
        """Mark activity (e.g. while waiting for an operator) so it isn't a stall."""
        with self.tx() as c:
            c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now(), task_id))

    # ------- tool-call approvals -------
    def add_approval(self, task_id: str, intent_id: str | None, tool: str, args: dict,
                     source: str = "llm") -> str:
        aid = _id()
        with self.tx() as c:
            c.execute("INSERT INTO tool_approvals(id,task_id,intent_id,tool,args,source,"
                      "created_at) VALUES(?,?,?,?,?,?,?)",
                      (aid, task_id, intent_id, tool,
                       json.dumps(args, sort_keys=True, default=str), source, now()))
        return aid

    def get_approval(self, aid: str) -> dict | None:
        r = self._conn.execute("SELECT * FROM tool_approvals WHERE id=?", (aid,)).fetchone()
        return dict(r) if r else None

    def list_approvals(self, task_id: str | None = None, status: str | None = None,
                       limit: int = 200) -> list[dict]:
        q, a = "SELECT * FROM tool_approvals WHERE 1=1", []
        if task_id:
            q += " AND task_id=?"; a.append(task_id)
        if status:
            q += " AND status=?"; a.append(status)
        q += " ORDER BY created_at DESC LIMIT ?"; a.append(int(limit))
        return [dict(r) for r in self._conn.execute(q, a).fetchall()]

    def decide_approval(self, aid: str, status: str, note: str = "", by: str = "") -> bool:
        """Settle a PENDING approval. False if it was already decided/expired."""
        if status not in ("approved", "denied", "expired"):
            raise ValueError(f"bad approval status {status!r}")
        with self.tx() as c:
            cur = c.execute("UPDATE tool_approvals SET status=?, note=?, decided_by=?,"
                            " decided_at=? WHERE id=? AND status='pending'",
                            (status, note[:500], by[:64], now(), aid))
            return (cur.rowcount or 0) > 0

    def expire_pending_approvals(self, task_id: str | None = None) -> int:
        q = ("UPDATE tool_approvals SET status='expired', note='run ended before a "
             "decision', decided_at=? WHERE status='pending'")
        a: list = [now()]
        if task_id:
            q += " AND task_id=?"; a.append(task_id)
        with self.tx() as c:
            return c.execute(q, a).rowcount or 0

    def llm_backend_summary(self, task_id: str) -> list[dict]:
        """Calls/tokens per reasoning backend for a task (e.g. claude vs local)."""
        rows = self._conn.execute(
            "SELECT COALESCE(NULLIF(backend,''),'(unrecorded)') AS backend, COUNT(*) AS calls,"
            " SUM(input_tokens+output_tokens) AS tokens FROM llm_calls WHERE task_id=?"
            " GROUP BY 1 ORDER BY calls DESC", (task_id,)).fetchall()
        return [{"backend": r[0], "calls": r[1], "tokens": r[2] or 0} for r in rows]

    # ------- overview for the planner -------
    def graph_overview(self, task_id: str) -> dict:
        task = self.get_task(task_id)
        if not task:
            return {}
        cid = task["company_id"]
        assets = self.list_assets(cid)
        tested = {r["asset_id"] for r in self.q(
            "SELECT DISTINCT asset_id FROM anchors WHERE node_kind IN ('intent','fact','finding')"
            " AND node_id IN (SELECT id FROM intents WHERE task_id=?)", (task_id,))}
        return {
            "task": task,
            "scope": self.list_scope(cid),
            "assets": assets,
            "coverage": {
                "total": len(assets),
                "tested": len(tested & {a["id"] for a in assets}),
            },
            "intents": self.list_intents(task_id),
            "facts": self.list_facts(task_id),
            "findings": self.list_findings(task_id),
        }

    # ------- per-target export / import / delete -------
    def export_target(self, company_id: str) -> dict:
        """Full plaintext snapshot of ONE target's data (every related row)."""
        company = self.get_company(company_id)
        if not company:
            raise ValueError("no such target")

        def rows(sql, args):
            return [dict(r) for r in self.q(sql, args)]

        task_ids = [t["id"] for t in self.q(
            "SELECT id FROM tasks WHERE company_id=?", (company_id,))]
        contact_ids = [c["id"] for c in self.q(
            "SELECT id FROM contacts WHERE company_id=?", (company_id,))]
        finding_ids = [f["id"] for f in self.q(
            "SELECT id FROM findings WHERE task_id IN (%s)" %
            (",".join("?" * len(task_ids)) or "''"), task_ids)] if task_ids else []
        node_ids = []
        for tbl in ("intents", "facts", "findings"):
            if task_ids:
                node_ids += [r["id"] for r in self.q(
                    f"SELECT id FROM {tbl} WHERE task_id IN (%s)" %
                    ",".join("?" * len(task_ids)), task_ids)]

        def in_tasks(tbl):
            if not task_ids:
                return []
            return rows(f"SELECT * FROM {tbl} WHERE task_id IN (%s)" %
                        ",".join("?" * len(task_ids)), task_ids)

        return {
            "format": "artexnx-target", "version": 1,
            "company": company,
            "scopes": rows("SELECT * FROM scopes WHERE company_id=?", (company_id,)),
            "playbook_settings": rows(
                "SELECT * FROM playbook_settings WHERE company_id=?", (company_id,)),
            "assets": rows("SELECT * FROM assets WHERE company_id=?", (company_id,)),
            "contacts": rows("SELECT * FROM contacts WHERE company_id=?", (company_id,)),
            "contact_methods": (rows(
                "SELECT * FROM contact_methods WHERE contact_id IN (%s)" %
                ",".join("?" * len(contact_ids)), contact_ids) if contact_ids else []),
            "tasks": rows("SELECT * FROM tasks WHERE company_id=?", (company_id,)),
            "intents": in_tasks("intents"),
            "facts": in_tasks("facts"),
            "findings": in_tasks("findings"),
            "traffic": in_tasks("traffic"),
            "traces": in_tasks("traces"),
            "llm_calls": in_tasks("llm_calls"),
            "pcap_captures": in_tasks("pcap_captures"),
            "retests": (rows("SELECT * FROM retests WHERE finding_id IN (%s)" %
                             ",".join("?" * len(finding_ids)), finding_ids)
                        if finding_ids else []),
            "anchors": (rows("SELECT * FROM anchors WHERE node_id IN (%s)" %
                             ",".join("?" * len(node_ids)), node_ids) if node_ids else []),
        }

    def import_target(self, data: dict, new_name: str | None = None) -> tuple[str, dict]:
        """Import a target snapshot under a fresh company with all ids remapped.
        Returns (new_company_id, id_map) where id_map is old_id -> new_id."""
        if data.get("format") != "artexnx-target":
            raise ValueError("not an ARTEX-NX target export")
        idmap: dict[str, str] = {}

        def nid(old):
            if old is None:
                return None
            if old not in idmap:
                idmap[old] = _id()
            return idmap[old]

        # A link column keeps its target only when that row is in the bundle
        # too (foreign_keys=ON would refuse a dangling id).
        trace_ids = {t["id"] for t in data.get("traces", [])}
        traffic_ids = {t["id"] for t in data.get("traffic", [])}

        def _ref(old, known=trace_ids):
            return nid(old) if old and old in known else None

        comp = data["company"]
        name = new_name or comp.get("name", "Imported")
        # avoid a UNIQUE(name) clash
        base, n = name, 1
        while self.one("SELECT id FROM companies WHERE name=?", (name,)):
            n += 1
            name = f"{base} (import {n})"
        cid = nid(comp["id"])
        with self.tx() as c:
            c.execute("INSERT INTO companies(id,name,client_name,logo_path,logo_mime,created_at)"
                      " VALUES(?,?,?,?,?,?)",
                      (cid, name, comp.get("client_name", ""), "", "",
                       comp.get("created_at", now())))
            for s in data.get("scopes", []):
                c.execute("INSERT INTO scopes(id,company_id,kind,value,note,created_at)"
                          " VALUES(?,?,?,?,?,?)",
                          (nid(s["id"]), cid, s["kind"], s["value"], s.get("note", ""),
                           s.get("created_at", now())))
            for ps in data.get("playbook_settings", []):
                c.execute("INSERT OR REPLACE INTO playbook_settings"
                          "(company_id,overrides,updated_at) VALUES(?,?,?)",
                          (cid, ps.get("overrides", "{}"), ps.get("updated_at", now())))
            for a in data.get("assets", []):
                c.execute("INSERT INTO assets(id,company_id,kind,value,parent_id,attrs,created_at)"
                          " VALUES(?,?,?,?,?,?,?)",
                          (nid(a["id"]), cid, a["kind"], a["value"],
                           nid(a.get("parent_id")), a.get("attrs", "{}"),
                           a.get("created_at", now())))
            for ct in data.get("contacts", []):
                c.execute("INSERT INTO contacts(id,company_id,name,role,is_primary,created_at)"
                          " VALUES(?,?,?,?,?,?)",
                          (nid(ct["id"]), cid, ct["name"], ct.get("role", ""),
                           ct.get("is_primary", 0), ct.get("created_at", now())))
            for m in data.get("contact_methods", []):
                c.execute("INSERT INTO contact_methods(id,contact_id,kind,value,preferred,created_at)"
                          " VALUES(?,?,?,?,?,?)",
                          (nid(m["id"]), nid(m["contact_id"]), m["kind"], m["value"],
                           m.get("preferred", 0), m.get("created_at", now())))
            for t in data.get("tasks", []):
                c.execute("INSERT INTO tasks(id,company_id,title,goal,status,budget_turns,"
                          "budget_tokens,spent_turns,spent_tokens,created_at,updated_at)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (nid(t["id"]), cid, t["title"], t["goal"], t.get("status", "done"),
                           t.get("budget_turns", 40), t.get("budget_tokens", 1500000),
                           t.get("spent_turns", 0), t.get("spent_tokens", 0),
                           t.get("created_at", now()), t.get("updated_at", now())))
            for i in data.get("intents", []):
                c.execute("INSERT INTO intents(id,task_id,summary,detail,status,created_at,"
                          "claimed_at,done_at) VALUES(?,?,?,?,?,?,?,?)",
                          (nid(i["id"]), nid(i["task_id"]), i["summary"], i.get("detail", ""),
                           i.get("status", "done"), i.get("created_at", now()),
                           i.get("claimed_at"), i.get("done_at")))
            for f in data.get("facts", []):
                c.execute("INSERT INTO facts(id,task_id,intent_id,summary,detail,created_at)"
                          " VALUES(?,?,?,?,?,?)",
                          (nid(f["id"]), nid(f["task_id"]), nid(f.get("intent_id")),
                           f["summary"], f.get("detail", ""), f.get("created_at", now())))
            for tr in data.get("traces", []):
                c.execute("INSERT INTO traces(id,task_id,intent_id,role,tool,argv,args,stdout,"
                          "stderr,exit_code,duration_ms,scan_file,created_at)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (nid(tr["id"]), nid(tr["task_id"]), nid(tr.get("intent_id")),
                           tr.get("role", "worker"), tr.get("tool"), tr.get("argv", "[]"),
                           tr.get("args") or "{}",   # absent in pre-0.26.1 bundles
                           tr.get("stdout", ""), tr.get("stderr", ""), tr.get("exit_code"),
                           tr.get("duration_ms"), tr.get("scan_file") or "",
                           tr.get("created_at", now())))
            for tr in data.get("traffic", []):
                c.execute("INSERT INTO traffic(id,task_id,method,url,req_headers,req_body,"
                          "status_code,resp_headers,resp_body,trace_id,created_at)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (nid(tr["id"]), nid(tr["task_id"]), tr.get("method", ""),
                           tr.get("url", ""), tr.get("req_headers", "{}"), tr.get("req_body", ""),
                           tr.get("status_code", 0), tr.get("resp_headers", "{}"),
                           tr.get("resp_body", ""), _ref(tr.get("trace_id")),
                           tr.get("created_at", now())))
            for f in data.get("findings", []):
                c.execute("INSERT INTO findings(id,task_id,intent_id,title,severity,status,poe,"
                          "description,evidence,traffic_id,trace_id,created_at,updated_at)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (nid(f["id"]), nid(f["task_id"]), nid(f.get("intent_id")),
                           f["title"], f.get("severity", "info"), f.get("status", "open"),
                           f.get("poe", "asserted"), f.get("description", ""),
                           f.get("evidence", ""), _ref(f.get("traffic_id"), traffic_ids),
                           _ref(f.get("trace_id")),
                           f.get("created_at", now()), f.get("updated_at", now())))
            for an in data.get("anchors", []):
                c.execute("INSERT OR IGNORE INTO anchors(id,node_kind,node_id,asset_id)"
                          " VALUES(?,?,?,?)",
                          (_id(), an["node_kind"], nid(an["node_id"]), nid(an["asset_id"])))
            for r in data.get("retests", []):
                try:
                    old_traces = json.loads(r.get("trace_ids") or "[]")
                except (TypeError, ValueError):
                    old_traces = []
                status = r.get("status") or "done"
                if status in RETEST_ACTIVE:      # a job can't run in the copy
                    status = "interrupted"
                c.execute("INSERT INTO retests(id,finding_id,result,note,created_at,status,"
                          "source,fix_note,requested_by,trace_ids,tokens,error,regressed,"
                          "started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (nid(r["id"]), nid(r["finding_id"]), r.get("result") or "",
                           r.get("note", ""), r.get("created_at", now()), status,
                           r.get("source") or "llm", r.get("fix_note") or "",
                           r.get("requested_by") or "",
                           json.dumps([nid(t) for t in old_traces if t in trace_ids]),
                           r.get("tokens") or 0, r.get("error") or "",
                           r.get("regressed") or 0, r.get("started_at"),
                           r.get("finished_at")))
            for lc in data.get("llm_calls", []):
                c.execute("INSERT INTO llm_calls(id,task_id,role,input_tokens,output_tokens,"
                          "cost_usd,created_at,backend) VALUES(?,?,?,?,?,?,?,?)",
                          (nid(lc["id"]), nid(lc["task_id"]), lc.get("role", ""),
                           lc.get("input_tokens", 0), lc.get("output_tokens", 0),
                           lc.get("cost_usd", 0), lc.get("created_at", now()),
                           lc.get("backend") or ""))
            for pc in data.get("pcap_captures", []):
                if pc.get("trace_id") not in trace_ids:
                    continue
                c.execute("INSERT INTO pcap_captures(id,task_id,trace_id,tool,target,"
                          + ",".join(self.PCAP_FIELDS) + ",created_at) VALUES("
                          + ",".join("?" * (len(self.PCAP_FIELDS) + 6)) + ")",
                          (nid(pc["id"]), nid(pc["task_id"]), nid(pc["trace_id"]),
                           pc.get("tool") or "", pc.get("target") or "",
                           *[pc.get(k) if pc.get(k) is not None else
                             ("" if k in ("status", "reason") or k.endswith("_file") else 0)
                             for k in self.PCAP_FIELDS],
                           pc.get("created_at", now())))
        return cid, idmap

    def delete_company(self, company_id: str) -> None:
        """Delete a target and everything under it (FK cascades handle children)."""
        with self.tx() as c:
            c.execute("DELETE FROM companies WHERE id=?", (company_id,))

    # ------- playbooks: per-target automation overrides -------
    def get_playbook_overrides(self, company_id: str) -> dict:
        r = self.one("SELECT overrides FROM playbook_settings WHERE company_id=?",
                     (company_id,))
        if not r:
            return {}
        try:
            d = json.loads(r["overrides"] or "{}")
            return d if isinstance(d, dict) else {}
        except (TypeError, ValueError):
            return {}

    def set_playbook_overrides(self, company_id: str, overrides: dict) -> None:
        payload = json.dumps(overrides or {})
        with self.tx() as c:
            c.execute(
                "INSERT INTO playbook_settings(company_id,overrides,updated_at)"
                " VALUES(?,?,?) ON CONFLICT(company_id) DO UPDATE SET"
                " overrides=excluded.overrides, updated_at=excluded.updated_at",
                (company_id, payload, now()))

    # ------- playbooks: command dedup (per task) -------
    def exec_fingerprints(self, task_id: str) -> set:
        return {r["fingerprint"] for r in self.q(
            "SELECT fingerprint FROM playbook_exec WHERE task_id=?", (task_id,))}

    def record_exec(self, task_id: str, fingerprint: str, source: str = "llm",
                    intent_id: str | None = None) -> bool:
        """Record an executed-command fingerprint. Returns False if this exact
        command already ran for the task (so callers can skip a re-run)."""
        try:
            with self.tx() as c:
                c.execute(
                    "INSERT INTO playbook_exec(id,task_id,intent_id,fingerprint,source,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (_id(), task_id, intent_id, fingerprint, source, now()))
            return True
        except sqlite3.IntegrityError:
            return False

    def rule_exec_count(self, task_id: str, source: str = "rule",
                        intent_id: str | None = None) -> int:
        if intent_id is not None:
            r = self.one("SELECT COUNT(*) n FROM playbook_exec WHERE task_id=?"
                         " AND source=? AND intent_id=?", (task_id, source, intent_id))
        else:
            r = self.one("SELECT COUNT(*) n FROM playbook_exec WHERE task_id=? AND source=?",
                         (task_id, source))
        return r["n"] if r else 0

    # ------- playbooks: observations + learning -------
    def record_observation(self, signature: str, tool: str, args_sig: str,
                           source: str, company_id: str | None = None,
                           task_id: str | None = None, rule_id: str = "",
                           est_tokens: int = 0, scope_block: int = 0,
                           yielded: str = "none") -> str:
        oid = _id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO rule_observations(id,created_at,company_id,task_id,signature,"
                "tool,args_sig,source,rule_id,est_tokens,scope_block,yielded,promoted)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0)",
                (oid, now(), company_id, task_id, signature, tool, args_sig, source,
                 rule_id or "", int(est_tokens or 0), 1 if scope_block else 0, yielded))
        return oid

    def count_unpromotable(self, company_id: str | None, est_tokens: int = 0) -> None:
        """Count an LLM decision that can never become a rule, without storing
        it (no signature/tool/args are kept; see rule_obs_rollup)."""
        tok = int(est_tokens or 0)
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with self.tx() as c:
            self._rollup_add(c, company_id, day, 1, tok, 1 if tok > 0 else 0)

    def set_observation_yield(self, obs_id: str, yielded: str) -> None:
        if not obs_id:
            return
        with self.tx() as c:
            c.execute("UPDATE rule_observations SET yielded=? WHERE id=? AND yielded='none'",
                      (yielded, obs_id))

    def avg_llm_tokens(self, signature: str | None = None) -> int:
        """Average real LLM turn cost (input+output) for a signature, used to
        project the saving of handling the same decision with a rule. Falls back
        to the global average, then a conservative constant."""
        if signature:
            r = self.one("SELECT AVG(est_tokens) a FROM rule_observations"
                         " WHERE source='llm' AND signature=? AND est_tokens>0", (signature,))
            if r and r["a"]:
                return int(r["a"])
        r = self.one("SELECT COALESCE(SUM(est_tokens),0) t, COUNT(*) n FROM rule_observations"
                     " WHERE source='llm' AND est_tokens>0")
        u = self.one("SELECT COALESCE(SUM(llm_tokens),0) t,"
                     " COALESCE(SUM(tokened_decisions),0) n FROM rule_obs_rollup")
        n = r["n"] + u["n"]
        if n:
            return int((r["t"] + u["t"]) / n)
        return 1500

    def candidate_stats(self, min_recurrence: int = 1) -> list[dict]:
        """Mine uncovered LLM decisions into candidate rules: group by
        (signature, tool, args_sig) over source='llm' rows with no covering rule
        and not yet promoted/dismissed."""
        rows = self.q(
            "SELECT signature, tool, args_sig,"
            "       COUNT(*) AS times_seen,"
            "       COUNT(DISTINCT company_id) AS distinct_targets,"
            "       CAST(AVG(est_tokens) AS INTEGER) AS avg_tokens,"
            "       SUM(est_tokens) AS total_tokens,"
            "       SUM(CASE WHEN yielded!='none' THEN 1 ELSE 0 END) AS yield_count,"
            "       SUM(scope_block) AS scope_blocks,"
            "       MAX(created_at) AS last_seen"
            " FROM rule_observations"
            " WHERE source='llm' AND (rule_id='' OR rule_id IS NULL) AND promoted=0"
            " GROUP BY signature, tool, args_sig"
            " HAVING times_seen >= ?"
            " ORDER BY total_tokens DESC, times_seen DESC",
            (max(1, min_recurrence),))
        return [dict(r) for r in rows]

    def mark_candidate_promoted(self, signature: str, tool: str, args_sig: str) -> int:
        with self.tx() as c:
            cur = c.execute(
                "UPDATE rule_observations SET promoted=1"
                " WHERE source='llm' AND signature=? AND tool=? AND args_sig=?",
                (signature, tool, args_sig))
            return cur.rowcount

    def playbook_kpis(self) -> dict:
        """Headline token-reduction metrics across all runs."""
        def val(sql, args=()):
            r = self.one(sql, args)
            return (r[0] if r and r[0] is not None else 0)
        tokens_saved = val("SELECT SUM(est_tokens) FROM rule_observations WHERE source='rule'")
        decisions_local = val("SELECT COUNT(*) FROM rule_observations WHERE source='rule'")
        # + never-promotable LLM decisions, kept only as counters (rule_obs_rollup)
        decisions_llm = (val("SELECT COUNT(*) FROM rule_observations WHERE source='llm'")
                         + val("SELECT SUM(llm_decisions) FROM rule_obs_rollup"))
        would_save = val("SELECT SUM(est_tokens) FROM rule_observations"
                         " WHERE source='llm' AND rule_id!='' AND rule_id IS NOT NULL")
        would_decisions = val("SELECT COUNT(*) FROM rule_observations"
                              " WHERE source='llm' AND rule_id!='' AND rule_id IS NOT NULL")
        total = decisions_local + decisions_llm
        pct = int(round(100 * decisions_local / total)) if total else 0
        return {
            "tokens_saved": int(tokens_saved),
            "decisions_local": int(decisions_local),
            "decisions_llm": int(decisions_llm),
            "local_pct": pct,
            "would_save": int(would_save),
            "would_decisions": int(would_decisions),
        }

    def close(self):
        self._conn.close()
