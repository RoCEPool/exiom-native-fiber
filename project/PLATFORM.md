# Platform: Alveo U55C

Decided 2026-11-30: the fabric (`exiom/`, the wide RoCE target behind `exiom/eth_ports.py`) is
built for the AMD Alveo U55C, and the cluster tests from here on are set up with it.

## The card

| | Alveo U55C (A-U55C-P00G-PQ-G) |
|---|---|
| Device | xcu55c-fsvh2892-2L-e: the Virtex UltraScale+ VU47P die, same package |
| Network | 2 x QSFP28, 100GbE each (CAUI-4 on GTY, CMAC hard blocks) |
| Memory | 16 GB HBM2 on the device, 460 GB/s; no DDR on the card |
| Host | PCIe Gen3 x16, or two Gen4 x8 (bifurcated slot) |
| Form | single slot, full height, half length, passive cooling; 150 W with the 2x3 AUX power cable |
| Tools | Vivado ML Standard (no license) when the board part `xilinx.com:au55c:part0:1.0` is the target, not the bare part |

## Where the MACs are

As AMD's OpenNIC shell places them (`script/board_settings/au55c.tcl`,
`src/cmac_subsystem/vivado_ip/cmac_usplus_{0,1}_au55c.tcl`, `constr/au55c/pins.xdc`):

| Port | CMAC site | GTs | Reference clock (161.1328125 MHz) |
|---|---|---|---|
| QSFP0 | CMACE4_X0Y3 | X0Y24~X0Y27 | AD42 / AD43 |
| QSFP1 | CMACE4_X0Y4 | X0Y28~X0Y31 | AB42 / AB43 |

`bench/fabric/vivado.py --board u55c` (the default) places the two MACs of the whole-chip run
there. It runs on xcvu47p-fsvh2892-2-e, the device the AWS FPGA Developer AMI's license covers:
the same die and package as the xcu55c (-2L runs at the speed of -2), so sites, pins and timing
carry over. `--board any` keeps the earlier placement (the first sites the IP offers).

## What it means for the target

- Two 100G ports per card feed one 128-byte target at 195.3125 MHz: 200 Gb/s per card, which is
  what the whole-chip timing in `FABRIC.md` closes.
- The memory behind the target: the HBM (16 GB, 460 GB/s) keeps up with 200 Gb/s (25 GB/s) with
  room to spare. Host memory through PCIe does not: Gen3 x16 or Gen4 x8 carries about 13 GB/s of
  data, about half of the line rate. Data served at line rate lives in the HBM; the host and its
  NVMe sit behind it.
- Bitstreams for the card itself (not the timing runs) need the board files
  (`au55c_boardfiles`) and the board's XDC.

## Not settled yet

- The server the cards go in (AUX power and airflow for a passive 150 W card; the U55C is not on
  AMD's qualified list for Supermicro).
- How the 128 GPU servers' two ports each map onto cards and memory servers (primary and backup
  on different memory servers).
