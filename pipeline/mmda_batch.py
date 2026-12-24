"""Run the routing rules on the MMDA-calibrated demand over many seeds.

Builds each seed's inputs once (pipeline.mmda_scenario), then runs every
scenario for every seed in parallel worker processes, skipping runs that
already finished, so an interrupted batch can simply be started again.
Ends with the table of pipeline.mmda_evaluate and a paired comparison.

Usage::

    python -m pipeline.mmda_batch --seeds 11-40 --level 0.5 --penetration 0.3
    python -m pipeline.mmda_batch --seeds 11-40 --penetration 0.1,0.3,0.6,1.0 \\
        --scenarios ue_corridor,hive_corridor

On a laptop with 8 cores, --workers 6 is a sensible start; each run uses
one core and a few hundred MB of memory.
"""

from __future__ import annotations

import argparse
import os
import statistics
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from pipeline import mmda_scenario
from pipeline.mmda_evaluate import ORDER, evaluate_run

OUT = Path("data/out")


def _seeds(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def _run(scenario: str, period: str, level: float, pen: float, seed: int) -> tuple[str, int, int]:
    cmd = [sys.executable, "-m", "pipeline.run_scenarios", "--scenario", scenario, "--demand", "mmda",
           "--period", period, "--level", str(level), "--penetration", str(pen), "--seed", str(seed),
           "--fcd-period", "10"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return scenario, seed, res.returncode


def _paired(a: list[float], b: list[float]) -> str:
    """How much b saves over a (a - b, positive = b better), how often, and a
    Wilcoxon signed-rank p-value if scipy is there."""
    diffs = [x - y for x, y in zip(a, b)]
    wins = sum(d > 0 for d in diffs)
    txt = f"saves {statistics.mean(diffs):.1f} veh-h on average ({statistics.mean(diffs) / statistics.mean(a) * 100:.1f}%), " \
          f"median {statistics.median(diffs):.1f}, lower in {wins}/{len(diffs)} seeds"
    try:
        from scipy.stats import wilcoxon
        if len(diffs) >= 6 and any(diffs):
            txt += f", Wilcoxon p = {wilcoxon(diffs).pvalue:.3f}"
    except ImportError:
        pass
    return txt


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", default="11-40")
    ap.add_argument("--period", default="AM", choices=["AM", "PM"])
    ap.add_argument("--level", default="0.5", help="one or more, comma-separated")
    ap.add_argument("--penetration", default="0.3", help="one or more, comma-separated")
    ap.add_argument("--scenarios", default=",".join(ORDER))
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    a = ap.parse_args()
    seeds = _seeds(a.seeds)
    levels = [float(x) for x in a.level.split(",")]
    pens = [float(x) for x in a.penetration.split(",")]
    scenarios = a.scenarios.split(",")

    jobs = []
    for level in levels:
        for pen in pens:
            for seed in seeds:
                paths = mmda_scenario.build(a.period, level, pen, seed)
                for sc in scenarios:
                    if not (OUT / paths["dir"].name / sc / "summary.xml").exists():
                        jobs.append((sc, a.period, level, pen, seed))
    print(f"{len(jobs)} runs to do with {a.workers} workers")
    with ProcessPoolExecutor(max_workers=a.workers) as pool:
        futures = [pool.submit(_run, *j) for j in jobs]
        for k, f in enumerate(as_completed(futures), 1):
            sc, seed, rc = f.result()
            print(f"[{k}/{len(jobs)}] {sc} seed {seed}" + ("" if rc == 0 else f"  FAILED (exit {rc})"), flush=True)

    for level in levels:
        for pen in pens:
            print(f"\n== {a.period}, {level:g} of the counted peak, {pen:.0%} on the app, {len(seeds)} seeds ==")
            vh: dict[str, list[float]] = {}
            rows: dict[str, list[dict]] = {}
            for sc in scenarios:
                rs = []
                for seed in seeds:
                    run = OUT / f"{a.period}_x{level:g}_p{pen:g}_s{seed}" / sc
                    if (run / "summary.xml").exists():
                        rs.append(evaluate_run(run))
                rows[sc] = rs
                vh[sc] = [r["vehicle_hours"] for r in rs]
            print(f"{'scenario':24s}{'veh-h mean':>12s}{'median':>10s}{'unfinished':>12s}{'app loss s':>12s}{'others loss s':>14s}")
            for sc in scenarios:
                rs = rows[sc]
                if not rs:
                    continue
                m = lambda k: statistics.mean(r[k] for r in rs if r.get(k) is not None)
                print(f"{sc:24s}{m('vehicle_hours'):12.1f}{statistics.median(vh[sc]):10.1f}{m('unfinished'):12.1f}"
                      f"{m('app_timeloss_s'):12.1f}{m('other_timeloss_s'):14.1f}")
            for base, rule in [("ue_corridor", "hive_corridor"), ("ue_reroute_corridor", "hive_reroute_corridor"),
                               ("fixed", "hive_corridor"), ("fixed", "ue_corridor")]:
                if vh.get(base) and vh.get(rule) and len(vh[base]) == len(vh[rule]):
                    print(f"{rule} vs {base}: {_paired(vh[base], vh[rule])}")


if __name__ == "__main__":
    main()
