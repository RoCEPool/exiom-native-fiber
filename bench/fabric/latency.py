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
    args = parser.parse_args()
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
