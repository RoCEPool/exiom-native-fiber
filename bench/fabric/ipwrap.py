#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""Wrappers of the HBM and PCIe IPs for the whole chip (bench/fabric/vivado.py, ``chip128_195``).

The top (Migen) instantiates ``hbm_wrap`` and ``pcie_wrap`` with ports of its own names; this
script writes them from the IPs' instantiation templates (``.veo``, made by Vivado on the run's
host): each port of the IP matched by its name, inputs not matched tied to 0, outputs not matched
left open. Run on the host between the generation of the IPs and the synthesis (run_chip.tcl),
it says what it matched (wrap.log): a port name the IP does not have shows there, not as a
failed synthesis.

    ipwrap.py hbm  hbm_0.veo  hbm_wrap.v  --channels 32
    ipwrap.py pcie pcie_0.veo pcie_wrap.v
"""

import re
import sys
import argparse

PORT = re.compile(r"\.(\w+)\s*\(\s*[\w\[\]: ]*\s*\)\s*,?\s*//\s*(input|output|inout)\s+wire\s*(?:\[\s*(\d+)\s*:\s*(\d+)\s*\])?\s*(\w+)")

def parse_veo(text):
    """(module, [(name, direction, width)]) of an instantiation template."""
    ports = []
    for m in PORT.finditer(text):
        name, d, hi, lo = m.group(1), m.group(2), m.group(3), m.group(4)
        width = int(hi) - int(lo) + 1 if hi is not None else 1
        ports.append((name, d, width))
    mod = re.search(r"^\s*(\w+)\s+your_instance_name\s*\(", text, re.M)
    return (mod.group(1) if mod else None), ports

# AXI fields of the top's ports (as exiom/wide_axi.py names them: <channel>_<aw|w|b|ar|r>_<field>),
# from the IP's names.
AXI_FIELDS = {
    "AWADDR": ("aw", "addr"), "AWBURST": ("aw", "burst"), "AWID": ("aw", "id"), "AWLEN": ("aw", "len"),
    "AWSIZE": ("aw", "size"), "AWVALID": ("aw", "valid"), "AWREADY": ("aw", "ready"),
    "WDATA": ("w", "data"), "WSTRB": ("w", "strb"), "WLAST": ("w", "last"), "WVALID": ("w", "valid"),
    "WREADY": ("w", "ready"),
    "BID": ("b", "id"), "BRESP": ("b", "resp"), "BVALID": ("b", "valid"), "BREADY": ("b", "ready"),
    "ARADDR": ("ar", "addr"), "ARBURST": ("ar", "burst"), "ARID": ("ar", "id"), "ARLEN": ("ar", "len"),
    "ARSIZE": ("ar", "size"), "ARVALID": ("ar", "valid"), "ARREADY": ("ar", "ready"),
    "RDATA": ("r", "data"), "RID": ("r", "id"), "RLAST": ("r", "last"), "RRESP": ("r", "resp"),
    "RVALID": ("r", "valid"), "RREADY": ("r", "ready"),
}

# Widths of the top's AXI ports (the IP's may differ: the low bits are connected).
def axi_widths(data_width, address_width, version):
    return {
        ("aw", "addr"): address_width, ("aw", "burst"): 2, ("aw", "id"): 1, ("aw", "len"): 4 if version == "axi3" else 8,
        ("aw", "size"): 3, ("aw", "valid"): 1, ("aw", "ready"): 1,
        ("w", "data"): data_width, ("w", "strb"): data_width//8, ("w", "last"): 1, ("w", "valid"): 1, ("w", "ready"): 1,
        ("b", "id"): 1, ("b", "resp"): 2, ("b", "valid"): 1, ("b", "ready"): 1,
        ("ar", "addr"): address_width, ("ar", "burst"): 2, ("ar", "id"): 1, ("ar", "len"): 4 if version == "axi3" else 8,
        ("ar", "size"): 3, ("ar", "valid"): 1, ("ar", "ready"): 1,
        ("r", "data"): data_width, ("r", "id"): 1, ("r", "last"): 1, ("r", "resp"): 2, ("r", "valid"): 1, ("r", "ready"): 1,
    }

# Directions on the top's side of the wrapper: what the top drives is an input of the wrapper.
TO_SLAVE = {("aw", f) for f in ("addr", "burst", "id", "len", "size", "valid")} | \
           {("w", f) for f in ("data", "strb", "last", "valid")} | {("b", "ready")} | \
           {("ar", f) for f in ("addr", "burst", "id", "len", "size", "valid")} | {("r", "ready")}

def axi_ports(prefix, data_width, address_width, version):
    """The wrapper's AXI ports of one channel: [(name, direction, width, (channel, field))]."""
    out = []
    for key, width in axi_widths(data_width, address_width, version).items():
        d = "input" if key in TO_SLAVE else "output"
        out.append((f"{prefix}_{key[0]}_{key[1]}", d, width, key))
    return out

