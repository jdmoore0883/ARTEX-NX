# Bug-bounty scope import

ARTEX-NX can turn a bug-bounty program's scope into a **target**
(engagement) with its **scope rules**. Each platform is handled by a separate
**importer** module, and you can add your own. There are two front ends over
the same code (`bounty_importers/service.py`):

- the **Bounty** tab in the WebUI (and `/api/v1/bounty/...`, see API.md);
- the CLI, `scripts/import-bounty.py`, with one sub-command per importer.

## WebUI: the Bounty tab

1. **Bounty** lists every importer: built-in and custom, with whether its
   credentials are set. Open one.
2. **Settings** is a form generated from the importer's own options
   (`add_arguments()`). Save credentials and defaults there. Tokens and
   cookies go to `bounty_importers.json` next to the database (mode 600,
   or `$ARTEXNX_BOUNTY_CONFIG`). They are never shown again: leave a secret
   blank to keep it, or tick *clear saved* to remove it. If nothing is saved,
   the importer's environment variable (e.g. `H1_API_TOKEN`) is used, as on
   the CLI. Untick **enabled** to hide an importer from use.
3. **Fetch programs** runs as a background job, because platform APIs are
   rate-limited. Upload fields (the `file` importer) are used for this run
   only and are not saved.
4. Tick programs, then click **Export selected**. This writes the same
   `<importer>-<handle>.target.json` / `.scope.txt` files as the CLI into
   `bounty-export/<importer>/` in the repo root (or `$ARTEXNX_BOUNTY_EXPORT`).
5. Click **Review scope**, then either **create target** (a new target with
   the program's name and rules) or **add to target** (merge the rules into an
   existing target, skipping duplicates).

The **Exports** list also shows files the CLI wrote to the same folder. Jobs
are kept in memory and cleared on restart, but the export files stay.

## CLI

```
python3 scripts/import-bounty.py --list-importers
python3 scripts/import-bounty.py <importer> [options]
python3 scripts/import-bounty.py <importer> -h        # importer-specific help
```

Stdlib only. Nothing here talks to the ARTEX-NX database: you review the
output files, then import them in the WebUI.

## Built-in importers

