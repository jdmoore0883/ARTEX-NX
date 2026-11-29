"""
ARTEX-NX Playbooks: the deterministic, token-reduction layer.

A *pack* is a shareable file (TOML preferred, JSON accepted) holding a set of
*rules*. A rule is a declarative "when this is observed, run that tool" mapping,
distilled from the AutoRecon idea of chaining service discovery into targeted
follow-up scans. Rules are consulted by the RuleDriver (agents/rules.py) before
the LLM; a matched rule runs deterministically with no model turn, which is the
whole point — cutting token spend on the mechanical recon fan-out.

Design notes:
  * Packs live in a `playbooks/` folder next to the database (operator-owned,
    editable, exportable, shareable). Default packs ship in
    `harness/playbooks_default/` and are SEEDED into that folder on first use as
    ordinary user packs (no read-only packs). A `.seeded.json` manifest records
    the shipped version+checksum of each so a future upgrade process can tell an
    untouched pack from an edited one.
  * Everything is stdlib only. TOML is read with `tomllib`; a tiny bespoke
    emitter writes the small subset we use (metadata + `[[rule]]` blocks with
    inline `when`/`then` tables) so promoted/created packs round-trip as TOML.
  * The rule schema is intentionally small: `when` is a set of predicates ANDed
    together over a normalized view of an asset; `then` is one `run_tool`. OR is
    expressed by writing two rules.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PACKS_DIR = os.path.join(HERE, "playbooks_default")
PACKS_DIRNAME = "playbooks"
LEARNED_PACK = "learned"
MANIFEST_NAME = ".seeded.json"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

# Ports we can name a service from when the asset didn't carry one explicitly.
PORT_SERVICE = {
    "21": "ftp", "22": "ssh", "25": "smtp", "53": "dns",
    "80": "http", "110": "pop3", "139": "smb", "143": "imap",
    "443": "https", "445": "smb", "993": "imaps", "995": "pop3s",
    "1433": "mssql", "3306": "mysql", "3389": "rdp", "5432": "postgres",
    "6379": "redis", "8080": "http", "8443": "https", "27017": "mongodb",
}
# Template tokens a rule's `then.args` may reference.
VAR_TOKENS = ("url", "host", "port", "scheme", "value", "ip")


# --------------------------------------------------------------------------- #
#  Rule model
# --------------------------------------------------------------------------- #
@dataclass
class Rule:
    id: str
    name: str
    when: dict
    then: dict
    enabled: bool = True
    origin: str = "user"          # builtin | user | learned
    pack: str = ""                # pack (file stem) this rule came from

    @property
    def tool(self) -> str:
        return str(self.then.get("tool", ""))


def valid_pack_name(name: str) -> bool:
    return bool(_NAME_RE.match(name or ""))


# --------------------------------------------------------------------------- #
#  Asset normalization + signatures (the matching subject)
# --------------------------------------------------------------------------- #
def _split_hostport(value: str):
    """Return (scheme, host, port, path) parsed loosely from an asset value."""
    scheme = host = port = ""
    path = ""
    v = (value or "").strip()
    if "://" in v:
        scheme, rest = v.split("://", 1)
        hostpart = rest.split("/", 1)
        if len(hostpart) == 2:
            path = "/" + hostpart[1]
        hp = hostpart[0]
    else:
        hp = v
    # strip any path fragment that survived (host:port/path with no scheme)
    if "/" in hp:
        hp, rest = hp.split("/", 1)
        if not path:
            path = "/" + rest
    if hp.count(":") == 1:           # host:port (ignore IPv6 for this heuristic)
        host, port = hp.split(":", 1)
    else:
        host = hp
    return scheme, host, port, path


def asset_vars(asset: dict) -> dict:
    """Template variables + a normalized service name for one asset."""
    attrs = asset.get("attrs")
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs or "{}")
        except (TypeError, ValueError):
            attrs = {}
    attrs = attrs or {}
    value = asset.get("value", "") or ""
    scheme, host, port, _path = _split_hostport(value)
    port = str(attrs.get("port", port) or "")
    scheme = str(attrs.get("scheme", scheme) or "")
    service = str(attrs.get("service", "") or "")
    if not service and port:
        service = PORT_SERVICE.get(port, "")
    if not scheme:
        if service in ("https",) or port in ("443", "8443"):
            scheme = "https"
        elif service in ("http",) or port in ("80", "8080"):
            scheme = "http"
    host = host or value
    # build a URL for web-ish services
    if scheme in ("http", "https"):
        netloc = host + (f":{port}" if port and port not in ("80", "443") else "")
        url = f"{scheme}://{netloc}"
    elif "://" in value:
        url = value
    else:
        url = host
    return {
        "value": value, "host": host, "port": port, "scheme": scheme,
        "ip": host, "url": url, "service": service,
    }


def signature_for(asset: dict, vars: dict | None = None) -> str:
    """Low-cardinality normalized key for a decision context (an asset)."""
    v = vars or asset_vars(asset)
    kind = asset.get("kind", "asset")
    if kind == "service":
        tag = v.get("service") or (f"port{v['port']}" if v.get("port") else "any")
        return f"service|{tag}"
    if kind == "endpoint":
        return f"endpoint|{'params' if '?' in (asset.get('value') or '') else 'path'}"
    return f"{kind}|any"


# --------------------------------------------------------------------------- #
#  Matching + templating
# --------------------------------------------------------------------------- #
def _match(pattern, value: str) -> bool:
    try:
        return re.fullmatch(str(pattern), str(value or ""), re.IGNORECASE) is not None
    except re.error:
        return str(pattern).lower() == str(value or "").lower()


def rule_matches(rule: Rule, asset: dict, vars: dict) -> bool:
    """Every predicate in `when` must match (logical AND). Unknown predicate
    keys are ignored so forward-compatible packs don't hard-fail."""
    w = rule.when or {}
    for key, pat in w.items():
        if key == "asset_kind":
            if not _match(pat, asset.get("kind", "")):
                return False
        elif key == "service":
            if not _match(pat, vars.get("service", "")):
                return False
        elif key == "port":
            if not _match(pat, vars.get("port", "")):
                return False
        elif key == "scheme":
            if not _match(pat, vars.get("scheme", "")):
                return False
        elif key == "value":
            if not _match(pat, asset.get("value", "")):
                return False
        elif key == "has_param":
            has = "?" in (asset.get("value", "") or "")
            if bool(pat) != has:
                return False
        # unknown keys: ignored
    return True


