"""Shallow packet list for a pcap file (0.49.0): what Wireshark's top pane
shows, without decoding payloads.

Reads classic pcap (micro- or nanosecond, either byte order) with Ethernet
(incl. VLAN tags), Linux cooked (SLL / SLL2) or raw IP link types; IPv4 / IPv6
(common extension headers skipped), TCP / UDP / ICMP / ICMPv6 headers and ARP.
The protocol column is a guess from well-known ports; Info is ports, TCP flags
and lengths. A packet that can't be read shows as "malformed"; reading stops
at a broken record or the time limit, never raises on bad data.

Stdlib only. `packet_page(path, page, per_page)` is the entry point.
"""

from __future__ import annotations

import ipaddress
import struct
import time

PCAP_MAGIC_US = 0xA1B2C3D4
PCAP_MAGIC_NS = 0xA1B23C4D
MAX_RECORD = 262_144 + 64

# well-known ports -> protocol column (the port alone decides; no decoding)
PORT_PROTO = {
    20: "FTP-DATA", 21: "FTP", 22: "SSH", 23: "Telnet", 25: "SMTP", 53: "DNS",
    67: "DHCP", 68: "DHCP", 69: "TFTP", 80: "HTTP", 88: "Kerberos", 110: "POP3",
    123: "NTP", 137: "NBNS", 138: "NetBIOS", 139: "NetBIOS", 143: "IMAP",
    161: "SNMP", 162: "SNMP", 389: "LDAP", 443: "TLS", 445: "SMB", 465: "SMTPS",
    514: "Syslog", 587: "SMTP", 636: "LDAPS", 853: "DoT", 993: "IMAPS",
    995: "POP3S", 1433: "MSSQL", 1521: "Oracle", 1883: "MQTT", 2049: "NFS",
    3306: "MySQL", 3389: "RDP", 5353: "mDNS", 5432: "PostgreSQL", 5900: "VNC",
    6379: "Redis", 8000: "HTTP", 8080: "HTTP", 8443: "TLS", 8888: "HTTP",
    9200: "HTTP", 27017: "MongoDB",
}
TCP_FLAGS = (("FIN", 0x01), ("SYN", 0x02), ("RST", 0x04), ("PSH", 0x08),
             ("ACK", 0x10), ("URG", 0x20), ("ECE", 0x40), ("CWR", 0x80))
FLAG_ORDER = ("SYN", "FIN", "RST", "PSH", "ACK", "URG", "ECE", "CWR")
ICMP4 = {0: "Echo (ping) reply", 3: "Destination unreachable", 5: "Redirect",
         8: "Echo (ping) request", 11: "Time-to-live exceeded", 13: "Timestamp request",
         14: "Timestamp reply"}
ICMP6 = {1: "Destination unreachable", 2: "Packet too big", 3: "Time exceeded",
         128: "Echo (ping) request", 129: "Echo (ping) reply",
         133: "Router solicitation", 134: "Router advertisement",
         130: "Multicast listener query", 131: "Multicast listener report",
         132: "Multicast listener done", 135: "Neighbor solicitation",
         136: "Neighbor advertisement", 143: "Multicast listener report v2"}
IP_PROTO = {1: "ICMP", 2: "IGMP", 6: "TCP", 17: "UDP", 47: "GRE", 50: "ESP",
            51: "AH", 58: "ICMPv6", 132: "SCTP"}
V6_EXT = {0, 43, 60, 51}          # hop-by-hop, routing, dest options, AH (44 = fragment)


class Malformed(Exception):
    pass


def _need(buf: bytes, n: int) -> None:
    if len(buf) < n:
        raise Malformed("short")


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def _app_proto(sport: int, dport: int, has_payload: bool, transport: str) -> str:
    if transport == "TCP" and not has_payload:
        return "TCP"
    for p in (dport, sport) if dport < sport else (sport, dport):
        if p in PORT_PROTO:
            return PORT_PROTO[p]
    return transport


def _tcp(seg: bytes, row: dict) -> None:
    _need(seg, 20)
    sport, dport, seq, ack, off_flags = struct.unpack("!HHIIH", seg[:14])
    hlen = (off_flags >> 12) * 4
    if hlen < 20:
        raise Malformed("tcp header length")
    flags = off_flags & 0xFF
    names = {n for n, bit in TCP_FLAGS if flags & bit}
    payload = max(0, len(seg) - hlen)
    row["proto"] = _app_proto(sport, dport, payload > 0, "TCP")
    fl = ", ".join(n for n in FLAG_ORDER if n in names)
    row["info"] = (f"{sport} → {dport}" + (f" [{fl}]" if fl else "")
                   + f" Seq={seq}" + (f" Ack={ack}" if "ACK" in names else "")
                   + f" Len={payload}")


