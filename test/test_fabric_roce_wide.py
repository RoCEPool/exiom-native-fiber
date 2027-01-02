#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
RoCE target with the wide data path (exiom/roce_wide.py): 64-byte beats, local pages in the DRAM
of the memory server (wide port), pages of other nodes through the fabric.

The requester is the model of test_fabric_roce.py (go-back-N, timeouts, losses), its frames cut
in beats. Checked: writes and reads of one and several packets through the page table, aligned
(one line per cycle) and not (word path), local and remote pages, losses, errors, misses; and the
throughput: a stream of 4 KiB WRITE packets and a 256 KiB READ, in beats per cycle.
"""

import os
import random
import time
import unittest

from migen import *

from litex.gen import *

from exiom.fabric   import *
from exiom.topology import *
from exiom.pool     import *
from exiom.roce     import *
from exiom.wide     import *
from exiom.roce_wide import *

from test.test_fabric_network import DUT
from test.test_fabric_roce    import (roce_packet, parse_packet, Message, Requester, pattern, MAC, IP,
    HOST_MAC, HOST_IP, HOST_QPN, SPORT, QPN, RKEY, RO_RKEY, VA)
from test.fabric_sim          import run_simulation

WINDOW_BITS = 16            # 256 KiB per node (the DRAM of node 0: 4096 lines of 64 bytes).
def lines_of(dw):
    return 1 << (WINDOW_BITS - log2_int(dw//4))
PSN         = 0x123456

def local(word):
    return pool_address(0, word, WINDOW_BITS)

def remote(word):
    return pool_address(1, word, WINDOW_BITS)

class WideDUT(DUT):
    def __init__(self, pmtu=4096, page_bits=12, latency=16, slots=4, dw=64, qps=2):
        DUT.__init__(self, two_tier(2), size=1024)
        self.pool = FabricPool(self.nodes[0], window_bits=WINDOW_BITS, chunk=16, busy_wait=16)
        self.wmem = WideMemory(lines_of(dw), dw=dw, ports=2, latency=latency)
        self.roce = FabricRoCEWide(self.wmem.ports[0], self.pool, node_id=0, window_bits=WINDOW_BITS,
            mac=MAC, ip=IP, dw=dw, qpn_base=QPN, qps=qps, mrs=4, pt_entries=128, page_bits=page_bits,
            pmtu=pmtu, cnp_interval=2000, slots=slots)
        self.page = 1 << page_bits

def configure(dut, frames, length=None, resident=None, psn=PSN):
    """Queue pair 0 for the host; region RKEY (read, write) and RO_RKEY (read only) on ``frames``
    (global word addresses of the pages, in the order of the region)."""
    roce = dut.roce
    for name, value in dict(index=0, valid=1, dqpn=HOST_QPN, mac=HOST_MAC, ip=HOST_IP, sport=SPORT,
                            epsn=psn, pd=0).items():
        yield getattr(roce.qp_cfg, name).eq(value)
    yield roce.qp_cfg.we.eq(1)
    yield
    yield roce.qp_cfg.we.eq(0)
    for i, frame in enumerate(frames):
        yield roce.pt_cfg.adr.eq(i)
        yield roce.pt_cfg.dat.eq(frame)
        yield roce.pt_cfg.resident.eq(1 if resident is None else resident[i])
        yield roce.pt_cfg.we.eq(1)
        yield
    yield roce.pt_cfg.we.eq(0)
    length = length or dut.page*len(frames)
    for index, (rkey, access) in enumerate([(RKEY, 3), (RO_RKEY, 1)]):
        for name, value in dict(index=index, valid=1, rkey=rkey, va=VA, length=length, access=access,
                                base=0, pd=0).items():
            yield getattr(roce.mr_cfg, name).eq(value)
        yield roce.mr_cfg.we.eq(1)
        yield
    yield roce.mr_cfg.we.eq(0)
    yield

def region_bytes(dut, frames, offset, length):
    """Bytes of the region (local frames: the DRAM lines; remote: the memory of node 1)."""
    data = bytearray()
    for o in range(offset, offset + length, 4):
        page, rest = divmod(o, dut.page)
        g = frames[page] + rest//4
        node, word = g >> WINDOW_BITS, g & (2**WINDOW_BITS - 1)
        if node == 0:
            per = dut.roce.dw//4
            value = (yield dut.wmem.mem[word//per])
            data += ((value >> (32*(word % per))) & 0xffffffff).to_bytes(4, "little")
        else:
            data += (yield dut.mems[node].mem[word]).to_bytes(4, "little")
    return bytes(data)

class Stats:
    def __init__(self):
        self.cycles = 0
        self.rx_beats = 0
        self.tx_beats = 0
        self.first_tx = None
        self.last_tx  = None

def exchange(test, dut, requester, max_cycles=200000, ready=None, gap=0, stats=None):
    """The requester against the target, beats in and out, until all its messages are done."""
    sink, source = dut.roce.sink, dut.roce.source
    dw = dut.roce.dw
    out   = []   # Beats of the frame being sent.
    frame = []   # Bytes of the frame being received.
    ready_now = 0
    since = gap
    rng = random.Random(7)
    stats = stats or Stats()
    for cycle in range(max_cycles):
        if ready_now and (yield source.valid):
            data, last, n = (yield source.data), (yield source.last), (yield source.bytes)
            stats.tx_beats += 1
            stats.first_tx = cycle if stats.first_tx is None else stats.first_tx
            stats.last_tx  = cycle
            frame += list(data.to_bytes(dw, "little")[:n if last else dw])
            if last:
                requester.receive(frame)
                frame = []
        ready_now = 1 if ready is None else int(rng.random() < ready)
        yield source.ready.eq(ready_now)
        since += 1
        while not out and since >= gap:
            f, more = requester.next_frame()
            if not more:
                break
            since = 0
            if f is not None:
                out = frame_beats(f, dw)
        if out:
            data, last, n = out.pop(0)
            yield sink.data.eq(data)
            yield sink.bytes.eq(n)
            yield sink.valid.eq(1)
            yield sink.last.eq(last)
            stats.rx_beats += 1
        else:
            yield sink.valid.eq(0)
            yield sink.last.eq(0)
        requester.tick()
        stats.cycles = cycle + 1
        if requester.done() and not out and not frame:
            break
        yield
    else:
        raise TimeoutError(f"Requester not done: {requester.una}/{len(requester.packets)} completed.")
    yield sink.valid.eq(0)
    yield sink.last.eq(0)
    yield source.ready.eq(1)
    for _ in range(40):
        yield
    return stats

# Tests --------------------------------------------------------------------------------------------

class TestFabricRoCEWide(unittest.TestCase):
    def test_write_read_local(self):
        # 4 KiB pages in the DRAM of the memory server, in another order than in the region:
        # aligned packets one line per cycle, others through the word path.
        dut = WideDUT()
        frames = [local(w) for w in (3*1024, 0, 2*1024, 1*1024)]
        data = pattern(4*4096, salt=1)
        small = pattern(40, salt=2)
        messages = [
            Message("write", VA, data),                        # 4 packets.
            Message("read",  VA, length=4*4096),               # 4 responses.
            Message("write", VA + 4096 - 20, small),           # Not aligned, over two pages.
            Message("read",  VA + 4096 - 20, length=40),
            Message("read",  VA + 8192, length=4096 + 64),     # Aligned, two responses.
            Message("read",  VA, length=0),
        ]
        expected = bytearray(data)
        expected[4096 - 20:4096 + 20] = small
        def generator():
            yield from configure(dut, frames)
            requester = Requester(messages, timeout=20000, window=8, pmtu=4096)
            yield from exchange(self, dut, requester)
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            self.assertEqual(bytes(messages[1].got), data)
            self.assertEqual(bytes(messages[3].got), small)
            self.assertEqual(bytes(messages[4].got), bytes(expected[8192:8192 + 4096 + 64]))
            self.assertEqual(bytes(messages[5].got), b"")
            self.assertEqual((yield from region_bytes(dut, frames, 0, 4*4096)), bytes(expected))
            self.assertGreater((yield dut.roce.fast_lines), 4*64 + 4*64)
            self.assertGreater((yield dut.roce.slow_words), 0)
            for counter in ["icrc_errors", "ignored", "qp_drops", "misses"]:
                self.assertEqual((yield getattr(dut.roce, counter)), 0, counter)
        run_simulation(dut, generator())

    def test_write_waits_for_mover(self):
        # READ responses fill the mover's jobs (the network takes their beats slowly), then
        # WRITEs come: a WRITE waits for room for its job, and must hand it its first beat still.
        dut = WideDUT()
        frames = [local(w) for w in (0, 1024, 2*1024, 3*1024)]
        a, b = pattern(4096, salt=13), pattern(4096, salt=14)
        # More READ payload than the lines FIFO holds (16 KiB at 64-byte lines): the mover waits for
        # the network, its jobs fill up.
        messages = [Message("read", VA + 8192, length=8192) for _ in range(4)]
        messages += [Message("write", VA, a), Message("write", VA + 4096, b), Message("read", VA, length=8192)]
        def generator():
            yield from configure(dut, frames)
            requester = Requester(messages, timeout=40000, window=16, pmtu=4096)
            yield from exchange(self, dut, requester, ready=0.1)
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            self.assertEqual((yield from region_bytes(dut, frames, 0, 8192)), a + b)
            self.assertEqual(bytes(messages[-1].got), a + b)
        run_simulation(dut, generator())

    def test_remote_pages(self):
        # 256-byte pages, some here, some in node 1: the remote ones through the fabric.
        dut = WideDUT(pmtu=256, page_bits=8)
        frames = [local(0), remote(64), local(4*16), remote(0)]
        data = pattern(4*256, salt=3)
        messages = [Message("write", VA, data), Message("read", VA, length=4*256),
                    Message("read", VA + 200, length=120)]
        def generator():
            yield from configure(dut, frames)
            requester = Requester(messages, timeout=40000, pmtu=256)
            yield from exchange(self, dut, requester, max_cycles=400000)
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            self.assertEqual(bytes(messages[1].got), data)
            self.assertEqual(bytes(messages[2].got), data[200:320])
            self.assertEqual((yield from region_bytes(dut, frames, 0, 4*256)), data)
            self.assertGreater((yield dut.roce.fast_lines), 0)
            self.assertGreater((yield dut.roce.slow_words), 0)
        run_simulation(dut, generator())

    def test_loss_and_errors(self):
        dut = WideDUT(pmtu=1024, page_bits=12)
        frames = [local(0), local(1024)]
        data = pattern(4096, salt=4)
        def generator():
            yield from configure(dut, frames)
            messages = [Message("write", VA, data), Message("read", VA, length=4096)]
            # Lost: write packet 1, the second read response, an ACK.
            requester = Requester(messages, drop_tx=[1], drop_rx=[2, 5], timeout=3000, pmtu=1024)
            yield from exchange(self, dut, requester)
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            self.assertEqual(bytes(messages[1].got), data)
            self.assertGreaterEqual(requester.retransmits, 2)
            psn = (PSN + 4 + 4) & 0xffffff
            messages = [
                Message("write", VA, pattern(8), rkey=0x1),
                Message("read",  VA + 2*4096 - 4, length=8),
                Message("write", VA, pattern(8), rkey=RO_RKEY),
                Message("raw",   VA, b"\0"*4, opcode=0x04),
                Message("read",  VA, length=8, rkey=RO_RKEY),
            ]
            requester = Requester(messages, psn=psn, window=1, pmtu=1024)
            yield from exchange(self, dut, requester)
            self.assertEqual([m.result for m in messages], [ROCE_NAK_ACCESS, ROCE_NAK_ACCESS,
                ROCE_NAK_ACCESS, ROCE_NAK_INVALID, ROCE_SYN_ACK])
            self.assertEqual(bytes(messages[4].got), data[:8])
            # Bad ICRC, unknown queue pair: dropped.
            sink = dut.roce.sink
            frames_in = [roce_packet(ROCE_READ_REQUEST, psn + 5, reth=(VA, RKEY, 4)),
                         roce_packet(ROCE_READ_REQUEST, psn + 5, reth=(VA, RKEY, 4), dqpn=QPN + 1)]
            frames_in[0][60] ^= 1
            for f in frames_in:
                for d, last, n in frame_beats(f, 64):
                    yield sink.data.eq(d); yield sink.bytes.eq(n); yield sink.last.eq(last); yield sink.valid.eq(1)
                    yield
                yield sink.valid.eq(0)
                for _ in range(10):
                    yield
            for _ in range(200):
                self.assertEqual((yield dut.roce.source.valid), 0)
                yield
            self.assertEqual((yield dut.roce.icrc_errors), 1)
            self.assertEqual((yield dut.roce.qp_drops), 1)
        run_simulation(dut, generator())

    def test_misses(self):
        # A page not resident: the packet is dropped and the entry given; once resident the
        # requester's retransmission goes through.
        dut = WideDUT(pmtu=4096, page_bits=12)
        frames = [local(0), local(1024)]
        data = pattern(8192, salt=5)
        state = dict(done=False, served=[])
        def requester_side():
            yield from configure(dut, frames, resident=[1, 0])
            messages = [Message("write", VA, data), Message("read", VA, length=8192)]
            requester = Requester(messages, timeout=3000, pmtu=4096)
            yield from exchange(self, dut, requester)
            state["done"] = True
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            self.assertEqual(bytes(messages[1].got), data)
            self.assertGreaterEqual((yield dut.roce.misses), 1)
            self.assertEqual(state["served"], [1])
        def host_side():
            miss = dut.roce.miss
            while not state["done"]:
                if (yield miss.valid):
                    entry = (yield miss.entry)
                    yield miss.ready.eq(1)
                    yield
                    yield miss.ready.eq(0)
                    if entry not in state["served"]:
                        state["served"].append(entry)
                        yield dut.roce.pt_cfg.adr.eq(entry)
                        yield dut.roce.pt_cfg.dat.eq(frames[entry])
                        yield dut.roce.pt_cfg.resident.eq(1)
                        yield dut.roce.pt_cfg.we.eq(1)
                        yield
                        yield dut.roce.pt_cfg.we.eq(0)
                yield
        run_simulation(dut, [requester_side(), host_side()])

    def test_many_queue_pairs(self):
        # 64 queue pairs, 12 of them used at once (the first, the last, and across the table):
        # each its own requester, PSN and place in the region; a WRITE then a READ on each, the
        # requests of all in back to back, the answers to each its own. Then a queue pair
        # configured again (another requester, another PSN): its counters start again.
        self.many_queue_pairs(64, [0, 1, 5, 17, 30, 31, 32, 33, 47, 62, 63, 40])

    def test_many_queue_pairs_256(self):
        # Past 64, the next queue pair to answer is found in one more cycle.
        self.many_queue_pairs(256, [0, 5, 17, 15, 16, 32, 33, 64, 128, 200, 254, 255])

    def many_queue_pairs(self, qps, used):
        dut    = WideDUT(qps=qps)
        frames = [local(1024*i) for i in range(4)]
        psn0   = {k: (0x100000 + 0x1111*k) & 0xffffff for k in used}
        data   = {k: pattern(256, salt=k) for k in used}
        def set_qp(k, dqpn, psn):
            for name, value in dict(index=k, valid=1, dqpn=dqpn, mac=HOST_MAC, ip=HOST_IP, sport=SPORT, epsn=psn, pd=0).items():
                yield getattr(dut.roce.qp_cfg, name).eq(value)
            yield dut.roce.qp_cfg.we.eq(1)
            yield
            yield dut.roce.qp_cfg.we.eq(0)
        def run(requests, answers):
            """Frames in back to back; the packets out until ``answers`` of them."""
            roce, dw = dut.roce, dut.roce.dw
            beats = [b for f in requests for b in frame_beats(f, dw)]
            out, frame = [], []
            for _ in range(20000):
                if beats:
                    d, last, n = beats.pop(0)
                    yield roce.sink.data.eq(d); yield roce.sink.bytes.eq(n); yield roce.sink.valid.eq(1); yield roce.sink.last.eq(last)
                else:
                    yield roce.sink.valid.eq(0); yield roce.sink.last.eq(0)
                yield
                if (yield roce.source.valid):
                    d, last, n = (yield roce.source.data), (yield roce.source.last), (yield roce.source.bytes)
                    frame += list(d.to_bytes(dw, "little")[:n if last else dw])
                    if last:
                        out.append(parse_packet(frame))
                        frame = []
                        if len(out) == answers:
                            break
            self.assertEqual(len(out), answers)
            return out
        def generator():
            yield from configure(dut, frames)
            for k in used:
                yield from set_qp(k, 0x500 + k, psn0[k])
            yield dut.roce.source.ready.eq(1)
            yield
            # Four WRITEs at a time (the receive slots), then all the READs (a context each).
            for i in range(0, len(used), 4):
                group = used[i:i + 4]
                acks = yield from run([roce_packet(ROCE_WRITE_ONLY, psn0[k], payload=data[k], reth=(VA + 256*used.index(k), RKEY, 256),
                    ackreq=1, dqpn=QPN + k) for k in group], len(group))
                self.assertEqual(sorted((p["dqpn"], p["op"], p["syn"], p["psn"], p["msn"]) for p in acks),
                    sorted((0x500 + k, ROCE_ACK, ROCE_SYN_ACK, psn0[k], 1) for k in group))
            for i in range(0, len(used), 4):
                group = used[i:i + 4]
                rsp = yield from run([roce_packet(ROCE_READ_REQUEST, psn0[k] + 1, reth=(VA + 256*used.index(k), RKEY, 256),
                    dqpn=QPN + k) for k in group], len(group))
                for p in rsp:
                    k = p["dqpn"] - 0x500
                    self.assertIn(k, group)
                    self.assertEqual((p["op"], p["psn"], p["msn"]), (ROCE_READ_RESP_ONLY, psn0[k] + 1, 2))
                    self.assertEqual(bytes(p["payload"]), data[k])
            # A packet for a queue pair not configured, and one ahead of its queue pair's PSN.
            before = (yield dut.roce.qp_drops)
            nak = yield from run([roce_packet(ROCE_READ_REQUEST, 0, reth=(VA, RKEY, 64), dqpn=QPN + 2),
                                  roce_packet(ROCE_READ_REQUEST, psn0[17] + 5, reth=(VA, RKEY, 64), dqpn=QPN + 17)], 1)
            self.assertEqual((yield dut.roce.qp_drops), before + 1)
            self.assertEqual((nak[0]["dqpn"], nak[0]["syn"], nak[0]["psn"], nak[0]["msn"]), (0x500 + 17, ROCE_NAK_SEQUENCE, psn0[17] + 2, 2))
            # Queue pair 33 to another requester: its PSN, its MSN from 0; its neighbours as they were.
            yield from set_qp(33, 0x777, 0x000042)
            rsp = yield from run([roce_packet(ROCE_READ_REQUEST, 0x000042, reth=(VA + 256*used.index(5), RKEY, 256), dqpn=QPN + 33),
                                  roce_packet(ROCE_READ_REQUEST, psn0[32] + 2, reth=(VA + 256*used.index(32), RKEY, 256), dqpn=QPN + 32)], 2)
            got = {p["dqpn"]: p for p in rsp}
            self.assertEqual((got[0x777]["psn"], got[0x777]["msn"], bytes(got[0x777]["payload"])), (0x000042, 1, data[5]))
            self.assertEqual((got[0x500 + 32]["psn"], got[0x500 + 32]["msn"], bytes(got[0x500 + 32]["payload"])), (psn0[32] + 2, 3, data[32]))
            for counter in ["icrc_errors", "ignored", "busy_drops", "misses"]:
                self.assertEqual((yield getattr(dut.roce, counter)), 0, counter)
        run_simulation(dut, generator())

    def throughput(self, kind, pmtu=4096, packets=64, dw=64, rounds=1):
        dut = WideDUT(pmtu=pmtu, page_bits=12, dw=dw)
        pages = packets*pmtu//4096
        frames = [local(1024*((i*5) % 64)) for i in range(pages)]
        data = pattern(packets*pmtu, salt=6)
        result = {}
        def generator():
            yield from configure(dut, frames)
            if kind == "write":
                # ``rounds`` times over the region, back to back.
                messages = [Message("write", VA, data) for _ in range(rounds)]
                requester = Requester(messages, timeout=10**6, window=packets*rounds, pmtu=pmtu)
            else:
                # Data in place first (the DRAM directly), then one READ of all of it.
                for i in range(pages):
                    base = (frames[i] & (2**WINDOW_BITS - 1))//(dw//4)
                    for l in range(4096//dw):
                        chunk = data[4096*i + dw*l:4096*i + dw*(l + 1)]
                        yield dut.wmem.mem[base + l].eq(int.from_bytes(chunk, "little"))
                messages = [Message("read", VA, length=len(data))]
                requester = Requester(messages, timeout=10**6, pmtu=pmtu)
            t0 = time.time()
            stats = yield from exchange(self, dut, requester, max_cycles=200000*rounds)
            result["wall"] = time.time() - t0
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            if kind == "read":
                self.assertEqual(bytes(messages[0].got), data)
            else:
                self.assertEqual((yield from region_bytes(dut, frames, 0, 4096)), data[:4096])
            result["stats"] = stats
            result["drops"] = (yield dut.roce.busy_drops)
            result["stalls"] = (yield dut.roce.tx_stalls)
        run_simulation(dut, generator())
        return result

    def test_throughput_write(self):
        # 64 WRITE packets of 4 KiB back to back (one beat per cycle in): the target takes them
        # all, as fast as they come.
        r = self.throughput("write")
        s = r["stats"]
        frame_beats_ = (4096 + ROCE_HEADER_RETH + 4 + 63)//64
        expected = 64*frame_beats_ - 2   # RETH only on the first packet.
        self.assertEqual(r["drops"], 0)
        busy = s.rx_beats/s.cycles
        print(f"\n[wide] WRITE 256 KiB: {s.rx_beats} beats in, {s.cycles} cycles, {busy:.3f} beats/cycle,"
              f" {64*4096/s.cycles:.1f} payload bytes/cycle ({r['wall']:.0f} s)")
        self.assertGreaterEqual(s.rx_beats, expected - 64)
        self.assertGreater(busy, 0.95)

    def test_throughput_write_long(self):
        # 1 MiB of WRITE packets back to back (4 times over the region): no backlog builds up.
        r = self.throughput("write", rounds=4)
        s = r["stats"]
        self.assertEqual(r["drops"], 0)
        busy = s.rx_beats/s.cycles
        print(f"\n[wide] WRITE 1 MiB: {s.rx_beats} beats in, {s.cycles} cycles, {busy:.3f} beats/cycle,"
              f" {4*64*4096/s.cycles:.1f} payload bytes/cycle ({r['wall']:.0f} s)")
        self.assertGreater(busy, 0.99)

    def test_throughput_read_128(self):
        # 1024-bit data path (128 bytes per cycle: 200 Gb/s at 195 MHz).
        r = self.throughput("read", dw=128)
        s = r["stats"]
        span = s.last_tx - s.first_tx + 1
        busy = s.tx_beats/span
        print(f"\n[wide] READ 256 KiB, 128-byte beats: {s.tx_beats} beats out in {span} cycles, {busy:.3f}"
              f" beats/cycle, {64*4096/span:.1f} payload bytes/cycle ({r['wall']:.0f} s)")
        self.assertGreater(busy, 0.95)

    def test_throughput_write_128(self):
        r = self.throughput("write", dw=128)
        s = r["stats"]
        self.assertEqual(r["drops"], 0)
        busy = s.rx_beats/s.cycles
        print(f"\n[wide] WRITE 256 KiB, 128-byte beats: {s.rx_beats} beats in, {s.cycles} cycles, {busy:.3f}"
              f" beats/cycle, {64*4096/s.cycles:.1f} payload bytes/cycle ({r['wall']:.0f} s)")
        self.assertGreater(busy, 0.95)

    def test_throughput_read(self):
        # One READ of 256 KiB: 64 responses of 4 KiB from the DRAM to the network.
        r = self.throughput("read")
        s = r["stats"]
        span = s.last_tx - s.first_tx + 1
        busy = s.tx_beats/span
        print(f"\n[wide] READ 256 KiB: {s.tx_beats} beats out in {span} cycles, {busy:.3f} beats/cycle,"
              f" {64*4096/span:.1f} payload bytes/cycle, {r['stalls']} stalls ({r['wall']:.0f} s)")
        self.assertGreater(busy, 0.95)

if __name__ == "__main__":
    unittest.main()
