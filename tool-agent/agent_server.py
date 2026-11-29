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
  ARTEXNX_WORDLIST      default wordlist for ffuf (default seclists common.txt)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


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
DEFAULT_WORDLIST = os.environ.get(
    "ARTEXNX_WORDLIST", "/usr/share/seclists/Discovery/Web-Content/common.txt")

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


def flags_list(args: dict) -> list[str]:
    raw = args.get("flags", "")
    if isinstance(raw, list):
        return [str(x) for x in raw]
    return shlex.split(str(raw)) if raw else []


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


def build_argv(tool: str, args: dict) -> tuple[list[str], dict | None]:
    """Return (argv, traffic_spec). traffic_spec is set for HTTP tools."""
    target = str(args.get("target", "")).strip()
    f = flags_list(args)

    # Exclusions the harness deemed suitable for this tool (host/IP based).
    excl = args.get("exclude") or []
    excl = [str(x) for x in excl] if isinstance(excl, list) else []

    if tool == "nmap":
        ex = ["--exclude", ",".join(excl)] if excl else []
        return (["nmap", "-Pn", "-T3", *ex, *f, target], None)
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
        wl = args.get("wordlist") or DEFAULT_WORDLIST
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
        cmd = str(args.get("cmd", "")).strip()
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
                   "tls-cert", "github-dork"] + (["bash"] if ALLOW_BASH else [])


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
            installed = [t for t in AVAILABLE_TOOLS
                         if t == "bash"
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
