#!/usr/bin/env python3
"""
ARTEX-NX tool-execution agent.

Runs ON the tools host. Exposes a small, token-authenticated HTTP API the harness
calls to execute real offensive tools. It is the execution environment + the
recording layer rolled into one:

  * Bearer-token auth on every request.
  * A tool catalogue that maps {tool, args} -> a concrete, bounded argv (no raw
    shell by default; a guarded `bash` tool is allowlist-only and off unless
    enabled).
  * Every execution is run with a timeout and its full stdout/stderr/exit/duration
    returned to the harness, which stores it as a trace.
  * HTTP tools (curl) additionally return structured request/response "traffic"
    so findings can be bound to evidence.

Stdlib only (http.server) so it installs on a fresh host with zero pip deps.

Config via environment (see install.sh / artexnx-agent.env):
  ARTEXNX_AGENT_TOKEN   required bearer token
  ARTEXNX_AGENT_BIND    default 0.0.0.0
  ARTEXNX_AGENT_PORT    default 8799
  ARTEXNX_ALLOW_BASH    "1" to enable the guarded bash tool (default off)
  ARTEXNX_TOOL_TIMEOUT  per-tool timeout seconds (default 900)
  ARTEXNX_WORDLIST      default wordlist for ffuf (default: seclists common.txt if
                        installed, else the copy install-tools.sh downloads)
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def _version() -> str:
    # VERSION lives at the project root, one level up from this file.
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION")
    try:
        with open(path) as f:
            return f.read().strip() or "0.0.0"
    except OSError:
        return "0.0.0"


VERSION = _version()
TOKEN = os.environ.get("ARTEXNX_AGENT_TOKEN", "")
BIND = os.environ.get("ARTEXNX_AGENT_BIND", "0.0.0.0")
PORT = int(os.environ.get("ARTEXNX_AGENT_PORT", "8799"))
ALLOW_BASH = os.environ.get("ARTEXNX_ALLOW_BASH", "0") == "1"
TIMEOUT = int(os.environ.get("ARTEXNX_TOOL_TIMEOUT", "900"))
STDOUT_CAP = 400_000                 # bytes of a command's stdout returned
STDERR_CAP = 50_000
KILL_GRACE = 5                       # seconds between SIGTERM and SIGKILL
# Per-command packet capture (0.48.0): each tool runs in its own network
# namespace via pasta (package `passt`), unprivileged. "0" turns it off here.
CAPTURE_ON = os.environ.get("ARTEXNX_CAPTURE", "1") != "0"
PCAP_MAX_MB = int(os.environ.get("ARTEXNX_PCAP_MAX_MB", "200"))
# ffuf's default wordlist: ARTEXNX_WORDLIST if that file exists, else the first
# existing candidate. Hosts without the seclists package (it is Kali-only) get the
# pinned copy tool-agent/install-tools.sh downloads. Resolved per call, because
# the toolchain is often installed after the agent has started.
WORDLIST_CANDIDATES = (
    "/usr/share/seclists/Discovery/Web-Content/common.txt",
    "/usr/local/share/artexnx/wordlists/common.txt",
)


def default_wordlist() -> str:
    configured = os.environ.get("ARTEXNX_WORDLIST", "")
    for path in (configured, *WORDLIST_CANDIDATES):
        if path and os.path.isfile(path):
            return path
    return configured or WORDLIST_CANDIDATES[0]

# Binaries the guarded bash tool may invoke (defense in depth; scope is enforced
# harness-side, this is the on-box allowlist).
BASH_ALLOWED_BINS = {
    "nmap", "httpx", "nuclei", "katana", "ffuf", "dalfox", "sqlmap", "curl",
    "subfinder", "whatweb", "dig", "whois", "host", "openssl", "nikto", "wafw00f",
    "gobuster", "wget", "jq", "grep", "awk", "sed", "cat", "head", "echo", "cut",
}
BASH_DENY_SUBSTR = ["rm ", "mkfs", "dd ", ":(){", "shutdown", "reboot", ">/dev/",
                    "iptables", "curl http://169.254"]

# github-dork bounds. Code search is rate-limited by GitHub (~10 req/min), so the
# per-query result count is capped; pack fan-out is bounded by the playbook caps.
GITHUB_DORK_MAX_LIMIT = 100
# A single search term / qualifier token must match this (no leading '-' so it can
# never be read as a gh flag; no shell metacharacters by construction).
GITHUB_DORK_TOKEN_RE = re.compile(r"[\w.:/@*+#=,\"' -]{1,120}")


# Options that ADD targets (or read them from a file / run a command), refused
# in model `flags`. Defence in depth behind the harness ScopeGate.check_flags().
# MUST match FLAG_TARGET_OPTS in harness/scope.py (tests/test_flags_scope.py).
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


def flags_list(args: dict, tool: str = "") -> list[str]:
    raw = args.get("flags", "")
    # Same rule as the harness (tools.args_shape_error): one string, or a flat
    # list of plain values. Never stringify a dict / nested list into argv.
    if isinstance(raw, list):
        if not all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in raw):
            raise ValueError("flags must be a string or a list of strings")
        toks = [str(x) for x in raw]
    elif raw is None or isinstance(raw, str):
        toks = shlex.split(raw) if raw else []
    else:
        raise ValueError(f"flags must be a string or a list of strings, not {type(raw).__name__}")
    denied = FLAG_TARGET_OPTS.get(tool, set())
    for tok in toks:
        if tok.startswith("-") and tok.split("=", 1)[0] in denied:
            raise PermissionError(
                f"flag {tok.split('=', 1)[0]!r} adds targets to {tool} and is not allowed")
    return toks


def _norm_headers(h) -> dict:
    """Accept curl headers as a dict, a list of "K: V" strings, or one
    newline-separated "K: V" string (the model sends all three)."""
    if not h:
        return {}
    if isinstance(h, dict):
        return {str(k): str(v) for k, v in h.items()}
    lines = h.splitlines() if isinstance(h, str) else [str(x) for x in h]
    out = {}
    for line in lines:
        k, sep, v = line.partition(":")
        if sep and k.strip():
            out[k.strip()] = v.strip()
    return out


_NMAP_PORT_OPTS = ("-p", "--top-ports", "--port-ratio", "-F")


def _nmap_target(target: str, flags: list[str]) -> tuple[str, list[str]]:
    """nmap takes hosts, IPs and CIDRs only. Models often pass `host:port` or a
    URL; nmap rejects both. Return (host, extra_flags): the host alone, plus
    `-p <port>` when a port was given (or implied by an http/https URL) and the
    flags don't already choose ports. CIDRs and bare IPv6 pass through."""
    t = target.strip()
    port = ""
    if "://" in t:
        u = urlsplit(t)
        host = u.hostname or ""
        try:
            port = str(u.port or "")
        except ValueError:          # bad port in the URL: let nmap see the host only
            port = ""
        if not port and u.scheme in ("http", "https"):
            port = "80" if u.scheme == "http" else "443"
        t = host or t               # urlsplit strips IPv6 brackets, as nmap wants
    else:
        m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\]:(\d{1,5})", t) or \
            re.fullmatch(r"([^:/\s]+):(\d{1,5})", t)          # host:port, one colon
        if m:
            t, port = m.group(1), m.group(2)
    if port and not (1 <= int(port) <= 65535):
        port = ""
    # -p80 / -p 80 / --top-ports 100 / --top-ports=100 / -F: the flags choose ports
    has_ports = any(f.startswith("-p") or f.split("=", 1)[0] in _NMAP_PORT_OPTS
                    for f in flags)
    return t, (["-p", port] if port and not has_ports else [])


