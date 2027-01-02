#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
RoCE target, direct READ path: the latency floor of a READ served from the node's own DRAM.

A prototype for the latency study (bench/fabric/latency.py), not part of the chip: it answers
RDMA READ requests only, of one response packet, from regions mapped directly on the DRAM. It is
what ``FabricRoCEWide`` (exiom/roce_wide.py) could run beside its general path; the wire format,
the configuration of the queue pairs and the answers are the same (test/test_fabric_roce_direct.py
compares the two frame for frame).

What is different from the general path, and why it is shorter:

- Read while receiving: the DRAM read is issued the cycle after the beat that ends the RETH, before
  the ICRC of the request is known. A read has no side effect: when the ICRC or a check fails, the
  lines read are dropped and nothing is sent. (A WRITE cannot do this: it waits for its ICRC.)
- Direct mapping: a region is a run of DRAM lines (``line``: its first one), the address of a read
  is one addition (``line - va/dw``, a register per region, plus ``va/dw``). No page table, no
  resident bit. The low bits of the R_Key are the index of the region: one table read, then the
  comparison of the whole R_Key.
- Straight through: the lines go from the DRAM port to the frame as they come; the header of the
  response is ready before them.
- One request at a time, by registers and a counter: no buffer slot, no queue between stages.

Not done here (the general path does them): WRITE, READ of several packets, NAKs (a request that
fails a check is dropped and counted: the general path would answer it), CNP, regions spread over
pages or other nodes, a second request while one is answered (dropped and counted: ``busy_drops``).

Cycles, 64-byte beats, memory answering ``L`` cycles after the command (request in at cycle 0):

    1       the beat with the RETH (the last of the request)
    2       first DRAM command
    2 + L   first line back
    4 + L   first beat of the response out
    ..      one beat per cycle; the last one waits for the ICRC (``WideICRC.LATENCY``)
