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

## Emulated cluster

`bench/u55c_emu/` runs the cluster without the cards, for the functional tests (here and on cloud
instances, where there is no U55C and no RoCE card to cable point to point):

- `emulator.py`: a memory server. Its U55C (`card.py`: `EthPorts` and `FabricRoCEWide` at 128
  bytes, `FabricHost`, the HBM as a smaller `WideMemory`) runs in a Migen simulation, about a
  thousand cycles a second: the same gateware as the card, slowly. The host software runs as on
  the card, through its registers and DMA: the memory tiers in front of an NVMe image, the
  journal, the connection exchange on TCP.
- `gpu_node.py`: a GPU server: a dual-port RoCEv2 requester in software (in place of the
  commercial card) and the client of the pool, with a primary and a backup memory server.
- `links.py`: the cables: UDP between processes or hosts, or the frames of a network interface.
- `test/test_u55c_cluster.py`: two memory servers and two GPU servers, crossed primary and
  backup, on one host: one address space, failover with a memory server killed, recovery from
  the journal and NVMe.

- `rxe_cluster.sh` (CI: `.github/workflows/rxe.yml`): the same cluster with the RoCE stack of
  Linux on the GPU servers, cabled as on cloud instances. Two emulated memory servers (network
  namespaces), their card ports taking the address of their interfaces (`eni:` links: addresses,
  IP checksum and ICRC rewritten), cabled to four rxe ports driven through ibverbs
  (`rxe_node.py`), as GPU servers drive their RoCE cards. `cluster_run.py` runs the scenario,
  the same on one host and on cloud instances: put, cross reads, flush, crash of a memory
  server, failover, restart from NVMe, recovery; each operation's phase times and rxe's counters
  in `steps.jsonl`.

What it does not tell: speed (the Vivado runs tell the clock; the card, the rate), and a
commercial card's own behavior beyond what rxe shows.

## Not settled yet

- The server the cards go in (AUX power and airflow for a passive 150 W card; the U55C is not on
  AMD's qualified list for Supermicro).
- How the 128 GPU servers' two ports each map onto cards and memory servers (primary and backup
  on different memory servers).
