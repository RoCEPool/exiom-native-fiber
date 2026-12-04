#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Host channel with the wide data path: the RoCE target with 64-byte beats (exiom/roce_wide.py) and
the wide DMA of the card (exiom/host.py), the DRAM of the memory server shared by both (two ports),
the host memory in lines behind a PCIe-like latency.

Checked: pages moved by the DMA one line per cycle (and the rate of a long transfer); the memory
tiers (misses, evictions, write backs) driven through the registers, the pages moved by the wide
DMA, while the network card writes and reads through the wide target.
"""

import time
import unittest

from migen import *

from litex.gen import *

from exiom.fabric    import *
from exiom.topology  import *
from exiom.pool      import *
from exiom.roce      import *
from exiom.wide      import *
from exiom.roce_wide import *
from exiom.host      import *
from exiom.tier      import *

from test.test_fabric_network import DUT
from test.test_fabric_roce    import Message, Requester, pattern, MAC, IP, VA, RKEY, HOST_QPN, HOST_MAC, HOST_IP, SPORT, QPN
from test.test_fabric_roce_wide import exchange, local, lines_of, WINDOW_BITS
from test.test_fabric_tier    import with_host
from test.fabric_sim          import run_simulation

HOST_LINES = 2048           # 128 KiB of host memory.
BUFFER     = 0x400          # Bounce buffer of the driver, host words (line aligned).
PAGE       = 4096
FRAMES     = [local(1024*i) for i in range(4)]
PSN        = 0x200000

class WideHostDUT(DUT):
    def __init__(self, pcie_latency=100):
        DUT.__init__(self, two_tier(2), size=1024)
        self.pool    = FabricPool(self.nodes[0], window_bits=WINDOW_BITS, chunk=16, busy_wait=16)
        self.arbiter = PoolArbiter(self.pool, ports=2)
        self.wmem    = WideMemory(lines_of(64), dw=64, ports=2, latency=16)
        self.hostmem = WideMemory(HOST_LINES, dw=64, ports=1, latency=pcie_latency)
        self.roce    = FabricRoCEWide(self.wmem.ports[0], self.arbiter.ports[0], node_id=0,
            window_bits=WINDOW_BITS, mac=MAC, ip=IP, qpn_base=QPN, qps=2, mrs=4, pt_entries=32,
            page_bits=12, pmtu=4096)
        self.card    = FabricHost(self.roce, self.arbiter.ports[1], wide_mem=self.wmem.ports[1],
            wide_host=self.hostmem.ports[0], node_id=0, window_bits=WINDOW_BITS)
        # The word path of the DMA (not used here): a host memory of words, never answered.
        self.comb += self.card.host.cmd.ready.eq(0)
        self.dma_wide = self.card.fsm.ongoing("WIDE")

class WideCPU:
    """The CPU of the host: words of the host memory in lines."""
    def __init__(self, mem):
        self.mem = mem
    def read(self, word):
        return ((yield self.mem[word//16]) >> (32*(word % 16))) & 0xffffffff
    def write(self, word, value):
        line = (yield self.mem[word//16])
        shift = 32*(word % 16)
        line = (line & ~(0xffffffff << shift)) | (value << shift)
        yield self.mem[word//16].eq(line)
        yield

def driver(dut):
    return CardDriver(dut.card.bus, WideCPU(dut.hostmem.mem), BUFFER)

def dram_bytes(dut, frame, length):
    base = (frame & (2**WINDOW_BITS - 1))//16
    data = bytearray()
    for l in range(length//64):
        data += (yield dut.wmem.mem[base + l]).to_bytes(64, "little")
    return bytes(data)

class TestFabricHostWide(unittest.TestCase):
    def test_wide_dma(self):
        dut = WideHostDUT()
        def generator():
            d = driver(dut)
            page = pattern(PAGE, salt=1)
            yield from d.write_frame(FRAMES[2], page)
            self.assertEqual((yield from dram_bytes(dut, FRAMES[2], PAGE)), page)
            self.assertEqual((yield from d.read_frame(FRAMES[2], PAGE)), page)
            # Rate of 64 KiB each way.
            words = 65536//4
            lines = 65536//64
            for direction, name in [(DMA_TO_HOST, "DRAM -> host"), (DMA_TO_FABRIC, "host -> DRAM")]:
                for reg, value in [(REG_DMA_HOST_LO, 0), (REG_DMA_HOST_HI, 0), (REG_DMA_GADR_LO, FRAMES[0]),
                                   (REG_DMA_GADR_HI, 0), (REG_DMA_WORDS, words), (REG_DMA_DIR, direction)]:
                    yield from dut.card.bus.write(reg, value)
                yield from dut.card.bus.write(REG_DMA_START, 1)
                cycles = 0
                while not cycles or (yield dut.dma_wide):
                    cycles += (yield dut.dma_wide)
                    yield
                status = yield from dut.card.bus.read(REG_DMA_STATUS)
                done = yield from dut.card.bus.read(REG_DMA_DONE)
                self.assertEqual(((status >> 4) & 0xf, done), (FABRIC_OK, words))
                print(f"\n[wide] DMA 64 KiB {name}: {cycles} cycles for {lines} lines "
                      f"({lines/cycles:.2f} lines/cycle, PCIe latency 100 cycles)")
                self.assertGreater(lines/cycles, 0.85)
        run_simulation(dut, generator())

    def test_dma_queue(self):
        """Transfers queued: in order, the reads of one while the one before is written (the PCIe
        latency paid once), one direction at a time, refused when not whole lines."""
        dut = WideHostDUT(pcie_latency=200)
        def generator():
            d = driver(dut)
            pages = [pattern(PAGE, salt=10 + i) for i in range(4)]
            for i, page in enumerate(pages):
                for line in range(PAGE//64):
                    yield dut.hostmem.mem[BUFFER//16 + i*PAGE//64 + line].eq(
                        int.from_bytes(page[64*line:64*(line + 1)], "little"))
            self.assertEqual((yield from d.dma_free()), 8)
            # Four pages to the DRAM, then two back to the host (the other way: after them).
            for i in range(4):
                ok = yield from d.dma_queue(BUFFER + i*PAGE//4, FRAMES[i], PAGE//4, DMA_TO_FABRIC)
                self.assertTrue(ok)
            for i in range(2):
                ok = yield from d.dma_queue(BUFFER + (4 + i)*PAGE//4, FRAMES[3 - i], PAGE//4, DMA_TO_HOST)
                self.assertTrue(ok)
            # Not whole lines: refused.
            self.assertFalse((yield from d.dma_queue(BUFFER + 1, FRAMES[0], PAGE//4, DMA_TO_FABRIC)))
            cycles = 0
            done4 = None
            while (yield from d.dma_completed()) < 6:
                cycles += 1
                if done4 is None and (yield from d.dma_completed()) >= 4:
                    done4 = cycles
                yield
            for i in range(4):
                self.assertEqual((yield from dram_bytes(dut, FRAMES[i], PAGE)), pages[i])
            for i in range(2):
                got = bytearray()
                for line in range(PAGE//64):
                    got += (yield dut.hostmem.mem[BUFFER//16 + (4 + i)*PAGE//64 + line]).to_bytes(64, "little")
                self.assertEqual(bytes(got), pages[3 - i])
            self.assertEqual((yield from d.dma_free()), 8)
            self.assertEqual((yield from d.dma_completed()), 6)
            self.assertEqual(((yield from dut.card.bus.read(REG_DMA_QINFO)) >> 8), 1)
            # The legacy register: through the queue, done in its turn.
            status, done = yield from d.dma(BUFFER, FRAMES[1], PAGE//4, DMA_TO_HOST)
            self.assertEqual((status, done), (FABRIC_OK, PAGE//4))
            self.assertEqual((yield from d.dma_completed()), 7)
            print(f"\n[wide] 4 pages queued to the DRAM in about {done4} polls (PCIe latency 200 cycles, "
                  f"256 lines)")
        run_simulation(dut, generator())

    def test_tiers_through_the_card(self):
        # 8 pages of 4 KiB on 4 frames of the DRAM: misses, evictions, write backs by the wide
        # DMA while the network card writes and reads 32 KiB.
        dut = WideHostDUT()
        nvme, journal = NVMeStore(PAGE), Journal()
        server = MemoryServer(driver(dut), FRAMES, PAGE, 32, journal, nvme, qpn_base=QPN)
        data = pattern(8*PAGE, salt=2)
        messages = [Message("write", VA, data), Message("read", VA, length=8*PAGE)]
        def generator():
            yield from server.region(0, RKEY, VA, 8*PAGE, access=3)
            yield from server.connect(0, HOST_QPN, HOST_MAC, HOST_IP, SPORT, PSN)
            requester = Requester(messages, psn=PSN, timeout=6000, pmtu=4096)
            yield from with_host(server, exchange(self, dut, requester, max_cycles=400000))
            for m in messages:
                self.assertEqual(m.result, ROCE_SYN_ACK)
            self.assertEqual(bytes(messages[1].got), data)
            self.assertGreaterEqual(server.evictions, 4)
            self.assertGreaterEqual(server.writebacks, 4)
            self.assertGreater((yield dut.roce.fast_lines), 0)
            yield from server.flush()
            for entry in range(8):
                page = nvme.pages.get(entry)
                if entry in server.resident:
                    page = yield from dram_bytes(dut, server.resident[entry], PAGE)
                self.assertEqual(page, data[entry*PAGE:(entry + 1)*PAGE], entry)
        run_simulation(dut, generator())

if __name__ == "__main__":
    unittest.main()
