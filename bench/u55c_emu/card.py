#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
The Alveo U55C card of a memory server, as the emulator runs it (project/PLATFORM.md).

The same gateware as on the card: the two 100G ports (``EthPorts``: 64-byte beats in the
domains ``eth0`` and ``eth1``, as the CMACs give them) in front of the wide RoCE target
(``FabricRoCEWide``, 128-byte beats in ``sys``), the registers and the DMA of the host
(``FabricHost``). What stands in for the card's hard blocks:

- The HBM (lines of ``dw`` bytes, three ports: target, DMA, word path), smaller than the card's
  16 GB (``hbm_bytes``). ``memory="ideal"``: ``WideMemory`` (a command a cycle per port, a fixed
  latency). ``memory="real"``: the card's adapter (``WideAXI``: the ports striped over
  ``hbm_channels`` AXI3 pseudo-channels: all 32 for the 16 GB, their AXI ports in their own
  clock ``hbm`` at ``hbm_mhz`` (the HBM IP takes 225 to 450 MHz; 250 by default), a crossing per
  channel; ``hbm_clock="sys"``: in sys, no crossing, for comparison only (the IP refuses 195 MHz))
  and ``HBMModel`` behind it.
- The PCIe and the host memory (``host_bytes``: the bounce buffer of the driver). ``ideal``:
  ``WideMemory`` behind a latency. ``real``: ``WideAXI`` on the AXI4 slave bridge of the DMA IP
  (domain ``pcie``) and ``PCIeModel`` behind it.

``hbm_view``/``host_view``: the lines of each (``get``/``set``, generators), whichever the model;
``generators()``/``clocks()``: what the simulation runs besides the card's own domains.
- The fabric between memory servers: none. ``LocalPool`` serves the word path of the target and
  of the DMA (packets not aligned on a line) from the HBM of this card; addresses of other nodes
  answer ``FABRIC_NODE``.
"""

from migen import *

from litex.gen import *

from litex.soc.interconnect import stream

from exiom.fabric    import FABRIC_OK, FABRIC_NODE
from exiom.pool      import POOL_READ, POOL_WRITE, pool_request_layout, pool_result_layout, pool_address
from exiom.wide      import WideMemory
from exiom.wide_axi  import WideAXI
from exiom.roce_wide import FabricRoCEWide
from exiom.host      import FabricHost, PoolArbiter
from exiom.eth_ports import EthPorts

from bench.u55c_emu.models import HBMModel, PCIeModel, StoreView, MemoryView

# The HBM model's times (models.HBMModel, in cycles of 450 MHz) in cycles of sys (195.3125 MHz).
HBM_TIMES_450 = dict(rd_latency=56, b_latency=24, refresh_interval=1755, refresh_cycles=117, turnaround=8, row_miss=6)

def hbm_times(mhz):
    """The HBM model's times (``HBM_TIMES_450``: cycles of 450 MHz) in cycles of ``mhz``."""
    return {k: max(1, round(v*mhz/450)) for k, v in HBM_TIMES_450.items()}

# Local Pool ---------------------------------------------------------------------------------------

