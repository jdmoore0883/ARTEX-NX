# tool-agent/ — tools-host notes

Loaded when working in `tool-agent/`. Core rules are in the root `CLAUDE.md`.

## Files

```
agent_server.py   stdlib HTTP server that RUNS tools on the tools host. Token auth +
                  on-box allowlist. Reads VERSION directly (stdlib-only); shown in /health.
install.sh        DEPRECATED forwarder -> ../install.sh --agent (kept so old cmd works).
install-tools.sh  installs the toolchain from tool-packages.conf (+ go install);
                  adds the Kali repo ONLY when needed (`kali_needed`, also
                  `--check-kali`), PINNED to the listed tools only (never list
                  kali-defaults/kali-* meta packages); --kali-repo / --no-kali-repo
                  override, --remove-kali-repo.
                  Missing packages are skipped + listed; also fetches the pinned
                  default ffuf wordlist when seclists is absent.
tool-packages.conf  where each package comes from: apt | kali | kali-fallback | kali-host.
```

A tool whose package is Kali-only: add a `kali` line to tool-packages.conf (the
apt pin is regenerated from it). install.sh `--agent` copies this file next to
install-tools.sh.

Security (invariants 2 + 5): every request needs the bearer token; the binary
allowlist is enforced here independently of the harness ScopeGate; the `bash` tool
is OFF unless `ARTEXNX_ALLOW_BASH=1` and is allowlist+denylist gated even then.

## Running commands (0.48.0)

Every command goes through `_exec()`: its own session/process group, stdin
`/dev/null`, stdout/stderr read as they come and capped (400 KB / 50 KB; the
rest is counted). On timeout the whole group gets SIGTERM, then SIGKILL after 5 s,
and the partial output is returned with `timed_out: true`; after a normal exit,
leftover children in the group are killed too. Never call `subprocess.run` for a
tool again.

## Packet capture + tar result bundle (0.48.0)

- `/run` body may carry `capture: {enabled, cap_mb, compress?}`. `RunCtx` decides:
  `disabled` / `unavailable` (`capture_status()`, probed once: pasta + unshare
  present and `pasta ... -- true` works) / capture. The capture dir (mode 700,
  `mkdtemp`) is created lazily on the first command that really runs.
- `_Capture.wrap()` runs argv as `pasta --config-net -q -f -l <log> -p <fifo>
  --dns-forward 169.254.1.1 PASTA_NET_OPTS -- unshare -m sh -c 'mount --bind
  resolv.conf ...; exec "$@"'`. `PASTA_NET_OPTS` = `--no-map-gw` (else the
  gateway address is mapped to THIS host's loopback, so scanning an in-scope
  router would hit the tools host) and `-t/-u/-T/-U none` (forwarding would
  bypass the capture). `SSLKEYLOGFILE` is set; `editcap --inject-secrets` makes
  `capture-keys.pcapng`. `_strip_pasta_noise` drops pasta's startup lines from stderr.
- `_PcapCapper` reads the FIFO: whole packets up to the cap (clamped to
  `ARTEXNX_PCAP_MAX_MB`, default 200), true totals always; a bad record length
  = corrupt stream, drained and counted. If pasta never opens the FIFO,
  `finish()` opens it O_NONBLOCK to unblock the reader.
- api-probe is in-process urllib, so when capturing it runs as a child:
  `agent_server.py --internal-api-probe <target>` (handled in `main()` before
  the token check) inside pasta. tls-cert: only `s_client` is captured.
- Inside the namespace the tool sees uid 0 (user namespace): nmap defaults to
  SYN scans. pasta re-originates connections from the host, so the pcap is the
  tool's side (not wire packets: TTL/seq/spoofing differ) and a `-sT` scan
  reports closed ports as filtered.
- Reply: `Accept: application/x-tar` → tar bundle (`build_bundle`):
  `result.json` FIRST, then `capture.pcap`, `tls-keys.log`,
  `capture-keys.pcapng`. Otherwise plain JSON (old harness; no capture). The
  harness reads it with `tools.read_bundle` (allowlisted names, size limits).
  When the agent later fetches its jobs (NAT), it POSTs the same bundle.
- `/health` reports `capture: {available, reason, max_mb}` and `bundle: true`.
- Tests: tests/test_pcap_capture.py (live pasta test runs when pasta works).

## How to add a new tool

1. Add it to `harness/tools.py TOOL_CATALOGUE` (+ `TARGETED_TOOLS` if it hits a target).
2. Add an argv template in `agent_server.py build_argv()`.
3. Run it through `_run(argv, ctx)` (never `subprocess.run`) so it is captured
   and its process group is cleaned up.
3b. Mention it in `harness/prompts/worker.md` so the model knows it exists.
4. If it's HTTP and you want evidence, return a `traffic` dict like the `curl` branch.
5. If it accepts `flags` and has options that ADD targets (a second `-u`, a
   `-l`/`-list` file, `-iL`, a command-input option), list them in
   `FLAG_TARGET_OPTS` in BOTH `harness/scope.py` and `agent_server.py`
   (tests/test_flags_scope.py asserts the two tables match).
6. If it has an exclude flag, add it to `TOOL_EXCLUDE_TYPES` in `harness/scope.py`
   AND map `args['exclude']` in `build_argv` (nmap `--exclude`, nuclei `-exclude-hosts`).
7. Add its package to `tool-packages.conf` (`apt`, or `kali` if only Kali packages it)
   and to the `installed tool check` list in install-tools.sh.
