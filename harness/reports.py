"""
Reporting for ARTEX-NX.

Turns a finished (or in-progress) task into a shareable report, rendered from an
editable template. Templates live in harness/report_templates/*.md and use a tiny
Mustache-style syntax so operators can edit them without touching code:

  {{ var }}                  insert a value
  {{# section }} ... {{/ }}  repeat for each item in a list, or show once if truthy
  {{^ section }} ... {{/ }}  show once if the list is empty / value is falsy
  {{! comment }}             dropped

The renderer is intentionally small and dependency-free (no Jinja). Markdown is
the native output; HTML is produced with a minimal self-contained converter so a
report opens in a browser with no toolchain.

Report data model (what templates can reference) is built by build_context().
"""

from __future__ import annotations

import datetime as _dt
import html as _html
import logging
import os
import re
from typing import Any

# Same logger as harness/logkit.py (LOGGER_NAME); not imported so this module
# stays usable without the harness dir on sys.path.
log = logging.getLogger("artexnx")

TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_templates")

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


# --------------------------------------------------------------------------
# Tiny Mustache-ish renderer
# --------------------------------------------------------------------------
_SECTION_RE = re.compile(r"\{\{([#^])\s*([\w.]+)\s*\}\}(.*?)\{\{/\s*\2\s*\}\}", re.DOTALL)
_VAR_RE = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")
_COMMENT_RE = re.compile(r"\{\{!.*?\}\}", re.DOTALL)


def _lookup(ctx: dict, dotted: str) -> Any:
    cur: Any = ctx
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def render_template(text: str, ctx: dict) -> str:
    text = _COMMENT_RE.sub("", text)

    def _sections(s: str, context: dict) -> str:
        def repl(m: re.Match) -> str:
            kind, name, body = m.group(1), m.group(2), m.group(3)
            val = _lookup(context, name)
            if kind == "^":  # inverted
                empty = (not val) or (isinstance(val, (list, tuple)) and len(val) == 0)
                return _render(body, context) if empty else ""
            # normal section
            if isinstance(val, (list, tuple)):
                return "".join(_render(body, {**context, **item} if isinstance(item, dict)
                                        else {**context, ".": item}) for item in val)
            if val:
                inner = val if isinstance(val, dict) else {}
                return _render(body, {**context, **inner})
            return ""
        return _SECTION_RE.sub(repl, s)

    def _vars(s: str, context: dict) -> str:
        def repl(m: re.Match) -> str:
            v = _lookup(context, m.group(1))
            return "" if v is None else str(v)
        return _VAR_RE.sub(repl, s)

    def _render(s: str, context: dict) -> str:
        # sections first (they may contain vars), then vars
        prev = None
        while prev != s:
            prev = s
            s = _sections(s, context)
        return _vars(s, context)

    out = _render(text, ctx)
    # Collapse the blank-line noise that empty sections leave behind.
    out = re.sub(r"[ \t]+\n", "\n", out)          # trailing whitespace
    out = re.sub(r"\n{3,}", "\n\n", out)           # 3+ blank lines -> 1 blank line
    return out.strip("\n") + "\n"