def write_wrapper(module, wrapper, ip_ports, top_ports, connect, log):
    """``wrapper``: ``top_ports`` [(name, dir, width)] around ``module``; ``connect(ip_name)``: the
    expression of the top's side for an IP port, or None."""
    lines = [f"// Made by bench/fabric/ipwrap.py from the template of {module}.", f"module {wrapper} ("]
    decl = []
    for name, d, w in top_ports:
        decl.append(f"  {d} wire {'[%d:0] ' % (w - 1) if w > 1 else ''}{name}")
    lines.append(",\n".join(decl))
    lines.append(");")
    conns = []
    matched, tied, open_ = 0, [], []
    for name, d, w in ip_ports:
        expr = connect(name, d, w)
        if expr is not None:
            matched += 1
            conns.append(f"  .{name}({expr})")
        elif d == "input":
            tied.append(name)
            conns.append(f"  .{name}({w}'d0)")
        else:
            open_.append(name)
            conns.append(f"  .{name}()")
    lines.append(f"{module} ip (\n" + ",\n".join(conns) + "\n);")
    lines.append("endmodule")
    log.write(f"{module}: {len(ip_ports)} ports, {matched} connected, {len(tied)} inputs tied to 0, "
              f"{len(open_)} outputs open\n")
    log.write("  tied: " + " ".join(tied) + "\n  open: " + " ".join(open_) + "\n")
    return "\n".join(lines) + "\n"

def fit(expr, have, want):
    """``expr`` of ``have`` bits for a port of ``want`` bits (low bits; zeros above)."""
    if have == want:
        return expr
    if have > want:
        return f"{expr}[{want - 1}:0]"
    return f"{{{want - have}'d0, {expr}}}"

def hbm(veo, channels, log):
    module, ports = parse_veo(veo)
    top = [("aclk", "input", 1), ("aresetn", "input", 1), ("ref_clk", "input", 1), ("apb_clk", "input", 1),
           ("apb_resetn", "input", 1), ("cattrip", "output", 1)]
    axi = {}
    for k in range(channels):
        for name, d, w, key in axi_ports(f"c{k}", 256, 34, "axi3"):
            top.append((name, d, w))
            axi[(k, key)] = (name, d, w)
    used = set()
    def connect(name, d, w):
        m = re.fullmatch(r"AXI_(\d\d)_(\w+)", name)
        if m:
            k, f = int(m.group(1)), m.group(2)
            if k >= channels:
                return None
            if f == "ACLK":
                return "aclk"
            if f == "ARESET_N":
                return "aresetn"
            if f in AXI_FIELDS:
                tname, td, tw = axi[(k, AXI_FIELDS[f])]
                if d == "input":
                    return fit(tname, tw, w)
                if w == tw:
                    used.add(tname)
                    return tname
                return None   # An output of another width (the IDs): left open, the top's 0.
            return None
        if re.fullmatch(r"HBM_REF_CLK_\d", name):
            return "ref_clk"
        if re.fullmatch(r"APB_\d_PCLK", name):
            return "apb_clk"
        if re.fullmatch(r"APB_\d_PRESET_N", name):
            return "apb_resetn"
        return None
    text = write_wrapper(module, "hbm_wrap", ports, top, connect, log)
    # Outputs of the top's side the IP does not drive (an ID wider on one side): 0.
    missing = [n for n, d, w in top if d == "output" and n not in used and n != "cattrip" and n.startswith("c")]
    extra = [f"assign {n} = 0;" for n in missing]
    cat = [p for p, d, w in ports if re.fullmatch(r"DRAM_\d_STAT_CATTRIP", p)]
    if cat:
        # The catastrophic temperature flags, to a pin (so they are not left open).
        text = text.replace(f".{cat[0]}()", f".{cat[0]}(cattrip)")
    else:
        extra.append("assign cattrip = 0;")
    log.write("hbm_wrap: top outputs not driven by the IP (0): " + " ".join(missing) + "\n")
    return text.replace("endmodule", "\n".join(extra) + "\nendmodule")