def build_argv(tool: str, args: dict) -> tuple[list[str], dict | None]:
    """Return (argv, traffic_spec). traffic_spec is set for HTTP tools."""
    target = str(args.get("target", "")).strip()
    f = flags_list(args, tool)

    # Exclusions the harness deemed suitable for this tool (host/IP based).
    excl = args.get("exclude") or []
    excl = [str(x) for x in excl] if isinstance(excl, list) else []

    if tool == "nmap":
        ex = ["--exclude", ",".join(excl)] if excl else []
        host, ports = _nmap_target(target, f)
        return (["nmap", "-Pn", "-T3", *ex, *ports, *f, host], None)
    if tool == "httpx":
        return (["httpx", "-silent", "-title", "-tech-detect", "-status-code",
                 "-u", target, *f], None)
    if tool == "nuclei":
        tags = args.get("tags")
        extra = ["-tags", str(tags)] if tags else []
        if excl:
            extra += ["-exclude-hosts", ",".join(excl)]
        return (["nuclei", "-silent", "-u", target, *extra, *f], None)
    if tool == "katana":
        return (["katana", "-silent", "-u", target, *f], None)
    if tool == "subfinder":
        return (["subfinder", "-silent", "-d", target, *f], None)
    if tool == "whatweb":
        return (["whatweb", "--color=never", target, *f], None)
    if tool == "dig":
        # Record type(s): list, or comma/space separated string. Keep only
        # well-formed type tokens so nothing can smuggle in a dig option.
        rtypes = args.get("type") or args.get("record") or "A"
        raw = rtypes if isinstance(rtypes, list) else str(rtypes).replace(",", " ").split()
        types = [str(t).upper() for t in raw if re.fullmatch(r"[A-Za-z]{1,10}", str(t))]
        return (["dig", "+nocmd", "+noall", "+answer", target, *(types or ["A"]), *f], None)
    if tool == "github-dork":
        # Discovery-only GitHub code search for secrets referencing an in-scope
        # domain. `target` is that domain (scope-gated harness-side); `pattern`
        # adds GitHub search qualifiers/terms. We do NOT authenticate against any
        # vendor to confirm a found key is live — that is a separate, higher-risk
        # action a human decides on. gh reads GH_TOKEN/GITHUB_TOKEN from the env.
        if not target:
            raise ValueError("github-dork needs a target (in-scope domain)")
        try:
            limit = int(args.get("limit", 30))
        except (TypeError, ValueError):
            limit = 30
        limit = max(1, min(limit, GITHUB_DORK_MAX_LIMIT))
        pattern = args.get("pattern", "")
        raw = pattern if isinstance(pattern, list) else shlex.split(str(pattern))
        pat_tokens = []
        for tok in raw:
            tok = str(tok)
            if tok.startswith("-"):
                raise PermissionError(
                    f"github-dork pattern token may not start with '-': {tok!r}")
            if not GITHUB_DORK_TOKEN_RE.fullmatch(tok):
                raise PermissionError(
                    f"github-dork pattern token has illegal characters: {tok!r}")
            pat_tokens.append(tok)
        return (["gh", "search", "code", target, *pat_tokens,
                 "--limit", str(limit),
                 "--json", "repository,path,sha,textMatches,url"], None)
    if tool == "dalfox":
        return (["dalfox", "url", target, *f], None)
    if tool == "sqlmap":
        return (["sqlmap", "-u", target, "--batch", *f], None)
    if tool == "ffuf":
        wl = args.get("wordlist") or default_wordlist()
        url = target if "FUZZ" in target else target.rstrip("/") + "/FUZZ"
        return (["ffuf", "-s", "-w", wl, "-u", url, *f], None)
    if tool == "curl":
        method = str(args.get("method", "GET")).upper()
        argv = ["curl", "-sS", "-i", "-m", "60", "-X", method]
        headers = _norm_headers(args.get("headers"))
        for k, v in headers.items():
            argv += ["-H", f"{k}: {v}"]
        if args.get("data"):
            argv += ["--data", str(args["data"])]
        argv.append(target)
        return (argv, {"method": method, "url": target,
                       "req_headers": headers,
                       "req_body": str(args.get("data", ""))})
    if tool == "bash":
        if not ALLOW_BASH:
            raise PermissionError("bash tool disabled (set ARTEXNX_ALLOW_BASH=1)")
        cmd = args.get("cmd", "")
        if not isinstance(cmd, str):
            raise ValueError("cmd must be a string")
        cmd = cmd.strip()
        low = cmd.lower()
        for bad in BASH_DENY_SUBSTR:
            if bad in low:
                raise PermissionError(f"command blocked by deny rule: {bad!r}")
        toks = shlex.split(cmd)
        if not toks or toks[0].split("/")[-1] not in BASH_ALLOWED_BINS:
            raise PermissionError(f"binary not allowlisted: {toks[0] if toks else '(empty)'}")
        return (["bash", "-c", cmd], None)
    raise ValueError(f"unknown tool {tool!r}")


