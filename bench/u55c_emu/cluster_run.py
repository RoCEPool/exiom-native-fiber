#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
The scenario of the smallest U55C cluster, with the RoCE stack of Linux on the GPU servers: two
memory servers (emulated cards), two GPU servers with two ports each (rxe), primary and backup
crossed. The same steps on one host (rxe_cluster.sh: namespaces and veth) and on cloud instances
(commands over SSH): only the configuration differs.

Configuration (JSON):

    {"memory_servers": {"ms1": {"start": "<shell: start the emulator in the background>",
                                "ready": "<shell: print the emulator's ready line, if any>",
                                "alive": "<shell: exit 0 while the emulator runs>"}, ...},
     "gpus": {"gpu1": {"run": "<shell prefix running a command on that GPU server>",
                       "remote": <true when that prefix is SSH: the command is quoted once more>,
                       "node": "<path of rxe_node.py there>",
                       "paths": ["rxe0@10.0.1.11:7471#0", "rxe1@10.0.2.12:7471#1"]}, ...}}

Steps (each a call of rxe_node.py on one GPU server, or an action on a memory server):

1. put:       each GPU server puts values (one and several packets, one shorter than a line)
              on both memory servers (held by 0 and 1).
2. cross:     each reads the other's values through its own primary (path 0).
3. flush:     the memory servers write their dirty pages to NVMe; counters.
4. crash:     memory server 1 exits at once (as on a power loss).
5. failover:  GPU 1 reads its values from its backup (path 1); GPU 2 puts a value held by its
              primary alone (its backup is down).
6. restart:   memory server 1 again on its state: it must report "recovered".
7. recovery:  through memory server 1 alone: the values flushed before the crash (from NVMe);
              the value put while it was down is not there; GPU 2 still reads it from path 0.

