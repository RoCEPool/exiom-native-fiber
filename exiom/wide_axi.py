#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Wide ports (``wide.wide_cmd_layout``/``wide.wide_rsp_layout``: lines of ``dw`` bytes, in ``sys``)
on the AXI ports of the card's hard blocks:

- HBM: the lines striped over ``channels`` pseudo-channels (line ``n`` on channel ``n % channels``,
  at line ``n // channels`` of it), each an AXI3 port of 256 bits in its own clock (``hbm``, up to
  450 MHz on the U55C), a line a burst of ``8*dw/256`` beats.
- PCIe: the AXI slave bridge of the DMA IP (XDMA/QDMA, AXI4 of 512 bits at 250 MHz, domain
  ``pcie``): the card reads and writes the host memory, a line a burst of ``8*dw/512`` beats.

What the wide ports promise and AXI does not:

- Read answers in the order of the reads, per port: an order FIFO (port, channel) and a FIFO of
  answers per channel (one AXI ID per channel: a channel answers in order).
- A read after a write of the same line sees the write: AXI does not order reads and writes, a
  controller may serve the read first. A read waits while a write of its line is not acknowledged
  (B) on its channel (``hazards``: a table of the ``max_writes`` writes in flight per channel).
- Writes done (``idle``, with ``track_writes``): every write taken by the ports is acknowledged (B):
  the DMA tells the host a transfer is done only then (PCIe: the host reads its memory after).

