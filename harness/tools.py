"""
Tool dispatch: the harness side of the tool agent.

Workers never run tools in the harness process. They emit a tool request, the
harness checks scope, forwards it to the tool agent over an authenticated HTTP
call, and stores the full I/O as a trace (and, for HTTP tools, as traffic
evidence). This is the ARTEX "worker -> recording proxy -> real tool" path, with
the tools host playing the role of the execution environment.
"""

from __future__ import annotations

import json
import os
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from scope import ScopeDecision, ScopeGate

# The catalogue the model is told about. The tool agent owns the real argv
# templates; this list is the planner/worker-visible contract.
TOOL_CATALOGUE = {
    "nmap":    "Port/service scan. args: {target, flags?}",
    "httpx":   "HTTP probe / tech fingerprint. args: {target, flags?}",
    "nuclei":  "Template-based vuln scan. args: {target, flags?, tags?}",
    "katana":  "Crawl a site for endpoints. args: {target, flags?}",
    "ffuf":    "Content/parameter fuzzing. args: {target, wordlist?, flags?}",
    "dalfox":  "XSS scanner. args: {target, flags?}",
    "sqlmap":  "SQL injection testing. args: {target, flags?}",
    "curl":    "Single HTTP request, captured as evidence. args: {target, method?, headers?, data?}",
    "subfinder": "Passive subdomain enumeration. args: {target, flags?}",
    "whatweb": "Web tech fingerprint. args: {target, flags?}",
    "dig":     "DNS lookup (A/AAAA/CNAME/MX/TXT/NS/...). args: {target, type?, flags?}",
    "tls-cert": "Fetch & parse the TLS certificate (subject/issuer/validity/SANs). args: {target, port?}",
    "github-dork": "Search public GitHub code for leaked secrets referencing an in-scope domain (discovery only; does NOT validate found keys). args: {target (in-scope domain), pattern? (GitHub search qualifier/term, e.g. filename:.env), limit?}",
    "api-probe": "Discover exposed API documentation on an in-scope host (Swagger/OpenAPI, Spring Boot Actuator, GraphQL introspection, SOAP/WSDL, REST/WADL) and parse out the endpoint/operation list. Probes the given origin only; never follows redirects or auto-sends to discovered endpoints. args: {target (in-scope URL/host)}",
    "bash":    "Guarded shell command on the tools host (allowlisted binaries only). args: {cmd}",
}

# tools whose target must pass the scope gate. github-dork's target is the
# in-scope DOMAIN the search is restricted to, so it is gated like any host:
# the worker may only dork for the client's own identifiers.
TARGETED_TOOLS = {"nmap", "httpx", "nuclei", "katana", "ffuf", "dalfox",
                  "sqlmap", "curl", "subfinder", "whatweb", "dig", "tls-cert",
                  "github-dork", "api-probe"}


@dataclass
class ToolResult:
    ok: bool
    tool: str
    argv: list
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int
    traffic: dict | None = None   # for HTTP tools: method/url/status/headers/body
    error: str = ""
    # Packet capture (0.48.0): the agent's capture report ({status, reason,
    # bytes_*, packets_*, truncated, cap_bytes, keys_bytes, dsb_bytes, files})
    # and the received files {bundle name: temp path}. capture_dir is a temp dir
    # the caller removes (release()).
    capture: dict | None = None
    capture_files: dict = field(default_factory=dict)
    capture_dir: str = ""
    timed_out: bool = False

    def release(self) -> None:
        if self.capture_dir:
            shutil.rmtree(self.capture_dir, ignore_errors=True)
            self.capture_dir = ""
            self.capture_files = {}


# Files a tar result bundle may carry (anything else is skipped, never written).
BUNDLE_FILES = ("capture.pcap", "tls-keys.log", "capture-keys.pcapng")
BUNDLE_RESULT_MAX = 64 * 1024 * 1024
BUNDLE_KEYS_MAX = 64 * 1024 * 1024