def _udp(seg: bytes, row: dict) -> None:
    _need(seg, 8)
    sport, dport, ulen = struct.unpack("!HHH", seg[:6])
    row["proto"] = _app_proto(sport, dport, True, "UDP")
    row["info"] = f"{sport} → {dport} Len={max(0, ulen - 8)}"


def _icmp(seg: bytes, row: dict, v6: bool) -> None:
    _need(seg, 2)
    typ, code = seg[0], seg[1]
    names = ICMP6 if v6 else ICMP4
    row["proto"] = "ICMPv6" if v6 else "ICMP"
    row["info"] = f"{names.get(typ, f'Type {typ}')} (code {code})"


def _transport(proto: int, seg: bytes, row: dict) -> None:
    if proto == 6:
        _tcp(seg, row)
    elif proto == 17:
        _udp(seg, row)
    elif proto in (1, 58):
        _icmp(seg, row, proto == 58)
    else:
        row["proto"] = IP_PROTO.get(proto, f"IP proto {proto}")
        row["info"] = f"{len(seg)} bytes"


def _ipv4(pkt: bytes, row: dict) -> None:
    _need(pkt, 20)
    ihl = (pkt[0] & 0x0F) * 4
    if pkt[0] >> 4 != 4 or ihl < 20:
        raise Malformed("ipv4 header")
    total = struct.unpack("!H", pkt[2:4])[0]
    frag = struct.unpack("!H", pkt[6:8])[0]
    proto = pkt[9]
    row["src"] = str(ipaddress.IPv4Address(pkt[12:16]))
    row["dst"] = str(ipaddress.IPv4Address(pkt[16:20]))
    end = min(len(pkt), total) if total >= ihl else len(pkt)
    if frag & 0x1FFF:                      # not the first fragment: no transport header
        row["proto"] = IP_PROTO.get(proto, "IPv4")
        row["info"] = "Fragmented IP protocol"
        return
    _transport(proto, pkt[ihl:end], row)


def _ipv6(pkt: bytes, row: dict) -> None:
    _need(pkt, 40)
    if pkt[0] >> 4 != 6:
        raise Malformed("ipv6 header")
    plen = struct.unpack("!H", pkt[4:6])[0]
    nxt = pkt[6]
    row["src"] = str(ipaddress.IPv6Address(pkt[8:24]))
    row["dst"] = str(ipaddress.IPv6Address(pkt[24:40]))
    pos, end = 40, min(len(pkt), 40 + plen) if plen else len(pkt)
    for _ in range(8):
        if nxt in V6_EXT:
            _need(pkt, pos + 2)
            n, hl = pkt[pos], pkt[pos + 1]
            pos += (hl + 2) * 4 if nxt == 51 else (hl + 1) * 8
            nxt = n
        elif nxt == 44:                     # fragment header
            _need(pkt, pos + 8)
            n, off = pkt[pos], struct.unpack("!H", pkt[pos + 2:pos + 4])[0] >> 3
            if off:
                row["proto"], row["info"] = "IPv6", "Fragmented IP protocol"
                return
            pos += 8
            nxt = n
        else:
            break
    if pos > end:
        raise Malformed("ipv6 extension headers")
    _transport(nxt, pkt[pos:end], row)


def _arp(pkt: bytes, row: dict) -> None:
    _need(pkt, 28)
    op = struct.unpack("!H", pkt[6:8])[0]
    sha, spa, tpa = pkt[8:14], pkt[14:18], pkt[24:28]
    s, t = str(ipaddress.IPv4Address(spa)), str(ipaddress.IPv4Address(tpa))
    row["proto"] = "ARP"
    row["src"] = row["src"] or _mac(sha)
    row["dst"] = row["dst"] or ("Broadcast" if pkt[18:24] == b"\x00" * 6 else _mac(pkt[18:24]))
    row["info"] = (f"Who has {t}? Tell {s}" if op == 1 else
                   f"{s} is at {_mac(sha)}" if op == 2 else f"ARP op {op}")