def render_args(template_args: dict, vars: dict) -> dict:
    """Substitute {host}/{port}/{url}/... tokens into a rule's arg template.
    Only known tokens are replaced; nothing can introduce an argv flag (the tool
    agent's build_argv maps known arg keys to a bounded argv)."""
    out = {}
    for k, val in (template_args or {}).items():
        if isinstance(val, str):
            s = val
            for tok in VAR_TOKENS:
                s = s.replace("{" + tok + "}", str(vars.get(tok, "")))
            out[k] = s
        else:
            out[k] = val
    return out


# A concrete value only counts as "present" in an arg when it isn't glued to
# more hostname characters: "example.com" is NOT in "www.example.com" or
# "example.com.evil". Edge checks apply only where the value itself starts/ends
# with a word char, so "https://x/a/" still matches in "https://x/a/FUZZ".
_HOSTCH = r"A-Za-z0-9_\-"


def _bounded_re(concrete: str) -> re.Pattern:
    left = f"(?<![{_HOSTCH}.])" if re.match(r"\w", concrete) else ""
    right = f"(?![{_HOSTCH}]|\\.[{_HOSTCH}])" if re.search(r"\w$", concrete) else ""
    return re.compile(left + re.escape(concrete) + right)


def bounded_in(concrete: str, text: str) -> bool:
    return bool(concrete) and _bounded_re(concrete).search(text or "") is not None