def _copy_capped(src, dst_path: str, limit: int) -> int:
    n = 0
    with open(dst_path, "wb") as out:
        os.chmod(dst_path, 0o600)
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                return n
            n += len(chunk)
            if n > limit:
                raise ValueError(f"bundle member over {limit} bytes")
            out.write(chunk)


def read_bundle(fileobj, cap_bytes: int) -> tuple[dict, dict, str]:
    """Stream-read a tar result bundle: (result, {name: path}, temp dir).
    result.json must come first; only BUNDLE_FILES regular files are kept, each
    size-limited (the pcap to the cap we asked for plus slack). The temp dir is
    removed on any error."""
    tmp = tempfile.mkdtemp(prefix="artexnx-bundle-")
    os.chmod(tmp, 0o700)
    files: dict = {}
    result = None
    limits = {"capture.pcap": cap_bytes + 1024 * 1024, "tls-keys.log": BUNDLE_KEYS_MAX,
              "capture-keys.pcapng": cap_bytes + BUNDLE_KEYS_MAX + 4 * 1024 * 1024}
    try:
        with tarfile.open(fileobj=fileobj, mode="r|*") as tar:
            for m in tar:
                if result is None:
                    if m.name != "result.json" or not m.isfile() or m.size > BUNDLE_RESULT_MAX:
                        raise ValueError("bundle does not start with result.json")
                    result = json.loads(tar.extractfile(m).read().decode())
                    if not isinstance(result, dict):
                        raise ValueError("result.json is not an object")
                    continue
                if m.name not in BUNDLE_FILES or not m.isfile() or m.name in files:
                    continue
                path = os.path.join(tmp, m.name)
                _copy_capped(tar.extractfile(m), path, limits[m.name])
                files[m.name] = path
        if result is None:
            raise ValueError("empty bundle")
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return result, files, tmp


