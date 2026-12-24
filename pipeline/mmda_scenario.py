"""Experiment inputs built on the MMDA-calibrated demand.

The earlier experiments sent 1,000 synthetic trips between 16 fixed
origin-destination pairs, every one of them routed by the app. Here the
traffic is the calibrated España demand (pipeline.mmda_demand) and only a
share of it uses the app:

* jeepneys, buses, trucks and tricycles keep their sampled routes (they
  follow fixed routes or would not use a navigation app);
* of the cars, taxis, UVs and motorcycles, a fraction ``penetration`` are
  app users. Their vehicle ids start with ``app_``; the routing
  controllers assign only those, so everyone else drives the route the
  counts implied;
* each app user's alternatives are corridors discovered between its own
  origin and destination (pipeline.corridors), one corridor set per pair.

``level`` is the share of the counted peak hour simulated. The model
reproduces the counts robustly up to 0.5 (all 23 movements within GEH 5
over three seeds) and partly at 0.6; see docs/calibration.md.

Usage::

    python -m pipeline.mmda_scenario --period AM --level 0.5 --penetration 0.3 --seed 11
"""

from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path

from pipeline import corridors, mmda_demand, signal_timing

FIT = ["lerma", "lacson", "blumentritt"]
APP_CLASSES = ("car", "motorcycle")
OUT = Path("data/demand/scenario")
#: Search-cost factor on residential streets when finding an app user's
#: alternatives (pipeline.corridors.discover). Without it the second and
#: third corridors ran 30-50% along residential streets.
MINOR_PENALTY = 3.0


def build(period: str, level: float, penetration: float, seed: int, k: int = 3) -> dict[str, Path]:
    """Write routes, corridor sets and signal plans for one experiment."""
    import sumolib

    tag = f"{period}_x{level:g}_p{penetration:g}_s{seed}"
    out = OUT / tag
    paths = {"routes": out / "demand.rou.xml", "corridors": out / "corridors.json",
             "signals": out / "signals.add.xml", "dir": out}
    if (out / "meta.json").exists():
        # built already (same inputs give the same files), e.g. by the
        # first of several scenarios run on this seed
        return paths
    out.mkdir(parents=True, exist_ok=True)

    # demand for this level (sampled with the run's seed, so seeds differ in
    # which routes carry the counts, not only in driver randomness)
    base = mmda_demand.sample(period, FIT, 3600, seed, level, out_path=out / "sampled.rou.xml")
    net = sumolib.net.readNet(str(mmda_demand.NET))
    rng = random.Random(seed * 7919)

    text = base.read_text()
    vehicles = list(sumolib.xml.parse(str(base), "vehicle"))
    app_ods: set[tuple[str, str]] = set()
    renamed: dict[str, str] = {}
    for v in vehicles:
        if v.type in APP_CLASSES and rng.random() < penetration:
            renamed[v.id] = "app_" + v.id
            e = v.route[0].edges.split()
            app_ods.add((e[0], e[-1]))
    routes = out / "demand.rou.xml"
    routes.write_text(re.sub(r'<vehicle id="([^"]+)"',
                             lambda m: f'<vehicle id="{renamed.get(m.group(1), m.group(1))}"', text))

    groups = []
    for o, d in sorted(app_ods):
        g = corridors.discover(mmda_demand.NET, k, o, d, _net=net, minor_penalty=MINOR_PENALTY)
        if g["count"] >= 1:
            groups.append(g)
    cpath = out / "corridors.json"
    cpath.write_text(json.dumps({
        "destination": groups[0]["destination"], "origins": [g["origin"] for g in groups],
        "groups": groups, "origin": groups[0]["origin"], "count": groups[0]["count"],
        "corridors": groups[0]["corridors"], "app_only": True,
    }, indent=1))

    signals = out / "signals.add.xml"
    signal_timing.write(base, signals, 3600)

    n_app = len(renamed)
    meta = {"period": period, "level": level, "penetration": penetration, "seed": seed,
            "vehicles": len(vehicles), "app_users": n_app, "od_pairs": len(groups)}
    (out / "meta.json").write_text(json.dumps(meta, indent=2))
    print(f"{tag}: {len(vehicles)} vehicles, {n_app} app users over {len(groups)} OD pairs -> {out}")
    return paths


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--period", default="AM", choices=["AM", "PM"])
    ap.add_argument("--level", type=float, default=0.5)
    ap.add_argument("--penetration", type=float, default=0.3)
    ap.add_argument("--seed", type=int, default=11)
    a = ap.parse_args()
    build(a.period, a.level, a.penetration, a.seed)


if __name__ == "__main__":
    main()
