#!/usr/bin/env bash
#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0
#
# The U55C emulator against the RoCE stack of Linux (rxe), on one host (root): a memory server
# (in a network namespace) whose two card ports are cabled to two ports of the host, each with
# its rxe device: the two GPU servers' ports. They use ibverbs (rxe_node.py), as with a commercial
# RoCE card. (rxe stays in the root namespace, where its UDP socket is.)
#
#   namespace ms: emulator.py, card ports on ms0 and ms1 (raw frames), TCP on 192.168.200.2:7471
#   root: g0 10.0.1.2 (rxe0) -- ms0, g1 10.0.1.3 (rxe1) -- ms1; the card 10.0.1.1 through g0 for
#         traffic from 10.0.1.2 and through g1 from 10.0.1.3 (policy routing)
#
# Checked: WRITE and READ through each port (one and several packets, a page miss first, a value
# shorter than a line), and values written through one port read through the other. Exit 0 when
# all are right.
#
# Usage: sudo PYTHON=/path/to/python3 bench/u55c_emu/rxe_cluster.sh [OUTDIR]

set -u
HERE=$(cd "$(dirname "$0")" && pwd)
PY=${PYTHON:-python3}
OUT=${1:-/tmp/rxe_cluster}
CARD_MAC=02:00:00:e7:10:01
CARD_IP=10.0.1.1
mkdir -p "$OUT"
log() { echo "[$(date +%T)] $*" | tee -a "$OUT/steps.log"; }

cleanup() {
    [ -n "${EMU:-}" ] && kill "$EMU" 2>/dev/null
    rdma link del rxe0 2>/dev/null; rdma link del rxe1 2>/dev/null
    ip netns del ms 2>/dev/null
    ip link del g0 2>/dev/null; ip link del g1 2>/dev/null; ip link del mm 2>/dev/null
    ip rule del from 10.0.1.2 table 101 2>/dev/null; ip rule del from 10.0.1.3 table 102 2>/dev/null
}
trap cleanup EXIT
cleanup

modprobe rdma_rxe || { log "rdma_rxe: kernel module not available"; exit 2; }
uname -r | tee -a "$OUT/steps.log"

offloads_off() { # Checksums computed in software: the frames cross the veth as sent.
    ethtool -K "$1" tx off rx off tso off gso off gro off >/dev/null 2>&1
}
ip netns add ms
ip netns exec ms ip link set lo up
ip link add mm type veth peer name mmn netns ms
ip addr add 192.168.200.1/24 dev mm; ip link set mm up
ip netns exec ms ip addr add 192.168.200.2/24 dev mmn
ip netns exec ms ip link set mmn up
sysctl -qw net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.default.rp_filter=0
for p in 0 1; do
    ip link add g$p type veth peer name ms$p netns ms
    ip netns exec ms sysctl -qw net.ipv6.conf.ms$p.disable_ipv6=1
    ip netns exec ms ip link set ms$p mtu 1500 promisc on up
    ip netns exec ms ethtool -K ms$p tx off rx off tso off gso off gro off >/dev/null 2>&1
    sysctl -qw net.ipv6.conf.g$p.disable_ipv6=1 net.ipv4.conf.g$p.rp_filter=0
    offloads_off g$p
    ip link set g$p mtu 1500 up
    ip addr add 10.0.1.$((p + 2))/32 dev g$p
    ip rule add from 10.0.1.$((p + 2)) table $((101 + p))
    ip route add $CARD_IP/32 dev g$p table $((101 + p))
    ip neigh replace $CARD_IP lladdr $CARD_MAC dev g$p nud permanent
    rdma link add rxe$p type rxe netdev g$p
done
rdma link show | tee -a "$OUT/steps.log"
ip rule show >> "$OUT/steps.log"

log "Starting the emulator"
ip netns exec ms "$PY" -u "$HERE/emulator.py" --mac $CARD_MAC --ip $CARD_IP --link raw:ms0 --link raw:ms1 \
    --state "$OUT/ms1" --port 7471 --listen 192.168.200.2 --region-bytes $((1 << 20)) \
    --hbm-bytes $((256 << 10)) > "$OUT/emulator.out" 2> "$OUT/emulator.err" &
EMU=$!
for _ in $(seq 1 600); do
    grep -q '"ready"' "$OUT/emulator.out" 2>/dev/null && break
    kill -0 $EMU 2>/dev/null || break
    sleep 1
done
grep -q '"ready"' "$OUT/emulator.out" || { log "Emulator did not start"; tail -30 "$OUT/emulator.err"; exit 1; }
log "Emulator ready: $(cat "$OUT/emulator.out")"

node() { # gpu, dev, ops
    log "gpu$1 ($2): $3"
    "$PY" -u "$HERE/rxe_node.py" --dev $2 --server 192.168.200.2:7471 --ops "$3" \
        2>&1 | tee -a "$OUT/gpu$1.log"
    return ${PIPESTATUS[0]}
}
rc=0
node 1 rxe0 "put:a:256,get:a:256,put:b:1024,put:c:4096,get:c:4096,put:d:12" || rc=1
node 2 rxe1 "get:a:256,get:b:1024,get:c:4096,get:d:12,put:e:3072,get:e:3072" || rc=1
node 1 rxe0 "get:e:3072" || rc=1
rdma res show qp >> "$OUT/steps.log" 2>&1
dmesg | tail -40 > "$OUT/dmesg.txt"

"$PY" - "$OUT" <<'EOF' || true
import sys, json, socket, struct
s = socket.create_connection(("192.168.200.2", 7471), timeout=60)
m = json.dumps({"op": "card", "tenant": "default"}).encode()
s.sendall(struct.pack(">I", len(m)) + m)
d = b""
while len(d) < 4 or len(d) < 4 + struct.unpack(">I", d[:4])[0]:
    d += s.recv(65536)
card = json.loads(d[4:])
open(sys.argv[1] + "/card.json", "w").write(json.dumps(card, indent=1))
print(json.dumps(card))
EOF
log "Result: $([ $rc = 0 ] && echo PASS || echo FAIL)"
exit $rc