def _network(ethertype: int, pkt: bytes, row: dict) -> None:
    if ethertype == 0x0800:
        _ipv4(pkt, row)
    elif ethertype == 0x86DD:
        _ipv6(pkt, row)
    elif ethertype == 0x0806:
        _arp(pkt, row)
    else:
        row["proto"] = f"0x{ethertype:04x}"
        row["info"] = f"Ethertype 0x{ethertype:04x}"


def _decode(linktype: int, data: bytes, row: dict) -> None:
    if linktype == 1:                       # Ethernet
        _need(data, 14)
        row["src"], row["dst"] = _mac(data[6:12]), _mac(data[0:6])
        et, pos = struct.unpack("!H", data[12:14])[0], 14
        while et in (0x8100, 0x88A8):       # VLAN / QinQ tags
            _need(data, pos + 4)
            et, pos = struct.unpack("!H", data[pos + 2:pos + 4])[0], pos + 4
        if data[0:6] == b"\xff" * 6:
            row["dst"] = "Broadcast"
        _network(et, data[pos:], row)    # IP addresses replace the MACs
    elif linktype == 113:                   # Linux cooked v1
        _need(data, 16)
        _network(struct.unpack("!H", data[14:16])[0], data[16:], row)
    elif linktype == 276:                   # Linux cooked v2
        _need(data, 20)
        _network(struct.unpack("!H", data[0:2])[0], data[20:], row)
    elif linktype in (101, 12, 14):         # raw IP
        _need(data, 1)
        _network(0x86DD if data[0] >> 4 == 6 else 0x0800, data, row)
    elif linktype == 228:
        _ipv4(data, row)
    elif linktype == 229:
        _ipv6(data, row)
    else:
        row["proto"] = f"link {linktype}"
        row["info"] = "unsupported link type"


def packet_page(path: str, page: int = 1, per_page: int = 100,
                max_seconds: float = 5.0) -> dict:
    """One page of the packet list. Returns {items, page, per_page, linktype,
    seen, complete, error}: `seen` counts records read (all of them when
    `complete`); `complete` is False when reading stopped early (time limit or a
    broken record). Records before the page are skipped without parsing."""
    page, per_page = max(1, int(page)), max(1, min(1000, int(per_page)))
    first = (page - 1) * per_page
    out: dict = {"items": [], "page": page, "per_page": per_page, "linktype": None,
                 "seen": 0, "complete": False, "error": ""}
    deadline = time.monotonic() + max_seconds
    with open(path, "rb") as f:
        hdr = f.read(24)
        if len(hdr) < 24:
            out["error"] = "empty capture" if not hdr else "not a pcap file"
            out["complete"] = not hdr
            return out
        magic_le = struct.unpack("<I", hdr[:4])[0]
        magic_be = struct.unpack(">I", hdr[:4])[0]
        if magic_le in (PCAP_MAGIC_US, PCAP_MAGIC_NS):
            e, magic = "<", magic_le
        elif magic_be in (PCAP_MAGIC_US, PCAP_MAGIC_NS):
            e, magic = ">", magic_be
        else:
            out["error"] = "not a pcap file (pcapng and others are download-only)"
            return out
        div = 1e9 if magic == PCAP_MAGIC_NS else 1e6
        linktype = struct.unpack(e + "I", hdr[20:24])[0] & 0x0FFFFFFF
        out["linktype"] = linktype
        t0 = None
        n = 0
        while True:
            if time.monotonic() > deadline:
                out["error"] = "stopped at the time limit"
                return out
            rh = f.read(16)
            if not rh:
                out["complete"] = True
                return out
            if len(rh) < 16:
                out["error"] = "capture ends inside a record header"
                out["complete"] = True
                return out
            sec, frac, incl, orig = struct.unpack(e + "IIII", rh)
            if incl > MAX_RECORD:
                out["error"] = f"broken record after packet {n}"
                return out
            ts = sec + frac / div
            if t0 is None:
                t0 = ts
            n += 1
            out["seen"] = n
            if n <= first or len(out["items"]) >= per_page:
                f.seek(incl, 1)
                continue
            data = f.read(incl)
            row = {"no": n, "time": round(ts - t0, 6), "src": "", "dst": "",
                   "proto": "", "length": orig, "info": "", "malformed": False}
            try:
                if len(data) < incl:
                    raise Malformed("truncated record")
                _decode(linktype, data, row)
            except (Malformed, struct.error, ValueError):
                row["malformed"] = True
                row["proto"] = row["proto"] or "?"
                row["info"] = "malformed packet"
            out["items"].append(row)