def parse_curl_evidence(stdout: str, spec: dict) -> dict:
    """curl -i prints headers then body; split them into structured traffic."""
    status = 0
    headers: dict[str, str] = {}
    body = stdout
    # take the LAST header block (handles redirects)
    parts = stdout.split("\r\n\r\n")
    if len(parts) == 1:
        parts = stdout.split("\n\n")
    if len(parts) >= 2:
        head = parts[-2]
        body = parts[-1]
        for i, line in enumerate(head.splitlines()):
            if i == 0 and line.upper().startswith("HTTP/"):
                bits = line.split()
                if len(bits) >= 2 and bits[1].isdigit():
                    status = int(bits[1])
            elif ":" in line:
                k, _, v = line.partition(":")
                headers[k.strip()] = v.strip()
    out = dict(spec)
    out.update({"status_code": status, "resp_headers": headers,
                "resp_body": body[:262144]})
    return out


# ===================== api-probe: exposed-API-doc discovery =====================
# Finds API documentation an app has left reachable and parses the endpoint list
# out of it. Reimplemented from scratch (stdlib only) from the fingerprint ideas
# in APIKit (github.com/API-Security/APIKit): Swagger/OpenAPI, Spring Boot
# Actuator, GraphQL introspection, SOAP/WSDL, REST/WADL.
#
# Safety (invariant 2 — scope stays enforced):
#   * Probes ONLY the in-scope host:port the harness already scope-gated. Every
#     candidate URL is built from that origin; a request whose host drifts is
#     dropped.
#   * Never follows redirects (a 3xx to another host must not be fetched) and
#     never fetches a URL named *inside* a spec (those often point at other
#     hosts / servers). Discovered endpoints are REPORTED as text only.
#   * Does NOT auto-send requests to the endpoints it finds. Exercising them
#     (incl. unauthenticated-access checks) is a separate, scope-gated worker
#     decision, so it cannot silently hit a write endpoint.
API_PROBE_UA = "artexnx-api-probe"
API_PROBE_TIMEOUT = 15             # seconds per request
API_PROBE_MAX_ENDPOINTS = 300      # cap on endpoints reported per match
API_PROBE_MAX_BODY = 2_000_000     # bytes read per document

# Sensitive Spring Boot Actuator endpoints worth calling out in the summary so
# the model can set an appropriate finding severity.
ACTUATOR_SENSITIVE = {
    "env", "heapdump", "threaddump", "jolokia", "configprops", "beans",
    "mappings", "trace", "httptrace", "loggers", "shutdown", "sessions",
    "liquibase", "flyway", "metrics", "scheduledtasks", "caches", "conditions",
    "startup", "quartz", "integrationgraph",
}

# Candidate documentation locations by technology. Kept bounded on purpose.
_SWAGGER_PATHS = ["/v3/api-docs", "/v2/api-docs", "/openapi.json", "/swagger.json",
                  "/swagger/v1/swagger.json", "/api-docs", "/swagger-resources",
                  "/api/swagger.json", "/openapi.yaml", "/openapi.yml"]
_ACTUATOR_PATHS = ["/actuator", "/actuator/mappings", "/mappings", "/actuator/health"]
_GRAPHQL_PATHS = ["/graphql", "/api/graphql", "/v1/graphql", "/query", "/graphiql"]
_WSDL_PATHS = ["/?wsdl", "/?singleWsdl"]
_WADL_PATHS = ["/application.wadl"]

# Minimal introspection query (presence of data.__schema confirms GraphQL); the
# richer one pulls operation names.
_GQL_PING = '{"query":"{__schema{queryType{name}}}"}'
_GQL_INTROSPECT = ('{"query":"{__schema{queryType{fields{name}} '
                   'mutationType{fields{name}}}}"}')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses as-is instead of following them (an off-host redirect
    must never be fetched)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_API_OPENER = urllib.request.build_opener(_NoRedirect)


def _api_get(url: str, method: str = "GET", body: str | None = None) -> dict:
    """One bounded HTTP request to an in-scope URL. Never follows redirects."""
    data = body.encode() if body is not None else None
    headers = {"User-Agent": API_PROBE_UA, "Accept": "*/*"}
    if method == "POST":
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        resp = _API_OPENER.open(req, timeout=API_PROBE_TIMEOUT)
    except urllib.error.HTTPError as e:   # 4xx/5xx still carry a body we can read
        resp = e
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "status": 0, "headers": {}, "body": "",
                "error": str(getattr(e, "reason", e))}
    try:
        raw = resp.read(API_PROBE_MAX_BODY)
    except OSError as e:
        return {"ok": False, "status": 0, "headers": {}, "body": "", "error": str(e)}
    finally:
        resp.close()
    hdrs = {k.lower(): v for k, v in dict(getattr(resp, "headers", {}) or {}).items()}
    return {"ok": True, "status": int(getattr(resp, "status", 0) or 0),
            "headers": hdrs, "body": raw.decode("utf-8", "replace"), "error": ""}


def _api_base(target: str) -> str:
    """Normalise a target to a single scheme://host[:port] origin. If no scheme is
    given, default to https (probing one origin keeps request volume bounded and
    every request on the one scope-checked host)."""
    t = (target or "").strip()
    sp = urlsplit(t if "://" in t else "https://" + t)
    scheme = sp.scheme or "https"
    netloc = sp.netloc or sp.path.split("/", 1)[0]
    return f"{scheme}://{netloc}" if netloc else ""


def _json_or_none(body: str):
    try:
        return json.loads(body)
    except (ValueError, TypeError):
        return None


def extract_openapi_paths(body: str) -> list[str]:
    """Endpoint paths from an OpenAPI/Swagger document (JSON fully parsed; YAML by
    a conservative key regex, since the agent is stdlib-only)."""
    doc = _json_or_none(body)
    if isinstance(doc, dict) and isinstance(doc.get("paths"), dict):
        return [p for p in doc["paths"] if isinstance(p, str)]
    # YAML fallback: top-level-ish "  /path:" keys under a paths: block.
    out, in_paths = [], False
    for line in body.splitlines():
        if re.match(r"^\s*paths\s*:\s*$", line):
            in_paths = True
            continue
        if in_paths:
            if re.match(r"^\S", line):      # dedented back to another top key
                in_paths = False
                continue
            m = re.match(r"^\s+(/[^\s:'\"]*)\s*:", line)
            if m:
                out.append(m.group(1))
    return out


