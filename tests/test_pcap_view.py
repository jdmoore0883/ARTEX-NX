"""Regression tests: the packet capture section of the finding details (0.49.0):
shallow packet list parser (harness/pcaplist.py), capture stats/messages,
downloads (path-guarded attachments), paged packet list, and the API.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-pv-")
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

import pcaplist  # noqa: E402
import storage  # noqa: E402
from graph import Graph  # noqa: E402

MAC_A, MAC_B = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")
IP_A, IP_B = bytes([10, 0, 0, 1]), bytes([10, 0, 0, 2])


def eth(payload: bytes, ethertype: int = 0x0800, dst: bytes = MAC_B) -> bytes:
    return dst + MAC_A + struct.pack("!H", ethertype) + payload


def ipv4(proto: int, seg: bytes, src=IP_A, dst=IP_B, frag: int = 0) -> bytes:
    return struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(seg), 1, frag, 64, proto, 0,
                       src, dst) + seg


def ipv6(nxt: int, seg: bytes) -> bytes:
    src = bytes(15) + b"\x01"
    dst = bytes(15) + b"\x02"
    return struct.pack("!IHBB", 6 << 28, len(seg), nxt, 64) + src + dst + seg


def tcp(sport, dport, flags, payload=b"", seq=100, ack=0) -> bytes:
    return struct.pack("!HHIIHHHH", sport, dport, seq, ack, (5 << 12) | flags, 65535, 0,
                       0) + payload


def udp(sport, dport, payload=b"") -> bytes:
    return struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload


def arp_req() -> bytes:
    return struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1) + MAC_A + IP_A + bytes(6) + IP_B


def pcap(packets: list[bytes], linktype: int = 1, endian: str = "<",
         ns: bool = False, t0: float = 1000.0) -> bytes:
    magic = 0xA1B23C4D if ns else 0xA1B2C3D4
    out = struct.pack(endian + "IHHiIII", magic, 2, 4, 0, 0, 65535, linktype)
    for i, p in enumerate(packets):
        ts = t0 + i * 0.25
        frac = int(round((ts % 1) * (1e9 if ns else 1e6)))
        out += struct.pack(endian + "IIII", int(ts), frac, len(p), len(p)) + p
    return out


def write(data: bytes) -> str:
    fd, path = tempfile.mkstemp(dir=_TMP, suffix=".pcap")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


class Parser(unittest.TestCase):
    def rows(self, packets, **kw):
        r = pcaplist.packet_page(write(pcap(packets, **kw)), 1, 100)
        self.assertTrue(r["complete"], r)
        return r["items"]

    def test_tcp_handshake_and_tls(self):
        rows = self.rows([eth(ipv4(6, tcp(51234, 443, 0x02))),
                          eth(ipv4(6, tcp(443, 51234, 0x12, ack=101), src=IP_B, dst=IP_A)),
                          eth(ipv4(6, tcp(51234, 443, 0x18, b"\x16\x03\x01hello", ack=1)))])
        self.assertEqual([r["proto"] for r in rows], ["TCP", "TCP", "TLS"])
        self.assertEqual((rows[0]["src"], rows[0]["dst"]), ("10.0.0.1", "10.0.0.2"))
        self.assertIn("51234 → 443 [SYN]", rows[0]["info"])
        self.assertIn("[SYN, ACK]", rows[1]["info"])
        self.assertIn("Ack=101", rows[1]["info"])
        self.assertIn("[PSH, ACK]", rows[2]["info"])
        self.assertIn("Len=8", rows[2]["info"])
        self.assertEqual([r["time"] for r in rows], [0.0, 0.25, 0.5])
        self.assertEqual([r["no"] for r in rows], [1, 2, 3])

    def test_udp_dns_icmp_arp_ipv6(self):
        rows = self.rows([
            eth(ipv4(17, udp(40000, 53, b"q" * 20))),
            eth(ipv4(1, b"\x08\x00" + bytes(6))),
            eth(arp_req(), 0x0806, dst=b"\xff" * 6),
            eth(ipv6(58, b"\x80\x00" + bytes(6)), 0x86DD),
            eth(ipv6(0, bytes([17, 0]) + bytes(6) + udp(5353, 5353, b"x")), 0x86DD),
        ])
        self.assertEqual([r["proto"] for r in rows], ["DNS", "ICMP", "ARP", "ICMPv6", "mDNS"])
        self.assertEqual(rows[0]["info"], "40000 → 53 Len=20")
        self.assertIn("Echo (ping) request", rows[1]["info"])
        self.assertEqual(rows[2]["info"], "Who has 10.0.0.2? Tell 10.0.0.1")
        self.assertEqual(rows[2]["dst"], "Broadcast")
        self.assertEqual(rows[3]["src"], "::1")
        self.assertFalse(any(r["malformed"] for r in rows))

    def test_vlan_sll_raw_ip_ns_big_endian(self):
        vlan = MAC_B + MAC_A + b"\x81\x00\x00\x05\x08\x00" + ipv4(6, tcp(1, 80, 0x02))
        self.assertEqual(self.rows([vlan])[0]["src"], "10.0.0.1")
        sll = struct.pack("!HHH8sH", 0, 1, 6, MAC_A + b"\0\0", 0x0800) + ipv4(17, udp(1, 123))
        self.assertEqual(self.rows([sll], linktype=113)[0]["proto"], "NTP")
        self.assertEqual(self.rows([ipv4(17, udp(1, 161))], linktype=101)[0]["proto"], "SNMP")
        rows = self.rows([eth(ipv4(6, tcp(1, 22, 0x02)))] * 2, ns=True, endian=">")
        self.assertEqual([r["time"] for r in rows], [0.0, 0.25])

    def test_malformed_packet_does_not_fail(self):
        rows = self.rows([eth(b"\x45\x00"), eth(ipv4(6, tcp(1, 2, 0x10))),
                          eth(ipv4(6, tcp(1, 2, 0x10)))[:30]])
        self.assertTrue(rows[0]["malformed"])
        self.assertEqual(rows[0]["info"], "malformed packet")
        self.assertFalse(rows[1]["malformed"])
        self.assertTrue(rows[2]["malformed"])

    def test_paging_and_totals(self):
        path = write(pcap([eth(ipv4(17, udp(1000 + i, 53))) for i in range(250)]))
        r = pcaplist.packet_page(path, 3, 100)
        self.assertEqual((r["seen"], r["complete"], len(r["items"])), (250, True, 50))
        self.assertEqual(r["items"][0]["no"], 201)
        self.assertEqual(r["items"][0]["info"], "1200 → 53 Len=0")
        self.assertEqual(pcaplist.packet_page(path, 9, 100)["items"], [])

    def test_broken_record_and_not_pcap(self):
        data = pcap([eth(ipv4(17, udp(1, 53)))]) + struct.pack("<IIII", 0, 0, 10**8, 10**8)
        r = pcaplist.packet_page(write(data), 1, 100)
        self.assertFalse(r["complete"])
        self.assertEqual(len(r["items"]), 1)
        self.assertIn("broken record", r["error"])
        r = pcaplist.packet_page(write(b"\x0a\x0d\x0d\x0a" + bytes(40)), 1, 100)
        self.assertIn("not a pcap", r["error"])
        self.assertEqual(r["items"], [])

    def test_time_limit(self):
        path = write(pcap([eth(ipv4(17, udp(1, 53)))] * 50))
        r = pcaplist.packet_page(path, 1, 10, max_seconds=-1)
        self.assertFalse(r["complete"])
        self.assertIn("time limit", r["error"])


class CaptureViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as webapp
        cls.M = webapp
        cls.client = webapp.app.test_client()
        g = cls.g = Graph(webapp.CFG["db_path"])
        cls.cid = g.create_company(f"Acme pv {time.time()}")
        cls.tid = g.create_task(cls.cid, "t", "g")
        i = g.add_intent(cls.tid, "probe")
        cls.pkts = [eth(ipv4(6, tcp(50000 + n, 443, 0x02))) for n in range(130)]

        def trace(tool="curl"):
            return g.add_trace(cls.tid, "worker", tool, [tool, "x"], "out", "", 0, 5,
                               intent_id=i)
        cls.cap = trace()
        cls.none = trace()
        cls.off = trace()
        cls.gone = trace()
        cls.evil = trace()
        d = storage.scans_dir(webapp.CFG, cls.cid, cls.tid)
        os.makedirs(d, exist_ok=True)
        for name, data in ((f"{cls.cap}.pcap", pcap(cls.pkts)), (f"{cls.cap}.keys", b"K\n"),
                           (f"{cls.cap}.dsb.pcapng", b"NG")):
            with open(os.path.join(d, name), "wb") as f:
                f.write(data)
        with open(os.path.join(os.path.dirname(d), "secret.txt"), "w") as f:
            f.write("not for download")
        base = {"bytes_total": 9000, "packets_total": 300, "bytes_kept": 8000,
                "packets_kept": 130, "truncated": True, "cap_bytes": 8000}
        g.add_pcap_capture(cls.tid, cls.cap, "curl", "x", {
            **base, "status": "captured", "pcap_file": f"{cls.cap}.pcap",
            "keys_file": f"{cls.cap}.keys", "dsb_file": f"{cls.cap}.dsb.pcapng"})
        g.add_pcap_capture(cls.tid, cls.off, "curl", "x", {"status": "disabled"})
        g.add_pcap_capture(cls.tid, cls.gone, "curl", "x", {
            **base, "status": "captured", "pcap_file": "missing.pcap"})
        g.add_pcap_capture(cls.tid, cls.evil, "curl", "x", {
            **base, "status": "captured", "pcap_file": "../secret.txt"})
        cls.fid = g.add_finding(cls.tid, "TLS thing", severity="low", trace_id=cls.cap,
                                evidence="out")

    def test_capture_stats_and_messages(self):
        c = self.M.svc_trace_capture(self.cap)
        self.assertEqual(c["files"], {"pcap": True, "keys": True, "pcapng": True})
        self.assertIn("130 packets", c["message"])
        self.assertIn("truncated", c["message"])
        self.assertEqual(self.M.svc_trace_capture(self.none)["message"], "No PCAP captured.")
        self.assertIn("capture was off", self.M.svc_trace_capture(self.off)["message"])
        self.assertIn("not in this copy", self.M.svc_trace_capture(self.gone)["message"])
        self.assertFalse(self.M.svc_trace_capture(self.evil)["files"]["pcap"])

    def test_downloads_are_attachments(self):
        for kind, body, suffix in (("pcap", pcap(self.pkts), ".pcap"),
                                   ("keys", b"K\n", "-tls-keys.log"),
                                   ("pcapng", b"NG", "-with-keys.pcapng")):
            for url in (f"/trace/{self.cap}/capture/{kind}",
                        f"/api/v1/traces/{self.cap}/capture/{kind}"):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200, url)
                self.assertEqual(r.data, body)
                cd = r.headers["Content-Disposition"]
                self.assertTrue(cd.startswith("attachment"), cd)
                self.assertIn(suffix, cd)
                r.close()

    def test_bad_kind_missing_and_traversal_refused(self):
        self.assertEqual(self.client.get(f"/trace/{self.cap}/capture/etc").status_code, 400)
        self.assertEqual(self.client.get(f"/trace/{self.gone}/capture/pcap").status_code, 404)
        r = self.client.get(f"/trace/{self.evil}/capture/pcap")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(b"not for download", r.data)
        self.assertEqual(self.client.get(f"/api/v1/traces/{self.none}/packets").status_code,
                         404)

    def test_packet_pages(self):
        d = self.M.svc_trace_packets(self.cap, 2)
        self.assertEqual((d["total"], d["pages"], len(d["items"])), (130, 2, 30))
        self.assertEqual(d["items"][0]["no"], 101)
        html = self.client.get(f"/trace/{self.cap}/packets/view?page=2").get_data(as_text=True)
        self.assertIn("packets 101–130 of 130", html)
        self.assertIn("50100 → 443 [SYN]", html)
        self.assertIn("page 2 of 2", html)
        r = self.client.get(f"/api/v1/traces/{self.cap}/packets?page=1&per_page=10")
        j = r.get_json()
        j = j.get("data", j)
        self.assertEqual((len(j["items"]), j["pages"]), (10, 13))
        self.assertEqual(self.client.get(
            f"/api/v1/traces/{self.cap}/packets?page=0").status_code, 400)

    def test_details_show_capture_block(self):
        html = self.client.get(f"/finding/{self.fid}/view").get_data(as_text=True)
        self.assertIn("Packet capture:", html)
        self.assertIn(f"/trace/{self.cap}/capture/pcap", html)
        self.assertIn(f"/trace/{self.cap}/capture/keys", html)
        self.assertIn("Show packets", html)
        other = self.client.get(f"/trace/{self.off}/view").get_data(as_text=True)
        self.assertIn("capture was off", other)
        self.assertNotIn("Show packets", other)
        j = self.client.get(f"/api/v1/findings/{self.fid}").get_json()
        j = j.get("data", j)
        self.assertEqual(j["command"]["capture"]["status"], "captured")
        j = self.client.get(f"/api/v1/traces/{self.cap}/capture").get_json()
        self.assertEqual(j.get("data", j)["packets_kept"], 130)


if __name__ == "__main__":
    unittest.main()
