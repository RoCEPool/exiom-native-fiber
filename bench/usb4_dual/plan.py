#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""RoCE over a consumer USB4 link: the dual-host test plan of the eXiom USB4 Linux test package
(RC4), run from one machine over SSH on two Linux hosts A and B.

The same plan runs on two kinds of link (hosts.json, "mode"):

- "usb4": two Linux machines cabled USB4 / Thunderbolt networking (thunderbolt0 and a kernel RXE
  device on it). The target of the plan: RoCE on a consumer USB4 link. T04 is the package's own
  three-cycle cable test (usb4_replug_burst.py), the cable pulled by the person at the client host;
  everything else runs unattended.
- "dual": two Linux hosts on Ethernet (an AWS ENI each, RXE on it): the same RoCE stack, the same
  package, without the USB4 controller. T04 cycles the test interface with ip link (burst_dual.py)
  and is recorded as the Ethernet/RXE equivalent of a cable cycle.

"A->B": A runs the client, B the fixture server. The evidence goes to --out: each host's reports
and logs (A/, B/), steps.jsonl, snapshots.jsonl (RDMA resources, the server's FDs and status),
survey*.json, hosts.json and summary.json (judge.py: T01..T05).

    prep   package SHA256 both ends, install.sh --deps (dependencies and the software check), the
           package's preflight (interface, RXE ACTIVE, RoCE v2 GID, route), survey
    T01    --qps 1, A->B then B->A (MTU as found); resources of both ends before and after
    T02    jumbo MTU if hosts.json asks and the path carries it; the package's default matrix
           (4 KiB..16 MiB x QP 1..16) each way; then 16 QP x 16 MiB five times as the package does
           it and three times for 60 s (hot_repeat.py: the phase of any failure)
    T03    from the T01 runs: foreign QP rejected, abrupt client exit, leases zero, QP/CQ/MR/PD and
           the server's FDs back to their baseline, a new client reads
    T04    each way, the server's PID and instance ID kept
    T05    (unless --soak-hours 0) A->B, the highest QP level T02 found stable, --soak-hours (as systemd units: it outlives
           this program; `soak-status`, `soak-finish` later), trend samples both ends

    python3 -m bench.usb4_dual.plan run --hosts hosts.json --out DIR [--soak-hours 24]
    python3 -m bench.usb4_dual.plan soak-status|soak-finish|collect --hosts hosts.json --out DIR

hosts.json:

    {"mode": "usb4", "port": 19980, "jumbo_mtu": null,
     "hosts": {"A": {"ssh": ["ssh", "user@a"], "net": "thunderbolt0", "dev": "rxeusb4",
                     "ip": "10.77.40.1", "package": "~/pkg/.../extensions/exiom_usb4", "zip": "~/RC4.zip"},
               "B": {...}}}
"""

import argparse
import ast
import datetime
import json
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    from . import judge as J
except ImportError:          # Run as a script.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import judge as J

HERE = Path(__file__).resolve().parent
HARNESS = ("hot_repeat.py", "burst_dual.py", "sampler.py")
HOSTS = ("A", "B")
CACHE_MIB, PREFETCH, BUFFERS = 256, 8, 2


def log(msg):
    print(f"[plan {time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


class Plan:
    def __init__(self, hosts_file, out, soak_hours=24.0, runner=None):
        self.cfg = json.loads(Path(hosts_file).read_text())
        self.mode = self.cfg["mode"]
        assert self.mode in ("usb4", "dual")
        self.port = int(self.cfg.get("port", 19980))
        self.h = self.cfg["hosts"]
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "hosts.json").write_text(json.dumps({k: v for k, v in self.cfg.items()}, indent=1))
        self.soak_hours = soak_hours
        self.runner = runner or subprocess.run
        self.lock = threading.Lock()
        self.state_file = self.out / "plan_state.json"
        self.st = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        self.home = {}

    # Transport.

    def sh(self, host, cmd, timeout=900, check=False, stdin=None, interactive=False):
        argv = list(self.h[host]["ssh"]) + ([cmd] if not interactive else ["-t", cmd])
        if interactive:
            return self.runner(argv, timeout=timeout)
        r = self.runner(argv, capture_output=True, text=True, timeout=timeout,
                        stdin=stdin if stdin is not None else subprocess.DEVNULL)
        if check and r.returncode != 0:
            raise RuntimeError(f"{host}: exit {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r

    def put(self, host, src, dest):
        with open(src, "rb") as f:
            r = self.runner(list(self.h[host]["ssh"]) + [f"cat > {dest}"], stdin=f, capture_output=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"{host}: copy {src}: {r.stderr}")

    def save(self):
        self.state_file.write_text(json.dumps(self.st, indent=1))

    def step(self, step, phase, **fields):
        row = dict(step=step, phase=phase, unix_time=time.time(),
                   utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **fields)
        with self.lock:
            with open(self.out / "steps.jsonl", "a") as f:
                f.write(json.dumps(row, sort_keys=True) + "\n")
        log(f"{step} {phase}" + (f" (exit {fields['exit']})" if "exit" in fields else ""))

    def peer(self, host):
        return "B" if host == "A" else "A"

    def pkg(self, host):
        return self.h[host]["package"]

    def hdir(self, host):
        """The host's home (absolute: commands run under sudo, whose HOME is root's)."""
        if host not in self.home:
            self.home[host] = self.sh(host, "echo $HOME", check=True).stdout.strip()
        return self.home[host]

    def opts(self, c, mode=True):
        s = self.peer(c)
        o = (f"--local {self.h[c]['ip']} --peer {self.h[s]['ip']} --net {self.h[c]['net']} --dev {self.h[c]['dev']} "
             f"--port {self.port}")
        return (f"--mode {self.mode} " + o) if mode else o

    def client(self, c, cmd, timeout):
        """A command in the package directory of the client host, as root, memlock unlimited."""
        r = self.sh(c, f"cd {self.pkg(c)} && sudo bash -c {shlex.quote('ulimit -l unlimited; ' + cmd)}", timeout=timeout)
        return r.returncode

    def guard(self, name, fn, *args):
        """A test that raises is recorded, its fixture server stopped, and the next test runs."""
        try:
            return fn(*args)
        except Exception as e:
            self.step(name, "error", error=f"{type(e).__name__}: {str(e)[:300]}")
            for host in HOSTS:
                self.sh(host, "for u in $(systemctl list-units --plain --no-legend 'xusb4-serve-*' | awk '{print $1}'); "
                        "do [ \"$u\" = xusb4-serve-soak.service ] || sudo systemctl stop $u; done; true")
            return None

    # Prep.

    def prep(self, host):
        h = self.hdir(host)
        self.sh(host, f"mkdir -p {h}/usb4_dual {h}/reports {h}/xusb4logs", check=True)
        for f in HARNESS:
            self.put(host, HERE / f, f"{h}/usb4_dual/{f}")
        z = self.h[host].get("zip")
        sha = self.sh(host, f"sha256sum {z}").stdout.split()[0] if z else None
        self.h[host]["package_sha256"] = sha
        # The manual's first step: dependencies, then unit tests, simulation matrix, native build.
        r = self.sh(host, f"cd {self.pkg(host)} && sudo ./install.sh --deps --output {h}/reports/prep-software "
                    f"> {h}/xusb4logs/prep-software.out 2>&1; echo $?", timeout=3600)
        self.step(f"prep-software-{host}", "end", exit=int((r.stdout.strip() or "1").split()[-1]), package_sha256=sha)

    def preflight(self, host):
        p = self.peer(host)
        x = self.h[host]
        cmd = (f"cd {self.pkg(host)} && sudo python3 -c 'from usb4_pool import check; "
               f"check(\"{x['net']}\", \"{x['dev']}\", \"{x['ip']}\", \"{self.h[p]['ip']}\", \"{self.mode}\"); "
               f"print(\"preflight-ok\")'")
        r = self.sh(host, cmd)
        self.step(f"preflight-{host}", "end", exit=r.returncode, detail=(r.stdout + r.stderr).strip()[-300:])
        return r.returncode == 0

    def survey(self, name="survey"):
        out = {}
        for host in HOSTS:
            x = self.h[host]
            r = self.sh(host, "grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release; uname -r; nproc; free -m | head -2; "
                        f"ip -br addr; ip -d link show {x['net']} | head -3; ethtool -i {x['net']} | head -3; "
                        f"rdma link show; ibv_devinfo -v -d {x['dev']} | grep -E 'state|active_mtu|max_mtu|GID' | head -12; "
                        "ulimit -l; ls /sys/bus/thunderbolt/devices 2>/dev/null | head; "
                        "cat /sys/bus/thunderbolt/devices/*/device_name 2>/dev/null | head -4")
            out[host] = dict(config={k: v for k, v in x.items() if k != "ssh"}, text=r.stdout)
        r = self.sh("A", f"ping -c 20 -i 0.2 -q -I {self.h['A']['net']} {self.h['B']['ip']} | tail -1")
        out["rtt_A_to_B"] = r.stdout.strip()
        out["mode"] = self.mode
        (self.out / f"{name}.json").write_text(json.dumps(out, indent=1))

    def set_mtu(self, mtu):
        for host in HOSTS:
            self.sh(host, f"sudo ip link set {self.h[host]['net']} mtu {mtu}")
        time.sleep(3)
        ok = True
        for host in HOSTS:
            r = self.sh(host, f"ping -c 3 -M do -s {mtu - 28} -I {self.h[host]['net']} {self.h[self.peer(host)]['ip']}")
            ok &= r.returncode == 0
        rxe = {h: self.sh(h, f"ibv_devinfo -d {self.h[h]['dev']} | grep active_mtu").stdout.strip() for h in HOSTS}
        self.step("mtu", "end", mtu=mtu, path_ok=ok, rxe=rxe)
        if not ok:
            for host in HOSTS:
                self.sh(host, f"sudo ip link set {self.h[host]['net']} mtu 1500")
            self.step("mtu", "end", mtu=1500, note=f"{mtu} not carried end to end: back to 1500")
        return ok

    # The fixture server, a systemd unit (it outlives any SSH session).

    def serve(self, host, tag):
        unit = f"xusb4-serve-{tag}"
        x = self.h[host]
        cmd = (f"X=$(cd {self.pkg(host)} && pwd); F=$(sudo mktemp -d /var/tmp/xusb4-fixture.XXXXXX); "
               f"sudo systemd-run --unit {unit} --property=LimitMEMLOCK=infinity --working-directory=$X "
               f"/usr/bin/python3 -u native_endpoint.py serve --mode {self.mode} --net {x['net']} --dev {x['dev']} "
               f"--local {x['ip']} --peer {self.h[self.peer(host)]['ip']} --port {self.port} --root $F --fixture-writes "
               f"--cache-mib {CACHE_MIB} --prefetch-depth {PREFETCH} >/dev/null 2>&1; "
               f"for i in $(seq 100); do sudo journalctl -u {unit} -o cat | grep -qx ready && break; sleep 0.2; done; "
               f"sudo journalctl -u {unit} -o cat | grep -qx ready && systemctl show -p MainPID --value {unit}")
        r = self.sh(host, cmd)
        pid = r.stdout.strip().split()[-1] if r.stdout.strip() else ""
        if not pid.isdigit():
            self.unserve(host, unit, tag)
            raise RuntimeError(f"{host}: fixture server {tag} did not become ready")
        return unit, int(pid)

    def unserve(self, host, unit, tag):
        h = self.hdir(host)
        self.sh(host, f"sudo systemctl stop {unit}; sudo journalctl -u {unit} -o cat > {h}/xusb4logs/server-{tag}.log; "
                f"sudo systemctl reset-failed {unit} 2>/dev/null; true")

    def server_pid(self, host, unit):
        r = self.sh(host, f"systemctl show -p MainPID --value {unit}")
        return int(r.stdout.strip() or 0)

    def snapshot(self, tag, server_host=None, unit=None):
        for host in HOSTS:
            row = dict(label=tag, host=host, unix_time=time.time())
            r = self.sh(host, "rdma -j resource show")
            try:
                row["rdma"] = json.loads(r.stdout)
            except ValueError:
                row["rdma"] = r.stdout.strip()[:300]
            if host == server_host and unit:
                pid = self.server_pid(host, unit)
                r = self.sh(host, f"sudo ls /proc/{pid}/fd | wc -l; grep -E 'Threads|VmRSS' /proc/{pid}/status")
                lines = r.stdout.split("\n")
                row["server"] = dict(pid=pid, fds=int(lines[0]) if lines and lines[0].strip().isdigit() else None,
                                     status=" ".join(lines[1:]).split())
            elif server_host == self.peer(host):
                r = self.sh(host, f"cd {self.pkg(host)} && sudo python3 native_endpoint.py status {self.opts(host)}",
                            timeout=120)
                try:
                    row["server_status"] = ast.literal_eval(r.stdout.strip().splitlines()[-1])
                except Exception:
                    row["server_status"] = (r.stdout + r.stderr).strip()[-300:]
            with self.lock:
                with open(self.out / "snapshots.jsonl", "a") as f:
                    f.write(json.dumps(row, sort_keys=True, default=str) + "\n")

    # T01..T04.

    def t01(self, c, s):
        lab = J.label(c, s)
        unit, pid = self.serve(s, f"T01-{lab}")
        self.snapshot(f"T01-{lab}-before", s, unit)
        self.step(f"T01-{lab}", "start", server_pid=pid)
        code = self.client(c, f"./install.sh {self.opts(c)} --buffers {BUFFERS} --qps 1 "
                              f"--output {self.hdir(c)}/reports/T01-{lab} > /dev/null 2>&1", timeout=3600)
        self.snapshot(f"T01-{lab}-after", s, unit)
        self.step(f"T01-{lab}", "end", exit=code, server_pid_after=self.server_pid(s, unit))
        self.unserve(s, unit, f"T01-{lab}")

    def t02(self, c, s):
        lab = J.label(c, s)
        unit, pid = self.serve(s, f"T02-{lab}")
        self.snapshot(f"T02-{lab}-before", s, unit)
        self.step(f"T02-{lab}", "start", server_pid=pid)
        out = f"{self.hdir(c)}/reports/T02-{lab}"
        code = self.client(c, f"./install.sh {self.opts(c)} --buffers {BUFFERS} --output {out} > /dev/null 2>&1",
                           timeout=4 * 3600)
        self.step(f"T02-{lab}", "matrix", exit=code)
        hot = f"env PYTHONPATH=$PWD python3 -u {self.hdir(c)}/usb4_dual/hot_repeat.py {self.opts(c, mode=False)} --mode {self.mode}"
        code1 = self.client(c, f"mkdir -p {out}; {hot} --repeats 5 > {out}/hot_short.jsonl 2> {out}/hot_short.err",
                            timeout=3600)
        self.step(f"T02-{lab}", "hot-short", exit=code1)
        code2 = self.client(c, f"{hot} --repeats 3 --sustain-seconds 60 > {out}/hot_sustain.jsonl 2> {out}/hot_sustain.err",
                            timeout=3600)
        self.step(f"T02-{lab}", "hot-sustain", exit=code2)
        # The whole matrix once more through the package's reads, on even when the package's own
        # acceptance run stops at its first failure before the matrix (run gh-47842026655).
        code3 = self.client(c, f"{hot} --matrix > {out}/matrix.jsonl 2> {out}/matrix.err", timeout=4 * 3600)
        self.step(f"T02-{lab}", "matrix-harness", exit=code3)
        self.snapshot(f"T02-{lab}-after", s, unit)
        self.step(f"T02-{lab}", "end", server_pid_after=self.server_pid(s, unit))
        self.unserve(s, unit, f"T02-{lab}")

    def t04(self, c, s):
        lab = J.label(c, s)
        unit, pid = self.serve(s, f"T04-{lab}")
        self.snapshot(f"T04-{lab}-before", s, unit)
        jsonl = f"{self.hdir(c)}/reports/T04-{lab}.jsonl"
        self.link_state(f"T04-{lab}-before")
        if self.mode == "dual":
            method = "ip link down/up of the client's test interface (Ethernet/RXE equivalent of a cable cycle)"
            self.step(f"T04-{lab}", "start", server_pid=pid, method=method)
            code = self.client(c, f"env PYTHONPATH=$PWD timeout 5m python3 -u {self.hdir(c)}/usb4_dual/burst_dual.py "
                                  f"{self.opts(c, mode=False)} --output {jsonl} > {jsonl[:-6]}.out 2>&1", timeout=900)
            self.sh(c, f"sudo ip link set {self.h[c]['net']} up")
        else:
            # The package's own test, the cable pulled at the client host by the person running this.
            method = "usb4_replug_burst.py, the USB4 cable pulled and plugged back by the operator"
            self.step(f"T04-{lab}", "start", server_pid=pid, method=method)
            log(f"T04 {lab}: at host {c}, press Enter when asked, then pull and plug the USB4 cable three times "
                "within 60 s (after each pull wait for LINK_DOWN, after each plug for CYCLE_READ_OK)")
            r = self.sh(c, f"cd {self.pkg(c)} && sudo bash -c 'ulimit -l unlimited; timeout --foreground 5m "
                           f"python3 usb4_replug_burst.py {self.opts(c, mode=False)} --output {jsonl}'",
                        timeout=900, interactive=True)
            code = r.returncode
        after = self.server_pid(s, unit)
        self.link_state(f"T04-{lab}-after")
        self.snapshot(f"T04-{lab}-after", s, unit)
        self.step(f"T04-{lab}", "end", exit=code, server_pid_before=pid, server_pid_after=after, method=method)
        self.unserve(s, unit, f"T04-{lab}")

    def link_state(self, tag):
        """Both ends' link as RDMA sees it: RXE port and GIDs, addresses, routes, neighbours, a ping,
        the kernel's last lines (run gh-47842026655: after the client's link cycled, no new RDMA
        connection was established in either direction)."""
        for host in HOSTS:
            x, p = self.h[host], self.h[self.peer(host)]
            r = self.sh(host, f"date -u +%FT%TZ; rdma link show; ibv_devinfo -v -d {x['dev']} | grep -E 'state|GID'; "
                        f"cat /sys/class/infiniband/{x['dev']}/node_desc; ip -br addr show {x['net']}; "
                        f"ip route show dev {x['net']}; ip neigh show dev {x['net']}; "
                        f"ping -c 3 -W 1 -I {x['net']} {p['ip']} | tail -2; sudo dmesg | tail -25", timeout=120)
            d = self.out / "link_state"
            d.mkdir(exist_ok=True)
            (d / f"{tag}-{host}.txt").write_text(r.stdout + r.stderr)

    # T05.

    def start_soak(self):
        self.collect()
        q = J.judge(self.out)["T02"]["highest_stable_qps"]
        if not q:
            self.step("T05", "skipped", note="no QP level was stable in T02 (both directions)")
            return False
        c, s = "A", "B"
        lab = J.label(c, s)
        unit, pid = self.serve(s, "soak")
        self.st["soak"] = dict(server_unit=unit, server_pid=pid, direction=lab, qps=q, hours=self.soak_hours)
        self.save()
        hc = self.hdir(c)
        inner = (f"/bin/bash $X/install.sh {self.opts(c)} --buffers {BUFFERS} --qps {q} --soak-hours {self.soak_hours} "
                 f"--output {hc}/reports/T05-{lab}; echo $? > {hc}/xusb4logs/soak.exit")
        self.sh(c, f"X=$(cd {self.pkg(c)} && pwd); rm -f {hc}/xusb4logs/soak.exit; sudo systemd-run --unit xusb4-soak "
                   f"--property=LimitMEMLOCK=infinity --working-directory=$X --setenv=X=$X /bin/bash -c "
                   f"{shlex.quote(inner)} >/dev/null 2>&1", check=True)
        self.step("T05", "start", direction=lab, qps=q, hours=self.soak_hours, server_pid=pid)
        hours = self.soak_hours + 2
        for host, target, name, extra, delay in (
                (c, "xusb4-soak", "sampler-client.jsonl", f"--probe {self.opts(c, mode=False)}", "--on-active=600 "),
                (s, unit, "sampler-server.jsonl", "", "")):
            h = self.hdir(host)
            self.sh(host, f"X=$(cd {self.pkg(host)} && pwd); sudo systemd-run --unit xusb4-sampler {delay}"
                          f"--working-directory=$X /usr/bin/python3 -u {h}/usb4_dual/sampler.py --unit {target} "
                          f"--every 300 --hours {hours} --output {h}/xusb4logs/{name} {extra} >/dev/null 2>&1")
        return True

    def soak_status(self):
        """running / done / none."""
        if "soak" not in self.st:
            return "none"
        if self.st["soak"].get("finished"):
            return "finished"
        r = self.sh("A", f"cat {self.hdir('A')}/xusb4logs/soak.exit 2>/dev/null || systemctl is-active xusb4-soak")
        return "running" if r.stdout.strip() in ("active", "activating") else "done"

    def soak_finish(self):
        soak = self.st["soak"]
        s = soak["direction"][-1]
        pid_after = self.server_pid(s, soak["server_unit"])
        ha = self.hdir("A")
        code = self.sh("A", f"cat {ha}/xusb4logs/soak.exit 2>/dev/null").stdout.strip()
        self.sh("A", f"sudo journalctl -u xusb4-soak -o cat > {ha}/xusb4logs/soak-client.log; "
                     "sudo systemctl stop xusb4-sampler; sudo systemctl reset-failed xusb4-soak xusb4-sampler 2>/dev/null; true")
        self.sh(s, "sudo systemctl stop xusb4-sampler; true")
        self.snapshot("T05-after", s, soak["server_unit"])
        self.unserve(s, soak["server_unit"], "soak")
        self.step("T05", "end", exit=int(code) if code.lstrip("-").isdigit() else None,
                  server_pid_before=soak["server_pid"], server_pid_after=pid_after)
        self.st["soak"]["finished"] = True
        self.save()

    # Evidence.

    def collect(self):
        for host in HOSTS:
            d = self.out / host
            d.mkdir(exist_ok=True)
            h = self.hdir(host)
            r = self.runner(list(self.h[host]["ssh"]) + [f"sudo tar czf - -C {h} reports xusb4logs 2>/dev/null"],
                            capture_output=True, timeout=600)
            if r.returncode == 0 and r.stdout:
                with tempfile.NamedTemporaryFile(suffix=".tgz") as t:
                    t.write(r.stdout)
                    t.flush()
                    subprocess.run(["tar", "xzf", t.name, "-C", str(d)], check=False)
        (self.out / "summary.json").write_text(json.dumps(J.judge(self.out), indent=1, default=str))

    def run(self, progress=None):
        """prep, T01..T04 and the start of T05; `progress` is called after each test."""
        progress = progress or (lambda: None)
        self.step("prep", "start", mode=self.mode)
        threads = [threading.Thread(target=self.guard, args=(f"prep-{h}", self.prep, h)) for h in HOSTS]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = all([self.preflight(h) for h in HOSTS])      # Both checked, whatever the first says.
        self.survey("survey")
        self.step("prep", "end", preflight=ok)
        progress()
        if not ok:
            self.collect()
            return False
        for c, s in J.DIRS:
            self.guard(f"T01-{J.label(c, s)}", self.t01, c, s)
            progress()
        if self.cfg.get("jumbo_mtu"):
            self.guard("mtu", self.set_mtu, int(self.cfg["jumbo_mtu"]))
            self.guard("survey-mtu", self.survey, "survey-mtu")
        for c, s in J.DIRS:
            self.guard(f"T02-{J.label(c, s)}", self.t02, c, s)
            progress()
        for c, s in J.DIRS:
            self.guard(f"T04-{J.label(c, s)}", self.t04, c, s)
            progress()
        if self.soak_hours > 0:
            self.guard("T05", self.start_soak)
        else:
            self.step("T05", "skipped", note="not asked (--soak-hours 0)")
        self.collect()
        progress()
        return True


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("run", "soak-status", "soak-finish", "collect"))
    p.add_argument("--hosts", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--soak-hours", type=float, default=24.0)
    a = p.parse_args(argv)
    if not 0 <= a.soak_hours <= 24:
        p.error("--soak-hours: 0 (no soak) .. 24")
    plan = Plan(a.hosts, a.out, a.soak_hours)
    if a.what == "run":
        return 0 if plan.run() else 1
    if a.what == "soak-status":
        print(plan.soak_status())
        return 0
    if a.what == "soak-finish":
        if plan.soak_status() == "done":
            plan.soak_finish()
        plan.collect()
        return 0
    plan.collect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