def extract_actuator_paths(body: str) -> list[str]:
    """Endpoint paths from an Actuator /actuator or /mappings body."""
    doc = _json_or_none(body)
    out: list[str] = []
    if isinstance(doc, dict):
        links = doc.get("_links")
        if isinstance(links, dict):            # Spring Boot 2.x /actuator
            for v in links.values():
                if isinstance(v, dict) and isinstance(v.get("href"), str):
                    path = urlsplit(v["href"]).path
                    if "{" not in path:
                        out.append(path)
            if out:
                return out
    # Fallback / Spring 1.x /mappings: pull quoted "/paths" from the raw body.
    for m in re.finditer(r'"(/[A-Za-z0-9_./*{}-]*)"', body):
        p = m.group(1)
        if "{" not in p and p not in out:
            out.append(p)
    return out


def parse_graphql_introspection(body: str) -> list[str]:
    """Operation names (queries + mutations) from an introspection response."""
    doc = _json_or_none(body)
    out: list[str] = []
    schema = (doc or {}).get("data", {}).get("__schema") if isinstance(doc, dict) else None
    if not isinstance(schema, dict):
        return out
    for key, prefix in (("queryType", "query"), ("mutationType", "mutation")):
        t = schema.get(key)
        if isinstance(t, dict) and isinstance(t.get("fields"), list):
            for fld in t["fields"]:
                if isinstance(fld, dict) and isinstance(fld.get("name"), str):
                    out.append(f"{prefix} {fld['name']}")
    return out


def extract_wsdl_operations(body: str) -> list[str]:
    """Operation names from a SOAP WSDL document."""
    return [m.group(1) for m in
            re.finditer(r'<(?:\w+:)?operation[^>]*\bname=["\']([^"\']+)["\']', body)]


def extract_wadl_paths(body: str) -> list[str]:
    """Resource paths from a REST WADL document."""
    return [m.group(1) for m in
            re.finditer(r'<(?:\w+:)?resource[^>]*\bpath=["\']([^"\']+)["\']', body)]


def _looks_openapi(body: str) -> bool:
    doc = _json_or_none(body)
    if isinstance(doc, dict) and (doc.get("swagger") or doc.get("openapi")
                                  or "paths" in doc):
        return True
    if isinstance(doc, list):   # /swagger-resources -> [{"location": "..."}]
        return any(isinstance(x, dict) and "location" in x for x in doc)
    return bool(re.search(r"^\s*(swagger|openapi)\s*:", body, re.MULTILINE))


def _looks_actuator(body: str) -> bool:
    doc = _json_or_none(body)
    if isinstance(doc, dict):
        return ("_links" in doc or "contexts" in doc
                or "/**/favicon.ico" in doc)
    return False


def _looks_wsdl(body: str) -> bool:
    return bool(re.search(r"<(?:\w+:)?definitions[^>]*wsdl", body)
                or "http://schemas.xmlsoap.org/wsdl" in body)


def _looks_wadl(body: str) -> bool:
    return "wadl" in body and "<application" in body


def _graphql_confirmed(body: str) -> bool:
    doc = _json_or_none(body)
    return isinstance(doc, dict) and isinstance(doc.get("data"), dict) \
        and "__schema" in doc["data"]


def _actuator_severity_note(paths: list[str]) -> list[str]:
    hits = []
    for p in paths:
        leaf = p.rstrip("/").rsplit("/", 1)[-1].lower()
        if leaf in ACTUATOR_SENSITIVE and leaf not in hits:
            hits.append(leaf)
    return hits


def _api_probe(target: str) -> dict:
    """Probe one in-scope origin for exposed API documentation."""
    start = time.time()

    def dur() -> int:
        return int((time.time() - start) * 1000)

    base = _api_base(target)
    if not base:
        return {"ok": False, "error": "missing/unparseable target", "argv": [],
                "stdout": "", "stderr": "", "exit_code": -1, "duration_ms": 0}
    base_host = urlsplit(base).hostname

    checked = 0
    matches: list[dict] = []       # each: type, url, status, endpoints, sensitive
    primary_traffic: dict | None = None

    def record(mtype, url, status, endpoints, body, req_method="GET",
               req_body="", resp_headers=None):
        nonlocal primary_traffic
        endpoints = endpoints[:API_PROBE_MAX_ENDPOINTS]
        entry = {"type": mtype, "url": url, "status": status,
                 "endpoints": endpoints,
                 "sensitive": _actuator_severity_note(endpoints) if mtype == "SpringBootActuator" else []}
        matches.append(entry)
        # Keep the most useful hit's request/response as finding evidence.
        rank = {"SpringBootActuator": 5, "OpenAPI-Swagger": 4, "GraphQL": 3,
                "SOAP-WSDL": 2, "REST-WADL": 1}
        if primary_traffic is None or \
                rank.get(mtype, 0) > rank.get(primary_traffic.get("_type"), 0):
            primary_traffic = {
                "_type": mtype, "method": req_method, "url": url,
                "req_headers": {"User-Agent": API_PROBE_UA},
                "req_body": req_body, "status_code": status,
                "resp_headers": resp_headers or {},
                "resp_body": body[:262144]}

    def probe(path, extractor, confirm, mtype):
        nonlocal checked
        url = base + path
        if urlsplit(url).hostname != base_host:   # never drift off the scoped host
            return
        checked += 1
        r = _api_get(url)
        if not r["ok"] or r["status"] != 200 or not confirm(r["body"]):
            return
        record(mtype, url, r["status"], extractor(r["body"]), r["body"],
               resp_headers=r["headers"])

    for p in _SWAGGER_PATHS:
        probe(p, extract_openapi_paths, _looks_openapi, "OpenAPI-Swagger")
    for p in _ACTUATOR_PATHS:
        probe(p, extract_actuator_paths, _looks_actuator, "SpringBootActuator")
    for p in _WSDL_PATHS:
        probe(p, extract_wsdl_operations, _looks_wsdl, "SOAP-WSDL")
    for p in _WADL_PATHS:
        probe(p, extract_wadl_paths, _looks_wadl, "REST-WADL")
    for p in _GRAPHQL_PATHS:
        url = base + p
        if urlsplit(url).hostname != base_host:
            continue
        checked += 1
        r = _api_get(url, method="POST", body=_GQL_PING)
        if not r["ok"] or r["status"] != 200 or not _graphql_confirmed(r["body"]):
            continue
        r2 = _api_get(url, method="POST", body=_GQL_INTROSPECT)
        checked += 1
        ops = parse_graphql_introspection(r2["body"]) if r2["ok"] else []
        record("GraphQL", url, r["status"], ops,
               r2["body"] if r2["ok"] else r["body"],
               req_method="POST", req_body=_GQL_INTROSPECT,
               resp_headers=(r2["headers"] if r2["ok"] else r["headers"]))

    # Build the summary the model reads.
    lines = [f"api-probe target: {base}", f"paths checked: {checked}",
             f"api documentation found: {len(matches)}", ""]
    for m in matches:
        lines.append(f"[{m['type']}] {m['url']}  (HTTP {m['status']})")
        lines.append(f"    endpoints/operations parsed: {len(m['endpoints'])}")
        if m["sensitive"]:
            lines.append(f"    SENSITIVE actuator endpoints exposed: "
                         f"{', '.join(m['sensitive'])}")
        for ep in m["endpoints"][:50]:
            lines.append(f"      - {ep}")
        if len(m["endpoints"]) > 50:
            lines.append(f"      ... (+{len(m['endpoints']) - 50} more)")
        lines.append("")
    if not matches:
        lines.append("(no exposed API documentation matched on this origin)")

    result = {"ok": True, "argv": ["api-probe", base], "stdout": "\n".join(lines),
              "stderr": "", "exit_code": 0, "duration_ms": dur(), "error": ""}
    if primary_traffic is not None:
        primary_traffic.pop("_type", None)
        result["traffic"] = primary_traffic
    return result