# --------------------------------------------------------------------------
# Context building
# --------------------------------------------------------------------------
def build_context(g, task_id: str, extra: dict | None = None,
                  cfg: dict | None = None) -> dict:
    task = g.get_task(task_id)
    if not task:
        raise ValueError("no such task")
    company = next((c for c in g.list_companies() if c["id"] == task["company_id"]), {})
    scope = g.list_scope(task["company_id"])
    assets = g.list_assets(task["company_id"])
    facts = g.list_facts(task_id)
    every = sorted(g.list_findings(task_id),
                   key=lambda f: SEVERITY_ORDER.get(f["severity"], 9))
    # False positives never reach the findings list or the counts (0.45.6); they
    # are offered separately as `false_positives` for a template that wants them.
    findings = [f for f in every if f["status"] != "false_positive"]
    false_positives = [f for f in every if f["status"] == "false_positive"]

    sev_counts: dict[str, int] = {}
    for f in findings:
        sev_counts[f["severity"]] = sev_counts.get(f["severity"], 0) + 1

    def _traffic(fid):
        row = g.one("SELECT method,url,status_code,resp_body FROM traffic WHERE id="
                    "(SELECT traffic_id FROM findings WHERE id=?)", (fid,))
        return dict(row) if row else None

    def _finding_ctx(i, f):
        tr = _traffic(f["id"])
        return {
            "index": i,
            "id": f["id"][:8],
            "title": f["title"],
            "severity": f["severity"],
            "severity_upper": f["severity"].upper(),
            "status": f["status"],
            "poe": f["poe"],
            "description": f["description"] or "_No description recorded._",
            "evidence": f["evidence"] or "",
            "has_evidence": bool(f["evidence"]),
            "traffic": tr,
            "has_traffic": bool(tr),
        }

    findings_ctx = [_finding_ctx(i, f) for i, f in enumerate(findings, 1)]
    false_positives_ctx = [_finding_ctx(i, f) for i, f in enumerate(false_positives, 1)]

    # client branding + contacts + operator org branding
    try:
        import branding as _branding
        import uisettings as _uisettings
    except ImportError:
        _branding = _uisettings = None

    client_logo = ""
    if _branding and company.get("logo_path"):
        client_logo = _branding.data_uri(company["logo_path"], company.get("logo_mime", ""))

    contacts_ctx = []
    for ct in (g.list_contacts(task["company_id"]) if hasattr(g, "list_contacts") else []):
        pm = ct.get("preferred_method")
        contacts_ctx.append({
            "name": ct["name"], "role": ct.get("role", ""),
            "is_primary": bool(ct.get("is_primary")),
            "preferred_method": (f"{pm['kind']}: {pm['value']}" if pm else ""),
            "preferred_kind": (pm["kind"] if pm else ""),
            "preferred_value": (pm["value"] if pm else ""),
            "methods": [{"kind": m["kind"], "value": m["value"],
                         "preferred": bool(m["preferred"])} for m in ct.get("methods", [])],
        })
    primary_contact = next((c for c in contacts_ctx if c["is_primary"]),
                           contacts_ctx[0] if contacts_ctx else None)

    org_name = org_logo = ""
    if _uisettings and cfg is not None:
        s = _uisettings.load_settings(cfg)
        org_name = s.get("org_name", "")
        if _branding and s.get("org_logo_path"):
            org_logo = _branding.data_uri(s["org_logo_path"], s.get("org_logo_mime", ""))

    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    ctx = {
        "generated_at": now,
        "date": _dt.date.today().isoformat(),
        "company_name": company.get("name", "Unknown"),
        "client_name": company.get("client_name", "") or company.get("name", ""),
        "client_logo": client_logo,
        "has_client_logo": bool(client_logo),
        "contacts": contacts_ctx,
        "has_contacts": bool(contacts_ctx),
        "primary_contact": primary_contact,
        "org_name": org_name,
        "org_logo": org_logo,
        "has_org_logo": bool(org_logo),
        "task_title": task["title"],
        "task_goal": task["goal"],
        "task_status": task["status"],
        "scope_includes": [{"value": s["value"]} for s in scope if s["kind"] == "include"],
        "scope_excludes": [{"value": s["value"]} for s in scope if s["kind"] == "exclude"],
        "asset_count": len(assets),
        "assets": [{"kind": a["kind"], "value": a["value"]} for a in assets],
        "fact_count": len(facts),
        "facts": [{"summary": f["summary"], "detail": f["detail"]} for f in facts],
        "finding_count": len(findings),
        "findings": findings_ctx,
        "has_findings": bool(findings),
        "false_positives": false_positives_ctx,
        "false_positive_count": len(false_positives_ctx),
        "has_false_positives": bool(false_positives_ctx),
        "counts": sev_counts,
        "count_critical": sev_counts.get("critical", 0),
        "count_high": sev_counts.get("high", 0),
        "count_medium": sev_counts.get("medium", 0),
        "count_low": sev_counts.get("low", 0),
        "count_info": sev_counts.get("info", 0),
        "spent_turns": task["spent_turns"],
    }
    if extra:
        ctx.update(extra)
    return ctx


# --------------------------------------------------------------------------
# Templates
# --------------------------------------------------------------------------
def list_templates() -> list[str]:
    # Files starting with "_" or "." are docs/helpers, not selectable templates
    # (e.g. _variables.md, the variable reference).
    if not os.path.isdir(TEMPLATE_DIR):
        return []
    return sorted(f[:-3] for f in os.listdir(TEMPLATE_DIR)
                  if f.endswith(".md") and not f.startswith(("_", ".")))


def load_template(name: str) -> str:
    path = os.path.join(TEMPLATE_DIR, name + ".md")
    if not os.path.exists(path):
        raise FileNotFoundError(f"no report template {name!r} (have: {list_templates()})")
    with open(path) as f:
        return f.read()


# ---------- template editing (used by the WebUI editor) ----------
import re as _re  # noqa: E402

