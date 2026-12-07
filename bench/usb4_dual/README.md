# RoCE over consumer USB4: the dual-host test plan

`plan.py` runs the dual-host test plan of the eXiom USB4 Linux test package (RC4) on two Linux
hosts, A and B, over SSH from a third machine (or from A). The plan checks that RoCE runs over a
consumer USB4 link. The steps are:

- real RDMA WRITE and READ with content checks;
- a load matrix up to 16 QP x 16 MiB;
- recovery after an abrupt client exit and after link loss;
- a soak of up to 24 h.

The package itself is not part of this repository: each host needs its own copy.

| Link (`mode`) | Hosts | T04 (three link cycles in 60 s) |
|---|---|---|
| `usb4` | two machines cabled USB4 / Thunderbolt networking, kernel RXE on `thunderbolt0` | the package's `usb4_replug_burst.py`; the operator pulls and plugs the cable at the client host |
| `dual` | two hosts on Ethernet (e.g. AWS, one ENI each for the test), RXE on it | `burst_dual.py` cycles the test interface with `ip link` (the Ethernet/RXE equivalent) |

`usb4` is the target. `dual` runs the same RoCE stack and the same package without the USB4
controller; rocepool-fs uses it on AWS (`aws-test`, mode `exiom_usb4`).

## Running on two USB4 machines

On each host:

1. Unzip the package.
2. Bring up Thunderbolt networking, with a static IPv4 address on each end.
3. Create the RXE device. This is the package's `LINUX_TEST.md`, section 1:

   ```sh
   sudo modprobe rdma_rxe rdma_ucm
   sudo rdma link add rxeusb4 type rxe netdev thunderbolt0
   ```

Both hosts need password-less `sudo`. Then write `hosts.json` on the machine that runs the plan:

```json
{"mode": "usb4", "port": 19980, "jumbo_mtu": null,
 "hosts": {
  "A": {"ssh": ["ssh", "user@host-a"], "net": "thunderbolt0", "dev": "rxeusb4", "ip": "10.77.40.1",
        "package": "~/rc4/SEFS_V5_1_PoolOffload_MoE_20261130_r29/extensions/exiom_usb4",
        "zip": "~/eXiom_USB4_Linux_Test_RC4.zip"},
  "B": {"ssh": ["ssh", "user@host-b"], "net": "thunderbolt0", "dev": "rxeusb4", "ip": "10.77.40.2",
        "package": "~/rc4/SEFS_V5_1_PoolOffload_MoE_20261130_r29/extensions/exiom_usb4",
        "zip": "~/eXiom_USB4_Linux_Test_RC4.zip"}}}
```

The SSH sessions must not run over the USB4 link under test: during T04 the cable is pulled.

```sh
python3 -m bench.usb4_dual.plan run --hosts hosts.json --out evidence --soak-hours 24
# later (the soak runs as systemd units on the hosts):
python3 -m bench.usb4_dual.plan soak-status --hosts hosts.json --out evidence
python3 -m bench.usb4_dual.plan soak-finish --hosts hosts.json --out evidence
```

During T04, the plan asks at the client host for Enter, then for three cable cycles. After each
pull, wait for `LINK_DOWN`; after each plug, wait for `CYCLE_READ_OK`. The plan runs this once
A->B and once B->A.

## Evidence and verdicts

`evidence/` holds:

- each host's package reports and logs: `A/`, `B/`;
- `steps.jsonl`;
- `snapshots.jsonl`: RDMA resources, the server's FDs, PID and status before and after each test;
- `survey*.json`: OS, kernel, NIC, MTU, RXE, GIDs, Thunderbolt devices;
- `summary.json`: the verdicts of `judge.py`.

| Test | Verdict |
|---|---|
| T01 | per direction |
| T02 | the highest QP level stable both ways. 16 QP x 16 MiB is "RAN, STABILITY NOT PASSED" when any attempt failed, with the phase of each failure (connect, lease, transfer, release, checksum) |
| T03 | the abrupt exit, the foreign QP, leases, and resources back to their baseline |
| T04 | the package's verdict, and the server's PID kept |
| T05 | the soak's result, its actual hours and the trend of the samples |