class ToolAgentClient:
    def __init__(self, base_url: str, token: str, timeout: int = 1800):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _post(self, path: str, payload: dict, bundle_cap: int | None = None
              ) -> tuple[dict, dict, str]:
        """POST JSON. With bundle_cap, ask for a tar result bundle (old agents
        just answer JSON). Returns (result, files, temp dir)."""
        data = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self.token}"}
        if bundle_cap is not None:
            headers["Accept"] = "application/x-tar, application/json;q=0.5"
        req = urllib.request.Request(self.base_url + path, data=data, method="POST",
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if "application/x-tar" in resp.headers.get("Content-Type", ""):
                    try:
                        return read_bundle(resp, bundle_cap or 0)
                    except (ValueError, tarfile.TarError, OSError) as e:
                        raise RuntimeError(f"tool-agent sent a bad result bundle: {e}")
                return json.loads(resp.read().decode()), {}, ""
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            raise RuntimeError(f"tool-agent HTTP {e.code}: {body[:300]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"tool-agent unreachable at {self.base_url}: {e.reason}")

    def health(self) -> dict:
        req = urllib.request.Request(
            self.base_url + "/health",
            headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())

    def run(self, tool: str, args: dict, capture: dict | None = None) -> ToolResult:
        """capture: {"enabled": bool, "cap_mb": int} from Settings, or None."""
        payload: dict = {"tool": tool, "args": args}
        cap_bytes = None
        if capture is not None:
            payload["capture"] = {"enabled": bool(capture.get("enabled")),
                                  "cap_mb": int(capture.get("cap_mb", 50))}
            cap_bytes = payload["capture"]["cap_mb"] * 1024 * 1024
        resp, files, tmp = self._post("/run", payload, cap_bytes)
        cap = resp.get("capture") if isinstance(resp.get("capture"), dict) else None
        if capture is not None and cap is None:
            cap = ({"status": "unavailable", "reason": "tool agent does not support "
                    "capture (re-run install.sh --agent on the tools host)"}
                   if capture.get("enabled") else
                   {"status": "disabled", "reason": "capture is off in Settings"})
        return ToolResult(
            ok=resp.get("ok", False),
            tool=tool,
            argv=resp.get("argv", []),
            stdout=resp.get("stdout", ""),
            stderr=resp.get("stderr", ""),
            exit_code=resp.get("exit_code", -1),
            duration_ms=resp.get("duration_ms", 0),
            traffic=resp.get("traffic"),
            error=resp.get("error", ""),
            capture=cap, capture_files=files, capture_dir=tmp,
            timed_out=bool(resp.get("timed_out")),
        )


def args_shape_error(tool: str, args) -> str:
    """"" if the args are well-formed, else an INVALID ARGS message for the model.
    `flags` must be ONE string of extra CLI options or a flat list of plain
    values; a dict / nested list used to be stringified into junk argv words
    (e.g. "{silent:" "True}"). bash `cmd` must be a string. The tool agent
    enforces the same rule (agent_server.flags_list)."""
    if not isinstance(args, dict):
        return f"INVALID ARGS: args must be an object, got {type(args).__name__}"
    if tool == "bash":
        cmd = args.get("cmd")
        if cmd is not None and not isinstance(cmd, str):
            return f"INVALID ARGS: 'cmd' must be a string, got {type(cmd).__name__}"
        return ""
    flags = args.get("flags")
    if flags is None or isinstance(flags, str):
        return ""
    if isinstance(flags, list) and all(
            isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in flags):
        return ""
    return ("INVALID ARGS: 'flags' must be a string of extra command-line options "
            "(e.g. \"-p 80,443\") or a list of strings, not "
            f"{'a list containing objects/lists/booleans' if isinstance(flags, list) else 'a ' + type(flags).__name__}. "
            "Not run; resend with flags as a string.")


class ToolDispatcher:
    """Scope-aware front door the worker loop uses."""

    def __init__(self, agent: ToolAgentClient, scope: ScopeGate,
                 capture: dict | None = None):
        self.agent = agent
        self.scope = scope
        self.capture = capture      # {"enabled", "cap_mb"} from Settings, or None

    def precheck(self, tool: str, args: dict) -> str:
        """Every harness-side refusal, without running anything: "" if the call
        may go to the agent, else the error. Used by dispatch() and BEFORE asking
        the operator to approve a call (never ask about a call that would be
        refused anyway)."""
        if tool not in TOOL_CATALOGUE:
            return f"unknown tool {tool!r}"
        # scope enforcement for targeted tools
        if tool in TARGETED_TOOLS:
            target = str(args.get("target", "")).strip()
            if not target:
                return "missing target"
            decision: ScopeDecision = self.scope.check(target)
            if not decision.allowed:
                return f"SCOPE DENIED: {decision.reason}"
        bad = args_shape_error(tool, args)
        if bad:
            return bad
        # Free-form flags (and a bash cmd) reach argv verbatim: refuse
        # target-adding options and scope-check every destination-like token.
        extra = args.get("cmd") if tool == "bash" else args.get("flags")
        if extra:
            decision = self.scope.check_flags(tool, extra)
            if not decision.allowed:
                return f"SCOPE DENIED: {decision.reason}"
        return ""

    def dispatch(self, tool: str, args: dict) -> ToolResult:
        err = self.precheck(tool, args)
        if err:
            return ToolResult(False, tool, [], "", "", -1, 0, error=err)
        # Hand the tool the exclusions it can actually use (suitable types only).
        suitable = self.scope.tool_exclude_values(tool)
        if suitable and "exclude" not in args:
            args = {**args, "exclude": suitable}
        try:
            if self.capture is None:
                return self.agent.run(tool, args)
            return self.agent.run(tool, args, capture=self.capture)
        except Exception as e:  # noqa: BLE001
            return ToolResult(False, tool, [], "", "", -1, 0, error=str(e))