def _token_subs(vars: dict) -> list[tuple[str, str]]:
    """(concrete, "{token}") pairs to abstract, longest first. When several
    tokens share one concrete string, keep the one that renders back correctly
    on *other* assets: a scheme-less string is a {host} (a host asset's url is
    just its host, so "https://{url}" would become "https://https://..." on an
    asset that has a scheme); a string with a scheme is a {url}/{value}."""
    owner: dict[str, str] = {}
    for concrete in {str(vars.get(t, "")) for t in VAR_TOKENS if vars.get(t)}:
        order = (("url", "value", "host", "ip", "port", "scheme") if "://" in concrete
                 else ("host", "ip", "port", "scheme", "value", "url"))
        for t in order:
            if str(vars.get(t, "")) == concrete:
                owner[concrete] = "{" + t + "}"
                break
    return sorted(owner.items(), key=lambda kv: len(kv[0]), reverse=True)


def canonicalize_args(args: dict, vars: dict) -> str:
    """Reverse of render_args: turn a concrete LLM-chosen arg dict into a
    comparable template signature by abstracting host/url/value/port back to
    their tokens (only at hostname boundaries, see _bounded_re). Returns a
    stable JSON string."""
    subs = [(_bounded_re(c), tok) for c, tok in _token_subs(vars)]
    out = {}
    for k, val in (args or {}).items():
        if k == "exclude":            # dispatcher-injected; not part of identity
            continue
        if isinstance(val, str):
            s = val
            for rx, tok in subs:
                s = rx.sub(lambda _m, t=tok: t, s)
            out[k] = s
        else:
            out[k] = val
    return json.dumps(out, sort_keys=True)


_TOKEN_RE = re.compile(r"\{(" + "|".join(VAR_TOKENS) + r")\}")


def promotable(signature: str, args) -> tuple[bool, str]:
    """Can this candidate safely become a rule? Returns (ok, reason).

    A rule must be a *template*: it fires on every matching asset of every
    target, so its args have to say where to aim via {host}/{url}/... tokens.
    Refused: decisions we couldn't tie to an asset (signature 'unknown'), args
    with no token at all (a fixed target), and tokens spliced into a larger
    name/URL ("www.{host}", "https://{url}"), which render to wrong targets."""
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except (TypeError, ValueError):
            return False, "unreadable args"
    if not signature or signature == "unknown":
        return False, ("not tied to a known asset, so the args name a fixed target "
                       "(would run against that target on every engagement)")
    strs = [v for v in (args or {}).values() if isinstance(v, str)]
    if not any(_TOKEN_RE.search(v) for v in strs):
        return False, "no {host}/{url}/... placeholder: the args name a fixed target"
    for v in strs:
        for m in _TOKEN_RE.finditer(v):
            tok, before, after = m.group(1), v[:m.start()], v[m.end():]
            # glued before: "www.{host}"; glued after: "{host}.evil"/"{host}x".
            # {url}/{value} may be followed by a path ("{value}FUZZ"), so only a
            # ".label" suffix counts as glued for them.
            glued_after = (r"[A-Za-z0-9_-]|\.[A-Za-z0-9]" if tok in ("host", "ip")
                           else r"\.[A-Za-z0-9]")
            if tok in ("host", "ip", "value", "url") and (
                    re.search(r"[A-Za-z0-9_.-]$", before) and not before.endswith("://")
                    or re.match(glued_after, after)):
                return False, f"placeholder {{{tok}}} is spliced into a larger name in {v!r}"
            if tok in ("url", "value") and before.endswith("://"):
                return False, f"{{{tok}}} already carries a scheme; {v!r} would double it"
    return True, ""