_NAME_RE = _re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", _re.IGNORECASE)


def valid_template_name(name: str) -> bool:
    # safe slug, not a reserved/hidden file, no path parts
    return bool(_NAME_RE.match(name or "")) and not name.startswith(("_", "."))


def template_path(name: str) -> str:
    return os.path.join(TEMPLATE_DIR, name + ".md")


def read_template(name: str) -> str:
    if not valid_template_name(name):
        raise ValueError("invalid template name")
    return load_template(name)


def save_template(name: str, content: str) -> None:
    if not valid_template_name(name):
        raise ValueError("invalid template name (use letters, digits, - and _)")
    os.makedirs(TEMPLATE_DIR, exist_ok=True)
    with open(template_path(name), "w") as f:
        f.write(content)


def create_template(name: str, content: str = "", clone_from: str | None = None) -> None:
    if not valid_template_name(name):
        raise ValueError("invalid template name (use letters, digits, - and _)")
    if os.path.exists(template_path(name)):
        raise ValueError(f"template '{name}' already exists")
    if clone_from:
        content = read_template(clone_from)
    save_template(name, content or f"# {name}\n\n{{{{ task_title }}}}\n")


def delete_template(name: str) -> None:
    if not valid_template_name(name) or not os.path.exists(template_path(name)):
        raise ValueError("no such template")
    os.remove(template_path(name))


def variables_reference() -> str:
    """Raw text of the variable reference (_variables.md), for the editor."""
    p = os.path.join(TEMPLATE_DIR, "_variables.md")
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return "(variable reference not found)"


def render_report(g, task_id: str, template: str = "technical",
                  extra: dict | None = None, cfg: dict | None = None) -> str:
    ctx = build_context(g, task_id, extra, cfg=cfg)
    return render_template(load_template(template), ctx)


