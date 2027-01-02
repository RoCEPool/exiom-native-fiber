#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Latency of one RDMA READ from a memory node: what is simulated, and what is a budget.

Simulated (Migen, cycle exact): the RoCE target from the first beat of the request to the beats of
the response, for the general path (``FabricRoCEWide``, exiom/roce_wide.py) and for the direct
READ path (``FabricRoCEDirect``, exiom/roce_direct.py), on a memory answering ``--mem-cycles``
after the command (``WideMemory``).

Budget (constants below, each with where it comes from; none is measured on this design): the
25G port around the target, the cable, a switch, the requester's network card. Nothing here has
run on hardware: the result is an estimate to be checked on a board, not a measurement.

    python3 bench/fabric/latency.py            # table
    python3 bench/fabric/latency.py --json out.json
    python3 bench/fabric/latency.py --stripe 4096,65536   # one READ cut over 1, 2 and 4 ports

Node: first bit of the request at the node's port to the last bit of the response leaving it.
End to end: the requester posting the READ to its completion, over a cable (``direct``: 3 m of
copper, no FEC) or through one switch (``switch``: two optical links with RS-FEC).
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from migen import *

from exiom.roce import *

from test.test_fabric_roce        import roce_packet, pattern, HOST_QPN
from test.test_fabric_roce_wide   import WideDUT, configure, local
from test.test_fabric_roce_direct import DirectDUT, setup, request, VA, RKEY, PSN
from test.fabric_sim              import run_simulation

# Budget constants (ns) ----------------------------------------------------------------------------

SYS_MHZ     = 195.0    # Clock of the target: the whole chip's golden baseline (bench/fabric/golden), on the U55C. Not shown on the KU5P.
BYTE_NS     = 8/25.0   # A byte at 25 Gb/s.
PREAMBLE    = 8
MAC_RX_NS   = 50.83    # AMD PG210 (10G/25G Ethernet Subsystem), 25GE MAC + PCS, measured by AMD, without the transceiver.
MAC_TX_NS   = 29.58    # Same table.
GT_NS       = 10.0     # Transceiver, each direction: an allowance (not in PG210's figure).
PORT_CYCLES = 8        # Clock domain crossing and width conversion around the target, each direction: an allowance (exiom/eth_ports.py not simulated here).
FEC_NS      = 250.0    # RS-FEC (clause 108) on one 25G link, one direction: the figure of the IEEE 802.3 25G study group. Needed on optical links.
CABLE_NS    = 5.0*3    # 3 m.
SWITCH_NS   = 300.0    # Cut-through 25/100G switch, port to port: NVIDIA Spectrum SN2000 (vendor figure).
HOST_NS     = 800.0    # Requester: post to wire plus wire to completion. ConnectX-6 Dx data sheet ("sub 0.8 usec latency", a vendor figure for one message between two hosts); not measured with this target.
HOST_MAX_NS = 1500.0   # The same, pessimistic.
REFERENCE   = dict(name="Enfabrica EMFASYS", read_us=6.0, note="vendor figure (RDMA read access time; size, ports and topology not stated; 400/800G ports)")

# Simulation ---------------------------------------------------------------------------------------

def core(path, length, mem_cycles, dw=64):
    """Cycles of the target for one READ: first and last beat of the response out, from the cycle
    of the first beat of the request in. Returns (first, last, request beats, response beats)."""
    data  = pattern(4096, salt=1)
    marks = {}
    rq    = roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA, RKEY, length), ackreq=1)
    if path == "direct":
        dut = DirectDUT(dw=dw, latency=mem_cycles)
        def generator():
            yield from setup(dut, data)
            assert (yield from request(dut.roce, rq, marks=marks)) is not None
    else:
        dut = WideDUT(dw=dw, latency=mem_cycles)
        def generator():
            yield from configure(dut, [local(0)], psn=PSN)
            for name, value in dict(index=0, valid=1, rkey=RKEY, va=VA, length=4096, access=1, base=0, pd=0).items():
                yield getattr(dut.roce.mr_cfg, name).eq(value)
            yield dut.roce.mr_cfg.we.eq(1)
            yield
            yield dut.roce.mr_cfg.we.eq(0)
            yield dut.roce.source.ready.eq(1)
            yield
            assert (yield from request(dut.roce, rq, marks=marks)) is not None
    run_simulation(dut, generator())
    return marks["first_out"], marks["last_out"], (len(rq) + dw - 1)//dw, (ROCE_HEADER_AETH + length + 4 + dw - 1)//dw

