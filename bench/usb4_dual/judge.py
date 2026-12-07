#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""The dual-host test plan's verdicts (T01 to T05) from the evidence a run of plan.py gathered.

PASS (the criterion met), FAIL (a failure condition), NOT RUN (no evidence yet), RUNNING (the
soak); T02 gives the highest QP level stable in both directions and, for 16 QP x 16 MiB,
"RAN, STABILITY NOT PASSED" when it completed but any attempt failed.

    python3 -m bench.usb4_dual.judge EVIDENCE_DIR
"""

import json
import sys
import time
from pathlib import Path

DEV = "rxet0"


def jsonl(path):
    rows = []
    try:
        for line in Path(path).read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return rows


def run_dir(plain, host, name):
    return Path(plain) / host / "reports" / name


def diagnostics(d):
    try:
        return json.loads((Path(d) / "diagnostics.json").read_text())
    except (OSError, ValueError):
        return None


def hardware_status(d):
    diag = diagnostics(d)
    if not diag:
        return "NOT RUN"
    for name, status, *_ in diag["results"]:
        if name == "hardware":
            return status
    for name, status, *_ in diag["results"]:
        if name == "physical RDMA":
            return status
    return "NOT RUN"


def counts(rdma, dev=None):
    """QP/CQ/MR/PD/CM-ID counts of the RDMA device in `rdma -j resource show` output."""
    out = {}
    if isinstance(rdma, list):
        for row in rdma:
            if row.get("ifname") == (dev or DEV):
                for k in ("pd", "cq", "qp", "cm_id", "mr", "ctx"):
                    if k in row:
                        out[k] = row[k]
    return out


DIRS = (("A", "B"), ("B", "A"))


def label(c, s):
    return f"{c}to{s}"


def judge(plain):
    """T01..T05 from the evidence in `plain` (partial evidence gives NOT RUN where it lacks)."""
    plain = Path(plain)
    try:
        dev = json.loads((plain / "hosts.json").read_text())["hosts"]["A"]["dev"]
    except (OSError, ValueError, KeyError):
        dev = DEV
    snaps = jsonl(plain / "snapshots.jsonl")
    steps = jsonl(plain / "steps.jsonl")
    res = {}

    # T01
    t01 = {}
    for c, s in DIRS:
        d = run_dir(plain, c, f"T01-{label(c, s)}")
        hw = jsonl(d / "hardware.log")
        st = hardware_status(d)
        wr = [r for r in hw if r.get("test") == "write_readback" and r.get("status") == "PASS"]
        if st == "PASS" and len(wr) == 7:
            t01[label(c, s)] = "PASS"
        else:
            t01[label(c, s)] = st if st != "PASS" else "FAIL"
    res["T01"] = dict(result=t01, evidence="write_readback 4 KiB..16 MiB, READ verify, cache leases zero")

    # T02
    matrix, hot = {}, {}
    for c, s in DIRS:
        lab = label(c, s)
        d = run_dir(plain, c, f"T02-{lab}")
        rows = [r for r in jsonl(d / "hardware.log") if r.get("test") == "read"]
        source = "package"
        if not rows:
            # The package's acceptance stopped before its matrix: the matrix of hot_repeat --matrix
            # (the package's reads, each cell on its own).
            rows = [r for r in jsonl(d / "matrix.jsonl") if r.get("test") == "read"]
            source = "hot_repeat --matrix" if rows else "none"
        matrix[lab] = dict(status=hardware_status(d), source=source,
                           failed_cells=[{k: r.get(k) for k in ("qps", "size", "phase", "error")}
                                         for r in jsonl(d / "matrix.jsonl")
                                         if r.get("test") == "hot_attempt" and r.get("status") != "PASS"],
                           cells=[{k: r.get(k) for k in ("qps", "size", "operations", "mib_s", "p50_ms", "p95_ms",
                                                         "p99_ms", "status")} for r in rows])
        hot[lab] = [r for f in ("hot_short.jsonl", "hot_sustain.jsonl") for r in jsonl(d / f)
                    if r.get("test") == "hot_attempt"]
    sizes = [4096, 256 << 10, 1 << 20, 2 << 20, 4 << 20, 8 << 20, 16 << 20]
    stable = None
    for q in (16, 8, 4, 2, 1):
        ok = all(any(x["qps"] == q and x["size"] == z and x["status"] == "PASS" for x in matrix[lab]["cells"])
                 for lab in matrix for z in sizes)
        if q == 16:
            ok &= all(hot[lab] and all(r["status"] == "PASS" for r in hot[lab]) for lab in hot)
        if ok:
            stable = q
            break
    hot16 = {}
    for lab in hot:
        attempts = hot[lab]
        cell = any(x["qps"] == 16 and x["size"] == 16 << 20 and x["status"] == "PASS" for x in matrix[lab]["cells"])
        fails = [dict(attempt=r.get("attempt"), sustain=r.get("sustain_seconds"), phase=r.get("phase"),
                      error=(r.get("error") or "")[:200]) for r in attempts if r["status"] != "PASS"]
        passes = sum(r["status"] == "PASS" for r in attempts)
        if not attempts and not cell:
            hot16[lab] = dict(result="NOT RUN")
        elif fails or not cell:
            hot16[lab] = dict(result="RAN, STABILITY NOT PASSED" if (passes or cell) else "FAIL",
                              matrix_cell="PASS" if cell else "FAIL or not reached", attempts=len(attempts),
                              passes=passes, failures=fails)
        else:
            hot16[lab] = dict(result="PASS", attempts=len(attempts), passes=passes)
    res["T02"] = dict(highest_stable_qps=stable, qp16_16mib=hot16, matrix=matrix)

    # T03 (from the T01 runs and the snapshots around them)
    t03 = {}
    for c, s in DIRS:
        lab = label(c, s)
        hw = jsonl(run_dir(plain, c, f"T01-{lab}") / "hardware.log")
        names = {r.get("test") for r in hw if r.get("status") == "PASS"}
        before = [x for x in snaps if x.get("label") == f"T01-{lab}-before"]
        after = [x for x in snaps if x.get("label") == f"T01-{lab}-after"]
        detail = dict(foreign_qp_rejected="foreign_qp_rejected" in names,
                      abrupt_client_disconnect="abrupt_client_disconnect" in names,
                      reconnect_reads=any(r.get("test") == "read" for r in hw), leases_zero="cache" in names)
        same = {}
        for host in (c, s):
            b = next((x for x in before if x.get("host") == host), None)
            e = next((x for x in after if x.get("host") == host), None)
            if b and e:
                same[host] = dict(rdma_before=counts(b.get("rdma"), dev), rdma_after=counts(e.get("rdma"), dev),
                                  server_fds_before=(b.get("server") or {}).get("fds"),
                                  server_fds_after=(e.get("server") or {}).get("fds"))
                same[host]["back_to_baseline"] = (same[host]["rdma_before"] == same[host]["rdma_after"] and
                                                  same[host]["server_fds_before"] == same[host]["server_fds_after"])
        detail["resources"] = same
        if not hw:
            t03[lab] = dict(result="NOT RUN", **detail)
        else:
            good = all(detail[k] for k in ("foreign_qp_rejected", "abrupt_client_disconnect", "reconnect_reads",
                                           "leases_zero")) and same and all(v["back_to_baseline"] for v in same.values())
            t03[lab] = dict(result="PASS" if good else "FAIL", **detail)
    res["T03"] = t03

    # T04
    t04 = {}
    for c, s in DIRS:
        lab = label(c, s)
        ev = jsonl(Path(plain) / c / "reports" / f"T04-{lab}.jsonl")
        meta = next((x for x in steps if x.get("step") == f"T04-{lab}" and x.get("phase") == "end"), {})
        if not ev:
            t04[lab] = dict(result="NOT RUN")
            continue
        last = ev[-1]
        pid_same = meta.get("server_pid_before") and meta.get("server_pid_before") == meta.get("server_pid_after")
        cycles = [dict(event=e["event"], cycle=e.get("cycle"), elapsed=e.get("elapsed")) for e in ev
                  if e["event"] in ("LINK_DOWN", "LINK_UP", "CYCLE_READ_OK", "PASS", "FAIL")]
        ok = last["event"] == "PASS" and bool(pid_same)
        t04[lab] = dict(result="PASS" if ok else "FAIL", final=last, server_pid_unchanged=bool(pid_same),
                        instance_id=next((e.get("instance_id") for e in ev if e["event"] == "baseline"), None),
                        timeline=cycles, method=meta.get("method"))
    res["T04"] = t04

    # T05
    soak = next((x for x in steps if x.get("step") == "T05" and x.get("phase") == "start"), None)
    if not soak:
        res["T05"] = dict(result="NOT RUN")
        if any(x.get("step") == "T05" and x.get("phase") == "skipped" for x in steps):
            res["T05"]["note"] = "not asked in this run"
    else:
        lab = soak["direction"]
        d = run_dir(plain, lab[0], "T05-" + lab)
        hw = jsonl(d / "hardware.log")
        end = next((x for x in steps if x.get("step") == "T05" and x.get("phase") == "end"), None)
        soak_row = next((r for r in hw if r.get("test") == "soak"), None)
        writes = next((r for r in hw if r.get("test") == "soak_writes"), None)
        samples = jsonl(Path(plain) / lab[0] / "xusb4logs" / "sampler-client.jsonl")
        probe_errors = sum(1 for x in samples if "probe_error" in x)
        lat = [max(x["probe_ms"]) for x in samples if x.get("probe_ms")]
        fds = [x["process"]["fds"] for x in samples if x.get("process")]
        hours = ((end or {}).get("unix_time", time.time()) - soak["unix_time"]) / 3600
        st = hardware_status(d)
        result = ("RUNNING" if not end else "PASS" if st == "PASS" and soak_row else "FAIL")
        res["T05"] = dict(result=result, direction=lab, qps=soak.get("qps"), planned_hours=soak.get("hours"),
                          actual_hours=round(hours, 2), soak=soak_row, soak_writes=writes,
                          samples=len(samples), probe_errors=probe_errors,
                          probe_max_ms=dict(first=lat[0] if lat else None, last=lat[-1] if lat else None,
                                            worst=max(lat) if lat else None),
                          client_fds=dict(first=fds[0] if fds else None, last=fds[-1] if fds else None),
                          end=end)
    res["performance"] = performance(plain)
    return res


def performance(plain):
    """The figures that matter to SEFS pool offload over the link, per direction: READ throughput
    and latency per block size and QP count (the T02 matrix), the 16 QP x 16 MiB repeats, the
    cache's leases, the T01 single-QP figures, the link (RTT, MTU, RXE MTU)."""
    plain = Path(plain)
    out = {}
    for c, s in DIRS:
        lab = label(c, s)
        rows = [r for r in jsonl(run_dir(plain, c, f"T02-{lab}") / "hardware.log") if r.get("test") == "read"] \
            or [r for r in jsonl(run_dir(plain, c, f"T02-{lab}") / "matrix.jsonl") if r.get("test") == "read"]
        cells = sorted(({k: r.get(k) for k in ("size", "qps", "mib_s", "p50_ms", "p95_ms", "p99_ms", "operations",
                                                "status")} for r in rows), key=lambda r: (r["size"] or 0, r["qps"] or 0))
        peak = max((r for r in cells if r.get("mib_s")), key=lambda r: r["mib_s"], default=None)
        per_size = {}
        for r in cells:
            best = per_size.get(r["size"])
            if r.get("mib_s") and (best is None or r["mib_s"] > best["mib_s"]):
                per_size[r["size"]] = r
        hot = []
        for f in ("hot_short.jsonl", "hot_sustain.jsonl"):
            reads = [r for r in jsonl(run_dir(plain, c, f"T02-{lab}") / f) if r.get("test") == "read"]
            attempts = [r for r in jsonl(run_dir(plain, c, f"T02-{lab}") / f) if r.get("test") == "hot_attempt"]
            hot.append(dict(set=f.split(".")[0], attempts=len(attempts),
                            passes=sum(a.get("status") == "PASS" for a in attempts),
                            mib_s=[r.get("mib_s") for r in reads], p99_ms=[r.get("p99_ms") for r in reads]))
        cache = next((r for r in jsonl(run_dir(plain, c, f"T02-{lab}") / "hardware.log") if r.get("test") == "cache"), None)
        t01 = [r for r in jsonl(run_dir(plain, c, f"T01-{lab}") / "hardware.log") if r.get("test") == "read"]
        out[lab] = dict(peak=peak, best_per_size=list(per_size.values()), matrix=cells, qp16_16mib_repeats=hot,
                        cache=cache, t01_single_qp=[{k: r.get(k) for k in ("size", "mib_s", "p50_ms", "p99_ms")}
                                                    for r in t01])
    link = {}
    for name in ("survey", "survey-mtu"):
        try:
            sv = json.loads((plain / f"{name}.json").read_text())
            link[name] = dict(rtt_A_to_B=sv.get("rtt_A_to_B"),
                              mtu={h: [ln.strip() for ln in sv[h]["text"].splitlines() if "mtu" in ln][:3]
                                   for h in ("A", "B") if h in sv})
        except (OSError, ValueError, KeyError):
            pass
    out["link"] = link
    return out


def main(argv=None):
    print(json.dumps(judge(sys.argv[1] if argv is None else argv[0]), indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
