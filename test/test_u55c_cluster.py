#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
The smallest cluster of the U55C platform (project/PLATFORM.md), on one host: two memory servers
(``bench/u55c_emu/emulator.py``: the card's gateware in simulation, the host software of the
memory server, an NVMe image) and two GPU servers (``bench/u55c_emu/gpu_node.py``: a dual-port
network card in software and the client of the pool), cabled point to point with UDP:

    GPU 1 port 0 -- memory server 1 port 0    (primary of GPU 1)
    GPU 1 port 1 -- memory server 2 port 1    (backup of GPU 1)
    GPU 2 port 0 -- memory server 2 port 0    (primary of GPU 2)
    GPU 2 port 1 -- memory server 1 port 1    (backup of GPU 2)

Checked, in one run (the emulators take a while to start):

- One address space: the values a GPU server puts are on both memory servers, and the other GPU
  server reads them through its own primary.
- Failover: memory server 1 killed; GPU 1 reads from its backup, GPU 2 writes to its primary
  alone.
- NVMe: memory server 1 started again on its state (journal, NVMe image): what was flushed before
  the kill is back, read over the network after the queue pairs are connected again.
- Protocol: the target's counters (writes, reads, ACKs) and the misses served from NVMe.
"""

import os
import sys
import json
import time
import shutil
import socket
import tempfile
import unittest
import subprocess

from bench.u55c_emu.links    import UdpLink
from bench.u55c_emu.gpu_node import SoftNIC, Path, PoolClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def free_udp_ports(n):
    socks, ports = [], []
    for _ in range(n):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        socks.append(s)
        ports.append(s.getsockname()[1])
    for s in socks:
        s.close()
    return ports

def value(key, length):
    seed = sum(key.encode())
    return bytes((seed + 7*i) & 0xff for i in range(length))

class MemoryServerProcess:
    def __init__(self, name, mac, ip, cables, state):
        self.name, self.mac, self.ip, self.cables, self.state = name, mac, ip, cables, state
        self.proc = None
        self.tcp  = None

    def start(self):
        cmd = [sys.executable, "-u", os.path.join(ROOT, "bench", "u55c_emu", "emulator.py"),
            "--mac", self.mac, "--ip", self.ip, "--state", self.state, "--port", "0",
            "--listen", "127.0.0.1", "--region-bytes", str(1 << 20), "--hbm-bytes", str(256 << 10),
            # U55C_MEMORY=real: the card's AXI adapters with the models of the HBM and the PCIe.
            "--memory", os.environ.get("U55C_MEMORY", "ideal")]
        for local, peer in self.cables:
            cmd += ["--link", f"udp:127.0.0.1:{local}>127.0.0.1:{peer}"]
        self.log = open(os.path.join(self.state + ".log"), "a")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=self.log, cwd=ROOT)

    def wait_ready(self, timeout=600):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{self.name} did not start (see {self.state}.log).")
        ready = json.loads(line)
        self.tcp = tuple(ready["tcp"])
        return ready

    def kill(self):
        self.proc.kill()
        self.proc.wait()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

def mac(text):
    return int(text.replace(":", ""), 16)

class TestU55CCluster(unittest.TestCase):
    def test_cluster(self):
        tmp = tempfile.mkdtemp(prefix="u55c_cluster_")
        p = free_udp_ports(8)
        # Cable k: (memory server side, GPU side).
        c = {"g1p0": (p[0], p[1]), "g1p1": (p[2], p[3]), "g2p0": (p[4], p[5]), "g2p1": (p[6], p[7])}
        ms1 = MemoryServerProcess("ms1", "02:00:00:e7:10:01", "10.0.1.1",
            [c["g1p0"], c["g2p1"]], os.path.join(tmp, "ms1"))
        ms2 = MemoryServerProcess("ms2", "02:00:00:e7:10:02", "10.0.2.1",
            [c["g2p0"], c["g1p1"]], os.path.join(tmp, "ms2"))
        try:
            for ms in (ms1, ms2):
                ms.start()
            for ms in (ms1, ms2):
                self.assertFalse(ms.wait_ready()["recovered"])

            def nic(cable, m, ip):
                ms_port, gpu_port = c[cable]
                return SoftNIC(UdpLink(("127.0.0.1", gpu_port), ("127.0.0.1", ms_port)), mac(m), ip)
            g1 = [nic("g1p0", "02:00:00:00:01:00", 0x0a000102), nic("g1p1", "02:00:00:00:01:01", 0x0a000202)]
            g2 = [nic("g2p0", "02:00:00:00:02:00", 0x0a000203), nic("g2p1", "02:00:00:00:02:01", 0x0a000103)]
            gpu1 = PoolClient([Path(g1[0], ms1.tcp, "default"), Path(g1[1], ms2.tcp, "default")], hold_down=5.0)
            gpu2 = PoolClient([Path(g2[0], ms2.tcp, "default"), Path(g2[1], ms1.tcp, "default")], hold_down=5.0)
            gpu1.connect()
            gpu2.connect()

            # One address space: every value on both memory servers, read from either GPU server.
            keys1 = {f"gpu1/{i}": value(f"gpu1/{i}", n) for i, n in enumerate((256, 1024, 2048, 4096))}
            keys2 = {f"gpu2/{i}": value(f"gpu2/{i}", n) for i, n in enumerate((512, 3072))}
            for k, v in keys1.items():
                self.assertEqual(gpu1.put(k, v), [0, 1])
            for k, v in keys2.items():
                self.assertEqual(gpu2.put(k, v), [0, 1])
            for k, v in keys2.items():
                self.assertEqual(gpu1.get(k), (v, 0)) # Through memory server 1 (GPU 2's backup).
            for k, v in keys1.items():
                self.assertEqual(gpu2.get(k), (v, 0)) # Through memory server 2 (GPU 1's backup).

            # A READ cut over four queue pairs to memory server 1: the same values, each read
            # in parts by the target (256 bytes in two parts, the others in four).
            lanes = Path(g1[0], ms1.tcp, "default", lanes=4)
            lanes.connect()
            reads = gpu1.paths[0].request(op="card")["reads"]
            for k, v in list(keys1.items()) + list(keys2.items()):
                self.assertEqual(lanes.get(k), v)
            self.assertEqual(lanes.striped, len(keys1) + len(keys2))
            self.assertEqual(gpu1.paths[0].request(op="card")["reads"] - reads, 2 + 4*5)
            self.assertEqual(sum(qp.retransmits for qp in lanes.qps), 0)
            lanes.disconnect()

            for path in (gpu1.paths[0], gpu2.paths[0]):
                path.request(op="flush")
            card1 = gpu1.paths[0].request(op="card")
            self.assertGreaterEqual(card1["writes"], len(keys1) + len(keys2))
            self.assertGreaterEqual(card1["reads"], len(keys2))
            self.assertGreater(card1["tiers"]["nvme_writes"], 0)

            # Failover: memory server 1 down.
            ms1.kill()
            for k, v in keys1.items():
                self.assertEqual(gpu1.get(k), (v, 1)) # From the backup, memory server 2.
            self.assertGreater(gpu1.failovers, 0)
            late = value("gpu2/late", 1024)
            self.assertEqual(gpu2.put("gpu2/late", late), [0]) # Its backup is down.
            self.assertEqual(gpu2.get("gpu2/late"), (late, 0))

            # Memory server 1 back on its state: regions, keys and data from the journal and NVMe.
            ms1.start()
            self.assertTrue(ms1.wait_ready()["recovered"])
            for client, i in ((gpu1, 0), (gpu2, 1)):
                client.paths[i].address = ms1.tcp
                client.reconnect(i)
            for k, v in list(keys1.items()) + list(keys2.items()):
                self.assertEqual(gpu1.paths[0].get(k), v)  # Memory server 1, from its NVMe.
            card1 = gpu1.paths[0].request(op="card")
            self.assertTrue(card1["recovered"])
            self.assertGreater(card1["tiers"]["nvme_reads"], 0)
            with self.assertRaises(KeyError):
                gpu2.paths[1].get("gpu2/late")             # Written while it was down.
            self.assertEqual(gpu2.get("gpu2/late"), (late, 0))
        finally:
            for ms in (ms1, ms2):
                ms.stop()
            shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    unittest.main()
