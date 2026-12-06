#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""The SLR plan's cell lists (bench/fabric/vivado.py, ``slr_cells``): registers by prefix,
memories and MultiRegs by the signals they connect to."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bench", "fabric"))

from vivado import slr_cells

VERILOG = """\
module top();
reg [2:0] xilinxmultiregimpl10 = 3'd0;
reg [2:0] xilinxmultiregimpl11 = 3'd0;
reg [2:0] xilinxmultiregimpl20 = 3'd0;
reg [2:0] xilinxmultiregimpl21 = 3'd0;
reg [2:0] xilinxmultiregimpl30 = 3'd0;
assign hbm_asyncfifo0_consume_wdomain = xilinxmultiregimpl11;
assign fabricrocewide_x = xilinxmultiregimpl21;
always @(posedge sys_clk) begin
    xilinxmultiregimpl10 <= hbm_asyncfifo0_consume;
    xilinxmultiregimpl11 <= xilinxmultiregimpl10;
    xilinxmultiregimpl20 <= eth_cdc0_produce;
    xilinxmultiregimpl21 <= xilinxmultiregimpl20;
    xilinxmultiregimpl30 <= other;
end
// Memory storage_5: 4-words x 8-bit
reg [7:0] storage_5[0:3];
reg [7:0] storage_5_dat1;
always @(posedge sys_clk) begin
    if (hbm_asyncfifo4_wrport_we)
        storage_5[hbm_asyncfifo4_wrport_adr] <= hbm_asyncfifo4_wrport_dat_w;
end
// Memory pt: 4-words x 8-bit
reg [7:0] pt[0:3];
always @(posedge sys_clk) begin
    pt[fabricrocewide_pt_wr_adr] <= fabricrocewide_pt_wr_dat_w;
end
// Memory storage: 4-words x 8-bit
reg [7:0] storage[0:3];
always @(posedge sys_clk) begin
    storage[unknown_adr] <= unknown_dat;
end
endmodule
"""

class TestSLRCells(unittest.TestCase):
    def test_sides(self):
        mem, eth = slr_cells(VERILOG)
        # Prefixes.
        self.assertIn("hbm_*", mem)
        self.assertIn("hostmem_*", mem)
        self.assertIn("roce_*", eth)
        self.assertIn("fabricrocewide*", eth)
        # Memories by their signals; one with none known on no side.
        self.assertIn("storage_5_reg*", mem)
        self.assertIn("storage_5_dat*", mem)
        self.assertIn("pt_reg*", eth)
        self.assertNotIn("storage_reg*", mem + eth)
        # MultiReg chains by their ends, every stage; one with no known end on no side.
        self.assertIn("xilinxmultiregimpl10_reg*", mem)
        self.assertIn("xilinxmultiregimpl11_reg*", mem)
        self.assertIn("xilinxmultiregimpl20_reg*", eth)
        self.assertIn("xilinxmultiregimpl21_reg*", eth)
        self.assertNotIn("xilinxmultiregimpl30_reg*", mem + eth)
        self.assertFalse(set(mem) & set(eth))

if __name__ == "__main__":
    unittest.main()