Not ordered (as with the DRAM model before): a write after a read of the same line may be served
first; the target and the DMA never do that on the same line but by a race of the requesters.
"""

from functools import reduce
from operator import or_

from migen import *
from migen.genlib.cdc import MultiReg
from migen.genlib.roundrobin import RoundRobin, SP_CE

from litex.gen import *

from litex.soc.interconnect import stream
from litex.soc.interconnect.axi import AXIInterface

from exiom.wide import wide_cmd_layout, wide_rsp_layout

# Helpers ------------------------------------------------------------------------------------------

def _gray(v):
    return v ^ (v >> 1)

def _ungray(g):
    n = len(g)
    b = [None]*n
    b[n - 1] = g[n - 1]
    for i in reversed(range(n - 1)):
        b[i] = b[i + 1] ^ g[i]
    return Cat(*b)

# AXI Engine (one channel, in its own clock) -------------------------------------------------------

class _AXIEngine(LiteXModule):
    """Commands of lines (``cmd``: adr (line of the channel), we) to AXI bursts on ``axi``, the
    data of the writes from ``wdat`` (data, be: one per write, in their order); read answers
    (whole lines) to ``rsp``, in order."""
    def __init__(self, cmd, wdat, rsp, axi, dw, base, max_reads, max_writes, hazards, wcnt_bits=8):
        adw   = len(axi.w.data)
        beats = 8*dw//adw
        assert beats*adw == 8*dw
        lsh   = log2_int(dw)
        cbits = len(cmd.adr)
        self.wdone = Signal(wcnt_bits)   # Writes acknowledged (gray).

        # # #

        aw_hs = Signal()
        ar_hs = Signal()
        b_hs  = Signal()
        self.comb += [
            aw_hs.eq(axi.aw.valid & axi.aw.ready),
            ar_hs.eq(axi.ar.valid & axi.ar.ready),
            b_hs.eq(axi.b.valid & axi.b.ready),
        ]

        # Writes in flight (from AW to B): their lines, in order (one ID: B in the order of AW).
        assert max_writes & (max_writes - 1) == 0
        wcount = Signal(max=max_writes + 1)
        wpush  = Signal(max=max(max_writes, 2))
        wpop   = Signal(max=max(max_writes, 2))
        wadr   = [Signal(cbits, name=f"wadr{j}") for j in range(max_writes)]
        wval   = Signal(max_writes)
        self.sync += [
            wcount.eq(wcount + aw_hs - b_hs),
            If(aw_hs, wpush.eq(wpush + 1)),
            If(b_hs, wpop.eq(wpop + 1)),
        ]
        for j in range(max_writes):
            self.sync += [
                If(b_hs & (wpop == j), wval[j].eq(0)),
                If(aw_hs & (wpush == j), wval[j].eq(1), wadr[j].eq(cmd.adr)),
            ]

        # Read after write: the line of the read at the head compared with the writes in flight,
        # in two register stages (each entry's compare, then their OR: off the paths of the
        # clock), so the read goes two cycles after it reaches the head; at once when no write is
        # in flight. While a read is at the head writes in flight only go (no write is taken): a
        # stale compare only holds a read longer.
        safe = Signal()
        if hazards:
            match = Signal(max_writes)
            hit_r = Signal()
            c1    = Signal()
            c2    = Signal()
            stay  = Signal()
            self.comb += stay.eq(cmd.valid & ~cmd.ready)
            self.sync += [
                match.eq(Cat(*[wval[j] & (wadr[j] == cmd.adr) for j in range(max_writes)])),
                hit_r.eq(match != 0),
                c1.eq(stay),
                c2.eq(c1 & stay),
            ]
            self.comb += safe.eq((wval == 0) | (c2 & ~hit_r))
        else:
            self.comb += safe.eq(1)

        # Commands.
        rd_out = Signal(max=max_reads + 1)
        can_w  = Signal()
        can_r  = Signal()
        size   = log2_int(adw//8)
        self.comb += [
            can_w.eq(cmd.valid & cmd.we & (wcount < max_writes)),
            can_r.eq(cmd.valid & ~cmd.we & (rd_out < max_reads) & safe),
            axi.aw.valid.eq(can_w),
            axi.aw.addr.eq(base + (cmd.adr << lsh)),
            axi.aw.len.eq(beats - 1),
            axi.aw.size.eq(size),
            axi.aw.burst.eq(0b01),
            axi.aw.id.eq(0),
            axi.ar.valid.eq(can_r),
            axi.ar.addr.eq(base + (cmd.adr << lsh)),
            axi.ar.len.eq(beats - 1),
            axi.ar.size.eq(size),
            axi.ar.burst.eq(0b01),
            axi.ar.id.eq(0),
            cmd.ready.eq(aw_hs | ar_hs),
        ]

        # Write data: the beats of the line, once its address has gone (AW before W).
        wsrc  = wdat
        bcnt  = Signal(max=max(beats, 2))
        wlast = Signal()
        ahead = Signal(max=max_writes + 2)   # Addresses gone whose data has not.
        self.sync += ahead.eq(ahead + aw_hs - (wsrc.valid & wsrc.ready))
        self.comb += [
            wlast.eq(bcnt == beats - 1),
            axi.w.valid.eq(wsrc.valid & (ahead != 0)),
            axi.w.data.eq(Array(wsrc.data[adw*k:adw*(k + 1)] for k in range(beats))[bcnt]),
            axi.w.strb.eq(Array(wsrc.be[adw//8*k:adw//8*(k + 1)] for k in range(beats))[bcnt]),
            axi.w.last.eq(wlast),
            wsrc.ready.eq(axi.w.valid & axi.w.ready & wlast),
        ]
        if hasattr(axi.w, "id"):
            self.comb += axi.w.id.eq(0)
        self.sync += If(axi.w.valid & axi.w.ready, If(wlast, bcnt.eq(0)).Else(bcnt.eq(bcnt + 1)))

        # Read data: the beats of a line, then the line.
        rcnt  = Signal(max=max(beats, 2))
        rlast = Signal()
        rbuf  = [Signal(adw, name=f"rbuf{k}") for k in range(beats - 1)]
        self.comb += [
            rlast.eq(rcnt == beats - 1),
            rsp.valid.eq(axi.r.valid & rlast),
            rsp.data.eq(Cat(*rbuf, axi.r.data)),
            axi.r.ready.eq(~rlast | rsp.ready),
            axi.b.ready.eq(1),
        ]
        self.sync += [
            If(axi.r.valid & axi.r.ready,
                If(rlast, rcnt.eq(0)).Else(rcnt.eq(rcnt + 1)),
                Case(rcnt, {k: rbuf[k].eq(axi.r.data) for k in range(beats - 1)})
            ),
            rd_out.eq(rd_out + ar_hs - (rsp.valid & rsp.ready)),
        ]

        # Writes acknowledged, for ``idle`` (counted here, read in ``sys``: gray code).
        bdone = Signal(wcnt_bits)
        self.sync += [
            If(b_hs, bdone.eq(bdone + 1)),
            self.wdone.eq(_gray(bdone + b_hs)),
        ]

# Wide AXI -----------------------------------------------------------------------------------------

class WideAXI(LiteXModule):
    """``ports`` wide ports (``ports[i].cmd``, ``ports[i].rsp``, as ``wide.WideMemory``'s, in
    ``sys``) on ``channels`` AXI ports (``axi[k]``, in domain ``cd``). ``lines``: lines of ``dw``
    bytes addressed. Channel ``k`` at AXI address ``base + k*stride`` (its lines from 0).

    ``max_reads``/``max_writes``: bursts in flight per channel (PCIe: the tags). ``idle`` (with
    ``track_writes``): every write taken is acknowledged."""
    def __init__(self, lines, dw=128, ports=1, channels=1, axi_dw=256, version="axi3", cd="hbm",
        cmd_depth=16, rsp_depth=32, max_reads=32, max_writes=16, order_depth=512, hazards=True,
        base=0, stride=1 << 28, address_width=34, track_writes=False, wdat_depth=4, group=8,
        axi_regs=False, rsp_regs=False, chan_regs=False):
        abits = log2_int(lines, need_pow2=False) if lines > 1 else 1
        assert channels & (channels - 1) == 0
        kb    = log2_int(channels)
        cbits = max(abits - kb, 1)
        pb    = max(bits_for(ports - 1), 1)
        self.dw, self.lines, self.channels, self.cd = dw, lines, channels, cd
        self.ports = []
        self.axi   = []
        self.idle  = Signal(reset=1)

        # # #

        # Ports: commands through a register each way (off the paths of the users).
        srcs = []
        for i in range(ports):
            port = Record([])
            port.cmd = stream.Endpoint(wide_cmd_layout(dw, abits))
            port.rsp = stream.Endpoint(wide_rsp_layout(dw))
            self.ports.append(port)
            buf = stream.Buffer(wide_cmd_layout(dw, abits), pipe_valid=True, pipe_ready=True)
            self.submodules += buf
            self.comb += port.cmd.connect(buf.sink)
            srcs.append(buf.source)

        # One command a cycle, the ports in turn.
        sel   = stream.Endpoint(wide_cmd_layout(dw, abits))
        grant = Signal(pb)
        if ports > 1:
            rr = RoundRobin(ports, SP_CE)
            self.submodules += rr
            self.comb += [
                rr.request.eq(Cat(*[s.valid for s in srcs])),
                rr.ce.eq(~sel.valid | sel.ready),
                grant.eq(rr.grant),
                Case(rr.grant, {i: srcs[i].connect(sel) for i in range(ports)}),
            ]
        else:
            self.comb += srcs[0].connect(sel)

        # To the channels, in groups of ``group`` (a register on the way to each group and on the
        # way back from it: the wide lines do not all meet at one place of the chip). The reads in
        # order: (port, group) here, the channel in each group.
        ng   = max(1, channels//group)
        gsz  = channels//ng
        gb   = log2_int(gsz) if gsz > 1 else 0
        ngb  = max(bits_for(ng - 1), 1)
        order = stream.SyncFIFO([("port", pb), ("g", ngb)], order_depth, buffered=True)
        self.submodules += order
        # Per channel: the commands (line, we), the data of the writes (taken with their command,
        # in their order), the answers of the reads.
        cl = [("adr", cbits), ("we", 1)]
        wl = [("data", 8*dw), ("be", dw)]
        cfifos, wfifos, rfifos, engines = [], [], [], []
        for k in range(channels):
            if cd == "sys":
                # The AXI ports in sys (the HBM's AXI clocks can be any up to 450 MHz): no crossing.
                cf = stream.SyncFIFO(cl, cmd_depth, buffered=True)
                wf = stream.SyncFIFO(wl, wdat_depth, buffered=False)
                rf = stream.SyncFIFO([("data", 8*dw)], rsp_depth, buffered=True)
            else:
                cf = ClockDomainsRenamer({"write": "sys", "read": cd})(stream.AsyncFIFO(cl, cmd_depth, buffered=True))
                wf = ClockDomainsRenamer({"write": "sys", "read": cd})(stream.AsyncFIFO(wl, wdat_depth, buffered=True))
                rf = ClockDomainsRenamer({"write": cd, "read": "sys"})(stream.AsyncFIFO([("data", 8*dw)], rsp_depth, buffered=True))
            axi = AXIInterface(data_width=axi_dw, address_width=address_width, id_width=1, version=version,
                clock_domain=cd)
            if axi_regs:
                # A register slice each way on every AXI channel (``axi_regs``): no path from the
                # hard block's ports into the FIFOs' logic (run gh-47343639675: the HBM's ARREADY
                # and WREADY to the FIFOs' read side in 4 levels, +0.000 ns at 250 MHz).
                inner = AXIInterface(data_width=axi_dw, address_width=address_width, id_width=1, version=version,
                    clock_domain=cd)
                regs = []
                for name in ("aw", "w", "ar"):
                    src, dst = getattr(inner, name), getattr(axi, name)
                    r = stream.Buffer(src.description, pipe_valid=True, pipe_ready=True)
                    regs.append(r)
                    self.comb += [src.connect(r.sink), r.source.connect(dst)]
                for name in ("b", "r"):
                    src, dst = getattr(axi, name), getattr(inner, name)
                    r = stream.Buffer(src.description, pipe_valid=True, pipe_ready=True)
                    regs.append(r)
                    self.comb += [src.connect(r.sink), r.source.connect(dst)]
                for r in regs:
                    self.submodules += r if cd == "sys" else ClockDomainsRenamer(cd)(r)
            else:
                inner = axi
            eng = _AXIEngine(cf.source, wf.source, rf.sink, inner, dw, base + k*stride, max_reads, max_writes, hazards)
            if cd != "sys":
                eng = ClockDomainsRenamer(cd)(eng)
            self.submodules += cf, wf, rf, eng
            cfifos.append(cf)
            wfifos.append(wf)
            if rsp_regs:
                # The answers' ready registered (``rsp_regs``): the merge of a group does not reach
                # the FIFOs' read side (run gh-47343639675: sys's worst path, 6 levels from a
                # FIFO's state to its output register).
                rb = stream.Buffer([("data", 8*dw)], pipe_valid=False, pipe_ready=True)
                self.submodules += rb
                self.comb += rf.source.connect(rb.sink)
                rf = Record([])
                rf.source = rb.source
            rfifos.append(rf)
            engines.append(eng)
            self.axi.append(axi)

        # Line n: channel n % channels, group (n % channels) // gsz, channel n % gsz in it.
        ch  = Signal(max(kb, 1))
        g   = Signal(ngb)
        go  = Signal()
        gl  = [("adr", cbits), ("c", max(gb, 1)), ("we", 1), ("data", 8*dw), ("be", dw)]
        # Both ways registered: a group's FIFOs being full does not reach the ports (run
        # gh-47544176618: a channel FIFO's level to port 0's ready, 7 levels, 4.8 ns of routing
        # across the HBM's channels, -1.02 ns at 195 MHz after placement).
        gbufs = [stream.Buffer(gl, pipe_valid=True, pipe_ready=True) for _ in range(ng)]
        self.submodules += gbufs
        self.comb += [
            ch.eq(sel.adr[:kb] if kb else 0),
            g.eq(ch[gb:] if ng > 1 else 0),
            go.eq(sel.valid & Array(gbuf.sink.ready for gbuf in gbufs)[g] & (sel.we | order.sink.ready)),
            sel.ready.eq(go),
            order.sink.valid.eq(go & ~sel.we),
            order.sink.port.eq(grant),
            order.sink.g.eq(g),
        ]
        for j, gbuf in enumerate(gbufs):
            self.comb += [
                gbuf.sink.valid.eq(go & (g == j)),
                gbuf.sink.adr.eq(sel.adr[kb:] if kb else sel.adr),
                gbuf.sink.c.eq(ch[:gb] if gb else 0),
                gbuf.sink.we.eq(sel.we),
                gbuf.sink.data.eq(sel.data),
                gbuf.sink.be.eq(sel.be),
            ]
        # What the group's dispatch waits for per channel: its register (``chan_regs``), else its
        # FIFOs.
        cbufs = {}
        chan_ready = {}
        for k in range(channels):
            chan_ready[k] = Signal(name=f"chan_ready{k}")
        gouts = []
        for j, gbuf in enumerate(gbufs):
            members = list(range(j*gsz, (j + 1)*gsz))
            gs  = gbuf.source
            gorder = stream.SyncFIFO([("c", max(gb, 1))], max(16, gsz*max_reads*2), buffered=True)
            gout   = stream.Buffer([("data", 8*dw)], pipe_valid=True)
            self.submodules += gorder, gout
            gouts.append(gout)
            ggo = Signal(name=f"ggo{j}")
            self.comb += [
                ggo.eq(gs.valid & Array(chan_ready[k] for k in members)[gs.c] & (gs.we | gorder.sink.ready)),
                gs.ready.eq(ggo),
                gorder.sink.valid.eq(ggo & ~gs.we),
                gorder.sink.c.eq(gs.c),
            ]
            for i, k in enumerate(members):
                f, w = cfifos[k], wfifos[k]
                if chan_regs:
                    # A register each way in front of each channel (``chan_regs``): the group's
                    # dispatch sees registers, not the channel's FIFOs (run gh-47544176618: a
                    # channel FIFO's full flag through the group's choice to the FIFO's write
                    # enable, 6 levels, 4.6 ns of routing, -0.90 ns at 195 MHz).
                    cb = stream.Buffer([("adr", cbits), ("we", 1), ("data", 8*dw), ("be", dw)],
                        pipe_valid=True, pipe_ready=True)
                    self.submodules += cb
                    cgo = Signal(name=f"cgo{k}")
                    self.comb += [
                        cb.sink.valid.eq(ggo & (gs.c == i)),
                        cb.sink.adr.eq(gs.adr),
                        cb.sink.we.eq(gs.we),
                        cb.sink.data.eq(gs.data),
                        cb.sink.be.eq(gs.be),
                        cgo.eq(cb.source.valid & f.sink.ready & (w.sink.ready | ~cb.source.we)),
                        cb.source.ready.eq(cgo),
                        f.sink.valid.eq(cgo),
                        f.sink.adr.eq(cb.source.adr),
                        f.sink.we.eq(cb.source.we),
                        w.sink.valid.eq(cgo & cb.source.we),
                        w.sink.data.eq(cb.source.data),
                        w.sink.be.eq(cb.source.be),
                    ]
                    cbufs[k] = cb
                else:
                    self.comb += [
                        f.sink.valid.eq(ggo & (gs.c == i)),
                        f.sink.adr.eq(gs.adr),
                        f.sink.we.eq(gs.we),
                        w.sink.valid.eq(ggo & (gs.c == i) & gs.we),
                        w.sink.data.eq(gs.data),
                        w.sink.be.eq(gs.be),
                    ]
            for k in members:
                self.comb += chan_ready[k].eq(cbufs[k].sink.ready if chan_regs else
                    cfifos[k].sink.ready & (wfifos[k].sink.ready | ~gs.we))
            # The group's answers, in the order of its reads, through a register.
            go_ = gorder.source
            gtake = Signal(name=f"gtake{j}")
            self.comb += [
                gout.sink.valid.eq(go_.valid & Array(rfifos[k].source.valid for k in members)[go_.c]),
                gout.sink.data.eq(Array(rfifos[k].source.data for k in members)[go_.c]),
                gtake.eq(gout.sink.valid & gout.sink.ready),
                go_.ready.eq(gtake),
            ]
            for i, k in enumerate(members):
                self.comb += rfifos[k].source.ready.eq(gtake & (go_.c == i))

        # Answers: from the group of the read at the head of the order, through a register, to its
        # port.
        o   = order.source
        # With ``rsp_regs`` the ports' ready registered too: the users' ready does not reach the
        # merge (the users may sit in another SLR of the chip).
        out = stream.Buffer([("data", 8*dw), ("port", pb)], pipe_valid=True, pipe_ready=rsp_regs)
        self.submodules += out
        take = Signal()
        self.comb += [
            out.sink.valid.eq(o.valid & Array(x.source.valid for x in gouts)[o.g]),
            out.sink.data.eq(Array(x.source.data for x in gouts)[o.g]),
            out.sink.port.eq(o.port),
            take.eq(out.sink.valid & out.sink.ready),
            o.ready.eq(take),
            out.source.ready.eq(Array(p.rsp.ready for p in self.ports)[out.source.port]),
        ]
        for j, x in enumerate(gouts):
            self.comb += x.source.ready.eq(take & (o.g == j))
        for i, p in enumerate(self.ports):
            self.comb += [
                p.rsp.valid.eq(out.source.valid & (out.source.port == i)),
                p.rsp.data.eq(out.source.data),
            ]

        # Writes done: taken by the ports (here) against acknowledged (the channels).
        if track_writes:
            taken = Signal(8)
            self.sync += If(reduce(or_, [p.cmd.valid & p.cmd.ready & p.cmd.we for p in self.ports]),
                taken.eq(taken + 1))
            assert ports == 1   # One write a cycle at most.
            acked = []
            for k, eng in enumerate(engines):
                g = Signal(8, name=f"wdone_s{k}")
                self.specials += MultiReg(eng.wdone, g, "sys")
                acked.append(_ungray(g))
            total = Signal(8)
            self.comb += [
                total.eq(reduce(lambda a, b: a + b, acked)),
                self.idle.eq(total == taken),
            ]