| Importer (aliases) | Source | Credentials | Private programs | Notes |
|---|---|---|---|---|
| `hackerone` (`h1`) | Official Hacker API | `H1_API_USERNAME` + `H1_API_TOKEN` (or `--user/--token`) | yes | ~50 req/min limit on scope calls; throttled automatically |
| `intigriti` | Official Researcher API | `INTIGRITI_TOKEN` (or `--token`) | yes | tier "Out Of Scope" → exclude |
| `yeswehack` (`ywh`) | `api.yeswehack.com` (the API behind their web app) | optional `YWH_TOKEN` | with token | public programs work anonymously; out-of-scope is often prose |
| `bugcrowd` (`bc`) | researcher-facing program pages | optional `BUGCROWD_COOKIE` | with cookie | **experimental**: undocumented endpoints that change; `--program CODE` skips the listing |
| `bounty-targets-data` (`btd`) | community dataset [arkadiyt/bounty-targets-data](https://github.com/arkadiyt/bounty-targets-data) | none | **no** | HackerOne, Bugcrowd, Intigriti, YesWeHack (`hackenproof`/`federacy` still accepted for old offline copies — the dataset no longer publishes them); `--platform`, `--source` (offline copy), `--bounty-only` |
| `file` (`csv`, `burp`) | local files | none | n/a | CSV, Burp Suite scope config JSON, or plain-text list; `--name` merges files into one target |

Check each platform's terms before automating, especially for the
unofficial importers and any session cookie or token you copy from a
browser.

### Examples

```bash
# HackerOne: list your programs, then export two of them
export H1_API_USERNAME='…' H1_API_TOKEN='…'
python3 scripts/import-bounty.py hackerone --list
python3 scripts/import-bounty.py hackerone --handle acme --handle acme-labs

# Intigriti: every open program you can see
export INTIGRITI_TOKEN='…'
python3 scripts/import-bounty.py intigriti --only-open

# Public programs from the community dataset (no account needed)
python3 scripts/import-bounty.py btd --platform bugcrowd --list
python3 scripts/import-bounty.py btd --platform bugcrowd --handle acme

# A client handed you a CSV and a Burp config: make one target from both
python3 scripts/import-bounty.py file scope.csv burp-project.json --name "Acme Corp"
```

The old `scripts/import-hackerone.py` still works. It is a wrapper for
`import-bounty.py hackerone` and keeps `./hackerone-export` as its default
output folder.

## Common options (every importer)

| Option | Meaning |
|---|---|
| `--out DIR` | output folder (default `./bounty-export/<importer>`, git-ignored) |
| `--handle H` | only this program. Matches handle, name, or alias; repeatable |
| `--only-open` | only programs accepting submissions (unknown status is dropped) |
| `--list` | print programs and exit; nothing written |
| `--guess-untyped` | also import in-scope items typed "other"/unknown when they parse as host/URL/IP |
| `--bare-hosts` | don't pin exact hosts (see below) |
| `--importers-dir DIR` | extra custom-importer folder. Goes **before** the importer name |

## Output

For each program, the importer writes the following to the output folder:

- `<importer>-<handle>.target.json`: import with **WebUI → Targets → Import**.
  This creates a new target named after the program, with its scope rules.
- `<importer>-<handle>.scope.txt`: for an existing target, use **Scope →
  Import a list**. Comments at the bottom list everything that was *not*
  imported and why.
- `INDEX.md`: a summary of the run.

These files contain real program names and domains. They are engagement data
(RULE 0), so keep them out of the repo. `bounty-export/` and
`hackerone-export/` are git-ignored.

## How scope is mapped (safety rules)

All importers share one normaliser (`bounty_importers/base.py: normalise()`).
It never widens scope silently:

- **Network types** (URL, wildcard, domain, IP, CIDR, API, website,
  web-application, …) become rules: `include` when in scope, `exclude` when
  out of scope or not eligible for submission.
- **Non-network types** (mobile apps, source code, hardware, executables,
  smart contracts, …) are skipped and listed in the scope file.
- **Untyped / "other"** in-scope items are skipped unless you pass
  `--guess-untyped`. Out-of-scope ones are always kept as excludes when they
  parse, because excluding more is always safe.
- **Exact hosts are pinned.** In ARTEX-NX a bare host rule `app.acme.test`
  also matches every subdomain. So an in-scope exact host is written as
  `https://app.acme.test`, which matches only that host (any port or
  scheme). Wildcards stay `*.acme.test`. Excludes stay bare, so they cover
  more. Use `--bare-hosts` to turn pinning off.
- Comma-separated identifiers are split. `https://*.acme.test` becomes
  `*.acme.test`, and a trailing `/*` is dropped. Patterns the scope gate
  can't express are listed for you to handle by hand: mid-label wildcards
  (`acme-*.acme.test`), wildcard host + path, IP ranges (`a.b.c.d-e`), and
  free text.

**Always review the `.scope.txt` before importing.** The platform's
wording is authoritative, not the importer.

## Writing a custom importer

A custom importer is one Python file containing a subclass of
`bounty_importers.base.Importer`. No registration step is needed: it is
discovered and shows up as a new sub-command.

### 1. Where to put it

The CLI loads every `*.py` that does **not** start with `_` from:

1. `scripts/bounty_importers/custom/`. This folder is git-ignored except
   for its README and `_example.py`, so private importers with internal
   endpoints don't end up in the public repo.
2. Each folder in `$ARTEXNX_BOUNTY_IMPORTERS` (`:`-separated).
3. Each `--importers-dir DIR` given before the importer name.

If a custom importer reuses a built-in name or alias, it is skipped with a
warning. A file that fails to import is also reported and skipped; the rest
of the CLI and the WebUI keep working. Importers are ordinary Python running
as your user, and inside the WebUI process when used from the Bounty tab, so
only load files you trust. There is deliberately no way to upload importer
code through the WebUI.

### 2. Start from the template

```bash
cp scripts/bounty_importers/custom/_example.py scripts/bounty_importers/custom/acmebounty.py
```

### 3. Fill in the class

```python
import os
from bounty_importers.base import Http, Importer, ImporterError, Program, ScopeItem

class AcmeBounty(Importer):
    name = "acmebounty"          # sub-command: lowercase letters, digits, '-'
    aliases = ("acme",)          # optional
    title = "Acme Bounty"        # used in output files
    description = "Acme Bounty platform API"
    official = True              # False → shown as [unofficial]

    def add_arguments(self, p):  # importer-specific options
        p.add_argument("--token", default=os.environ.get("ACME_BOUNTY_TOKEN", ""))

    def setup(self, args):       # validate; build an HTTP client
        super().setup(args)      # stores args as self.args
        if not args.token:
            raise ImporterError("set ACME_BOUNTY_TOKEN or pass --token")
        self.http = Http({"Authorization": f"Bearer {args.token}"}, throttle=1.0,
                         hint="check ACME_BOUNTY_TOKEN")

    def list_programs(self):     # -> list[Program]
        data = self.http.get_json("https://api.acme.test/v1/programs")
        return [Program(handle=p["slug"], name=p["name"], platform=self.name,
                        open=p.get("status") == "open")
                for p in data["programs"]]

    def fetch_scope(self, program):   # -> list[ScopeItem]
        d = self.http.get_json(f"https://api.acme.test/v1/programs/{program.handle}/scope")
        return [ScopeItem(identifier=a["target"], asset_type=a["type"],
                          in_scope=a["in_scope"]) for a in d["assets"]]
```

### 4. Run it

```bash
python3 scripts/import-bounty.py --list-importers        # shows "acmebounty  custom"
python3 scripts/import-bounty.py acmebounty --list
python3 scripts/import-bounty.py acmebounty --handle some-program
```

### The contract

| Piece | What you provide |
|---|---|
| `name` | required; unique sub-command |
| `add_arguments(parser)` | optional; the common options already exist, so don't redefine `--out`, `--handle`, `--list`, … |
| `setup(args)` | optional; call `super().setup(args)`, then raise `ImporterError("what to check")` on bad config |
| `list_programs()` | required; return `Program`s. Set `open` to `True`/`False`/`None` (unknown) so `--only-open` works |
| `fetch_scope(program)` | return `ScopeItem`s. **Or** skip it: fill `Program.scope` in `list_programs()` (good for files or bulk dumps) and the default implementation returns it |
| `secret_args` | optional tuple of option dests the WebUI treats as secrets (password field, never echoed). Default: dests containing `token`, `cookie`, `passw`, `secret`, `api_key`, `credential` |
| `upload_args` | optional tuple of dests the WebUI fills from file uploads. Default: a positional `nargs="+"` with `metavar="FILE"` |

**The WebUI form** is built from `add_arguments()`, so you don't write any UI:
`store_true` becomes a checkbox, `choices` a select (or checkboxes with
`action="append"`), `append` / `nargs` a one-per-line textarea, and anything
else a text field. `type=` is applied and validated on save. `help=` becomes
the field's tooltip. A custom importer appears on the Bounty tab on the next
page load; if it fails to load, the error is shown there.

**`Program` fields:** `handle`, `name`, `platform`, `url`, `open`,
`state`, `scope`, `aliases` (extra names `--handle` matches), and `raw` (a
free dict carried from list to fetch). Put `raw["pre_skipped"] = [(type,
identifier, reason)]` in `raw` to have entries listed as "not imported".

**`ScopeItem` fields:**

- `identifier`: as the platform writes it.
- `asset_type`: the platform's own label, which you don't need to map. The
  shared classifier recognises common words. If your platform uses an odd
  label for web assets, map it to `"url"` yourself.
- `in_scope`: bool.
- `note`: optional text.

**Helpers in `base.py`:**

- `Http(headers, throttle=, hint=)` provides `.get_json(url)` and
  `.get_bytes(url)`. It retries on 429/5xx, honours `Retry-After`, and turns
  401/403 into `ImporterError` with your `hint`. It sends a generic
  User-Agent; never put your own name or e-mail in headers.
- `Importer.warn(msg)` prints a warning.
- `slug(s)` makes a filename-safe string.

**Errors:** raise `ImporterError` for expected failures, with a message that
says what to check. In `fetch_scope`, an exception skips that one program; it
is recorded in `INDEX.md` and the run continues.

**Rules:**

- Return data only. Don't write files or touch the ARTEX-NX DB; the
  framework does the output.
- Read secrets from environment variables by default.
- Keep placeholders (`acme.test`) in anything you commit (RULE 0).

### Contributing an importer as a built-in

1. Put the module in `scripts/bounty_importers/`.
2. Add its module name to `BUILTIN_MODULES` in `bounty_importers/__init__.py`.
3. Document it in the table above.
4. Bump `VERSION` and add a `CHANGELOG.md` entry.
