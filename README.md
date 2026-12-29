# eXiom Native Fiber

An FPGA memory pool over native fiber. FPGA nodes linked by their own transceivers form one shared
address space. GPU servers read and write it as a RoCEv2 target, through the commodity RDMA
network cards they already have.

The aim is an open memory pool node for small and mid-size GPU clusters: commodity 25G to 100G
network cards and ordinary memory modules, giving the architecture of purpose-built memory fabrics
at a fraction of their entry cost.

```
 GPU server -- RDMA NIC ==(RoCEv2, Ethernet)==+
 GPU server -- RDMA NIC ==(RoCEv2, Ethernet)==+==> eXiom node <==(fiber)==> eXiom node <==> ...
                                              |     RoCE target              fabric
                                              |     memory window            memory window
                                              +---- one pool, one address space -------------
```

## What is in it

The gateware is written in Python with [Migen](https://github.com/m-labs/migen) and
[LiteX](https://github.com/enjoy-digital/litex). It has three layers, all in `exiom/`:

| Layer | What it does | Modules |
|---|---|---|
| Fabric | Tagged read and write requests between symmetric nodes, over several hops. Every node is a requester, a responder and a switch with a static route table. | `fabric.py`, `topology.py`, `network.py` |
| Pool | The memory windows of all nodes seen as one address space. A window of 2^40 words gives 4 TiB per node and 1 PiB for 256 nodes. | `pool.py`, `memory.py`, `wide_axi.py` |
| RoCE target | The responder of RoCEv2 Reliable Connected queue pairs: RDMA READ and WRITE, memory regions with page tables, protection domains, PSN checks, ICRC and CNP. The wide version moves 128 bytes per cycle for two 100G ports. | `roce.py`, `roce_wide.py`, `wide.py`, `eth_ports.py` |

Host software sits next to the gateware:

- `tier.py`: memory tiers. The fabric's memory is a cache of pages that live on NVMe.
- `connect.py`: the connection exchange with clients, address allocation and a key-value index.
- `host.py`: the registers and DMA channel between the host and the card.
- `frame.py`, `block_cache.py`, `rma.py`: control frames, a near-tier block cache, and remote
  memory access over a SerWB link.

"Native fiber" means the nodes talk to each other directly through the FPGA's transceivers, with
a light request/response format, and not through Ethernet switches. RoCEv2 is only the face the
pool shows to the servers.

## Status

| Part | State |
|---|---|
| Whole chip on the Alveo U55C (two 100G ports, HBM, PCIe) | Implemented in Vivado 2025.2 with every timing constraint met. This build is the golden baseline: see [bench/fabric/golden](bench/fabric/golden/README.md). |
| Throughput of that configuration | 191 to 206 Gb/s in the simulation bench, with no data error. These are simulation figures, not measurements on a card. |
| RoCE over consumer USB4 | A dual-host test plan in [bench/usb4_dual](bench/usb4_dual/README.md). On two AWS hosts over Ethernet (`dual` mode), basic transfers, the load matrix and recovery after a client exit pass. Recovery after a link cycle does not pass yet, and the plan has not run on real USB4 machines. |
| Cluster emulation | `bench/u55c_emu` runs a memory server with its card in simulation and the host software as on hardware. It is functional, not fast. |
| Lower-cost node (Kintex UltraScale+ KU5P, DDR4 DIMMs, four 25G ports) | Board design stage. Nothing of it is in this repository yet. |

## Where things are

- `exiom/`: the fabric, the pool, the RoCE target and the host software.
- `bench/fabric/`: the whole-chip builds (`vivado.py`), the simulation bench (`sim.py`), and the
  golden baseline with its regression (`golden.py`, `golden/`).
- `bench/u55c_emu/`: the U55C card and a cluster of memory servers in emulation.
- `bench/usb4_dual/`: the dual-host RoCE test plan and its verdicts.
- `bench/rma/`, `bench/serwb/`, `bench/serdes/`: link-level benches.
- `liteiclink/`: the transceiver wrappers and SerWB, from upstream LiteICLink.
- `test/`: unit tests of all of the above.

## Getting started

1. Install Python 3 and LiteX: follow the LiteX
   [installation guide](https://github.com/enjoy-digital/litex/wiki/Installation).
2. Install this repository:

   ```sh
   python3 setup.py develop --user
   ```

3. Run the tests. This is what CI runs:

   ```sh
   python3 -m pytest -v
   ```

4. Run the bench against the golden baseline:

   ```sh
   python3 bench/fabric/golden.py bench --run
   ```

   It fails on any data error, or if a case's goodput is more than 2 % under the baseline.

Timing needs a Vivado run of the whole chip. The rules for comparing it with the baseline are in
[bench/fabric/golden](bench/fabric/golden/README.md).

## Built on LiteICLink

This repository is a fork of [LiteICLink](https://github.com/enjoy-digital/liteiclink) by
EnjoyDigital, the LiteX library of small inter-chip communication cores. The `liteiclink/`
directory keeps its transceiver wrappers (Xilinx GTP, GTX, GTH and GTY, Lattice ECP5, Gowin GTR12)
and SerWB, Wishbone over a serial link. Their documentation is in [doc/serdes.md](doc/serdes.md),
[doc/serwb.md](doc/serwb.md) and [doc/manual](doc/manual/README.md).

## License

- `exiom/` and the eXiom benches and tests: Apache-2.0, Copyright (c) 2026 RoCEPool. Each file
  carries its own header.
- `liteiclink/` and the rest of the upstream code: the two-clause BSD license, Copyright 2017-2024
  EnjoyDigital. See [LICENSE](LICENSE).

## Contributing

The rules for changes are in [AGENTS.md](AGENTS.md): one topic per pull request, what was tested
and on which hardware, and a regression against the golden baseline for anything that can move
the whole chip's behaviour or timing.