def _host_port(target: str, default_port: int = 443) -> tuple[str, int]:
    """Pull host + port out of a URL, host:port, or bare host."""
    t = (target or "").strip()
    if "://" in t:
        t = t.split("://", 1)[1]
    t = t.split("/", 1)[0].split("?", 1)[0]          # drop any path/query
    port = default_port
    if t.startswith("["):                             # [ipv6]:port literal
        host, _, rest = t[1:].partition("]")
        rest = rest.lstrip(":")
        if rest.isdigit():
            port = int(rest)
    elif t.count(":") == 1:
        host, _, p = t.partition(":")
        if p.isdigit():
            port = int(p)
    else:
        host = t
    return host, port


# --------------------------------------------------------------------------- #
#  Running a command (0.48.0): own process group, capped streaming reads, and
#  the WHOLE group killed on timeout and after exit, so tool sub-processes
#  (sqlmap, nuclei workers, nmap scripts) never keep hitting the target.
# --------------------------------------------------------------------------- #
def _reader(stream, cap: int, out: dict) -> None:
    buf, dropped = bytearray(), 0
    try:
        for chunk in iter(lambda: stream.read(65536), b""):
            room = cap - len(buf)
            if room > 0:
                buf += chunk[:room]
            dropped += max(0, len(chunk) - max(room, 0))
    except (OSError, ValueError):
        pass
    out["data"], out["dropped"] = bytes(buf), dropped


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _exec(argv: list, timeout: int | None = None, env: dict | None = None,
          stdin_data: bytes | None = None, stdout_cap: int = STDOUT_CAP,
          stderr_cap: int = STDERR_CAP) -> dict:
    """Run argv in a new session. stdout/stderr are read as they come and capped
    (the rest is counted, not kept); output is decoded with errors="replace".
    On timeout the whole process group gets SIGTERM, then SIGKILL; after a normal
    exit, leftovers in the group are killed too. Partial output is returned."""
    timeout = TIMEOUT if timeout is None else timeout
    start = time.time()
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin_data is not None
                            else subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, start_new_session=True)
    o, e = {}, {}
    ts = [threading.Thread(target=_reader, args=(proc.stdout, stdout_cap, o), daemon=True),
          threading.Thread(target=_reader, args=(proc.stderr, stderr_cap, e), daemon=True)]
    for t in ts:
        t.start()
    if stdin_data is not None:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except OSError:
            pass
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            _killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    # leftovers: background children the tool started and didn't reap
    _killpg(proc.pid, signal.SIGTERM)
    for t in ts:
        t.join(KILL_GRACE)
    if any(t.is_alive() for t in ts):
        _killpg(proc.pid, signal.SIGKILL)
        for t in ts:
            t.join(2)
    return {"stdout": o.get("data", b"").decode("utf-8", "replace"),
            "stderr": e.get("data", b"").decode("utf-8", "replace"),
            "stdout_dropped": o.get("dropped", 0), "stderr_dropped": e.get("dropped", 0),
            "exit_code": proc.returncode if not timed_out else -1,
            "timed_out": timed_out, "duration_ms": int((time.time() - start) * 1000)}


# --------------------------------------------------------------------------- #
#  Per-command packet capture (0.48.0). pasta runs the tool in its own user +
#  network namespace and writes that namespace's traffic to a pipe; _PcapCapper
#  keeps whole packets up to the cap and only counts the rest.
# --------------------------------------------------------------------------- #
_PCAP_PROBE: dict = {}
_PCAP_MAXREC = 262_144 + 64          # snaplen bound; bigger = corrupt stream
# --no-map-gw: by default pasta maps the gateway address to the tools host's own
# loopback, so a scan of an in-scope router would silently hit this host.
# No port forwarding either (-t/-u/-T/-U none): that would bypass the capture.
PASTA_NET_OPTS = ["--no-map-gw", "-t", "none", "-u", "none", "-T", "none", "-U", "none"]
PASTA_NOISE = ("No routable interface for IPv", "Saving packet capture to ",
               "Couldn't get any nameserver address")


def capture_status() -> dict:
    """{available, reason}: probed once (a no-op command inside pasta)."""
    if _PCAP_PROBE:
        return dict(_PCAP_PROBE)
    if not CAPTURE_ON:
        _PCAP_PROBE.update(available=False, reason="disabled on this agent (ARTEXNX_CAPTURE=0)")
    elif not shutil.which("pasta"):
        _PCAP_PROBE.update(available=False, reason="pasta not installed (package passt)")
    elif not shutil.which("unshare"):
        _PCAP_PROBE.update(available=False, reason="unshare not installed (util-linux)")
    else:
        try:
            r = subprocess.run(["pasta", "--config-net", "-q", "-f", *PASTA_NET_OPTS,
                                "--", "true"],
                               capture_output=True, timeout=15, check=False)
            ok = r.returncode == 0
            _PCAP_PROBE.update(available=ok, reason="" if ok else
                               "pasta failed: " + (r.stderr.decode("utf-8", "replace")
                                                   .strip()[:300] or f"exit {r.returncode}")
                               + " (are unprivileged user namespaces allowed? on Ubuntu"
                               " 23.10+ see kernel.apparmor_restrict_unprivileged_userns"
                               " and the passt AppArmor profile)")
        except (OSError, subprocess.TimeoutExpired) as ex:
            _PCAP_PROBE.update(available=False, reason=f"pasta failed: {ex}")
    return dict(_PCAP_PROBE)


