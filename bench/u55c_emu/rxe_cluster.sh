#!/usr/bin/env bash
#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0
#
# The smallest U55C cluster on one host (root), cabled as on cloud instances, with the RoCE stack
# of Linux on the GPU servers: the scenario of cluster_run.py (put, cross reads, flush, crash of
# memory server 1, failover, restart from NVMe, recovery).
#
# Memory servers: network namespaces ms1 and ms2, each an emulator whose two card ports take the
# address of their interfaces (eni: links; the kernel answers ARP and drops UDP 4791). GPU servers:
# their ports are interfaces of the root namespace with an rxe device each (rxe stays in the root
# namespace, where its UDP socket is). A subnet per cable:
#
#   cable 1  gpu1 port 0  g1a 10.0.1.2 (rxe_g1a)  --  ms1 card port 0  p0 10.0.1.11   primary of gpu1
#   cable 2  gpu1 port 1  g1b 10.0.2.2 (rxe_g1b)  --  ms2 card port 1  p1 10.0.2.12   backup of gpu1
#   cable 3  gpu2 port 0  g2a 10.0.3.2 (rxe_g2a)  --  ms2 card port 0  p0 10.0.3.11   primary of gpu2
#   cable 4  gpu2 port 1  g2b 10.0.4.2 (rxe_g2b)  --  ms1 card port 1  p1 10.0.4.12   backup of gpu2
#
#   management: ms1 192.168.201.2, ms2 192.168.202.2 (TCP 7471), from the root namespace.
#
# Usage: sudo PYTHON=/path/to/python3 bench/u55c_emu/rxe_cluster.sh [OUTDIR]

set -u
HERE=$(cd "$(dirname "$0")" && pwd)
PY=${PYTHON:-python3}
OUT=${1:-/tmp/rxe_cluster}
mkdir -p "$OUT"
log() { echo "[$(date +%T)] $*" | tee -a "$OUT/setup.log"; }

GPU_IFS="g1a g1b g2a g2b"
cleanup() {
    for ms in ms1 ms2; do
        pkill -f "emulator.py.*--state $OUT/$ms" 2>/dev/null
        ip netns del $ms 2>/dev/null
    done
    for g in $GPU_IFS; do rdma link del rxe_$g 2>/dev/null; ip link del $g 2>/dev/null; done
    ip link del m1 2>/dev/null; ip link del m2 2>/dev/null
}
trap cleanup EXIT
cleanup

modprobe rdma_rxe || { log "rdma_rxe: kernel module not available"; exit 2; }
log "kernel $(uname -r)"

offloads_off() { # Checksums computed in software: frames cross the veth as sent.
    ethtool -K "$1" tx off rx off tso off gso off gro off >/dev/null 2>&1
}
for n in 1 2; do
    ms=ms$n
    ip netns add $ms
    ip netns exec $ms ip link set lo up
    ip netns exec $ms iptables -A INPUT -p udp --dport 4791 -j DROP
    ip link add m$n type veth peer name mgmt netns $ms
    ip addr add 192.168.20$n.1/24 dev m$n; ip link set m$n up
    ip netns exec $ms ip addr add 192.168.20$n.2/24 dev mgmt
    ip netns exec $ms ip link set mgmt up
done
cable() { # cable, GPU interface, memory server, card port
    local c=$1 g=$2 ms=$3 p=$4
    ip link add $g type veth peer name p$p netns $ms
    ip netns exec $ms sysctl -qw net.ipv6.conf.p$p.disable_ipv6=1
    ip netns exec $ms ethtool -K p$p tx off rx off tso off gso off gro off >/dev/null 2>&1
    ip netns exec $ms ip link set p$p mtu 1500 up
    ip netns exec $ms ip addr add 10.0.$c.1$((p + 1))/24 dev p$p
    sysctl -qw net.ipv6.conf.$g.disable_ipv6=1
    offloads_off $g
    ip link set $g mtu 1500 up
    ip addr add 10.0.$c.2/24 dev $g
    rdma link add rxe_$g type rxe netdev $g
}
cable 1 g1a ms1 0
cable 2 g1b ms2 1
cable 3 g2a ms2 0
cable 4 g2b ms1 1
rdma link show | tee -a "$OUT/setup.log"

json() { "$PY" -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$1"; }
q() { "$PY" -c 'import shlex,sys; print(shlex.quote(sys.argv[1]))' "$1"; }
# The commands have the forms of the cloud run (rocepool-fs's tools/aws_u55c.py, over SSH), each
# through a second shell ("remote") whose output pipes behave as an SSH session's: a start that
# leaves anything holding them never returns.
REMOTE="bash -c"
ms_entry() { # memory server, card MAC
    local ms=$1 mac=$2 n=${1#ms}
    local start="cd $HERE; nohup ip netns exec $ms setsid $PY -u emulator.py --mac $mac --ip 10.255.0.$n \
--link eni:p0 --link eni:p1 --state $OUT/$ms --port 7471 --listen 192.168.20$n.2 \
--region-bytes $((1 << 20)) --hbm-bytes $((256 << 10)) > $OUT/$ms.out 2>> $OUT/$ms.err < /dev/null & echo \$! > $OUT/$ms.pid"
    printf '"%s": {"start": %s, "ready": %s, "alive": %s}' $ms "$(json "$REMOTE $(q "$start")")" \
        "$(json "$REMOTE $(q "grep ready $OUT/$ms.out 2>/dev/null")")" \
        "$(json "$REMOTE $(q "pgrep -f '[e]mulator.py.*--state $OUT/$ms' > /dev/null")")"
}
cat > "$OUT/config.json" <<EOF
{"memory_servers": {$(ms_entry ms1 02:00:00:e7:10:01), $(ms_entry ms2 02:00:00:e7:10:02)},
 "gpus": {
  "gpu1": {"run": "$REMOTE", "remote": true, "python": "$PY", "node": "$HERE/rxe_node.py",
           "paths": ["rxe_g1a@192.168.201.2:7471#0", "rxe_g1b@192.168.202.2:7471#1"]},
  "gpu2": {"run": "$REMOTE", "remote": true, "python": "$PY", "node": "$HERE/rxe_node.py",
           "paths": ["rxe_g2a@192.168.202.2:7471#0", "rxe_g2b@192.168.201.2:7471#1"]}}}
EOF
"$PY" -c "import json; json.load(open('$OUT/config.json'))" || { log "Bad configuration"; exit 1; }

"$PY" -u "$HERE/cluster_run.py" --config "$OUT/config.json" --out "$OUT"
rc=$?
dmesg | tail -60 > "$OUT/dmesg.txt"
log "Result: $([ $rc = 0 ] && echo PASS || echo FAIL)"
exit $rc
