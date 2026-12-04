#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Models of the card's hard blocks behind their AXI ports, for the simulation (generators, one cycle
of their clock a step): what ``exiom.wide_axi.WideAXI`` talks to on the card.

``HBMModel``: pseudo-channels of the HBM (AXI3, 256 bits, ``hbm`` clock: 450 MHz on the U55C).
Each channel has one data bus: a burst takes its beats on it; a read's data comes back
``rd_latency`` cycles after it is served, a write's B ``b_latency`` cycles after. Reads are served
before writes, which wait until ``write_hi`` are queued (or no read waits, or the oldest is
``write_age`` old), then go until ``write_lo`` are left: a read of a line can be served before
the write of the line before it, as on the controller (the hazard of ``WideAXI``). A change of
direction costs ``turnaround`` cycles, a row not open in its bank ``row_miss``, a refresh
``refresh_cycles`` every ``refresh_interval``.

``PCIeModel``: the AXI slave bridge of the DMA IP and the host memory behind it (AXI4, 512 bits,
``pcie`` clock: 250 MHz): a read's data ``rd_latency`` cycles later (the round trip of the PCIe
link and the root complex), ``tags`` reads in flight at most, the data of each direction at
``rate`` beats per cycle (Gen3 x16: about 13 GB/s of 16), B ``b_latency`` cycles after a write.

