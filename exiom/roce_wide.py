#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
RoCE target with a wide data path: one beat of ``dw`` bytes per cycle (512 bits by default), for
the 200 Gb/s network cards of the GPU servers.

The protocol is the one of ``FabricRoCE`` (exiom/roce.py: RC READ and WRITE responder, PSN
checks, ICRC, CNP, memory regions with page tables, protection domains, misses, dirty bits; the
same configuration and status signals, so ``FabricHost`` and the memory tier software drive
either). What changes is how the bytes move:

- Receive: frames as beats (``sink``: ``data``, ``last``, ``bytes``), never held back. The ICRC is
  checked at one beat per cycle (``WideICRC``); the beats of a frame go into a slot of the receive
  buffer (``slots`` slots of one frame of ``pmtu`` payload); a frame whose ICRC is bad, that is
  not for this target, or that comes while every slot is taken is dropped and counted.
- Memory: the pages of the memory server itself are in its DRAM, reached through a wide port
  (``mem``: lines of ``dw`` bytes, one command per cycle, reads answered in order: the port of a
  DRAM controller; ``WideMemory`` is its model). A packet whose address is a multiple of ``dw``
  and whose pages (at most two: a page holds at least ``pmtu``) are both here and resident moves
  one line per cycle: a WRITE of ``n`` lines takes ``n + 2`` cycles of the processing, a READ
  response streams from DRAM to the network at one line per cycle. Other packets (pages of other
  memory servers, reached through the fabric with ``pool``; addresses not multiples of ``dw``)
  move one word at a time, as ``FabricRoCE`` does.
- Transmit: ACK, NAK, CNP and READ responses are queued (``txq``) and sent as beats
  (``source``), the header and the payload lined up in the beats, the ICRC computed at one beat
  per cycle and put after the payload.
- READ: a request is taken at once (its slot given back) as a context of its queue pair (two per
  queue pair: the one being answered and the next). Between the packets it receives, the
  processing queues one response packet of the next queue pair with a context (round robin): the
  READs of several queue pairs, of both ports, go out interleaved packet by packet, and no READ
  holds the receive side. The other packets of a queue pair wait until its READs are answered
  (responses in the order of the requests; a WRITE after a READ does not change what it reads).
  A READ that meets a page not resident reports the miss once and stays: its responses go on
  once the page is in.

