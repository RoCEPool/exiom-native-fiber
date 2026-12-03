#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
A GPU server's port with the RoCE stack of Linux (ibverbs: rxe here, or a real RoCE card), talking
to a memory server: the connection exchange on TCP, then RDMA WRITE and READ from the kernel's
queue pair, as the client library of a GPU server does.

    rxe_node.py --dev rxe0 --server 192.168.201.1:7471 --ops put:a:256,put:b:4096,get:a:256

``put:KEY:SIZE``: alloc, RDMA WRITE of a pattern from the key, commit. ``get:KEY:SIZE``: lookup,
RDMA READ, compared with the pattern. Exit 0 when every operation is right; a line of JSON per
operation.

Needs pyverbs (rdma-core); the source address of the queue pair is the IPv4 of the device's
network interface (its RoCE v2 GID).
"""

import os
import sys
import json
import time
import random
import socket
import argparse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from exiom.connect import Client

from pyverbs.device import Context
from pyverbs.pd     import PD
from pyverbs.cq     import CQ
from pyverbs.mr     import MR
from pyverbs.qp     import QP, QPCap, QPInitAttr, QPAttr
from pyverbs.addr   import AHAttr, GlobalRoute, GID
from pyverbs.wr     import SGE, SendWR
try:
    import pyverbs.enums as e
except ImportError:
    import pyverbs.libibverbs_enums as e

MTUS = {256: e.IBV_MTU_256, 512: e.IBV_MTU_512, 1024: e.IBV_MTU_1024, 2048: e.IBV_MTU_2048,
    4096: e.IBV_MTU_4096}

def pattern(key, length):
    seed = sum(key.encode())
    return bytes((seed + 13*i) & 0xff for i in range(length))

def roce_v2_gid(dev, port=1):
    """(index, IPv4) of the RoCE v2 GID of an IPv4 address of the device."""
    base = f"/sys/class/infiniband/{dev}/ports/{port}"
    for name in sorted(os.listdir(f"{base}/gids"), key=int):
        try:
            gid  = open(f"{base}/gids/{name}").read().strip()
            kind = open(f"{base}/gid_attrs/types/{name}").read().strip()
        except OSError:
            continue
        if kind == "RoCE v2" and gid.startswith("0000:0000:0000:0000:0000:ffff:"):
            h = gid.split(":")[-2:]
            ip = socket.inet_ntoa(bytes.fromhex(h[0] + h[1]))
            return int(name), ip
    raise RuntimeError(f"No RoCE v2 IPv4 GID on {dev}.")

def netdev_mac(dev, port=1):
    netdev = open(f"/sys/class/infiniband/{dev}/ports/{port}/gid_attrs/ndevs/0").read().strip()
    return netdev, int(open(f"/sys/class/net/{netdev}/address").read().strip().replace(":", ""), 16)

def ip_int(text):
    return int.from_bytes(socket.inet_aton(text), "big")

def ip_text(value):
    return socket.inet_ntoa(value.to_bytes(4, "big"))

def ipv4_gid(value):
    """The GID of an IPv4 address (IPv4-mapped IPv6), in the form pyverbs takes."""
    return "0000:0000:0000:0000:0000:ffff:%04x:%04x" % (value >> 16, value & 0xffff)

class RxeNode:
    def __init__(self, dev, server, tenant="default", size=1 << 16, timeout=18, retry_cnt=7, port=None):
        self.dev = dev
        self.ctx = Context(name=dev)
        self.pd  = PD(self.ctx)
        self.cq  = CQ(self.ctx, 64)
        self.mr  = MR(self.pd, size, e.IBV_ACCESS_LOCAL_WRITE)
        cap = QPCap(max_send_wr=16, max_recv_wr=1, max_send_sge=1, max_recv_sge=1)
        self.qp  = QP(self.pd, QPInitAttr(qp_type=e.IBV_QPT_RC, scq=self.cq, rcq=self.cq, cap=cap))
        self.gid_index, self.ip = roce_v2_gid(dev)
        self.netdev, self.mac = netdev_mac(dev)
        self.psn = random.randrange(1 << 24)
        self.tenant = tenant
        self.ctl = Client(server, timeout=60)
        # The UDP source port rxe uses for the queue pair (as the kernel computes it); the target
        # answers to the RoCE port whatever this is.
        sport = 0xc000 | (self.qp.qp_num & 0x3fff)
        extra = {} if port is None else dict(port=port)
        r = self.request(op="connect", qpn=self.qp.qp_num, psn=self.psn, mac=self.mac,
            ip=ip_int(self.ip), sport=sport, **extra)
        self.target = r
        gr = GlobalRoute(dgid=GID(ipv4_gid(r["ip"])), sgid_index=self.gid_index,
            hop_limit=64)
        attr = QPAttr(port_num=1)
        attr.qp_access_flags    = e.IBV_ACCESS_LOCAL_WRITE
        attr.path_mtu           = MTUS[r["pmtu"]]
        attr.dest_qp_num        = r["qpn"]
        attr.rq_psn             = 0
        attr.sq_psn             = self.psn
        attr.max_rd_atomic      = 1
        attr.max_dest_rd_atomic = 1
        attr.min_rnr_timer      = 12
        attr.timeout            = timeout   # 4.096 us << timeout: about a second (the emulator is slow).
        attr.retry_cnt          = retry_cnt
        attr.rnr_retry          = 7
        attr.ah_attr            = AHAttr(gr=gr, is_global=1, port_num=1)
        self.qp.to_rts(attr)

    def request(self, **message):
        r = self.ctl.request(tenant=self.tenant, **message)
        if not r["ok"]:
            raise KeyError(r["error"])
        return r

    def _post(self, opcode, rkey, va, length, wait=120.0):
        sge = SGE(self.mr.buf, length, self.mr.lkey)
        wr  = SendWR(opcode=opcode, num_sge=1, sg=[sge], send_flags=e.IBV_SEND_SIGNALED)
        wr.set_wr_rdma(rkey, va)
        self.qp.post_send(wr)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            n, wcs = self.cq.poll()
            if n:
                wc = wcs[0]
                if wc.status != e.IBV_WC_SUCCESS:
                    raise RuntimeError(f"Work completion status {wc.status} (opcode {opcode}).")
                return
            time.sleep(0.005)
        raise TimeoutError("No work completion.")

    def put(self, key, length):
        """Phase times (s): alloc (TCP), write (RDMA WRITE to its completion), commit (TCP)."""
        t = {}
        data = pattern(key, length)
        t0 = time.monotonic()
        a = self.request(op="alloc", key=key, length=length)
        t1 = time.monotonic()
        self.mr.write(data, length, 0)
        self._post(e.IBV_WR_RDMA_WRITE, a["rkey"], a["va"], length)
        t2 = time.monotonic()
        self.request(op="commit", key=key, version=a["version"])
        t3 = time.monotonic()
        return True, dict(alloc=t1 - t0, write=t2 - t1, commit=t3 - t2, va=a["va"])

    def get(self, key, length):
        """(right, phase times): lookup (TCP), read (RDMA READ to its completion)."""
        t0 = time.monotonic()
        l = self.request(op="lookup", key=key)
        assert l["length"] == length, l
        t1 = time.monotonic()
        self.mr.write(bytes(length), length, 0)
        self._post(e.IBV_WR_RDMA_READ, l["rkey"], l["va"], length)
        t2 = time.monotonic()
        data = self.mr.read(length, 0)
        return data == pattern(key, length), dict(lookup=t1 - t0, read=t2 - t1, va=l["va"])

    def counters(self):
        """rxe's own counters of the device (retries, timeouts, NAKs seen, ...)."""
        base = f"/sys/class/infiniband/{self.dev}/ports/1/hw_counters"
        out = {}
        for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
            try:
                out[name] = int(open(f"{base}/{name}").read())
            except (OSError, ValueError):
                pass
        return out

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dev",    required=True, help="RDMA device (rxe0, or a RoCE card).")
    p.add_argument("--server", required=True, help="HOST:PORT of the memory server's connection exchange.")
    p.add_argument("--tenant", default="default")
    p.add_argument("--ops",    required=True, help="put:KEY:SIZE,get:KEY:SIZE,...")
    p.add_argument("--port",   type=int, default=None, help="Card port this device is cabled to.")
    a = p.parse_args()
    host, port = a.server.rsplit(":", 1)
    node = RxeNode(a.dev, (host, int(port)), a.tenant, port=a.port)
    print(json.dumps(dict(dev=a.dev, netdev=node.netdev, ip=node.ip, qpn=node.qp.qp_num,
        target_qpn=node.target["qpn"], pmtu=node.target["pmtu"])), flush=True)
    ok = True
    before = node.counters()
    for op in a.ops.split(","):
        kind, key, size = op.split(":")
        t = time.monotonic()
        try:
            right, phases = (node.put if kind == "put" else node.get)(key, int(size))
            result = dict(op=op, ok=right, phases={k: (round(v, 3) if isinstance(v, float) else v)
                for k, v in phases.items()})
        except Exception as error:
            result = dict(op=op, ok=False, error=f"{type(error).__name__}: {error}")
        result["seconds"] = round(time.monotonic() - t, 3)
        ok &= result["ok"]
        print(json.dumps(result), flush=True)
    after = node.counters()
    print(json.dumps(dict(rxe_counters={k: after[k] - before.get(k, 0) for k in after
        if after[k] != before.get(k, 0)})), flush=True)
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
