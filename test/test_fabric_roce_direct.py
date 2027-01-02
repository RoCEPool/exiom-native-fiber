#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Direct READ path of the RoCE target (exiom/roce_direct.py): the answers (the same frames as the
general path, exiom/roce_wide.py), the requests it must not answer, and its latency in cycles.
"""

import unittest

from migen import *

from litex.gen import *

from exiom.roce        import *
from exiom.wide        import *
from exiom.roce_direct import *

from test.test_fabric_roce      import roce_packet, parse_packet, pattern, MAC, IP, HOST_MAC, HOST_IP, HOST_QPN, SPORT, QPN
from test.test_fabric_roce_wide import WideDUT, configure, local
from test.fabric_sim            import run_simulation

VA    = 0x7f00_1234_0000
RKEY  = 0x00c0ff01          # Region 1 (its low bits).
PSN   = 0x123456
LINES = 1024
BASE  = 128                 # First DRAM line of the region.

class DirectDUT(LiteXModule):
    def __init__(self, dw=64, latency=16, pmtu=4096):
        self.wmem = WideMemory(LINES, dw=dw, ports=1, latency=latency)
        self.roce = FabricRoCEDirect(self.wmem.ports[0], mac=MAC, ip=IP, dw=dw, qpn_base=QPN, qps=2, mrs=4, pmtu=pmtu)

def setup(dut, data, length=None, psn=PSN):
    """Queue pair 0 for the host, region 1 on the lines from BASE holding ``data``."""
    roce, dw = dut.roce, dut.roce.dw
    for i in range(0, len(data), dw):
        yield dut.wmem.mem[BASE + i//dw].eq(int.from_bytes(data[i:i + dw].ljust(dw, b"\0"), "little"))
    for name, value in dict(index=0, valid=1, dqpn=HOST_QPN, mac=HOST_MAC, ip=HOST_IP, sport=SPORT, epsn=psn, pd=0).items():
        yield getattr(roce.qp_cfg, name).eq(value)
    yield roce.qp_cfg.we.eq(1)
    yield
    yield roce.qp_cfg.we.eq(0)
    for name, value in dict(index=1, valid=1, rkey=RKEY, va=VA, length=length or len(data), access=1, pd=0, line=BASE).items():
        yield getattr(roce.mr_cfg, name).eq(value)
    yield roce.mr_cfg.we.eq(1)
    yield
    yield roce.mr_cfg.we.eq(0)
    yield roce.source.ready.eq(1)
    for _ in range(4):
        yield

def request(roce, frame, wait=400, marks=None):
    """A frame in, the answer out (None: none in ``wait`` cycles). ``marks``: cycles, counted from
    the cycle of the first beat of the request."""
    dw = roce.dw
    out, c = [], 0
    def watch():
        if (yield roce.source.valid):
            out.append(((yield roce.source.data), (yield roce.source.last), (yield roce.source.bytes)))
            if marks is not None:
                marks.setdefault("first_out", c)
                marks["last_out"] = c
    for data, last, n in frame_beats(frame, dw):
        yield roce.sink.data.eq(data)
        yield roce.sink.bytes.eq(n)
        yield roce.sink.valid.eq(1)
        yield roce.sink.last.eq(last)
        yield
        yield from watch()
        c += 1
    yield roce.sink.valid.eq(0)
    yield roce.sink.last.eq(0)
    while c < wait and not (out and out[-1][1]):
        yield
        yield from watch()
        c += 1
    if not out:
        return None
    frame = []
    for data, last, n in out:
        frame += list(data.to_bytes(dw, "little")[:n if last else dw])
    return frame

class TestFabricRoCEDirect(unittest.TestCase):
    def read(self, dw, length, latency=16):
        dut   = DirectDUT(dw=dw, latency=latency)
        data  = pattern(4096, salt=3)
        marks = {}
        res   = {}
        def generator():
            yield from setup(dut, data)
            f = yield from request(dut.roce, roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA + 256, RKEY, length), ackreq=1), marks=marks)
            res["frame"] = f
            res["reads"] = (yield dut.roce.reads)
        run_simulation(dut, generator())
        p = parse_packet(res["frame"])   # IP checksum, lengths, ICRC.
        self.assertEqual(p["op"], ROCE_READ_RESP_ONLY)
        self.assertEqual((p["psn"], p["syn"], p["msn"], p["dqpn"]), (PSN, ROCE_SYN_ACK, 1, HOST_QPN))
        self.assertEqual(bytes(p["payload"]), data[256:256 + length])
        self.assertEqual(res["reads"], 1)
        return marks

    def test_read(self):
        for dw in (64, 128):
            for length in (dw, 1024, 4096 - 256):
                self.read(dw, length)

    def test_latency(self):
        # Last beat out, in cycles from the first beat in: the memory's latency, the beats of the
        # response, and a fixed part (the request, the ICRC of the response).
        for dw, length, bound in [(64, 64, 28), (64, 1024, 43), (128, 128, 27)]:
            m = self.read(dw, length)
            print(f"\n[direct] READ {length} B, {dw}-byte beats: first beat out at {m['first_out']}, last at {m['last_out']}")
            self.assertLessEqual(m["last_out"], bound)
        # A cycle of the memory is a cycle of the answer.
        self.assertEqual(self.read(64, 64, latency=24)["last_out"] - self.read(64, 64, latency=16)["last_out"], 8)

    def test_same_as_wide(self):
        # The general path (FabricRoCEWide), same request, same memory contents: the same frame.
        data = pattern(4096, salt=5)
        got  = {}
        for length in (64, 512):
            rq = roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA + 1024, RKEY, length), ackreq=1)
            direct = DirectDUT()
            def generator():
                yield from setup(direct, data)
                got["direct"] = yield from request(direct.roce, rq)
            run_simulation(direct, generator())
            wide = WideDUT()
            def generator():
                for i in range(0, 4096, 64):
                    yield wide.wmem.mem[i//64].eq(int.from_bytes(data[i:i + 64], "little"))
                yield from configure(wide, [local(0)], psn=PSN)
                # The region of the general path, with this test's R_Key and address.
                for name, value in dict(index=0, valid=1, rkey=RKEY, va=VA, length=4096, access=1, base=0, pd=0).items():
                    yield getattr(wide.roce.mr_cfg, name).eq(value)
                yield wide.roce.mr_cfg.we.eq(1)
                yield
                yield wide.roce.mr_cfg.we.eq(0)
                yield wide.roce.source.ready.eq(1)
                yield
                got["wide"] = yield from request(wide.roce, rq)
            run_simulation(wide, generator())
            self.assertIsNotNone(got["direct"])
            self.assertEqual(got["direct"], got["wide"])

    def test_not_answered(self):
        # Bad ICRC, unknown R_Key, out of the region, PSN not expected, write access only asked by
        # a WRITE: no answer, nothing changed; then the request again, good: answered.
        dut  = DirectDUT()
        data = pattern(1024, salt=7)
        res  = {}
        good = roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA, RKEY, 128), ackreq=1)
        bad_icrc = list(good); bad_icrc[-1] ^= 0x10
        cases = [
            bad_icrc,
            roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA, RKEY ^ 0x100, 128)),
            roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA + 1024 - 64, RKEY, 128)),
            roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA - 64, RKEY, 128)),
            roce_packet(ROCE_READ_REQUEST, PSN + 1, reth=(VA, RKEY, 128)),
            roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA, RKEY, 128), dqpn=QPN + 1),
            roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA + 4, RKEY, 128)),
            roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA, RKEY, 128), dst_ip=IP + 1),
        ]
        def generator():
            yield from setup(dut, data)
            for f in cases:
                self.assertIsNone((yield from request(dut.roce, f, wait=120)))
                self.assertEqual((yield dut.roce.idle), 1)
            res["counts"] = ((yield dut.roce.icrc_errors), (yield dut.roce.rejected), (yield dut.roce.reads))
            # A frame that is not a READ request (a WRITE): not taken.
            self.assertIsNone((yield from request(dut.roce, roce_packet(ROCE_WRITE_ONLY, PSN, payload=bytes(64), reth=(VA, RKEY, 64)), wait=60)))
            res["others"] = (yield dut.roce.others)
            for k in range(2):
                f = yield from request(dut.roce, roce_packet(ROCE_READ_REQUEST, PSN + k, reth=(VA + 64*k, RKEY, 128)))
                p = parse_packet(f)
                self.assertEqual((p["psn"], p["msn"]), (PSN + k, k + 1))
                self.assertEqual(bytes(p["payload"]), data[64*k:64*k + 128])
        run_simulation(dut, generator())
        self.assertEqual(res["counts"], (1, 7, 0))
        self.assertEqual(res["others"], 1)

if __name__ == "__main__":
    unittest.main()