200 Gb/s is 25 GB/s: 64 bytes per cycle at 390 MHz, or 128 bytes per cycle (``dw=128``) at
195 MHz. The simulation measures bytes per cycle; the clock reached is the one of the
implementation.
"""

from migen import *

from litex.gen import *

from litex.soc.interconnect import stream

from exiom.fabric import *
from exiom.pool   import *
from exiom.roce   import *
from exiom.wide   import *

# Layouts ------------------------------------------------------------------------------------------

def wide_packet_layout(slot_bits):
    return [("slot", slot_bits), ("length", 16), ("opcode", 8), ("pad", 2), ("ackreq", 1), ("dqpn", 24),
        ("psn", 24), ("va", 64), ("rkey", 32), ("dlen", 32), ("ce", 1)]

def tx_request_layout():
    # wait: sent once the mover has done job ``job`` (the ACK of a write once its data is written).
    return [("op", 8), ("psn", 24), ("aeth", 1), ("syn", 8), ("msn", 24), ("qp", 8), ("paylen", 16),
        ("cnp", 1), ("data", 1), ("wait", 1), ("job", 8)]

def move_layout(dw, slot_bits, sbbits, mabits, dbits):
    """A job of the mover: lines of a WRITE from a receive slot, or of a READ to the lines."""
    return [("write", 1), ("slot", slot_bits), ("rb", sbbits + 1), ("sh", 1), ("beat", 8*dw),
        ("line", mabits), ("lb", mabits), ("lines", 16 - dbits + 1), ("tob", 16 - dbits + 1), ("rem", dbits)]

# RoCE Target (wide) -------------------------------------------------------------------------------

class FabricRoCEWide(LiteXModule):
    """RC responder of RoCEv2 READ and WRITE at one beat of ``dw`` bytes per cycle.

    ``mem``: wide port (``cmd``/``rsp``, ``WideMemory``) to the DRAM of this memory server, which
    holds the pages of node ``node_id`` (global word addresses ``node_id << window_bits | word``).
    ``pool``: ``FabricPool`` (or a port of a ``PoolArbiter``) for the pages of the other nodes.
    """
    def __init__(self, mem, pool, node_id, window_bits, mac, ip, dw=64, qpn_base=0x100, qps=4,
        mrs=4, pt_entries=256, page_bits=12, pmtu=4096, cnp_interval=1024, slots=4, fifo_lines=256,
        crc_impl="table"):
        assert dw in (64, 128)
        assert pmtu in (256, 512, 1024, 2048, 4096) and pmtu % dw == 0
        assert page_bits >= log2_int(pmtu), "A packet spans at most two pages."
        assert slots >= 2 and (slots & (slots - 1)) == 0
        self.pmtu = pmtu
        self.dw   = dw
        self.sink   = sink   = stream.Endpoint(beat_layout(dw))
        self.source = source = stream.Endpoint(beat_layout(dw))

        abits = len(pool.sink.adr)
        self.qp_cfg    = qp_cfg    = Record(qp_cfg_layout())
        self.mr_cfg    = mr_cfg    = Record(mr_cfg_layout(abits))
        self.pt_cfg    = pt_cfg    = Record(pt_cfg_layout(abits))
        self.dirty_cfg = dirty_cfg = Record(dirty_cfg_layout())

        # Status (as FabricRoCE), and the moves of the data.
        self.rx_packets  = rx_packets  = Signal(32)
        self.ignored     = ignored     = Signal(32)
        self.icrc_errors = icrc_errors = Signal(32)
        self.busy_drops  = busy_drops  = Signal(32)
        self.qp_drops    = qp_drops    = Signal(32)
        self.duplicates  = duplicates  = Signal(32)
        self.writes      = writes      = Signal(32)
        self.reads       = reads       = Signal(32)
        self.acks        = acks        = Signal(32)
        self.naks        = naks        = Signal(32)
        self.cnps        = cnps        = Signal(32)
        self.misses      = misses      = Signal(32)
        self.packets     = packets     = Signal(32)
        self.idle        = Signal()
        self.fast_lines  = fast_lines  = Signal(32) # Lines moved one per cycle (written and read).
        self.slow_words  = slow_words  = Signal(32) # Words moved one at a time.
        self.tx_beats    = tx_beats    = Signal(32)
        self.tx_stalls   = tx_stalls   = Signal(32) # Cycles a frame waits for payload lines.

        # # #

        dbits       = log2_int(dw)
        line_words  = dw//4
        lwbits      = log2_int(line_words)
        page_bytes  = 1 << page_bits
        slot_beats  = 1 << max(1, ((pmtu + ROCE_HEADER_RETH + 4 + dw - 1)//dw - 1).bit_length())
        sbbits      = log2_int(slot_beats)
        slot_bits   = log2_int(slots)
        qp_bits     = max(1, (qps - 1).bit_length())
        mr_bits     = max(1, (mrs - 1).bit_length())
        pmtu_bits   = log2_int(pmtu)
        mabits      = len(mem.cmd.adr)

        # Tables (as FabricRoCE).
        # ------------------------
        def table(n, bits, name):
            return Array(Signal(bits, name=f"{name}{i}") for i in range(n))
        # Queue pairs. A flag (one bit) is a register per queue pair. A field of several bits is
        # a table in distributed RAM (``QTable``): read at once at any index, as a register would
        # be, with a depth of logic that does not grow with the number of queue pairs as a
        # multiplexer of registers does; one write a cycle, so a table has one writer: the
        # configuration (t_*) or the processing below (one state at a time).
        class QTable:
            def __init__(table, bits, name):
                table.mem = Memory(bits, max(2, qps), name=name)
                table.wp  = table.mem.get_port(write_capable=True, async_read=True)
                self.specials += table.mem, table.wp
                table.ports = {}
            def __getitem__(table, index):
                if id(index) not in table.ports:
                    port = table.mem.get_port(async_read=True)
                    self.specials += port
                    self.comb += port.adr.eq(index)
                    table.ports[id(index)] = (index, port.dat_r)
                return table.ports[id(index)][1]
            def wr(table, index, value):
                """Statements (combinatorial) writing ``value`` at ``index`` at the end of the cycle."""
                return [table.wp.we.eq(1), table.wp.adr.eq(index), table.wp.dat_w.eq(value)]
        qp_valid = table(qps, 1,  "qp_valid")
        qp_nak   = table(qps, 1,  "qp_nak")
        qp_wact  = table(qps, 1,  "qp_wact")
        # Written by the configuration.
        qp_dqpn  = QTable(24, "qp_dqpn")
        qp_mac   = QTable(48, "qp_mac")
        qp_ip    = QTable(32, "qp_ip")
        qp_sport = QTable(16, "qp_sport")
        qp_pd    = QTable(8,  "qp_pd")
        qp_psn0  = QTable(24, "qp_psn0")   # The expected PSN the configuration gave.
        # Written by the processing. The expected PSN and the MSN are also set by the
        # configuration (to its PSN, to 0): it marks the queue pair (``qp_fresh``), and the
        # processing writes them itself before the first packet of a queue pair so marked
        # (state QP-INIT), as the one writer of these tables.
        qp_epsn  = QTable(24, "qp_epsn")
        qp_msn   = QTable(24, "qp_msn")
        qp_fresh = table(qps, 1, "qp_fresh")
        qp_wva   = QTable(64, "qp_wva")
        qp_wleft = QTable(32, "qp_wleft")
        qp_wmr   = QTable(mr_bits, "qp_wmr")
        # READ contexts: 0 being answered, 1 the next one (per queue pair).
        rc = [dict(v=table(qps, 1, f"rc{k}_v"), va=QTable(64, f"rc{k}_va"), mr=QTable(mr_bits, f"rc{k}_mr"),
                   left=QTable(32, f"rc{k}_left"), psn=QTable(24, f"rc{k}_psn"),
                   msn=QTable(24, f"rc{k}_msn"), first=table(qps, 1, f"rc{k}_first")) for k in range(2)]
        rc_missed = table(qps, 1, "rc_missed")   # The miss of the READ answered is reported.
        mr_valid  = table(mrs, 1,  "mr_valid")
        mr_rkey   = table(mrs, 32, "mr_rkey")
        mr_va     = table(mrs, 64, "mr_va")
        mr_length = table(mrs, 64, "mr_length")
        mr_access = table(mrs, 2,  "mr_access")
        mr_base   = table(mrs, 16, "mr_base")
        mr_pd     = table(mrs, 8,  "mr_pd")
        self.sync += [
            If(qp_cfg.we,
                qp_valid[qp_cfg.index].eq(qp_cfg.valid),
                qp_nak[qp_cfg.index].eq(0),
                qp_wact[qp_cfg.index].eq(0),
                rc[0]["v"][qp_cfg.index].eq(0),
                rc[1]["v"][qp_cfg.index].eq(0),
                rc_missed[qp_cfg.index].eq(0),
            ),
            If(mr_cfg.we,
                mr_valid[mr_cfg.index].eq(mr_cfg.valid),
                mr_rkey[mr_cfg.index].eq(mr_cfg.rkey),
                mr_va[mr_cfg.index].eq(mr_cfg.va),
                mr_length[mr_cfg.index].eq(mr_cfg.length),
                mr_access[mr_cfg.index].eq(mr_cfg.access),
                mr_base[mr_cfg.index].eq(mr_cfg.base),
                mr_pd[mr_cfg.index].eq(mr_cfg.pd),
            ),
        ]

        self.comb += If(qp_cfg.we,
            *qp_dqpn.wr(qp_cfg.index, qp_cfg.dqpn), *qp_mac.wr(qp_cfg.index, qp_cfg.mac),
            *qp_ip.wr(qp_cfg.index, qp_cfg.ip), *qp_sport.wr(qp_cfg.index, qp_cfg.sport),
            *qp_pd.wr(qp_cfg.index, qp_cfg.pd), *qp_psn0.wr(qp_cfg.index, qp_cfg.epsn),
        )

        # Page table: two read ports (the two pages a packet can touch).
        pt    = Memory(abits + 1, pt_entries)
        pt_wr = pt.get_port(write_capable=True)
        pt_a  = pt.get_port()
        pt_b  = pt.get_port()
        self.specials += pt, pt_wr, pt_a, pt_b
        self.comb += [
            pt_wr.we.eq(pt_cfg.we),
            pt_wr.adr.eq(pt_cfg.adr),
            pt_wr.dat_w.eq(Cat(pt_cfg.dat, pt_cfg.resident)),
        ]
        self.dirty = dirty = Array(Signal(name=f"dirty{i}") for i in range(pt_entries))
        self.sync += If(dirty_cfg.we, dirty[dirty_cfg.adr].eq(0))
        self.miss_fifo = miss_fifo = stream.SyncFIFO(miss_layout(), 8)
        self.miss = miss_fifo.source

        # Receive.
        # --------
        def beat_byte(sig, k):
            return sig[8*k:8*k + 8]

        rbuf    = Memory(8*dw, slots*slot_beats)
        rbuf_wr = rbuf.get_port(write_capable=True)
        rbuf_rd = rbuf.get_port()
        rbuf_mv = rbuf.get_port()
        self.specials += rbuf, rbuf_wr, rbuf_rd, rbuf_mv

        self.fifo = fifo = stream.SyncFIFO(wide_packet_layout(slot_bits), slots, buffered=False)
        self.comb += sink.ready.eq(1)

        # The ICRC engine takes the beats as they come; the receive path below sees them
        # WideICRC.LATENCY cycles later, with the ICRC of the frame ready at its last beat.
        rx_icrc = WideICRC(dw, crc_impl)
        self.submodules += rx_icrc
        t_in    = Signal(16 - dbits)
        flen_in = Signal(16)
        first_in = Signal(reset=1)
        self.comb += [
            rx_icrc.data.eq(sink.data),
            rx_icrc.first.eq(first_in),
            rx_icrc.valid.eq(sink.valid),
            rx_icrc.advance.eq(sink.valid),
            rx_icrc.length.eq(Mux(first_in, 14 + Cat(sink.data[8*17:8*18], sink.data[8*16:8*17]), flen_in)),
        ]
        self.sync += If(sink.valid,
            t_in.eq(Mux(sink.last, 0, t_in + 1)),
            first_in.eq(sink.last),
            If(first_in, flen_in.eq(rx_icrc.length)),
        )
        # Length checks on the incoming beats too, given with the beats: the frame has the length
        # its IP header says, at least the headers and the ICRC (lenok), fits in a slot (fitok).
        # And where the received ICRC is (ioff: from the start of the beat before).
        rx_beat = beat_layout(dw) + [("lenok", 1), ("fitok", 1), ("ioff", dbits + 2)]
        head = stream.Endpoint(rx_beat)
        self.comb += [
            head.valid.eq(sink.valid), head.data.eq(sink.data), head.last.eq(sink.last), head.bytes.eq(sink.bytes),
            head.lenok.eq((((t_in << dbits) + sink.bytes) == rx_icrc.length) & (rx_icrc.length >= ROCE_HEADER + 4)),
            head.fitok.eq(rx_icrc.length <= slot_beats*dw),
            head.ioff.eq(rx_icrc.length - 4 - (t_in << dbits) + dw),
        ]
        stages = [head] + [stream.Endpoint(rx_beat) for _ in range(WideICRC.LATENCY)]
        for i in range(WideICRC.LATENCY):
            self.sync += [stages[i + 1].valid.eq(stages[i].valid), stages[i + 1].data.eq(stages[i].data),
                stages[i + 1].last.eq(stages[i].last), stages[i + 1].bytes.eq(stages[i].bytes),
                stages[i + 1].lenok.eq(stages[i].lenok), stages[i + 1].fitok.eq(stages[i].fitok),
                stages[i + 1].ioff.eq(stages[i].ioff)]
        rxd = stages[-1]

        # Slots: each busy from the frame it takes until it is given back, by the processing (a
        # packet done with at once) or by the mover (a WRITE once its lines are written). They
        # are not given back in the order they were taken: a frame goes into a slot found free,
        # never into "the next one" (it could still be read by the mover).
        busy      = Signal(slots)
        accept    = Signal()
        release_d = Signal()                    # A slot given back by the processing (e.slot).
        release_m = Signal()                    # A slot given back by the mover.
        release_m_slot = Signal(slot_bits)
        # Slots given back are free a cycle later (taking a slot waits that cycle more at most).
        rel_d = Signal(); rel_d_s = Signal(slot_bits)
        rel_m = Signal(); rel_m_s = Signal(slot_bits)
        any_free = Signal()
        wnext    = Signal(slot_bits)
        self.comb += [
            any_free.eq(busy != (1 << slots) - 1),
            # The lowest free slot (the later statements win).
            *[If(~busy[k], wnext.eq(k)) for k in reversed(range(slots))],
        ]
        t      = Signal(16 - dbits)             # Beat in the frame.
        first  = Signal()
        hdr    = Signal(8*2*dw)                 # The first two beats (headers).
        wslot  = Signal(slot_bits)              # Slot of the frame (from its first beat).
        ws_now = Signal(slot_bits)
        taking = Signal()
        take   = Signal()
        flen   = Signal(16)                     # Length the IP header gives.
        flen_now = Signal(16)
        self.comb += [
            first.eq(t == 0),
            take.eq(Mux(first, fifo.sink.ready & any_free, taking)),
            ws_now.eq(Mux(first, wnext, wslot)),
            flen_now.eq(Mux(first, 14 + Cat(beat_byte(rxd.data, 17), beat_byte(rxd.data, 16)), flen)),
        ]


        # Headers: of beat 0 and 1, with the current beat when it is one of them.
        hdr_now = Signal(8*2*dw)
        self.comb += [
            hdr_now.eq(hdr),
            If(t == 0, hdr_now[:8*dw].eq(rxd.data)),
            If(t == 1, hdr_now[8*dw:].eq(rxd.data)),
        ]
        def be(first_byte, length):
            return Cat(*[hdr_now[8*(first_byte + length - 1 - i):8*(first_byte + length - i)] for i in range(length)])

        # ICRC received: 4 bytes at N - 4, in this beat or across the last two.
        # Taken a stage before, a register with the beat here.
        pre       = stages[-2]
        pre_prev  = Signal(8*dw)
        rx_window = Signal(16*dw)
        icrc_cut  = Signal(32)
        icrc_rx   = Signal(32)
        self.comb += [
            rx_window.eq(Cat(pre_prev, pre.data)),
            Case(pre.ioff, {k: icrc_cut.eq(rx_window[8*k:8*k + 32]) for k in range(dw - 2, 2*dw - 4, 4)}),
        ]
        self.sync += If(pre.valid, pre_prev.eq(pre.data), icrc_rx.eq(icrc_cut))

        # Addresses and ports (in the first beat), checked a stage before too.
        pre_t  = Signal()   # Not the first beat.
        hdr_ok = Signal()
        def pbe(first_byte, length):
            return Cat(*[pre.data[8*(first_byte + length - 1 - i):8*(first_byte + length - i)] for i in range(length)])
        self.sync += If(pre.valid,
            pre_t.eq(~pre.last),
            If(~pre_t, hdr_ok.eq(
                (pbe(0, 6) == mac) & (pbe(12, 2) == 0x0800) & (pbe(14, 1) == 0x45) & (pbe(23, 1) == 17) &
                (pbe(30, 4) == ip) & (pbe(36, 2) == ROCE_PORT)))
        )

        mine = Signal()
        self.comb += mine.eq(
            hdr_ok & rxd.lenok)
        fits = Signal()
        self.comb += fits.eq(t < slot_beats)
        icrc_ok = Signal()
        self.comb += icrc_ok.eq(icrc_rx == rx_icrc.icrc)

        self.comb += [
            rbuf_wr.adr.eq(Cat(t[:sbbits], ws_now)),
            rbuf_wr.dat_w.eq(rxd.data),
            rbuf_wr.we.eq(rxd.valid & take & fits),
            fifo.sink.slot.eq(ws_now),
            fifo.sink.length.eq(flen_now),
            fifo.sink.opcode.eq(be(42, 1)),
            fifo.sink.pad.eq(hdr_now[8*43 + 4:8*43 + 6]),
            fifo.sink.ackreq.eq(hdr_now[8*50 + 7]),
            fifo.sink.dqpn.eq(be(47, 3)),
            fifo.sink.psn.eq(be(51, 3)),
            fifo.sink.va.eq(be(54, 8)),
            fifo.sink.rkey.eq(be(62, 4)),
            fifo.sink.dlen.eq(be(66, 4)),
            fifo.sink.ce.eq(hdr_now[8*15:8*15 + 2] == 0b11),
            fifo.sink.valid.eq(rxd.valid & rxd.last & mine & icrc_ok & take & rxd.fitok),
            accept.eq(fifo.sink.valid),
        ]
        self.sync += If(rxd.valid,
            If(t == 0, hdr[:8*dw].eq(rxd.data), flen.eq(flen_now), taking.eq(fifo.sink.ready & any_free),
                wslot.eq(wnext)),
            If(t == 1, hdr[8*dw:].eq(rxd.data)),
            t.eq(t + 1),
            If(rxd.last,
                t.eq(0),
                If(~mine | ~rxd.fitok,
                    ignored.eq(ignored + 1)
                ).Elif(~icrc_ok,
                    icrc_errors.eq(icrc_errors + 1)
                ).Elif(~take,
                    busy_drops.eq(busy_drops + 1)
                ).Else(
                    rx_packets.eq(rx_packets + 1)
                )
            )
        )

        # Transmit.
        # ---------
        self.txq = txq = stream.SyncFIFO(tx_request_layout(), 8, buffered=True)
        jobs_done = Signal(8)
        self.lines = lines = stream.SyncFIFO([("data", 8*dw)], fifo_lines, buffered=True)
        r = txq.source

        tq = Signal(qp_bits)
        self.comb += tq.eq(r.qp)
        hlen   = Signal(8)
        paylen = Signal(16)
        iplen  = Signal(16)
        flen_tx = Signal(16)
        dip    = Signal(32)
        dmac   = Signal(48)
        dqpn   = Signal(24)
        sport  = Signal(16)
        udplen = Signal(16)
        bpsn   = Signal(24)
        csum   = Signal(20)
        csum1  = Signal(17)
        csum2  = Signal(16)
        self.comb += [
            hlen.eq(Mux(r.aeth, ROCE_HEADER_AETH, ROCE_HEADER)),
            paylen.eq(r.paylen),
            iplen.eq(hlen - 14 + paylen + 4),
            flen_tx.eq(hlen + paylen + 4),
            dip.eq(qp_ip[tq]),
            dmac.eq(qp_mac[tq]),
            dqpn.eq(qp_dqpn[tq]),
            sport.eq(qp_sport[tq]),
            udplen.eq(iplen - 20),
            bpsn.eq(Mux(r.cnp, 0, r.psn)),
            csum.eq(0x4502 + iplen + 0x4000 + 0x4011 + (ip >> 16) + (ip & 0xffff) + dip[16:] + dip[:16]),
            csum1.eq(csum[:16] + csum[16:]),
            csum2.eq(~(csum1[:16] + csum1[16:])),
        ]
        hdr_bytes = []
        def put(value, length):
            for i in range(length):
                hdr_bytes.append(Constant((value >> 8*(length - 1 - i)) & 0xff, 8) if isinstance(value, int)
                    else value[8*(length - 1 - i):8*(length - i)])
        put(dmac, 6); put(mac, 6); put(0x0800, 2)
        put(0x45, 1); put(0x02, 1); put(iplen, 2); put(0, 2); put(0x4000, 2); put(64, 1); put(17, 1)
        put(csum2, 2); put(ip, 4); put(dip, 4)
        put(sport, 2); put(ROCE_PORT, 2); put(udplen, 2); put(0, 2)
        put(r.op, 1); put(0, 1); put(0xffff, 2); put(0, 1); put(dqpn, 3)
        put(0, 1); put(bpsn, 3)
        put(r.syn, 1); put(r.msn, 3)
        assert len(hdr_bytes) == ROCE_HEADER_AETH
        header = Signal(8*ROCE_HEADER_AETH)
        self.comb += header.eq(Cat(*hdr_bytes))

        tt       = Signal(16 - dbits)   # Beat of the frame being sent.
        pbeats   = Signal(16 - dbits)   # Payload lines of the frame.
        nbeats   = Signal(16 - dbits)   # Beats of the frame.
        prevpay  = Signal(8*dw)
        curpay   = Signal(8*dw)
        need     = Signal()
        self.comb += [
            pbeats.eq(Mux(r.data, (paylen + dw - 1) >> dbits, 0)),
            nbeats.eq((flen_tx + dw - 1) >> dbits),
            need.eq(tt < pbeats),
            curpay.eq(Mux(need, lines.source.data, 0)),
        ]
        plain = Signal(8*dw)   # The beat without its ICRC.
        b54   = Signal(8*dw)
        b58   = Signal(8*dw)
        self.comb += [
            b54.eq(Mux(tt == 0, Cat(header[:8*54], curpay[:8*(dw - 54)]), Cat(prevpay[8*(dw - 54):], curpay[:8*(dw - 54)]))),
            b58.eq(Mux(tt == 0, Cat(header[:8*58], curpay[:8*(dw - 58)]), Cat(prevpay[8*(dw - 58):], curpay[:8*(dw - 58)]))),
            plain.eq(Mux(r.aeth, b58, b54)),
        ]
        # CNP: 16 bytes of zeros after the BTH (the payload of zeros): nothing more to do.

        # The beats go through a FIFO to the output, the ICRC engine taking them as they enter
        # it: the beats with ICRC bytes wait at the output for the ICRC of their frame (once
        # the FIFO holds WideICRC.LATENCY beats, they do not).
        ipos   = Signal(16)
        ibeat  = Signal(16 - dbits)
        ioff   = Signal(dbits)
        self.comb += [
            ipos.eq(flen_tx - 4),
            ibeat.eq(ipos >> dbits),
            ioff.eq(ipos[:dbits]),
        ]
        obuf = stream.SyncFIFO(beat_layout(dw) + [("role", 2), ("ioff", dbits)], 8, buffered=False)
        iq   = stream.SyncFIFO([("icrc", 32)], 16, buffered=False)
        self.submodules += obuf, iq
        tx_icrc = WideICRC(dw, crc_impl)
        self.submodules += tx_icrc
        tx_go = Signal()
        self.comb += [
            tx_icrc.data.eq(plain),
            tx_icrc.first.eq(tt == 0),
            tx_icrc.valid.eq(obuf.sink.valid),
            tx_icrc.advance.eq(tx_go),
            tx_icrc.length.eq(flen_tx),
            iq.sink.valid.eq(tx_icrc.done),
            iq.sink.icrc.eq(tx_icrc.icrc),
        ]
        gate = Signal()
        self.comb += gate.eq(~r.wait | ~(jobs_done - r.job)[7])
        self.comb += [
            obuf.sink.valid.eq(r.valid & gate & (~need | lines.source.valid)),
            obuf.sink.data.eq(plain),
            obuf.sink.last.eq(tt == nbeats - 1),
            obuf.sink.bytes.eq(flen_tx - ((nbeats - 1) << dbits)),
            obuf.sink.role.eq(Mux(tt == ibeat, 1, Mux(tt == ibeat + 1, 2, 0))),
            obuf.sink.ioff.eq(ioff),
            tx_go.eq(obuf.sink.valid & obuf.sink.ready),
            lines.source.ready.eq(tx_go & need),
            r.ready.eq(tx_go & obuf.sink.last),
        ]
        self.sync += [
            If(r.valid & need & ~lines.source.valid, tx_stalls.eq(tx_stalls + 1)),
            If(tx_go,
                prevpay.eq(curpay),
                tt.eq(tt + 1),
                If(obuf.sink.last, tt.eq(0))
            )
        ]

        # Output: ICRC at N - 4, its bytes in the beat of role 1, the rest in the next one.
        ob    = obuf.source
        icrc  = iq.source.icrc
        out   = Signal(8*dw)
        ready = Signal()
        self.comb += [
            out.eq(ob.data),
            If(ob.role == 1,
                Case(ob.ioff, {k: [out[8*(k + i):8*(k + i + 1)].eq(icrc[8*i:8*(i + 1)])
                    for i in range(min(4, dw - k))] for k in range(2, dw, 4)})
            ).Elif(ob.role == 2,
                Case(ob.ioff, {k: [out[8*i:8*(i + 1)].eq(icrc[8*(dw - k + i):8*(dw - k + i + 1)])
                    for i in range(max(0, k + 4 - dw))] for k in range(2, dw, 4)})
            ),
            ready.eq((ob.role == 0) | iq.source.valid),
            source.valid.eq(ob.valid & ready),
            source.data.eq(out),
            source.last.eq(ob.last),
            source.bytes.eq(ob.bytes),
            ob.ready.eq(source.ready & ready),
            iq.source.ready.eq(source.valid & source.ready & ob.last),
        ]
        self.sync += If(source.valid & source.ready, tx_beats.eq(tx_beats + 1))

        # Memory port: answers of reads to the payload lines (0) or to the word path (1).
        dest = stream.SyncFIFO([("slow", 1)], fifo_lines, buffered=False)
        self.submodules += dest
        inflight = Signal(max=fifo_lines + 1)
        rd_issue = Signal()  # A read of a payload line issued this cycle.
        slow_rsp = Signal()
        slow_dat = Signal(8*dw)
        self.comb += [
            dest.source.ready.eq(mem.rsp.valid),
            lines.sink.valid.eq(mem.rsp.valid & ~dest.source.slow),
            lines.sink.data.eq(mem.rsp.data),
            mem.rsp.ready.eq(1),
        ]
        self.sync += [
            slow_rsp.eq(mem.rsp.valid & dest.source.slow),
            If(mem.rsp.valid & dest.source.slow, slow_dat.eq(mem.rsp.data)),
            inflight.eq(inflight + rd_issue - (mem.rsp.valid & ~dest.source.slow)),
        ]
        room = Signal()
        self.comb += room.eq(lines.level + inflight + 1 < fifo_lines)
        slow_rd = Signal()  # The read issued is one of the word path.
        self.comb += [
            dest.sink.valid.eq(mem.cmd.valid & mem.cmd.ready & ~mem.cmd.we),
            dest.sink.slow.eq(slow_rd),
            rd_issue.eq(mem.cmd.valid & mem.cmd.ready & ~mem.cmd.we & ~slow_rd),
        ]

        # Processing: one packet at a time.
        # ---------------------------------
        e = fifo.source
        # The checks of the packet that depend on it and the configuration only (queue pair,
        # region found by its R_Key and its range, lengths) are registers, from the packet at the
        # head of the queue one or two cycles before: the decision (DECIDE, after IDLE and CHECK)
        # uses them.
        cq    = Signal(qp_bits)
        q_c   = Signal(qp_bits)
        q     = Signal(qp_bits)
        qok_c = Signal()
        qok   = Signal()
        self.comb += [
            q_c.eq(e.dqpn - qpn_base),
            qok_c.eq((e.dqpn >= qpn_base) & (e.dqpn < qpn_base + qps) & qp_valid[q_c]),
        ]
        self.sync += [q.eq(q_c), qok.eq(qok_c)]
        epsn = Signal(24)
        diff = Signal(24)
        inorder = Signal()
        dup     = Signal()
        self.comb += diff.eq(e.psn - epsn)
        # The state of the packet's queue pair, read with q_c into registers (as q): the decision
        # starts from registers whatever the number of queue pairs. They are those of the queue
        # pair when DECIDE comes: the packet has been at the head of the queue for two cycles
        # (IDLE, CHECK), in which the processing writes nothing of a queue pair.
        msn_q = Signal(24); wva_q = Signal(64); wmr_q = Signal(mr_bits)
        nak_q = Signal();   rc0_q = Signal();   rc1_q = Signal(); fresh_q = Signal()
        self.sync += [
            epsn.eq(qp_epsn[q_c]), msn_q.eq(qp_msn[q_c]), wva_q.eq(qp_wva[q_c]), wmr_q.eq(qp_wmr[q_c]),
            nak_q.eq(qp_nak[q_c]), rc0_q.eq(rc[0]["v"][q_c]), rc1_q.eq(rc[1]["v"][q_c]),
            fresh_q.eq(qp_fresh[q_c]),
        ]
        # Registers too: the queue pair state is the one the decision sees (packets go through
        # IDLE and CHECK before DECIDE, the decision of the packet before being over).
        self.sync += [
            inorder.eq(diff == 0),
            dup.eq(diff[23]),
        ]
        op = e.opcode
        w_first = Signal(); w_middle = Signal(); w_last = Signal(); w_only = Signal(); rd = Signal()
        is_write = Signal(); has_reth = Signal(); short = Signal()
        hlen_rx = Signal(8)
        pay     = Signal(16)
        self.comb += [
            w_first.eq(op == ROCE_WRITE_FIRST),
            w_middle.eq(op == ROCE_WRITE_MIDDLE),
            w_last.eq(op == ROCE_WRITE_LAST),
            w_only.eq(op == ROCE_WRITE_ONLY),
            rd.eq(op == ROCE_READ_REQUEST),
            is_write.eq(w_first | w_middle | w_last | w_only),
            has_reth.eq(w_first | w_only | rd),
            hlen_rx.eq(Mux(has_reth, ROCE_HEADER_RETH, ROCE_HEADER)),
            short.eq(e.length < hlen_rx + 4),
        ]
        self.sync += pay.eq(e.length - hlen_rx - 4)
        # Regions, in two cycles: the R_Key and protection domain matches and the range bounds,
        # then the range checks and the region found (the first one matching).
        hit     = Signal(mr_bits)
        hits    = Signal(mrs)
        hits_r  = Signal(mrs)
        allowed = Signal(mrs)
        for m in range(mrs):
            ge  = Signal(name=f"mr_ge{m}")
            end = Signal(66, name=f"mr_end{m}")
            self.sync += [
                hits_r[m].eq(mr_valid[m] & (mr_rkey[m] == e.rkey) & (mr_pd[m] == qp_pd[q_c])),
                ge.eq(e.va >= mr_va[m]),
                end.eq(e.va - mr_va[m] + e.dlen),
                allowed[m].eq(ge & (end <= mr_length[m])),
            ]
        hit_c = Signal(mr_bits)
        self.comb += If(hits_r != 0, *[If(hits_r[m], hit_c.eq(m)) for m in reversed(range(mrs))])
        self.sync += [hits.eq(hits_r), hit.eq(hit_c)]
        mr_ok_rd = Signal()
        mr_ok_wr = Signal()
        self.comb += [
            mr_ok_rd.eq((e.dlen == 0) | ((hits != 0) & Array(allowed[m] for m in range(mrs))[hit] & mr_access[hit][0])),
            mr_ok_wr.eq((e.dlen == 0) | ((hits != 0) & Array(allowed[m] for m in range(mrs))[hit] & mr_access[hit][1])),
        ]
        aligned = Signal()
        self.sync += aligned.eq((e.pad == 0) & ((e.length - hlen_rx)[:2] == 0) & ~short &
            (~has_reth | ((e.va[:2] == 0) & (e.dlen[:2] == 0))))
        npkts = Signal(24)
        self.sync += npkts.eq(Mux(e.dlen == 0, 1, (e.dlen + pmtu - 1)[pmtu_bits:]))

        # The queue pair's write state a cycle earlier, from q_c (as q), so the checks below start
        # from registers (Yosys: qp_wleft[q] to bad_next was the target's longest path, 14 levels).
        wl_r     = Signal(32)
        wl_small = Signal()
        wact_r   = Signal()
        self.sync += [
            wl_r.eq(qp_wleft[q_c]),
            wl_small.eq(qp_wleft[q_c] <= pmtu),
            wact_r.eq(qp_wact[q_c]),
        ]
        bad_first = Signal()   # WRITE FIRST / ONLY invalid.
        bad_next  = Signal()   # WRITE MIDDLE / LAST invalid.
        psn1      = Signal(24)
        psnn      = Signal(24)
        self.sync += [
            bad_first.eq(~aligned | qp_wact[q] |
                (w_first & ((pay != pmtu) | (e.dlen <= pmtu))) |
                (w_only & (pay != e.dlen))),
            bad_next.eq(~aligned | ~wact_r |
                (w_middle & ((pay != pmtu) | wl_small)) |
                (w_last & ((pay != wl_r) | (pay == 0)))),
            psn1.eq(e.psn + 1),
            psnn.eq(e.psn + npkts),
        ]

        cnp_timer = Signal(max=cnp_interval + 1)
        cnp_done  = Signal()
        self.sync += If(cnp_timer != 0, cnp_timer.eq(cnp_timer - 1))

        # Registers of the packet being moved.
        cva    = Signal(64)    # Virtual address.
        cmr    = Signal(mr_bits)
        clen   = Signal(16)    # Payload bytes (write) / packet bytes (read).
        sh_rx  = Signal()      # Write: payload at 70 (RETH) rather than 54.
        rnext  = Signal(sbbits + 1)
        rslot  = Signal(slot_bits)
        prevb  = Signal(8*dw)
        line   = Signal(mabits)
        lb     = Signal(mabits)        # First line of the second page.
        left   = Signal(16 - dbits + 1) # Lines left.
        tob    = Signal(16 - dbits + 1) # Lines left in the first page.
        rleft  = Signal(32)
        rpsn   = Signal(24)
        rfirst = Signal()

        # Page table reads: in WRITE-ADDR for the packet, in READ-NEXT from the next response, else from
        # ``cva``/``cmr`` (the word path).
        pva  = Signal(64)
        pmr  = Signal(mr_bits)
        plen = Signal(16)
        offa = Signal(64)
        offb = Signal(64)
        ea   = Signal(16)
        eb   = Signal(16)
        sa   = Signal(page_bits + 16)
        sb   = Signal(page_bits + 17)
        mr_off = [Signal(16, name=f"mr_off{i}") for i in range(mrs)]
        mr_lo  = [Signal(page_bits, name=f"mr_lo{i}") for i in range(mrs)]
        self.sync += [mr_off[i].eq(mr_base[i] - mr_va[i][page_bits:page_bits + 16]) for i in range(mrs)]
        self.sync += [mr_lo[i].eq(mr_va[i][:page_bits]) for i in range(mrs)]
        mr_off = Array(mr_off)
        mr_lo  = Array(mr_lo)
        # The page table's addresses through a register (the reads answer two cycles after the
        # state that sets pva: each such state is held two cycles before its answers are used).
        ea_q = Signal(16)
        eb_q = Signal(16)
        self.sync += [ea_q.eq(ea), eb_q.eq(eb)]
        self.comb += [
            offa.eq(pva - mr_va[pmr]),
            offb.eq(pva - mr_va[pmr] + Mux(plen == 0, 0, plen - 1)),
            # The entries (16 bits) without the 64-bit subtraction on the way to the page table's
            # address (run gh-47484777317: 14 levels, -0.39 ns at 195 MHz after placement):
            # base + (va' - va) >> page_bits == (base - va >> page_bits) + va' >> page_bits - (va'
            # below va within the page), modulo 2**16. mr_off: base - va >> page_bits, a register
            # per region.
            sa.eq(pva[:page_bits + 16]),
            sb.eq(pva[:page_bits + 16] + Mux(plen == 0, 0, plen - 1)),
            ea.eq(mr_off[pmr] + sa[page_bits:] - (sa[:page_bits] < mr_lo[pmr])),
            eb.eq(mr_off[pmr] + sb[page_bits:page_bits + 16] - (sb[:page_bits] < mr_lo[pmr])),
            pt_a.adr.eq(ea_q),
            pt_b.adr.eq(eb_q),
        ]
        ga = Signal(abits); gb = Signal(abits); resa = Signal(); resb = Signal()
        loca = Signal(); locb = Signal()
        self.comb += [
            ga.eq(pt_a.dat_r[:abits]), resa.eq(pt_a.dat_r[abits]),
            gb.eq(pt_b.dat_r[:abits]), resb.eq(pt_b.dat_r[abits]),
            loca.eq(ga[window_bits:] == node_id),
            locb.eq(gb[window_bits:] == node_id),
        ]
        # Entries of the last page table read (for the dirty bits, the misses).
        ea_r = Signal(16); eb_r = Signal(16)
        offa_r = Signal(64)
        self.sync += [ea_r.eq(ea), eb_r.eq(eb), offa_r.eq(offa)]

        def line_of(g):
            return g[lwbits:window_bits]

        # Receive buffer reads.
        rd_adr  = Signal(sbbits + 1)
        rd_slot = Signal(slot_bits)
        self.comb += rbuf_rd.adr.eq(Cat(rd_adr[:sbbits], rd_slot))

        # Transmit requests.
        s_op = Signal(8); s_psn = Signal(24); s_aeth = Signal(); s_syn = Signal(8); s_msn = Signal(24)
        s_len = Signal(16); s_cnp = Signal(); s_data = Signal()
        self.comb += [
            txq.sink.op.eq(s_op), txq.sink.psn.eq(s_psn), txq.sink.aeth.eq(s_aeth),
            txq.sink.syn.eq(s_syn), txq.sink.msn.eq(s_msn), txq.sink.qp.eq(cq),
            txq.sink.paylen.eq(s_len), txq.sink.cnp.eq(s_cnp), txq.sink.data.eq(s_data),
            txq.sink.wait.eq(0), txq.sink.job.eq(0),
        ]
        after = Signal(2)  # After SEND: 0 IDLE, 1 POP, 2 READ-DONE, 3 READ-ABORT.
        def send(opcode, psn, aeth, syn, msn, length=0, cnp=0, then=1):
            return [NextValue(s_op, opcode), NextValue(s_psn, psn), NextValue(s_aeth, aeth),
                NextValue(s_syn, syn), NextValue(s_msn, msn), NextValue(s_len, length),
                NextValue(s_cnp, cnp), NextValue(s_data, 0), NextValue(after, then), NextState("SEND")]
        def nak(syndrome, psn, msn):
            return [NextValue(naks, naks + 1)] + send(ROCE_ACK, psn, 1, syndrome, msn)
        def fatal(syndrome, psn, next_psn, qi):
            return [*qp_epsn.wr(qi, next_psn), NextValue(qp_wact[qi], 0)] + nak(syndrome, psn, msn_q)

        # End of a write packet: its queue pair (the data is placed, or is being placed by the mover).
        def write_book():
            return [
                *qp_epsn.wr(cq, psn1),
                If(w_first | w_middle,
                    NextValue(qp_wact[cq], 1),
                    *qp_wva.wr(cq, cva + clen),
                    *qp_wmr.wr(cq, cmr),
                    *qp_wleft.wr(cq, Mux(w_first, e.dlen, wl_r) - clen)
                ).Else(
                    NextValue(qp_wact[cq], 0),
                    *qp_wleft.wr(cq, 0),
                    *qp_msn.wr(cq, msn_q + 1),
                    NextValue(writes, writes + 1)
                ),
            ]
        need_ack = Signal()
        self.comb += need_ack.eq(w_last | w_only | e.ackreq)
        def write_done():
            return write_book() + [
                If(need_ack,
                    NextValue(acks, acks + 1),
                    *send(ROCE_ACK, e.psn, 1, ROCE_SYN_ACK, msn_q + (w_last | w_only))
                ).Else(
                    e.ready.eq(1),
                    NextValue(packets, packets + 1),
                    NextValue(cnp_done, 0),
                    NextState("IDLE")
                )
            ]

        # Word path registers.
        wi     = Signal(16)      # Word.
        wword  = Signal(32)
        wb0    = Signal(8*dw)
        wline_data = Signal(8*dw)  # Read: the line being filled.
        sbuf    = Memory(8*dw, pmtu//dw)
        sbuf_wr = sbuf.get_port(write_capable=True)
        sbuf_rd = sbuf.get_port()
        self.specials += sbuf, sbuf_wr, sbuf_rd
        sidx = Signal(16 - dbits + 1)
        self.comb += [sbuf_wr.adr.eq(wi[lwbits:]), sbuf_wr.dat_w.eq(wline_data), sbuf_rd.adr.eq(sidx)]

        # Mover jobs.
        self.jobs = jobs = stream.SyncFIFO(move_layout(dw, slot_bits, sbbits, mabits, dbits), 4, buffered=False)
        jobs_pushed = Signal(8)
        fast_push   = Signal()   # The packet goes to the mover (the mover gives its slot back).
        m_idle      = Signal()   # Mover idle, no job waiting: the word path may use the memory port.
        self.comb += release_d.eq(e.valid & e.ready & ~fast_push)
        self.sync += [
            rel_d.eq(release_d), rel_d_s.eq(e.slot),
            rel_m.eq(release_m), rel_m_s.eq(release_m_slot),
            busy.eq((busy | Mux(accept, Constant(1, slots) << ws_now, 0)) &
                ~Mux(rel_d, Constant(1, slots) << rel_d_s, 0) & ~Mux(rel_m, Constant(1, slots) << rel_m_s, 0)),
        ]

        # READ contexts: the next queue pair to answer (round robin from the last one).
        rc_any  = Signal()
        rr      = Signal(qp_bits)
        sel     = Signal(qp_bits)   # The next queue pair to answer, from the contexts now...
        sel_r   = Signal(qp_bits)   # ... and a cycle later (RSTEP uses it: off the path of the contexts).
        rmsn    = Signal(24)
        turn    = Signal()   # A packet was taken: a response packet next, if any.
        step_ok = Signal()   # Room for a response packet (transmit queue, mover).
        self.comb += [
            step_ok.eq(jobs.sink.ready & txq.sink.ready),
        ]
        # The first queue pair with a context after rr, rr itself last: the lowest one above rr
        # if any, else the lowest one. Two trees (their depth the logarithm of the number of
        # queue pairs) into registers, then the choice into sel_r: two cycles after the contexts.
        # RSTEP goes back to IDLE when the queue pair chosen has none (any more, or yet).
        def lowest(bits):
            """(any, index) of the lowest bit set."""
            if len(bits) == 1:
                return bits[0], Constant(0, 1)
            half = len(bits)//2
            lv, li = lowest(bits[:half])
            hv, hi = lowest(bits[half:])
            v, i = Signal(), Signal(max(1, (len(bits) - 1).bit_length()))
            upper = (hi | half) if (half & (half - 1)) == 0 and len(bits) - half <= half else (hi + half)
            self.comb += [v.eq(lv | hv), i.eq(Mux(lv, li, upper))]
            return v, i
        contexts = [rc[0]["v"][i] for i in range(qps)]
        above    = Signal(qps)   # Queue pairs above rr (a cycle after rr).
        self.sync += above.eq(Cat(*[rr < i for i in range(qps)]))
        def lowest_of(bits):
            # Past 64 queue pairs, the tree in two halves with registers between (groups of 16):
            # a cycle more between the contexts and sel_r.
            if len(bits) <= 64:
                return lowest(bits)
            groups = [lowest(bits[k:k + 16]) for k in range(0, len(bits), 16)]
            gv = [Signal(name=f"sel_group_v{k}") for k in range(len(groups))]
            gi = Array(Signal(4, name=f"sel_group_i{k}") for k in range(len(groups)))
            self.sync += [gv[k].eq(v) for k, (v, _) in enumerate(groups)]
            self.sync += [gi[k].eq(i) for k, (_, i) in enumerate(groups)]
            v, g = lowest(gv)
            return v, Cat(gi[g], g)
        any_v, any_i = lowest_of(contexts)
        abv_v, abv_i = lowest_of([contexts[i] & above[i] for i in range(qps)])
        any_r = Signal(qp_bits); abv_r = Signal(qp_bits); abv_any = Signal(); one = Signal()
        self.sync += [any_r.eq(any_i), abv_r.eq(abv_i), abv_any.eq(abv_v), one.eq(any_v)]
        # A context somewhere, a cycle later (the OR of every queue pair's flag is as deep as
        # their number is large): IDLE may go to RSTEP for a context just gone (RSTEP comes back)
        # or see a new one a cycle late.
        self.comb += rc_any.eq(one)
        self.comb += sel.eq(Mux(abv_any, abv_r, Mux(one, any_r, rr)))
        self.sync += sel_r.eq(sel)
        # Its context and its miss flag, registers as sel_r is (the multiplexer of every queue
        # pair's flag is not in front of RSTEP). The configuration clearing it in that cycle counts.
        sel_ok     = Signal()
        sel_missed = Signal()
        self.sync += [
            sel_ok.eq(rc[0]["v"][sel] & ~(qp_cfg.we & (qp_cfg.index == sel))),
            sel_missed.eq(rc_missed[sel]),
        ]
        missed_c = Signal()   # The miss of the READ being answered is reported (rc_missed of cq).

        self.fsm = fsm = FSM(reset_state="IDLE")
        # Idle (the memory tier evicts a page then): no packet being done with or queued but one
        # waiting for its queue pair's READs, the mover done, nothing being sent. A READ context
        # is no memory access in flight: it looks its page up again at each of its steps.
        defer = Signal()
        self.comb += [
            self.idle.eq(fsm.ongoing("IDLE") & (~e.valid | defer) & m_idle & ~obuf.source.valid &
                ~reduce(or_, [st.valid for st in stages[1:]])),
            rd_slot.eq(rslot),
        ]
        fsm.act("IDLE",
            If(rc_any & step_ok & (turn | ~e.valid),
                NextValue(turn, 0),
                NextState("RSTEP")
            ).Elif(e.valid,
                NextValue(turn, 1),
                NextState("CHECK")
            )
        )
        fsm.act("CHECK",
            If(qok & fresh_q, NextState("QP-INIT")).Else(NextState("DECIDE"))
        )
        # A queue pair configured since its last packet: its PSN and MSN from the configuration.
        qp_init = Signal()
        fsm.act("QP-INIT",
            qp_init.eq(1),
            *qp_epsn.wr(q, qp_psn0[q]),
            *qp_msn.wr(q, 0),
            NextState("IDLE")   # Through IDLE and CHECK again: the registers of the queue pair read again.
        )
        # The configuration after the processing: a queue pair configured in that very cycle
        # stays marked.
        self.sync += [
            If(qp_init, qp_fresh[q].eq(0)),
            If(qp_cfg.we, qp_fresh[qp_cfg.index].eq(1)),
        ]
        self.comb += defer.eq(qok & rc0_q & ~(rd & inorder & ~rc1_q))
        def rc_push(k, qi, psn, msn):
            c = rc[k]
            return [NextValue(c["v"][qi], 1), *c["va"].wr(qi, e.va), *c["mr"].wr(qi, hit),
                *c["left"].wr(qi, e.dlen), *c["psn"].wr(qi, psn), *c["msn"].wr(qi, msn),
                NextValue(c["first"][qi], 1)]
        fsm.act("DECIDE",
            If(e.valid & defer,
                NextState("IDLE")
            ).Elif(e.valid,
                NextValue(cq, q),
                NextValue(rslot, e.slot),
                If(~qok,
                    NextValue(qp_drops, qp_drops + 1),
                    NextState("POP")
                ).Elif(e.ce & ~cnp_done & (cnp_timer == 0),
                    NextValue(cnp_done, 1),
                    NextValue(cnp_timer, cnp_interval),
                    NextValue(cnps, cnps + 1),
                    NextValue(cq, q),
                    *send(ROCE_CNP, 0, 0, 0, 0, length=16, cnp=1, then=0)
                ).Elif(~inorder & ~dup,
                    If(~nak_q,
                        NextValue(qp_nak[q], 1),
                        *nak(ROCE_NAK_SEQUENCE, epsn, msn_q)
                    ).Else(
                        NextState("POP")
                    )
                ).Elif(dup,
                    NextValue(duplicates, duplicates + 1),
                    If(rd & aligned & mr_ok_rd & (pay == 0),
                        # Run again (the requester missed responses): from its PSN.
                        NextValue(reads, reads + 1),
                        *rc_push(0, q, e.psn, msn_q),
                        NextState("POP")
                    ).Elif(is_write & (w_last | w_only | e.ackreq),
                        NextValue(acks, acks + 1),
                        *send(ROCE_ACK, epsn - 1, 1, ROCE_SYN_ACK, msn_q)
                    ).Else(
                        NextState("POP")
                    )
                ).Else(
                    NextValue(qp_nak[q], 0),
                    If(rd,
                        If(~aligned | (pay != 0),
                            *fatal(ROCE_NAK_INVALID, e.psn, psnn, q)
                        ).Elif(~mr_ok_rd,
                            *fatal(ROCE_NAK_ACCESS, e.psn, psnn, q)
                        ).Else(
                            *qp_msn.wr(q, msn_q + 1),
                            *qp_epsn.wr(q, psnn),
                            NextValue(reads, reads + 1),
                            If(~rc0_q, *rc_push(0, q, e.psn, msn_q + 1)
                            ).Else(*rc_push(1, q, e.psn, msn_q + 1)),
                            NextState("POP")
                        )
                    ).Elif(w_first | w_only,
                        If(bad_first,
                            *fatal(ROCE_NAK_INVALID, e.psn, psn1, q)
                        ).Elif(~mr_ok_wr,
                            *fatal(ROCE_NAK_ACCESS, e.psn, psn1, q)
                        ).Else(
                            NextValue(cva, e.va), NextValue(cmr, hit), NextValue(clen, pay),
                            *qp_wleft.wr(q, e.dlen), NextValue(sh_rx, 1),
                            NextValue(rnext, (ROCE_HEADER_RETH >> dbits) + 1),
                            If(pay == 0, NextState("WRITE-DONE")).Else(NextState("WRITE-ADDR"))
                        )
                    ).Elif(w_middle | w_last,
                        If(bad_next,
                            *fatal(ROCE_NAK_INVALID, e.psn, psn1, q)
                        ).Else(
                            NextValue(cva, wva_q), NextValue(cmr, wmr_q), NextValue(clen, pay),
                            NextValue(sh_rx, 0),
                            NextValue(rnext, (ROCE_HEADER >> dbits) + 1),
                            NextState("WRITE-ADDR")
                        )
                    ).Else(
                        *fatal(ROCE_NAK_INVALID, e.psn, psn1, q)
                    )
                )
            )
        )

        # WRITE, one line per cycle: line k is bytes [H + dw*k, H + dw*(k + 1)) of the frame, from
        # beats k + H//dw and the next one (H: 54 or 70).
        sh_off = Signal(dbits)
        self.comb += sh_off.eq(Mux(sh_rx, ROCE_HEADER_RETH % dw, ROCE_HEADER % dw))
        wwin  = Signal(16*dw)
        wdata = Signal(8*dw)
        self.comb += [
            wwin.eq(Cat(prevb, rbuf_rd.dat_r)),
            Case(sh_off, {k: wdata.eq(wwin[8*k:8*k + 8*dw]) for k in sorted({ROCE_HEADER % dw, ROCE_HEADER_RETH % dw})}),
        ]
        nlines = Signal(16 - dbits + 1)
        self.comb += nlines.eq((clen + dw - 1) >> dbits)
        fast_ok = Signal()
        two     = Signal()
        self.comb += [
            two.eq(ea_r != eb_r),
            fast_ok.eq((cva[:dbits] == 0) & loca & (locb | ~two)),
        ]
        lastbe = Signal(dw)
        rem    = Signal(dbits)
        self.comb += [
            rem.eq(clen[:dbits]),
            lastbe.eq(Mux(rem == 0, (1 << dw) - 1, (Constant(1, dw + 1) << rem) - 1)),
        ]
        # Page table and buffer reads for the packet (from the registers the decision set), used
        # in WRITE-START.
        fsm.act("WRITE-ADDR",
            pva.eq(cva), pmr.eq(cmr), plen.eq(clen),
            rd_adr.eq(Mux(sh_rx, ROCE_HEADER_RETH >> dbits, ROCE_HEADER >> dbits)),
            NextState("WRITE-ADDR-2")
        )
        fsm.act("WRITE-ADDR-2",   # The page table's address registered.
            pva.eq(cva), pmr.eq(cmr), plen.eq(clen),
            rd_adr.eq(Mux(sh_rx, ROCE_HEADER_RETH >> dbits, ROCE_HEADER >> dbits)),
            NextState("WRITE-START")
        )
        fsm.act("WRITE-START",
            pva.eq(cva), pmr.eq(cmr), plen.eq(clen),
            # The first payload beat stays at the buffer's output while the job waits for room
            # (the mover reads the next ones itself, from rb).
            rd_adr.eq(Mux(sh_rx, ROCE_HEADER_RETH >> dbits, ROCE_HEADER >> dbits)),
            # Page table answers (read in WRITE-ADDR) and the first buffer beat (rbuf_rd) are here.
            jobs.sink.write.eq(1),
            jobs.sink.slot.eq(rslot),
            jobs.sink.rb.eq(rnext),
            jobs.sink.sh.eq(sh_rx),
            jobs.sink.beat.eq(rbuf_rd.dat_r),
            jobs.sink.line.eq(line_of(ga) + offa_r[dbits:page_bits]),
            jobs.sink.lb.eq(line_of(gb)),
            jobs.sink.lines.eq(nlines),
            jobs.sink.tob.eq((page_bytes - offa_r[:page_bits]) >> dbits),
            jobs.sink.rem.eq(clen[:dbits]),
            If(~resa,
                NextValue(wi, ea_r), NextState("MISS")
            ).Elif(two & ~resb,
                NextValue(wi, eb_r), NextState("MISS")
            ).Elif(fast_ok,
                # To the mover; the ACK waits for it.
                If(jobs.sink.ready & (~need_ack | txq.sink.ready),
                    jobs.sink.valid.eq(1),
                    fast_push.eq(1),
                    NextValue(jobs_pushed, jobs_pushed + 1),
                    NextValue(dirty[ea_r], 1),
                    If(two, NextValue(dirty[eb_r], 1)),
                    *write_book(),
                    If(need_ack,
                        NextValue(acks, acks + 1),
                        txq.sink.valid.eq(1),
                        txq.sink.op.eq(ROCE_ACK), txq.sink.psn.eq(e.psn), txq.sink.aeth.eq(1),
                        txq.sink.syn.eq(ROCE_SYN_ACK), txq.sink.msn.eq(msn_q + (w_last | w_only)),
                        txq.sink.paylen.eq(0), txq.sink.cnp.eq(0), txq.sink.data.eq(0),
                        txq.sink.wait.eq(1), txq.sink.job.eq(jobs_pushed + 1),
                    ),
                    e.ready.eq(1),
                    NextValue(packets, packets + 1),
                    NextValue(cnp_done, 0),
                    NextState("IDLE")
                )
            ).Elif(m_idle,
                # Word path: the memory port once the mover is done.
                NextValue(wi, 0),
                NextState("WRITE-WORD")
            )
        )
        fsm.act("WRITE-DONE", *write_done())

        # Word path of a write: word wi of the payload at frame byte H + 4*wi.
        wf  = Signal(16)
        self.comb += wf.eq(Mux(sh_rx, ROCE_HEADER_RETH, ROCE_HEADER) + (wi << 2))
        wwin2 = Signal(16*dw)
        self.comb += wwin2.eq(Cat(wb0, rbuf_rd.dat_r))
        fsm.act("WRITE-WORD",
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            rd_adr.eq(wf >> dbits),
            If(wi == clen[2:], *write_done()).Else(NextState("WRITE-WORD-1"))
        )
        fsm.act("WRITE-WORD-1",
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            rd_adr.eq((wf >> dbits) + 1),
            NextValue(wb0, rbuf_rd.dat_r),
            NextState("WRITE-WORD-2")
        )
        fsm.act("WRITE-WORD-2",
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            Case(wf[:dbits], {k: NextValue(wword, wwin2[8*k:8*k + 32]) for k in range(2, dw, 4)}),
            NextState("WRITE-WORD-3")
        )
        # Word path: the word address of ``pva`` (the page plus the offset in it), in the states
        # after the page table read (same ``pva`` the cycle before: its offset is offa_r).
        gwa  = Signal(abits)
        lane = Signal(lwbits)
        self.comb += [
            gwa.eq(ga + offa_r[2:page_bits]),
            lane.eq(gwa[:lwbits]),
        ]
        fsm.act("WRITE-WORD-3",
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            If(~resa,
                NextValue(wi, ea_r), NextState("MISS")
            ).Elif(loca,
                mem.cmd.valid.eq(1), mem.cmd.we.eq(1),
                mem.cmd.adr.eq(line_of(gwa)),
                mem.cmd.data.eq(Replicate(wword, line_words)),
                mem.cmd.be.eq(Constant(0xf, dw) << Cat(Constant(0, 2), lane)),
                If(mem.cmd.ready,
                    NextValue(dirty[ea_r], 1), NextValue(slow_words, slow_words + 1),
                    NextValue(wi, wi + 1), NextState("WRITE-WORD"))
            ).Else(
                pool.sink.valid.eq(1), pool.sink.op.eq(POOL_WRITE), pool.sink.adr.eq(gwa),
                pool.sink.dat_w.eq(wword), pool.sink.sel.eq(0b1111),
                pool.source.ready.eq(1),
                If(pool.source.valid,
                    If(pool.source.status != FABRIC_OK,
                        *fatal(ROCE_NAK_OPERATION, e.psn, psn1, cq)
                    ).Else(
                        NextValue(dirty[ea_r], 1), NextValue(slow_words, slow_words + 1),
                        NextValue(wi, wi + 1), NextState("WRITE-WORD")
                    )
                )
            )
        )

        # READ: the request is copied, its slot given back; then one response at a time.
        pk  = Signal(16)
        self.comb += pk.eq(Mux(rleft > pmtu, pmtu, rleft))
        rop = Signal(8)
        lastr = Signal()
        self.comb += [
            lastr.eq(rleft <= pmtu),
            rop.eq(Mux(rfirst & lastr, ROCE_READ_RESP_ONLY,
                   Mux(rfirst, ROCE_READ_RESP_FIRST,
                   Mux(lastr, ROCE_READ_RESP_LAST, ROCE_READ_RESP_MID)))),
        ]
        fsm.act("RSTEP",
            # sel_r: chosen in IDLE (the contexts as they were then; one gone since: back to IDLE).
            If(sel_ok,
                NextValue(cq, sel_r), NextValue(rr, sel_r), NextValue(missed_c, sel_missed),
                NextValue(cva, rc[0]["va"][sel_r]), NextValue(cmr, rc[0]["mr"][sel_r]),
                NextValue(rleft, rc[0]["left"][sel_r]), NextValue(rpsn, rc[0]["psn"][sel_r]),
                NextValue(rmsn, rc[0]["msn"][sel_r]), NextValue(rfirst, rc[0]["first"][sel_r]),
                NextState("READ-NEXT")
            ).Else(
                NextState("IDLE")
            )
        )
        # The packet's length first (pk, from rleft: long), then the page table's address from
        # registers only (run gh-47509283107: rleft through pk to the address, 19 levels).
        fsm.act("READ-NEXT",
            NextValue(clen, pk),
            NextState("READ-NEXT-2")
        )
        fsm.act("READ-NEXT-2",
            pva.eq(cva), pmr.eq(cmr), plen.eq(clen),
            NextState("READ-NEXT-3")
        )
        fsm.act("READ-NEXT-3",    # The page table's address registered.
            pva.eq(cva), pmr.eq(cmr), plen.eq(clen),
            NextState("READ-CHECK")
        )
        fsm.act("READ-CHECK",
            pva.eq(cva), pmr.eq(cmr), plen.eq(clen),
            If(clen == 0,
                # Length 0: one response, no payload.
                NextValue(s_op, ROCE_READ_RESP_ONLY), NextValue(s_psn, rpsn), NextValue(s_aeth, 1),
                NextValue(s_syn, ROCE_SYN_ACK), NextValue(s_msn, rmsn), NextValue(s_len, 0),
                NextValue(s_cnp, 0), NextValue(s_data, 0), NextValue(after, 2), NextState("SEND")
            ).Elif(~resa,
                NextValue(wi, ea_r), NextState("READ-MISS")
            ).Elif(two & ~resb,
                NextValue(wi, eb_r), NextState("READ-MISS")
            ).Elif(fast_ok,
                # The response to the transmit queue, its lines to the mover.
                jobs.sink.write.eq(0),
                jobs.sink.line.eq(line_of(ga) + offa_r[dbits:page_bits]),
                jobs.sink.lb.eq(line_of(gb)),
                jobs.sink.lines.eq(nlines),
                jobs.sink.tob.eq((page_bytes - offa_r[:page_bits]) >> dbits),
                txq.sink.op.eq(rop), txq.sink.psn.eq(rpsn), txq.sink.aeth.eq(rfirst | lastr),
                txq.sink.syn.eq(ROCE_SYN_ACK), txq.sink.msn.eq(rmsn), txq.sink.paylen.eq(clen),
                txq.sink.cnp.eq(0), txq.sink.data.eq(1),
                If(jobs.sink.ready & txq.sink.ready,
                    jobs.sink.valid.eq(1),
                    txq.sink.valid.eq(1),
                    NextValue(jobs_pushed, jobs_pushed + 1),
                    NextState("READ-DONE")
                )
            ).Elif(m_idle,
                NextValue(wi, 0),
                NextValue(wline_data, 0),
                NextState("READ-WORD")
            )
        )
        def rc_drop():
            # The READs of the queue pair are given up (the requester asks again).
            return [NextValue(rc[0]["v"][cq], 0), NextValue(rc[1]["v"][cq], 0), NextValue(rc_missed[cq], 0)]
        fsm.act("READ-DONE",
            NextValue(rc_missed[cq], 0),
            If(lastr,
                # The next READ of the queue pair (if any) becomes the one answered.
                *[NextValue(rc[0][f][cq], rc[1][f][cq]) for f in ("v", "first")],
                *[x for f in ("va", "mr", "left", "psn", "msn") for x in rc[0][f].wr(cq, rc[1][f][cq])],
                NextValue(rc[1]["v"][cq], 0)
            ).Else(
                *rc[0]["va"].wr(cq, cva + clen),
                *rc[0]["left"].wr(cq, rleft - clen),
                *rc[0]["psn"].wr(cq, rpsn + 1),
                NextValue(rc[0]["first"][cq], 0)
            ),
            NextState("IDLE")
        )
        # A page not here: its miss reported (once), the READ kept: its next response packets
        # go out once the memory tier has brought the page in (the queue pairs after it go on).
        fsm.act("READ-MISS",
            If(~missed_c,
                miss_fifo.sink.valid.eq(1),
                miss_fifo.sink.entry.eq(wi),
                NextValue(misses, misses + 1),
                NextValue(rc_missed[cq], 1)
            ),
            NextState("IDLE")
        )
        fsm.act("READ-ABORT",
            *rc_drop(),
            NextState("IDLE")
        )
        # Word path of a read: words into the response buffer, then the buffer to the lines.
        fsm.act("READ-WORD",
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            If(wi == clen[2:],
                NextValue(sidx, 0),
                NextValue(s_op, rop), NextValue(s_psn, rpsn), NextValue(s_aeth, rfirst | lastr),
                NextValue(s_syn, ROCE_SYN_ACK), NextValue(s_msn, rmsn), NextValue(s_len, clen),
                NextValue(s_cnp, 0), NextValue(s_data, 1),
                NextState("READ-WORD-QUEUE")
            ).Else(NextState("READ-WORD-0"))
        )
        fsm.act("READ-WORD-0",    # The page table's address registered.
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            NextState("READ-WORD-1")
        )
        rword = Signal(32)
        fsm.act("READ-WORD-1",
            pva.eq(cva + (wi << 2)), pmr.eq(cmr), plen.eq(4),
            If(~resa,
                NextValue(wi, ea_r), NextState("READ-MISS")
            ).Elif(loca,
                mem.cmd.valid.eq(1), mem.cmd.we.eq(0), mem.cmd.adr.eq(line_of(gwa)), slow_rd.eq(1),
                If(mem.cmd.ready, NextValue(wword, lane), NextState("READ-WORD-LOCAL"))
            ).Else(
                pool.sink.valid.eq(1), pool.sink.op.eq(POOL_READ), pool.sink.adr.eq(gwa),
                pool.sink.sel.eq(0b1111),
                pool.source.ready.eq(1),
                If(pool.source.valid,
                    If(pool.source.status != FABRIC_OK,
                        NextValue(naks, naks + 1),
                        NextValue(s_op, ROCE_ACK), NextValue(s_psn, rpsn), NextValue(s_aeth, 1),
                        NextValue(s_syn, ROCE_NAK_OPERATION), NextValue(s_msn, rmsn),
                        NextValue(s_len, 0), NextValue(s_cnp, 0), NextValue(s_data, 0),
                        NextValue(after, 3), NextState("SEND")
                    ).Else(
                        NextValue(rword, pool.source.dat_r),
                        NextState("READ-WORD-PUT")
                    )
                )
            )
        )
        fsm.act("READ-WORD-LOCAL",
            If(slow_rsp,
                Case(wword[:lwbits], {k: NextValue(rword, slow_dat[32*k:32*k + 32]) for k in range(line_words)}),
                NextState("READ-WORD-PUT")
            )
        )
        fsm.act("READ-WORD-PUT",
            Case(wi[:lwbits], {k: NextValue(wline_data[32*k:32*k + 32], rword) for k in range(line_words)}),
            NextValue(slow_words, slow_words + 1),
            NextState("READ-WORD-STORE")
        )
        fsm.act("READ-WORD-STORE",
            # The line is written when full, or with the last word.
            sbuf_wr.we.eq((wi[:lwbits] == line_words - 1) | (wi + 1 == clen[2:])),
            If((wi[:lwbits] == line_words - 1), NextValue(wline_data, 0)),
            NextValue(wi, wi + 1),
            NextState("READ-WORD")
        )
        fsm.act("READ-WORD-QUEUE",
            txq.sink.valid.eq(1),
            If(txq.sink.ready, NextState("READ-WORD-COPY"))
        )
        # The buffer to the lines, one line every two cycles (word path): read, then put.
        fsm.act("READ-WORD-COPY",
            If(sidx == nlines, NextState("READ-DONE")).Else(NextState("READ-WORD-PUT-LINE"))
        )
        fsm.act("READ-WORD-PUT-LINE",
            If(~mem.rsp.valid,
                lines.sink.valid.eq(1),
                lines.sink.data.eq(sbuf_rd.dat_r),
                If(lines.sink.ready,
                    NextValue(sidx, sidx + 1),
                    NextState("READ-WORD-COPY")
                )
            )
        )

        fsm.act("MISS",
            miss_fifo.sink.valid.eq(1),
            miss_fifo.sink.entry.eq(wi),
            NextValue(misses, misses + 1),
            NextState("POP")
        )
        fsm.act("SEND",
            txq.sink.valid.eq(1),
            If(txq.sink.ready,
                Case(after, {0: NextState("IDLE"), 1: NextState("POP"), 2: NextState("READ-DONE"),
                             3: NextState("READ-ABORT")})
            )
        )
        fsm.act("POP",
            e.ready.eq(1),
            NextValue(packets, packets + 1),
            NextValue(cnp_done, 0),
            NextState("IDLE")
        )

        # Mover: the lines of the jobs, one per cycle, the jobs back to back.
        # --------------------------------------------------------------------
        j = jobs.source
        m_write = Signal(); m_slot = Signal(slot_bits); m_rnext = Signal(sbbits + 1); m_sh = Signal()
        m_prev  = Signal(8*dw); m_line = Signal(mabits); m_lb = Signal(mabits)
        m_left  = Signal(16 - dbits + 1); m_tob = Signal(16 - dbits + 1); m_rem = Signal(dbits)
        mv_adr  = Signal(sbbits + 1)
        mv_slot = Signal(slot_bits)
        self.comb += release_m_slot.eq(m_slot)
        self.comb += rbuf_mv.adr.eq(Cat(mv_adr[:sbbits], mv_slot))
        def load():
            # Take the next job; a write reads its next beat now (no cycle lost between jobs).
            return [
                j.ready.eq(1),
                NextValue(m_write, j.write), NextValue(m_slot, j.slot), NextValue(m_rnext, j.rb + 1),
                NextValue(m_sh, j.sh), NextValue(m_prev, j.beat), NextValue(m_line, j.line),
                NextValue(m_lb, j.lb), NextValue(m_left, j.lines), NextValue(m_tob, j.tob),
                NextValue(m_rem, j.rem),
                If(j.write,
                    mv_adr.eq(j.rb), mv_slot.eq(j.slot),
                    NextState("WRITE")
                ).Else(
                    NextState("READ")
                )
            ]
        def finish():
            return [
                NextValue(jobs_done, jobs_done + 1),
                If(m_write, release_m.eq(1)),
                If(j.valid, *load()).Else(NextState("IDLE"))
            ]
        m_off = Signal(dbits)
        m_win = Signal(16*dw)
        m_dat = Signal(8*dw)
        m_be  = Signal(dw)
        self.comb += [
            m_off.eq(Mux(m_sh, ROCE_HEADER_RETH % dw, ROCE_HEADER % dw)),
            m_win.eq(Cat(m_prev, rbuf_mv.dat_r)),
            Case(m_off, {k: m_dat.eq(m_win[8*k:8*k + 8*dw]) for k in sorted({ROCE_HEADER % dw, ROCE_HEADER_RETH % dw})}),
            m_be.eq(Mux(m_rem == 0, (1 << dw) - 1, (Constant(1, dw + 1) << m_rem) - 1)),
        ]
        self.mover = mover = FSM(reset_state="IDLE")
        self.comb += m_idle.eq(mover.ongoing("IDLE") & ~j.valid)
        mover.act("IDLE",
            mv_adr.eq(m_rnext), mv_slot.eq(m_slot),
            If(j.valid, *load())
        )
        mover.act("WRITE",
            mv_adr.eq(m_rnext), mv_slot.eq(m_slot),
            mem.cmd.valid.eq(1),
            mem.cmd.we.eq(1),
            mem.cmd.adr.eq(m_line),
            mem.cmd.data.eq(m_dat),
            mem.cmd.be.eq(Mux(m_left == 1, m_be, (1 << dw) - 1)),
            If(mem.cmd.ready,
                NextValue(fast_lines, fast_lines + 1),
                NextValue(m_prev, rbuf_mv.dat_r),
                NextValue(m_rnext, m_rnext + 1),
                NextValue(m_left, m_left - 1),
                NextValue(m_tob, m_tob - 1),
                NextValue(m_line, Mux(m_tob == 1, m_lb, m_line + 1)),
                If(m_left == 1, *finish())
            ).Else(
                mv_adr.eq(m_rnext - 1)  # Keep the beat read.
            )
        )
        mover.act("READ",
            mv_adr.eq(m_rnext), mv_slot.eq(m_slot),
            If(room,
                mem.cmd.valid.eq(1), mem.cmd.we.eq(0), mem.cmd.adr.eq(m_line),
                If(mem.cmd.ready,
                    NextValue(fast_lines, fast_lines + 1),
                    NextValue(m_left, m_left - 1),
                    NextValue(m_tob, m_tob - 1),
                    NextValue(m_line, Mux(m_tob == 1, m_lb, m_line + 1)),
                    If(m_left == 1, *finish())
                )
            )
        )
