#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Wide data path blocks: frames as beats of ``dw`` bytes, the ICRC of RoCEv2 at one beat per cycle,
and a wide memory port (the DRAM of the memory server, lines of ``dw`` bytes).

Beats: ``data`` holds bytes ``[dw*t, dw*t + dw)`` of the frame in beat ``t``, byte ``k`` of the
beat in ``data[8*k:8*k + 8]``; ``last`` marks the last beat, ``bytes`` its number of bytes
(1..dw; ignored on the other beats).

ICRC (``WideICRC``). The CRC covers the frame from byte 14 to the ICRC (length ``L``, a multiple
of 4 bytes for every RoCEv2 packet over IPv4: headers of 54, 58 or 70 bytes, payloads of whole
words, ICRC of 4), with masked fields and 8 bytes 0xff in front. At one beat per cycle the bytes
of the CRC do not line up with the beats; the engine lines them up from the end instead: it
processes ``q`` zero bytes then the ``L`` bytes, ``q`` such that ``q + L`` is a multiple of
``dw``, from a start value that ``q`` zero bytes bring to the usual one (the CRC register is
linear, and a zero byte is an invertible step). The frame length is known from the first beat
(IPv4 total length), so is ``q``; each beat then gives at most one full beat of CRC input,
taken from it and the beat before at a fixed offset for the frame, and the last one ends where
the ICRC starts. The CRC register is linear: after a beat it is the register after ``dw`` zero
bytes (a XOR of its 32 bits per bit) XOR a term of the beat alone (a XOR of its bits), which is
computed a stage ahead; the only loop is the 32-bit one.
"""

from functools import lru_cache

from migen import *

from litex.gen import *

from litex.soc.interconnect import stream

from exiom.roce import ROCE_ICRC_SEED, ROCE_ICRC_MASKED, crc32_update

# Beats -------------------------------------------------------------------------------------------

def beat_layout(dw):
    return [("data", 8*dw), ("bytes", bits_for(dw))]

def frame_beats(frame, dw):
    """Beats (data, last, bytes) of the bytes of a frame (tests, models)."""
    beats = []
    for i in range(0, len(frame), dw):
        chunk = bytes(frame[i:i + dw])
        beats.append((int.from_bytes(chunk.ljust(dw, b"\0"), "little"), i + dw >= len(frame), len(chunk)))
    return beats

# CRC tables --------------------------------------------------------------------------------------

def _zero(crc, n):
    for _ in range(n):
        crc = crc32_update(crc, 0)
    return crc

def _solve(columns, target):
    """x with sum(x_i * columns[i]) == target over GF(2) (32 columns of 32 bits)."""
    rows = [(columns[i], 1 << i) for i in range(32)]
    basis = {}
    for value, combo in rows:
        for bit in reversed(range(32)):
            if not (value >> bit) & 1:
                continue
            if bit in basis:
                value ^= basis[bit][0]
                combo ^= basis[bit][1]
            else:
                basis[bit] = (value, combo)
                break
    assert len(basis) == 32, "Not invertible."
    x, value = 0, target
    for bit in reversed(range(32)):
        if (value >> bit) & 1:
            value ^= basis[bit][0]
            x ^= basis[bit][1]
    assert value == 0
    return x

def icrc_start(q):
    """Start value of the CRC register that ``q`` zero bytes bring to the ICRC seed."""
    columns = [_zero(1 << i, q) for i in range(32)]
    return _solve(columns, ROCE_ICRC_SEED)

@lru_cache(maxsize=None)
def crc_tables(dw):
    """Tables of one CRC step over ``dw`` bytes: (register byte tables, data byte tables)."""
    state = [[_zero(v << (8*k), dw) for v in range(256)] for k in range(4)]
    data  = [[_zero(crc32_update(0, b), dw - 1 - i) for b in range(256)] for i in range(dw)]
    return state, data

@lru_cache(maxsize=None)
def crc_matrices(dw):
    """Bits of one CRC step over ``dw`` bytes as XORs: for each of the 32 bits of the result,
    the bits of the register (state) and of the beat (data) it is the XOR of."""
    scol = [_zero(1 << j, dw) for j in range(32)]
    dcol = [_zero(crc32_update(0, 1 << (i % 8)), dw - 1 - i//8) for i in range(8*dw)]
    state = [[j for j in range(32) if (scol[j] >> b) & 1] for b in range(32)]
    data  = [[i for i in range(8*dw) if (dcol[i] >> b) & 1] for b in range(32)]
    return state, data

def xor_tree(terms):
    """Balanced XOR of expressions (a tree, not a chain: log depth after synthesis)."""
    terms = list(terms)
    if not terms:
        return Constant(0, 1)
    while len(terms) > 1:
        terms = [terms[i] ^ terms[i + 1] if i + 1 < len(terms) else terms[i] for i in range(0, len(terms), 2)]
    return terms[0]

def crc_state(crc, dw, impl):
    """Expression of ``dw`` zero bytes applied to the CRC register ``crc``."""
    if impl == "xor":
        state, _ = crc_matrices(dw)
        return Cat(*[xor_tree(crc[j] for j in bits) for bits in state])
    state, _ = crc_tables(dw)
    return xor_tree(Array(Constant(x, 32) for x in t)[crc[8*k:8*k + 8]] for k, t in enumerate(state))

def crc_data(beat, dw, impl):
    """Expression of the ``dw`` bytes of ``beat`` applied to a CRC register of zero."""
    if impl == "xor":
        _, data = crc_matrices(dw)
        return Cat(*[xor_tree(beat[i] for i in bits) for bits in data])
    _, data = crc_tables(dw)
    return xor_tree(Array(Constant(x, 32) for x in t)[beat[8*i:8*i + 8]] for i, t in enumerate(data))

# ICRC --------------------------------------------------------------------------------------------

class WideICRC(LiteXModule):
    """ICRC of frames given one beat per cycle: ``valid``, then ``advance`` (the beat is taken);
    ``first`` on the first beat with the frame ``length`` (bytes). ``done`` pulses ``LATENCY``
    cycles after the beat where the covered bytes end was taken, ``icrc`` (as sent: least
    significant byte first) then holds the ICRC of the frame until the next ``done``.

    Five stages: the beat taken and where its CRC input is (from the frame length); lining it
    up; its data term (a XOR over the beat, in two); the register (data term XOR the register after ``dw``
    zero bytes: a XOR of 32 bits, the only feedback). ``impl``: "xor" (XOR trees, for synthesis) or "table" (table lookups, the same
    function: faster to simulate)."""
    LATENCY = 5

    def __init__(self, dw=64, impl="table"):
        assert dw in (64, 128)
        assert impl in ("xor", "table")
        self.data    = data    = Signal(8*dw)
        self.first   = first   = Signal()
        self.valid   = valid   = Signal()
        self.advance = advance = Signal()
        self.length = length = Signal(16)
        self.done   = done   = Signal()
        self.icrc   = icrc   = Signal(32)

        # # #

        dbits  = log2_int(dw)

        # Zero bytes in front: q = -(length - 18) mod dw; the CRC input starts at frame byte
        # s = 14 - q (before the frame: zeros), so it is late by one beat when s > 0.
        q_now  = Signal(dbits)
        q      = Signal(dbits)
        n_now  = Signal(16 - dbits) # CRC beats.
        n      = Signal(16 - dbits)
        self.comb += [
            q_now.eq(-(length - 18)),
            n_now.eq((length - 18 + q_now) >> dbits),
        ]
        qi  = Signal(dbits)
        ni  = Signal(16 - dbits)
        self.comb += [
            qi.eq(Mux(first, q_now, q)),
            ni.eq(Mux(first, n_now, n)),
        ]
        self.sync += If(advance & first, q.eq(q_now), n.eq(n_now))

        # Stage 0: the beat taken (r_*), with q, n of its frame and the offset of its CRC input.
        r_data  = Signal(8*dw)
        r_first = Signal()
        r_take  = Signal()
        qc      = Signal(dbits)
        nc      = Signal(16 - dbits)
        late    = Signal()
        o       = Signal(dbits + 1)
        self.sync += [
            r_data.eq(data),
            r_first.eq(first),
            r_take.eq(valid & advance),
            qc.eq(qi),
            nc.eq(ni),
            late.eq(qi < 14),
            o.eq(Mux(qi < 14, 14 - qi, dw + 14 - qi)),
        ]

        # Beat with the masked fields (first beat): bytes before the IP header are zeros (they
        # are the zeros in front), masked fields 0xff.
        masked = Signal(8*dw)
        mask_bytes = []
        for k in range(dw):
            if k < 14:
                mask_bytes.append(Constant(0, 8))
            elif k in ROCE_ICRC_MASKED:
                mask_bytes.append(Constant(0xff, 8))
            else:
                mask_bytes.append(r_data[8*k:8*k + 8])
        self.comb += masked.eq(Mux(r_first, Cat(*mask_bytes), r_data))

        prev   = Signal(8*dw)
        window = Signal(16*dw)
        self.comb += window.eq(Cat(Mux(r_first, 0, prev), masked))

        # CRC input of this beat: dw bytes of the window from offset o (2 mod 4).
        piece = Signal(8*dw)
        self.comb += Case(o, {k: piece.eq(window[8*k:8*k + 8*dw]) for k in range(2, dw, 4)})

        t   = Signal(16 - dbits)
        j   = Signal(16 - dbits)
        tc  = Signal(16 - dbits)
        jc  = Signal(16 - dbits)
        self.comb += [
            tc.eq(Mux(r_first, 0, t)),
            jc.eq(Mux(r_first, 0, j)),
        ]
        emit = Signal()
        self.comb += emit.eq(r_take & (~late | (tc != 0)) & (jc < nc))

        # The register after dw zero bytes from the start value (start of a frame).
        sstart = Signal(32)
        self.comb += Case(qc, {k: sstart.eq(_zero(icrc_start(k), dw)) for k in range(0, dw, 4)})

        self.sync += If(r_take,
            prev.eq(masked),
            t.eq(tc + 1),
            j.eq(jc + emit),
        )

        # Stage 1: the beat lined up.
        p1_emit  = Signal()
        p1_init  = Signal()
        p1_done  = Signal()
        p1_piece = Signal(8*dw)
        p1_start = Signal(32)
        self.sync += [
            p1_emit.eq(emit),
            p1_done.eq(emit & (jc == nc - 1)),
            p1_init.eq(jc == 0),
            p1_piece.eq(piece),
            p1_start.eq(sstart),
        ]

        # Stages 2 and 3: its data term, in two cycles (XORs of up to 36 bits, then of these).
        if impl == "xor":
            _, dmat = crc_matrices(dw)
            groups = [[bits[i:i + 36] for i in range(0, len(bits), 36)] for bits in dmat]
            parts  = [Signal(len(g), name=f"part{b}") for b, g in enumerate(groups)]
            self.sync += [parts[b].eq(Cat(*[xor_tree(p1_piece[i] for i in g) for g in groups[b]]))
                for b in range(32)]
            term = Cat(*[xor_tree(part[k] for k in range(len(part))) for part in parts])
        else:
            parts = Signal(32)
            self.sync += parts.eq(crc_data(p1_piece, dw, impl))
            term = parts
        q_emit  = Signal(); q_init = Signal(); q_done = Signal(); q_start = Signal(32)
        self.sync += [q_emit.eq(p1_emit), q_init.eq(p1_init), q_done.eq(p1_done), q_start.eq(p1_start)]
        p2_emit  = Signal()
        p2_init  = Signal()
        p2_done  = Signal()
        p2_data  = Signal(32)
        p2_start = Signal(32)
        self.sync += [
            p2_emit.eq(q_emit),
            p2_init.eq(q_init),
            p2_done.eq(q_done),
            p2_data.eq(term),
            p2_start.eq(q_start),
        ]

        # Stage 4: the register.
        crc = Signal(32)
        nxt = Signal(32)
        self.comb += nxt.eq(Mux(p2_init, p2_start, crc_state(crc, dw, impl)) ^ p2_data)
        self.sync += [
            If(p2_emit, crc.eq(nxt)),
            done.eq(p2_done),
            If(p2_done, icrc.eq(nxt ^ 0xffffffff)),
        ]

# Wide Memory -------------------------------------------------------------------------------------

def wide_cmd_layout(dw, abits):
    return [("adr", abits), ("we", 1), ("data", 8*dw), ("be", dw)]

def wide_rsp_layout(dw):
    return [("data", 8*dw)]

class WideMemory(LiteXModule):
    """Lines of ``dw`` bytes, ``ports`` independent ports (the ports of a DRAM controller): each
    takes one command per cycle; reads are answered in order ``latency`` cycles later (``rsp``
    is not held back: a port reads only what it can take). ``mem``: the lines."""
    def __init__(self, lines, dw=64, ports=2, latency=16):
        abits = log2_int(lines, need_pow2=False) if lines > 1 else 1
        self.dw    = dw
        self.lines = lines
        self.mem   = mem = Memory(8*dw, lines)
        self.specials += mem
        self.ports = []
        for i in range(ports):
            port = Record([])
            port.cmd = cmd = stream.Endpoint(wide_cmd_layout(dw, abits))
            port.rsp = rsp = stream.Endpoint(wide_rsp_layout(dw))
            self.ports.append(port)
            p = mem.get_port(write_capable=True, we_granularity=8)
            self.specials += p
            self.comb += [
                cmd.ready.eq(1),
                p.adr.eq(cmd.adr),
                p.dat_w.eq(cmd.data),
                p.we.eq(Mux(cmd.valid & cmd.we, cmd.be, 0)),
            ]
            # Read answers: the data of a read is there the next cycle (``was``), then through
            # ``latency - 1`` registers.
            was = Signal()
            self.sync += was.eq(cmd.valid & ~cmd.we)
            v, d = was, p.dat_r
            for k in range(latency - 1):
                nv, nd = Signal(name=f"rd_valid{i}_{k}"), Signal(8*dw, name=f"rd_data{i}_{k}")
                self.sync += [nv.eq(v), nd.eq(d)]
                v, d = nv, nd
            self.comb += [
                rsp.valid.eq(v),
                rsp.data.eq(d),
            ]
