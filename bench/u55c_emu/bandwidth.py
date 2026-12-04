#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Bandwidth of the U55C card, cycle by cycle: both 100G ports at line rate into the card's gateware
(``card.U55CCard``: EthPorts, the 128-byte RoCE target, the HBM model, the host's registers), the
time of the simulation counted in cycles of the card's clocks and given in the time of the card:

- ``sys``: 195.3125 MHz (128 bytes per cycle: 200 Gb/s), the target.
- ``eth0``, ``eth1``: 322.265625 MHz, the CMACs' 512-bit sides. A port gives the frames it receives
  as beats one per cycle, with the time of 100 Gb/s on the wire between frames (the frame, its FCS,
  preamble and gap: 24 bytes); and takes the frames the card sends at that rate too.

The requesters are the GPU servers' RoCE cards, modelled: ``qps`` queue pairs per port, each with
messages of ``msg_kib`` KiB (WRITE: ``pmtu`` packets, an ACK asked every ``ack_every`` packets and
at the end of a message, ``window`` packets in flight; READ: ``reads`` requests in flight),
retransmission from the oldest packet not acknowledged on a sequence NAK or after ``timeout_us``.

Cases: ``write``, ``read``, ``mixed`` (half the queue pairs of each port write, half read). With
``miss_ratio`` > 0, that fraction of the region's pages is not in the HBM at any time (accesses
uniform over the region): the host model brings a page in ``miss_us`` after its miss is reported
(the read of the NVMe), by a DMA of the card from the host memory to the HBM (``FabricHost``,
through the PCIe model; with ``--no-miss-dma``: the page table alone, its data already in the HBM),
then takes another one out, as the memory tier does.

Memories (``--memory``): ``ideal`` (``WideMemory``: a command a cycle per port, a fixed latency) or
``real`` (the card's AXI adapters, ``exiom.wide_axi.WideAXI``, and the models of the HBM and the
PCIe behind them, ``models.py``: ``--hbm-channels`` pseudo-channels (32: the 16 GB), their AXI
ports at ``--hbm-mhz`` (250 by default; the HBM IP takes 225 to 450), refresh, turnarounds, rows; the PCIe at 250 MHz with ``--pcie-us`` of latency, ``--pcie-tags`` reads in
flight, 13 GB/s each way).