def striped(length, ports, mem_cycles, dw=64, pmtu=4096):
    """One READ of ``length`` bytes cut in ``ports`` READs, one per queue pair (a queue pair per
    port), their requests in back to back: the general path answers them interleaved. Returns,
    per port, the (cycle of the last beat, bytes) of each response frame."""
    from exiom.pool      import FabricPool
    from exiom.topology  import two_tier
    from exiom.wide      import WideMemory, frame_beats
    from exiom.roce_wide import FabricRoCEWide
    from test.test_fabric_network   import DUT
    from test.test_fabric_roce      import MAC, IP, HOST_MAC, HOST_IP, SPORT, QPN, parse_packet
    from test.test_fabric_roce_wide import WINDOW_BITS, lines_of
    class StripeDUT(DUT):
        def __init__(self):
            DUT.__init__(self, two_tier(2), size=1024)
            self.pool = FabricPool(self.nodes[0], window_bits=WINDOW_BITS, chunk=16, busy_wait=16)
            self.wmem = WideMemory(lines_of(dw), dw=dw, ports=2, latency=mem_cycles)
            self.roce = FabricRoCEWide(self.wmem.ports[0], self.pool, node_id=0, window_bits=WINDOW_BITS,
                mac=MAC, ip=IP, dw=dw, qpn_base=QPN, qps=4, mrs=4, pt_entries=128, page_bits=12, pmtu=pmtu,
                cnp_interval=2000, slots=4)
            self.page = 4096
    assert length % (ports*dw) == 0
    dut   = StripeDUT()
    pages = max(1, (length + 4095)//4096)
    part  = length//ports
    out   = {k: [] for k in range(ports)}
    data  = pattern(pages*4096, salt=2)
    got   = {k: b"" for k in range(ports)}
    def generator():
        roce = dut.roce
        for i in range(0, len(data), dw):
            yield dut.wmem.mem[i//dw].eq(int.from_bytes(data[i:i + dw], "little"))
        yield from configure(dut, [local(1024*i) for i in range(pages)], psn=PSN)
        for k in range(ports):
            for name, value in dict(index=k, valid=1, dqpn=HOST_QPN + k, mac=HOST_MAC, ip=HOST_IP, sport=SPORT, epsn=PSN, pd=0).items():
                yield getattr(roce.qp_cfg, name).eq(value)
            yield roce.qp_cfg.we.eq(1)
            yield
        yield roce.qp_cfg.we.eq(0)
        for name, value in dict(index=0, valid=1, rkey=RKEY, va=VA, length=pages*4096, access=1, base=0, pd=0).items():
            yield getattr(roce.mr_cfg, name).eq(value)
        yield roce.mr_cfg.we.eq(1)
        yield
        yield roce.mr_cfg.we.eq(0)
        yield roce.source.ready.eq(1)
        yield
        beats = []
        for k in range(ports):
            beats += frame_beats(roce_packet(ROCE_READ_REQUEST, PSN, reth=(VA + k*part, RKEY, part), ackreq=1, dqpn=QPN + k), dw)
        frame, c, left = [], 0, ports
        while left and c < 20000:
            if beats:
                d, last, n = beats.pop(0)
                yield roce.sink.data.eq(d); yield roce.sink.bytes.eq(n); yield roce.sink.valid.eq(1); yield roce.sink.last.eq(last)
            else:
                yield roce.sink.valid.eq(0); yield roce.sink.last.eq(0)
            yield
            if (yield roce.source.valid):
                d, last, n = (yield roce.source.data), (yield roce.source.last), (yield roce.source.bytes)
                frame += list(d.to_bytes(dw, "little")[:n if last else dw])
                if last:
                    p = parse_packet(frame)
                    k = p["dqpn"] - HOST_QPN
                    out[k].append((c, len(frame)))
                    got[k] += bytes(p["payload"])
                    if p["op"] in (ROCE_READ_RESP_LAST, ROCE_READ_RESP_ONLY):
                        left -= 1
                    frame = []
            c += 1
        assert left == 0
    run_simulation(dut, generator())
    assert b"".join(got[k] for k in range(ports)) == data[:length]
    return out

def striped_ns(length, ports, mem_cycles, dw=64):
    """Node time (ns) of a READ cut over ``ports`` 25G ports: each port sends its frames in order,
    a frame once it is whole (as TxPort), one after the other on its wire."""
    cyc  = 1e3/SYS_MHZ
    out  = striped(length, ports, mem_cycles, dw)
    rx   = GT_NS + MAC_RX_NS + (ROCE_HEADER_RETH + 4 + PREAMBLE)*BYTE_NS + PORT_CYCLES*cyc
    tail = PORT_CYCLES*cyc + MAC_TX_NS + GT_NS
    end, core_last = 0.0, 0
    for frames in out.values():
        t = 0.0
        for cycle, nbytes in frames:
            t = max(t + 12*BYTE_NS, cycle*cyc) + (nbytes + PREAMBLE)*BYTE_NS   # 12 bytes between frames.
            core_last = max(core_last, cycle)
        end = max(end, t)
    return dict(length=length, ports=ports, cycles_last=core_last, core_last_ns=round(core_last*cyc, 1),
        node_ns=round(rx + end + tail, 1), gbps=round(length*8/(rx + end + tail), 2))

# Budget -------------------------------------------------------------------------------------------

def node_ns(path, length, mem_cycles, dw=64, cut_through=None):
    """Stages (ns) of the node for one READ, first bit in to last bit out."""
    cyc = 1e3/SYS_MHZ
    first, last, rq_beats, rs_beats = core(path, length, mem_cycles, dw)
    cut_through = (path == "direct") if cut_through is None else cut_through
    rq_bytes = ROCE_HEADER_RETH + 4 + PREAMBLE
    rs_bytes = ROCE_HEADER_AETH + length + 4
    tail     = rs_bytes - (rs_beats - 1)*dw
    rx       = GT_NS + MAC_RX_NS + rq_bytes*BYTE_NS + PORT_CYCLES*cyc
    # The frame starts on the wire with its first beat (cut through: but never ahead of its last
    # beat, which waits for the ICRC) or once it is whole (store and forward, as TxPort today).
    out_port = PORT_CYCLES*cyc + MAC_TX_NS + GT_NS
    wire     = (rs_bytes + PREAMBLE)*BYTE_NS
    if cut_through:
        end = max(first*cyc + wire, last*cyc + tail*BYTE_NS)
    else:
        end = last*cyc + wire
    return dict(path=path, length=length, cut_through=cut_through,
        cycles_first=first, cycles_last=last,
        rx_ns=round(rx, 1), core_ns=round(first*cyc, 1), core_last_ns=round(last*cyc, 1),
        memory_ns=round(mem_cycles*cyc, 1), tx_port_ns=round(out_port, 1), wire_ns=round(wire, 1),
        node_ns=round(rx + end + out_port, 1))

def end_to_end_ns(node, topology, host=HOST_NS):
    """The requester's view: post to completion."""
    if topology == "direct":
        way = CABLE_NS
    else:
        way = 2*CABLE_NS + 2*FEC_NS + SWITCH_NS
    return round(host + 2*way + node, 1)

def run(mem_cycles, lengths):
    rows = []
    for length in lengths:
        for path in ("wide", "direct"):
            n = node_ns(path, length, mem_cycles)
            for topology in ("direct", "switch"):
                n[f"e2e_{topology}_ns"]     = end_to_end_ns(n["node_ns"], topology)
                n[f"e2e_{topology}_max_ns"] = end_to_end_ns(n["node_ns"], topology, HOST_MAX_NS)
            rows.append(n)
    return rows

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mem-cycles", type=int, default=16, help="Memory: cycles from the command to the data.")
    parser.add_argument("--lengths",    default="64,1024,4096", help="READ lengths (bytes).")
    parser.add_argument("--json",       help="Write the results there.")
    parser.add_argument("--stripe",     help="Instead: READs of these lengths (bytes) cut over 1, 2 and 4 ports (general path).")
    args = parser.parse_args()
    if args.stripe:
        rows = [striped_ns(int(x), ports, args.mem_cycles) for x in args.stripe.split(",") for ports in (1, 2, 4)]
        print(f"Target at {SYS_MHZ:.0f} MHz, memory {args.mem_cycles} cycles, 25G ports, general path, one queue pair a port.")
        print(f"{'READ':>7} {'ports':>5} {'last':>6} {'core':>8} {'node':>8} {'cable':>8} {'switch':>8} {'Gb/s':>6}  (cycles, ns, ns, us, us)")
        for r in rows:
            r["e2e_direct_ns"], r["e2e_switch_ns"] = end_to_end_ns(r["node_ns"], "direct"), end_to_end_ns(r["node_ns"], "switch")
            print(f"{r['length']:>7} {r['ports']:>5} {r['cycles_last']:>6} {r['core_last_ns']:>8.0f} {r['node_ns']:>8.0f}"
                  f" {r['e2e_direct_ns']/1e3:>8.2f} {r['e2e_switch_ns']/1e3:>8.2f} {r['gbps']:>6.1f}")
        if args.json:
            with open(args.json, "w") as f:
                json.dump(dict(sys_mhz=SYS_MHZ, mem_cycles=args.mem_cycles, rows=rows), f, indent=2)
        return
    rows = run(args.mem_cycles, [int(x) for x in args.lengths.split(",")])
    cyc  = 1e3/SYS_MHZ
    print(f"Target at {SYS_MHZ:.0f} MHz ({cyc:.2f} ns a cycle), memory {args.mem_cycles} cycles ({args.mem_cycles*cyc:.0f} ns), 25G ports.")
    print(f"{'READ':>6} {'path':>7} {'first':>6} {'last':>5} {'core':>7} {'node':>8} {'cable':>8} {'switch':>8}  (cycles, cycles, ns, ns, us, us)")
    for r in rows:
        name = "general" if r["path"] == "wide" else "direct"
        print(f"{r['length']:>6} {name:>7} {r['cycles_first']:>6} {r['cycles_last']:>5} {r['core_last_ns']:>7.0f} {r['node_ns']:>8.0f}"
              f" {r['e2e_direct_ns']/1e3:>8.2f} {r['e2e_switch_ns']/1e3:>8.2f}")
    print(f"Reference: {REFERENCE['name']} {REFERENCE['read_us']} us, {REFERENCE['note']}.")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(dict(sys_mhz=SYS_MHZ, mem_cycles=args.mem_cycles, reference=REFERENCE, rows=rows,
                constants=dict(mac_rx_ns=MAC_RX_NS, mac_tx_ns=MAC_TX_NS, gt_ns=GT_NS, port_cycles=PORT_CYCLES, fec_ns=FEC_NS,
                    cable_ns=CABLE_NS, switch_ns=SWITCH_NS, host_ns=HOST_NS, host_max_ns=HOST_MAX_NS)), f, indent=2)

if __name__ == "__main__":
    main()