class LocalPool(LiteXModule):
    """Word reads and writes (``POOL_READ``, ``POOL_WRITE``) of the global addresses of node
    ``node_id``, on the lines of ``port`` (a ``WideMemory`` port); other nodes and copies answer
    ``FABRIC_NODE``. One operation at a time: a write is a line read, then the line written."""
    def __init__(self, port, node_id, window_bits, dw):
        self.sink   = sink   = stream.Endpoint(pool_request_layout(window_bits))
        self.source = source = stream.Endpoint(pool_result_layout())

        # # #

        lw     = dw//4
        lwbits = log2_int(lw)
        node   = Signal(8)
        word   = Signal(window_bits)
        line   = Signal(window_bits - lwbits)
        lane   = Signal(lwbits)
        data   = Signal(8*dw)
        status = Signal(4)
        rdata  = Signal(32)
        self.comb += [
            node.eq(sink.adr[window_bits:]),
            word.eq(sink.adr[:window_bits]),
            line.eq(word[lwbits:]),
            lane.eq(word[:lwbits]),
        ]
        words = Array(data[32*i:32*(i + 1)] for i in range(lw))

        self.fsm = fsm = FSM(reset_state="IDLE")
        fsm.act("IDLE",
            If(sink.valid,
                If((node != node_id) | ((sink.op != POOL_READ) & (sink.op != POOL_WRITE)),
                    NextValue(status, FABRIC_NODE),
                    NextState("ANSWER")
                ).Else(
                    port.cmd.valid.eq(1), port.cmd.we.eq(0), port.cmd.adr.eq(line),
                    If(port.cmd.ready, NextState("WAIT"))
                )
            )
        )
        fsm.act("WAIT",
            port.rsp.ready.eq(1),
            If(port.rsp.valid,
                NextValue(data, port.rsp.data),
                NextValue(rdata, words[lane]),
                NextValue(status, FABRIC_OK),
                If(sink.op == POOL_WRITE, NextState("WRITE")).Else(NextState("ANSWER"))
            )
        )
        be = Signal(dw)
        self.comb += be.eq(sink.sel << (lane << 2))
        fsm.act("WRITE",
            port.cmd.valid.eq(1), port.cmd.we.eq(1), port.cmd.adr.eq(line),
            port.cmd.data.eq(Replicate(sink.dat_w, lw)), port.cmd.be.eq(be),
            If(port.cmd.ready, NextState("ANSWER"))
        )
        fsm.act("ANSWER",
            source.valid.eq(1), source.status.eq(status), source.dat_r.eq(rdata),
            source.words.eq(status == FABRIC_OK),
            If(source.ready,
                sink.ready.eq(1),
                NextState("IDLE")
            )
        )

# U55C Card ----------------------------------------------------------------------------------------