"""

from migen import *

from litex.gen import *

from litex.soc.interconnect import stream

from exiom.roce import *
from exiom.wide import *

# Layouts ------------------------------------------------------------------------------------------

def direct_mr_layout(mabits):
    """Region ``index``: R_Key (its low bits: ``index``), first virtual address (a multiple of the
    line), length (bytes), access (bit 0: read), protection domain, first DRAM line."""
    return [("we", 1), ("index", 8), ("valid", 1), ("rkey", 32), ("va", 64), ("length", 64),
        ("access", 2), ("pd", 8), ("line", mabits)]

# RoCE Target (direct READ) ------------------------------------------------------------------------

class FabricRoCEDirect(LiteXModule):
    """RC responder of RoCEv2 READ requests of one response packet, from regions mapped directly
    on the DRAM behind ``mem`` (a wide port: ``cmd``/``rsp``, as ``WideMemory``)."""
    def __init__(self, mem, mac, ip, dw=64, qpn_base=0x100, qps=4, mrs=4, pmtu=4096, crc_impl="table"):
        assert dw in (64, 128)
        assert pmtu in (256, 512, 1024, 2048, 4096) and pmtu % dw == 0
        assert mrs & (mrs - 1) == 0
        self.dw   = dw
        self.pmtu = pmtu
        self.sink   = sink   = stream.Endpoint(beat_layout(dw))
        self.source = source = stream.Endpoint(beat_layout(dw))

        mabits = len(mem.cmd.adr)
        self.qp_cfg = qp_cfg = Record(qp_cfg_layout())
        self.mr_cfg = mr_cfg = Record(direct_mr_layout(mabits))

        self.reads      = reads      = Signal(32) # Requests answered.
        self.rejected   = rejected   = Signal(32) # Requests that failed a check (not answered).
        self.icrc_errors = icrc_errors = Signal(32)
        self.busy_drops = busy_drops = Signal(32) # Requests while one is answered.
        self.others     = others     = Signal(32) # Frames that are not READ requests for here.
        self.tx_beats   = tx_beats   = Signal(32)
        self.idle       = Signal()

        # # #

        dbits   = log2_int(dw)
        qp_bits = max(1, (qps - 1).bit_length())
        mr_bits = max(1, (mrs - 1).bit_length())
        flen_rq = ROCE_HEADER_RETH + 4           # A READ request: headers and ICRC.
        rbeat   = (flen_rq - 1)//dw              # Its last beat (with the end of the RETH).
        rbytes  = flen_rq - rbeat*dw
        assert (flen_rq - 4)//dw == rbeat        # The ICRC is whole in that beat.
        ioff_rq = flen_rq - 4 - rbeat*dw
        max_lines = pmtu//dw
        lbits   = bits_for(max_lines)

        # Tables.
        # -------
        def table(n, bits, name):
            return Array(Signal(bits, name=f"{name}{i}") for i in range(n))
        qp_valid = table(qps, 1,  "qp_valid")
        qp_dqpn  = table(qps, 24, "qp_dqpn")
        qp_mac   = table(qps, 48, "qp_mac")
        qp_ip    = table(qps, 32, "qp_ip")
        qp_sport = table(qps, 16, "qp_sport")
        qp_epsn  = table(qps, 24, "qp_epsn")
        qp_pd    = table(qps, 8,  "qp_pd")
        qp_msn   = table(qps, 24, "qp_msn")
        mr_valid  = table(mrs, 1,  "mr_valid")
        mr_rkey   = table(mrs, 32, "mr_rkey")
        mr_va     = table(mrs, 64, "mr_va")
        mr_length = table(mrs, 64, "mr_length")
        mr_access = table(mrs, 2,  "mr_access")
        mr_pd     = table(mrs, 8,  "mr_pd")
        mr_off    = table(mrs, mabits, "mr_off")  # line - va/dw: a read's line is mr_off + va/dw.
        self.sync += [
            If(qp_cfg.we,
                qp_valid[qp_cfg.index].eq(qp_cfg.valid),
                qp_dqpn[qp_cfg.index].eq(qp_cfg.dqpn),
                qp_mac[qp_cfg.index].eq(qp_cfg.mac),
                qp_ip[qp_cfg.index].eq(qp_cfg.ip),
                qp_sport[qp_cfg.index].eq(qp_cfg.sport),
                qp_epsn[qp_cfg.index].eq(qp_cfg.epsn),
                qp_pd[qp_cfg.index].eq(qp_cfg.pd),
                qp_msn[qp_cfg.index].eq(0),
            ),
            If(mr_cfg.we,
                mr_valid[mr_cfg.index].eq(mr_cfg.valid & (mr_cfg.va[:dbits] == 0)),
                mr_rkey[mr_cfg.index].eq(mr_cfg.rkey),
                mr_va[mr_cfg.index].eq(mr_cfg.va),
                mr_length[mr_cfg.index].eq(mr_cfg.length),
                mr_access[mr_cfg.index].eq(mr_cfg.access),
                mr_pd[mr_cfg.index].eq(mr_cfg.pd),
                mr_off[mr_cfg.index].eq(mr_cfg.line - mr_cfg.va[dbits:dbits + mabits]),
            ),
        ]

        # Receive: the request taken as it comes.
        # ---------------------------------------
        busy   = Signal()                  # A request is being answered.
        t      = Signal(16 - dbits)        # Beat in the frame.
        first  = Signal()
        hdr0   = Signal(8*dw)              # The first beat (when the request has two).
        cand   = Signal()                  # This frame is taken (decided at its first beat).
        cand_r = Signal()
        hdr    = Signal(8*2*dw)
        self.comb += [
            first.eq(t == 0),
            sink.ready.eq(1),
            hdr.eq(Cat(sink.data, sink.data) if rbeat == 0 else Cat(hdr0, sink.data)),
        ]
        def be(first_byte, length):
            return Cat(*[hdr[8*(first_byte + length - 1 - i):8*(first_byte + length - i)] for i in range(length)])
        def be0(first_byte, length):       # In the first beat, as it comes.
            return Cat(*[sink.data[8*(first_byte + length - 1 - i):8*(first_byte + length - i)] for i in range(length)])
        # A frame is taken when its IP header gives the length of a READ request and no request
        # is being answered.
        is_rq = Signal()
        self.comb += [
            is_rq.eq(14 + be0(16, 2) == flen_rq),
            cand.eq(Mux(first, ~busy & is_rq, cand_r)),
        ]
        at_hdr = Signal()                  # The beat with the end of the RETH, of a frame taken.
        self.comb += at_hdr.eq(sink.valid & cand & (t == rbeat))

        rx_icrc = WideICRC(dw, crc_impl)
        self.submodules += rx_icrc
        self.comb += [
            rx_icrc.data.eq(sink.data),
            rx_icrc.first.eq(first),
            rx_icrc.valid.eq(sink.valid & cand & (t <= rbeat)),
            rx_icrc.advance.eq(rx_icrc.valid),
            rx_icrc.length.eq(flen_rq),
        ]

        hdr_ok = Signal()
        self.comb += hdr_ok.eq(
            (be(0, 6) == mac) & (be(12, 2) == 0x0800) & (be(14, 1) == 0x45) & (be(23, 1) == 17) &
            (be(30, 4) == ip) & (be(36, 2) == ROCE_PORT) &
            sink.last & (sink.bytes == rbytes))

        # Stage 1: the fields of the request and the table entries they name (registers).
        va_now   = Signal(64)
        rkey_now = Signal(32)
        dlen_now = Signal(32)
        dqpn_now = Signal(24)
        qi_now   = Signal(qp_bits)
        mi_now   = Signal(mr_bits)
        self.comb += [
            va_now.eq(be(54, 8)),
            rkey_now.eq(be(62, 4)),
            dlen_now.eq(be(66, 4)),
            dqpn_now.eq(be(47, 3)),
            qi_now.eq(dqpn_now - qpn_base),
            mi_now.eq(rkey_now[:mr_bits]),
        ]
        s1      = Signal()
        s1_ok   = Signal()   # A well formed READ request for this target.
        s1_q    = Signal(qp_bits)
        s1_qok  = Signal()
        s1_psn  = Signal(24)
        s1_epsn = Signal(24)
        s1_qpd  = Signal(8)
        s1_va   = Signal(64)
        s1_rkey = Signal(32)
        s1_dlen = Signal(32)
        s1_icrc = Signal(32) # ICRC received.
        s1_mva  = Signal(64)
        s1_mlen = Signal(64)
        s1_mkey = Signal(32)
        s1_mok  = Signal()
        s1_mpd  = Signal(8)
        rd_adr  = Signal(mabits)
        rd_left = Signal(lbits)
        nl      = Signal(lbits)  # Lines of the request (0: none read).
        rq_rd   = Signal()
        len_ok  = Signal()
        self.comb += [
            rq_rd.eq(hdr_ok & (be(42, 1) == ROCE_READ_REQUEST)),
            len_ok.eq((dlen_now != 0) & (dlen_now <= pmtu) & (dlen_now[:dbits] == 0) & (va_now[:dbits] == 0)),
        ]
        self.sync += [
            s1.eq(at_hdr),
            If(sink.valid,
                t.eq(Mux(sink.last, 0, t + 1)),
                If(first, hdr0.eq(sink.data), cand_r.eq(cand)),
                If(first & ~cand, If(busy & is_rq, busy_drops.eq(busy_drops + 1)).Else(others.eq(others + 1))),
            ),
            If(at_hdr,
                busy.eq(1),
                s1_ok.eq(rq_rd & len_ok),
                s1_q.eq(qi_now),
                s1_qok.eq((dqpn_now >= qpn_base) & (dqpn_now < qpn_base + qps) & qp_valid[qi_now]),
                s1_psn.eq(be(51, 3)),
                s1_epsn.eq(qp_epsn[qi_now]),
                s1_qpd.eq(qp_pd[qi_now]),
                s1_va.eq(va_now),
                s1_rkey.eq(rkey_now),
                s1_dlen.eq(dlen_now),
                s1_icrc.eq(Cat(*[hdr[8*(rbeat*dw + ioff_rq + i):8*(rbeat*dw + ioff_rq + i + 1)] for i in range(4)])),
                s1_mva.eq(mr_va[mi_now]),
                s1_mlen.eq(mr_length[mi_now]),
                s1_mkey.eq(mr_rkey[mi_now]),
                s1_mok.eq(mr_valid[mi_now] & mr_access[mi_now][0]),
                s1_mpd.eq(mr_pd[mi_now]),
                # The read itself: its first line and how many (issued from the next cycle).
                rd_adr.eq(mr_off[mi_now] + va_now[dbits:dbits + mabits]),
                If(rq_rd & len_ok,
                    rd_left.eq(dlen_now[dbits:dbits + lbits]),
                    nl.eq(dlen_now[dbits:dbits + lbits]),
                ).Else(
                    rd_left.eq(0),
                    nl.eq(0),
                ),
            ),
        ]

        # DRAM: one read a cycle from the cycle after stage 1; the lines as they come.
        self.lines = lines = stream.SyncFIFO([("data", 8*dw)], max(4, 1 << (max_lines + 1).bit_length()), buffered=False)
        self.comb += [
            mem.cmd.valid.eq(rd_left != 0),
            mem.cmd.adr.eq(rd_adr),
            mem.cmd.we.eq(0),
            mem.rsp.ready.eq(1),
            lines.sink.valid.eq(mem.rsp.valid),
            lines.sink.data.eq(mem.rsp.data),
        ]
        self.sync += If(mem.cmd.valid & mem.cmd.ready,
            rd_adr.eq(rd_adr + 1),
            rd_left.eq(rd_left - 1),
        )

        # Stage 2: the checks (registers), stage 3: the decision.
        s2     = Signal()
        c_q    = Signal()
        c_psn  = Signal()
        c_mr   = Signal()
        c_ge   = Signal()
        c_end  = Signal(66)
        dec    = Signal()   # The decision is there.
        dec_ok = Signal()
        self.sync += [
            s2.eq(s1),
            If(s1,
                c_q.eq(s1_ok & s1_qok),
                c_psn.eq(s1_psn == s1_epsn),
                c_mr.eq(s1_mok & (s1_mkey == s1_rkey) & (s1_mpd == s1_qpd)),
                c_ge.eq(s1_va >= s1_mva),
                c_end.eq(s1_va - s1_mva + s1_dlen),
            ),
            If(s2,
                dec.eq(1),
                dec_ok.eq(c_q & c_psn & c_mr & c_ge & (c_end <= s1_mlen)),
            ),
        ]
        # The ICRC of the request (WideICRC.LATENCY cycles after its last beat).
        crc    = Signal()   # The ICRC is there.
        crc_ok = Signal()
        self.sync += If(rx_icrc.done & busy,
            crc.eq(1),
            crc_ok.eq(rx_icrc.icrc == s1_icrc),
        )

        # Transmit: the response, its header from the queue pair.
        # --------------------------------------------------------
        hlen    = ROCE_HEADER_AETH
        paylen  = Signal(16)
        iplen   = Signal(16)
        flen_tx = Signal(16)
        udplen  = Signal(16)
        dip     = Signal(32)
        csum    = Signal(20)
        csum1   = Signal(17)
        csum2   = Signal(16)
        self.comb += [
            paylen.eq(s1_dlen[:16]),
            iplen.eq(hlen - 14 + paylen + 4),
            flen_tx.eq(hlen + paylen + 4),
            udplen.eq(iplen - 20),
            dip.eq(qp_ip[s1_q]),
            csum.eq(0x4502 + iplen + 0x4000 + 0x4011 + (ip >> 16) + (ip & 0xffff) + dip[16:] + dip[:16]),
            csum1.eq(csum[:16] + csum[16:]),
            csum2.eq(~(csum1[:16] + csum1[16:])),
        ]
        hdr_bytes = []
        def put(value, length):
            for i in range(length):
                hdr_bytes.append(Constant((value >> 8*(length - 1 - i)) & 0xff, 8) if isinstance(value, int)
                    else value[8*(length - 1 - i):8*(length - i)])
        put(qp_mac[s1_q], 6); put(mac, 6); put(0x0800, 2)
        put(0x45, 1); put(0x02, 1); put(iplen, 2); put(0, 2); put(0x4000, 2); put(64, 1); put(17, 1)
        put(csum2, 2); put(ip, 4); put(dip, 4)
        put(qp_sport[s1_q], 2); put(ROCE_PORT, 2); put(udplen, 2); put(0, 2)
        put(ROCE_READ_RESP_ONLY, 1); put(0, 1); put(0xffff, 2); put(0, 1); put(qp_dqpn[s1_q], 3)
        put(0, 1); put(s1_psn, 3)
        put(ROCE_SYN_ACK, 1); put(qp_msn[s1_q] + 1, 3)
        assert len(hdr_bytes) == hlen
        # The header is a register: it is there long before the first line.
        header = Signal(8*hlen)

        sending = Signal()
        tt      = Signal(16 - dbits)
        pbeats  = Signal(16 - dbits)
        nbeats  = Signal(16 - dbits)
        prevpay = Signal(8*dw)
        curpay  = Signal(8*dw)
        need    = Signal()
        plain   = Signal(8*dw)
        self.comb += [
            pbeats.eq((paylen + dw - 1) >> dbits),
            nbeats.eq((flen_tx + dw - 1) >> dbits),
            need.eq(tt < pbeats),
            curpay.eq(Mux(need, lines.source.data, 0)),
            plain.eq(Mux(tt == 0, Cat(header, curpay[:8*(dw - hlen)]), Cat(prevpay[8*(dw - hlen):], curpay[:8*(dw - hlen)]))),
        ]
        ipos  = Signal(16)
        ibeat = Signal(16 - dbits)
        ioff  = Signal(dbits)
        self.comb += [
            ipos.eq(flen_tx - 4),
            ibeat.eq(ipos >> dbits),
            ioff.eq(ipos[:dbits]),
        ]
        obuf = stream.SyncFIFO(beat_layout(dw) + [("role", 2), ("ioff", dbits)], 8, buffered=False)
        iq   = stream.SyncFIFO([("icrc", 32)], 4, buffered=False)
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
            obuf.sink.valid.eq(sending & (~need | lines.source.valid)),
            obuf.sink.data.eq(plain),
            obuf.sink.last.eq(tt == nbeats - 1),
            obuf.sink.bytes.eq(flen_tx - ((nbeats - 1) << dbits)),
            obuf.sink.role.eq(Mux(tt == ibeat, 1, Mux(tt == ibeat + 1, 2, 0))),
            obuf.sink.ioff.eq(ioff),
            tx_go.eq(obuf.sink.valid & obuf.sink.ready),
        ]

        # The request being answered: sent once its decision and its ICRC are good, else its
        # lines dropped.
        dropping = Signal()
        got      = Signal(lbits)   # Lines dropped.
        start    = Signal()
        self.comb += [
            start.eq(busy & ~sending & ~dropping & dec & crc),
            lines.source.ready.eq((tx_go & need) | dropping),
            self.idle.eq(~busy & ~obuf.source.valid),
        ]
        def done():
            return [busy.eq(0), dec.eq(0), crc.eq(0), sending.eq(0), dropping.eq(0), tt.eq(0), got.eq(0)]
        self.sync += [
            If(start,
                If(dec_ok & crc_ok,
                    sending.eq(1),
                    header.eq(Cat(*hdr_bytes)),
                    qp_epsn[s1_q].eq(s1_psn + 1),
                    qp_msn[s1_q].eq(qp_msn[s1_q] + 1),
                    reads.eq(reads + 1),
                ).Else(
                    dropping.eq(1),
                    If(~crc_ok, icrc_errors.eq(icrc_errors + 1)).Else(rejected.eq(rejected + 1)),
                ),
            ),
            If(tx_go,
                prevpay.eq(curpay),
                tt.eq(tt + 1),
                If(obuf.sink.last, *done()),
            ),
            If(dropping,
                If(lines.source.valid, got.eq(got + 1)),
                If((got == nl) & (rd_left == 0), *done()),
            ),
        ]

        # Output: the ICRC put in its beats (as FabricRoCEWide).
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
