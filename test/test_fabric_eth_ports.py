#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

import random
import unittest

from migen import *

from exiom.eth_ports import EthPorts
from exiom.wide import frame_beats

PDW, DW = 64, 128
# Clock ratios as in the device: sys (128 bytes at 195 MHz) against the MACs (64 bytes at
# 322 MHz, about 1.65 times faster); a MAC's frames come at most at 100 Gb/s: 64-byte beats about
# 60% of its cycles (``duty``), two ports a little under what sys takes.
CLOCKS = {"sys": 20, "eth0": 12, "eth1": 13}
DUTY = 0.6

def frame(rng, dst, src, length):
    return dst.to_bytes(6, "big") + src.to_bytes(6, "big") + bytes(rng.randrange(256) for _ in range(length - 12))

def beats_to_frame(beats):
    out = b""
    for data, nbytes in beats:
        out += data.to_bytes(DW, "little")[:nbytes]
    return out

class Harness:
    def __init__(self, dut, rng):
        self.dut, self.rng = dut, rng
        self.rx_got = []         # Frames to the target, in order, with gaps seen inside.
        self.tx_got = [[], []]   # Frames per port.
        self.gaps = 0
        self.done = False

    def mac_rx(self, i, frames, pause=0):
        """Port i's MAC: beats of a frame at 100 Gb/s (idle cycles between), no ready."""
        ep = self.dut.rx[i]
        for f in frames:
            for data, last, nbytes in frame_beats(f, PDW):
                while self.rng.random() > DUTY:
                    yield ep.valid.eq(0)
                    yield
                yield ep.valid.eq(1)
                yield ep.data.eq(data)
                yield ep.last.eq(last)
                yield ep.bytes.eq(nbytes)
                yield
            yield ep.valid.eq(0)
            for _ in range(pause):
                yield
        yield ep.valid.eq(0)

    def target(self, stall=None):
        """The target's sink: takes beats (``stall`` cycles: not ready)."""
        ep = self.dut.source
        cur, inside = [], False
        cycle = 0
        while not self.done:
            ready = not (stall and stall[0] <= cycle < stall[1])
            yield ep.ready.eq(ready)
            yield
            cycle += 1
            if ready and (yield ep.valid):
                data = (yield ep.data)
                cur.append((data, (yield ep.bytes) if (yield ep.last) else DW))
                inside = not (yield ep.last)
                if not inside:
                    self.rx_got.append(beats_to_frame(cur))
                    cur = []
            elif inside and ready:
                self.gaps += 1

    def target_tx(self, frames):
        ep = self.dut.sink
        for f in frames:
            for data, last, nbytes in frame_beats(f, DW):
                yield ep.valid.eq(1)
                yield ep.data.eq(data)
                yield ep.last.eq(last)
                yield ep.bytes.eq(nbytes)
                yield
                while not (yield ep.ready):
                    yield
        yield ep.valid.eq(0)

    def mac_tx(self, i, busy=0.0):
        ep = self.dut.tx[i]
        cur, inside = b"", False
        while not self.done:
            ready = self.rng.random() >= busy
            yield ep.ready.eq(ready)
            yield
            if (yield ep.valid) and ready:
                n = (yield ep.bytes) if (yield ep.last) else PDW
                cur += (yield ep.data).to_bytes(PDW, "little")[:n]
                inside = not (yield ep.last)
                if not inside:
                    self.tx_got[i].append(cur)
                    cur = b""
            elif inside and ready and not (yield ep.valid):
                self.gaps += 1

    def stop_after(self, cycles):
        for _ in range(cycles):
            yield
        self.done = True

