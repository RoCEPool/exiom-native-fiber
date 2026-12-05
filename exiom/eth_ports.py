#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""Ethernet ports of the wide RoCE target: several MAC ports of ``pdw`` bytes per beat, each in
its clock domain (``eth0``, ``eth1``, ...), and the target's beats of ``dw`` bytes in ``sys``.
With two 100G MACs (64 bytes at 322 MHz) and the target at 128 bytes, this is 200 Gb/s.

Receive, per port (in its domain): beats paired into beats of ``dw`` bytes; a packet buffer,
store and forward: a frame is taken whole or dropped whole (when the buffer may not hold a frame
of ``max_bytes``: the MAC does not wait); a frame leaves the buffer once complete, so it leaves
at the port's clock, faster than ``sys`` takes it: in ``sys`` the beats of a frame come one per
cycle. Then the frames of the ports, one at a time, to the target; the source address of each
frame is learned (address -> port).

Transmit: the port of a frame is the one its destination address was learned on (port 0 when
unknown); per port a buffer (store and forward: a MAC sends a frame without gaps), then beats of
``pdw`` bytes.
"""

from migen import *
from functools import reduce
from operator import or_

from litex.gen import *
from litex.soc.interconnect import stream

from exiom.wide import beat_layout

def _be(data, first_byte, length):
    """Big-endian field of a beat (bytes in order, byte 0 first)."""
    return Cat(*[data[8*(first_byte + length - 1 - i):8*(first_byte + length - i)] for i in range(length)])

# Width ---------------------------------------------------------------------------------------------

class UpConverter(LiteXModule):
    """Beats of ``pdw`` bytes to beats of ``n*pdw`` bytes (a frame ends a beat)."""
    def __init__(self, pdw, n):
        dw = n*pdw
        self.sink   = sink   = stream.Endpoint(beat_layout(pdw))
        self.source = source = stream.Endpoint(beat_layout(dw))

        # # #

        k    = Signal(max=n)
        data = Signal(8*dw)
        full = Signal()
        self.comb += sink.ready.eq(~full | source.ready)
        self.sync += [
            If(source.valid & source.ready, full.eq(0)),
            If(sink.valid & sink.ready,
                Case(k, {i: data[8*pdw*i:8*pdw*(i + 1)].eq(sink.data) for i in range(n)}),
                If(sink.last | (k == n - 1),
                    full.eq(1),
                    source.last.eq(sink.last),
                    source.bytes.eq((k << log2_int(pdw)) + sink.bytes),
                    k.eq(0)
                ).Else(
                    k.eq(k + 1)
                )
            )
        ]
        self.comb += [
            source.valid.eq(full),
            source.data.eq(data),
        ]
        # A new frame's first piece does not keep the bytes of the frame before beyond its end.
        self.sync += If(sink.valid & sink.ready & (k == 0), data[8*pdw:].eq(0))

class DownConverter(LiteXModule):
    """Beats of ``n*pdw`` bytes to beats of ``pdw`` bytes (the last one with what is left)."""
    def __init__(self, pdw, n):
        dw = n*pdw
        self.sink   = sink   = stream.Endpoint(beat_layout(dw))
        self.source = source = stream.Endpoint(beat_layout(pdw))

        # # #

        k     = Signal(max=n)
        pbits = log2_int(pdw)
        # Pieces of the beat: the last one is where its bytes end.
        lastk = Signal(max=n)
        self.comb += lastk.eq(Mux(sink.last, (sink.bytes - 1) >> pbits, n - 1))
        end = Signal()
        self.comb += [
            end.eq(k == lastk),
            source.valid.eq(sink.valid),
            Case(k, {i: source.data.eq(sink.data[8*pdw*i:8*pdw*(i + 1)]) for i in range(n)}),
            source.last.eq(sink.last & end),
            source.bytes.eq(Mux(sink.last & end, sink.bytes - (k << pbits), pdw)),
            sink.ready.eq(source.ready & end),
        ]
        self.sync += If(source.valid & source.ready, k.eq(Mux(end, 0, k + 1)))

# Receive -------------------------------------------------------------------------------------------

class RxPort(LiteXModule):
    """In its port's domain (``sys`` here, renamed): beats paired, packet buffer, store and
    forward, frames dropped whole when the buffer may not hold one; frames out whole."""
    def __init__(self, pdw, dw, depth, max_bytes):
        n = dw // pdw
        self.sink   = sink   = stream.Endpoint(beat_layout(pdw))   # From the MAC (no ready).
        self.source = source = stream.Endpoint(beat_layout(dw))
        self.dropped = dropped = Signal(32)
        self.frames  = frames  = Signal(32)

        # # #

        self.up   = up   = UpConverter(pdw, n)
        self.pbuf = pbuf = stream.SyncFIFO(beat_layout(dw), depth, buffered=True)
        max_beats = (max_bytes + dw - 1)//dw + 1

        # Frames start in the buffer only with room for the largest one.
        first = Signal(reset=1)
        drop  = Signal()
        take  = Signal()
        self.comb += [
            sink.connect(up.sink, omit={"ready"}),
            take.eq(Mux(first, pbuf.level <= depth - max_beats, ~drop)),
            pbuf.sink.valid.eq(up.source.valid & take),
            pbuf.sink.data.eq(up.source.data),
            pbuf.sink.last.eq(up.source.last),
            pbuf.sink.bytes.eq(up.source.bytes),
            up.source.ready.eq(1),
        ]
        self.sync += If(up.source.valid,
            first.eq(up.source.last),
            If(first, drop.eq(~take)),
            If(up.source.last,
                If(take, frames.eq(frames + 1)).Else(dropped.eq(dropped + 1))
            )
        )

        # Complete frames in the buffer.
        complete = Signal(max=depth + 1)
        out_mid  = Signal()
        put      = Signal()
        got      = Signal()
        self.comb += [
            put.eq(pbuf.sink.valid & pbuf.sink.last),
            got.eq(source.valid & source.ready & source.last),
            source.valid.eq(pbuf.source.valid & (out_mid | (complete != 0))),
            source.data.eq(pbuf.source.data),
            source.last.eq(pbuf.source.last),
            source.bytes.eq(pbuf.source.bytes),
            pbuf.source.ready.eq(source.ready & (out_mid | (complete != 0))),
        ]
        self.sync += [
            complete.eq(complete + put - got),
            If(source.valid & source.ready, out_mid.eq(~source.last)),
        ]

# Transmit ------------------------------------------------------------------------------------------

class TxPort(LiteXModule):
    """In its port's domain: frames out only when whole in the buffer (``complete`` from the
    writing side), then beats of ``pdw`` bytes."""
    def __init__(self, pdw, dw):
        n = dw // pdw
        self.sink   = sink   = stream.Endpoint(beat_layout(dw))
        self.source = source = stream.Endpoint(beat_layout(pdw))
        self.tokens = tokens = stream.Endpoint([("frame", 1)])   # One per whole frame written.
        self.frames = frames = Signal(32)

        # # #

        self.down = down = DownConverter(pdw, n)
        mid = Signal()
        go  = Signal()
        # The token of a frame and its beats cross separately: a frame starts once its token has
        # been there 4 cycles (its beats are there then).
        seen = Signal(max=5)
        self.sync += If(tokens.valid & ~mid, If(seen != 4, seen.eq(seen + 1))).Else(seen.eq(0))
        self.comb += [
            go.eq(mid | (tokens.valid & (seen == 4))),
            down.sink.valid.eq(sink.valid & go),
            down.sink.data.eq(sink.data),
            down.sink.last.eq(sink.last),
            down.sink.bytes.eq(sink.bytes),
            sink.ready.eq(down.sink.ready & go),
            # The token is taken with the first beat of its frame (not before: it would be lost).
            tokens.ready.eq(~mid & go & sink.valid & down.sink.ready),
            down.source.connect(source),
        ]
        self.sync += If(sink.valid & sink.ready,
            mid.eq(~sink.last),
            If(sink.last, frames.eq(frames + 1))
        )

# Ports ---------------------------------------------------------------------------------------------

class EthPorts(LiteXModule):
    """``ports`` MAC ports (``rx[i]``, ``tx[i]`` in domain ``eth{i}``) and the target's
    ``source`` (to its sink) and ``sink`` (from its source) in ``sys``."""
    def __init__(self, ports=2, pdw=64, dw=128, rx_depth=128, tx_depth=128, cdc_depth=16,
        max_bytes=4096 + 58 + 4, macs=16):
        assert dw % pdw == 0
        n = dw // pdw
        self.rx     = [stream.Endpoint(beat_layout(pdw)) for _ in range(ports)]
        self.tx     = [stream.Endpoint(beat_layout(pdw)) for _ in range(ports)]
        self.source = stream.Endpoint(beat_layout(dw))
        self.sink   = sink   = stream.Endpoint(beat_layout(dw))
        self.rx_frames  = []
        self.rx_dropped = []
        self.tx_frames  = []
        self.misses = misses = Signal(32)   # Frames sent with an unknown destination.

        # # #

        pbits = bits_for(ports - 1) if ports > 1 else 1

        # Receive: per port, then one frame at a time.
        rxq = []
        for i in range(ports):
            rp = ClockDomainsRenamer(f"eth{i}")(RxPort(pdw, dw, rx_depth, max_bytes))
            cdc = ClockDomainsRenamer({"write": f"eth{i}", "read": "sys"})(
                stream.AsyncFIFO(beat_layout(dw), cdc_depth, buffered=True))
            self.add_module(name=f"rx_port{i}", module=rp)
            self.add_module(name=f"rx_cdc{i}", module=cdc)
            self.comb += [
                self.rx[i].connect(rp.sink),
                rp.source.connect(cdc.sink),
            ]
            rxq.append(cdc.source)
            self.rx_frames.append(rp.frames)
            self.rx_dropped.append(rp.dropped)

        # The frames of the ports, then a register stage to the target (the ports' MACs can sit
        # far from it on the chip: the route is a cycle of its own).
        source = stream.Endpoint(beat_layout(dw))
        self.submodules.rx_stage = rx_stage = stream.Buffer(beat_layout(dw))
        self.comb += [source.connect(rx_stage.sink), rx_stage.source.connect(self.source)]
        cur  = Signal(pbits)
        busy = Signal()
        nxt  = Signal(pbits)
        # A port may start a frame once its beats have been there 3 cycles (they keep coming
        # then: the port's buffer sends a whole frame, faster than sys takes it).
        ready_ = []
        for p in range(ports):
            c = Signal(2, name=f"rx_seen{p}")
            self.sync += If(rxq[p].valid, If(c != 3, c.eq(c + 1))).Else(c.eq(0))
            ready_.append(rxq[p].valid & (c == 3))
        # Round robin from the port after the last one.
        pick = Signal(pbits)
        any_ = Signal()
        order = []
        cases = {}
        for c in range(ports):
            sel = None
            for d in range(1, ports + 1):
                p = (c + d) % ports
                sel = If(ready_[p], pick.eq(p)) if sel is None else sel.Elif(ready_[p], pick.eq(p))
            cases[c] = sel
        self.comb += [
            Case(cur, cases),
            any_.eq(reduce(or_, ready_)),
            nxt.eq(Mux(busy, cur, pick)),
        ]
        go = Signal()
        self.comb += go.eq(busy | any_)
        self.comb += Case(nxt, {p: [
            source.valid.eq(rxq[p].valid & go),
            source.data.eq(rxq[p].data),
            source.last.eq(rxq[p].last),
            source.bytes.eq(rxq[p].bytes),
            rxq[p].ready.eq(source.ready & go),
        ] for p in range(ports)})
        first_rx = Signal(reset=1)
        self.sync += If(source.valid & source.ready,
            busy.eq(~source.last),
            cur.eq(nxt),
            first_rx.eq(source.last),
        )

        # Learned addresses: (valid, address, port); new ones replace in turn.
        valid = Array(Signal(name=f"mac_valid{m}") for m in range(macs))
        addr  = Array(Signal(48, name=f"mac_addr{m}") for m in range(macs))
        port  = Array(Signal(pbits, name=f"mac_port{m}") for m in range(macs))
        victim = Signal(max=macs)
        # The source address of a frame received, registered: learned the cycle after.
        l_valid = Signal()
        l_addr  = Signal(48)
        l_port  = Signal(pbits)
        self.sync += [
            l_valid.eq(source.valid & source.ready & first_rx),
            l_addr.eq(_be(source.data, 6, 6)),
            l_port.eq(nxt),
        ]
        l_hits = Signal(macs)
        self.comb += [l_hits[m].eq(valid[m] & (addr[m] == l_addr)) for m in range(macs)]
        self.sync += If(l_valid,
            If(l_hits != 0,
                *[If(l_hits[m], port[m].eq(l_port)) for m in range(macs)]
            ).Else(
                valid[victim].eq(1), addr[victim].eq(l_addr), port[victim].eq(l_port),
                victim.eq(victim + 1)
            )
        )

        # Transmit: a register stage, the port of the frame from its destination, then per port.
        self.submodules.tx_stage = tx_stage = stream.Buffer(beat_layout(dw))
        self.comb += sink.connect(tx_stage.sink)
        b = tx_stage.source
        first_tx = Signal(reset=1)
        hits     = Signal(macs)
        dest     = Signal(pbits)
        dest_r   = Signal(pbits)
        # The lookup of the destination with the beat going into the stage, registered with it
        # (run gh-47484777317: the compare of the address on the stage's output, then the port's
        # ready back to the target, 11 levels, -0.36 ns at 195 MHz after placement).
        s_in = tx_stage.sink
        self.sync += If(s_in.valid & s_in.ready,
            *[hits[m].eq(valid[m] & (addr[m] == _be(s_in.data, 0, 6))) for m in range(macs)])
        self.comb += If(first_tx,
            *[If(hits[m], dest.eq(port[m])) for m in reversed(range(macs))]
        ).Else(dest.eq(dest_r))
        self.sync += If(b.valid & b.ready,
            first_tx.eq(b.last),
            dest_r.eq(dest),
            If(first_tx & (hits == 0), misses.eq(misses + 1))
        )
        cases = {}
        for i in range(ports):
            cdc = ClockDomainsRenamer({"write": "sys", "read": f"eth{i}"})(
                stream.AsyncFIFO(beat_layout(dw), tx_depth, buffered=True))
            tok = ClockDomainsRenamer({"write": "sys", "read": f"eth{i}"})(
                stream.AsyncFIFO([("frame", 1)], 16, buffered=True))
            tp = ClockDomainsRenamer(f"eth{i}")(TxPort(pdw, dw))
            self.add_module(name=f"tx_cdc{i}", module=cdc)
            self.add_module(name=f"tx_tok{i}", module=tok)
            self.add_module(name=f"tx_port{i}", module=tp)
            cases[i] = [
                cdc.sink.valid.eq(b.valid & tok.sink.ready),
                b.ready.eq(cdc.sink.ready & tok.sink.ready),
            ]
            self.comb += [
                cdc.sink.data.eq(b.data),
                cdc.sink.last.eq(b.last),
                cdc.sink.bytes.eq(b.bytes),
                tok.sink.valid.eq(b.valid & b.ready & b.last & (dest == i)),
                cdc.source.connect(tp.sink),
                tok.source.connect(tp.tokens),
                tp.source.connect(self.tx[i]),
            ]
            self.tx_frames.append(tp.frames)
        self.comb += Case(dest, cases)
