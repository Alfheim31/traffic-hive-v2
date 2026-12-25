"""Run the routing rules on the MMDA-calibrated demand over many seeds.

Builds each seed's inputs once (pipeline.mmda_scenario), then runs every
scenario for every seed in parallel worker processes, skipping runs that
already finished, so an interrupted batch can simply be started again.
Ends with the table of pipeline.mmda_evaluate and a paired comparison.

Usage::

    python -m pipeline.mmda_batch --seeds 11-40 --level 0.5 --penetration 0.3
    python -m pipeline.mmda_batch --seeds 11-40 --penetration 0.1,0.3,0.6,1.0 \\
        --scenarios ue_corridor,hive_corridor
    python -m pipeline.mmda_batch --seeds 11-40 --penetration 0.6 --eta 0.1,0.3 \\
        --scenarios ue_corridor,hive_corridor           # Hive tuning; UE runs are shared
    python -m pipeline.mmda_batch --seeds 11-40 --teleport 120     # gridlock released after 2 min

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


HORIZON = 3600


def finished(run: Path) -> bool:
    """True if the run is complete.

    Two ways a run can look done and not be:
    * stopped part-way (Ctrl+C, the Mac sleeping): summary.xml is cut off;
    * crashed part-way (the controller lost its connection to SUMO): the
      file is closed properly but the last step is long before the end of
      the demand hour, with cars still on the road. Such a run reports
      very few vehicle-hours, which once made gridlocked batches look
      better than they were.
    """
    import re
    f = run / "summary.xml"
    if not f.exists():
        return False
    with f.open("rb") as fh:
        fh.seek(max(0, f.stat().st_size - 600))
        tail = fh.read().decode("utf-8", "replace")
    if "</summary>" not in tail:
        return False
    steps = re.findall(r"<step ([^>]*)/>", tail)
    if not steps:
        return False
    attrs = dict(re.findall(r'(\w+)="([^"]*)"', steps[-1]))
    t = float(attrs.get("time", 0))
    still = float(attrs.get("running", 0)) + float(attrs.get("waiting", 0))
    return t >= HORIZON or still == 0


def _run(scenario: str, period: str, level: float, pen: float, seed: int,
         eta: float | None = None, teleport: int = 300, obstacles: str | None = None) -> tuple[str, int, int]:
    cmd = [sys.executable, "-m", "pipeline.run_scenarios", "--scenario", scenario, "--demand", "mmda",
           "--period", period, "--level", str(level), "--penetration", str(pen), "--seed", str(seed),
           "--fcd-period", "10", "--teleport", str(teleport)]
    if eta is not None:
        cmd += ["--eta", str(eta)]
    if obstacles:
        cmd += ["--obstacles", obstacles]
    # Several workers start SUMO at once; an occasional clash over a free
    # network port kills a run early, so a failed run is tried again.
    for attempt in range(3):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            break
        with (OUT / "batch_failures.log").open("a") as fh:
            fh.write(f"--- {scenario} seed {seed} level {level} pen {pen} eta {eta} tp {teleport} "
                     f"attempt {attempt + 1}, exit {res.returncode}\n{res.stderr[-3000:]}\n")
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
    ap.add_argument("--eta", help="Hive softmax sharpness, one or more, comma-separated (default: the scenario's 0.03)")
    ap.add_argument("--teleport", type=int, default=300, help="gridlock release time in seconds (default 300)")
    ap.add_argument("--obstacles", help="obstacle file applied to every run, e.g. examples/obstacles_espana_mmda.json")
    ap.add_argument("--report-only", action="store_true",
                    help="run nothing; recount the finished runs and print the tables")
    a = ap.parse_args()
    seeds = _seeds(a.seeds)
    levels = [float(x) for x in a.level.split(",")]
    pens = [float(x) for x in a.penetration.split(",")]
    scenarios = a.scenarios.split(",")
    etas = [float(x) for x in a.eta.split(",")] if a.eta else [None]
    from pipeline.run_scenarios import variant_suffix as _vs
    obs_tag = ("_obs-" + Path(a.obstacles).stem) if a.obstacles else ""
    variant_suffix = lambda e, eps, tp: _vs(e, eps, tp) + obs_tag

    jobs = []
    for level in levels:
        for pen in pens:
            for seed in seeds:
                paths = mmda_scenario.build(a.period, level, pen, seed)
                for eta in etas:
                    for sc in scenarios:
                        e = eta if sc.startswith("hive") else None   # eta only changes Hive
                        suffix = variant_suffix(e, None, a.teleport)
                        job = (sc, a.period, level, pen, seed, e, a.teleport, a.obstacles)
                        run = OUT / (paths["dir"].name + suffix) / sc
                        if not finished(run) and job not in jobs:
                            if run.exists() and not a.report_only:
                                import shutil
                                shutil.rmtree(run)   # cut off by an interruption: run it again
                            jobs.append(job)
    if a.report_only:
        print(f"report only; {len(jobs)} runs missing or incomplete are left out of the tables")
        jobs = []
    else:
        print(f"{len(jobs)} runs to do with {a.workers} workers")
    with ProcessPoolExecutor(max_workers=a.workers) as pool:
        futures = [pool.submit(_run, *j) for j in jobs]
        for k, f in enumerate(as_completed(futures), 1):
            sc, seed, rc = f.result()
            print(f"[{k}/{len(jobs)}] {sc} seed {seed}" + ("" if rc == 0 else f"  FAILED (exit {rc})"), flush=True)

    for level in levels:
      for pen in pens:
        for eta in etas:
            extra = (f", eta {eta:g}" if eta is not None else "") + (f", gridlock release {a.teleport} s" if a.teleport != 300 else "") \
                + (f", obstacles {Path(a.obstacles).stem}" if a.obstacles else "")
            print(f"\n== {a.period}, {level:g} of the counted peak, {pen:.0%} on the app{extra}, {len(seeds)} seeds ==")
            vh: dict[str, list[float]] = {}
            rows: dict[str, list[dict]] = {}
            for sc in scenarios:
                rs = []
                for seed in seeds:
                    suffix = variant_suffix(eta if sc.startswith("hive") else None, None, a.teleport)
                    run = OUT / f"{a.period}_x{level:g}_p{pen:g}_s{seed}{suffix}" / sc
                    if finished(run):
                        rs.append(evaluate_run(run))
                rows[sc] = rs
                vh[sc] = [r["vehicle_hours"] for r in rs]
            print(f"{'scenario':24s}{'runs':>5s}{'veh-h mean':>12s}{'sd':>8s}{'median':>10s}{'unfinished':>12s}{'never in':>10s}{'app loss s':>12s}{'others loss s':>14s}")
            for sc in scenarios:
                rs = rows[sc]
                if not rs:
                    continue
                m = lambda k: statistics.mean(r[k] for r in rs if r.get(k) is not None)
                sd = statistics.stdev(vh[sc]) if len(vh[sc]) > 1 else 0.0
                print(f"{sc:24s}{len(rs):5d}{m('vehicle_hours'):12.1f}{sd:8.1f}{statistics.median(vh[sc]):10.1f}{m('unfinished'):12.1f}{m('never_entered'):10.1f}"
                      f"{m('app_timeloss_s'):12.1f}{m('other_timeloss_s'):14.1f}")
            for base, rule in [("ue_corridor", "hive_corridor"), ("ue_reroute_corridor", "hive_reroute_corridor"),
                               ("fixed", "hive_corridor"), ("fixed", "ue_corridor")]:
                if vh.get(base) and vh.get(rule) and len(vh[base]) == len(vh[rule]):
                    print(f"{rule} vs {base}: {_paired(vh[base], vh[rule])}")


if __name__ == "__main__":
    main()
