"""Compare routing rules on the MMDA-calibrated demand.

For each run folder (data/out/<period>_x<level>_p<pen>_s<seed>/<scenario>)
this reports, over the whole population and separately for app users and
everyone else:

* total vehicle-hours (from summary.xml): time on the road plus time spent
  waiting to enter it, so a run in which gridlock keeps cars from even
  entering is not counted as cheap; trips unfinished at the end count
  for the time they spent,
* vehicles that never entered the network,
* mean trip duration and time loss of finished trips (tripinfo.xml),
* vehicles still unfinished or never inserted.

Usage::

    python -m pipeline.mmda_evaluate data/out/AM_x0.5_p0.3_s11
    python -m pipeline.mmda_evaluate data/out/AM_x0.5_p0.3_s*      # several seeds
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ORDER = ["fixed", "ue_corridor", "hive_corridor", "ue_reroute_corridor", "hive_reroute_corridor"]


def evaluate_run(run: Path) -> dict:
    import sumolib
    steps = list(sumolib.xml.parse(str(run / "summary.xml"), "step"))
    dt = float(steps[1].time) - float(steps[0].time) if len(steps) > 1 else 1.0
    on_road = sum(float(s.running) for s in steps) * dt / 3600.0
    waiting = sum(float(s.waiting) for s in steps) * dt / 3600.0
    veh_hours = on_road + waiting
    last = steps[-1]
    groups: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for t in sumolib.xml.parse(str(run / "tripinfo.xml"), "tripinfo"):
        g = "app" if t.id.startswith("app_") else "other"
        groups[g].append((float(t.duration), float(t.timeLoss)))
    loaded = int(float(last.loaded)) if last.loaded else None
    finished = sum(len(v) for v in groups.values())
    out = {"vehicle_hours": round(veh_hours, 1), "on_road_hours": round(on_road, 1),
           "waiting_to_enter_hours": round(waiting, 1), "never_entered": int(float(last.waiting)),
           "end_time": float(last.time), "loaded": loaded, "finished": finished,
           "unfinished": (loaded - finished) if loaded is not None else None}
    for g in ("app", "other"):
        v = groups.get(g, [])
        if v:
            out[f"{g}_trips"] = len(v)
            out[f"{g}_duration_s"] = round(statistics.mean(d for d, _ in v), 1)
            out[f"{g}_timeloss_s"] = round(statistics.mean(l for _, l in v), 1)
    allv = [x for v in groups.values() for x in v]
    if allv:
        out["duration_s"] = round(statistics.mean(d for d, _ in allv), 1)
        out["timeloss_s"] = round(statistics.mean(l for _, l in allv), 1)
    return out


def main() -> None:
    folders = [Path(p) for p in sys.argv[1:]]
    table: dict[str, list[dict]] = defaultdict(list)
    for f in folders:
        for sc in ORDER:
            from pipeline.mmda_batch import finished
            if finished(f / sc):
                r = evaluate_run(f / sc)
                table[sc].append(r)
                (f / sc / "mmda_eval.json").write_text(json.dumps(r, indent=2))
    keys = ["vehicle_hours", "unfinished", "duration_s", "timeloss_s", "app_timeloss_s", "other_timeloss_s"]
    print(f"{'scenario':24s}" + "".join(f"{k:>18s}" for k in keys) + f"{'runs':>6s}")
    for sc in ORDER:
        rs = table.get(sc)
        if not rs:
            continue
        row = []
        for k in keys:
            vals = [r[k] for r in rs if r.get(k) is not None]
            row.append(f"{statistics.mean(vals):18.1f}" if vals else f"{'-':>18s}")
        print(f"{sc:24s}" + "".join(row) + f"{len(rs):6d}")


if __name__ == "__main__":
    main()