def fingerprint(tool: str, args: dict) -> str:
    """Stable identity of an executed command (tool + resolved args), used to
    dedupe across chains and restart/continue. `exclude` is ignored."""
    clean = {k: v for k, v in (args or {}).items() if k != "exclude"}
    blob = tool + "|" + json.dumps(clean, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
#  Pack parsing + serialization
# --------------------------------------------------------------------------- #
def parse_pack(text: str, fmt: str) -> dict:
    """Normalize a TOML or JSON pack into {name,version,description,rules:[...]}.
    Raises ValueError on a malformed pack."""
    try:
        if fmt == "json":
            data = json.loads(text or "{}")
        else:
            data = tomllib.loads(text or "")
    except (ValueError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"could not parse pack ({fmt}): {e}")
    if not isinstance(data, dict):
        raise ValueError("pack must be a table/object")
    rules = data.get("rules")
    if rules is None:
        rules = data.get("rule", [])        # TOML [[rule]] array-of-tables
    if not isinstance(rules, list):
        raise ValueError("'rules' must be a list")
    norm = []
    for i, r in enumerate(rules):
        if not isinstance(r, dict):
            raise ValueError(f"rule #{i+1} is not a table")
        then = r.get("then") or {}
        if not then.get("tool"):
            raise ValueError(f"rule '{r.get('id', i+1)}' has no then.tool")
        norm.append({
            "id": str(r.get("id") or f"rule{i+1}"),
            "name": str(r.get("name") or r.get("id") or f"rule{i+1}"),
            "enabled": bool(r.get("enabled", True)),
            "origin": str(r.get("origin") or "user"),
            "when": dict(r.get("when") or {}),
            "then": {"tool": str(then.get("tool")),
                     "args": dict(then.get("args") or {})},
        })
    return {
        "name": str(data.get("name") or ""),
        "version": str(data.get("version") or "0.0.0"),
        "description": str(data.get("description") or ""),
        "rules": norm,
    }


_TOML_ESC = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t",
             "\n": "\\n", "\f": "\\f", "\r": "\\r"}
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_str(s: str) -> str:
    """A TOML basic string. Control characters (U+0000-U+001F, U+007F) are
    illegal raw inside one, so escape them -- learned args come from the model
    and can contain e.g. newline-separated curl headers."""
    out = []
    for ch in str(s):
        if ch in _TOML_ESC:
            out.append(_TOML_ESC[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_key(k) -> str:
    k = str(k)
    return k if _BARE_KEY.match(k) else _toml_str(k)


def _toml_value(v) -> str:
    if v is None:
        return '""'               # TOML has no null
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(val)}"
                                for k, val in v.items()) + " }"
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return _toml_str(v)


def dump_pack_toml(pack: dict) -> str:
    """Serialize a normalized pack dict back to our TOML subset."""
    lines = []
    if pack.get("name"):
        lines.append(f"name = {_toml_str(pack['name'])}")
    lines.append(f"version = {_toml_str(pack.get('version', '0.0.0'))}")
    if pack.get("description"):
        lines.append(f"description = {_toml_str(pack['description'])}")
    lines.append("")
    for r in pack.get("rules", []):
        lines.append("[[rule]]")
        lines.append(f"id = {_toml_str(r['id'])}")
        lines.append(f"name = {_toml_str(r.get('name', r['id']))}")
        lines.append(f"enabled = {'true' if r.get('enabled', True) else 'false'}")
        lines.append(f"origin = {_toml_str(r.get('origin', 'user'))}")
        lines.append(f"when = {_toml_value(r.get('when', {}))}")
        lines.append(f"then = {_toml_value(r.get('then', {}))}")
        lines.append("")
    text = "\n".join(lines).rstrip() + "\n"
    # never hand back text we can't read ourselves (a bad write would
    # brick the whole pack in the UI and the engine)
    parse_pack(text, "toml")
    return text


def dump_pack_json(pack: dict) -> str:
    return json.dumps(pack, indent=2) + "\n"


