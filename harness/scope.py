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
import shlex
from dataclasses import dataclass, field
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
    def from_rows(cls, rows: list[dict]) -> ScopeGate:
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

    def check_flags(self, tool: str, flags) -> ScopeDecision:
        """Scope-check model-supplied free-form `flags` (or a bash `cmd`).

        `flags` reach the tool's argv verbatim, so (a) options that ADD targets
        (a second `-u`, `-l list.txt`, nmap `-iL`) are refused outright, and (b)
        every token that looks like a network destination (URL, IP, CIDR,
        dotted hostname, incl. `--opt=value` values) must pass `check()`.
        A bare in-scope extra host is allowed; anything else is denied."""
        denied = FLAG_TARGET_OPTS.get(tool, set())
        for tok in flag_tokens(flags):
            if tool == "dig" and tok.startswith("@"):
                continue        # `@resolver` picks the DNS server to ask, not a target
            name, _, value = tok.partition("=") if tok.startswith("-") else ("", "", tok)
            if name and name in denied:
                return ScopeDecision(
                    False, f"flag {name!r} adds targets to {tool} and is not allowed; "
                           f"use the target arg (one target per call)")
            cand = value if name else tok
            if cand and looks_like_target(cand):
                d = self.check(cand)
                if not d.allowed:
                    return ScopeDecision(False, f"flags token {cand!r}: {d.reason}")
        return ScopeDecision(True, "ok")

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


# ---------- free-form `flags` gate ----------
#
# Options that ADD scan targets (or read them from a file / run a command), per
# tool. Refused in model `flags` because the harness only scope-checks the
# `target` arg. MUST stay identical to FLAG_TARGET_OPTS in
# tool-agent/agent_server.py (defence in depth; the agent is stdlib-standalone,
# so it carries its own copy). tests/test_flags_scope.py asserts they match.
FLAG_TARGET_OPTS = {
    "nmap":      {"-iL", "-iR", "--resume"},
    "httpx":     {"-u", "-target", "-l", "-list", "-rr", "-request"},
    "nuclei":    {"-u", "-target", "-l", "-list", "-resume"},
    "katana":    {"-u", "-list", "-l"},
    "subfinder": {"-d", "-domain", "-dL", "-list"},
    "whatweb":   {"-i", "--input-file", "--url-prefix", "--url-suffix"},
    "dig":       {"-f"},
    "dalfox":    {"-b", "--blind"},
    "sqlmap":    {"-u", "--url", "-m", "-r", "-l", "-g", "-d"},
    "ffuf":      {"-u", "-request", "-input-cmd"},
}

# File extensions that are NOT real TLDs: a dotted token ending in one of these
# is a file name (`-o out.txt`, `-t x.yaml`), not a host.
_FILE_EXTS = {"txt", "json", "yaml", "yml", "xml", "csv", "html", "htm", "log",
              "lst", "nse", "gnmap", "nmap", "conf", "cfg", "ini", "toml", "out",
              "jsonl", "har", "pem", "key", "crt"}
_HOST_RE = re.compile(r"(?i)^\*?\.?[a-z0-9_-]+(\.[a-z0-9_-]+)*\.[a-z][a-z0-9-]{1,62}\.?$")


def flag_tokens(flags) -> list[str]:
    if not flags:
        return []
    if isinstance(flags, list):
        return [str(x) for x in flags]
    try:
        return shlex.split(str(flags))
    except ValueError:
        return str(flags).split()


def looks_like_target(token: str) -> bool:
    """Heuristic: is this token a network destination (and so must be in scope)?
    URLs, IPs, CIDRs, `host:port`, `host/path` and dotted hostnames are; ports,
    numbers, file paths and `file.ext` names are not. Errs toward True: a false
    positive only denies a call (safe), a false negative would leak scope."""
    t = token.strip().strip("'\"").lstrip("@")
    if not t or t.startswith(("-", "/", "./", "../", "~")):
        return False
    if "://" in t:
        return True
    head = t.split("/", 1)[0]
    if "/" in t:
        try:
            ipaddress.ip_network(t, strict=False)
            return True
        except ValueError:
            pass
    host = head
    if host.count(":") == 1:                      # host:port
        host = host.split(":", 1)[0]
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        pass
    if "=" in host or not _HOST_RE.match(host):
        return False
    return host.rstrip(".").rsplit(".", 1)[-1].lower() not in _FILE_EXTS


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


def load_argv_rules(path: str | None) -> list[ArgvRule]:
    if not path:
        return list(DEFAULT_DENY_RULES)
    with open(path) as f:
        data = json.load(f)
    rules = [ArgvRule(tokens=r["tokens"], action=r.get("action", "deny")) for r in data]
    return rules or list(DEFAULT_DENY_RULES)