Output: ``OUT/steps.jsonl`` (a line per operation, with its step, phase times of each path and
rxe's counters), ``OUT/summary.json`` (each step: pass or fail, seconds). Exit 0 when every step
passes.
"""

import os
import sys
import json
import time
import shlex
import argparse
import subprocess

def scenario():
    return [
        ("put", "gpu1", "put:a:256=01,put:b:1024=01,put:c:4096=01,put:d:12=01"),
        ("put", "gpu2", "put:e:3072=01,put:f:512=01"),
        ("cross", "gpu1", "get:e:3072=0,get:f:512=0"),
        ("cross", "gpu2", "get:a:256=0,get:b:1024=0,get:c:4096=0,get:d:12=0"),
        # The same values over 4 queue pairs to each memory server: c and e in 4 READs, a in 2,
        # d (12 bytes) in one.
        ("stripe", "gpu1", "get:c:4096=0,get:e:3072=0,get:a:256=0,get:d:12=0,get@1:c:4096=1", ["--lanes", "4"]),
        ("flush", "gpu1", "flush,card@0,card@1"),
        ("crash", "gpu1", "crash@0"),
        ("crash", "wait_down", "ms1"),
        ("failover", "gpu1", "get:a:256=1,get:b:1024=1,get:c:4096=1,get:d:12=1"),
        ("failover", "gpu2", "put:g:1024=0,get:g:1024=0"),
        ("restart", "start", "ms1"),
        ("recovery", "gpu1", "get@0:a:256=0,get@0:b:1024=0,get@0:c:4096=0,get@0:d:12=0,"
                             "get@0:e:3072=0,get@0:f:512=0,card@0"),
        ("recovery", "gpu2", "get@1:g:1024=miss,get:g:1024=0,get@1:e:3072=1"),
    ]

class Runner:
    def __init__(self, config, out, timeout):
        self.c = config
        self.out = out
        self.timeout = timeout
        os.makedirs(out, exist_ok=True)
        self.steps = open(os.path.join(out, "steps.jsonl"), "a")

    def log(self, **record):
        record["time"] = time.strftime("%H:%M:%S")
        line = json.dumps(record)
        print(line, flush=True)
        self.steps.write(line + "\n")
        self.steps.flush()

    def sh(self, command, timeout=None):
        """Runs a shell command; on its timeout the whole process group goes (an SSH session or a
        process left holding the output would otherwise keep this waiting)."""
        p = subprocess.Popen(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
        try:
            out, err = p.communicate(timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            out, err = p.communicate()
            return subprocess.CompletedProcess(command, 124, out, (err or "") + "\n[timed out]")
        return subprocess.CompletedProcess(command, p.returncode, out, err)

    def start(self, name, recovered=None):
        ms = self.c["memory_servers"][name]
        r = self.sh(ms["start"], timeout=120) # Must return at once, the emulator left running.
        if r.returncode != 0:
            return dict(error=f"start: exit {r.returncode}: {(r.stderr or r.stdout).strip()[-400:]}"), False
        end = time.monotonic() + 900
        while time.monotonic() < end:
            r = self.sh(ms["ready"], timeout=60).stdout.strip()
            if r:
                ready = json.loads(r.splitlines()[-1])
                ok = recovered is None or ready.get("recovered") == recovered
                return ready, ok
            if self.sh(ms["alive"], timeout=60).returncode != 0:
                return dict(error="exited before ready"), False
            time.sleep(2)
        return dict(error="not ready in 900 s"), False

    def wait_down(self, name):
        ms = self.c["memory_servers"][name]
        end = time.monotonic() + 120
        while time.monotonic() < end:
            if self.sh(ms["alive"], timeout=60).returncode != 0:
                return True
            time.sleep(1)
        return False

    def gpu(self, step, name, ops, extra=()):
        g = self.c["gpus"][name]
        cmd = [g.get("python", "python3"), "-u", g["node"], "--stage", f"{step}/{name}", "--ops", ops, *extra]
        for path in g["paths"]:
            cmd += ["--path", path]
        line = " ".join(shlex.quote(x) for x in cmd)
        if g.get("remote"): # Through SSH: the remote shell parses the command once more.
            line = shlex.quote(line)
        r = self.sh(g["run"] + " " + line)
        parts = []
        for line in r.stdout.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                record = dict(text=line)
            record.setdefault("stage", f"{step}/{name}")
            self.log(**record)
            if isinstance(record.get("phases"), dict):
                parts += [p["parts"] for p in record["phases"].values() if isinstance(p, dict) and "parts" in p]
        if "--lanes" in extra and max(parts, default=0) < 2:
            self.log(stage=f"{step}/{name}", error="No get was cut over the lanes.", parts=parts)
            return False
        if r.stderr.strip():
            self.log(stage=f"{step}/{name}", stderr=r.stderr.strip()[-4000:])
        return r.returncode == 0

    def run(self):
        summary = []
        for name in self.c["memory_servers"]:
            t = time.monotonic()
            ready, ok = self.start(name, recovered=False)
            self.log(stage=f"start/{name}", ok=ok, **ready)
            summary.append(dict(step=f"start/{name}", ok=ok, seconds=round(time.monotonic() - t, 1)))
        for step, who, arg, *extra in scenario():
            t = time.monotonic()
            if who == "wait_down":
                ok = self.wait_down(arg)
                self.log(stage=f"{step}/{arg}", ok=ok, down=ok)
            elif who == "start":
                ready, ok = self.start(arg, recovered=True)
                self.log(stage=f"{step}/{arg}", ok=ok, **ready)
            else:
                ok = self.gpu(step, who, arg, *extra)
            summary.append(dict(step=f"{step}/{who if who in self.c['gpus'] else arg}", ok=ok,
                seconds=round(time.monotonic() - t, 1)))
        passed = all(s["ok"] for s in summary)
        json.dump(dict(passed=passed, steps=summary), open(os.path.join(self.out, "summary.json"), "w"), indent=1)
        for s in summary:
            print(f"{'PASS' if s['ok'] else 'FAIL'}  {s['step']:<20} {s['seconds']:>7} s", flush=True)
        return passed

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config",  required=True, help="Configuration (JSON file).")
    p.add_argument("--out",     required=True, help="Directory of the results.")
    p.add_argument("--timeout", type=float, default=600, help="Seconds for one command.")
    a = p.parse_args()
    ok = Runner(json.load(open(a.config)), a.out, a.timeout).run()
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
