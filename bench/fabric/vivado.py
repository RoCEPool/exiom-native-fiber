#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""Vivado timing of the wide RoCE target: synthesis, placement and routing out of context.

Writes a directory with the Verilog of each configuration, its clock constraint, a Tcl script and
run.sh (runs the configurations in parallel on a host with Vivado: the AWS FPGA Developer AMI,
whose license is for the xcvu47p of the F2 instances). The board is the Alveo U55C (``--board``):
its device, xcu55c-fsvh2892-2L-e, is the VU47P die in the same package, so the runs use the
xcvu47p the license covers, with the MACs on the CMAC sites and GTs wired to the U55C's two QSFP28
cages and their reference clocks on the U55C's pins. Then
``--parse DIR`` reads the reports into a table and JSON: worst slack, the clock reached
(1 / (period - WNS)), cells, and the path of the worst slack.

What it says: whether the target alone (no MAC, no PCIe, its ports not constrained) closes timing
at the clock of 200 Gb/s for its width (64 bytes at 390.625 MHz, 128 bytes at 195.3125 MHz).
"""

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Boards: the device to run on and, for the whole chip, each MAC's CMAC site, GTs and reference
# clock pin (positive side). "u55c": QSFP0 and QSFP1 of the Alveo U55C (as AMD's OpenNIC shell
# places them), on the xcvu47p (the die and package of the U55C's xcu55c; -2L runs at the speed of
# -2). "any": the first CMAC sites and GTs the IP offers, the reference clocks placed by Vivado.
BOARDS = {
    "u55c": {"part": "xcvu47p-fsvh2892-2-e",
             "cmacs": [("CMACE4_X0Y3", "X0Y24~X0Y27", "AD42"), ("CMACE4_X0Y4", "X0Y28~X0Y31", "AB42")]},
    "any":  {"part": "xcvu47p-fsvh2892-2-e", "cmacs": []},
}

# Name: (bytes per beat, MHz). 200 Gb/s = 25 GB/s. Out of context: the target alone. "eth": the
# whole chip, the target behind two 100G MACs (CMAC hard blocks, GTY), see EthTop.
CONFIGS = {
    "roce128_195": (128, 195.3125),
    "roce64_390":  (64,  390.625),
    "eth128_195":  (128, 195.3125),
}

def is_eth(name):
    return name.startswith("eth")

TCL = """\
set name   [lindex $argv 0]
set part   [lindex $argv 1]
set jobs   [lindex $argv 2]
set_param general.maxThreads $jobs
read_verilog $name/top.v
read_xdc -mode out_of_context $name/clock.xdc
synth_design -top top -part $part -mode out_of_context -flatten_hierarchy rebuilt
report_utilization -file $name/synth_util.rpt
report_timing_summary -max_paths 5 -file $name/synth_timing.rpt
opt_design
place_design
phys_opt_design
route_design
phys_opt_design
report_utilization -file $name/util.rpt
report_timing_summary -max_paths 10 -file $name/timing.rpt
report_timing -max_paths 1 -nworst 1 -sort_by slack -file $name/worst.rpt
puts "DONE $name"
"""

RUN = """\
#!/bin/bash
# Runs the configurations in parallel; progress.txt says where each one is.
cd "$(dirname "$0")"
settings=$(ls /tools/Xilinx/Vivado/*/settings64.sh /opt/Xilinx/Vivado/*/settings64.sh \\
           /tools/Xilinx/*/Vivado/settings64.sh /opt/Xilinx/*/Vivado/settings64.sh 2>/dev/null | sort | tail -1)
[ -n "$settings" ] && source "$settings"
[ -f /etc/profile.d/xilinx.sh ] && source /etc/profile.d/xilinx.sh
which vivado > tool.txt 2>&1; vivado -version >> tool.txt 2>&1
jobs=$(( $(nproc) / {n} )); [ $jobs -lt 1 ] && jobs=1
for name in {names}; do
  (echo "$name started $(date -u +%FT%TZ)" >> progress.txt
   tcl=run.tcl; case $name in eth*) tcl=run_eth.tcl;; esac
   vivado -mode batch -nojournal -log $name/vivado.log -source $tcl -tclargs $name {part} $jobs > /dev/null 2>&1
   echo "$name finished $(date -u +%FT%TZ) rc=$?" >> progress.txt) &
