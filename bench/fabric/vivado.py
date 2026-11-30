#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""Vivado timing of the wide RoCE target: synthesis, placement and routing out of context.

Writes a directory with the Verilog of each configuration, its clock constraint, a Tcl script and
run.sh (runs the configurations in parallel on a host with Vivado: the AWS FPGA Developer AMI,
whose license is for the xcvu47p of the F2 instances: UltraScale+ like the VU13P). Then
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

PART = "xcvu47p-fsvh2892-2-e"

# Name: (bytes per beat, MHz). 200 Gb/s = 25 GB/s.
CONFIGS = {
    "roce128_195": (128, 195.3125),
    "roce64_390":  (64,  390.625),
}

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
   vivado -mode batch -nojournal -log $name/vivado.log -source run.tcl -tclargs $name {part} $jobs > /dev/null 2>&1
   echo "$name finished $(date -u +%FT%TZ) rc=$?" >> progress.txt) &
done
wait
echo "all finished $(date -u +%FT%TZ)" >> progress.txt
"""

def write(out, names):
    from resources import RoCEWideTop, write_verilog
    os.makedirs(out, exist_ok=True)
    for name in names:
        dw, mhz = CONFIGS[name]
        os.makedirs(os.path.join(out, name), exist_ok=True)
        write_verilog(RoCEWideTop(dw=dw), os.path.join(out, name, "top.v"))
        with open(os.path.join(out, name, "clock.xdc"), "w") as f:
            f.write(f"create_clock -period {1000/mhz:.4f} -name sys_clk [get_ports sys_clk]\n")
    with open(os.path.join(out, "run.tcl"), "w") as f:
        f.write(TCL)
    with open(os.path.join(out, "run.sh"), "w") as f:
        f.write(RUN.replace("{n}", str(len(names))).replace("{names}", " ".join(names)).replace("{part}", PART))
    os.chmod(os.path.join(out, "run.sh"), 0o755)

def parse_timing(text):
    """WNS, TNS, failing endpoints of the design (report_timing_summary), or None."""
    m = re.search(r"WNS\(ns\)\s+TNS\(ns\)\s+TNS Failing Endpoints.*?\n\s*-+.*?\n\s*(\S+)\s+(\S+)\s+(\S+)", text, re.S)
    if not m:
        return None
    return {"wns": float(m.group(1)), "tns": float(m.group(2)), "failing": int(m.group(3))}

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
            r["fmax_mhz"] = round(1000/(period - timing["wns"]), 1)
            r["met"] = timing["wns"] >= 0
            r["gbps"] = round(r["fmax_mhz"]*1e6*dw*8/1e9, 1) if not r["met"] else round(mhz*1e6*dw*8/1e9, 1)
        r.update(parse_util(read("util.rpt") or read("synth_util.rpt")))
        r["worst"] = parse_worst(read("worst.rpt"))
        results[name] = r
    return results

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out",     default="vivado_roce", help="Directory to write (or to parse).")
    p.add_argument("--configs", default=",".join(CONFIGS), help="Configurations, comma separated: " + ", ".join(CONFIGS))
    p.add_argument("--parse",   action="store_true", help="Read the reports of --out.")
    a = p.parse_args()
    if a.parse:
        results = parse(a.out)
        print(f"{'Configuration':14} {'Stage':12} {'Target':>8} {'WNS ns':>8} {'Fmax':>7} {'Gb/s':>6} {'LUT':>7} {'FF':>7} {'BRAM':>5}  Met")
        for name, r in results.items():
            print(f"{name:14} {r['stage']:12} {r['target_mhz']:8.1f} {r.get('wns', float('nan')):8.3f} "
                  f"{r.get('fmax_mhz', 0):7.1f} {r.get('gbps', 0):6.1f} {r.get('LUT', 0):7.0f} {r.get('FF', 0):7.0f} "
                  f"{r.get('BRAM', 0):5.0f}  {r.get('met')}")
            w = r["worst"]
            if w["source"]:
                print(f"    worst path: {w['source']} -> {w['destination']} ({w['levels']}; {w['data_path']})")
        with open(os.path.join(a.out, "results.json"), "w") as f:
            json.dump(results, f, indent=2)
    else:
        write(a.out, a.configs.split(","))
        print(f"Wrote {a.out}: run {a.out}/run.sh on a host with Vivado, then --parse --out {a.out}.")

if __name__ == "__main__":
    main()