class U55CCard(LiteXModule):
    """The card: ``eth.rx[i]``/``eth.tx[i]`` (port ``i``, domain ``eth{i}``), ``host.bus``
    (registers), ``hostmem.mem`` (host memory lines), ``hbm.mem`` (HBM lines).

    The HBM holds the pages of node ``node_id``: global word address ``node_id << window_bits |
    word``, word ``i`` of line ``i // (dw // 4)``."""
    def __init__(self, mac, ip, node_id=0, dw=128, pdw=64, hbm_bytes=1 << 20, host_bytes=64 << 10,
        qps=8, mrs=4, pt_entries=512, page_bits=12, pmtu=1024, slots=4, pcie_latency=64,
        hbm_latency=16, macs=16, memory="ideal", hbm_channels=32, hbm_model=None, pcie_model=None,
        pcie_tags=64, hbm_clock="hbm", hbm_mhz=250, crc_impl="table"):
        self.dw          = dw
        self.node_id     = node_id
        self.window_bits = window_bits = log2_int(hbm_bytes//4)
        self.page_bytes  = 1 << page_bits
        self.pmtu        = pmtu
        self.pt_entries  = pt_entries
        self.host_bytes  = host_bytes

        self.memory      = memory
        if memory == "ideal":
            self.hbm      = WideMemory(hbm_bytes//dw, dw=dw, ports=3, latency=hbm_latency)
            self.hostmem  = WideMemory(host_bytes//dw, dw=dw, ports=1, latency=pcie_latency)
            self.hbm_view  = MemoryView(self.hbm.mem)
            self.host_view = MemoryView(self.hostmem.mem)
        elif memory == "real":
            # HBM: the AXI ports in ``hbm`` (``hbm_mhz``, a crossing per channel) or, for
            # comparison, in sys. With many channels each carries little: shallow FIFOs.
            self.hbm_clock = hbm_clock
            self.hbm_mhz   = 195.3125 if hbm_clock == "sys" else hbm_mhz
            few = hbm_channels <= 8
            self.hbm      = WideAXI(hbm_bytes//dw, dw=dw, ports=3, channels=hbm_channels, axi_dw=256,
                version="axi3", cd=hbm_clock, hazards=True, stride=1 << 29,
                cmd_depth=16 if few else 4, rsp_depth=32 if few else 4, max_reads=32 if few else 4,
                max_writes=16 if few else 8, wdat_depth=4 if few else (2 if hbm_clock == "sys" else 4),
                axi_regs=True, rsp_regs=True, chan_regs=not few)
            self.hostmem  = WideAXI(host_bytes//dw, dw=dw, ports=1, channels=1, axi_dw=512, version="axi4",
                cd="pcie", hazards=True, max_reads=pcie_tags, max_writes=32, rsp_depth=64, address_width=64,
                track_writes=True, axi_regs=True)
            self.hostmem.ports[0].idle = self.hostmem.idle   # The DMA's transfers end acknowledged.
            self.hbm_store, self.host_store = {}, {}
            self.hbm_view  = StoreView(self.hbm_store)
            self.host_view = StoreView(self.host_store)
            # The model's times in cycles of its clock.
            times = hbm_times(self.hbm_mhz)
            self.hbm_model  = HBMModel(self.hbm.axi, self.hbm_store, line_bytes=dw, base_mask=(1 << 29) - 1,
                **dict(times, **(hbm_model or {})))
            self.pcie_model = PCIeModel(self.hostmem.axi[0], self.host_store, line_bytes=dw,
                **dict(dict(tags=pcie_tags), **(pcie_model or {})))
        else:
            raise ValueError(memory)
        self.lpool   = LocalPool(self.hbm.ports[2], node_id, window_bits, dw)
        self.arbiter = PoolArbiter(self.lpool, ports=2)
        self.roce    = FabricRoCEWide(self.hbm.ports[0], self.arbiter.ports[0], node_id=node_id,
            window_bits=window_bits, mac=mac, ip=ip, dw=dw, qps=qps, mrs=mrs, pt_entries=pt_entries,
            page_bits=page_bits, pmtu=pmtu, slots=slots, crc_impl=crc_impl)
        self.host    = FabricHost(self.roce, self.arbiter.ports[1], wide_mem=self.hbm.ports[1],
            wide_host=self.hostmem.ports[0], node_id=node_id, window_bits=window_bits, dw=dw)
        self.comb += self.host.host.cmd.ready.eq(0) # Word path of the DMA to the host: not used.
        self.eth     = EthPorts(ports=2, pdw=pdw, dw=dw, max_bytes=pmtu + 70 + 4, macs=macs)
        self.comb += [
            self.eth.source.connect(self.roce.sink),
            self.roce.source.connect(self.eth.sink),
        ]

    def generators(self):
        """Generators of the models, by clock domain (none for the ideal models)."""
        if self.memory == "real":
            return {"hbm": [self.hbm_model.generator()], "pcie": [self.pcie_model.generator()]} \
                if self.hbm_clock == "hbm" else {"sys": [self.hbm_model.generator()], "pcie": [self.pcie_model.generator()]}
        return {}

    def clocks(self, sys_period):
        """Periods of the models' clocks for a ``sys`` period (HBM ``hbm_mhz``, PCIe 250 MHz, sys
        195.3125 MHz)."""
        if self.memory == "real":
            return {"hbm": max(2, round(sys_period*195.3125/self.hbm_mhz)), "pcie": max(2, round(sys_period*195.3125/250))}
        return {}

    def frame(self, index):
        """Global word address of HBM page ``index``."""
        return pool_address(self.node_id, index*self.page_bytes//4, self.window_bits)

    def frames(self):
        return [self.frame(i) for i in range((1 << self.window_bits)*4//self.page_bytes)]
