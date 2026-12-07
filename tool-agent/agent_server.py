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

import json
import os
import re
import shlex
import shutil
import subprocess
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


def _fetch_tls_cert(host: str, port: int) -> dict:
    """Fetch the server's leaf certificate and parse it, without a shell.

    Two vetted argv invocations (no shell, no interpolation of untrusted text into
    a command string): `openssl s_client` to capture the PEM, then `openssl x509`
    fed that PEM on stdin. Empty stdin ("") gives s_client an immediate EOF so it
    doesn't hang waiting for request data after the handshake.
    """
    start = time.time()
    s_argv = ["openssl", "s_client", "-connect", f"{host}:{port}",
              "-servername", host]
    def dur() -> int:
        return int((time.time() - start) * 1000)
    try:
        s = subprocess.run(s_argv, input="", capture_output=True, text=True,
                           timeout=min(TIMEOUT, 60), check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"tls handshake timeout to {host}:{port}",
                "argv": s_argv, "stdout": "", "stderr": "", "exit_code": -1,
                "duration_ms": dur()}
    m = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                  s.stdout, re.DOTALL)
    if not m:
        detail = ((s.stderr or s.stdout).strip() or "no certificate")[:500]
        return {"ok": False, "error": f"no certificate from {host}:{port}: {detail}",
                "argv": s_argv, "stdout": s.stdout[:4000], "stderr": s.stderr[:4000],
                "exit_code": s.returncode, "duration_ms": dur()}
    x_argv = ["openssl", "x509", "-noout", "-subject", "-issuer", "-dates",
              "-ext", "subjectAltName"]
    try:
        x = subprocess.run(x_argv, input=m.group(0), capture_output=True, text=True,
                           timeout=30, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "openssl x509 parse timeout", "argv": x_argv,
                "stdout": "", "stderr": "", "exit_code": -1, "duration_ms": dur()}
    return {"ok": True, "argv": [*s_argv, "|", *x_argv],
            "stdout": x.stdout[:400000], "stderr": x.stderr[:50000],
            "exit_code": x.returncode, "duration_ms": dur(), "error": ""}


def run_tool(tool: str, args: dict) -> dict:
    if tool == "api-probe":
        target = str(args.get("target", "")).strip()
        if not target:
            return {"ok": False, "error": "missing target", "argv": [], "stdout": "",
                    "stderr": "", "exit_code": -1, "duration_ms": 0}
        return _api_probe(target)
    if tool == "tls-cert":
        host, port = _host_port(str(args.get("target", "")), 443)
        raw_port = args.get("port")
        if isinstance(raw_port, (int, str)) and str(raw_port).isdigit():
            port = int(raw_port)
        if not host:
            return {"ok": False, "error": "missing target", "argv": [], "stdout": "",
                    "stderr": "", "exit_code": -1, "duration_ms": 0}
        if shutil.which("openssl") is None:
            return {"ok": False, "error": "openssl not installed on this host",
                    "argv": ["openssl"], "stdout": "", "stderr": "", "exit_code": 127,
                    "duration_ms": 0}
        return _fetch_tls_cert(host, port)

    try:
        argv, traffic_spec = build_argv(tool, args)
    except (PermissionError, ValueError) as e:
        return {"ok": False, "error": str(e), "argv": [], "stdout": "",
                "stderr": "", "exit_code": -1, "duration_ms": 0}

    binary = argv[0]
    if binary != "bash" and shutil.which(binary) is None:
        return {"ok": False, "error": f"{binary} not installed on this host",
                "argv": argv, "stdout": "", "stderr": "", "exit_code": 127,
                "duration_ms": 0}

    start = time.time()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT,
                              check=False)   # tool exit code is reported, not raised
        dur = int((time.time() - start) * 1000)
        result = {
            "ok": True, "argv": argv, "stdout": proc.stdout[:400000],
            "stderr": proc.stderr[:50000], "exit_code": proc.returncode,
            "duration_ms": dur, "error": "",
        }
        if traffic_spec is not None:
            result["traffic"] = parse_curl_evidence(proc.stdout, traffic_spec)
        return result
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {TIMEOUT}s", "argv": argv,
                "stdout": "", "stderr": "", "exit_code": -1,
                "duration_ms": int((time.time() - start) * 1000)}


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
            return self._send(200, {"ok": True, "version": VERSION, "tools": installed,
                                    "bash_enabled": ALLOW_BASH})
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
        result = run_tool(tool, args)
        if not result.get("ok"):
            # Refusals (bash disabled, deny rule, not allowlisted, not installed,
            # timeout) never reach a process, so say so next to the request.
            print(f"[tool-agent] refused/failed {tool}: {result.get('error', '')} "
                  f"args={args_s}", flush=True)
        self._send(200, result)


def main():
    if not TOKEN:
        raise SystemExit("ARTEXNX_AGENT_TOKEN is required (see install.sh)")
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"[tool-agent] listening on {BIND}:{PORT}  bash={'on' if ALLOW_BASH else 'off'}",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