class TestEthPorts(unittest.TestCase):
    def test_receive(self):
        # Two ports at once, frames of all sizes (one 64-byte beat up to 4 KiB + headers): all
        # frames to the target whole, in order per port, the beats of a frame without gaps.
        rng = random.Random(1)
        dut = EthPorts()
        h = Harness(dut, rng)
        sizes = [60, 64, 65, 127, 128, 129, 1024 + 62, 4096 + 62] + [rng.randrange(60, 4159) for _ in range(20)]
        f0 = [frame(rng, 0x02, 0xa0, s) for s in sizes]
        f1 = [frame(rng, 0x02, 0xb1, s) for s in reversed(sizes)]
        run_simulation(dut, {"sys": [h.target(), h.stop_after(2500)], "eth0": [h.mac_rx(0, f0)],
            "eth1": [h.mac_rx(1, f1)]}, clocks=CLOCKS)
        self.assertEqual(sorted(h.rx_got), sorted(f0 + f1))
        self.assertEqual([f for f in h.rx_got if f[11] == 0xa0], f0)
        self.assertEqual([f for f in h.rx_got if f[11] == 0xb1], f1)
        self.assertEqual(h.gaps, 0)

    def test_receive_full(self):
        # The target not ready a while: the port buffers fill, frames are dropped whole, the
        # ones taken arrive whole.
        rng = random.Random(2)
        dut = EthPorts(rx_depth=128)
        h = Harness(dut, rng)
        f0 = [frame(rng, 0x02, 0xa0, 4096 + 62) for _ in range(12)]
        run_simulation(dut, {"sys": [h.target(stall=(0, 400)), h.stop_after(3000)],
            "eth0": [h.mac_rx(0, f0)], "eth1": []}, clocks=CLOCKS)
        self.assertTrue(0 < len(h.rx_got) < len(f0))
        for f in h.rx_got:
            self.assertIn(f, f0)
        self.assertEqual(h.rx_got, [f for f in f0 if f in h.rx_got])

    def test_transmit(self):
        # Addresses learned from the frames received: frames to 0xa0 go out port 0, to 0xb1
        # port 1, unknown ones port 0; whole, without gaps, the MACs not always ready.
        rng = random.Random(3)
        dut = EthPorts()
        h = Harness(dut, rng)
        learn0 = [frame(rng, 0x02, 0xa0, 64)]
        learn1 = [frame(rng, 0x02, 0xb1, 64)]
        tx = [frame(rng, rng.choice((0xa0, 0xb1, 0xcc)), 0x02, rng.randrange(60, 4159)) for _ in range(24)]

        def later(gen, cycles):
            for _ in range(cycles):
                yield
            yield from gen

        run_simulation(dut, {"sys": [h.target(), later(h.target_tx(tx), 200), h.stop_after(5000)],
            "eth0": [h.mac_rx(0, learn0), h.mac_tx(0, busy=0.2)],
            "eth1": [h.mac_rx(1, learn1), h.mac_tx(1, busy=0.2)]}, clocks=CLOCKS)
        want0 = [f for f in tx if f[5] in (0xa0, 0xcc)]
        want1 = [f for f in tx if f[5] == 0xb1]
        self.assertEqual(h.tx_got[0], want0)
        self.assertEqual(h.tx_got[1], want1)
        self.assertEqual(h.gaps, 0)

    def test_transmit_short(self):
        # Frames of one beat (an ACK of the target: 62 bytes), each alone, the MAC always ready:
        # the beat crosses as soon as its token, which must not be taken before the beat is.
        rng = random.Random(4)
        dut = EthPorts()
        h = Harness(dut, rng)
        learn0 = [frame(rng, 0x02, 0xa0, 64)]
        tx = [frame(rng, 0xa0, 0x02, s) for s in (62, 60, 64, 62, 100, 62)]

        def spaced(frames, cycles):
            for f in frames:
                for _ in range(cycles):
                    yield
                yield from h.target_tx([f])

        run_simulation(dut, {"sys": [h.target(), spaced(tx, 150), h.stop_after(1500)],
            "eth0": [h.mac_rx(0, learn0), h.mac_tx(0)], "eth1": [h.mac_tx(1)]}, clocks=CLOCKS)
        self.assertEqual(h.tx_got[0], tx)

if __name__ == "__main__":
    unittest.main()
