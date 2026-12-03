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

    rxe_node.py --path rxe0@10.9.0.11:7471#0 --path rxe1@10.9.0.12:7471#1 \
        --ops put:a:256=01,get:a:256=0,flush,crash@0,get:a:256=1

One or more ports (``--path``): the first to the primary memory server, the next to the backup.
``put:KEY:SIZE``: on every memory server that answers, alloc, RDMA WRITE of a pattern from the
key, commit. ``get:KEY:SIZE``: lookup and RDMA READ, from the primary, else the backup, compared
with the pattern. Expectations after ``=``: the paths that must hold a put, the path that must
serve a get (or ``miss``). ``flush``, ``card`` (counters), ``crash`` (the memory server exits at
once): operations on the memory servers. A line of JSON per operation (phase times of each path),
then rxe's counters; exit 0 when every operation is as expected.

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

class PoolNode:
    """A GPU server with one or more ports (``paths``: (device, server, card port)), the first
    to its primary memory server, the next to its backup. A path whose memory server does not
    answer at the start is down."""
    FAILURES = (TimeoutError, ConnectionError, OSError, RuntimeError, KeyError)

    def __init__(self, paths, tenant="default"):
        self.paths = []
        for dev, server, port in paths:
            try:
                node = RxeNode(dev, server, tenant, port=port)
            except self.FAILURES as error:
                node = None
                print(json.dumps(dict(dev=dev, server=list(server), up=False,
                    error=f"{type(error).__name__}: {error}")), flush=True)
            else:
                print(json.dumps(dict(dev=dev, server=list(server), up=True, netdev=node.netdev,
                    ip=node.ip, qpn=node.qp.qp_num, target_qpn=node.target["qpn"],
                    target_ip=ip_text(node.target["ip"]), pmtu=node.target["pmtu"])), flush=True)
            self.paths.append(node)

    def put(self, key, length):
        held, phases = [], {}
        for i, node in enumerate(self.paths):
            if node is None:
                continue
            try:
                _, phases[i] = node.put(key, length)
                held.append(i)
            except self.FAILURES as error:
                phases[i] = dict(error=f"{type(error).__name__}: {error}")
        return dict(held="".join(map(str, held)), phases=phases)

    def get(self, key, length, only=None):
        phases = {}
        for i, node in enumerate(self.paths):
            if node is None or (only is not None and i != only):
                continue
            try:
                right, phases[i] = node.get(key, length)
                return dict(path=str(i), right=right, phases=phases)
            except KeyError:
                phases[i] = dict(error="miss")
            except self.FAILURES as error:
                phases[i] = dict(error=f"{type(error).__name__}: {error}")
        return dict(path="miss", right=False, phases=phases)

    def close(self):
        """Gives the target's queue pairs back (the card has a few)."""
        for node in self.paths:
            if node is None:
                continue
            try:
                node.request(op="disconnect", qpn=node.target["qpn"])
            except Exception:
                pass # Its memory server is gone.

    def control(self, i, op):
        node = self.paths[i]
        if op == "crash": # The memory server exits at once: no answer.
            try:
                node.ctl.request(tenant=node.tenant, op="crash")
            except Exception:
                pass
            return {}
        return node.request(op=op)

def round_floats(x):
    if isinstance(x, float):
        return round(x, 3)
    if isinstance(x, dict):
        return {k: round_floats(v) for k, v in x.items()}
    return x

def run_op(pool, op):
    """One operation; (result, right). Expectations after '=': the paths that must hold a put
    (=01), the path that must serve a get (=0, =1, =miss)."""
    op, _, expect = op.partition("=")
    head, _, rest = op.partition(":")
    kind, _, at = head.partition("@")
    at = int(at) if at else None
    if kind in ("flush", "card", "crash"):
        targets = [at] if at is not None else [i for i, n in enumerate(pool.paths) if n is not None]
        out = {str(i): pool.control(i, kind) for i in targets}
        return dict(result=out), True
    key, size = rest.split(":")
    if kind == "put":
        r = pool.put(key, int(size))
        return r, (r["held"] == expect) if expect else bool(r["held"])
    r = pool.get(key, int(size), only=at)
    if expect == "miss":
        return r, r["path"] == "miss"
    return r, r["right"] and (not expect or r["path"] == expect)

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--path",   action="append", required=True,
        help="DEV@HOST:PORT[#CARDPORT]: a port of this GPU server, its memory server's exchange "
             "and the card port it is cabled to. The first is the primary, the next the backup.")
    p.add_argument("--tenant", default="default")
    p.add_argument("--ops",    required=True,
        help="put:KEY:SIZE[=PATHS], get[@PATH]:KEY:SIZE[=PATH|=miss], flush[@PATH], card[@PATH], crash@PATH")
    p.add_argument("--stage",  default="", help="Name of this step, in every line of output.")
    a = p.parse_args()
    paths = []
    for spec in a.path:
        dev, _, rest = spec.partition("@")
        server, _, port = rest.partition("#")
        host, sport = server.rsplit(":", 1)
        paths.append((dev, (host, int(sport)), int(port) if port else None))
    pool = PoolNode(paths, a.tenant)
    before = [n.counters() if n else {} for n in pool.paths]
    ok = True
    for op in a.ops.split(","):
        t = time.monotonic()
        try:
            result, right = run_op(pool, op)
        except Exception as error:
            result, right = dict(error=f"{type(error).__name__}: {error}"), False
        ok &= right
        print(json.dumps(dict(stage=a.stage, op=op, ok=right, seconds=round(time.monotonic() - t, 3),
            **round_floats(result))), flush=True)
    pool.close()
    for i, n in enumerate(pool.paths):
        if n is not None:
            after = n.counters()
            print(json.dumps(dict(stage=a.stage, dev=n.dev, rxe_counters={k: after[k] - before[i].get(k, 0)
                for k in after if after[k] != before[i].get(k, 0)})), flush=True)
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
