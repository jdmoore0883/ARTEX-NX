"""
Shared building blocks for bug-bounty scope importers.

An importer only has to answer two questions:

  1. "Which programs are there?"          -> Importer.list_programs()
  2. "What is this program's scope?"      -> Importer.fetch_scope(program)

Everything else — filtering (--handle / --only-open), deciding which scope items
are network-reachable, de-duplication, safe host pinning, and writing the
ARTEX-NX import files — is done by the framework (see cli.py / output.py), so
every importer behaves the same way.

Stdlib only. See docs/BOUNTY-IMPORT.md for how to write a custom importer.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional

# Per-thread warning sink, so the WebUI can show an importer's warnings for the
# job that produced them (see capture_warnings()).
_SINK = threading.local()

# Generic UA — never put the operator's name/email/handle here (RULE 0 / privacy).
USER_AGENT = "ARTEX-NX-bounty-import/1"


# --------------------------------------------------------------------------- #
#  Data model
# --------------------------------------------------------------------------- #
class ImporterError(RuntimeError):
    """Raise this for any expected failure (bad credentials, HTTP error, bad
    file). The CLI prints the message, so make it say what to check."""

    def __init__(self, msg: str, status: Optional[int] = None):
        super().__init__(msg)
        self.status = status


@dataclass
class ScopeItem:
    """One scope entry exactly as the platform states it.

    identifier : the asset as written by the platform ("*.acme.test",
                 "https://app.acme.test/api", "192.0.2.0/24", "com.acme.app", …)
    asset_type : the platform's own type label, free-form ("URL", "Wildcard",
                 "web-application", "android", "OTHER", …). The framework maps it.
    in_scope   : True for in-scope / eligible, False for out-of-scope.
    note       : optional free text (kept as a comment in the scope list).
    """
    identifier: str
    asset_type: str = ""
    in_scope: bool = True
    note: str = ""


@dataclass
class Program:
    """A bounty program / engagement.

    handle : short stable id used for file names and --handle matching.
    name   : display name; becomes the ARTEX-NX target name.
    open   : True if it accepts submissions, False if not, None if unknown.
    scope  : pre-loaded scope (for dump/file importers). Leave None to have the
             framework call Importer.fetch_scope(program) lazily.
    aliases: extra names that --handle also matches.
    raw    : anything the importer wants to carry from list -> fetch. The key
             "pre_skipped" ([(type, identifier, reason)]) is special: those
             entries are listed as "not imported" in the scope file.
    """
    handle: str
    name: str
    platform: str
    url: str = ""
    open: Optional[bool] = None
    state: str = ""
    scope: Optional[list] = None
    aliases: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)


class Importer:
    """Base class. Subclass it, set the class attributes, implement
    list_programs() and (unless you pre-load Program.scope) fetch_scope()."""

    name: str = ""              # CLI sub-command, lowercase: [a-z0-9-]+
    title: str = ""             # human name, e.g. "Acme Bounty Platform"
    description: str = ""       # one line, shown by --list-importers
    aliases: tuple = ()         # extra sub-command names
    official: bool = True       # False = unofficial endpoints / may break
    needs_credentials: bool = False
    # WebUI form hints (optional). The WebUI builds each importer's form from
    # add_arguments(); these override its guesses. secret_args: option dests
    # shown as password fields and never echoed back (default: dests containing
    # token/cookie/password/secret/key). upload_args: dests filled from file
    # uploads (default: a positional nargs='+' with metavar FILE).
    secret_args: tuple = ()
    upload_args: tuple = ()

    def __init__(self):
        self.args = None

    # ---- hooks ---------------------------------------------------------- #
    def add_arguments(self, parser) -> None:
        """Add importer-specific CLI options (credentials, input files, …).
        Common options (--out, --handle, --only-open, --list, …) already exist."""

    def setup(self, args) -> None:
        """Called once after argument parsing. Validate options/credentials
        here and raise ImporterError with a helpful message if something is
        missing. The default just stores args on self.args."""
        self.args = args

    def list_programs(self) -> list:
        """Return a list[Program]."""
        raise NotImplementedError

    def fetch_scope(self, program: Program) -> list:
        """Return a list[ScopeItem] for one program. The default returns the
        pre-loaded Program.scope."""
        if program.scope is not None:
            return program.scope
        raise NotImplementedError(f"{self.name}: fetch_scope() not implemented")

    # ---- helpers available to every importer --------------------------- #
    @staticmethod
    def warn(msg: str) -> None:
        sys.stderr.write(f"  warning: {msg}\n")
        sink = getattr(_SINK, "lines", None)
        if sink is not None:
            sink.append(str(msg))


@contextmanager
def capture_warnings():
    """Collect Importer.warn() messages raised in this thread into a list."""
    prev = getattr(_SINK, "lines", None)
    _SINK.lines = lines = []
    try:
        yield lines
    finally:
        _SINK.lines = prev


# --------------------------------------------------------------------------- #
#  HTTP helper (JSON, retries, 429 handling, polite throttle)
# --------------------------------------------------------------------------- #
class Http:
    def __init__(self, headers: Optional[dict] = None, *, throttle: float = 0.0,
                 timeout: int = 60, retries: int = 4, hint: str = ""):
        self.headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        self.headers.update(headers or {})
        self.throttle = throttle
        self.timeout = timeout
        self.retries = retries
        self.hint = hint            # appended to 401/403 errors
        self._last = 0.0

    def _wait(self):
        if self.throttle:
            delta = time.time() - self._last
            if delta < self.throttle:
                time.sleep(self.throttle - delta)
        self._last = time.time()

    def get_bytes(self, url: str, headers: Optional[dict] = None) -> bytes:
        hdrs = dict(self.headers)
        hdrs.update(headers or {})
        for attempt in range(self.retries + 1):
            self._wait()
            req = urllib.request.Request(url, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise ImporterError(f"HTTP {e.code} for {url}"
                                        + (f" — {self.hint}" if self.hint else ""),
                                        status=e.code)
                if e.code in (429, 502, 503, 504) and attempt < self.retries:
                    wait = 0
                    try:
                        wait = int(e.headers.get("Retry-After", "0") or 0)
                    except ValueError:
                        pass
                    wait = wait or 2 ** attempt
                    sys.stderr.write(f"  HTTP {e.code}; waiting {wait}s…\n")
                    time.sleep(wait)
                    continue
                body = e.read().decode(errors="replace")[:300]
                raise ImporterError(f"HTTP {e.code} for {url}: {body}", status=e.code)
            except urllib.error.URLError as e:
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise ImporterError(f"network error for {url}: {e.reason} — check "
                                    "connectivity / proxy settings")
        raise ImporterError(f"giving up on {url}")

    def get_json(self, url: str, headers: Optional[dict] = None):
        raw = self.get_bytes(url, headers)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ImporterError(f"{url} did not return JSON (got "
                                f"{raw[:80]!r}…) — the endpoint may have changed, "
                                "or the session/token is invalid")


# --------------------------------------------------------------------------- #
#  Scope normalisation (shared by every importer)
# --------------------------------------------------------------------------- #
# Words in a platform's type label that mean "this is reachable over the network".
NETWORK_WORDS = {
    "url", "urls", "website", "websites", "web", "domain", "domains", "wildcard",
    "cidr", "ip", "ips", "iprange", "ipaddress", "ip_address", "api", "apis",
    "host", "hostname", "hosts", "network", "server", "subdomain", "subdomains",
}
# Words that mean "not something ARTEX-NX can scan over the network".
NON_NETWORK_WORDS = {
    "android", "ios", "mobile", "apple", "google", "play", "store", "app", "apk",
    "ipa", "testflight", "source", "code", "hardware", "iot", "device", "devices",
    "executable", "executables", "downloadable", "binary", "desktop", "windows",
    "smart", "contract", "contracts", "blockchain", "model", "ai", "physical",
    "firmware", "extension", "plugin",
}

_HOST_RE = re.compile(r"^(\*\.)?([a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+"
                      r"[a-z0-9-]{2,63}\.?(:\d{1,5})?$", re.I)


def type_class(asset_type: str) -> str:
    """'network' | 'non-network' | 'untyped' for a platform type label."""
    words = {w for w in re.split(r"[^a-z0-9]+", (asset_type or "").lower()) if w}
    flat = re.sub(r"[^a-z0-9]", "", (asset_type or "").lower())
    if words & NON_NETWORK_WORDS:
        return "non-network"
    if words & NETWORK_WORDS or flat in NETWORK_WORDS:
        return "network"
    return "untyped"


def parse_network_identifier(raw: str) -> tuple[Optional[str], str, str]:
    """Normalise one identifier. Returns (value, kind, reason):
    value=None means "can't be expressed as an ARTEX-NX scope rule" (reason says
    why). kind is 'ip' | 'cidr' | 'wildcard' | 'host' | 'url'."""
    s = (raw or "").strip().strip(",;")
    if not s:
        return None, "", "empty"
    if any(c.isspace() for c in s):
        return None, "", "free text, not a host/URL/IP"
    # IP / CIDR
    try:
        ipaddress.ip_network(s, strict=False)
        return s, ("cidr" if "/" in s else "ip"), ""
    except ValueError:
        pass
    if re.match(r"^\d{1,3}(\.\d{1,3}){3}\s*-\s*\d", s):
        return None, "", "IP range — add it as CIDR(s) by hand"
    # URL (scheme present)
    if "://" in s:
        p = urllib.parse.urlparse(s)
        host = (p.hostname or "").lower()
        if not host:
            return None, "", "URL without a host"
        path = p.path or ""
        if "*" in host:
            if host.startswith("*.") and "*" not in host[2:] and _HOST_RE.match(host) \
                    and path.rstrip("*") in ("", "/"):
                return host, "wildcard", ""
            return None, "", "wildcard pattern ARTEX-NX scope can't express"
        if "*" in path.rstrip("*"):
            return None, "", "wildcard inside the path"
        netloc = (f"[{host}]" if ":" in host else host) + (f":{p.port}" if p.port else "")
        return f"{p.scheme or 'https'}://{netloc}{path.rstrip('*')}", "url", ""
    # bare host, optional path
    host_part, _, path = s.partition("/")
    host_part = host_part.lower().rstrip(".")
    if not _HOST_RE.match(host_part):
        return None, "", "not a host/URL/IP"
    if "*" in host_part[2:] if host_part.startswith("*.") else "*" in host_part:
        return None, "", "wildcard pattern ARTEX-NX scope can't express"
    if path:
        if "*" in path.rstrip("*"):
            return None, "", "wildcard inside the path"
        if host_part.startswith("*."):
            if path.rstrip("*") in ("",):
                return host_part, "wildcard", ""
            return None, "", "wildcard host with a path"
        return f"{host_part}/{path.rstrip('*')}", "url", ""
    return host_part, ("wildcard" if host_part.startswith("*.") else "host"), ""


@dataclass
class Normalised:
    entries: list            # [(kind 'include'|'exclude', value)]
    skipped: list            # [(asset_type, identifier, reason)]


def normalise(items: list, *, guess_untyped: bool = False,
              bare_hosts: bool = False) -> Normalised:
    """Turn ScopeItems into ARTEX-NX scope rules.

    Safety rules (scope denial is correct behaviour — never widen silently):
      * non-network types are skipped (listed for reference);
      * untyped/"other" in-scope items are skipped unless guess_untyped=True —
        out-of-scope ones are always kept as excludes when they parse
        (excluding more is always safe);
      * an exact in-scope host ("app.acme.test") is pinned as
        "https://app.acme.test" because a bare host rule in ARTEX-NX also
        matches every subdomain. Wildcards stay "*.acme.test". Excludes stay
        bare (broader exclusion is safer). bare_hosts=True disables pinning.
    """
    entries, skipped, seen = [], [], set()
    for it in items:
        if not isinstance(it, ScopeItem):
            continue
        ident = (it.identifier or "").strip()
        if not ident:
            continue
        tclass = type_class(it.asset_type)
        if tclass == "non-network":
            skipped.append((it.asset_type or "?", ident, "non-network asset"))
            continue
        if tclass == "untyped" and it.in_scope and not guess_untyped:
            skipped.append((it.asset_type or "untyped", ident,
                            "untyped in-scope item — review, or rerun with --guess-untyped"))
            continue
        parts = [p for p in ident.split(",") if p.strip()] or [ident]
        for part in parts:
            value, vkind, reason = parse_network_identifier(part)
            if value is None:
                skipped.append((it.asset_type or "?", part.strip(), reason))
                continue
            kind = "include" if it.in_scope else "exclude"
            if kind == "include" and vkind == "host" and not bare_hosts:
                value = f"https://{value}"
            key = (kind, value)
            if key in seen:
                continue
            seen.add(key)
            entries.append(key)
    return Normalised(entries, skipped)


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s or "").strip("-.") or "program"
