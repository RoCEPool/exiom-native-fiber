#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""bench/fabric/golden.py: the whole chip's golden baseline and the regression checks against it;
the timing summary's hold and inter-clock slacks as vivado.py --parse reads them."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench" / "fabric"))

import golden as G  # noqa: E402


def as_results(g):
    """The baseline as vivado.py --parse would give it."""
    r = dict(g["timing"], clocks=dict(g["clocks"]), inter_clocks=dict(g["inter_clocks"]), **g["utilization"])
    return {g["identity"]["configuration"]: r}


class Baseline(unittest.TestCase):
    def test_identity(self):
        g = G.load()
        i = g["identity"]
        self.assertEqual(i["exiom_commit"][:7], "dd8966e")
        self.assertEqual(i["configuration"], "chip128_195_slr")
        self.assertTrue(i["vivado"].startswith("2025.2"))
        self.assertEqual(i["run"], "gh-47734981385")
        self.assertTrue(g["timing"]["met"])
        self.assertGreaterEqual(g["timing"]["wns"], 0)
        self.assertGreaterEqual(g["timing"]["whs"], 0)
        self.assertTrue(all(v >= 0 for v in g["clocks"].values()))
        self.assertTrue(all(c["errors"] and not any(c["errors"].values()) for c in g["bench"]["cases"].values()))


class Timing(unittest.TestCase):
    def setUp(self):
        self.g = G.load()
        self.r = as_results(self.g)
        self.c = self.r["chip128_195_slr"]

    def check(self):
        return G.timing(self.g, self.r)

    def test_itself_passes(self):
        fail, warn, lines = self.check()
        self.assertEqual((fail, warn), ([], []))
        self.assertTrue(any("sys_clk" in line for line in lines))

    def test_a_negative_clock_fails(self):
        self.c["clocks"]["hbm_clk"] = -0.010
        self.c["wns"] = -0.010
        fail, _, _ = self.check()
        self.assertTrue(any("hbm_clk" in f for f in fail))
        self.assertTrue(any("setup WNS" in f for f in fail))

    def test_a_negative_pair_of_clocks_fails(self):
        self.c["inter_clocks"]["txoutclk_out[0]_4 -> pcie_clk"] = -0.535
        fail, _, _ = self.check()
        self.assertTrue(any("txoutclk_out[0]_4 -> pcie_clk" in f for f in fail))

    def test_hold_fails(self):
        self.c["whs"] = -0.002
        self.c["hold_failing"] = 3
        fail, _, _ = self.check()
        self.assertEqual(len(fail), 2)

    def test_not_routed_fails(self):
        self.c["stage"] = "synthesized"
        self.assertTrue(self.check()[0])

    def test_less_margin_warns(self):
        self.c["clocks"]["sys_clk"] = self.g["clocks"]["sys_clk"] - 0.051
        self.c["LUT"] = self.g["utilization"]["LUT"] * 1.06
        fail, warn, _ = self.check()
        self.assertEqual(fail, [])
        self.assertEqual(len(warn), 2)
        self.assertEqual(G.report("timing", fail, warn, []), 0)

    def test_the_other_config_is_absent(self):
        self.assertTrue(G.timing(self.g, {"chip128_195": self.c})[0])


class Bench(unittest.TestCase):
    def setUp(self):
        self.g = G.load()
        self.m = {k: dict(goodput_gbps=v["goodput_gbps"], errors=dict(v["errors"]), retransmits=v["retransmits"])
                  for k, v in self.g["bench"]["cases"].items()}

    def test_itself_passes(self):
        self.assertEqual(G.bench(self.g, self.m)[0], [])

    def test_data_error_fails(self):
        self.m["read"]["errors"]["read_data"] = 1
        self.assertTrue(G.bench(self.g, self.m)[0])

    def test_slower_fails(self):
        self.m["mixed"]["goodput_gbps"] *= 0.97
        fail = G.bench(self.g, self.m)[0]
        self.assertEqual(len(fail), 1)
        self.m["mixed"]["goodput_gbps"] = self.g["bench"]["cases"]["mixed"]["goodput_gbps"] * 0.99
        self.assertEqual(G.bench(self.g, self.m)[0], [])

    def test_missing_case_fails(self):
        del self.m["write_miss_1pct"]
        self.assertTrue(G.bench(self.g, self.m)[0])

    def test_dir(self):
        with tempfile.TemporaryDirectory() as d:
            for k, v in self.m.items():
                Path(d, f"{k}.jsonl").write_text(json.dumps(v) + "\n")
            self.assertEqual(G.main(["bench", "--dir", d]), 0)


class Parse(unittest.TestCase):
    REPORT = """
| Design Timing Summary
| ---------------------
------------------------------------------------------------------------------------------------

    WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints      WHS(ns)      THS(ns)  THS Failing Endpoints  THS Total Endpoints     WPWS(ns)     TPWS(ns)  TPWS Failing Endpoints  TPWS Total Endpoints
    -------      -------  ---------------------  -------------------      -------      -------  ---------------------  -------------------     --------     --------  ----------------------  --------------------
     -0.020       -0.040                      2              1345902       -0.010       -0.030                      4              1345902        0.000        0.000                       0                580962

------------------------------------------------------------------------------------------------
| Inter Clock Table
| -----------------
------------------------------------------------------------------------------------------------

From Clock    To Clock          WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints      WHS(ns)
----------    --------          -------      -------  ---------------------  -------------------      -------
pcie_clk      txoutclk_out[0]_4   0.096        0.000                      0                  128        0.050
txoutclk_out[0]_4  pcie_clk      -0.535       -3.100                     15                  900        0.020

"""

    def test_hold_and_inter(self):
        import vivado
        t = vivado.parse_timing(self.REPORT)
        self.assertEqual((t["wns"], t["failing"], t["whs"], t["hold_failing"]), (-0.020, 2, -0.010, 4))
        inter = vivado.parse_inter(self.REPORT)
        self.assertEqual(inter, {"pcie_clk -> txoutclk_out[0]_4": 0.096, "txoutclk_out[0]_4 -> pcie_clk": -0.535})


if __name__ == "__main__":
    unittest.main()