class _PcapCapper(threading.Thread):
    """Reads a pcap stream from `src` (a FIFO), writes whole packets to `dst`
    until `cap` bytes, then keeps reading and counting. Totals cover everything
    that passed, so truncation is measured exactly."""

    def __init__(self, src: str, dst: str, cap: int):
        super().__init__(daemon=True)
        self.src, self.dst, self.cap = src, dst, cap
        self.bytes_total = self.packets_total = 0
        self.bytes_kept = self.packets_kept = 0
        self.truncated = self.corrupt = False
        self.opened = threading.Event()

    def run(self):
        try:
            with open(self.src, "rb") as f, open(self.dst, "wb") as out:
                self.opened.set()
                self._copy(f, out)
        except OSError:
            self.corrupt = True
        finally:
            self.opened.set()

    def _copy(self, f, out):
        hdr = f.read(24)
        if len(hdr) < 24:
            self.corrupt = bool(hdr)
            return
        magic = struct.unpack("<I", hdr[:4])[0]
        endian = "<" if magic in (0xA1B2C3D4, 0xA1B23C4D) else ">"
        out.write(hdr)
        self.bytes_total = self.bytes_kept = 24
        while True:
            rh = f.read(16)
            if len(rh) < 16:
                return
            incl = struct.unpack(endian + "IIII", rh)[2]
            if incl > _PCAP_MAXREC:            # not a pcap stream any more: drain only
                self.corrupt = True
                self.bytes_total += 16
                for chunk in iter(lambda: f.read(65536), b""):
                    self.bytes_total += len(chunk)
                return
            body = f.read(incl)
            n = 16 + len(body)
            self.bytes_total += n
            self.packets_total += 1
            if not self.truncated and self.bytes_kept + n <= self.cap:
                out.write(rh + body)
                self.bytes_kept += n
                self.packets_kept += 1
            else:
                self.truncated = True


def _cap_bytes(req: dict | None) -> int:
    try:
        mb = int((req or {}).get("cap_mb", 50))
    except (TypeError, ValueError):
        mb = 50
    return max(1, min(mb, PCAP_MAX_MB)) * 1024 * 1024


class _Capture:
    """One run's capture: a private temp dir, the pasta-wrapped argv, the env
    with SSLKEYLOGFILE, and the files + stats afterwards."""

    def __init__(self, req: dict | None):
        self.cap = _cap_bytes(req)
        self.dir = tempfile.mkdtemp(prefix="artexnx-run-")
        os.chmod(self.dir, 0o700)
        self.fifo = os.path.join(self.dir, "pcap.fifo")
        os.mkfifo(self.fifo, 0o600)
        self.pcap = os.path.join(self.dir, "capture.pcap")
        self.keys = os.path.join(self.dir, "tls-keys.log")
        self.dsb = os.path.join(self.dir, "capture-keys.pcapng")
        self.resolv = os.path.join(self.dir, "resolv.conf")
        with open(self.resolv, "w") as fh:
            fh.write("nameserver 169.254.1.1\n")
        self.capper = _PcapCapper(self.fifo, self.pcap, self.cap)
        self.capper.start()

    def wrap(self, argv: list) -> tuple[list, dict]:
        # DNS goes through the captured interface to pasta's forwarder via a
        # private resolv.conf bind-mounted in a mount namespace.
        wrapped = ["pasta", "--config-net", "-q", "-f", "-l", os.path.join(self.dir, "pasta.log"),
                   "-p", self.fifo, "--dns-forward", "169.254.1.1", *PASTA_NET_OPTS, "--",
                   "unshare", "-m", "sh", "-c",
                   'mount --bind "$0" /etc/resolv.conf 2>/dev/null; exec "$@"',
                   self.resolv, *argv]
        env = {**os.environ, "SSLKEYLOGFILE": self.keys}
        return wrapped, env

    def finish(self) -> dict:
        if not self.capper.opened.wait(0.1):     # pasta never opened the pipe
            try:
                fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass
        self.capper.join(30)
        c = self.capper
        info = {"status": "captured" if c.bytes_total else "failed",
                "reason": "" if c.bytes_total else "no packets were captured",
                "bytes_total": c.bytes_total, "packets_total": c.packets_total,
                "bytes_kept": c.bytes_kept, "packets_kept": c.packets_kept,
                "truncated": c.truncated, "corrupt": c.corrupt, "cap_bytes": self.cap,
                "keys_bytes": 0, "dsb_bytes": 0, "files": []}
        if c.bytes_kept:
            info["files"].append("capture.pcap")
        if os.path.isfile(self.keys) and os.path.getsize(self.keys):
            info["keys_bytes"] = os.path.getsize(self.keys)
            info["files"].append("tls-keys.log")
            if c.bytes_kept and shutil.which("editcap"):
                r = _exec(["editcap", "--inject-secrets", f"tls,{self.keys}", self.pcap,
                           self.dsb], timeout=120)
                if r["exit_code"] == 0 and os.path.isfile(self.dsb):
                    info["dsb_bytes"] = os.path.getsize(self.dsb)
                    info["files"].append("capture-keys.pcapng")
        return info

    def path(self, name: str) -> str:
        return {"capture.pcap": self.pcap, "tls-keys.log": self.keys,
                "capture-keys.pcapng": self.dsb}[name]

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def _strip_pasta_noise(stderr: str) -> str:
    return "\n".join(ln for ln in stderr.split("\n")
                     if not ln.startswith(PASTA_NOISE)).lstrip("\n")


