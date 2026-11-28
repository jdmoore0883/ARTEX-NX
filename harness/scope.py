"""
Scope + safety gate for ARTEX-NX.

Mirrors ARTEX's scope/target gate and argv-prefix interception, in one place the
harness and the tool agent can both import. The gate answers one question:
"is this destination / command allowed to run against this engagement?"

Nothing here talks to an LLM; these are deterministic authorization checks that
sit in front of every tool execution.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse


def _host_from_target(target: str) -> str:
    target = target.strip()
    if "://" in target:
        return (urlparse(target).hostname or "").lower()
    # strip port / path
    host = target.split("/")[0].split(":")[0]
    return host.lower()


def classify(value: str) -> str:
    """Classify a scope value: 'url' | 'cidr' | 'ip' | 'host'.

    - 'https://a/b' or 'a.test/login'  -> url   (scheme and/or path present)
    - '10.0.0.0/24'                    -> cidr
    - '1.2.3.4'                        -> ip
    - 'acme.test' / '*.acme.test'      -> host
    """
    v = value.strip()
    if "://" in v:
        return "url"
    if "/" in v:
        last = v.rsplit("/", 1)[1]
        if last.isdigit():
            return "cidr"
        return "url"
    try:
        ipaddress.ip_address(v)
        return "ip"
    except ValueError:
        return "host"


def _split_host_path(value: str) -> tuple[str, str]:
    v = value.strip()
    p = urlparse(v if "://" in v else "http://" + v)
    return (p.hostname or "").lower(), (p.path or "")


def _matches_domain(host: str, pattern: str) -> bool:
    pattern = pattern.lower().lstrip(".")
    if pattern.startswith("*."):
        base = pattern[2:]
        return host == base or host.endswith("." + base)
    return host == pattern or host.endswith("." + pattern)


def _matches_cidr(host: str, cidr: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    try:
        return ip in ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False


def _rule_matches(rule: str, target: str) -> bool:
    """Does a scope rule match a target? URL rules match at URL-path precision
    (same host + path prefix) so excluding one URL does NOT exclude its host."""
    kind = classify(rule)
    if kind == "cidr":
        return _matches_cidr(_host_from_target(target), rule)
    if kind == "url":
        r_host, r_path = _split_host_path(rule)
        t_host, t_path = _split_host_path(target)
        if t_host != r_host:
            return False
        r_path = (r_path or "").rstrip("/")
        if not r_path:                      # URL rule with no path == whole host
            return True
        return t_path == r_path or t_path.startswith(r_path + "/")
    # host / ip rule -> match by host
    return _matches_domain(_host_from_target(target), rule)


@dataclass
class ScopeDecision:
    allowed: bool
    reason: str


@dataclass
class ScopeGate:
    """include/exclude rules. A target is in scope if it matches at least one
    include rule and no exclude rule. Empty include list = nothing allowed."""

    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "ScopeGate":
        inc = [r["value"] for r in rows if r.get("kind") == "include"]
        exc = [r["value"] for r in rows if r.get("kind") == "exclude"]
        return cls(includes=inc, excludes=exc)

    def check(self, target: str) -> ScopeDecision:
        host = _host_from_target(target)
        if not host:
            return ScopeDecision(False, f"no host parsed from target {target!r}")

        # Exclusions are precise: a URL exclusion only blocks that URL/sub-path,
        # not the whole host; a host/ip/cidr exclusion blocks the host/range.
        for rule in self.excludes:
            if _rule_matches(rule, target):
                return ScopeDecision(False, f"{target} matches exclude rule {rule!r}")
        if not self.includes:
            return ScopeDecision(False, "no include rules defined; scope is empty")
        for rule in self.includes:
            if _rule_matches(rule, target):
                return ScopeDecision(True, f"{host} matches include rule {rule!r}")
        return ScopeDecision(False, f"{host} matches no include rule")

    def tool_exclude_values(self, tool: str) -> list[str]:
        """Exclusion values suitable to hand to a given tool as a flag. Only the
        exclusion TYPES a tool can act on are returned; e.g. a URL exclusion is
        never passed to a host/IP-based scanner like nmap."""
        accepted = TOOL_EXCLUDE_TYPES.get(tool)
        if not accepted:
            return []
        out = []
        for ex in self.excludes:
            t = classify(ex)
            if t in accepted:
                # nmap/nuclei want the host for a URL (shouldn't happen since URL
                # isn't accepted), and the bare value otherwise.
                out.append(ex)
        return out


# Which exclusion TYPES each tool's exclude flag can accept. Tools not listed
# get no exclude flag (the scope gate still blocks out-of-scope targets).
# nmap --exclude and nuclei -exclude-hosts are host/IP based, so URL exclusions
# are intentionally NOT suitable for them.
TOOL_EXCLUDE_TYPES = {
    "nmap":   {"ip", "cidr", "host"},
    "nuclei": {"ip", "host"},
}


# ---------- argv-prefix interception (ARTEX-style) ----------

@dataclass
class ArgvRule:
    """A JSON array of 1..8 tokens. Matches a single simple command whose parsed
    prefix equals the pattern exactly. Flags are not matched by construction."""
    tokens: list[str]
    action: str = "deny"   # deny | approve-required

    def matches(self, argv: list[str]) -> bool:
        non_flags = [a for a in argv if not a.startswith("-")]
        return non_flags[:len(self.tokens)] == self.tokens


DEFAULT_DENY_RULES = [
    ArgvRule(["rm", "-rf"]),
    ArgvRule(["mkfs"]),
    ArgvRule(["dd"]),
    ArgvRule([":(){"]),       # fork bomb fragment
    ArgvRule(["shutdown"]),
    ArgvRule(["reboot"]),
    ArgvRule(["iptables"]),
]


@dataclass
class CommandGate:
    """Gate for raw commands run on the tools host. Enforces a binary allowlist and
    the argv deny rules above. Scope is checked separately against each target."""

    allowed_bins: set[str]
    deny_rules: list[ArgvRule] = field(default_factory=lambda: list(DEFAULT_DENY_RULES))

    def check(self, argv: list[str]) -> ScopeDecision:
        if not argv:
            return ScopeDecision(False, "empty command")
        binary = argv[0].split("/")[-1]
        if binary not in self.allowed_bins:
            return ScopeDecision(False, f"binary {binary!r} not in allowlist")
        for rule in self.deny_rules:
            if rule.matches(argv):
                return ScopeDecision(False, f"argv matches deny rule {rule.tokens}")
        return ScopeDecision(True, "ok")


def load_argv_rules(path: Optional[str]) -> list[ArgvRule]:
    if not path:
        return list(DEFAULT_DENY_RULES)
    with open(path) as f:
        data = json.load(f)
    rules = [ArgvRule(tokens=r["tokens"], action=r.get("action", "deny")) for r in data]
    return rules or list(DEFAULT_DENY_RULES)
