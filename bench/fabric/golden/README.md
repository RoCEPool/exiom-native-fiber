# The whole chip's golden baseline

`chip128_195_slr.json` is the reference every later change of the whole chip is measured against.
It records the first build of the whole chip that met every timing constraint:

| | |
|---|---|
| Commit | `dd8966e` (tag `golden/chip128_195_slr`) |
| Configuration | `chip128_195_slr`: 2 x CMAC, HBM on 32 AXI ports at 250 MHz, QDMA PCIe; the memory adapters pinned to SLR0 |
| Board, part | U55C, xcvu47p-fsvh2892-2-e |
| Tool | Vivado 2025.2 (SW Build 6299465), FPGA Developer AMI (Ubuntu) 1.19.4, r6i.2xlarge |
| Run | gh-47734981385; reports in RoCEPool/rocepool-fs, branch `aws-results/gh-47734981385` |
| Timing | Setup WNS +0.041 ns, hold WHS +0.010 ns, 0 failing endpoints. sys +0.057 ns, so sys Fmax 197.5 MHz against the 195.3 MHz target. Every clock and every pair of clocks is at or above 0 ns |
| Size | LUT 242968, FF 470158, LUTRAM 57884, BRAM 236 |
| Bench (real memory, 32 channels at 250 MHz) | write 196.02, read 190.87, mixed 205.93, write with 1 % miss 193.84 Gb/s, no data error |

## Regression

Every change is checked against the baseline in two ways (`bench/fabric/golden.py`).

**Functional.** On every push and pull request, CI's `golden-bench` job runs the four bench cases.

- The job fails on any data error.
- It also fails if a case's goodput is more than 2 % under the baseline.

**Timing.** Run this for every change that can move the whole chip's timing: the gateware, the
Vivado flow, constraints or IP settings. It needs a Vivado run of `chip128_195_slr`: AWS, RoCEPool/rocepool-fs
`aws-test`, mode `vivado`. That workflow compares the result with the baseline by itself
(`golden.py timing`).

- Fail: the configuration is not routed; any setup or hold slack is negative (the design, a clock,
  or a pair of clocks); or there is a failing endpoint.
- Warning: a clock's slack falls by more than 0.050 ns, or LUT, FF or BRAM grows by more than 5 %.
- Each clock's slack is printed next to the baseline's.

The baseline changes only through a pull request that replaces `chip128_195_slr.json` and moves the
tag. That pull request must cite a new Vivado run passing these checks and bench results from the
same commit.