done
wait
echo "all finished $(date -u +%FT%TZ)" >> progress.txt
"""

# Inputs of cmac_usplus (AXI4-Stream, no AXI4-Lite; Vivado 2025.2) that EthTop does not drive: 0
# (the instantiation template lists them; one left open gets its logic trimmed in the GT wrapper,
# and opt_design stops on a LUT with an input missing).
CMAC_TIED = ["gt_loopback_in", "gtwiz_reset_tx_datapath", "gtwiz_reset_rx_datapath",
    *[f"ctl_rx_check_{k}_{t}" for k in ("etype", "mcast", "opcode", "sa", "ucast") for t in ("gcp", "gpp", "pcp", "ppp")],
    *[f"ctl_rx_enable_{t}" for t in ("gcp", "gpp", "pcp", "ppp")],
    "ctl_rx_pause_ack", "ctl_rx_pause_enable", "ctl_rx_force_resync", "ctl_rx_test_pattern", "core_rx_reset",
    "ctl_tx_send_idle", "ctl_tx_send_rfi", "ctl_tx_send_lfi", "ctl_tx_test_pattern", "core_tx_reset",
    "ctl_tx_pause_enable", *[f"ctl_tx_pause_quanta{k}" for k in range(9)],
    *[f"ctl_tx_pause_refresh_timer{k}" for k in range(9)], "ctl_tx_pause_req", "ctl_tx_resend_pause",
    "tx_preamblein", "core_drp_reset", "drp_addr", "drp_di", "drp_en", "drp_we"]

class EthTop:
    """The whole chip for timing: two 100G MACs (cmac_usplus IP, AXI4-Stream, 64 bytes at
    322 MHz, made by the Tcl script), the ports (exiom/eth_ports.py), the wide RoCE target at
    128 bytes in sys, a block RAM memory in place of the DRAM (WideMemory). The configuration
    (queue pairs, regions, page table, pool answers) comes from a shift register fed by one pin,
    and what the target gives out (pool requests, misses, counters) goes to one pin through a
    XOR: none of it is constant, so none of the logic goes away. Pins: the GTs, their reference
    clocks, sys_clk, init_clk (100 MHz, the MACs'), rst, cfg_in, obs."""
    def __new__(cls, dw=128, qps=16, mrs=16, pt_entries=1024, window_bits=32, lines=4096):
        from functools import reduce
        from operator import xor, or_
        from migen import ClockDomain, ClockDomainsRenamer, Signal, Record, Instance, Cat, Mux
        from litex.gen import LiteXModule
        from litex.soc.interconnect import stream
        from exiom.eth_ports import EthPorts
        from exiom.wide import WideMemory, beat_layout
        from exiom.pool import pool_request_layout, pool_result_layout
        from exiom.roce_wide import FabricRoCEWide

        class _EthTop(LiteXModule):
            def __init__(self):
                self.cd_sys = cd_sys = ClockDomain("sys")
                self.cd_eth0 = ClockDomain("eth0")
                self.cd_eth1 = ClockDomain("eth1")
                sys_clk  = Signal(name="sys_clk")
                rst      = Signal(name="rst")
                init_clk = Signal(name="init_clk")
                cfg_in   = Signal(name="cfg_in")
                obs      = Signal(name="obs")
                self.comb += [cd_sys.clk.eq(sys_clk), cd_sys.rst.eq(rst)]
                self.ios = {sys_clk, rst, init_clk, cfg_in, obs}

                pool = Record([])
                pool.sink   = stream.Endpoint(pool_request_layout(window_bits))
                pool.source = stream.Endpoint(pool_result_layout())
                self.mem  = mem  = WideMemory(lines, dw=dw, ports=1, latency=8)
                self.roce = roce = FabricRoCEWide(mem.ports[0], pool, node_id=0, window_bits=window_bits,
                    mac=0x020000e71000, ip=0x0a000001, dw=dw, qps=qps, mrs=mrs, pt_entries=pt_entries,
                    page_bits=21, pmtu=4096, crc_impl="xor")
                self.eth = eth = EthPorts(ports=2, pdw=64, dw=dw)
                self.comb += [
                    eth.source.connect(roce.sink),
                    roce.source.connect(eth.sink),
                ]

                # MACs.
                for i in range(2):
                    rx, tx = eth.rx[i], eth.tx[i]
                    usrclk  = Signal(name=f"eth{i}_clk")
                    usr_rst = Signal(name=f"eth{i}_rst")
                    rkeep   = Signal(64)
                    tkeep   = Signal(64)
                    one     = Signal(65)
                    pins = {k: Signal(n, name=f"gt{i}_{k}") for k, n in
                        (("rxp", 4), ("rxn", 4), ("txp", 4), ("txn", 4), ("refclk_p", 1), ("refclk_n", 1))}
                    self.ios |= set(pins.values())
                    # Registers between the ports and the MAC both ways (the MAC's AXI4-Stream
                    # side has logic of its own on them).
                    r_valid, r_data, r_last, r_keep = Signal(), Signal(512), Signal(), Signal(64)
                    t_buf = ClockDomainsRenamer(f"eth{i}")(stream.Buffer([("data", 512), ("keep", 64)]))
                    self.add_module(name=f"tx_mac{i}", module=t_buf)
                    eth_sync = getattr(self.sync, f"eth{i}")
                    eth_sync += [rx.valid.eq(r_valid), rx.data.eq(r_data), rx.last.eq(r_last)]
                    self.comb += [
                        t_buf.sink.valid.eq(tx.valid), t_buf.sink.data.eq(tx.data), t_buf.sink.last.eq(tx.last),
                        t_buf.sink.keep.eq(tkeep), tx.ready.eq(t_buf.sink.ready),
                    ]
                    self.comb += [
                        getattr(self, f"cd_eth{i}").clk.eq(usrclk),
                        getattr(self, f"cd_eth{i}").rst.eq(usr_rst),
                    ]
                    # Contiguous keep (ones from byte 0): the bytes are where its ones end, found
                    # by its edge then an OR per bit (a few levels, at 322 MHz).
                    eth_sync += rx.bytes.eq(Cat(*[reduce(or_, [rkeep[m - 1] & (~rkeep[m] if m < 64 else 1)
                            for m in range(1, 65) if (m >> b) & 1]) for b in range(7)]))
                    self.comb += [
                        one.eq(1 << tx.bytes),
                        tkeep.eq(Mux(tx.last, (one - 1)[:64], (1 << 64) - 1)),
                    ]
                    self.specials += Instance(f"cmac_usplus_{i}",
                        i_gt_rxp_in=pins["rxp"], i_gt_rxn_in=pins["rxn"],
                        o_gt_txp_out=pins["txp"], o_gt_txn_out=pins["txn"],
                        i_gt_ref_clk_p=pins["refclk_p"], i_gt_ref_clk_n=pins["refclk_n"],
                        i_init_clk=init_clk, i_sys_reset=rst,
                        o_gt_txusrclk2=usrclk, i_rx_clk=usrclk,
                        o_usr_tx_reset=usr_rst,
                        o_rx_axis_tvalid=r_valid, o_rx_axis_tdata=r_data, o_rx_axis_tlast=r_last,
                        o_rx_axis_tkeep=rkeep,
                        o_tx_axis_tready=t_buf.source.ready, i_tx_axis_tvalid=t_buf.source.valid,
                        i_tx_axis_tdata=t_buf.source.data, i_tx_axis_tlast=t_buf.source.last,
                        i_tx_axis_tkeep=t_buf.source.keep, i_tx_axis_tuser=0,
                        i_ctl_tx_enable=1, i_ctl_rx_enable=1, i_drp_clk=init_clk,
                        **{f"i_{port}": 0 for port in CMAC_TIED},
                    )

                # Configuration in: a shift register.
                ins = []
                for r in (roce.qp_cfg, roce.mr_cfg, roce.pt_cfg, roce.dirty_cfg):
                    ins += list(r.flatten())
                ins += [pool.sink.ready, roce.miss.ready]
                ins += [s for s in pool.source.flatten() if s is not pool.source.ready]
                n = sum(len(x) for x in ins)
                sr = Signal(n)
                self.sync += sr.eq(Cat(cfg_in, sr[:-1]))
                k = 0
                for x in ins:
                    self.comb += x.eq(sr[k:k + len(x)])
                    k += len(x)

                # What comes out: one pin.
                outs = [s for s in pool.sink.flatten() if s is not pool.sink.ready]
                outs += [s for s in roce.miss.flatten() if s is not roce.miss.ready]
                outs += [pool.source.ready]
                for name in ("rx_packets", "icrc_errors", "busy_drops", "acks", "naks", "fast_lines", "tx_beats",
                             "packets", "misses"):
                    outs.append(getattr(roce, name))
                outs += eth.rx_frames + eth.rx_dropped + eth.tx_frames + [eth.misses]
                bits = Cat(*outs)
                # XOR in two register stages (a tree of LUTs in each).
                w = (len(bits) + 63)//64
                part = Signal(w)
                self.sync += [part[j].eq(reduce(xor, [bits[b] for b in range(64*j, min(64*(j + 1), len(bits)))]))
                    for j in range(w)]
                self.sync += obs.eq(reduce(xor, [part[j] for j in range(w)]))

        return _EthTop()

ETH_TCL = """\
# Whole chip: the two MACs (cmac_usplus IP) made here, then synthesis, placement, routing.
set name   [lindex $argv 0]
set part   [lindex $argv 1]
set jobs   [lindex $argv 2]
set_param general.maxThreads $jobs
create_project -in_memory -part $part
file mkdir $name/ip
# The valid values of a parameter of the IP: it tells them (in the log) when given one that is not.
proc valid_values {ip param log} {
  catch {set_property CONFIG.$param {none} $ip}
  set f [open $log r]; set data [read $f]; close $f
  set vals {}
  foreach line [split $data "\n"] {
    if {[string match "*($param)*Valid values are - *" $line]} {
      set rest [string range $line [expr {[string first "Valid values are - " $line] + 19}] end]
      set vals {}
      foreach v [split $rest ","] { lappend vals [string trim $v] }
    }
  }
  return $vals
}
# The board's CMAC sites and GTs ({site gts} per MAC), when it gives them.
set cmac_sites {}
if {[file exists $name/board.tcl]} { source $name/board.tcl }
set used_gt {}
for {set i 0} {$i < 2} {incr i} {
  create_ip -name cmac_usplus -vendor xilinx.com -library ip -module_name cmac_usplus_$i -dir $name/ip
  set ip [get_ips cmac_usplus_$i]
  set_property -dict [list CONFIG.CMAC_CAUI4_MODE {1} CONFIG.NUM_LANES {4x25} CONFIG.USER_INTERFACE {AXIS} \
    CONFIG.GT_REF_CLK_FREQ {161.1328125} CONFIG.GT_DRP_CLK {100} CONFIG.ENABLE_AXI_INTERFACE {0}] $ip
  # A CMAC site and GTs of its own: the first ones the IP offers that the other MAC does not use
  # (the IP tells its valid values when given one that is not).
  if {[llength $cmac_sites] > $i} {
    set_property CONFIG.CMAC_CORE_SELECT [lindex $cmac_sites $i 0] $ip
    set_property CONFIG.GT_GROUP_SELECT  [lindex $cmac_sites $i 1] $ip
  } else {
    set cores [lsort [valid_values $ip CMAC_CORE_SELECT $name/vivado.log]]
    puts "CMAC sites: $cores"
    set_property CONFIG.CMAC_CORE_SELECT [lindex $cores $i] $ip
    set gts [valid_values $ip GT_GROUP_SELECT $name/vivado.log]
    puts "GT groups for [lindex $cores $i]: $gts"
    foreach g $gts { if {[lsearch $used_gt $g] < 0} { set_property CONFIG.GT_GROUP_SELECT $g $ip; lappend used_gt $g; break } }
  }
  puts "cmac_usplus_$i: [get_property CONFIG.CMAC_CORE_SELECT $ip] [get_property CONFIG.GT_GROUP_SELECT $ip]"
  generate_target all $ip
  foreach f [glob -nocomplain $name/ip/cmac_usplus_$i/*.veo] { file copy -force $f $name/ }
  synth_ip $ip
}
read_verilog $name/top.v
synth_design -top top -part $part -flatten_hierarchy rebuilt
read_xdc $name/clock.xdc
report_utilization -file $name/synth_util.rpt
report_timing_summary -max_paths 5 -file $name/synth_timing.rpt
opt_design
place_design
phys_opt_design
route_design
phys_opt_design
report_utilization -file $name/util.rpt
report_timing_summary -max_paths 10 -file $name/timing.rpt
report_timing -max_paths 1 -nworst 1 -sort_by slack -file $name/worst.rpt
report_clock_interaction -file $name/clocks.rpt
puts "DONE $name"
"""

def write(out, names, board="u55c"):
    from resources import RoCEWideTop, write_verilog
    os.makedirs(out, exist_ok=True)
    for name in names:
        dw, mhz = CONFIGS[name]
        os.makedirs(os.path.join(out, name), exist_ok=True)
        if is_eth(name):
            write_verilog(EthTop(dw=dw), os.path.join(out, name, "top.v"))
            with open(os.path.join(out, name, "clock.xdc"), "w") as f:
                f.write(f"create_clock -period {1000/mhz:.4f} -name sys_clk [get_ports sys_clk]\n"
                        "create_clock -period 10.000 -name init_clk [get_ports init_clk]\n"
                        "create_clock -period 6.206 -name gt0_ref [get_ports gt0_refclk_p]\n"
                        "create_clock -period 6.206 -name gt1_ref [get_ports gt1_refclk_p]\n"
                        # The ports cross with asynchronous FIFOs (Gray pointers, MultiReg): sys
                        # is asynchronous to every other clock (the GTs' clocks are named by the IP).
                        "set_clock_groups -asynchronous -group [get_clocks sys_clk] "
                        "-group [get_clocks -filter {NAME != sys_clk}]\n")
                for i, (site, gts, pin) in enumerate(BOARDS[board]["cmacs"]):
                    f.write(f"set_property PACKAGE_PIN {pin} [get_ports gt{i}_refclk_p]\n")
            with open(os.path.join(out, name, "board.tcl"), "w") as f:
                f.write(f"# {board}\nset cmac_sites {{" +
                        " ".join(f"{{{site} {gts}}}" for site, gts, pin in BOARDS[board]["cmacs"]) + "}\n")
        else:
            write_verilog(RoCEWideTop(dw=dw), os.path.join(out, name, "top.v"))
            with open(os.path.join(out, name, "clock.xdc"), "w") as f:
                f.write(f"create_clock -period {1000/mhz:.4f} -name sys_clk [get_ports sys_clk]\n")
    with open(os.path.join(out, "run.tcl"), "w") as f:
        f.write(TCL)
    with open(os.path.join(out, "run_eth.tcl"), "w") as f:
        f.write(ETH_TCL)
    with open(os.path.join(out, "run.sh"), "w") as f:
        f.write(RUN.replace("{n}", str(len(names))).replace("{names}", " ".join(names)).replace("{part}", BOARDS[board]["part"]))
    with open(os.path.join(out, "board.txt"), "w") as f:
        f.write(board + "\n")
    os.chmod(os.path.join(out, "run.sh"), 0o755)

def parse_timing(text):
    """WNS, TNS, failing endpoints of the design (report_timing_summary), or None."""
    m = re.search(r"WNS\(ns\)\s+TNS\(ns\)\s+TNS Failing Endpoints.*?\n\s*-+.*?\n\s*(\S+)\s+(\S+)\s+(\S+)", text, re.S)
    if not m:
        return None
    return {"wns": float(m.group(1)), "tns": float(m.group(2)), "failing": int(m.group(3))}

def parse_clocks(text):
    """WNS of each clock with paths inside it (the Intra Clock Table of report_timing_summary)."""
    m = re.search(r"\| Intra Clock Table.*?\n-+\n\n.*?\n\s*-+.*?\n(.*?)\n\n", text, re.S)
    clocks = {}
    for line in (m.group(1).splitlines() if m else []):
        f = line.split()
        if len(f) >= 2:
            try:
                clocks[f[0]] = float(f[1])
            except ValueError:
                pass
    return clocks

def parse_util(text):
    cells = {}
    for key, pattern in (("LUT", r"\|\s*CLB LUTs\*?\s*\|\s*(\d+)"), ("FF", r"\|\s*CLB Registers\s*\|\s*(\d+)"),
                         ("LUTRAM", r"\|\s*LUT as Memory\s*\|\s*(\d+)"), ("BRAM", r"\|\s*Block RAM Tile\s*\|\s*([\d.]+)")):
        m = re.search(pattern, text)
        if m:
            cells[key] = float(m.group(1))
    return cells

def parse_worst(text):
    """Start, end and logic levels of the worst path."""
    get = lambda p: (re.search(p, text) or [None, ""])[1].strip()
    return {"source": get(r"Source:\s+(\S+)"), "destination": get(r"Destination:\s+(\S+)"),
            "levels": get(r"Logic Levels:\s+(.+)"), "data_path": get(r"Data Path Delay:\s+(.+)")}

def parse(out):
    results = {}
    for name, (dw, mhz) in CONFIGS.items():
        d = os.path.join(out, name)
        if not os.path.isdir(d):
            continue
        r = {"bytes_per_beat": dw, "target_mhz": mhz}
        read = lambda f: open(os.path.join(d, f)).read() if os.path.exists(os.path.join(d, f)) else ""
        timing = parse_timing(read("timing.rpt"))
        r["stage"] = "routed" if timing else ("synthesized" if parse_timing(read("synth_timing.rpt")) else "not done")
        timing = timing or parse_timing(read("synth_timing.rpt"))
        if timing:
            period = 1000/mhz
            r.update(timing)
            # The clock reached: the sys clock's own slack (in the whole chip, the worst path
            # may be in another clock).
            clocks = parse_clocks(read("timing.rpt") or read("synth_timing.rpt"))
            r["clocks"] = clocks
            sys_wns = clocks.get("sys_clk", timing["wns"])
            r["sys_wns"] = sys_wns
            r["fmax_mhz"] = round(1000/(period - sys_wns), 1)
            r["met"] = timing["wns"] >= 0
            r["gbps"] = round(min(r["fmax_mhz"], mhz)*1e6*dw*8/1e9, 1)
        r.update(parse_util(read("util.rpt") or read("synth_util.rpt")))
        r["worst"] = parse_worst(read("worst.rpt"))
        results[name] = r
    return results

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out",     default="vivado_roce", help="Directory to write (or to parse).")
    p.add_argument("--configs", default="roce128_195,roce64_390", help="Configurations, comma separated: " + ", ".join(CONFIGS))
    p.add_argument("--board",   default="u55c", choices=list(BOARDS), help="Board: device, and the MACs' sites and pins.")
    p.add_argument("--parse",   action="store_true", help="Read the reports of --out.")
    p.add_argument("--check",   action="store_true", help="With --parse: exit 1 unless every configuration of --out is routed with WNS >= 0.")
    a = p.parse_args()
    if a.parse:
        results = parse(a.out)
        print(f"{'Configuration':14} {'Stage':12} {'Target':>8} {'WNS ns':>8} {'sys Fmax':>8} {'Gb/s':>6} {'LUT':>7} {'FF':>7} {'BRAM':>5}  Met")
        for name, r in results.items():
            print(f"{name:14} {r['stage']:12} {r['target_mhz']:8.1f} {r.get('wns', float('nan')):8.3f} "
                  f"{r.get('fmax_mhz', 0):8.1f} {r.get('gbps', 0):6.1f} {r.get('LUT', 0):7.0f} {r.get('FF', 0):7.0f} "
                  f"{r.get('BRAM', 0):5.0f}  {r.get('met')}")
            others = {c: v for c, v in r.get("clocks", {}).items() if c != "sys_clk" and not c.startswith("GTYE4")}
            if others:
                print("    other clocks (WNS ns): " + ", ".join(f"{c} {v:+.3f}" for c, v in others.items()))
            w = r["worst"]
            if w["source"]:
                print(f"    worst path: {w['source']} -> {w['destination']} ({w['levels']}; {w['data_path']})")
        with open(os.path.join(a.out, "results.json"), "w") as f:
            json.dump(results, f, indent=2)
        if a.check:
            bad = [n for n, r in results.items() if r["stage"] != "routed" or not r.get("met")]
            if bad or not results:
                print("NOT MET: " + (", ".join(bad) if bad else "no results"))
                sys.exit(1)
            print("MET: " + ", ".join(results))
    else:
        write(a.out, a.configs.split(","), a.board)
        print(f"Wrote {a.out}: run {a.out}/run.sh on a host with Vivado, then --parse --out {a.out}.")

if __name__ == "__main__":
    main()
