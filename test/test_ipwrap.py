#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""``bench/fabric/ipwrap.py`` on templates of the HBM and PCIe IPs as Vivado writes them (the
ports of the IPs, abridged), and the whole chip (``vivado.ChipTop``): every port the top gives the
wrappers is one of theirs, every AXI port of the IPs is connected."""

import io
import os
import re
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "bench", "fabric"))

import ipwrap

def veo(module, ports):
    lines = [f"{module} your_instance_name ("]
    for i, (name, d, w) in enumerate(ports):
        rng = f"[{w - 1} : 0] " if w > 1 else ""
        comma = "," if i < len(ports) - 1 else ""
        lines.append(f"  .{name}({name}){comma}  // {d} wire {rng}{name}")
    lines.append(");")
    return "\n".join(lines) + "\n"

def hbm_ports(channels):
    ports = [("HBM_REF_CLK_0", "input", 1), ("HBM_REF_CLK_1", "input", 1)]
    for k in range(channels):
        p = f"AXI_{k:02d}_"
        ports += [(p + "ACLK", "input", 1), (p + "ARESET_N", "input", 1),
            (p + "ARADDR", "input", 34), (p + "ARBURST", "input", 2), (p + "ARID", "input", 6),
            (p + "ARLEN", "input", 4), (p + "ARSIZE", "input", 3), (p + "ARVALID", "input", 1),
            (p + "AWADDR", "input", 34), (p + "AWBURST", "input", 2), (p + "AWID", "input", 6),
            (p + "AWLEN", "input", 4), (p + "AWSIZE", "input", 3), (p + "AWVALID", "input", 1),
            (p + "RREADY", "input", 1), (p + "BREADY", "input", 1), (p + "WDATA", "input", 256),
            (p + "WLAST", "input", 1), (p + "WSTRB", "input", 32), (p + "WDATA_PARITY", "input", 32),
            (p + "WVALID", "input", 1), (p + "ARREADY", "output", 1), (p + "AWREADY", "output", 1),
            (p + "RDATA_PARITY", "output", 32), (p + "RDATA", "output", 256), (p + "RID", "output", 6),
            (p + "RLAST", "output", 1), (p + "RRESP", "output", 2), (p + "RVALID", "output", 1),
            (p + "WREADY", "output", 1), (p + "BID", "output", 6), (p + "BRESP", "output", 2),
            (p + "BVALID", "output", 1)]
    ports += [("APB_0_PCLK", "input", 1), ("APB_0_PRESET_N", "input", 1), ("APB_1_PCLK", "input", 1),
        ("APB_1_PRESET_N", "input", 1), ("apb_complete_0", "output", 1), ("apb_complete_1", "output", 1),
        ("DRAM_0_STAT_CATTRIP", "output", 1), ("DRAM_0_STAT_TEMP", "output", 7),
        ("DRAM_1_STAT_CATTRIP", "output", 1), ("DRAM_1_STAT_TEMP", "output", 7)]
    return ports

def pcie_ports():
    ports = [("sys_clk", "input", 1), ("sys_clk_gt", "input", 1), ("sys_rst_n", "input", 1),
        ("user_lnk_up", "output", 1), ("pci_exp_txp", "output", 16), ("pci_exp_txn", "output", 16),
        ("pci_exp_rxp", "input", 16), ("pci_exp_rxn", "input", 16), ("axi_aclk", "output", 1),
        ("axi_aresetn", "output", 1), ("usr_irq_req", "input", 1), ("usr_irq_ack", "output", 1)]
    for f, d, w in (("awid", "input", 4), ("awaddr", "input", 64), ("awregion", "input", 4), ("awlen", "input", 8),
            ("awsize", "input", 3), ("awburst", "input", 2), ("awvalid", "input", 1), ("awready", "output", 1),
            ("wdata", "input", 512), ("wstrb", "input", 64), ("wlast", "input", 1), ("wvalid", "input", 1),
            ("wready", "output", 1), ("bid", "output", 4), ("bresp", "output", 2), ("bvalid", "output", 1),
            ("bready", "input", 1), ("arid", "input", 4), ("araddr", "input", 64), ("arregion", "input", 4),
            ("arlen", "input", 8), ("arsize", "input", 3), ("arburst", "input", 2), ("arvalid", "input", 1),
            ("arready", "output", 1), ("rid", "output", 4), ("rdata", "output", 512), ("rresp", "output", 2),
            ("rlast", "output", 1), ("rvalid", "output", 1), ("rready", "input", 1)):
        ports.append((f"s_axib_{f}", d, w))
    # The DMA's own master (not used): open outputs, tied inputs.
    ports += [("m_axi_awvalid", "output", 1), ("m_axi_awready", "input", 1)]
    return ports

def declared(verilog, module):
    body = verilog[verilog.index(f"module {module}"):]
    head = body[:body.index(");")]
    return set(re.findall(r"(?:input|output)\s+wire\s+(?:\[\d+:0\]\s+)?(\w+)", head))

def instance_ports(verilog, module):
    i = verilog.index(f"{module} {module}(") if f"{module} {module}(" in verilog else verilog.index(module + " ")
    body = verilog[i:verilog.index(");", i)]
    return set(re.findall(r"\.(\w+)\s*\(", body))

class TestIPWrap(unittest.TestCase):
    def test_hbm(self):
        log = io.StringIO()
        v = ipwrap.hbm(veo("hbm_0", hbm_ports(32)), 32, log)
        self.assertIn("module hbm_wrap", v)
        # Every AXI port of the 32 channels connected, the IDs from the top's (1 bit).
        for k in range(32):
            self.assertIn(f".AXI_{k:02d}_ARVALID(c{k}_ar_valid)", v)
            self.assertIn(f".AXI_{k:02d}_RDATA(c{k}_r_data)", v)
            self.assertIn(f".AXI_{k:02d}_ARID({{5'd0, c{k}_ar_id}})", v)
            self.assertIn(f".AXI_{k:02d}_ACLK(aclk)", v)
        self.assertIn(".DRAM_0_STAT_CATTRIP(cattrip)", v)
        self.assertIn(".AXI_00_WDATA_PARITY(32'd0)", v)
        self.assertIn("assign c0_r_id = 0;", v)   # The IP's RID is wider: the top's 0.

    def test_pcie(self):
        log = io.StringIO()
        v = ipwrap.pcie(veo("xdma_0", pcie_ports()), log)
        self.assertIn(".s_axib_arvalid(s_ar_valid)", v)
        self.assertIn(".s_axib_rdata(s_r_data)", v)
        self.assertIn(".s_axib_awid({3'd0, s_aw_id})", v)
        self.assertIn(".axi_aclk(aclk)", v)
        self.assertIn(".sys_clk_gt(sys_clk_gt)", v)
        self.assertIn("IBUFDS_GTE4", v)
        self.assertIn(".m_axi_awready(1'd0)", v)

    def test_chip_ports(self):
        """The whole chip's instances of the wrappers use only their ports."""
        from vivado import ChipTop
        from resources import write_verilog
        import tempfile
        log = io.StringIO()
        wraps = {"hbm_wrap": ipwrap.hbm(veo("hbm_0", hbm_ports(32)), 32, log),
                 "pcie_wrap": ipwrap.pcie(veo("xdma_0", pcie_ports()), log)}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "top.v")
            write_verilog(ChipTop(), path)
            top = open(path).read()
        for module, v in wraps.items():
            used = instance_ports(top, module)
            ports = declared(v, module)
            self.assertTrue(used, module)
            self.assertEqual(used - ports, set(), module)
            self.assertEqual(ports - used, set(), module)

if __name__ == "__main__":
    unittest.main()
