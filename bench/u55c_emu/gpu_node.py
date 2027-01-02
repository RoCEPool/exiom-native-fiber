#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
A GPU server of the emulated cluster: a dual-port network card (RoCEv2 RC requester, in
software) and the client library of the memory pool, with a primary and a backup memory server.

``SoftNIC``: one port of the card; ``QueuePair``: RDMA WRITE and READ, PSNs, retransmission on
timeout or sequence NAK; ``read_many``: READs of several queue pairs run together (a large READ
cut over the queue pairs, and the ports, of a ``Path``). It stands in for the commercial card of the GPU servers where there is
none (the tests on one host); on Linux with the kernel's RoCE (rxe, or a real card) the same
cluster runs with ibverbs instead.

``PoolClient``: port 0 to the primary memory server, port 1 to the backup (crossed between the GPU
servers: each memory server is primary for some, backup for others). ``put`` writes a value to
both (alloc, WRITE, commit on each) and succeeds when at least one has it; ``get`` reads from the
primary, and from the backup when the primary does not answer or does not have the key. Every key
of the tenant is visible from every GPU server, on either memory server that holds it.
"""

import time
import random

from exiom.roce import (roce_icrc, ROCE_PORT, ROCE_WRITE_FIRST, ROCE_WRITE_MIDDLE, ROCE_WRITE_LAST,
    ROCE_WRITE_ONLY, ROCE_READ_REQUEST, ROCE_READ_RESP_FIRST, ROCE_READ_RESP_MID, ROCE_READ_RESP_LAST,
    ROCE_READ_RESP_ONLY, ROCE_ACK, ROCE_CNP, ROCE_NAK_SEQUENCE)
from exiom.connect import Client

# Frames -------------------------------------------------------------------------------------------

def ip_checksum(header):
    total = sum(int.from_bytes(header[i:i + 2], "big") for i in range(0, len(header), 2))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return (~total) & 0xffff

def roce_frame(dst_mac, src_mac, dst_ip, src_ip, sport, dqpn, opcode, psn, payload=b"", reth=None,
    ackreq=0):
    """Bytes of a RoCEv2 frame (IPv4, ECN capable), with its ICRC."""
    bth  = bytes([opcode, 0]) + (0xffff).to_bytes(2, "big") + bytes([0])
    bth += dqpn.to_bytes(3, "big") + bytes([ackreq << 7]) + (psn & 0xffffff).to_bytes(3, "big")
    ext  = b""
    if reth is not None:
        va, rkey, dlen = reth
        ext += va.to_bytes(8, "big") + rkey.to_bytes(4, "big") + dlen.to_bytes(4, "big")
    udp_len = 8 + len(bth) + len(ext) + len(payload) + 4
    ip_hdr  = bytes([0x45, 2]) + (20 + udp_len).to_bytes(2, "big") + bytes(2) + (0x4000).to_bytes(2, "big")
    ip_hdr += bytes([64, 17, 0, 0]) + src_ip.to_bytes(4, "big") + dst_ip.to_bytes(4, "big")
    ip_hdr  = ip_hdr[:10] + ip_checksum(ip_hdr).to_bytes(2, "big") + ip_hdr[12:]
    udp     = sport.to_bytes(2, "big") + ROCE_PORT.to_bytes(2, "big") + udp_len.to_bytes(2, "big") + bytes(2)
    frame   = list(dst_mac.to_bytes(6, "big") + src_mac.to_bytes(6, "big") + (0x0800).to_bytes(2, "big"))
    frame  += list(ip_hdr + udp + bth + ext + payload)
    return bytes(frame + roce_icrc(frame))

def parse_frame(frame):
    """Fields of a RoCEv2 frame, or None (not RoCEv2, bad checksum or ICRC)."""
    frame = bytes(frame)
    if len(frame) < 58 or frame[12:14] != b"\x08\x00" or frame[23] != 17:
        return None
    if int.from_bytes(frame[36:38], "big") != ROCE_PORT or ip_checksum(frame[14:34]) != 0:
        return None
    end = 14 + int.from_bytes(frame[16:18], "big")
    frame = frame[:end] # Ethernet padding.
    if list(frame[-4:]) != roce_icrc(list(frame[:-4])):
        return None
    op = frame[42]
    pkt = dict(src_mac=int.from_bytes(frame[6:12], "big"), dst_mac=int.from_bytes(frame[0:6], "big"),
        src_ip=int.from_bytes(frame[26:30], "big"), op=op, dqpn=int.from_bytes(frame[47:50], "big"),
        psn=int.from_bytes(frame[51:54], "big"))
    body = frame[54:-4]
    if op in (ROCE_ACK, ROCE_READ_RESP_FIRST, ROCE_READ_RESP_LAST, ROCE_READ_RESP_ONLY):
        pkt["syn"], pkt["msn"] = body[0], int.from_bytes(body[1:4], "big")
        body = body[4:]
    pkt["payload"] = body
    return pkt

def is_nak(syn):
    return (syn >> 5) == 3

class RemoteError(Exception):
    """The target answered with a NAK other than a sequence error (access, invalid request)."""

# Network card -------------------------------------------------------------------------------------

class SoftNIC:
    """One port of the network card of a GPU server: ``link`` (a cable, links.py), its MAC and IP."""
    def __init__(self, link, mac, ip):
        self.link = link
        self.mac  = mac
        self.ip   = ip
        self.qps  = {}
        self.next_qpn = 0x11 + random.Random(mac).randrange(0x1000)

    def create_qp(self):
        qp = QueuePair(self, self.next_qpn)
        self.qps[qp.qpn] = qp
        self.next_qpn += 1
        return qp

    def poll(self, timeout):
        """Frames received until ``timeout`` seconds pass without any, handed to their QPs."""
        end = time.monotonic() + timeout
        while True:
            frame = self.link.recv()
            if frame is None:
                left = end - time.monotonic()
                if left <= 0:
                    return
                self.link.wait(min(left, 0.05))
                continue
            pkt = parse_frame(frame)
            if pkt is None or pkt["dst_mac"] != self.mac or pkt["op"] == ROCE_CNP:
                continue
            qp = self.qps.get(pkt["dqpn"])
            if qp is not None:
                qp.inbox.append(pkt)
            return

class QueuePair:
    """RC queue pair of the requester, connected to one queue pair of a target."""
    def __init__(self, nic, qpn):
        self.nic   = nic
        self.qpn   = qpn
        self.psn   = random.Random(qpn ^ nic.mac).randrange(1 << 24)
        self.sport = 0xc000 | (qpn & 0x3fff)
        self.inbox = []
        self.retransmits = 0

    def connect(self, dqpn, mac, ip, pmtu):
        self.dqpn, self.dmac, self.dip, self.pmtu = dqpn, mac, ip, pmtu

    def _frame(self, opcode, psn, payload=b"", reth=None, ackreq=0):
        return roce_frame(self.dmac, self.nic.mac, self.dip, self.nic.ip, self.sport, self.dqpn,
            opcode, psn, payload, reth, ackreq)

    def _wait(self, done, timeout):
        """Packets of the inbox to ``done(pkt)`` until it returns True, or the timeout (False)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            while self.inbox:
                if done(self.inbox.pop(0)):
                    return True
            self.nic.poll(min(0.05, max(0.0, end - time.monotonic())))
        return False

    def _backoff(self, attempt):
        # A packet dropped on a page not resident comes back as a sequence NAK (for the packets
        # after it) or not at all: the memory server is bringing the page in. Send again after
        # a pause that grows, not at once.
        self.retransmits += 1
        time.sleep(min(2.0, 0.2*(attempt + 1)))

    @staticmethod
    def _after(a, b): # a after b in PSN order (or equal).
        return ((a - b) & 0xffffff) < 0x800000

    def write(self, va, rkey, data, timeout=4.0, tries=8):
        n = max(1, -(-len(data) // self.pmtu))
        frames = []
        for i in range(n):
            chunk = data[i*self.pmtu:(i + 1)*self.pmtu]
            if n == 1:
                op, reth = ROCE_WRITE_ONLY, (va, rkey, len(data))
            elif i == 0:
                op, reth = ROCE_WRITE_FIRST, (va, rkey, len(data))
            else:
                op, reth = (ROCE_WRITE_LAST if i == n - 1 else ROCE_WRITE_MIDDLE), None
            frames.append(self._frame(op, (self.psn + i) & 0xffffff, chunk, reth, ackreq=int(i == n - 1)))
        last = (self.psn + n - 1) & 0xffffff
        for attempt in range(tries):
            self.inbox.clear()
            for f in frames:
                self.nic.link.send(f)
            result = {}
            def done(pkt):
                if pkt["op"] != ROCE_ACK:
                    return False
                if is_nak(pkt["syn"]):
                    result["nak"] = pkt["syn"]
                    return True
                if self._after(pkt["psn"], last):
                    result["ok"] = True
                    return True
                return False
            if self._wait(done, timeout) and "ok" in result:
                self.psn = (last + 1) & 0xffffff
                return
            if result.get("nak") not in (None, ROCE_NAK_SEQUENCE):
                self.psn = (last + 1) & 0xffffff
                raise RemoteError(f"WRITE NAK 0x{result['nak']:02x}")
            self._backoff(attempt)
        raise TimeoutError("WRITE not acknowledged.")

    def read(self, va, rkey, length, timeout=4.0, tries=8):
        return read_many([(self, va, rkey, length)], timeout, tries)[0]

def read_many(reads, timeout=4.0, tries=8):
    """RDMA READs ``(queue pair, va, rkey, length)`` run together: every request is sent, then the
    responses are taken as they come, whatever their queue pair and port. A READ not answered in
    ``timeout`` is asked again alone (the others are not). Returns the data of each, in order."""
    RESPONSES = (ROCE_READ_RESP_FIRST, ROCE_READ_RESP_MID, ROCE_READ_RESP_LAST, ROCE_READ_RESP_ONLY)
    jobs = [dict(qp=qp, va=va, rkey=rkey, length=length, n=max(1, -(-length // qp.pmtu)), first=qp.psn,
        got={}, nak=None) for qp, va, rkey, length in reads]
    assert len({id(j["qp"]) for j in jobs}) == len(jobs), "One READ at a time on a queue pair."
    nics = list({id(j["qp"].nic): j["qp"].nic for j in jobs}.values())
    def complete(j):
        return len(j["got"]) == j["n"]
    def take(j):
        qp = j["qp"]
        while qp.inbox:
            pkt = qp.inbox.pop(0)
            if pkt["op"] == ROCE_ACK and is_nak(pkt["syn"]):
                j["nak"] = pkt["syn"]
            elif pkt["op"] in RESPONSES:
                i = (pkt["psn"] - j["first"]) & 0xffffff
                if i < j["n"]:
                    j["got"][i] = pkt["payload"]
    for attempt in range(tries):
        pending = [j for j in jobs if not complete(j)]
        for j in pending:
            j["got"], j["nak"] = {}, None
            j["qp"].inbox.clear()
            j["qp"].nic.link.send(j["qp"]._frame(ROCE_READ_REQUEST, j["first"], b"", (j["va"], j["rkey"], j["length"])))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for nic in nics:
                nic.poll(0.0)
            for j in pending:
                take(j)
            if all(complete(j) or j["nak"] is not None for j in pending):
                break
            if len(nics) == 1:
                nics[0].poll(min(0.05, max(0.0, end - time.monotonic())))
            else:
                nics[0].link.wait(0.0005)
        failed = [j for j in jobs if j["nak"] not in (None, ROCE_NAK_SEQUENCE)]
        if failed:
            for j in jobs:
                j["qp"].psn = (j["first"] + (j["n"] if complete(j) else 1)) & 0xffffff
            raise RemoteError(f"READ NAK 0x{failed[0]['nak']:02x}")
        if all(complete(j) for j in jobs):
            for j in jobs:
                j["qp"].psn = (j["first"] + j["n"]) & 0xffffff
            return [b"".join(j["got"][i] for i in range(j["n"]))[:j["length"]] for j in jobs]
        for j in jobs:
            if not complete(j):
                j["qp"].retransmits += 1
        time.sleep(min(2.0, 0.2*(attempt + 1)))
    raise TimeoutError("READ not answered.")

def stripes(length, lanes, align):
    """(offset, length) of the parts of a READ cut over ``lanes`` queue pairs: equal parts, multiples
    of ``align`` bytes but the last one; fewer parts than lanes when the READ is short."""
    part = -(-(-(-length // lanes)) // align)*align
    return [(o, min(part, length - o)) for o in range(0, length, part)] if length else [(0, 0)]

# Pool client --------------------------------------------------------------------------------------

class Path:
    """A port of the card to one memory server: its queue pair and its connection exchange.

    ``lanes``: queue pairs to this memory server (1: as before). With several, a ``get`` of
    ``stripe_min`` bytes or more is cut in as many READs, run together (``read_many``) and put
    back in order. ``nics``: more ports cabled to the same memory server; the lanes go round them
    (lane ``i`` on port ``i`` modulo the ports), so the parts of a READ cross different cables."""
    def __init__(self, nic, address, tenant, lanes=1, nics=(), align=128, stripe_min=None):
        self.nic     = nic
        self.nics    = [nic] + list(nics)
        self.lanes   = lanes
        self.align   = align
        self.stripe_min = 2*align if stripe_min is None else stripe_min
        self.address = address
        self.tenant  = tenant
        self.ctl     = None
        self.qp      = None
        self.qps     = []
        self.striped = 0   # Gets cut over the lanes.

    def connect(self, timeout=30.0):
        self.ctl = Client(self.address, timeout=timeout)
        self.qps = []
        for lane in range(self.lanes):
            nic = self.nics[lane % len(self.nics)]
            qp  = nic.create_qp()
            r = self.ctl.request(op="connect", tenant=self.tenant, qpn=qp.qpn, psn=qp.psn,
                mac=nic.mac, ip=nic.ip, sport=qp.sport)
            if not r["ok"]:
                raise ConnectionError(r["error"])
            qp.connect(r["qpn"], r["mac"], r["ip"], r["pmtu"])
            self.qps.append(qp)
            if lane == 0:
                first = r
        self.qp = self.qps[0]
        return first

    def disconnect(self):
        """The queue pairs given back to the memory server."""
        for qp in self.qps:
            self.ctl.request(op="disconnect", tenant=self.tenant, qpn=qp.dqpn)
        self.qps, self.qp = [], None

    def request(self, **message):
        r = self.ctl.request(tenant=self.tenant, **message)
        if not r["ok"]:
            raise KeyError(r["error"])
        return r

    def put(self, key, value):
        a = self.request(op="alloc", key=key, length=len(value))
        self.qp.write(a["va"], a["rkey"], value)
        self.request(op="commit", key=key, version=a["version"])
        return a

    def get(self, key):
        l = self.request(op="lookup", key=key)
        if len(self.qps) == 1 or l["length"] < self.stripe_min:
            return self.qp.read(l["va"], l["rkey"], l["length"])
        parts = stripes(l["length"], len(self.qps), self.align)
        self.striped += 1
        return b"".join(read_many([(qp, l["va"] + o, l["rkey"], n) for qp, (o, n) in zip(self.qps, parts)]))

class PoolClient:
    """``paths[0]``: primary memory server, ``paths[1]``: backup."""
    FAILURES = (TimeoutError, ConnectionError, OSError, KeyError, RemoteError)

    def __init__(self, paths, hold_down=30.0):
        self.paths = paths
        self.hold_down = hold_down
        self.down_until = [0.0]*len(paths) # A path that failed is skipped for ``hold_down`` s.
        self.failovers = 0

    def _up(self, i):
        return time.monotonic() >= self.down_until[i]

    def _failed(self, i):
        self.down_until[i] = time.monotonic() + self.hold_down

    def connect(self):
        for p in self.paths:
            p.connect()

    def put(self, key, value):
        """Writes ``value`` (a multiple of 4 bytes) on every memory server that answers; returns
        the indices of the paths that have it."""
        held = []
        for i, p in enumerate(self.paths):
            if not self._up(i):
                continue
            try:
                p.put(key, value)
                held.append(i)
            except self.FAILURES:
                self._failed(i)
        if not held:
            raise ConnectionError(f"No memory server took {key!r}.")
        return held

    def get(self, key):
        """(value, index of the path that gave it)."""
        for i, p in enumerate(self.paths):
            if not self._up(i):
                continue
            try:
                return p.get(key), i
            except KeyError:
                pass # Not on this one (written while it was down): the next one may have it.
            except self.FAILURES:
                self._failed(i)
            self.failovers += 1
        raise KeyError(key)

    def reconnect(self, i):
        """Path ``i`` again (its memory server back): a new queue pair."""
        self.paths[i].connect()
        self.down_until[i] = 0.0