class RunCtx:
    """One /run request's capture context. The capture is created lazily, on
    the first command that actually runs, so refusals produce no capture."""

    def __init__(self, req: dict | None = None):
        self.req = req if isinstance(req, dict) else {}
        self.cap: _Capture | None = None
        self.info: dict | None = None
        self.bundle_dir: str | None = None
        if not self.req.get("enabled"):
            if self.req:
                self.info = {"status": "disabled", "reason": "capture is off in Settings"}
            return
        st = capture_status()
        if not st["available"]:
            self.info = {"status": "unavailable", "reason": st["reason"]}

    @property
    def wanted(self) -> bool:
        return bool(self.req.get("enabled")) and self.info is None

    def capture(self) -> _Capture | None:
        if self.cap is None and self.wanted:
            try:
                self.cap = _Capture(self.req)
            except OSError as ex:
                self.info = {"status": "failed", "reason": f"capture setup failed: {ex}"}
        return self.cap

    def finish(self) -> dict | None:
        if self.cap is not None:
            self.info = self.cap.finish()
        elif self.wanted:
            self.info = {"status": "failed", "reason": "no command was run"}
        return self.info

    def cleanup(self):
        if self.cap is not None:
            self.cap.cleanup()
        if self.bundle_dir:
            shutil.rmtree(self.bundle_dir, ignore_errors=True)


def _run(argv: list, ctx: RunCtx | None, timeout: int | None = None,
         stdin_data: bytes | None = None, stdout_cap: int = STDOUT_CAP) -> dict:
    """_exec, inside pasta when this request is capturing."""
    cap = ctx.capture() if ctx is not None else None
    if cap is None:
        return _exec(argv, timeout, stdin_data=stdin_data, stdout_cap=stdout_cap)
    wrapped, env = cap.wrap(argv)
    r = _exec(wrapped, timeout, env=env, stdin_data=stdin_data, stdout_cap=stdout_cap)
    r["stderr"] = _strip_pasta_noise(r["stderr"])
    return r


def _fail(error: str, argv: list | None = None, exit_code: int = -1, **extra) -> dict:
    return {"ok": False, "error": error, "argv": argv or [], "stdout": "", "stderr": "",
            "exit_code": exit_code, "duration_ms": 0, **extra}


def _timeout_result(r: dict, argv: list, timeout: int) -> dict:
    """A timed-out run: ok=False, but the partial output is kept (0.48.0)."""
    return {"ok": False, "error": f"timeout after {timeout}s (process group killed)",
            "argv": argv, "stdout": r["stdout"], "stderr": r["stderr"],
            "exit_code": -1, "duration_ms": r["duration_ms"], "timed_out": True}


def _fetch_tls_cert(host: str, port: int, ctx: RunCtx | None = None) -> dict:
    """Fetch the server's leaf certificate and parse it, without a shell.

    Two vetted argv invocations (no shell, no interpolation of untrusted text into
    a command string): `openssl s_client` to capture the PEM, then `openssl x509`
    fed that PEM on stdin. Empty stdin gives s_client an immediate EOF so it
    doesn't hang waiting for request data after the handshake. Only s_client
    touches the network, so only it runs inside the capture.
    """
    s_argv = ["openssl", "s_client", "-connect", f"{host}:{port}", "-servername", host]
    s = _run(s_argv, ctx, timeout=min(TIMEOUT, 60), stdin_data=b"")
    if s["timed_out"]:
        out = _timeout_result(s, s_argv, min(TIMEOUT, 60))
        out["error"] = f"tls handshake timeout to {host}:{port}"
        return out
    m = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                  s["stdout"], re.DOTALL)
    if not m:
        detail = ((s["stderr"] or s["stdout"]).strip() or "no certificate")[:500]
        return {"ok": False, "error": f"no certificate from {host}:{port}: {detail}",
                "argv": s_argv, "stdout": s["stdout"][:4000], "stderr": s["stderr"][:4000],
                "exit_code": s["exit_code"], "duration_ms": s["duration_ms"]}
    x_argv = ["openssl", "x509", "-noout", "-subject", "-issuer", "-dates",
              "-ext", "subjectAltName"]
    x = _exec(x_argv, 30, stdin_data=m.group(0).encode())
    dur = s["duration_ms"] + x["duration_ms"]
    if x["timed_out"]:
        return {"ok": False, "error": "openssl x509 parse timeout", "argv": x_argv,
                "stdout": "", "stderr": "", "exit_code": -1, "duration_ms": dur}
    return {"ok": True, "argv": [*s_argv, "|", *x_argv], "stdout": x["stdout"],
            "stderr": x["stderr"], "exit_code": x["exit_code"], "duration_ms": dur,
            "error": ""}


def _api_probe_captured(target: str, ctx: RunCtx) -> dict:
    """api-probe is in-process urllib; to capture it, run this same file as a
    child (`--internal-api-probe <target>`) inside pasta and read its JSON."""
    argv = [sys.executable, os.path.abspath(__file__), "--internal-api-probe", target]
    r = _run(argv, ctx, stdout_cap=8_000_000)
    if r["timed_out"]:
        return _timeout_result(r, ["api-probe", target], TIMEOUT)
    try:
        out = json.loads(r["stdout"])
        if not isinstance(out, dict):
            raise ValueError("not an object")
        return out
    except ValueError:
        return {"ok": False, "error": "api-probe child failed: "
                + (r["stderr"].strip()[-500:] or f"exit {r['exit_code']}"),
                "argv": ["api-probe", target], "stdout": "", "stderr": r["stderr"][-4000:],
                "exit_code": r["exit_code"], "duration_ms": r["duration_ms"]}


def run_tool(tool: str, args: dict, ctx: RunCtx | None = None) -> dict:
    if tool == "api-probe":
        target = str(args.get("target", "")).strip()
        if not target:
            return _fail("missing target")
        if ctx is not None and ctx.wanted:
            return _api_probe_captured(target, ctx)
        return _api_probe(target)
    if tool == "tls-cert":
        host, port = _host_port(str(args.get("target", "")), 443)
        raw_port = args.get("port")
        if isinstance(raw_port, (int, str)) and str(raw_port).isdigit():
            port = int(raw_port)
        if not host:
            return _fail("missing target")
        if shutil.which("openssl") is None:
            return _fail("openssl not installed on this host", ["openssl"], 127)
        return _fetch_tls_cert(host, port, ctx)

    try:
        argv, traffic_spec = build_argv(tool, args)
    except (PermissionError, ValueError) as e:
        return _fail(str(e))

    binary = argv[0]
    if binary != "bash" and shutil.which(binary) is None:
        return _fail(f"{binary} not installed on this host", argv, 127)

    r = _run(argv, ctx)
    if r["timed_out"]:
        return _timeout_result(r, argv, TIMEOUT)
    result = {"ok": True, "argv": argv, "stdout": r["stdout"], "stderr": r["stderr"],
              "exit_code": r["exit_code"], "duration_ms": r["duration_ms"], "error": ""}
    if r["stdout_dropped"]:
        result["stdout_dropped"] = r["stdout_dropped"]
    if traffic_spec is not None:
        result["traffic"] = parse_curl_evidence(r["stdout"], traffic_spec)
    return result


