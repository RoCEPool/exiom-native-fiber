#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
U55C emulator: one memory server of the cluster, its card in simulation.

The card (``card.U55CCard``: the gateware of the U55C, two 100G ports) runs in a Migen simulation;
its two ports are cables of ``links`` (UDP between processes, or the frames of a network
interface). The host software of the memory server runs as on hardware, through the registers and
the DMA of the card (``CardDriver``): the memory tiers (``MemoryServer``: HBM pages in front of
NVMe, misses, evictions, the journal) and the connection exchange of the clients
(``ConnectionManager`` on TCP).

Persistent state in ``--state`` (a directory on the NVMe of the instance): ``nvme.img`` (the pages)
and ``journal.jsonl``. Started again on a directory with a journal, the server recovers: regions,
tenants and committed keys back, pages from NVMe on the first access. Writes after the last flush
of their page are lost, as after a power loss (``--flush-every`` flushes on a period; the ``flush``
operation on demand).

Functional, not fast: about a thousand cycles of the card per second (the clock of 200 Gb/s is
what the Vivado runs check, bench/fabric/vivado.py).

Operations on the TCP port, besides those of ``ConnectionManager``: ``flush`` (dirty pages to
NVMe), ``card`` (counters of the target and of the ports, the tiers), ``stop`` (flush, then
exit), ``crash`` (exit at once, nothing flushed: a power loss).
"""

import os
import sys
import json
import time
import queue
import argparse
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from migen import *

from exiom.wide    import frame_beats
from exiom.host    import COUNTERS
from exiom.tier    import MemoryServer, Journal, CardDriver
from exiom.connect import ConnectionManager, Server

from bench.u55c_emu.card  import U55CCard
from bench.u55c_emu.links import open_link

# Persistent layer ---------------------------------------------------------------------------------

class FileNVMeStore:
    """Pages of ``page_bytes`` in a file (on the NVMe of the instance), zeros until written; each
    write synced before it returns."""
    def __init__(self, path, page_bytes):
        self.page_bytes = page_bytes
        self.reads  = 0
        self.writes = 0
        self.f = open(path, "r+b" if os.path.exists(path) else "w+b")

    def read(self, page):
        self.reads += 1
        self.f.seek(page*self.page_bytes)
        return self.f.read(self.page_bytes).ljust(self.page_bytes, b"\0")

    def write(self, page, data):
        assert len(data) == self.page_bytes
        self.writes += 1
        self.f.seek(page*self.page_bytes)
        self.f.write(bytes(data))
        self.f.flush()
        os.fsync(self.f.fileno())

# Host memory (CPU side) ---------------------------------------------------------------------------

class LineCPU:
    """Words of the host memory, in lines of ``dw`` bytes (the bounce buffer of the driver):
    ``view``, the card's ``host_view`` (``get``/``set`` of a line)."""
    def __init__(self, view, dw):
        self.view = view
        self.per  = dw//4

    def read(self, word):
        return ((yield from self.view.get(word//self.per)) >> (32*(word % self.per))) & 0xffffffff

    def write(self, word, value):
        line  = (yield from self.view.get(word//self.per))
        shift = 32*(word % self.per)
        yield from self.view.set(word//self.per, (line & ~(0xffffffff << shift)) | (value << shift))
        yield

# Host loop ----------------------------------------------------------------------------------------

class HostLoop:
    """Runs generators of the driver in the simulation for other threads: ``call()`` waits for the
    end of one and gives its result."""
    def __init__(self):
        self.calls = queue.Queue()

    def call(self, generator):
        done = threading.Event()
        box  = {}
        self.calls.put((generator, done, box))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def pending(self):
        while True:
            try:
                yield self.calls.get_nowait()
            except queue.Empty:
                return

class EmuManager(ConnectionManager):
    """``ConnectionManager`` with the operations of the emulator."""
    emulator = None

    def _op_flush(self, m):
        self.run(self.server.flush())
        return dict(writebacks=self.server.writebacks)

    def _op_card(self, m):
        return self.run(self.emulator.status())

    def _op_connect(self, m):
        # A client names the card port it is cabled to ("port"): when that port takes the
        # address of its interface (an eni: link), the client sends to that address.
        r = ConnectionManager._op_connect(self, m)
        link = self.emulator.links[m["port"]] if "port" in m else None
        own  = getattr(link, "own", None)
        if own is not None:
            r["mac"], r["ip"] = own
        return r

    def _op_crash(self, m):
        # A power loss: gone at once, nothing flushed (the reply never comes).
        os._exit(1)

    def _op_stop(self, m):
        self.run(self.server.flush())
        self.emulator.stop.set()
        return {}

# Emulator -----------------------------------------------------------------------------------------

class Emulator:
    def __init__(self, mac, ip, links, state, port=0, host="0.0.0.0", tenant="default", pd=1,
        rkey=0x00c0ffee, va=0x7f0000000000, region_bytes=4 << 20, hbm_bytes=1 << 20, qps=8,
        lease=1.0, flush_every=0.0, service_every=64, log=print, memory="ideal"):
        os.makedirs(state, exist_ok=True)
        self.links  = links
        self.stop   = threading.Event()
        self.ready  = threading.Event()
        self.host   = HostLoop()
        self.log    = log
        self.flush_every   = flush_every
        self.service_every = service_every
        self.card   = card = U55CCard(mac=mac, ip=ip, hbm_bytes=hbm_bytes, qps=qps,
            pt_entries=max(64, region_bytes//4096), memory=memory)
        self.driver = CardDriver(card.host.bus, LineCPU(card.host_view, card.dw), buffer=0)
        self.nvme    = FileNVMeStore(os.path.join(state, "nvme.img"), card.page_bytes)
        self.journal = Journal.load(os.path.join(state, "journal.jsonl"))
        self.recovered = bool(self.journal.records)
        self.args = dict(mac=mac, ip=ip, tenant=tenant, pd=pd, rkey=rkey, va=va,
            region_bytes=region_bytes, qps=qps, lease=lease, port=port, host=host)
        self.tcp = None
        self.sent = [0, 0]

    # Status.

    def status(self):
        d = self.driver
        s = {}
        for name in COUNTERS:
            s[name] = yield from d.counter(name)
        s["ports"] = []
        for i in range(2):
            s["ports"].append(dict(rx_frames=(yield self.card.eth.rx_frames[i]),
                rx_dropped=(yield self.card.eth.rx_dropped[i]), tx_frames=(yield self.card.eth.tx_frames[i]),
                tx_sent=self.sent[i]))
        s["port_misses"] = (yield self.card.eth.misses)
        s["tx_beats"]    = (yield self.card.roce.tx_beats)
        srv = self.server
        s["tiers"] = dict(resident=len(srv.resident), loads=srv.loads, evictions=srv.evictions,
            writebacks=srv.writebacks, nvme_reads=self.nvme.reads, nvme_writes=self.nvme.writes)
        s["recovered"] = self.recovered
        return s

    # Simulation.

    def _setup(self):
        a, card = self.args, self.card
        kw = dict(pmtu=card.pmtu, lease=a["lease"], align=card.dw)
        if self.recovered:
            self.server = yield from MemoryServer.recover(self.driver, card.frames(), card.page_bytes,
                card.pt_entries, self.journal, self.nvme)
            self.manager = EmuManager.recover(self.server, self.journal, a["qps"], a["mac"], a["ip"], **kw)
        else:
            self.server = MemoryServer(self.driver, card.frames(), card.page_bytes, card.pt_entries,
                self.journal, self.nvme)
            self.manager = EmuManager(self.server, a["qps"], a["mac"], a["ip"], **kw)
            self.manager.add_tenant(a["tenant"], a["pd"], 0, a["rkey"], a["va"], a["region_bytes"])
            yield from self.manager.apply()
        self.manager.emulator = self
        self.manager.run = self.host.call
        self.tcp = Server(self.manager, host=a["host"], port=a["port"])
        self.ready.set()

    def _host(self):
        yield from self._setup()
        n = 0
        last_flush = time.monotonic()
        while not self.stop.is_set():
            for generator, done, box in self.host.pending():
                try:
                    box["result"] = yield from generator
                except Exception as error:
                    box["error"] = error
                done.set()
            if n % self.service_every == 0:
                yield from self.server.service()
            if self.flush_every and time.monotonic() - last_flush > self.flush_every:
                yield from self.server.flush()
                last_flush = time.monotonic()
            n += 1
            yield
        # Calls that came with the stop.
        for generator, done, box in self.host.pending():
            box["error"] = RuntimeError("Emulator stopped.")
            done.set()

    def _port(self, i):
        rx, tx = self.card.eth.rx[i], self.card.eth.tx[i]
        link = self.links[i]
        pdw  = len(rx.data)//8
        beats = []
        frame = bytearray()
        yield tx.ready.eq(1)
        while not self.stop.is_set():
            # Transmit side of the card: a beat per cycle, sent to the cable at its last.
            if (yield tx.valid):
                data, last, n = (yield tx.data), (yield tx.last), (yield tx.bytes)
                frame += data.to_bytes(pdw, "little")[:n if last else pdw]
                if last:
                    link.send(frame)
                    self.sent[i] += 1
                    frame = bytearray()
            # Receive side: the MAC gives the beats of a frame one per cycle, without waiting.
            if not beats:
                f = link.recv()
                if f:
                    beats = frame_beats(f, pdw)
            if beats:
                data, last, n = beats.pop(0)
                yield rx.data.eq(data)
                yield rx.bytes.eq(n)
                yield rx.last.eq(last)
                yield rx.valid.eq(1)
            else:
                yield rx.valid.eq(0)
                yield rx.last.eq(0)
            yield

    def run(self):
        from test.fabric_sim import run_simulation
        # The simulation holds the interpreter all the time: hand it to the threads of the
        # connection exchange every 0.5 ms rather than 5 ms, or each request waits seconds.
        sys.setswitchinterval(0.0005)
        gens = {"sys": [self._host()], "eth0": [self._port(0)], "eth1": [self._port(1)]}
        for domain, extra in self.card.generators().items():
            gens.setdefault(domain, []).extend(extra)
        run_simulation(self.card, gens, clocks=dict({"sys": 10, "eth0": 6, "eth1": 6}, **self.card.clocks(10)))
        if self.tcp is not None:
            self.tcp.close()

def parse_mac(text):
    return int(text.replace(":", ""), 16)

def parse_ip(text):
    a, b, c, d = (int(x) for x in text.split("."))
    return a << 24 | b << 16 | c << 8 | d

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mac",   required=True, help="MAC of the card (both ports), e.g. 02:00:00:e7:10:01.")
    p.add_argument("--ip",    required=True, help="IPv4 of the card, e.g. 10.0.1.1.")
    p.add_argument("--link",  action="append", required=True, help="Cable of port 0, then port 1 (see links.py).")
    p.add_argument("--state", required=True, help="Directory of the NVMe image and the journal.")
    p.add_argument("--port",  type=int, default=7471, help="TCP port of the connection exchange.")
    p.add_argument("--listen", default="0.0.0.0", help="Address of the TCP port.")
    p.add_argument("--region-bytes", type=int, default=4 << 20, help="Region of the tenant (NVMe backed).")
    p.add_argument("--hbm-bytes",    type=int, default=1 << 20, help="HBM of the model (resident pages).")
    p.add_argument("--flush-every",  type=float, default=0.0, help="Seconds between flushes (0: on demand).")
    p.add_argument("--memory", default="ideal", choices=("ideal", "real"),
        help="HBM and PCIe: ideal models, or the card's AXI adapters and models of the blocks (card.py).")
    a = p.parse_args()
    assert len(a.link) == 2, "Two cables: --link for port 0, then port 1."
    card = (parse_mac(a.mac), parse_ip(a.ip))
    emu = Emulator(card[0], card[1], [open_link(s, card) for s in a.link], a.state,
        port=a.port, host=a.listen, region_bytes=a.region_bytes, hbm_bytes=a.hbm_bytes,
        flush_every=a.flush_every, memory=a.memory)
    def announce():
        emu.ready.wait()
        print(json.dumps(dict(ready=True, tcp=list(emu.tcp.address), recovered=emu.recovered)), flush=True)
    threading.Thread(target=announce, daemon=True).start()
    emu.run()

if __name__ == "__main__":
    main()
