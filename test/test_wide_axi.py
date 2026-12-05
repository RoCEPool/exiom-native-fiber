#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""``exiom.wide_axi.WideAXI`` against the models of the U55C's HBM and PCIe (``bench/u55c_emu/
models.py``): random reads and writes (partial ones too) on every port, lines read right after
they are written (the hazard of AXI: the HBM model serves reads before writes), answers checked
in order; the PCIe bridge's ``idle`` only once every write is in the host memory."""

import random
import unittest

from migen import *

from exiom.wide_axi import WideAXI
from bench.u55c_emu.models import HBMModel, PCIeModel

from test.fabric_sim import run_simulation

DW = 128

def drive(port, ops, rng, expect, done):
    """Commands ``ops`` (we, line, data, be) on ``port``; the reads' expected data in ``expect``."""
    cmd = port.cmd
    ref = {}
    full = (1 << 8*DW) - 1
    for we, line, data, be in ops:
        for _ in range(rng.choice([0, 0, 0, 1, 3])):
            yield
        yield cmd.valid.eq(1)
        yield cmd.we.eq(we)
        yield cmd.adr.eq(line)
        yield cmd.data.eq(data)
        yield cmd.be.eq(be)
        yield
        while not (yield cmd.ready):
            yield
        if we:
            mask = 0
            for i in range(DW):
                if (be >> i) & 1:
                    mask |= 0xff << 8*i
            ref[line] = (ref.get(line, 0) & ~mask & full) | (data & mask)
        else:
            expect.append((line, ref.get(line, 0)))
        yield cmd.valid.eq(0)
    done.append(True)

def collect(port, expect, errors, got, rng, slow):
    yield "passive"
    rsp = port.rsp
    while True:
        ready = rng.random() < 0.5 if slow else 1
        yield rsp.ready.eq(int(ready))
        yield
        if (yield rsp.valid) and (yield rsp.ready):
            data = (yield rsp.data)
            line, want = expect.pop(0) if expect else (None, None)
            if data != want:
                errors.append((line, hex(data)[:20], hex(want or 0)[:20]))
            got.append(line)

def ops_for(rng, lines, n, partial=True):
    """Writes and reads of a few lines, many read right after they are written."""
    ops = []
    for _ in range(n):
        line = rng.choice(lines)
        if rng.random() < 0.5:
            be = (1 << DW) - 1 if not partial or rng.random() < 0.7 else rng.getrandbits(DW)
            ops.append((1, line, rng.getrandbits(8*DW), be))
            if rng.random() < 0.6:
                ops.append((0, line, 0, 0))
        else:
            ops.append((0, line, 0, 0))
    return ops

