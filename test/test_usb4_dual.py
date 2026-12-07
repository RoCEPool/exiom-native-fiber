#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""bench/usb4_dual: RoCE over consumer USB4 (and its Ethernet/RXE equivalent): the dual-host test
plan without the hosts: T01..T05 verdicts from evidence, the failure phases of hot_repeat, the link
driver of burst_dual, and the plan's commands against a fake SSH for both kinds of link."""

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench" / "usb4_dual"))

import burst_dual  # noqa: E402
import hot_repeat  # noqa: E402
import judge as J  # noqa: E402
import plan as P  # noqa: E402

SIZES = [4096, 256 << 10, 1 << 20, 2 << 20, 4 << 20, 8 << 20, 16 << 20]


def write_jsonl(path, rows, extra_lines=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for line in extra_lines:
            f.write(line + "\n")
        for r in rows:
            f.write(json.dumps(r) + "\n")


def run(path, status="PASS", rows=(), extra=()):
    path.mkdir(parents=True, exist_ok=True)
    (path / "diagnostics.json").write_text(json.dumps({"mode": "dual", "results": [
        ["versions", "PASS", 1, "exit 0", "versions.log"], ["hardware", status, 9, "exit 0", "hardware.log"]]}))
    write_jsonl(path / "hardware.log", rows, extra)


def acceptance(qps, fail_at=None):
    rows = [dict(test="write_readback", status="PASS", size=z) for z in SIZES]
    rows += [dict(test="foreign_qp_rejected", status="PASS"), dict(test="abrupt_client_disconnect", status="PASS")]
    for z in SIZES:
        for q in qps:
            if fail_at == (q, z):
                return rows
            rows.append(dict(test="read", status="PASS", qps=q, size=z, operations=4, mib_s=100.0,
                             p50_ms=1, p95_ms=2, p99_ms=3))
    rows.append(dict(test="cache", status="PASS", before={"leases": 0}, after={"leases": 0}))
    return rows


class Judge(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d)

    def evidence(self, hot_fail=False, t02_fail=None, rdma_leak=False, t04_pass=True, soak=True):
        snaps = []
        for c, s in J.DIRS:
            lab = J.label(c, s)
            run(self.d / c / "reports" / f"T01-{lab}", rows=acceptance([1]))
            run(self.d / c / "reports" / f"T02-{lab}", status="FAIL" if t02_fail else "PASS",
                rows=acceptance([1, 2, 4, 8, 16], fail_at=t02_fail),
                extra=["Traceback (most recent call last):"] if t02_fail else ())
            hot = [dict(test="hot_attempt", attempt=i, status="PASS", sustain_seconds=0) for i in range(1, 6)]
            if hot_fail and lab == "AtoB":
                hot[1] = dict(test="hot_attempt", attempt=2, status="FAIL", phase="transfer", error="timeout",
                              sustain_seconds=0)
            write_jsonl(self.d / c / "reports" / f"T02-{lab}" / "hot_short.jsonl", hot)
            write_jsonl(self.d / c / "reports" / f"T02-{lab}" / "hot_sustain.jsonl",
                        [dict(test="hot_attempt", attempt=i, status="PASS", sustain_seconds=60) for i in range(1, 4)])
            for phase in ("before", "after"):
                for host in (c, s):
                    qp = 3 if (rdma_leak and phase == "after" and host == s) else 2
                    row = dict(label=f"T01-{lab}-{phase}", host=host,
                               rdma=[dict(ifname="rxet0", pd=1, cq=2, qp=qp, mr=1, cm_id=1)])
                    if host == s:
                        row["server"] = dict(pid=10, fds=20)
                    snaps.append(row)
            write_jsonl(self.d / c / "reports" / f"T04-{lab}.jsonl",
                        [dict(event="baseline", instance_id="abc"), dict(event="LINK_DOWN", cycle=1, elapsed=2),
                         dict(event="CYCLE_READ_OK", cycle=1, elapsed=9),
                         dict(event="PASS" if t04_pass else "FAIL", elapsed=40)])
        write_jsonl(self.d / "snapshots.jsonl", snaps)
        steps = [dict(step=f"T04-{J.label(c, s)}", phase="end", server_pid_before=10, server_pid_after=10)
                 for c, s in J.DIRS]
        if soak:
            steps.append(dict(step="T05", phase="start", direction="AtoB", qps=16, hours=24, unix_time=1000.0))
            steps.append(dict(step="T05", phase="end", exit=0, unix_time=1000.0 + 24 * 3600))
            run(self.d / "A" / "reports" / "T05-AtoB",
                rows=acceptance([16]) + [dict(test="soak", status="PASS", operations=99),
                                         dict(test="soak_writes", status="PASS", operations=96)])
            write_jsonl(self.d / "A" / "xusb4logs" / "sampler-client.jsonl",
                        [dict(process=dict(fds=30), probe_ms=[1, 2, 3]), dict(process=dict(fds=30), probe_ms=[1, 2, 4])])
        write_jsonl(self.d / "steps.jsonl", steps)

    def test_all_pass(self):
        self.evidence()
        v = J.judge(self.d)
        self.assertEqual(v["T01"]["result"], {"AtoB": "PASS", "BtoA": "PASS"})
        self.assertEqual(v["T02"]["highest_stable_qps"], 16)
        self.assertEqual(v["T02"]["qp16_16mib"]["AtoB"]["result"], "PASS")
        self.assertEqual(v["T03"]["AtoB"]["result"], "PASS")
        self.assertEqual(v["T04"]["BtoA"]["result"], "PASS")
        self.assertEqual(v["T05"]["result"], "PASS")
        self.assertEqual(v["T05"]["actual_hours"], 24.0)
        self.assertEqual(v["T05"]["probe_max_ms"], {"first": 3, "last": 4, "worst": 4})

    def test_hot_timeout_is_ran_not_stable(self):
        self.evidence(hot_fail=True)
        v = J.judge(self.d)
        self.assertEqual(v["T02"]["qp16_16mib"]["AtoB"]["result"], "RAN, STABILITY NOT PASSED")
        self.assertEqual(v["T02"]["qp16_16mib"]["AtoB"]["failures"][0]["phase"], "transfer")
        self.assertEqual(v["T02"]["highest_stable_qps"], 8)   # 16 not stable: the next level

    def test_matrix_stops_at_a_failure(self):
        self.evidence(t02_fail=(4, 16 << 20))
        v = J.judge(self.d)
        self.assertEqual(v["T02"]["highest_stable_qps"], 2)

    def test_resources_not_back(self):
        self.evidence(rdma_leak=True)
        v = J.judge(self.d)
        self.assertEqual(v["T03"]["AtoB"]["result"], "FAIL")
        self.assertFalse(v["T03"]["AtoB"]["resources"]["B"]["back_to_baseline"])

    def test_t04_fail_and_soak_running(self):
        self.evidence(t04_pass=False, soak=False)
        steps = J.jsonl(self.d / "steps.jsonl") + [dict(step="T05", phase="start", direction="AtoB", qps=8,
                                                           hours=24, unix_time=time.time() - 3600)]
        write_jsonl(self.d / "steps.jsonl", steps)
        v = J.judge(self.d)
        self.assertEqual(v["T04"]["AtoB"]["result"], "FAIL")
        self.assertEqual(v["T05"]["result"], "RUNNING")
        self.assertAlmostEqual(v["T05"]["actual_hours"], 1.0, places=1)

    def test_nothing_yet(self):
        v = J.judge(self.d)
        self.assertEqual(v["T01"]["result"], {"AtoB": "NOT RUN", "BtoA": "NOT RUN"})
        self.assertIsNone(v["T02"]["highest_stable_qps"])
        self.assertEqual(v["T05"]["result"], "NOT RUN")


class HotRepeat(unittest.TestCase):
    def test_phases(self):
        class Client:
            def __init__(self, fail=False):
                if fail:
                    raise OSError("connect refused")

            def rpc(self, **r):
                if r["op"] == "release":
                    raise OSError("release timed out")
                if r["op"] == "prefetch":
                    raise OSError("cache busy")
                return {}

            def move(self, *a):
                raise OSError("completion wait timed out")

        ph = hot_repeat.Phases()
        hot_repeat.instrument(Client, ph)
        c = Client()
        with self.assertRaises(OSError):
            c.rpc(op="prefetch")
        self.assertIsNone(ph.first)        # A busy cache is retried by the package: not a failure.
        with self.assertRaises(OSError):
            c.move()
        self.assertEqual(ph.first["phase"], "transfer")
        ph.reset()
        with self.assertRaises(OSError):
            c.rpc(op="release")
        self.assertEqual(ph.first["phase"], "release")
        ph.reset()
        with self.assertRaises(OSError):
            Client(fail=True)
        self.assertEqual(ph.first["phase"], "connect")
        self.assertEqual(hot_repeat.classify(IOError("fixture mismatch"), ph.first), "checksum")
        self.assertEqual(hot_repeat.classify(RuntimeError("leases did not return to 0"), None), "release")


class BurstDriver(unittest.TestCase):
    """The driver against a stand-in of the package: carrier follows the link, an I/O error some
    time after each down, CYCLE_READ_OK some time after each up."""

    def run_driver(self, error_after=0.2, read_after=0.2, hold_max=2.0):
        events = []
        d = None

        def record(event, **f):
            events.append((event, f, time.monotonic()))
            d.seen(event, **f)

        cycle = [0]

        def link(state):
            events.append(("set-" + state, {}, time.monotonic()))
            if state == "down":
                cycle[0] += 1
                record("LINK_DOWN", cycle=cycle[0])
                if error_after is not None:
                    threading.Timer(error_after, lambda: record("IO_RETRY", error="timeout")).start()
            elif cycle[0] and not any(e == "LINK_UP" and f.get("cycle") == cycle[0] for e, f, _ in events):
                record("LINK_UP", cycle=cycle[0])
                c = cycle[0]
                threading.Timer(read_after, lambda: record("CYCLE_READ_OK", cycle=c)).start()

        d = burst_dual.Driver("t0", hold_max=hold_max, settle=0.01, link=link)
        t = threading.Thread(target=d.cycles, args=(record,))
        t.start()
        d.answer_prompt()
        t.join(20)
        return events

    def test_three_cycles(self):
        ev = self.run_driver()
        names = [e for e, _, _ in ev]
        self.assertEqual(names.count("set-down"), 3)
        self.assertEqual([f["cycle"] for e, f, _ in ev if e == "CYCLE_READ_OK"], [1, 2, 3])
        # Up only after the I/O error of that cycle.
        downs = [i for i, n in enumerate(names) if n == "set-down"]
        for i in downs:
            nxt = names.index("set-up", i)
            self.assertIn("IO_RETRY", names[i:nxt])

    def test_no_io_error_held_hold_max(self):
        t0 = time.monotonic()
        ev = self.run_driver(error_after=None, hold_max=0.3)
        self.assertIn("DRIVER_NOTE", [e for e, _, _ in ev])
        self.assertLess(time.monotonic() - t0, 10)

    def test_stopped_does_not_cycle(self):
        calls = []
        d = burst_dual.Driver("t0", 1, 0, link=lambda s: calls.append(s))
        d.stopped.set()
        d.go.set()
        d.cycles(lambda *a, **k: None)
        self.assertEqual(calls, [])


class FakeSSH:
    """Stands for SSH to the two hosts: records each command, answers the ones the plan reads."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, capture_output=False, text=False, timeout=None, stdin=None):
        host = argv[1]
        interactive = "-t" in argv
        cmd = argv[-1]
        self.calls.append((host, cmd, interactive))
        out = ""
        if cmd == "echo $HOME":
            out = "/home/u"
        elif "systemctl show -p MainPID" in cmd and "systemd-run" in cmd:
            out = "4242"
        elif cmd.startswith("systemctl show -p MainPID"):
            out = "4242"
        elif "sha256sum" in cmd:
            out = "abc123  /home/u/RC4.zip"
        elif "install.sh --deps" in cmd:
            out = "0"
        elif "rdma -j resource show" == cmd:
            out = json.dumps([{"ifname": "rxeusb4", "qp": 1}])
        elif "native_endpoint.py status" in cmd:
            out = "{'leases': 0, 'instance_id': 'abc'}"
        elif "/proc/4242" in cmd:
            out = "12\nThreads: 3\nVmRSS: 1000 kB"
        stdout = out if text else out.encode()
        return subprocess.CompletedProcess(argv, 0, stdout, "" if text else b"")


class PlanCommands(unittest.TestCase):
    def plan(self, mode):
        td = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td)
        hosts = {"mode": mode, "port": 19980, "jumbo_mtu": 9001 if mode == "dual" else None, "hosts": {
            h: {"ssh": ["ssh", f"host{h}"], "net": "thunderbolt0" if mode == "usb4" else "t0",
                "dev": "rxeusb4" if mode == "usb4" else "rxet0", "ip": f"10.0.0.{i + 1}",
                "package": "~/pkg/x/extensions/exiom_usb4", "zip": "~/RC4.zip"} for i, h in enumerate("AB")}}
        (td / "hosts.json").write_text(json.dumps(hosts))
        fake = FakeSSH()
        return P.Plan(td / "hosts.json", td / "out", soak_hours=0.5, runner=fake), fake

    def test_usb4_plan(self):
        p, fake = self.plan("usb4")
        p.run()
        cmds = [c for _, c, _ in fake.calls]
        # Every server and client in USB4 mode, on the USB4 interface.
        serves = [c for c in cmds if "native_endpoint.py serve" in c]
        self.assertTrue(serves and all("--mode usb4 --net thunderbolt0 --dev rxeusb4" in c for c in serves))
        self.assertTrue(any("install.sh --mode usb4" in c and "--qps 1 " in c for c in cmds))
        self.assertTrue(any("hot_repeat.py" in c and "--mode usb4" in c for c in cmds))
        self.assertTrue(any("hot_repeat.py" in c and "--matrix" in c for c in cmds))
        self.assertEqual(sorted(f.name for f in (p.out / "link_state").iterdir()),
                         sorted(f"T04-{lab}-{ph}-{h}.txt" for lab in ("AtoB", "BtoA") for ph in ("before", "after")
                                for h in "AB"))
        # T04: the package's own cable test, interactive, at the client host; no ip link.
        t04 = [(h, c) for h, c, i in fake.calls if i]
        self.assertEqual([h for h, _ in t04], ["hostA", "hostB"])
        self.assertTrue(all("usb4_replug_burst.py" in c for _, c in t04))
        self.assertFalse(any("ip link set" in c for c in cmds))
        self.assertFalse(any("python3 -u" in c and "burst_dual.py" in c for c in cmds))
        # No MTU change asked: none made.
        self.assertFalse(any(" mtu " in c for c in cmds))
        # The preflight is the package's, in USB4 mode.
        self.assertTrue(any("check(\"thunderbolt0\", \"rxeusb4\", \"10.0.0.1\", \"10.0.0.2\", \"usb4\")" in c for c in cmds))
        steps = J.jsonl(p.out / "steps.jsonl")
        self.assertEqual([s["step"] for s in steps if s["phase"] == "end" and s["step"].startswith("T0")],
                         ["T01-AtoB", "T01-BtoA", "T02-AtoB", "T02-BtoA", "T04-AtoB", "T04-BtoA"])
        self.assertFalse([s for s in steps if s["phase"] == "error"])

    def test_dual_plan(self):
        p, fake = self.plan("dual")
        p.run()
        cmds = [c for _, c, _ in fake.calls]
        self.assertTrue(any("burst_dual.py" in c for c in cmds))
        self.assertFalse(any(i for _, _, i in fake.calls))
        self.assertTrue(any("ip link set t0 mtu 9001" in c for c in cmds))
        self.assertTrue(all("--mode dual" in c for c in cmds if "native_endpoint.py serve" in c))

    def test_soak_starts_at_the_stable_level(self):
        p, fake = self.plan("usb4")
        # Evidence of T02 as if both directions were stable up to 8 QP.
        for c, s in J.DIRS:
            run(p.out / c / "reports" / f"T02-{J.label(c, s)}", rows=acceptance([1, 2, 4, 8, 16], fail_at=(16, 16 << 20)))
        p.collect = lambda: None
        self.assertTrue(p.start_soak())
        soak = [c for _, c, _ in fake.calls if "xusb4-soak" in c and "systemd-run" in c]
        self.assertTrue(soak and "--qps 8 --soak-hours 0.5" in soak[0])
        self.assertEqual(p.st["soak"]["qps"], 8)



class Performance(unittest.TestCase):
    def test_figures(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for c, s in J.DIRS:
            lab = J.label(c, s)
            rows = acceptance([1, 16])
            for r in rows:
                if r.get("test") == "read":
                    r["mib_s"] = float(r["qps"] * 10 + r["size"] / (1 << 20))
            run(d / c / "reports" / f"T02-{lab}", rows=rows)
            write_jsonl(d / c / "reports" / f"T02-{lab}" / "hot_short.jsonl",
                        [dict(test="read", qps=16, size=16 << 20, mib_s=170.0, p99_ms=9),
                         dict(test="hot_attempt", attempt=1, status="PASS")])
        (d / "survey.json").write_text(json.dumps({"rtt_A_to_B": "rtt min/avg/max = 0.1/0.2/0.3 ms",
                                                   "A": {"text": "mtu 1500\nactive_mtu: 1024"}}))
        perf = J.judge(d)["performance"]
        self.assertEqual(perf["AtoB"]["peak"]["qps"], 16)
        self.assertEqual(perf["AtoB"]["peak"]["size"], 16 << 20)
        self.assertEqual(len(perf["AtoB"]["best_per_size"]), 7)
        self.assertEqual(perf["AtoB"]["qp16_16mib_repeats"][0], dict(set="hot_short", attempts=1, passes=1,
                                                                     mib_s=[170.0], p99_ms=[9]))
        self.assertEqual(perf["AtoB"]["cache"]["test"], "cache")
        self.assertIn("0.1/0.2/0.3", perf["link"]["survey"]["rtt_A_to_B"])

    def test_no_soak(self):
        td = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td)
        hosts = {"mode": "dual", "hosts": {h: {"ssh": ["ssh", h], "net": "t0", "dev": "rxet0", "ip": f"10.0.0.{i}",
                                                "package": "~/p"} for i, h in enumerate("AB")}}
        (td / "h.json").write_text(json.dumps(hosts))
        fake = FakeSSH()
        p = P.Plan(td / "h.json", td / "out", soak_hours=0, runner=fake)
        p.run()
        self.assertFalse(any("xusb4-soak" in c for _, c, _ in fake.calls))
        steps = J.jsonl(p.out / "steps.jsonl")
        self.assertTrue(any(s["step"] == "T05" and s["phase"] == "skipped" for s in steps))
        self.assertEqual(J.judge(p.out)["T05"]["note"], "not asked in this run")


class HotRepeatMain(unittest.TestCase):
    """hot_repeat.main() against stand-ins of the package's modules."""

    def run_main(self, argv, fail=None):
        import io
        import types
        from contextlib import redirect_stdout
        written = {}

        class Client:
            def __init__(self, native, peer):
                pass

            def rpc(self, **r):
                return {"leases": 0, "instance_id": "abc"} if r["op"] == "status" else {}

            def write(self, name, data):
                if len(data) > 16 << 20:
                    raise OSError("invalid length")
                written[name] = bytes(data)

            def read(self, name, off, n):
                return written[name][off:off + n]

            failing = False

            def move(self, *a):
                if self.failing:
                    raise OSError("timed out waiting for completion")

            def close(self):
                pass

        def run_reads(args, native, name, data, qps, size, until=None):
            c = Client(None, None)
            c.failing = bool(fail and (qps, size) == fail)
            c.move()
            print(json.dumps(dict(test="read", status="PASS", qps=qps, size=size, mib_s=1.0)))

        ha = types.SimpleNamespace(SIZES=SIZES, run_reads=run_reads, wait_baseline=lambda c, n: {"leases": 0})
        mods = {"hardware_acceptance": ha, "native_endpoint": types.SimpleNamespace(Client=Client, Native=lambda *a: None),
                "usb4_pool": types.SimpleNamespace(check=lambda *a: None)}
        saved = {k: sys.modules.get(k) for k in mods}
        sys.modules.update(mods)
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                code = hot_repeat.main(["--local", "10.0.0.1", "--peer", "10.0.0.2", "--net", "t0", "--dev", "rxet0"] + argv)
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        rows = [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{")]
        return code, rows, written

    def test_matrix_goes_on_after_a_failure(self):
        code, rows, written = self.run_main(["--matrix"], fail=(16, 1 << 20))
        attempts = [r for r in rows if r["test"] == "hot_attempt"]
        self.assertEqual(len(attempts), 35)
        bad = [r for r in attempts if r["status"] == "FAIL"]
        self.assertEqual([(r["qps"], r["size"], r["phase"]) for r in bad], [(16, 1 << 20, "transfer")])
        self.assertEqual(code, 1)
        self.assertEqual([len(v) for v in written.values()], [16 << 20])   # One 16 MiB fixture, accepted.

    def test_repeats(self):
        code, rows, _ = self.run_main(["--repeats", "3"])
        self.assertEqual(code, 0)
        self.assertEqual([(r["qps"], r["size"]) for r in rows if r["test"] == "hot_attempt"], [(16, 16 << 20)] * 3)


class MatrixFallback(unittest.TestCase):
    def test_harness_matrix_when_the_package_stopped(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for c, s in J.DIRS:
            lab = J.label(c, s)
            run(d / c / "reports" / f"T02-{lab}", status="FAIL",
                rows=[dict(test="write_readback", status="PASS", size=z) for z in SIZES])
            rows = []
            for z in SIZES:
                for q in (1, 2, 4, 8, 16):
                    rows.append(dict(test="read", status="PASS", qps=q, size=z, mib_s=10.0))
                    rows.append(dict(test="hot_attempt", status="PASS", qps=q, size=z))
            rows[-1] = dict(test="hot_attempt", status="FAIL", qps=16, size=16 << 20, phase="transfer", error="t")
            del rows[-2]
            write_jsonl(d / c / "reports" / f"T02-{lab}" / "matrix.jsonl", rows)
        v = J.judge(d)
        self.assertEqual(v["T02"]["matrix"]["AtoB"]["source"], "hot_repeat --matrix")
        self.assertEqual(v["T02"]["matrix"]["AtoB"]["failed_cells"][0]["phase"], "transfer")
        self.assertEqual(v["T02"]["highest_stable_qps"], 8)
        self.assertEqual(v["performance"]["AtoB"]["peak"]["mib_s"], 10.0)


if __name__ == "__main__":
    unittest.main()