# --------------------------------------------------------------------------- #
#  Pack storage (seed / list / read / write / create / delete)
# --------------------------------------------------------------------------- #
def packs_dir(cfg: dict) -> str:
    base = os.path.dirname(os.path.abspath(cfg.get("db_path", "data/artexnx.db"))) or "."
    override = os.environ.get("ARTEXNX_PLAYBOOKS_DIR")
    return override or os.path.join(base, PACKS_DIRNAME)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def ensure_seeded(cfg: dict) -> None:
    """Copy any default pack not already present into the user packs dir and
    record its shipped version+checksum. Never overwrites an existing pack."""
    d = packs_dir(cfg)
    os.makedirs(d, exist_ok=True)
    manifest_path = os.path.join(d, MANIFEST_NAME)
    try:
        with open(manifest_path) as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        manifest = {}
    if not os.path.isdir(DEFAULT_PACKS_DIR):
        return
    changed = False
    for fn in sorted(os.listdir(DEFAULT_PACKS_DIR)):
        if not (fn.endswith(".toml") or fn.endswith(".json")):
            continue
        dst = os.path.join(d, fn)
        with open(os.path.join(DEFAULT_PACKS_DIR, fn)) as f:
            shipped = f.read()
        if not os.path.exists(dst):
            with open(dst, "w") as f:
                f.write(shipped)
            try:
                meta = parse_pack(shipped, "json" if fn.endswith(".json") else "toml")
                ver = meta.get("version", "0.0.0")
            except ValueError:
                ver = "0.0.0"
            manifest[fn] = {"version": ver, "sha256": _sha(shipped)}
            changed = True
    if changed:
        tmp = manifest_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(manifest, f, indent=2)
        os.replace(tmp, manifest_path)


def _pack_path(cfg: dict, name: str) -> str | None:
    d = packs_dir(cfg)
    for ext in (".toml", ".json"):
        p = os.path.join(d, name + ext)
        if os.path.exists(p):
            return p
    return None


def pack_format(path: str) -> str:
    return "json" if path.endswith(".json") else "toml"


def list_pack_names(cfg: dict) -> list[str]:
    ensure_seeded(cfg)
    d = packs_dir(cfg)
    names = set()
    for fn in os.listdir(d):
        if fn.startswith("."):
            continue
        if fn.endswith(".toml") or fn.endswith(".json"):
            names.add(os.path.splitext(fn)[0])
    return sorted(names)


def read_pack_text(cfg: dict, name: str) -> str:
    p = _pack_path(cfg, name)
    if not p:
        raise FileNotFoundError(name)
    with open(p) as f:
        return f.read()


def write_pack_text(cfg: dict, name: str, text: str) -> None:
    """Validate then write raw pack text (the WebUI editor saves through here)."""
    if not valid_pack_name(name):
        raise ValueError("invalid pack name")
    p = _pack_path(cfg, name)
    fmt = pack_format(p) if p else "toml"
    parse_pack(text, fmt)            # raises ValueError on bad content
    dest = p or os.path.join(packs_dir(cfg), name + ".toml")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, dest)


def create_pack(cfg: dict, name: str, clone_from: str | None = None,
                fmt: str = "toml") -> None:
    if not valid_pack_name(name):
        raise ValueError("invalid pack name")
    if _pack_path(cfg, name):
        raise ValueError(f"pack '{name}' already exists")
    if clone_from:
        pack = parse_pack(read_pack_text(cfg, clone_from),
                          pack_format(_pack_path(cfg, clone_from)))
        pack["name"] = name
    else:
        pack = {"name": name, "version": "1.0.0",
                "description": "New playbook pack.", "rules": []}
    text = dump_pack_json(pack) if fmt == "json" else dump_pack_toml(pack)
    dest = os.path.join(packs_dir(cfg), name + ("." + fmt))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w") as f:
        f.write(text)


def delete_pack(cfg: dict, name: str) -> None:
    p = _pack_path(cfg, name)
    if not p:
        raise ValueError(f"no such pack '{name}'")
    os.remove(p)


def import_pack(cfg: dict, filename: str, text: str) -> str:
    """Import an uploaded pack file. Returns the stored pack name; on a name
    clash a numeric suffix is added so nothing is overwritten."""
    base = os.path.splitext(os.path.basename(filename))[0]
    ext = ".json" if filename.endswith(".json") else ".toml"
    base = re.sub(r"[^A-Za-z0-9_-]", "-", base) or "imported"
    parse_pack(text, "json" if ext == ".json" else "toml")   # validate
    name, n = base, 1
    while _pack_path(cfg, name):
        n += 1
        name = f"{base}-{n}"
    dest = os.path.join(packs_dir(cfg), name + ext)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w") as f:
        f.write(text)
    return name