Reported (JSON): goodput (payload bytes completed per second of card time, over the measurement
window, after ``warmup_us``), per port and per direction; message latency (p50, p90, p99, max);
the target's and the ports' counters (drops, NAKs, duplicates, misses, stalls); retransmissions;
the occupancy of the ports' receive buffers (mean, max); errors (payload compared: READ data with
what is in the HBM, WRITE data in the HBM at the end).
"""

import os
import sys
import json
import time
import zlib
import random
import argparse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from migen import *

from exiom.roce import (ROCE_PORT, ROCE_ICRC_SEED, ROCE_ICRC_MASKED, ROCE_WRITE_FIRST, ROCE_WRITE_MIDDLE,
    ROCE_WRITE_LAST, ROCE_WRITE_ONLY, ROCE_READ_REQUEST, ROCE_READ_RESP_FIRST, ROCE_READ_RESP_MID,
    ROCE_READ_RESP_LAST, ROCE_READ_RESP_ONLY, ROCE_ACK, ROCE_NAK_SEQUENCE)
from exiom.wide import frame_beats
from exiom.tier import CardDriver
from exiom.host import DMA_TO_FABRIC

from bench.u55c_emu.card     import U55CCard
from bench.u55c_emu.emulator import LineCPU

F_SYS   = 195.3125e6
F_ETH   = 322.265625e6
SIM     = {"sys": 33, "eth0": 20, "eth1": 20}   # Periods in the simulation: the ratio of 5.12 ns to 3.103 ns.
LINE    = 100e9/8                               # Bytes per second of one port.
WIRE    = 24                                    # FCS, preamble, inter-frame gap.
NS_SYS  = 1e9/F_SYS
NS_ETH  = 1e9/F_ETH

CARD_MAC = 0x02000000e710
CARD_IP  = 0x0a0000fe
RKEY     = 0x00c0ffee
VA       = 0x7f0000000000
QPN_BASE = 0x100
READ_OPS = (ROCE_READ_RESP_FIRST, ROCE_READ_RESP_MID, ROCE_READ_RESP_LAST, ROCE_READ_RESP_ONLY)

# Frames -------------------------------------------------------------------------------------------

def icrc(frame):
    """ICRC (bytes, as sent) of a frame without it: exiom.roce.roce_icrc, through zlib."""
    b = bytearray(frame[14:])
    for i in ROCE_ICRC_MASKED:
        if 14 <= i < len(frame):
            b[i - 14] = 0xff
    return zlib.crc32(bytes(b), ROCE_ICRC_SEED ^ 0xffffffff).to_bytes(4, "little")

def ip_checksum(h):
    s = sum(int.from_bytes(h[i:i + 2], "big") for i in range(0, len(h), 2))
    while s >> 16:
        s = (s & 0xffff) + (s >> 16)
    return (~s) & 0xffff

def roce_frame(dmac, smac, dip, sip, sport, dqpn, opcode, psn, payload=b"", reth=None, ackreq=0):
    bth = bytes([opcode, 0]) + b"\xff\xff\x00" + dqpn.to_bytes(3, "big") + bytes([ackreq << 7]) + \
          (psn & 0xffffff).to_bytes(3, "big")
    ext = b"" if reth is None else reth[0].to_bytes(8, "big") + reth[1].to_bytes(4, "big") + reth[2].to_bytes(4, "big")
    ulen = 8 + len(bth) + len(ext) + len(payload) + 4
    iph = bytearray(bytes([0x45, 2]) + (20 + ulen).to_bytes(2, "big") + bytes(2) + b"\x40\x00" + bytes([64, 17, 0, 0]) +
                    sip.to_bytes(4, "big") + dip.to_bytes(4, "big"))
    iph[10:12] = ip_checksum(bytes(iph)).to_bytes(2, "big")
    udp = sport.to_bytes(2, "big") + ROCE_PORT.to_bytes(2, "big") + ulen.to_bytes(2, "big") + bytes(2)
    f = dmac.to_bytes(6, "big") + smac.to_bytes(6, "big") + b"\x08\x00" + bytes(iph) + udp + bth + ext + payload
    return f + icrc(f)

def parse(frame):
    if len(frame) < 58 or frame[12:14] != b"\x08\x00":
        return None
    end = 14 + int.from_bytes(frame[16:18], "big")
    frame = frame[:end]
    p = dict(op=frame[42], dqpn=int.from_bytes(frame[47:50], "big"), psn=int.from_bytes(frame[51:54], "big"),
             icrc_ok=frame[-4:] == icrc(frame[:-4]))
    body = frame[54:-4]
    if p["op"] in (ROCE_ACK, ROCE_READ_RESP_FIRST, ROCE_READ_RESP_LAST, ROCE_READ_RESP_ONLY):
        p["syn"] = body[0]
        body = body[4:]
    p["payload"] = body
    return p

def after(a, b):   # PSN a at or after b.
    return ((a - b) & 0xffffff) < 0x800000

def pattern(tag, n):
    r = random.Random(tag)
    return r.randbytes(n) if hasattr(r, "randbytes") else bytes(r.getrandbits(8) for _ in range(n))

# Requesters ---------------------------------------------------------------------------------------

class QueuePair:
    """A requester's RC queue pair on one port (a model of a GPU server's RoCE card)."""
    def __init__(self, bench, port, index, kind, offsets):
        self.b, self.port, self.index, self.kind = bench, port, index, kind
        self.qpn  = 0x2000 + 16*port + index
        self.dqpn = QPN_BASE + index   # The target's queue pair (its index: card-wide).
        self.mac  = 0x020000aa0000 + port
        self.ip   = 0x0a000010 + port
        self.sport = 0xc000 + self.qpn
        self.psn  = random.Random(self.qpn).randrange(1 << 24)
        self.epsn0 = self.psn
        self.offsets = offsets         # Message offsets in the region this queue pair uses (in turn).
        self.rng  = random.Random(1000 + self.qpn)
        self.sent = {}                 # psn -> (frame, message id)       (WRITE: not yet acknowledged)
        self.order = []                # PSNs not yet acknowledged, in order.
        self.una  = self.psn           # Oldest not acknowledged.
        self.next_send = None          # Retransmission point (PSN), or None.
        self.messages = {}             # id -> dict(start, end, bytes, ...)
        self.mid  = 0
        self.last_progress = 0.0
        self.retransmits = 0
        self.timeouts = 0
        self.naks_seen = 0
        self.reads = []                # READ: [message dict] in flight, in PSN order.
        self.read_errors = 0
        self.written = {}              # WRITE: offset -> payload of its last message.
        self.history = {}              # WRITE: offset -> [(message id, payload)] in completion order.
        self.sent_ids = {}             # WRITE: offset -> ids of every message sent there.

    # Messages.

    def _offset(self):
        if self.b.miss_ratio > 0:
            return self.rng.choice(self.offsets)
        o = self.offsets[self.mid % len(self.offsets)]
        return o

    def _new_write(self, now):
        b = self.b
        off = self._offset()
        data = pattern(f"{self.qpn}:{self.mid}", b.msg)
        n = b.msg//b.pmtu
        m = dict(id=self.mid, kind="write", start=now, bytes=b.msg, first=self.psn, last=(self.psn + n - 1) & 0xffffff,
                 offset=off, data=data)
        self.messages[self.mid] = m
        self.sent_ids.setdefault(off, []).append(self.mid)
        for i in range(n):
            if n == 1:
                op, reth = ROCE_WRITE_ONLY, (VA + off, RKEY, b.msg)
            elif i == 0:
                op, reth = ROCE_WRITE_FIRST, (VA + off, RKEY, b.msg)
            else:
                op, reth = (ROCE_WRITE_LAST if i == n - 1 else ROCE_WRITE_MIDDLE), None
            ack = int(i == n - 1 or (i + 1) % b.ack_every == 0)
            psn = (self.psn + i) & 0xffffff
            f = roce_frame(CARD_MAC, self.mac, CARD_IP, self.ip, self.sport, self.dqpn, op, psn,
                           data[i*b.pmtu:(i + 1)*b.pmtu], reth, ack)
            self.sent[psn] = (f, self.mid)
            self.order.append(psn)
        self.psn = (self.psn + n) & 0xffffff
        self.mid += 1

    def _new_read(self, now):
        b = self.b
        off = self._offset()
        n = b.msg//b.pmtu
        psn = self.psn
        m = dict(id=self.mid, kind="read", start=now, bytes=b.msg, first=psn, last=(psn + n - 1) & 0xffffff,
                 offset=off, got={}, sent_at=now)
        m["frame"] = roce_frame(CARD_MAC, self.mac, CARD_IP, self.ip, self.sport, self.dqpn, ROCE_READ_REQUEST,
                                psn, b"", (VA + off, RKEY, b.msg))
        self.messages[self.mid] = m
        self.reads.append(m)
        self.psn = (self.psn + n) & 0xffffff
        self.mid += 1
        return m["frame"]

    # The port asks for the next frame of this queue pair (or None).

    def next_frame(self, now):
        b = self.b
        if self.kind == "write":
            if self.next_send is not None:
                psn = self.next_send
                f, _ = self.sent[psn]
                i = self.order.index(psn)
                self.next_send = self.order[i + 1] if i + 1 < len(self.order) else None
                self.retransmits += 1
                return f
            if len(self.order) + b.msg//b.pmtu <= b.window and not b.stopping:
                if not hasattr(self, "_queue") or not self._queue:
                    self._new_write(now)
                    self._queue = self.order[-(b.msg//b.pmtu):]
            if getattr(self, "_queue", None):
                psn = self._queue.pop(0)
                return self.sent[psn][0]
            return None
        # READ.
        for m in self.reads:
            if m.get("resend"):
                m["resend"] = False
                m["sent_at"] = now
                self.retransmits += 1
                return m["frame"]
        if len(self.reads) < b.reads and not b.stopping:
            return self._new_read(now)
        return None

    def check_timeout(self, now):
        b = self.b
        if now - self.last_progress < b.timeout_ns:
            return
        if self.kind == "write" and self.order and self.next_send is None and not getattr(self, "_queue", None):
            self.timeouts += 1
            self.next_send = self.order[0]
            self.last_progress = now
        elif self.kind == "read" and self.reads:
            m = self.reads[0]
            if now - m["sent_at"] >= b.timeout_ns:
                self._reread(m, now)
                self.timeouts += 1

    def _reread(self, m, now):
        """READ again from the first response not received (a new request for the rest)."""
        b = self.b
        n = b.msg//b.pmtu
        k = 0
        while k in m["got"]:
            k += 1
        if k >= n:
            return
        psn = (m["first"] + k) & 0xffffff
        m["frame"] = roce_frame(CARD_MAC, self.mac, CARD_IP, self.ip, self.sport, self.dqpn, ROCE_READ_REQUEST,
                                psn, b"", (VA + m["offset"] + k*b.pmtu, RKEY, b.msg - k*b.pmtu))
        m["resend"] = True
        self.last_progress = now

    # Frames from the card.

    def receive(self, p, now):
        b = self.b
        if p["op"] == ROCE_ACK and (p["syn"] >> 5) == 3:
            self.naks_seen += 1
            if p["syn"] == ROCE_NAK_SEQUENCE:
                if self.kind == "write" and p["psn"] in self.sent:
                    self._acked_before(p["psn"], now)
                    self.next_send = p["psn"]
                    self._queue = []
                elif self.kind == "read":
                    for m in self.reads:
                        self._reread(m, now)
            else:
                b.errors.append(dict(qp=self.qpn, nak=p["syn"], psn=p["psn"]))
            return
        if p["op"] == ROCE_ACK and self.kind == "write":
            self._acked_through(p["psn"], now)
            return
        if p["op"] in READ_OPS and self.kind == "read":
            for m in self.reads:
                k = (p["psn"] - m["first"]) & 0xffffff
                if k < b.msg//b.pmtu:
                    if k not in m["got"]:
                        want = b.hbm_bytes(m["offset"] + k*b.pmtu, b.pmtu)
                        if p["payload"] != want:
                            self.read_errors += 1
                        m["got"][k] = len(p["payload"])
                        b.good_add(self.port, "read", now, len(p["payload"]))
                        self.last_progress = now
                        m["sent_at"] = now
                    break
            while self.reads and len(self.reads[0]["got"]) == b.msg//b.pmtu:
                m = self.reads.pop(0)
                self._done(m, now)

    def _acked_before(self, psn, now):   # Everything before psn is acknowledged.
        while self.order and self.order[0] != psn and not after(self.order[0], psn):
            self._ack_one(now)

    def _acked_through(self, psn, now):
        while self.order and after(psn, self.order[0]):
            self._ack_one(now)

    def _ack_one(self, now):
        psn = self.order.pop(0)
        f, mid = self.sent.pop(psn)
        self.b.good_add(self.port, "write", now, self.b.pmtu)
        if self.next_send == psn:
            self.next_send = self.order[0] if self.order else None
        if getattr(self, "_queue", None) and psn in self._queue:
            self._queue.remove(psn)
        self.last_progress = now
        m = self.messages[mid]
        if psn == m["last"]:
            self.written[m["offset"]] = m["data"]
            self.history.setdefault(m["offset"], []).append((m["id"], m["data"]))
            self._done(m, now)

    def _done(self, m, now):
        m["end"] = now
        self.b.completed.append((self.port, m["kind"], m["start"], now, m["bytes"]))
        del self.messages[m["id"]]

# Bench --------------------------------------------------------------------------------------------

class Bench:
    def __init__(self, case, qps=4, msg_kib=64, pmtu=4096, window=48, ack_every=8, reads=2, sim_us=150.0,
        warmup_us=30.0, timeout_us=40.0, miss_ratio=0.0, miss_us=2.0, hbm_kib=1024, slots=4, seed=1,
        memory="ideal", hbm_channels=32, pcie_tags=64, pcie_us=1.0, miss_dma=True, hbm_model=None, hbm_clock="hbm", hbm_mhz=250):
        self.case, self.pmtu, self.window, self.ack_every, self.reads = case, pmtu, window, ack_every, reads
        self.msg = msg_kib*1024
        self.sim_ns, self.warm_ns, self.timeout_ns = sim_us*1e3, warmup_us*1e3, timeout_us*1e3
        self.miss_ratio, self.miss_ns = miss_ratio, miss_us*1e3
        self.stopping = False
        self.memory, self.miss_dma = memory, miss_dma
        self.card = card = U55CCard(mac=CARD_MAC, ip=CARD_IP, hbm_bytes=hbm_kib*1024, qps=2*qps,
            pt_entries=hbm_kib//4, page_bits=12, pmtu=pmtu, slots=slots, memory=memory,
            hbm_channels=hbm_channels, pcie_tags=pcie_tags, hbm_model=hbm_model, hbm_clock=hbm_clock, hbm_mhz=hbm_mhz,
            pcie_model=dict(rd_latency=int(round(pcie_us*250))))
        card.roce_slots = slots
        self.mem_config = dict(memory=memory, miss_dma=miss_dma)
        if memory == "real":
            self.mem_config.update(hbm_channels=hbm_channels, hbm_mhz=card.hbm_mhz,
                hbm_model=card.hbm_model.p,
                pcie_mhz=250, pcie_model=card.pcie_model.p)
        self.driver = CardDriver(card.host.bus, LineCPU(card.host_view, card.dw), buffer=0)
        self.pages = hbm_kib//4
        self.region = self.pages*4096
        self.rng = random.Random(seed)
        self.completed, self.errors = [], []
        self.rx_level = [[], []]
        # Queue pairs: each its own part of the region (writes and reads apart).
        self.qps = [[], []]
        per = self.region//(2*qps)
        for port in range(2):
            for i in range(qps):
                index = port*qps + i
                kind = case if case in ("write", "read") else ("write" if i % 2 == 0 else "read")
                base = index*per
                offs = list(range(base, base + per - self.msg + 1, self.msg)) or [base]
                if self.miss_ratio > 0:
                    # Spread over the whole region (WRITE and READ apart: by halves), each queue pair
                    # its own offsets (one in every ``qps``), so that no two write the same place.
                    half = self.region//2
                    lo = 0 if kind == "write" else half
                    offs = list(range(lo, lo + half - self.msg + 1, self.msg))
                    mates = [k for k in range(2*qps) if (case if case in ("write", "read") else
                             ("write" if k % qps % 2 == 0 else "read")) == kind]
                    offs = offs[mates.index(index)::len(mates)] or offs[:1]
                self.qps[port].append(QueuePair(self, port, index, kind, offs))
        self.initial = pattern("hbm", self.region)   # What the HBM holds at the start.

    def good_add(self, port, kind, now, n):
        """Payload bytes completed (WRITE: acknowledged; READ: received) in the window."""
        if self.warm_ns <= now <= self.sim_ns:
            self.good[(port, kind)] = self.good.get((port, kind), 0) + n

    def hbm_bytes(self, offset, n):
        return self.initial[offset:offset + n]

    # Host: the configuration, then the misses.

    def host(self):
        d, card = self.driver, self.card
        for port in range(2):
            for q in self.qps[port]:
                yield from d.set_qp(q.dqpn - QPN_BASE, 1, q.qpn, q.mac, q.ip, q.sport, q.epsn0)
        out = set(self.rng.sample(range(self.pages), int(round(self.miss_ratio*self.pages))))
        for i in range(self.pages):
            yield from d.set_pt(i, card.frame(i), int(i not in out))
        yield from d.set_mr(0, 1, RKEY, VA, self.region, 3, 0)
        # The data the region holds at the start, straight into the HBM model.
        per = card.dw
        for line in range(self.region//per):
            yield from card.hbm_view.set(line, int.from_bytes(self.initial[line*per:(line + 1)*per], "little"))
        self.t0 = self.now_sys = 0
        self.ready = True
        pending  = []   # (due ns, entry): misses, their pages read from the NVMe.
        inflight = []   # (turn, entry, host page, ns): transfers of the DMA queue.
        slots    = list(range(card.host_bytes//card.page_bytes))   # Pages of the host buffer.
        queued   = 0
        cycle = 0
        while not self.done:
            yield
            cycle += 1
            now = self.eth_now
            if self.miss_ratio > 0 and cycle % 32 == 0:
                busy = {e for _, e in pending} | {e for _, e, _, _ in inflight}
                for entry in (yield from d.misses()):
                    if entry not in busy:
                        pending.append((now + self.miss_ns, entry))
                        self.miss_seen[entry] = now
                        busy.add(entry)
                for due, entry in list(pending):
                    if now < due:
                        continue
                    if self.miss_dma:
                        # The page from the NVMe in a page of the host memory (what the HBM frame
                        # held when it went out), then a transfer of the card's DMA queue into the
                        # HBM frame: several in flight.
                        if not slots or len(inflight) >= 8:
                            break
                        pending.remove((due, entry))
                        slot = slots.pop()
                        per = card.dw
                        lines = card.page_bytes//per
                        for k in range(lines):
                            v = yield from card.hbm_view.get(entry*lines + k)
                            yield from card.host_view.set(slot*lines + k, v)
                        ok = yield from d.dma_queue(slot*card.page_bytes//4, card.frame(entry), card.page_bytes//4,
                            DMA_TO_FABRIC)
                        if not ok:
                            self.errors.append(dict(dma_status="refused", entry=entry))
                            slots.append(slot)
                            continue
                        queued += 1
                        inflight.append((queued, entry, slot, self.eth_now))
                    else:
                        pending.remove((due, entry))
                        yield from self._page_in(entry, out)
                if inflight:
                    completed = yield from d.dma_completed()
                    while inflight and inflight[0][0] <= completed:
                        _, entry, slot, t0 = inflight.pop(0)
                        self.dma_ns.append(self.eth_now - t0)
                        slots.append(slot)
                        yield from self._page_in(entry, out)

    def _page_in(self, entry, out):
        """Page ``entry`` in (its data in its frame), another one out."""
        d, card = self.driver, self.card
        now = self.eth_now
        yield from d.set_pt(entry, card.frame(entry), 1)
        self.miss_service_ns.append(now - self.miss_seen.pop(entry, now))
        out.discard(entry)
        # Another page out: the same fraction stays out of the HBM.
        victim = self.rng.choice([i for i in range(self.pages) if i not in out])
        out.add(victim)
        yield from d.set_pt(victim, card.frame(victim), 0)
        self.evictions += 1

    # Ports.

    def port(self, i):
        rx, tx = self.card.eth.rx[i], self.card.eth.tx[i]
        per_cycle = LINE/F_ETH
        credit_rx = 0.0
        credit_tx = 0.0
        beats = []
        frame = bytearray()
        ready_now = 0
        rr = 0
        cycle = 0
        while not self.ready:
            yield
        while not self.done:
            now = cycle*NS_ETH
            if i == 0:
                self.eth_now = now
            # Card -> wire: the MAC takes beats while it has credit (100 Gb/s).
            if ready_now and (yield tx.valid):
                data, last, n = (yield tx.data), (yield tx.last), (yield tx.bytes)
                frame += data.to_bytes(64, "little")[:n if last else 64]
                credit_tx -= n if last else 64
                if last:
                    credit_tx -= WIRE
                    p = parse(bytes(frame))
                    frame = bytearray()
                    self.tx_frames[i] += 1
                    if p is None or not p["icrc_ok"]:
                        self.errors.append(dict(port=i, bad_frame=True))
                    else:
                        q = self.by_qpn.get(p["dqpn"])
                        if q is not None:
                            q.receive(p, now)
                            if p["op"] in READ_OPS and self.warm_ns <= now <= self.sim_ns:
                                self.tx_payload[i] += len(p["payload"])
            credit_tx = min(credit_tx + per_cycle, 128.0)
            ready_now = int(credit_tx > 0)
            yield tx.ready.eq(ready_now)
            # Wire -> card: a frame starts when the wire is free; its beats, one per cycle.
            credit_rx = min(credit_rx + per_cycle, per_cycle)
            if not beats and credit_rx >= 0:
                qs = self.qps[i]
                for k in range(len(qs)):
                    q = qs[(rr + k) % len(qs)]
                    q.check_timeout(now)
                    f = q.next_frame(now)
                    if f is not None:
                        rr = (rr + k + 1) % len(qs)
                        beats = frame_beats(f, 64)
                        credit_rx -= len(f) + WIRE
                        self.rx_frames[i] += 1
                        if self.warm_ns <= now <= self.sim_ns:
                            self.rx_bytes[i] += len(f) + WIRE
                        break
            if beats:
                data, last, n = beats.pop(0)
                yield rx.data.eq(data)
                yield rx.bytes.eq(n)
                yield rx.last.eq(last)
                yield rx.valid.eq(1)
            else:
                yield rx.valid.eq(0)
                yield rx.last.eq(0)
            # Occupancy of the port's receive buffer.
            if cycle % 8 == 0 and now >= self.warm_ns:
                self.rx_level[i].append((yield getattr(self.card.eth, f"rx_port{i}").pbuf.level))
            cycle += 1
            yield
            if now >= self.sim_ns:
                self.stopping = True
                if now >= self.sim_ns + 20e3:   # The last messages, up to 20 us more.
                    self.done = True

    # Run.

    def run(self):
        self.ready, self.done, self.eth_now, self.evictions = False, False, 0.0, 0
        self.miss_seen, self.miss_service_ns, self.dma_ns = {}, [], []
        self.by_qpn = {q.qpn: q for p in self.qps for q in p}
        self.rx_frames, self.tx_frames = [0, 0], [0, 0]
        self.rx_bytes, self.tx_payload = [0, 0], [0, 0]
        self.good = {}
        self.mismatch = []
        counters = {}
        lines = {}
        def sampler():
            # The card's own count of payload lines moved (written into and read from the HBM), at
            # the start and the end of the window: WRITE goodput without the lag of the ACKs.
            while self.eth_now < self.warm_ns:
                yield
            lines["start"] = (yield self.card.roce.fast_lines)
            cmd = self.card.hbm.ports[0].cmd
            w = 0
            while self.eth_now < self.sim_ns:
                # Lines written into the HBM by the target, cycle by cycle (the WRITE payload).
                if (yield cmd.valid) and (yield cmd.ready) and (yield cmd.we):
                    w += 1
                yield
            lines["end"] = (yield self.card.roce.fast_lines)
            lines["written"] = w
        def final():
            while not self.done:
                yield
            for _ in range(500):   # Writes still in the HBM's adapter.
                yield
            r = self.card.roce
            for name in ("rx_packets", "icrc_errors", "busy_drops", "qp_drops", "duplicates", "writes", "reads",
                         "acks", "naks", "misses", "tx_stalls", "fast_lines", "ignored"):
                counters[name] = (yield getattr(r, name))
            e = self.card.eth
            for name, sigs in (("port_rx_dropped", e.rx_dropped), ("port_rx_frames", e.rx_frames),
                               ("port_tx_frames", e.tx_frames)):
                counters[name] = []
                for k in range(2):
                    counters[name].append((yield sigs[k]))
            counters["port_misses"]     = (yield e.misses)
            # WRITE data in the HBM: the last message written at each offset.
            bad = 0
            per = self.card.dw
            for port in self.qps:
                for q in port:
                    # Offsets a message still in flight at the end has (maybe partly) written: not
                    # compared (what the HBM holds there is the newer data, partly).
                    busy = {m["offset"] for m in q.messages.values() if m["kind"] == "write"}
                    for off, data in q.written.items():
                        if off in busy:
                            continue
                        got = bytearray()
                        for line in range(off//per, (off + len(data))//per):
                            got += (yield from self.card.hbm_view.get(line)).to_bytes(per, "little")
                        if bytes(got) != data:
                            bad += 1
                            chunks = []
                            for c in range(len(data)//self.pmtu):
                                g = bytes(got[c*self.pmtu:(c + 1)*self.pmtu])
                                who = "last" if g == data[c*self.pmtu:(c + 1)*self.pmtu] else None
                                for mid, d in q.history.get(off, []):
                                    if who is None and g == d[c*self.pmtu:(c + 1)*self.pmtu]:
                                        who = f"msg{mid}"
                                if who is None:
                                    for mid in q.sent_ids.get(off, []):
                                        d = pattern(f"{q.qpn}:{mid}", self.msg)
                                        if g == d[c*self.pmtu:(c + 1)*self.pmtu]:
                                            who = f"sent{mid}"
                                if who is None and g == self.initial[off + c*self.pmtu:off + (c + 1)*self.pmtu]:
                                    who = "initial"
                                if who is None:
                                    for qq in (x for pp in self.qps for x in pp):
                                        for mid in range(qq.mid):
                                            d = pattern(f"{qq.qpn}:{mid}", self.msg)
                                            for cc in range(len(d)//self.pmtu):
                                                if g == d[cc*self.pmtu:(cc + 1)*self.pmtu]:
                                                    who = f"q{qq.qpn}m{mid}c{cc}"
                                                    break
                                            if who:
                                                break
                                        if who:
                                            break
                                if who is None:
                                    half = self.pmtu//2
                                    who = "?" + ("L" if g[:half] == data[c*self.pmtu:c*self.pmtu + half] else "") + \
                                          ("H" if g[half:] == data[c*self.pmtu + half:(c + 1)*self.pmtu] else "")
                                chunks.append(who)
                            self.mismatch.append(dict(qp=q.qpn, offset=off, last=q.history[off][-1][0],
                                in_flight=sorted(m["id"] for m in q.messages.values()), chunks=chunks))
            counters["write_data_errors"] = bad
        from test.fabric_sim import run_simulation
        t = time.time()
        gens = {"sys": [self.host(), final(), sampler()], "eth0": [self.port(0)], "eth1": [self.port(1)]}
        for domain, extra in self.card.generators().items():
            gens.setdefault(domain, []).extend(extra)
        run_simulation(self.card, gens, clocks=dict(SIM, **self.card.clocks(SIM["sys"])))
        counters["fast_lines_window"] = lines.get("end", 0) - lines.get("start", 0)
        counters["written_lines_window"] = lines.get("written", 0)
        return self.report(counters, time.time() - t)

    @staticmethod
    def pct(ns):
        xs = sorted(x/1e3 for x in ns)
        if not xs:
            return None
        pick = lambda q: round(xs[min(len(xs) - 1, int(q*len(xs)))], 2)
        return dict(n=len(xs), p50=pick(0.5), p90=pick(0.9), p99=pick(0.99), max=round(xs[-1], 2))

    def report(self, counters, wall):
        win = (self.sim_ns - self.warm_ns)
        def gbps(n):
            return round(n*8/win, 2)   # bytes per ns * 8 = Gb/s
        done = [c for c in self.completed if c[2] >= self.warm_ns and c[3] <= self.sim_ns]
        by = dict(self.good)
        # WRITE: the payload the card wrote into the HBM in the window (its lines, less those read).
        written = counters["written_lines_window"]*self.card.dw
        for port in range(2):
            by.pop((port, "write"), None)
        n_write = sum(1 for p in self.qps for q in p if q.kind == "write")
        if n_write:
            by[(0, "write")] = written*sum(q.kind == "write" for q in self.qps[0])//n_write
            by[(1, "write")] = written - by[(0, "write")]
        lat = {}
        for kind in ("write", "read"):
            xs = sorted((c[3] - c[2])/1e3 for c in done if c[1] == kind)
            if xs:
                pick = lambda q: round(xs[min(len(xs) - 1, int(q*len(xs)))], 2)
                lat[kind] = dict(messages=len(xs), p50_us=pick(0.5), p90_us=pick(0.9), p99_us=pick(0.99),
                                 max_us=round(xs[-1], 2))
        qps = [q for p in self.qps for q in p]
        total = sum(by.values())
        wire_in  = [gbps(n) for n in self.rx_bytes]
        r = dict(
            case=self.case, slots=self.card.roce_slots, reads_in_flight=self.reads, msg_kib=self.msg//1024, pmtu=self.pmtu, qps_per_port=len(self.qps[0]),
            miss_ratio=self.miss_ratio, miss_us=self.miss_ns/1e3, timeout_us=self.timeout_ns/1e3,
            window_us=round(win/1e3, 1),
            goodput_gbps=gbps(total),
            goodput_by=dict({f"port{p}_{k}": gbps(n) for (p, k), n in sorted(by.items())}),
            wire_in_gbps=wire_in, read_payload_out_gbps=[gbps(n) for n in self.tx_payload],
            latency=lat,
            retransmits=sum(q.retransmits for q in qps), timeouts=sum(q.timeouts for q in qps),
            naks_seen=sum(q.naks_seen for q in qps), evictions=self.evictions,
            rx_buffer_beats=[dict(mean=round(sum(l)/len(l), 1) if l else 0, max=max(l) if l else 0)
                             for l in self.rx_level],
            card=counters,
            errors=dict(read_data=sum(q.read_errors for q in qps), write_data=counters.get("write_data_errors"),
                        bad_frames=len([e for e in self.errors if e.get("bad_frame")]),
                        remote_naks=len([e for e in self.errors if "nak" in e]),
                        dma=len([e for e in self.errors if "dma_status" in e])),
            write_mismatch=self.mismatch[:6],
            memory_config=self.mem_config,
            miss_service_us=self.pct(self.miss_service_ns), dma_us=self.pct(self.dma_ns),
            models=dict(hbm=self.card.hbm_model.stats, pcie=self.card.pcie_model.stats) if self.memory == "real" else None,
            sim_wall_s=round(wall, 1),
        )
        return r

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--case", default="write", choices=("write", "read", "mixed"))
    p.add_argument("--qps", type=int, default=4, help="Queue pairs per port.")
    p.add_argument("--msg-kib", type=int, default=64)
    p.add_argument("--pmtu", type=int, default=4096)
    p.add_argument("--window", type=int, default=48, help="WRITE packets in flight per queue pair.")
    p.add_argument("--reads", type=int, default=2, help="READ requests in flight per queue pair.")
    p.add_argument("--sim-us", type=float, default=150.0)
    p.add_argument("--warmup-us", type=float, default=30.0)
    p.add_argument("--timeout-us", type=float, default=40.0)
    p.add_argument("--miss-ratio", type=float, default=0.0)
    p.add_argument("--miss-us", type=float, default=2.0)
    p.add_argument("--slots", type=int, default=4, help="Receive slots of the target.")
    p.add_argument("--memory", default="ideal", choices=("ideal", "real"))
    p.add_argument("--hbm-channels", type=int, default=32)
    p.add_argument("--hbm-clock", default="hbm", choices=("hbm", "sys"),
        help="AXI clock of the HBM ports: hbm (--hbm-mhz, a crossing per channel) or sys (195.3125 MHz; the IP refuses it).")
    p.add_argument("--hbm-mhz", type=float, default=250, help="AXI clock of the HBM (the IP takes 225 to 450).")
    p.add_argument("--pcie-tags", type=int, default=64)
    p.add_argument("--pcie-us", type=float, default=1.0)
    p.add_argument("--no-miss-dma", action="store_true", help="Misses served by the page table alone.")
    p.add_argument("--out", default=None, help="Append the result (JSON line) to this file.")
    a = p.parse_args()
    r = Bench(a.case, qps=a.qps, msg_kib=a.msg_kib, pmtu=a.pmtu, window=a.window, reads=a.reads, sim_us=a.sim_us,
              warmup_us=a.warmup_us, timeout_us=a.timeout_us, miss_ratio=a.miss_ratio, miss_us=a.miss_us, slots=a.slots,
              memory=a.memory, hbm_channels=a.hbm_channels, hbm_clock=a.hbm_clock, hbm_mhz=a.hbm_mhz, pcie_tags=a.pcie_tags, pcie_us=a.pcie_us,
              miss_dma=not a.no_miss_dma).run()
    line = json.dumps(r)
    print(line, flush=True)
    if a.out:
        with open(a.out, "a") as f:
            f.write(line + "\n")

if __name__ == "__main__":
    main()