Both hold their data in ``store`` (a dict, line of ``line_bytes`` -> int, 0 when absent): channel
``index`` of ``stride`` holds lines ``index``, ``index + stride``...: the store is the memory as
the wide ports see it.
"""

from collections import deque

class StoreView:
    """Lines of a store, as generators (the views of the bench: ``get``/``set`` of a line)."""
    def __init__(self, store):
        self.store = store

    def get(self, line):
        return self.store.get(line, 0)
        yield

    def set(self, line, value):
        self.store[line] = value
        return
        yield

class MemoryView:
    """Lines of a Migen ``Memory`` (the ideal models), as generators."""
    def __init__(self, mem):
        self.mem = mem

    def get(self, line):
        return (yield self.mem[line])

    def set(self, line, value):
        yield self.mem[line].eq(value)

def _mask(strb, nbytes):
    if strb == (1 << nbytes) - 1:
        return (1 << 8*nbytes) - 1
    m = 0
    for i in range(nbytes):
        if (strb >> i) & 1:
            m |= 0xff << 8*i
    return m

class _Port:
    """The AXI handshakes of one port, the model's outputs written only when they change."""
    def __init__(self, axi, line_bytes, index, stride, base_mask):
        self.axi        = axi
        self.adw        = len(axi.w.data)
        self.beats      = 8*line_bytes//self.adw
        self.line_bytes = line_bytes
        self.index      = index
        self.stride     = stride
        self.base_mask  = base_mask
        self.out        = {}
        self.arq = deque()   # Lines read, waiting.
        self.awq = deque()   # Lines written, waiting for their data.
        self.wq  = deque()   # (line, data, mask, cycle): writes with their data.
        self.wcur = []       # Beats of the write being received.
        self.rq  = deque()   # (cycle, data): answers.
        self.rbeat = 0
        self.bq  = deque()   # Cycles of the B.
        self.max_rq_seen = 0

    def line(self, addr):
        return ((addr & self.base_mask)//self.line_bytes)*self.stride + self.index

    def drive(self, sig, value):
        if self.out.get(id(sig)) != value:
            self.out[id(sig)] = value
            yield sig.eq(value)

    def inputs(self):
        """The handshakes of the cycle (with the outputs driven since the last one)."""
        a, o = self.axi, self.out
        if o.get(id(a.ar.ready)) and (yield a.ar.valid):
            self.arq.append(self.line((yield a.ar.addr)))
        if o.get(id(a.aw.ready)) and (yield a.aw.valid):
            self.awq.append(self.line((yield a.aw.addr)))
        w_beat = False
        if o.get(id(a.w.ready)) and (yield a.w.valid):
            self.wcur.append(((yield a.w.data), (yield a.w.strb)))
            w_beat = True
        r_beat = False
        if o.get(id(a.r.valid)) and (yield a.r.ready):
            r_beat = True
        b_done = False
        if o.get(id(a.b.valid)) and (yield a.b.ready):
            b_done = True
        return w_beat, r_beat, b_done

    def write_complete(self, now):
        """A write with all its beats and its address: to ``wq``."""
        if len(self.wcur) == self.beats and self.awq:
            data = mask = 0
            nb = self.adw//8
            for k, (d, s) in enumerate(self.wcur):
                data |= d << (self.adw*k)
                mask |= _mask(s, nb) << (self.adw*k)
            self.wq.append((self.awq.popleft(), data, mask, now))
            self.wcur = []

    def apply(self, store, line, data, mask):
        full = (1 << 8*self.line_bytes) - 1
        if mask == full:
            store[line] = data
        else:
            store[line] = (store.get(line, 0) & ~mask & full) | (data & mask)

    def outputs(self, now, ar_ready, aw_ready, w_ready, r_ok=True):
        a = self.axi
        yield from self.drive(a.ar.ready, int(ar_ready))
        yield from self.drive(a.aw.ready, int(aw_ready))
        yield from self.drive(a.w.ready, int(w_ready))
        if self.rq and self.rq[0][0] <= now and r_ok:
            data = self.rq[0][1] >> (self.adw*self.rbeat)
            yield from self.drive(a.r.valid, 1)
            yield from self.drive(a.r.data, data & ((1 << self.adw) - 1))
            yield from self.drive(a.r.last, int(self.rbeat == self.beats - 1))
        else:
            yield from self.drive(a.r.valid, 0)
        yield from self.drive(a.b.valid, int(bool(self.bq) and self.bq[0] <= now))

    def r_advance(self):
        self.rbeat += 1
        if self.rbeat == self.beats:
            self.rbeat = 0
            self.rq.popleft()
            return True
        return False

# HBM ----------------------------------------------------------------------------------------------

class HBMModel:
    """The pseudo-channels ``axis`` of the HBM (see the module)."""
    def __init__(self, axis, store, line_bytes=128, rd_latency=56, b_latency=24, queue=32,
        refresh_interval=1755, refresh_cycles=117, turnaround=8, row_bytes=1024, banks=16, row_miss=6,
        write_hi=12, write_lo=4, write_age=512, base_mask=(1 << 28) - 1):
        self.store = store
        self.ports = [_Port(a, line_bytes, k, len(axis), base_mask) for k, a in enumerate(axis)]
        self.p = dict(rd_latency=rd_latency, b_latency=b_latency, queue=queue, refresh_interval=refresh_interval,
            refresh_cycles=refresh_cycles, turnaround=turnaround, row_bytes=row_bytes, banks=banks,
            row_miss=row_miss, write_hi=write_hi, write_lo=write_lo, write_age=write_age)
        self.lines_per_row = max(1, row_bytes//line_bytes)
        for k, port in enumerate(self.ports):
            port.busy_until = 0
            port.last = None
            port.mode = "r"
            port.rows = {}
            port.next_ref = refresh_interval + k*(refresh_interval//max(1, len(axis)))
        self.stats = dict(reads=0, writes=0, refreshes=0, turnarounds=0, row_misses=0, busy=0, cycles=0,
            ar_queue_max=0, w_queue_max=0)

    def _serve(self, port, now):
        p, s = self.p, self.stats
        if now < port.busy_until:
            return
        if p["refresh_interval"] and now >= port.next_ref:
            port.busy_until = now + p["refresh_cycles"]
            port.next_ref += p["refresh_interval"]
            port.rows.clear()
            s["refreshes"] += 1
            return
        reads, writes = port.arq, port.wq
        if port.mode == "r":
            if writes and (len(writes) >= p["write_hi"] or not reads or now - writes[0][3] >= p["write_age"]):
                port.mode = "w"
        else:
            if not writes or (reads and len(writes) <= p["write_lo"]):
                port.mode = "r"
        if port.mode == "w" and writes:
            op = "w"
            line = writes[0][0]
        elif reads:
            op = "r"
            line = reads[0]
        else:
            return
        # The line of the channel: its bank and row.
        cl = line//len(self.ports)
        bank = (cl//self.lines_per_row) % p["banks"]
        row = cl//(self.lines_per_row*p["banks"])
        cost = port.beats
        if port.last is not None and port.last != op:
            cost += p["turnaround"]
            s["turnarounds"] += 1
        if port.rows.get(bank) != row:
            cost += p["row_miss"]
            port.rows[bank] = row
            s["row_misses"] += 1
        port.last = op
        port.busy_until = now + cost
        s["busy"] += port.beats
        if op == "r":
            reads.popleft()
            port.rq.append((now + cost - port.beats + p["rd_latency"], self.store.get(line, 0)))
            s["reads"] += 1
        else:
            line, data, mask, _ = writes.popleft()
            port.apply(self.store, line, data, mask)
            port.bq.append(now + cost + p["b_latency"])
            s["writes"] += 1

    def generator(self):
        yield "passive"   # Runs as long as the rest of the simulation.
        now = 0
        q = self.p["queue"]
        s = self.stats
        while True:
            for port in self.ports:
                w_beat, r_beat, b_done = yield from port.inputs()
                if w_beat:
                    port.write_complete(now)
                if r_beat:
                    port.r_advance()
                if b_done:
                    port.bq.popleft()
                self._serve(port, now)
                s["ar_queue_max"] = max(s["ar_queue_max"], len(port.arq))
                s["w_queue_max"] = max(s["w_queue_max"], len(port.wq))
                yield from port.outputs(now, len(port.arq) < q, len(port.awq) < q, len(port.wq) < q)
            s["cycles"] += 1
            now += 1
            yield

# PCIe ---------------------------------------------------------------------------------------------

class PCIeModel:
    """The AXI slave bridge of the DMA IP and the host memory (see the module)."""
    def __init__(self, axi, store, line_bytes=128, rd_latency=250, b_latency=40, tags=64, rate=13/16,
        base_mask=(1 << 40) - 1):
        self.store = store
        self.port  = _Port(axi, line_bytes, 0, 1, base_mask)
        self.p = dict(rd_latency=rd_latency, b_latency=b_latency, tags=tags, rate=rate)
        self.stats = dict(reads=0, writes=0, cycles=0, tags_max=0, r_beats=0, w_beats=0)

    def generator(self):
        yield "passive"
        port, p, s = self.port, self.p, self.stats
        now = 0
        tags = 0
        r_credit = w_credit = 0.0
        while True:
            r_credit = min(2.0, r_credit + p["rate"])
            w_credit = min(2.0, w_credit + p["rate"])
            w_beat, r_beat, b_done = yield from port.inputs()
            while port.arq:   # A read: its data from the host memory, a tag.
                line = port.arq.popleft()
                port.rq.append((now + p["rd_latency"], self.store.get(line, 0)))
                tags += 1
                s["reads"] += 1
            s["tags_max"] = max(s["tags_max"], tags)
            if w_beat:
                w_credit -= 1
                s["w_beats"] += 1
                port.write_complete(now)
                while port.wq:
                    line, data, mask, _ = port.wq.popleft()
                    port.apply(self.store, line, data, mask)
                    port.bq.append(now + p["b_latency"])
                    s["writes"] += 1
            if r_beat:
                r_credit -= 1
                s["r_beats"] += 1
                if port.r_advance():
                    tags -= 1
            if b_done:
                port.bq.popleft()
            yield from port.outputs(now, tags + len(port.arq) < p["tags"], len(port.awq) < 64, w_credit >= 1,
                r_ok=r_credit >= 1)
            s["cycles"] += 1
            now += 1
            yield
