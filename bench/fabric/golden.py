#!/usr/bin/env python3

#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""The whole chip's golden baseline, and the incremental regression of a change against it.

The baseline (golden/chip128_195_slr.json) is the first whole chip that met every timing
constraint: commit dd8966e, configuration chip128_195_slr, Vivado 2025.2, AWS run gh-47734981385
(tag golden/chip128_195_slr). Every later change is checked against it, both ways:

    golden.py bench  [--run]               # functional: the bandwidth bench's cases (no Vivado)
    golden.py timing --results results.json  # timing: a Vivado run of the whole chip (vivado.py --parse)

bench:  each case runs (--run) or is read from --dir (JSON lines of bandwidth.py --out). FAIL if any
        data error, or a goodput below the baseline by more than --bench-tolerance (default 2 %).
timing: FAIL if the configuration is not routed, or any setup or hold slack is negative (design,
        any clock, any pair of clocks), or a failing endpoint. WARN, not FAIL: a clock whose slack
        fell by more than --slack-warn ns (default 0.050) from the baseline, or LUT, FF or BRAM up
        by more than --util-warn (default 5 %). Every clock's slack is shown next to the baseline's.

Exit 0: PASS (WARNs printed); 1: FAIL.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "golden" / "chip128_195_slr.json"
ROOT = HERE.parent.parent


def load(path=None):
    return json.loads(Path(path or GOLDEN).read_text())


def timing(golden, results, config=None, slack_warn=0.050, util_warn=0.05):
    """(fail, warn, lines) of a Vivado run's results against the baseline."""
    config = config or golden["identity"]["configuration"]
    fail, warn, lines = [], [], []
    r = results.get(config)
    if r is None:
        return [f"no result for {config}"], warn, lines
    if r.get("stage") != "routed":
        fail.append(f"{config}: {r.get('stage')}, not routed")
        return fail, warn, lines
    g = golden["timing"]
    for key, name in (("wns", "setup WNS"), ("whs", "hold WHS")):
        v = r.get(key)
        lines.append(f"{name:12} {v if v is not None else float('nan'):+8.3f} ns  (baseline {g[key]:+.3f})")
        if v is None:
            fail.append(f"{name}: not in the report")
        elif v < 0:
            fail.append(f"{name} {v:+.3f} ns")
    for key in ("failing", "hold_failing"):
        if r.get(key, 0) > 0:
            fail.append(f"{key.replace('_', ' ')} endpoints: {r[key]}")
    lines.append(f"{'sys Fmax':12} {r.get('fmax_mhz', 0):8.1f} MHz (baseline {g['fmax_mhz']:.1f}, target {g['target_mhz']:.1f})")
    for table, label in (("clocks", "clock"), ("inter_clocks", "clocks")):
        new = r.get(table, {})
        for name in sorted(set(golden[table]) | set(new)):
            b, v = golden[table].get(name), new.get(name)
            if v is None:
                lines.append(f"{label} {name}: absent (baseline {b:+.3f})")
                continue
            delta = "" if b is None else f" (baseline {b:+.3f}, {v - b:+.3f})"
            lines.append(f"{label} {name}: {v:+.3f}{delta}")
            if v < 0:
                fail.append(f"{label} {name}: {v:+.3f} ns")
            elif b is not None and b - v > slack_warn:
                warn.append(f"{label} {name}: slack {b:+.3f} -> {v:+.3f} ns")
    for k in ("LUT", "FF", "LUTRAM", "BRAM"):
        b, v = golden["utilization"].get(k), r.get(k)
        if b and v is not None:
            lines.append(f"{k:12} {v:10.0f}  (baseline {b:.0f}, {100 * (v - b) / b:+.1f} %)")
            if (v - b) / b > util_warn:
                warn.append(f"{k} up {100 * (v - b) / b:.1f} %")
    return fail, warn, lines


def run_case(args):
    with tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False) as t:
        out = t.name
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])))
    subprocess.run([sys.executable, str(ROOT / "bench" / "u55c_emu" / "bandwidth.py"), *args.split(), "--out", out],
                   cwd=ROOT, env=env, check=True, stdout=subprocess.DEVNULL, timeout=3600)
    rows = Path(out).read_text().strip().splitlines()
    os.unlink(out)
    return json.loads(rows[-1])


def bench(golden, measured, tolerance=0.02):
    """(fail, warn, lines) of the bench's cases against the baseline."""
    fail, warn, lines = [], [], []
    for case, b in golden["bench"]["cases"].items():
        m = measured.get(case)
        if m is None:
            fail.append(f"{case}: not run")
            continue
        errors = {k: v for k, v in (m.get("errors") or {}).items() if v}
        g = m["goodput_gbps"]
        rel = (g - b["goodput_gbps"]) / b["goodput_gbps"]
        lines.append(f"{case:16} {g:7.2f} Gb/s (baseline {b['goodput_gbps']:.2f}, {100 * rel:+.2f} %), "
                     f"errors {sum(errors.values())}, retransmits {m.get('retransmits')} (baseline {b['retransmits']})")
        if errors:
            fail.append(f"{case}: data errors {errors}")
        if rel < -tolerance:
            fail.append(f"{case}: goodput {g:.2f} Gb/s, {100 * -rel:.1f} % under the baseline")
    return fail, warn, lines


def report(kind, fail, warn, lines):
    print(f"golden baseline, {kind}:")
    for line in lines:
        print("  " + line)
    for w in warn:
        print("  WARN " + w)
    for f in fail:
        print("  FAIL " + f)
    print(f"{kind}: " + ("FAIL" if fail else "PASS" + (f" ({len(warn)} warnings)" if warn else "")))
    return 1 if fail else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("timing", "bench", "show"))
    p.add_argument("--golden", default=str(GOLDEN))
    p.add_argument("--results", help="timing: results.json of vivado.py --parse")
    p.add_argument("--config", help="timing: the configuration in the results (default: the baseline's)")
    p.add_argument("--slack-warn", type=float, default=0.050)
    p.add_argument("--util-warn", type=float, default=0.05)
    p.add_argument("--run", action="store_true", help="bench: run the cases (in parallel) now")
    p.add_argument("--dir", help="bench: a directory of <case>.jsonl from earlier runs")
    p.add_argument("--bench-tolerance", type=float, default=0.02)
    a = p.parse_args(argv)
    golden = load(a.golden)
    if a.what == "show":
        print(json.dumps({k: golden[k] for k in ("identity", "timing", "utilization")}, indent=1))
        return 0
    if a.what == "timing":
        if not a.results:
            p.error("timing needs --results")
        fail, warn, lines = timing(golden, json.loads(Path(a.results).read_text()), a.config, a.slack_warn, a.util_warn)
        return report("timing", fail, warn, lines)
    cases = golden["bench"]["cases"]
    if a.run:
        with ThreadPoolExecutor(len(cases)) as ex:
            measured = dict(zip(cases, ex.map(run_case, [c["args"] for c in cases.values()])))
    elif a.dir:
        measured = {}
        for case in cases:
            f = Path(a.dir) / f"{case}.jsonl"
            if f.exists():
                measured[case] = json.loads(f.read_text().strip().splitlines()[-1])
    else:
        p.error("bench needs --run or --dir")
    return report("bench", *bench(golden, measured, a.bench_tolerance))


if __name__ == "__main__":
    sys.exit(main())