# --------------------------------------------------------------------------
# Minimal, self-contained Markdown -> HTML (headings, lists, code, bold, tables)
# --------------------------------------------------------------------------
_HTML_HEAD = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>
 body{{font:15px/1.6 system-ui,Segoe UI,Roboto,sans-serif;max-width:900px;margin:40px auto;
  padding:0 20px;color:#1a1a1a}}
 h1,h2,h3{{line-height:1.25}} h1{{border-bottom:3px solid #6b34db;padding-bottom:.2em}}
 h2{{border-bottom:1px solid #ddd;padding-bottom:.2em;margin-top:1.6em}}
 code,pre{{background:#f4f2fb;border-radius:4px}} code{{padding:1px 5px}}
 pre{{padding:12px;overflow:auto;border:1px solid #e3def5}}
 table{{border-collapse:collapse;width:100%}} td,th{{border:1px solid #ddd;padding:6px 10px;text-align:left}}
 th{{background:#f4f2fb}} blockquote{{border-left:3px solid #6b34db;margin:0;padding:.2em 1em;color:#555}}
 .sev-critical,.sev-high{{color:#c0392b;font-weight:700}} .sev-medium{{color:#d35400;font-weight:700}}
 .sev-low,.sev-info{{color:#777}}
</style></head><body>
"""


def markdown_to_html(md: str, title: str = "ARTEX-NX Report") -> str:
    lines = md.split("\n")
    out: list[str] = []
    in_code = False
    in_table = False

    def inline(s: str) -> str:
        s = _html.escape(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
        s = re.sub(r"\b(critical|high|medium|low|info)\b",
                   lambda m: f'<span class="sev-{m.group(1).lower()}">{m.group(1)}</span>', s)
        return s

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            if not in_code:
                out.append("<pre><code>"); in_code = True
            else:
                out.append("</code></pre>"); in_code = False
            i += 1; continue
        if in_code:
            out.append(_html.escape(line)); i += 1; continue

        # tables (| a | b |)
        if line.strip().startswith("|") and "|" in line.strip()[1:]:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            is_sep = all(set(c) <= set("-: ") for c in cells)
            if not in_table:
                out.append("<table>"); in_table = True
                out.append("<tr>" + "".join(f"<th>{inline(c)}</th>" for c in cells) + "</tr>")
            elif is_sep:
                pass
            else:
                out.append("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in cells) + "</tr>")
            i += 1
            if i >= len(lines) or not lines[i].strip().startswith("|"):
                out.append("</table>"); in_table = False
            continue

        m = re.match(r"(#{1,6})\s+(.*)", line)
        if m:
            lvl = len(m.group(1)); out.append(f"<h{lvl}>{inline(m.group(2))}</h{lvl}>"); i += 1; continue
        if line.strip().startswith(("- ", "* ")):
            out.append("<ul>")
            while i < len(lines) and lines[i].strip().startswith(("- ", "* ")):
                out.append(f"<li>{inline(lines[i].strip()[2:])}</li>"); i += 1
            out.append("</ul>"); continue
        if line.strip().startswith(">"):
            out.append(f"<blockquote>{inline(line.strip()[1:].strip())}</blockquote>"); i += 1; continue
        if not line.strip():
            out.append(""); i += 1; continue
        out.append(f"<p>{inline(line)}</p>"); i += 1

    return _HTML_HEAD.format(title=_html.escape(title)) + "\n".join(out) + "\n</body></html>"


class PdfError(RuntimeError):
    pass


def html_to_pdf(html: str) -> bytes:
    """Render HTML to PDF bytes using whatever engine is available:
    weasyprint (pip), then wkhtmltopdf, then a headless Chromium/Chrome.
    Raises PdfError with guidance if none is present."""
    import shutil
    import subprocess
    import tempfile

    # 1) weasyprint (pure-ish python)
    try:
        from weasyprint import HTML as _WHTML  # type: ignore
        return _WHTML(string=html).write_pdf()
    except ImportError:
        log.debug("pdf: weasyprint not installed, trying the next engine")
    except Exception as e:  # noqa: BLE001
        log.warning("pdf: weasyprint failed — engine=weasyprint error=%s "
                    "hint='trying the next engine; reinstall weasyprint if you rely on it'", e)

    # 2) wkhtmltopdf (reads stdin '-', writes stdout '-')
    wk = shutil.which("wkhtmltopdf")
    if wk:
        try:
            p = subprocess.run([wk, "--quiet", "--enable-local-file-access", "-", "-"],
                               input=html.encode(), capture_output=True, timeout=120,
                               check=False)
            if p.returncode == 0 and p.stdout:
                return p.stdout
            log.warning("pdf: wkhtmltopdf produced no PDF — engine=wkhtmltopdf rc=%s "
                        "stderr=%r hint='trying the next engine'",
                        p.returncode, (p.stderr or b"")[-300:])
        except Exception as e:  # noqa: BLE001
            log.warning("pdf: wkhtmltopdf failed — engine=wkhtmltopdf error=%s "
                        "hint='timeout or broken install; trying the next engine'", e)

    # 3) headless Chromium / Chrome
    for bin_ in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        exe = shutil.which(bin_)
        if not exe:
            continue
        try:
            with tempfile.TemporaryDirectory() as d:
                src = os.path.join(d, "r.html")
                out = os.path.join(d, "r.pdf")
                with open(src, "w") as f:
                    f.write(html)
                subprocess.run([exe, "--headless", "--no-sandbox", "--disable-gpu",
                                f"--print-to-pdf={out}", "--no-pdf-header-footer",
                                "file://" + src], capture_output=True, timeout=120,
                               check=False)
                if os.path.exists(out):
                    with open(out, "rb") as f:
                        return f.read()
            log.warning("pdf: %s wrote no PDF — engine=%s hint='trying the next engine'",
                        bin_, bin_)
        except Exception as e:  # noqa: BLE001
            log.warning("pdf: %s failed — engine=%s error=%s hint='trying the next engine'",
                        bin_, bin_, e)

    raise PdfError("no PDF engine available. Install one of: wkhtmltopdf "
                   "(apt install wkhtmltopdf), weasyprint (pip install weasyprint), "
                   "or chromium.")


def render_pdf(g, task_id: str, template: str = "technical",
               cfg: dict | None = None) -> bytes:
    task = g.get_task(task_id)
    md = render_report(g, task_id, template, cfg=cfg)
    html = markdown_to_html(md, title=f"{task['title']} — {template}")
    return html_to_pdf(html)


def write_report(g, task_id: str, template: str = "technical",
                 out_dir: str = "reports", as_html: bool = False,
                 cfg: dict | None = None) -> str:
    os.makedirs(out_dir, exist_ok=True)
    md = render_report(g, task_id, template, cfg=cfg)
    task = g.get_task(task_id)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", (task["title"] or "task").lower()).strip("-")
    base = f"{slug}-{template}-{stamp}"
    if as_html:
        path = os.path.join(out_dir, base + ".html")
        with open(path, "w") as f:
            f.write(markdown_to_html(md, title=f"{task['title']} — {template}"))
    else:
        path = os.path.join(out_dir, base + ".md")
        with open(path, "w") as f:
            f.write(md)
    return path
