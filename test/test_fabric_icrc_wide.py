#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

import random
import unittest

from migen import *

from exiom.roce import roce_icrc
from exiom.wide import WideICRC, crc_tables, crc_matrices, frame_beats

def frame(rng, header, payload):
    """Frame bytes without the ICRC, IPv4 total length set (what the engine reads)."""
    f = bytearray(rng.randrange(256) for _ in range(header + payload))
    total = header + payload + 4 - 14
    f[16], f[17] = total >> 8, total & 0xff
    return bytes(f)

def run(dw, impl, frames, stall):
    dut = WideICRC(dw, impl)
    rng = random.Random(1)
    got = []

    def driver():
        for f in frames:
            beats = frame_beats(f + b"\0"*4, dw)
            for t, (data, last, nbytes) in enumerate(beats):
                while stall and rng.random() < 0.3:
                    yield dut.valid.eq(rng.random() < 0.5)
                    yield dut.advance.eq(0)
                    yield
                yield dut.valid.eq(1)
                yield dut.advance.eq(1)
                yield dut.first.eq(t == 0)
                yield dut.data.eq(data)
                yield dut.length.eq(len(f) + 4)
                yield
        yield dut.valid.eq(0)
        yield dut.advance.eq(0)
        for _ in range(8):
            yield

    def monitor():
        for _ in range(sum(len(f)//dw + 4 for f in frames)*4 + 64):
            if (yield dut.done):
                got.append((yield dut.icrc).to_bytes(4, "little"))
            yield

    run_simulation(dut, [driver(), monitor()])
    return got

class TestWideICRC(unittest.TestCase):
    def frames(self, dw, n):
        rng = random.Random(dw)
        sizes = [(54, 0), (58, 0), (54, 4), (54, 4096), (58, 1024)]
        sizes += [(rng.choice((54, 58)), 4*rng.randrange(0, 300)) for _ in range(n)]
        return [frame(rng, h, p) for h, p in sizes]

    def check(self, dw, impl, n, stall):
        frames = self.frames(dw, n)
        self.assertEqual(run(dw, impl, frames, stall), [bytes(roce_icrc(f)) for f in frames])

    def test_matrices(self):
        # The XOR form is the table form: same function on random registers and beats.
        rng = random.Random(0)
        for dw in (64, 128):
            (stab, dtab), (smat, dmat) = crc_tables(dw), crc_matrices(dw)
            for _ in range(20):
                crc, beat = rng.getrandbits(32), rng.getrandbits(8*dw)
                a = 0
                for k in range(4):
                    a ^= stab[k][(crc >> 8*k) & 0xff]
                for i in range(dw):
                    a ^= dtab[i][(beat >> 8*i) & 0xff]
                b = 0
                for bit in range(32):
                    v = sum((crc >> j) & 1 for j in smat[bit]) + sum((beat >> i) & 1 for i in dmat[bit])
                    b |= (v & 1) << bit
                self.assertEqual(a, b)

    def test_table_64(self):
        self.check(64, "table", 20, stall=True)

    def test_table_128(self):
        self.check(128, "table", 20, stall=True)

    def test_xor_64(self):
        self.check(64, "xor", 0, stall=True)

    def test_xor_128(self):
        self.check(128, "xor", 0, stall=False)

if __name__ == "__main__":
    unittest.main()