def execute(tool: str, args: dict, capture_req: dict | None = None) -> tuple[dict, RunCtx]:
    """run_tool + capture bookkeeping. The caller must call ctx.cleanup()."""
    ctx = RunCtx(capture_req)
    try:
        result = run_tool(tool, args, ctx)
    except Exception as ex:  # noqa: BLE001 - a crash is a result, not a dead request
        result = _fail(f"agent error: {type(ex).__name__}: {ex}")
    info = ctx.finish()
    if info is not None:
        result["capture"] = info
    return result, ctx


TAR_MEMBERS = ("result.json", "capture.pcap", "tls-keys.log", "capture-keys.pcapng")


def build_bundle(result: dict, ctx: RunCtx, compress: bool = False) -> str:
    """Write the tar result bundle (result.json first, then the capture files)
    into a temp file and return its path. Caller deletes it (ctx.cleanup() does
    when there's a capture dir)."""
    base = ctx.cap.dir if ctx.cap is not None else tempfile.mkdtemp(prefix="artexnx-run-")
    if ctx.cap is None:
        ctx.bundle_dir = base
    path = os.path.join(base, "bundle.tar")
    data = json.dumps(result).encode()
    with tarfile.open(path, "w:gz" if compress else "w") as tar:
        ti = tarfile.TarInfo("result.json")
        ti.size, ti.mtime, ti.mode = len(data), int(time.time()), 0o600
        tar.addfile(ti, io.BytesIO(data))
        for name in (result.get("capture") or {}).get("files", []):
            if ctx.cap is not None and name in TAR_MEMBERS[1:]:
                tar.add(ctx.cap.path(name), arcname=name, recursive=False)
    return path


AVAILABLE_TOOLS = ["nmap", "httpx", "nuclei", "katana", "ffuf", "dalfox",
                   "sqlmap", "curl", "subfinder", "whatweb", "dig",
                   "tls-cert", "github-dork", "api-probe"] + (["bash"] if ALLOW_BASH else [])


class Handler(BaseHTTPRequestHandler):
    server_version = f"artexnx-tool-agent/{VERSION}"

    def _auth_ok(self) -> bool:
        if not TOKEN:
            return False
        got = self.headers.get("Authorization", "")
        return got == f"Bearer {TOKEN}"

    def _send(self, code: int, payload: dict):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *a):  # quieter logging
        print(f"[tool-agent] {self.address_string()} {fmt % a}", flush=True)

    def do_GET(self):
        if self.path == "/health":
            if not self._auth_ok():
                return self._send(401, {"error": "unauthorized"})
            # tls-cert isn't a binary of its own — it's available when openssl is.
            # api-probe is pure-stdlib (urllib), so it's always available.
            installed = [t for t in AVAILABLE_TOOLS
                         if t == "bash"
                         or t == "api-probe"
                         or (t == "tls-cert" and shutil.which("openssl"))
                         or shutil.which(t)]
            cap = capture_status()
            return self._send(200, {"ok": True, "version": VERSION, "tools": installed,
                                    "bash_enabled": ALLOW_BASH,
                                    "capture": {**cap, "max_mb": PCAP_MAX_MB},
                                    "bundle": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._auth_ok():
            return self._send(401, {"error": "unauthorized"})
        if self.path != "/run":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length).decode())
        except Exception:  # noqa: BLE001
            return self._send(400, {"error": "invalid json"})
        tool = body.get("tool", "")
        args = body.get("args", {}) or {}
        args_s = json.dumps(args, sort_keys=True)
        if len(args_s) > 2000:
            args_s = args_s[:2000] + "...(truncated)"
        print(f"[tool-agent] run {tool} {args_s}", flush=True)
        capture_req = body.get("capture") if isinstance(body.get("capture"), dict) else None
        wants_tar = "application/x-tar" in self.headers.get("Accept", "")
        if not wants_tar:
            capture_req = None   # an old harness can't receive files: don't capture
        result, ctx = execute(tool, args, capture_req)
        try:
            if not result.get("ok"):
                # Refusals (bash disabled, deny rule, not allowlisted, not installed,
                # timeout) never reach a process, so say so next to the request.
                print(f"[tool-agent] refused/failed {tool}: {result.get('error', '')} "
                      f"args={args_s}", flush=True)
            if wants_tar:
                self._send_bundle(result, ctx, bool((capture_req or {}).get("compress")))
            else:
                self._send(200, result)
        finally:
            ctx.cleanup()

    def _send_bundle(self, result: dict, ctx: RunCtx, compress: bool):
        """The tar result bundle (0.48.0): result.json, then the raw capture
        files. No base64, and the agent pushes it on the reply it already sends."""
        path = build_bundle(result, ctx, compress)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-tar")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as fh:
            shutil.copyfileobj(fh, self.wfile, 1 << 20)


def _sweep_stale_runs() -> None:
    """Remove capture dirs a killed agent left behind (own, older than the tool
    timeout + 1 h, so another agent's live run is never touched)."""
    tmp, cutoff = tempfile.gettempdir(), time.time() - TIMEOUT - 3600
    try:
        names = os.listdir(tmp)
    except OSError:
        return
    for n in names:
        p = os.path.join(tmp, n)
        try:
            st = os.lstat(p)
            if (n.startswith("artexnx-run-") and os.path.isdir(p) and not os.path.islink(p)
                    and st.st_uid == os.getuid() and st.st_mtime < cutoff):
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--internal-api-probe":
        # child mode for a captured api-probe (see _api_probe_captured)
        print(json.dumps(_api_probe(sys.argv[2])), flush=True)
        return
    if not TOKEN:
        raise SystemExit("ARTEXNX_AGENT_TOKEN is required (see install.sh)")
    _sweep_stale_runs()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"[tool-agent] listening on {BIND}:{PORT}  bash={'on' if ALLOW_BASH else 'off'}",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
