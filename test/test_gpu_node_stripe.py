#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
A READ cut over several queue pairs and ports (bench/u55c_emu/gpu_node.py: ``read_many``,
``stripes``, the lanes of a ``Path``), against a responder in software: the parts and their
order, losses (only the part lost is asked again), a NAK, and what goes on which port.
"""

import unittest

from exiom.roce import *

from bench.u55c_emu.gpu_node import SoftNIC, QueuePair, RemoteError, read_many, stripes, roce_frame, parse_frame

VA, RKEY, PMTU = 0x7f00_0000_0000, 0xc0ffee, 1024
MAC, IP = 0x02_00_00_e7_10_01, 0x0a000101

def pattern(n):
    return bytes((i*31 + (i >> 8)*7) & 0xff for i in range(n))

class Responder:
    """A memory server's target, as far as READ goes: ``mem`` at ``VA``."""
    def __init__(self, mem, drop=()):
        self.mem, self.drop = mem, list(drop)   # drop: indices of the requests not answered.
        self.requests = []                       # (port, va, length).
        self.links = []

    def link(self):
        l = Link(self, len(self.links))
        self.links.append(l)
        return l

    def request(self, port, frame):
        p = parse_frame(frame)
        va, rkey, length = (int.from_bytes(p["payload"][a:b], "big") for a, b in ((0, 8), (8, 12), (12, 16)))
        index = len(self.requests)
        self.requests.append((port, va, length))
        if index in self.drop:
            return []
        def answer(op, psn, body):
            return roce_frame(p["src_mac"], MAC, p["src_ip"], IP, 0xc000, p["dqpn"], op, psn, body)
        if rkey != RKEY or va < VA or va + length > VA + len(self.mem):
            return [answer(ROCE_ACK, p["psn"], bytes([ROCE_NAK_ACCESS, 0, 0, 0]))]
        data = self.mem[va - VA:va - VA + length]
        n = max(1, -(-length // PMTU))
        out = []
        for i in range(n):
            op = ROCE_READ_RESP_ONLY if n == 1 else ROCE_READ_RESP_FIRST if i == 0 else ROCE_READ_RESP_LAST if i == n - 1 else ROCE_READ_RESP_MID
            aeth = bytes([ROCE_SYN_ACK, 0, 0, 1]) if op != ROCE_READ_RESP_MID else b""
            out.append(answer(op, (p["psn"] + i) & 0xffffff, aeth + data[i*PMTU:(i + 1)*PMTU]))
        return out

class Link:
    def __init__(self, responder, port):
        self.responder, self.port, self.queue = responder, port, []
    def send(self, frame):
        self.queue += self.responder.request(self.port, frame)
    def recv(self):
        return self.queue.pop(0) if self.queue else None
    def wait(self, timeout):
        pass

def lanes(responder, ports, n):
    """``n`` queue pairs over ``ports`` ports (lane i on port i modulo the ports)."""
    nics = [SoftNIC(responder.link(), 0x02_00_00_00_01_00 + k, 0x0a000102 + k) for k in range(ports)]
    qps  = []
    for i in range(n):
        qp = nics[i % ports].create_qp()
        qp.connect(qp.qpn, MAC, IP, PMTU)   # The responder answers to the source queue pair.
        qps.append(qp)
    return qps

class TestStripedRead(unittest.TestCase):
    def test_stripes(self):
        self.assertEqual(stripes(4096, 4, 128), [(0, 1024), (1024, 1024), (2048, 1024), (3072, 1024)])
        self.assertEqual(stripes(1000, 4, 128), [(0, 256), (256, 256), (512, 256), (768, 232)])
        self.assertEqual(stripes(200, 4, 128), [(0, 128), (128, 72)])
        self.assertEqual(stripes(64, 4, 128), [(0, 64)])
        for length in (4, 100, 4096, 65536 + 12, 1 << 20):
            for n in (1, 2, 3, 4, 8):
                parts = stripes(length, n, 128)
                self.assertLessEqual(len(parts), n)
                self.assertEqual(sum(l for _, l in parts), length)
                self.assertEqual([o for o, _ in parts], [sum(l for _, l in parts[:i]) for i in range(len(parts))])
                self.assertTrue(all(o % 128 == 0 for o, _ in parts))

    def read(self, responder, qps, length, offset=0, **kwargs):
        parts = stripes(length, len(qps), 128)
        return b"".join(read_many([(qp, VA + offset + o, RKEY, n) for qp, (o, n) in zip(qps, parts)], **kwargs))

    def test_ports(self):
        # 64 KiB over 4 ports: a quarter on each, of several packets, put back in order.
        mem = pattern(1 << 17)
        r   = Responder(mem)
        qps = lanes(r, 4, 4)
        psn = [qp.psn for qp in qps]
        self.assertEqual(self.read(r, qps, 65536, offset=4096), mem[4096:4096 + 65536])
        self.assertEqual(sorted(r.requests), [(k, VA + 4096 + k*16384, 16384) for k in range(4)])
        self.assertEqual([(qp.psn - p) & 0xffffff for qp, p in zip(qps, psn)], [16]*4)
        # Again on the same queue pairs (their PSNs moved on), a length that does not divide.
        self.assertEqual(self.read(r, qps, 5000), mem[:5000])
        # 8 lanes over 2 ports: four parts a port.
        r2  = Responder(mem)
        self.assertEqual(self.read(r2, lanes(r2, 2, 8), 1 << 16), mem[:1 << 16])
        self.assertEqual(sorted(p for p, _, _ in r2.requests), [0]*4 + [1]*4)

    def test_loss(self):
        # The request of one part lost: that part alone is asked again.
        mem = pattern(1 << 16)
        r   = Responder(mem, drop=[2])
        qps = lanes(r, 4, 4)
        self.assertEqual(self.read(r, qps, 16384, timeout=0.05), mem[:16384])
        self.assertEqual(len(r.requests), 5)
        self.assertEqual(r.requests[4], r.requests[2])
        self.assertEqual([qp.retransmits for qp in qps], [0, 0, 1, 0])

    def test_nak(self):
        # Past the end of the region: the NAK of the part that is, as an error; the queue pairs
        # stay usable.
        mem = pattern(8192)
        r   = Responder(mem)
        qps = lanes(r, 2, 2)
        with self.assertRaises(RemoteError):
            self.read(r, qps, 8192, offset=4096, timeout=0.05)
        self.assertEqual(self.read(r, qps, 8192), mem)

    def test_one(self):
        # A queue pair's own read is the same code.
        mem = pattern(8192)
        r   = Responder(mem)
        qp, = lanes(r, 1, 1)
        self.assertEqual(qp.read(VA + 128, RKEY, 3000), mem[128:3128])

if __name__ == "__main__":
    unittest.main()