def pack_summaries(cfg: dict) -> list[dict]:
    """Rich view for the WebUI: one entry per pack with parsed metadata/rules or
    a parse error."""
    out = []
    for name in list_pack_names(cfg):
        p = _pack_path(cfg, name)
        fmt = pack_format(p)
        entry = {"name": name, "format": fmt, "error": "", "meta": {}, "rules": []}
        try:
            parsed = parse_pack(read_pack_text(cfg, name), fmt)
            entry["meta"] = {"version": parsed["version"],
                             "description": parsed["description"]}
            entry["rules"] = parsed["rules"]
        except (ValueError, FileNotFoundError) as e:
            entry["error"] = str(e)
        out.append(entry)
    return out


# --------------------------------------------------------------------------- #
#  Rule loading (merged, filtered)
# --------------------------------------------------------------------------- #
def load_rules(cfg: dict, enabled_packs: list | None = None) -> list[Rule]:
    """All enabled rules from the enabled packs, in pack-then-file order.
    enabled_packs: None or [] means every pack; otherwise only those names."""
    ensure_seeded(cfg)
    rules: list[Rule] = []
    allow = set(enabled_packs or [])
    for name in list_pack_names(cfg):
        if allow and name not in allow:
            continue
        p = _pack_path(cfg, name)
        try:
            parsed = parse_pack(read_pack_text(cfg, name), pack_format(p))
        except (ValueError, FileNotFoundError):
            continue
        for r in parsed["rules"]:
            if not r.get("enabled", True):
                continue
            rules.append(Rule(id=r["id"], name=r["name"], when=r["when"],
                              then=r["then"], enabled=True,
                              origin=r.get("origin", "user"), pack=name))
    return rules


def promote_candidate(cfg: dict, candidate: dict, pack: str = LEARNED_PACK) -> str:
    """Append a candidate (from graph.candidate_stats) as a rule in a pack
    (default: the learned pack, created if absent). Returns the new rule id."""
    sig = candidate["signature"]
    tool = candidate["tool"]
    try:
        args = json.loads(candidate.get("args_sig") or "{}")
    except (TypeError, ValueError):
        args = {}
    ok, why = promotable(sig, args)
    if not ok:
        raise ValueError(f"cannot promote {tool} on {sig}: {why}")
    when = _when_from_signature(sig)
    rid = _slug(f"learned-{sig}-{tool}")
    p = _pack_path(cfg, pack)
    if p:
        parsed = parse_pack(read_pack_text(cfg, pack), pack_format(p))
    else:
        parsed = {"name": pack, "version": "1.0.0",
                  "description": "Rules distilled from real runs (promoted "
                                 "candidates). Editable like any pack.",
                  "rules": []}
    # replace an existing rule with the same id, else append
    parsed["rules"] = [r for r in parsed["rules"] if r["id"] != rid]
    parsed["rules"].append({
        "id": rid,
        "name": f"{tool} on {sig}",
        "enabled": True,
        "origin": "learned",
        "when": when,
        "then": {"tool": tool, "args": args},
    })
    fmt = pack_format(p) if p else "toml"
    text = dump_pack_json(parsed) if fmt == "json" else dump_pack_toml(parsed)
    dest = p or os.path.join(packs_dir(cfg), pack + ".toml")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, dest)
    return rid


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower() or "rule"


def _when_from_signature(sig: str) -> dict:
    """Decode a signature back into the minimal `when` predicate set."""
    kind, _, tag = sig.partition("|")
    when: dict = {"asset_kind": kind}
    if kind == "service" and tag and tag != "any":
        if tag.startswith("port"):
            when["port"] = tag[4:]
        else:
            when["service"] = tag
    elif kind == "endpoint" and tag == "params":
        when["has_param"] = True
    return when
