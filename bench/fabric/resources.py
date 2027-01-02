#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
Fabric node resource usage estimation (Yosys synth_xilinx, UltraScale+ cells).

One node of a fabric of chassis of 8 nodes (7 ports inside the chassis and the inter-chassis
ports), with the route table of the whole fabric: switch, ports (queues, retransmission), routes,
Requester, Responder with the memory port, copies. The links (transceivers, link layer), the
memory and its controller, and the user logic are not in the node: their signals are the pins of
the design synthesized.

What it gives: cells after synthesis (LUT, FF, LUT RAM, block RAM, carry) and the logic levels
of the longest path between registers (PATH: LUTs, MUXFs and CARRYs on it). What it does not give:
timing (no placement, no routing) - the levels only tell where to look. Compare with the device: for example a VU13P has 1728000
LUTs and 3456000 flip-flops.

    ./bench/fabric/resources.py --ports 9 --markdown build/fabric_resources.md

``--roce-wide 64`` (or 128) synthesizes the RoCE target with the wide data path instead
(exiom/roce_wide.py: 64 or 128 bytes per cycle, 4 KiB MTU, 16 queue pairs, 16 regions, 1024
page table entries), its memory port, network beats and fabric pool port being the pins; and the
ICRC engine alone (``WideICRC``: one of the two in the target), both with the XOR form of the
CRC (the table form is for simulation). ``--qps N``: the target alone with N queue pairs. The
fields of the queue pairs are tables in distributed RAM, their flags registers; the regions and
the dirty bits are registers (a synthesis with 256 queue pairs and 4096 entries, all registers,
ran out of the memory of the CI runner).
"""

import os
import re
import json
import time
import argparse
import tempfile
import subprocess

from migen import *

from litex.gen import *

from litex.build.xilinx import XilinxPlatform

from litex.soc.interconnect import stream

from exiom.fabric   import *
from exiom.topology import *
from exiom.pool     import *
from exiom.wide     import *
from exiom.roce_wide import FabricRoCEWide
from exiom.wide_axi  import WideAXI, _AXIEngine

# Device (for the comparison only) -----------------------------------------------------------------

DEVICE     = "xcvu13p-fhgb2104-2-e"
DEVICE_LUT = 1728000
DEVICE_FF  = 3456000

# Top ----------------------------------------------------------------------------------------------

class FabricNodeTop(LiteXModule):
    """Node 0 of a fabric of ``nodes`` nodes in chassis of 8, with ``ports`` ports."""
    def __init__(self, ports, nodes=128, link_width=128, size=4*2**40, pipelined=True, **kwargs):
        inter    = ports - 7
        chassis  = nodes//8
        assert inter >= 1 and 8*inter >= chassis - 1
        topology = two_tier(nodes, group_size=8, design_groups=chassis, inter_ports=inter)
        max_hops = min(topology.max_hops(topology.routes()) + 2, 6)
        link_ready = [Signal(name=f"link{p}_ready") for p in range(ports)]
        self.node = node = FabricNode(0,
            size       = size,
            ports      = ports,
            routes     = topology.costs()[0],
            max_hops   = max_hops,
            pipelined  = pipelined,
            link_width = link_width,
            link_ready = link_ready,
            **kwargs,
        )
        self.cd_sys = ClockDomain("sys")
        self.ios    = {self.cd_sys.clk, self.cd_sys.rst} | set(link_ready)
        endpoints   = [node.requester.sink, node.requester.source]
        endpoints  += [node.responder.cmd, node.responder.rsp] if pipelined else []
        for port in node.ports:
            endpoints += [port.sink, port.source]
        for endpoint in endpoints:
            self.ios |= set(endpoint.flatten())
        self.ios.add(node.requester.tag)
        if not pipelined:
            self.ios |= set(node.responder.mem.flatten())

class ICRCTop(LiteXModule):
    """The ICRC engine of the wide data path alone."""
    def __init__(self, dw=64):
        self.cd_sys = ClockDomain("sys")
        self.icrc = icrc = WideICRC(dw, "xor")
        self.ios = {self.cd_sys.clk, self.cd_sys.rst, icrc.data, icrc.first, icrc.valid, icrc.advance,
            icrc.length, icrc.done, icrc.icrc}

class RoCEWideTop(LiteXModule):
    """The wide RoCE target alone: network beats, DRAM port, pool port and status as pins."""
    def __init__(self, dw=64, qps=16, mrs=16, pt_entries=1024, window_bits=32):
        lines  = 1 << 20
        abits  = 20
        self.cd_sys = ClockDomain("sys")
        pool = Record([])
        pool.sink   = stream.Endpoint(pool_request_layout(window_bits))
        pool.source = stream.Endpoint(pool_result_layout())
        mem = Record([])
        mem.cmd = stream.Endpoint(wide_cmd_layout(dw, abits))
        mem.rsp = stream.Endpoint(wide_rsp_layout(dw))
        self.roce = roce = FabricRoCEWide(mem, pool, node_id=0, window_bits=window_bits, mac=0x020000e71000,
            ip=0x0a000001, dw=dw, qps=qps, mrs=mrs, pt_entries=pt_entries, page_bits=21, pmtu=4096,
            crc_impl="xor")
        self.ios = {self.cd_sys.clk, self.cd_sys.rst}
        for endpoint in [roce.sink, roce.source, pool.sink, pool.source, mem.cmd, mem.rsp, roce.miss]:
            self.ios |= set(endpoint.flatten())
        for record in [roce.qp_cfg, roce.mr_cfg, roce.pt_cfg, roce.dirty_cfg]:
            self.ios |= set(record.flatten())
        for name in ["rx_packets", "icrc_errors", "busy_drops", "acks", "naks", "fast_lines", "tx_beats", "packets"]:
            self.ios.add(getattr(roce, name))

class WideAXITop(LiteXModule):
    """The card's adapters of the wide ports to the AXI ports of its hard blocks (exiom/wide_axi.py),
    their ports and AXI ports as pins. ``hbm``: three wide ports of 128 bytes on four HBM
    pseudo-channels (AXI3, 256 bits, own clock); ``hbm32``: on all 32 (16 GB), the AXI ports in
    sys; ``pcie``: one port on the AXI4 bridge of the DMA IP (512
    bits). ``engine``: one HBM channel alone (what runs in the clock of the HBM, 450 MHz)."""
    def __init__(self, kind="hbm", dw=128, lines=1 << 27):
        self.cd_sys = ClockDomain("sys")
        self.ios = {self.cd_sys.clk, self.cd_sys.rst}
        if kind == "engine":
            abits = 25
            cmd  = stream.Endpoint([("adr", abits), ("we", 1)])
            wdat = stream.Endpoint([("data", 8*dw), ("be", dw)])
            rsp  = stream.Endpoint([("data", 8*dw)])
            from litex.soc.interconnect.axi import AXIInterface
            axi = AXIInterface(data_width=256, address_width=34, id_width=1, version="axi3")
            self.engine = _AXIEngine(cmd, wdat, rsp, axi, dw, 0, 32, 16, True)
            ends = [cmd, wdat, rsp, axi.aw, axi.w, axi.b, axi.ar, axi.r]
            self.ios.add(self.engine.wdone)
        else:
            self.cd_hbm = ClockDomain("hbm")
            self.cd_pcie = ClockDomain("pcie")
            self.ios |= {self.cd_hbm.clk, self.cd_hbm.rst, self.cd_pcie.clk, self.cd_pcie.rst}
            if kind == "hbm":
                self.adapter = a = WideAXI(lines, dw=dw, ports=3, channels=4, axi_dw=256, version="axi3", cd="hbm")
            elif kind == "hbm32":
                self.adapter = a = WideAXI(lines, dw=dw, ports=3, channels=32, axi_dw=256, version="axi3", cd="sys",
                    stride=1 << 29, cmd_depth=4, rsp_depth=4, max_reads=4, max_writes=8, wdat_depth=2)
            else:
                self.adapter = a = WideAXI(1 << 16, dw=dw, ports=1, channels=1, axi_dw=512, version="axi4", cd="pcie",
                    max_reads=64, max_writes=32, rsp_depth=64, address_width=64, track_writes=True)
                self.ios.add(a.idle)
            ends = [x for p in a.ports for x in (p.cmd, p.rsp)]
            ends += [x for axi in a.axi for x in (axi.aw, axi.w, axi.b, axi.ar, axi.r)]
        for e in ends:
            self.ios |= set(e.flatten())

# Synthesis ----------------------------------------------------------------------------------------

CELLS = {
    "LUT"    : r"LUT[1-6]",
    "FF"     : r"FD[A-Z]{2}",
    "LUTRAM" : r"RAM\d+[XM]\w*",
    "BRAM"   : r"RAMB\w+",
    "SRL"    : r"SRL\w+",
    "CARRY"  : r"CARRY\w+",
    "MUXF"   : r"MUXF\w+",
}

# LUTs of a LUT RAM cell (the others: 1).
LUTRAM_LUTS = {"RAM32M": 4, "RAM64M": 4, "RAM32M16": 8, "RAM64M8": 8, "RAM32X1D": 2, "RAM64X1D": 2,
    "RAM128X1D": 4, "RAM256X1D": 8}

def parse_stat(stat):
    """Cell counts from the Yosys stat report, with "<cell> <count>" lines (older Yosys) or
    "<count> <cell>" lines (newer Yosys). ``LUTRAM``: LUTs used as memory; ``CELLS``: every cell
    counted."""
    results = {k: 0 for k in CELLS}
    results["CELLS"] = {}
    cells   = re.findall(r"^\s+(\S+)\s+(\d+)\s*$", stat, re.M)
    cells  += [(cell, count) for count, cell in re.findall(r"^\s+(\d+)\s+(\S+)\s*$", stat, re.M)]
    for cell, count in cells:
        for k, pattern in CELLS.items():
            if re.fullmatch(pattern, cell):
                results[k] += int(count)*(LUTRAM_LUTS.get(cell, 1) if k == "LUTRAM" else 1)
                results["CELLS"][cell] = int(count)
    return results

SEQUENTIAL = re.compile(r"(FD.*|SRL.*|RAM.*|DSP.*|BUFG.*|[IO]BUF.*|\$.*dff.*|\$mem.*)")
LEVEL      = re.compile(r"(LUT\d|MUXF\d|CARRY\d)")
OUTPUTS    = {"O", "O5", "O6", "CO", "Q", "Y"}

def parse_levels(netlist):
    """Logic levels (LUTs, MUXFs, CARRYs) of the longest path from a register, memory or pin to
    one (the netlist of synth_xilinx as JSON). Yosys ltp -noff counts through the FFs of the
    Xilinx library, which it does not know as FFs: a path through the whole design."""
    module = netlist["modules"]["top"]
    driver, inputs = {}, {}
    for name, cell in module["cells"].items():
        if SEQUENTIAL.fullmatch(cell["type"]):
            continue
        dirs = cell.get("port_directions", {})
        def is_out(port):
            return dirs[port] == "output" if port in dirs else port in OUTPUTS
        inputs[name] = [b for p, bits in cell["connections"].items() if not is_out(p) for b in bits if isinstance(b, int)]
        for p, bits in cell["connections"].items():
            if is_out(p):
                for b in bits:
                    if isinstance(b, int):
                        driver[b] = name
    depth, worst = {}, {}
    for root in inputs:
        stack = [(root, False)]
        while stack:
            name, ready = stack.pop()
            if name in depth:
                continue
            preds = {driver[b] for b in inputs[name] if b in driver}
            if not ready:
                stack.append((name, True))
                stack.extend((p, False) for p in preds if p not in depth)
                continue
            weight = 1 if LEVEL.fullmatch(module["cells"][name]["type"]) else 0
            best = max(preds, key=lambda p: depth.get(p, 0), default=None)
            depth[name] = weight + (depth.get(best, 0) if best else 0)
            worst[name] = best
    if not depth:
        return 0, []
    # Named nets along the longest path, from its start: where to look.
    names = {}
    for net, info in module["netnames"].items():
        if not info.get("hide_name"):
            for b in info["bits"]:
                if isinstance(b, int):
                    names.setdefault(b, net)
    end = max(depth, key=depth.get)
    path, name = [], end
    while name:
        path.append(name)
        name = worst.get(name)
    # From: the registers or pins feeding its first cell; to: the registers or pins it feeds.
    first = path[-1]
    nets  = ["from " + names[b] for b in inputs[first] if b not in driver and b in names]
    outs  = {b for p, bits in module["cells"][end]["connections"].items() for b in bits if driver.get(b) == end}
    for cell in module["cells"].values():
        if SEQUENTIAL.fullmatch(cell["type"]):
            dirs = cell.get("port_directions", {})
            ins  = {b for p, bits in cell["connections"].items() if dirs.get(p, "input" if p not in OUTPUTS else "output") == "input" for b in bits}
            if ins & outs:
                nets += ["to " + names[b] for p, bits in cell["connections"].items() if p in OUTPUTS for b in bits if b in names]
    nets += ["to " + names[b] for b in outs if b in names and any(b in pb["bits"] for pb in module.get("ports", {}).values())]
    # The named nets the path goes through, from its start to its end, each once.
    via = []
    for name in reversed(path):
        for p, bits in module["cells"][name]["connections"].items():
            for b in bits:
                if driver.get(b) == name and b in names and names[b] not in via:
                    via.append(names[b])
    nets = sorted(set(nets), key=nets.index) + ["via " + " > ".join(via)]
    return depth[end], nets

def write_verilog(top, path):
    platform = XilinxPlatform(DEVICE, io=[])
    platform.get_verilog(top, ios=top.ios, name="top").write(path)

def synthesize(top, families=("xcup", "xcu", None)):
    with tempfile.TemporaryDirectory() as tmp:
        v = os.path.join(tmp, "top.v")
        write_verilog(top, v)
        error = None
        for family in families:
            # Older Yosys do not know every family: next one.
            option = f"-family {family} " if family else ""
            script = (f"read_verilog {v}; synth_xilinx {option}-top top -flatten; "
                f"tee -o {tmp}/stat.txt stat; write_json {tmp}/net.json")
            run = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
            if run.returncode == 0:
                results = parse_stat(open(os.path.join(tmp, "stat.txt")).read())
                results["PATH"], results["WHERE"] = parse_levels(json.load(open(os.path.join(tmp, "net.json"))))
                results["FAMILY"] = family or "default"
                return results
            error = run.stderr[-2000:]
        raise RuntimeError(f"Yosys failed: {error}")

# Main ---------------------------------------------------------------------------------------------

COLUMNS = ["LUT", "FF", "LUTRAM", "BRAM", "CARRY", "MUXF", "PATH"]

def main():
    parser = argparse.ArgumentParser(description="Fabric node resource usage estimation (Yosys).")
    parser.add_argument("--ports",       default="9",       help="Ports of the node (7 inside the chassis + inter-chassis), comma separated.")
    parser.add_argument("--nodes",       default=128,       type=int, help="Nodes of the fabric (chassis of 8).")
    parser.add_argument("--link-width",  default="128",     help="Bits per cycle of the links (32, 64, 128), comma separated.")
    parser.add_argument("--requests",    default=8,         type=int, help="Request slots of the Requester.")
    parser.add_argument("--queue-depth", default=4,         type=int, help="Packets per receive queue.")
    parser.add_argument("--copy-lanes",  default=2,         type=int, help="Copies at a time.")
    parser.add_argument("--wishbone",    action="store_true", help="Wishbone memory instead of the memory port.")
    parser.add_argument("--verilog",     default=None,      help="Only write the Verilog of the first configuration to this file.")
    parser.add_argument("--json",        default=None,      help="Save results to JSON file.")
    parser.add_argument("--markdown",    default=None,      help="Append the results as a Markdown table to this file.")
    parser.add_argument("--roce-wide",   default=None,      type=int, help="The wide RoCE target instead, bytes per beat (64, 128).")
    parser.add_argument("--qps",         default=16,        type=int, help="With --roce-wide: queue pairs of the target (other than 16: the target alone).")
    args = parser.parse_args()

    results = {}
    rows    = []
    configurations = []
    if args.roce_wide:
        if args.qps == 16:
            configurations.append((f"ICRC engine, {args.roce_wide}-byte beats", lambda: ICRCTop(dw=args.roce_wide)))
        configurations.append((f"RoCE target, {args.roce_wide}-byte beats, {args.qps} QPs",
            lambda: RoCEWideTop(dw=args.roce_wide, qps=args.qps)))
        if args.roce_wide == 128 and args.qps == 16:
            configurations.append(("HBM adapter, 3 ports, 4 channels", lambda: WideAXITop("hbm")))
            configurations.append(("HBM adapter, 32 channels in sys", lambda: WideAXITop("hbm32")))
            configurations.append(("HBM channel (450 MHz)", lambda: WideAXITop("engine")))
            configurations.append(("PCIe adapter (AXI4 bridge)", lambda: WideAXITop("pcie")))
    else:
        for ports in [int(p) for p in args.ports.split(",")]:
            for link_width in [int(w) for w in args.link_width.split(",")]:
                configurations.append((f"{args.nodes} nodes, {ports} ports, {link_width}-bit links",
                    lambda ports=ports, link_width=link_width: FabricNodeTop(ports, nodes=args.nodes,
                        link_width=link_width, pipelined=not args.wishbone, requests=args.requests,
                        queue_depth=args.queue_depth, copy_lanes=args.copy_lanes)))
    print(f"{'Configuration':34s}" + "".join(f"{k:>10s}" for k in COLUMNS) + f"{'LUT %':>8s}{'FF %':>8s}{'Time':>8s}")
    for name, build in configurations:
        top = build()
        if args.verilog:
            write_verilog(top, args.verilog)
            return
        start = time.time()
        r = results[name] = synthesize(top)
        r["LUT%"]  = round(100*(r["LUT"] + r["LUTRAM"] + r["SRL"])/DEVICE_LUT, 1)
        r["FF%"]   = round(100*r["FF"]/DEVICE_FF, 1)
        r["TIME"]  = round(time.time() - start)
        print(f"{name:34s}" + "".join(f"{str(r[k]):>10s}" for k in COLUMNS) + f"{r['LUT%']:>8}{r['FF%']:>8}{r['TIME']:>7}s", flush=True)
        print("    longest path through: " + ", ".join(r["WHERE"][:12] + (r["WHERE"][-1:] if len(r["WHERE"]) > 12 else [])), flush=True)
        rows.append([name] + [r[k] for k in COLUMNS] + [r["LUT%"], r["FF%"], r["FAMILY"]])

    for path in [args.json, args.markdown]:
        if path:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if args.json:
        json.dump(results, open(args.json, "w"), indent=2)
    if args.markdown:
        new = not os.path.exists(args.markdown)
        with open(args.markdown, "a") as f:
            if new:
                header = ["Node"] + ["LUT", "FF", "LUT RAM", "Block RAM", "Carry", "MUXF", "Logic levels",
                    "LUT % of VU13P", "FF % of VU13P", "Yosys family"]
                f.write("| " + " | ".join(header) + " |\n|" + "---|"*len(header) + "\n")
            for row in rows:
                f.write("| " + " | ".join(str(c) for c in row) + " |\n")

if __name__ == "__main__":
    main()