class TestWideAXI(unittest.TestCase):
    def run_case(self, dut, model, domain, period, ports_lines, n=300, slow_port=None):
        rng = random.Random(7)
        errors, gens = [], []
        expects, gots, dones = [], [], []
        for i, lines in enumerate(ports_lines):
            expect, got, done = [], [], []
            expects.append(expect)
            gots.append(got)
            dones.append(done)
            ops = ops_for(random.Random(100 + i), lines, n)
            gens.append(drive(dut.ports[i], ops, random.Random(200 + i), expect, done))
            gens.append(collect(dut.ports[i], expect, errors, got, random.Random(300 + i), i == slow_port))
        def stop():
            while not (all(dones) and all(not e for e in expects)):
                yield
            for _ in range(2000):
                yield
        gens.append(stop())
        if domain == "sys":   # The AXI ports in sys: the model too.
            run_simulation(dut, {"sys": gens + [model.generator()]}, clocks={"sys": 33})
        else:
            run_simulation(dut, {"sys": gens, domain: [model.generator()]}, clocks={"sys": 33, domain: period})
        self.assertEqual(errors, [])
        for i in range(len(ports_lines)):
            self.assertEqual(expects[i], [])
            self.assertTrue(dones[i])
        return model.stats

    def test_hbm(self):
        store = {}
        dut = WideAXI(1024, dw=DW, ports=3, channels=4, axi_dw=256, version="axi3", cd="hbm")
        model = HBMModel(dut.axi, store, line_bytes=DW, refresh_interval=300, refresh_cycles=40)
        # Disjoint lines per port (each port's reads checked against its own writes).
        stats = self.run_case(dut, model, "hbm", 15, [list(range(0, 24)), list(range(64, 72)), [512, 513]],
            n=300, slow_port=2)
        self.assertGreater(stats["turnarounds"], 0)
        self.assertGreater(stats["refreshes"], 0)

    def test_hbm_sys_32(self):
        """All 32 pseudo-channels, the AXI ports in sys (no crossing)."""
        store = {}
        dut = WideAXI(4096, dw=DW, ports=3, channels=32, axi_dw=256, version="axi3", cd="sys", stride=1 << 29,
            cmd_depth=4, rsp_depth=4, max_reads=4, max_writes=8, wdat_depth=2)
        model = HBMModel(dut.axi, store, line_bytes=DW, rd_latency=24, b_latency=10, refresh_interval=300,
            refresh_cycles=30, turnaround=4, row_miss=3, base_mask=(1 << 29) - 1)
        self.run_case(dut, model, "sys", None, [list(range(0, 70)), list(range(1000, 1010)), [3000, 3033]],
            n=300, slow_port=2)
        self.assertGreater(model.stats["reads"], 0)

    def test_hbm_32(self):
        """All 32 pseudo-channels in their own clock (250 MHz: the HBM IP takes 225 to 450)."""
        store = {}
        dut = WideAXI(4096, dw=DW, ports=3, channels=32, axi_dw=256, version="axi3", cd="hbm", stride=1 << 29,
            cmd_depth=4, rsp_depth=4, max_reads=4, max_writes=8, wdat_depth=4, axi_regs=True, rsp_regs=True, chan_regs=True)
        model = HBMModel(dut.axi, store, line_bytes=DW, rd_latency=31, b_latency=13, refresh_interval=300,
            refresh_cycles=30, turnaround=4, row_miss=3, base_mask=(1 << 29) - 1)
        self.run_case(dut, model, "hbm", 26, [list(range(0, 70)), list(range(1000, 1010)), [3000, 3033]],
            n=300, slow_port=2)
        self.assertGreater(model.stats["reads"], 0)

    def test_pcie(self):
        store = {}
        dut = WideAXI(512, dw=DW, ports=1, channels=1, axi_dw=512, version="axi4", cd="pcie", hazards=True,
            max_reads=8, max_writes=32, rsp_depth=64, address_width=64, track_writes=True, axi_regs=True)
        model = PCIeModel(dut.axi[0], store, line_bytes=DW, rd_latency=60, tags=8)
        # The bridge takes a read before the data of an earlier write (AXI does not order them):
        # the hazard table holds it.
        self.run_case(dut, model, "pcie", 26, [list(range(0, 40))], n=200)
        self.assertLessEqual(model.stats["tags_max"], 8)

    def test_hbm_without_hazards_fails(self):
        """The test sees the hazard: without the table, reads served before the writes of their
        line answer the old data."""
        store = {}
        dut = WideAXI(1024, dw=DW, ports=1, channels=4, axi_dw=256, version="axi3", cd="hbm", hazards=False)
        model = HBMModel(dut.axi, store, line_bytes=DW)
        with self.assertRaises(AssertionError):
            self.run_case(dut, model, "hbm", 15, [list(range(0, 8))], n=200)

    def test_pcie_idle(self):
        """``idle`` falls with a write taken and rises only once it is in the host memory."""
        store = {}
        dut = WideAXI(64, dw=DW, ports=1, channels=1, axi_dw=512, version="axi4", cd="pcie", hazards=True,
            max_reads=8, max_writes=32, rsp_depth=64, address_width=64, track_writes=True)
        model = PCIeModel(dut.axi[0], store, line_bytes=DW, rd_latency=60, b_latency=80, tags=8)
        seen = {}
        def gen():
            cmd = dut.ports[0].cmd
            for line in range(8):
                yield cmd.valid.eq(1)
                yield cmd.we.eq(1)
                yield cmd.adr.eq(line)
                yield cmd.data.eq(line + 1)
                yield cmd.be.eq((1 << DW) - 1)
                yield
                while not (yield cmd.ready):
                    yield
            yield cmd.valid.eq(0)
            yield
            seen["idle_after_last"] = (yield dut.idle)
            n = 0
            while not (yield dut.idle):
                n += 1
                yield
            seen["wait"] = n
            seen["store"] = dict(store)
        run_simulation(dut, {"sys": [gen()], "pcie": [model.generator()]}, clocks={"sys": 33, "pcie": 26})
        self.assertEqual(seen["idle_after_last"], 0)
        self.assertGreater(seen["wait"], 20)
        self.assertEqual(seen["store"], {line: line + 1 for line in range(8)})

if __name__ == "__main__":
    unittest.main()