def pcie(veo, log, lanes=16):
    module, ports = parse_veo(veo)
    top = [("refclk_p", "input", 1), ("refclk_n", "input", 1), ("perst_n", "input", 1),
           ("rxp", "input", lanes), ("rxn", "input", lanes), ("txp", "output", lanes), ("txn", "output", lanes),
           ("aclk", "output", 1), ("aresetn", "output", 1), ("link_up", "output", 1)]
    axi = {}
    for name, d, w, key in axi_ports("s", 512, 64, "axi4"):
        top.append((name, d, w))
        axi[key] = (name, d, w)
    used = set()
    fields = {k.lower(): v for k, v in AXI_FIELDS.items()}
    def connect(name, d, w):
        m = re.fullmatch(r"s_axib_(\w+)", name)
        if m and m.group(1) in fields:
            tname, td, tw = axi[fields[m.group(1)]]
            if d == "input":
                return fit(tname, tw, w)
            if w == tw:
                used.add(tname)
                return tname
            return None
        return {"pci_exp_rxp": "rxp", "pci_exp_rxn": "rxn", "pci_exp_txp": "txp", "pci_exp_txn": "txn",
                "sys_clk": "sys_clk", "sys_clk_gt": "sys_clk_gt", "sys_rst_n": "perst_n",
                "axi_aclk": "aclk", "axi_aresetn": "aresetn", "user_lnk_up": "link_up"}.get(name)
    text = write_wrapper(module, "pcie_wrap", ports, top, connect, log)
    missing = [n for n, d, w in top if d == "output" and n not in used and n.startswith("s_")]
    have = {p for p, d, w in ports}
    for p, n in (("axi_aclk", "aclk"), ("axi_aresetn", "aresetn"), ("user_lnk_up", "link_up")):
        if p not in have:
            missing.append(n)
    extra = ["wire sys_clk, sys_clk_gt;",
             "IBUFDS_GTE4 #(.REFCLK_HROW_CK_SEL(2'b00)) refclk_buf (.I(refclk_p), .IB(refclk_n), .CEB(1'b0), "
             ".O(sys_clk_gt), .ODIV2(sys_clk));"]
    extra += [f"assign {n} = 0;" for n in missing]
    log.write("pcie_wrap: top outputs not driven by the IP (0): " + " ".join(missing) + "\n")
    return text.replace(");\n" + module, ");\n" + "\n".join(extra) + "\n" + module, 1)

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("kind", choices=("hbm", "pcie"))
    p.add_argument("veo")
    p.add_argument("out")
    p.add_argument("--channels", type=int, default=32)
    p.add_argument("--log", default=None)
    a = p.parse_args()
    log = open(a.log, "a") if a.log else sys.stdout
    text = open(a.veo).read()
    module, ports = parse_veo(text)
    names = {n for n, d, w in ports}
    # The ports without which the wrapper means nothing: exit 2 (the Tcl script tries another
    # configuration of the IP, or stops before the synthesis).
    need = [f"AXI_{k:02d}_ARVALID" for k in range(a.channels)] if a.kind == "hbm" else \
           ["s_axib_arvalid", "s_axib_awvalid", "s_axib_rdata", "axi_aclk", "pci_exp_rxp"]
    missing = [n for n in need if n not in names]
    if not module or missing:
        log.write(f"{a.kind}: template of {module} without {' '.join(missing) or 'a module'}\n")
        sys.exit(2)
    v = hbm(text, a.channels, log) if a.kind == "hbm" else pcie(text, log)
    with open(a.out, "w") as f:
        f.write(v)

if __name__ == "__main__":
    main()
