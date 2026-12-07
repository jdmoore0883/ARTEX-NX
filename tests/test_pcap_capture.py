"""Regression tests: per-command packet capture and the tar result bundle
(0.48.0), plus the tool-agent process fix (timeouts keep partial output, the
whole process group is killed, leftovers after a normal exit are killed).

Most tests need no pasta: the pcap capper reads synthetic streams, the bundle
is built and read in-process, and the agent is a small fake HTTP server. One
live test runs a real capture when pasta is installed and usable.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from typing import ClassVar

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-pcap-")
for _k, _v in {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
}.items():
    os.environ.setdefault(_k, _v)
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

_spec = importlib.util.spec_from_file_location(
    "agent_server_pcap", os.path.join(ROOT, "tool-agent", "agent_server.py"))
agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent)

import storage  # noqa: E402
import tools  # noqa: E402
import uisettings  # noqa: E402
from graph import Graph  # noqa: E402
from orchestrator import Engine, EngineConfig  # noqa: E402
from tools import ToolAgentClient, ToolResult  # noqa: E402


def _pcap(n_packets: int, size: int = 100, endian: str = "<") -> bytes:
    out = struct.pack(endian + "IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 262144, 1)
    for i in range(n_packets):
        out += struct.pack(endian + "IIII", 1000 + i, 0, size, size) + bytes([i % 256]) * size
    return out


def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _capper(data: bytes, cap: int) -> agent._PcapCapper:
    d = tempfile.mkdtemp(dir=_TMP)
    src, dst = os.path.join(d, "in"), os.path.join(d, "out.pcap")
    with open(src, "wb") as f:
        f.write(data)
    c = agent._PcapCapper(src, dst, cap)
    c.start()
    c.join(10)
    c.out_bytes = _read(dst)
    return c


class PcapCapper(unittest.TestCase):
    def test_keeps_whole_packets_up_to_cap_and_counts_all(self):
        data = _pcap(10, 100)                       # 24 + 10 * 116 bytes
        c = _capper(data, 24 + 3 * 116 + 50)
        self.assertEqual((c.packets_total, c.bytes_total), (10, len(data)))
        self.assertEqual((c.packets_kept, c.bytes_kept), (3, 24 + 3 * 116))
        self.assertTrue(c.truncated)
        self.assertEqual(c.out_bytes, data[:24 + 3 * 116])   # still a valid pcap

    def test_under_cap_not_truncated(self):
        data = _pcap(4)
        c = _capper(data, 1 << 20)
        self.assertFalse(c.truncated)
        self.assertEqual(c.out_bytes, data)

    def test_big_endian(self):
        data = _pcap(5, 60, endian=">")
        c = _capper(data, 1 << 20)
        self.assertEqual(c.packets_total, 5)
        self.assertEqual(c.out_bytes, data)

    def test_corrupt_record_drains_without_writing(self):
        data = _pcap(2) + struct.pack("<IIII", 0, 0, 10_000_000, 10_000_000) + b"x" * 5000
        c = _capper(data, 1 << 20)
        self.assertTrue(c.corrupt)
        self.assertEqual(c.packets_kept, 2)
        self.assertEqual(c.bytes_total, len(data))

    def test_cap_clamped_to_agent_max(self):
        self.assertEqual(agent._cap_bytes({"cap_mb": 10}), 10 << 20)
        self.assertEqual(agent._cap_bytes({"cap_mb": 10_000}), agent.PCAP_MAX_MB << 20)
        self.assertEqual(agent._cap_bytes({"cap_mb": 0}), 1 << 20)
        self.assertEqual(agent._cap_bytes({"cap_mb": "junk"}), 50 << 20)


class RunCtxStates(unittest.TestCase):
    def setUp(self):
        self.saved = dict(agent._PCAP_PROBE)

    def tearDown(self):
        agent._PCAP_PROBE.clear()
        agent._PCAP_PROBE.update(self.saved)

    def test_disabled_and_absent(self):
        self.assertEqual(agent.RunCtx({"enabled": False}).info["status"], "disabled")
        self.assertIsNone(agent.RunCtx(None).info)

    def test_unavailable_runs_uncaptured(self):
        agent._PCAP_PROBE.clear()
        agent._PCAP_PROBE.update(available=False, reason="pasta not installed (package passt)")
        res, ctx = agent.execute("api-probe", {"target": ""}, {"enabled": True})
        self.assertEqual(res["capture"]["status"], "unavailable")
        self.assertIn("passt", res["capture"]["reason"])
        self.assertIsNone(ctx.cap)

    def test_stale_run_dirs_swept(self):
        old = tempfile.mkdtemp(prefix="artexnx-run-")
        new = tempfile.mkdtemp(prefix="artexnx-run-")
        t = time.time() - agent.TIMEOUT - 7200
        os.utime(old, (t, t))
        agent._sweep_stale_runs()
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))
        shutil.rmtree(new)

    def test_refusal_creates_no_capture_dir(self):
        agent._PCAP_PROBE.clear()
        agent._PCAP_PROBE.update(available=True, reason="")
        res, ctx = agent.execute("no-such-tool", {}, {"enabled": True})
        self.assertFalse(res["ok"])
        self.assertIsNone(ctx.cap)
        self.assertEqual(res["capture"]["status"], "failed")
        ctx.cleanup()


class ExecProcessGroup(unittest.TestCase):
    def _alive(self, marker: str) -> bool:
        out = subprocess.run(["ps", "-eo", "args"], check=False, capture_output=True, text=True).stdout
        return any(line.startswith("sleep " + marker) for line in out.splitlines())

    def test_timeout_keeps_partial_output_and_kills_group(self):
        t = time.time()
        r = agent._exec(["sh", "-c", "echo partial; sleep 421 & sleep 422"], 1)
        self.assertTrue(r["timed_out"])
        self.assertEqual(r["stdout"], "partial\n")
        self.assertLess(time.time() - t, 10)
        time.sleep(0.3)
        self.assertFalse(self._alive("421") or self._alive("422"))

    def test_leftovers_killed_after_normal_exit(self):
        r = agent._exec(["sh", "-c", "sleep 423 & echo done"], 10)
        self.assertEqual((r["exit_code"], r["stdout"]), (0, "done\n"))
        time.sleep(0.3)
        self.assertFalse(self._alive("423"))

    def test_child_ignoring_sigterm_is_killed(self):
        agent._exec(["sh", "-c", "trap '' TERM; sleep 424 & echo x"], 10)
        time.sleep(0.3)
        self.assertFalse(self._alive("424"))

    def test_stdout_capped_and_counted(self):
        r = agent._exec(["sh", "-c", "head -c 5000 /dev/zero"], 10, stdout_cap=1000)
        self.assertEqual((len(r["stdout"]), r["stdout_dropped"]), (1000, 4000))

    def test_run_tool_timeout_result(self):
        old = agent.TIMEOUT
        agent.TIMEOUT = 1
        try:
            res = agent._timeout_result(agent._exec(["sh", "-c", "echo hi; sleep 5"], 1),
                                        ["x"], 1)
        finally:
            agent.TIMEOUT = old
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["stdout"], "hi\n")


class FakeCapture:
    """Stands in for agent._Capture in build_bundle (files in a temp dir)."""

    def __init__(self, files: dict):
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.paths = {}
        for name, data in files.items():
            p = os.path.join(self.dir, name)
            with open(p, "wb") as f:
                f.write(data)
            self.paths[name] = p

    def path(self, name):
        return self.paths[name]

    def cleanup(self):
        pass


def _bundle(result: dict, files: dict, compress=False) -> bytes:
    ctx = agent.RunCtx(None)
    ctx.cap = FakeCapture(files)
    result = {**result, "capture": {"status": "captured", "files": list(files)}}
    with open(agent.build_bundle(result, ctx, compress), "rb") as f:
        return f.read()


class ResultBundle(unittest.TestCase):
    def test_roundtrip(self):
        pcap = _pcap(3)
        for compress in (False, True):
            raw = _bundle({"ok": True, "stdout": "out"},
                          {"capture.pcap": pcap, "tls-keys.log": b"CLIENT_RANDOM a b\n"},
                          compress)
            res, files, tmp = tools.read_bundle(io.BytesIO(raw), 1 << 20)
            self.assertEqual(res["stdout"], "out")
            self.assertEqual(_read(files["capture.pcap"]), pcap)
            self.assertEqual(os.stat(files["tls-keys.log"]).st_mode & 0o777, 0o600)
            self.assertTrue(os.path.isdir(tmp))
            shutil.rmtree(tmp)

    def _tar(self, members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            for name, data in members:
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
        buf.seek(0)
        return buf

    def test_result_json_must_come_first(self):
        with self.assertRaises(ValueError):
            tools.read_bundle(self._tar([("capture.pcap", b"x"), ("result.json", b"{}")]), 1000)

    def test_unknown_and_traversal_names_skipped(self):
        _res, files, tmp = tools.read_bundle(self._tar([
            ("result.json", b'{"ok": true}'), ("../evil", b"x"), ("other.sh", b"x"),
            ("capture.pcap", b"pcap")]), 1000)
        self.assertEqual(set(files), {"capture.pcap"})
        shutil.rmtree(tmp)

    def test_oversize_member_refused_and_temp_removed(self):
        before = set(os.listdir(tempfile.gettempdir()))
        with self.assertRaises(ValueError):
            tools.read_bundle(self._tar([("result.json", b"{}"),
                                         ("capture.pcap", b"x" * (3 << 20))]), 1024)
        new = set(os.listdir(tempfile.gettempdir())) - before
        self.assertFalse([n for n in new if n.startswith("artexnx-bundle-")])


class _FakeAgent(http.server.BaseHTTPRequestHandler):
    mode = "tar"
    seen: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _FakeAgent.seen.append((self.headers.get("Accept", ""), body))
        if _FakeAgent.mode == "tar" and "x-tar" in self.headers.get("Accept", ""):
            data = _bundle({"ok": True, "argv": ["curl"], "stdout": "hi", "stderr": "",
                            "exit_code": 0, "duration_ms": 5},
                           {"capture.pcap": _pcap(2), "tls-keys.log": b"k\n"})
            ctype = "application/x-tar"
        else:
            data = json.dumps({"ok": True, "argv": ["curl"], "stdout": "hi", "stderr": "",
                               "exit_code": 0, "duration_ms": 5}).encode()
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AgentClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAgent)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_bundle_received(self):
        _FakeAgent.mode = "tar"
        r = ToolAgentClient(self.url, "t").run("curl", {"target": "x"},
                                                capture={"enabled": True, "cap_mb": 5})
        accept, body = _FakeAgent.seen[-1]
        self.assertIn("application/x-tar", accept)
        self.assertEqual(body["capture"], {"enabled": True, "cap_mb": 5})
        self.assertEqual((r.ok, r.stdout, r.capture["status"]), (True, "hi", "captured"))
        self.assertEqual(set(r.capture_files), {"capture.pcap", "tls-keys.log"})
        tmp = r.capture_dir
        r.release()
        self.assertFalse(os.path.exists(tmp))

    def test_old_agent_json_reply(self):
        _FakeAgent.mode = "json"
        r = ToolAgentClient(self.url, "t").run("curl", {}, capture={"enabled": True, "cap_mb": 5})
        self.assertEqual(r.capture["status"], "unavailable")
        self.assertIn("install.sh --agent", r.capture["reason"])
        self.assertEqual(r.capture_files, {})

    def test_no_capture_requested_plain_json(self):
        _FakeAgent.mode = "tar"
        r = ToolAgentClient(self.url, "t").run("curl", {})
        accept, body = _FakeAgent.seen[-1]
        self.assertNotIn("x-tar", accept)
        self.assertNotIn("capture", body)
        self.assertIsNone(r.capture)


class FakeDispatcher:
    def __init__(self, result):
        self.result = result

    def precheck(self, tool, args):
        return ""

    def dispatch(self, tool, args):
        return self.result


class EngineStoresCapture(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.db = os.path.join(self.dir, "artexnx.db")
        self.g = Graph(self.db)
        self.cid = self.g.create_company("Acme")
        self.g.add_scope(self.cid, "include", "*.acme.test")
        self.tid = self.g.create_task(self.cid, "t", "g")
        self.g.add_intent(self.tid, "probe", "")
        self.intent = self.g.claim_next_intent(self.tid)
        self.eng = Engine(EngineConfig(db_path=self.db, agent_url="http://127.0.0.1:9",
                                       agent_token=""))
        uisettings.save_settings(self.eng.cfg_dict, {"approve_tool_calls": "off",
                                                     "repeat_window_minutes": 0})

    def _result(self, **kw):
        tmp = tempfile.mkdtemp(dir=self.dir)
        files = {}
        for name, data in (("capture.pcap", _pcap(2)), ("tls-keys.log", b"keys\n")):
            files[name] = os.path.join(tmp, name)
            with open(files[name], "wb") as f:
                f.write(data)
        cap = {"status": "captured", "reason": "", "bytes_total": 999, "packets_total": 9,
               "bytes_kept": len(_pcap(2)), "packets_kept": 2, "truncated": True,
               "cap_bytes": 1 << 20, "keys_bytes": 5, "dsb_bytes": 0,
               "files": list(files)}
        return ToolResult(True, "curl", ["curl", "http://app.acme.test"], "out", "", 0, 12,
                          capture=cap, capture_files=files, capture_dir=tmp, **kw), tmp

    def test_files_saved_row_recorded_temp_released(self):
        res, tmp = self._result()
        self.eng._exec_tool(self.tid, self.intent,
                            {"tool": "curl", "args": {"target": "http://app.acme.test"}},
                            FakeDispatcher(res), source="rule")
        tr = self.g.q("SELECT id FROM traces WHERE task_id=?", (self.tid,))[0]["id"]
        row = self.g.get_pcap_capture(tr)
        self.assertEqual((row["status"], row["packets_total"], row["truncated"]),
                         ("captured", 9, 1))
        self.assertEqual(row["pcap_file"], f"{tr}.pcap")
        self.assertEqual(row["keys_file"], f"{tr}.keys")
        d = storage.scans_dir(self.eng.cfg_dict, self.cid, self.tid)
        self.assertEqual(_read(os.path.join(d, row["pcap_file"])), _pcap(2))
        self.assertEqual(os.stat(os.path.join(d, row["keys_file"])).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(tmp))

        # export: captures left out by default, in with the flag; rows always travel
        data = self.g.export_target(self.cid)
        self.assertEqual(len(data["pcap_captures"]), 1)
        for inc, want in ((False, False), (True, True)):
            path = storage.export_bundle(self.eng.cfg_dict, data, self.cid,
                                         include_captures=inc)
            with tarfile.open(path) as t:
                names = t.getnames()
            self.assertEqual(any(n.endswith(".pcap") for n in names), want)
            self.assertEqual(any(n.endswith(".keys") for n in names), want)
            self.assertTrue(any(n.endswith(".txt") and "/scans/" in n for n in names))
        # import keeps the capture row, linked to the new trace
        _new_cid, idmap = self.g.import_target(data, new_name="Acme copy")
        pc = self.g.q("SELECT * FROM pcap_captures WHERE trace_id=?", (idmap[tr],))
        self.assertEqual(len(pc), 1)
        self.assertEqual(pc[0]["pcap_file"], f"{tr}.pcap")

    def test_timeout_shows_partial_output(self):
        res = ToolResult(False, "nmap", ["nmap", "app.acme.test"], "PORT 80 open", "", -1, 99,
                         error="timeout after 900s (process group killed)", timed_out=True)
        out = self.eng._exec_tool(self.tid, self.intent,
                                  {"tool": "nmap", "args": {"target": "app.acme.test"}},
                                  FakeDispatcher(res), source="rule")
        self.assertIn("TIMED OUT", out)
        self.assertIn("PORT 80 open", out)

    def test_no_capture_report_no_row(self):
        res = ToolResult(False, "curl", [], "", "", -1, 0, error="SCOPE DENIED: x")
        self.eng._exec_tool(self.tid, self.intent, {"tool": "curl", "args": {"target": "x"}},
                            FakeDispatcher(res), source="rule")
        self.assertEqual(self.g.q("SELECT COUNT(*) AS n FROM pcap_captures")[0]["n"], 0)


class CaptureSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.M = webapp
        cls.client = webapp.app.test_client()

    def test_defaults_and_clamp(self):
        self.assertTrue(uisettings.DEFAULTS["capture_pcaps"])
        self.assertEqual(uisettings.DEFAULTS["pcap_cap_mb"], 50)
        p = os.path.join(_TMP, "clamp.json")
        with open(p, "w") as f:
            json.dump({"pcap_cap_mb": 99999, "capture_pcaps": 0}, f)
        old = os.environ.get("ARTEXNX_UI_SETTINGS")
        os.environ["ARTEXNX_UI_SETTINGS"] = p
        try:
            s = uisettings.load_settings({})
        finally:
            os.environ["ARTEXNX_UI_SETTINGS"] = old
        self.assertEqual((s["pcap_cap_mb"], s["capture_pcaps"]),
                         (uisettings.PCAP_CAP_MAX_MB, False))

    def test_service_validation(self):
        with self.assertRaises(self.M.ServiceError):
            self.M.svc_set_capture_settings(pcap_cap_mb=0)
        with self.assertRaises(self.M.ServiceError):
            self.M.svc_set_capture_settings(capture_pcaps="yes")
        with self.assertRaises(self.M.ServiceError):
            self.M.svc_set_capture_settings()

    def test_api_patch_and_form(self):
        r = self.client.patch("/api/v1/settings/capture",
                              json={"capture_pcaps": False, "pcap_cap_mb": 20})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.get_json()["data"] if "data" in r.get_json() else r.get_json(),
                         {"capture_pcaps": False, "pcap_cap_mb": 20})
        r = self.client.post("/settings/capture", data={"capture_pcaps": "1",
                                                        "pcap_cap_mb": "75"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.M.svc_capture_settings(),
                         {"capture_pcaps": True, "pcap_cap_mb": 75})
        page = self.client.get("/settings").get_data(as_text=True)
        self.assertIn('name="pcap_cap_mb"', page)

    def test_engine_passes_settings(self):
        db = os.path.join(_TMP, "eng.db")
        g = Graph(db)
        cid = g.create_company("Acme engine")
        eng = Engine(EngineConfig(db_path=db, agent_url="http://127.0.0.1:9", agent_token=""))
        uisettings.save_settings(eng.cfg_dict, {"capture_pcaps": True, "pcap_cap_mb": 7})
        self.assertEqual(eng._dispatcher(cid).capture, {"enabled": True, "cap_mb": 7})


def _gateway() -> str | None:
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if p[1] == "00000000":
                    return ".".join(str(b) for b in struct.pack("<I", int(p[2], 16)))
    except OSError:
        pass
    return None


@unittest.skipUnless(agent.capture_status()["available"] and _gateway(),
                     "pasta not available here (or no default route)")
class LivePasta(unittest.TestCase):
    """Real capture of a curl to a local http.server. Test-only: pasta's gateway
    mapping (off in production, --no-map-gw) is turned back on so the namespace
    can reach this host's loopback."""

    def test_curl_captured(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                              http.server.SimpleHTTPRequestHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old = agent.PASTA_NET_OPTS
        agent.PASTA_NET_OPTS = [o for o in old if o != "--no-map-gw"]
        try:
            url = f"http://{_gateway()}:{srv.server_address[1]}/"
            res, ctx = agent.execute("curl", {"target": url}, {"enabled": True, "cap_mb": 1})
            try:
                self.assertTrue(res["ok"], res)
                self.assertIn("200", res["stdout"])
                self.assertNotIn("No routable interface", res["stderr"])
                cap = res["capture"]
                self.assertEqual(cap["status"], "captured", cap)
                self.assertGreater(cap["packets_total"], 4)
                self.assertIn("capture.pcap", cap["files"])
                raw = _read(agent.build_bundle(res, ctx))
                got, files, tmp = tools.read_bundle(io.BytesIO(raw), 1 << 20)
                self.assertEqual(got["capture"]["bytes_kept"],
                                 os.path.getsize(files["capture.pcap"]))
                shutil.rmtree(tmp)
                d = ctx.cap.dir
            finally:
                ctx.cleanup()
            self.assertFalse(os.path.exists(d))
        finally:
            agent.PASTA_NET_OPTS = old
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
