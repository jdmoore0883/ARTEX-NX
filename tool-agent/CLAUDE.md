# tool-agent/ — tools-host notes

Loaded when working in `tool-agent/`. Core rules are in the root `CLAUDE.md`.

## Files

```
agent_server.py   stdlib HTTP server that RUNS tools on the tools host. Token auth +
                  on-box allowlist. Reads VERSION directly (stdlib-only); shown in /health.
install.sh        DEPRECATED forwarder -> ../install.sh --agent (kept so old cmd works).
install-tools.sh  installs nmap/httpx/nuclei/ffuf/sqlmap/...
```

Security (invariants 2 + 5): every request needs the bearer token; the binary
allowlist is enforced here independently of the harness ScopeGate; the `bash` tool
is OFF unless `ARTEXNX_ALLOW_BASH=1` and is allowlist+denylist gated even then.

## How to add a new tool

1. Add it to `harness/tools.py TOOL_CATALOGUE` (+ `TARGETED_TOOLS` if it hits a target).
2. Add an argv template in `agent_server.py build_argv()`.
3. Mention it in `harness/prompts/worker.md` so the model knows it exists.
4. If it's HTTP and you want evidence, return a `traffic` dict like the `curl` branch.
5. If it accepts `flags` and has options that ADD targets (a second `-u`, a
   `-l`/`-list` file, `-iL`, a command-input option), list them in
   `FLAG_TARGET_OPTS` in BOTH `harness/scope.py` and `agent_server.py`
   (tests/test_flags_scope.py asserts the two tables match).
6. If it has an exclude flag, add it to `TOOL_EXCLUDE_TYPES` in `harness/scope.py`
   AND map `args['exclude']` in `build_argv` (nmap `--exclude`, nuclei `-exclude-hosts`).
