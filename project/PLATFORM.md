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

## Bandwidth (cycle by cycle)

`bench/u55c_emu/bandwidth.py`: the card's gateware with both 100G ports at line rate (the CMACs'
322.265625 MHz sides, 100 Gb/s on the wire with FCS, preamble and gap), the target at 195.3125 MHz;
the requesters model the GPU servers' RoCE cards (4 queue pairs per port, 64 KiB messages, path
MTU 4096). Goodput is payload per second of card time over 120 us after 30 us of warm-up (WRITE:
the lines the card wrote into the HBM; READ: the responses received). Results of 2026-12-03:

| Case | Before (2026-12-03) | Now | Notes now |
|---|---|---|---|
| WRITE, all pages resident | 196.0 Gb/s | 196.0 Gb/s (98.0 per port) | 98% of the wire; no drops |
| WRITE, 1% of pages out (2 us to bring one in) | 195.2 | 195.2 | misses recovered by sequence NAKs |
| WRITE, 10% out | 187.8 | 187.8 | message latency p99 26 us (21 us without) |
| READ, 2 in flight per queue pair | 104.0 (85 + 19) | 195.5 (97.8 + 97.8) | |
| READ, 1% out | | 195.2 | |
| READ, 10% out | | 191.7 | |
| Half WRITE, half READ | 130.7 (WRITE 15) | about 200 (READ 129, WRITE 78) | the memory port's one line per cycle, read and write together |

The figures are goodput: payload per second of card time over the window. In the mixed case the
READ figure counts some data already buffered when the window opens (up to 3%).

No data errors in any case now. Before, the mixed case corrupted the first line of some WRITE
packets: a WRITE waiting for room in the mover's queue handed it the wrong first beat (fixed in
#40, with a test).

What changed for READ (exiom/roce_wide.py): a READ request is taken at once as a context of its
queue pair (two per queue pair), its slot given back; between the packets it receives, the
processing queues one response packet of the next queue pair with a context, so the READs of
several queue pairs and of both ports go out interleaved packet by packet, and no READ holds the
receive side. A READ meeting a page not resident keeps its context and goes on once the page is
in (before: given up until the requester's timeout). The other packets of a queue pair with a
READ being answered wait (responses in request order, a later WRITE not seen by an earlier READ).

## Bandwidth with the HBM and the PCIe as the card has them

The same bench with `--memory real`: the card's adapters (`exiom/wide_axi.py`) between the wide
ports and the AXI ports of the hard blocks, and models of the blocks behind them
(`bench/u55c_emu/models.py`):

- HBM: the three ports (target, DMA, word path) in turn onto all 32 pseudo-channels (the 16 GB:
  a channel holds 512 MB), line `n` on channel `n % 32`, AXI3 of 256 bits in the target's clock
  (195.3125 MHz: no clock crossing; 6.25 GB/s per channel, 200 GB/s for 25 GB/s needed). Model
  of a channel: one data bus, a read's data 124 ns after it is served, reads before writes
  (writes queued up to 12, then served down to 4), a turnaround to change direction, a row not
  open, a refresh of 260 ns every 3.9 us. The adapter keeps the reads in order per port and holds
  a read while a write of its line is not acknowledged (AXI orders neither; the model serves the
  read first).
- PCIe: the AXI4 slave bridge of the DMA IP (512 bits at 250 MHz), 1 us for a read (2 us in one
  run), 64 reads in flight (the tags), 13 GB/s each way. A transfer of the DMA is done once its
  writes to the host are acknowledged.
- A miss: 2 us to read the page from the NVMe into the host memory, then the card's DMA moves it
  to the HBM, then the page table. The DMA has a queue of transfers now (`REG_DMA_QUEUE`, 8):
  the reads of one go while the one before is written. With one transfer at a time the DMAs
  queued behind each other (at 10% out: 7 us to serve a miss, WRITE 98 Gb/s).

Results of 2026-12-04 (no data errors, no DMA errors in any case):

| Case | Ideal memory | HBM and PCIe models | Notes |
|---|---|---|---|
| WRITE, all pages resident | 196.0 Gb/s | 196.0 | |
| READ | 195.5 | 195.5 | READ message latency p50 43 us (2 in flight per queue pair) |
| Half WRITE, half READ | about 200 | 200.4 | |
| WRITE, 1% out | 195.2 | 193.8 | miss served in 3.7 us (DMA 1.5 us) |
| READ, 1% out | 195.2 | 195.2 | |
| WRITE, 10% out | 187.8 | 175.3 | miss served in 3.7 us (2.1 us without the DMA) |
| READ, 10% out | 191.7 | 188.7 | |
| Mixed, 10% out | | 183.8 | |
| WRITE, 10% out, PCIe read 2 us | | 174.5 | miss served in 4.8 us |
| WRITE, 10% out, no DMA (page table alone) | 187.8 | 187.8 | the HBM model alone costs nothing |

Other arrangements of the HBM (all pages resident): 4 channels with their AXI ports at 450 MHz
(a clock crossing each) give WRITE 196.0, READ 195.5, mixed 202.9, but hold 2 GB; 2 of them
give WRITE 184.9, READ 184.9, mixed 169.5; 8 in sys give mixed 206.0; 32 at 450 MHz mixed 206.4.
The card uses all 32 in sys: the 16 GB, no crossing, the AXI logic at 195 MHz.

Below 180 Gb/s: WRITE with 10% of the pages out. Not the bandwidth of the HBM or the PCIe (the
page table alone gives 187.8 with the HBM model): each miss costs the DMA's PCIe latency on top
of the NVMe's, and a WRITE that misses is sent again with the packets of its queue pair behind
it (about 9 per miss). More queue pairs do not help (8 per port: 158.9).

## Not settled yet

- The server the cards go in (AUX power and airflow for a passive 150 W card; the U55C is not on
  AMD's qualified list for Supermicro).
- How the 128 GPU servers' two ports each map onto cards and memory servers (primary and backup
  on different memory servers).
