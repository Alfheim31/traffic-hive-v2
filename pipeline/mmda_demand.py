"""Count-based demand for the España corridor, built from MMDA traffic counts.

The earlier demand drew 1,000 trips over 15 minutes with a guessed vehicle
mix. This module replaces the guess with what MMDA counted at three España
junctions (Lerma, A.H. Lacson, Blumentritt) and checks the result the way
traffic models are checked in practice, with the GEH statistic.

Steps
-----
1. ``turns``     : write each junction's counted turning movements as SUMO
                   edge relations (one file per vehicle class and period).
2. ``pool``      : build a pool of candidate routes: the 48 Hive corridors
                   plus shortest paths between random fringe edges.
3. ``sample``    : SUMO's routeSampler picks routes from the pool so that the
                   number of vehicles making each counted movement matches
                   the count, separately for each vehicle class.
4. ``validate``  : run the simulation, count what actually turned at each
                   junction, and report GEH per movement.

Calibration and hold-out: by default the demand is fitted to the Lerma and
A.H. Lacson counts and Blumentritt is held out, so the GEH there tests the
model rather than the fit.

Usage::

    python -m pipeline.mmda_demand turns
    python -m pipeline.mmda_demand pool
    python -m pipeline.mmda_demand sample --period AM --fit lerma,lacson
    python -m pipeline.mmda_demand validate --period AM
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

NET = Path("data/net/corridor.net.xml")
CORRIDORS = Path("data/net/corridors.json")
MMDA = Path("data/mmda")
OUT = Path("data/demand")

# --------------------------------------------------------------------------
# Counted movements -> network edges (from-edge, to-edge at the junction)
# --------------------------------------------------------------------------

#: File and movement map per junction. Leg letters follow data/mmda/README.md.
#: Two counted movements have no matching turn in the OSM network and are
#: left out: the N. Reyes U-turn at Lerma (1a, 14 vehicles in the AM peak)
#: and the S.H. Loyola-to-España right turn at Lacson (12, 0 in the AM peak).
JUNCTIONS: dict[str, dict] = {
    "lerma": {
        "file": "tmc_lerma_2024-11-13.csv",
        "moves": {
            "3a": ("675853988", "612628870"),     # N. Reyes -> España NE
            "3b": ("675853988", "7980917#0"),     # N. Reyes -> P. Paredes
            "8": ("123326750#0", "612628870"),    # Quezon Blvd/Lerma -> España NE
            "9": ("123326750#0", "97073858#0"),   # Quezon Blvd/Lerma -> N. Reyes
            "10": ("612628869", "97073858#0"),    # España SW -> N. Reyes
            "11": ("1240191262", "5032435#0"),    # España SW -> Lerma/Quezon Blvd
        },
    },
    "lacson": {
        "file": "tmc_lacson_2023-10-23.csv",
        "moves": {
            "1": ("1213013683#0", "123906711#0"),   # España NE through
            "2": ("1213013683#0", "121541531#0"),   # España NE -> Lacson SE
            "4": ("122607102#0", "121541531#0"),    # España SW -> Lacson SE (left)
            "5": ("122607102#0", "122607101#0"),    # España SW through
            "6": ("122607102#0", "123906709#0"),    # España SW -> Lacson NW
            "8": ("421941515#0", "121541531#0"),    # Lacson SE-bound through
            "9": ("421941515#0", "122607101#0"),    # Lacson -> España SW
            "10": ("245247386#0", "123906709#0"),   # Lacson NW-bound through
        },
    },
    "blumentritt": {
        "file": "tmc_blumentritt_2023-05-25.csv",
        "moves": {
            "2": ("1109178109", "916529155#0"),      # España NE through
            "3": ("1109178109", "713606281#0"),      # España NE -> Blumentritt SE
            "5": ("1035321073#1", "82698617"),       # España SW through
            "6": ("1035321073#1", "-846779433"),     # España SW -> NW side
            "8": ("123326100", "713606281#0"),       # NW side through
            "9": ("123326100", "82698617"),          # NW side -> España SW
            "11": ("713606283#11", "-846779433"),    # Blumentritt NW-bound through
            "12": ("713606283#11", "916529155#0"),   # Blumentritt -> España NE
            "10a": ("713606283#11", "713606281#0"),  # U-turn on Blumentritt
        },
    },
}

#: MMDA classes grouped into the vehicle types the simulation models.
CLASSES: dict[str, list[str]] = {
    "car": ["car", "taxi", "uv"],
    "motorcycle": ["mc"],
    "jeepney": ["puj"],
    "bus": ["bus"],
    "truck": ["truck", "trailer"],
    "tricycle": ["tricycle"],
}

#: Vehicle types. Car, jeepney and motorcycle keep the parameters used
#: before; bus, truck and tricycle are new because the counts show them.
#: Driver behaviour common to every type, calibrated on España (see
#: docs/calibration.md): shorter reaction time and gaps than SUMO's
#: defaults, assertive lane changing, drivers who accept small gaps at
#: unsignalised turns and keep going just after the light turns red. With
#: SUMO's defaults España southbound carried at most about 2,300 vehicles
#: an hour; with these and motorcycles sharing lanes it carries about
#: 3,200. Drivers do not enter a junction box they cannot leave: letting
#: them (jmIgnoreKeepClearTime) locked España-Lacson solid above half the
#: counted peak, with vehicles from four directions stopped inside it.
DRIVER = ('tau="0.6" impatience="1" jmTimegapMinor="0.3" jmDriveAfterRedTime="1" '
          'lcSublane="2" lcPushy="0.5"')

#: Vehicle types. Motorcycles and tricycles are given real widths so that,
#: with SUMO's sublane model (run with --lateral-resolution 0.8), they share
#: lanes and filter between cars as they do on España.
VTYPES = f"""\
  <vType id="car" vClass="passenger" accel="2.6" decel="4.5" sigma="0.5" length="4.6" minGap="1.0" maxSpeed="27.8" carFollowModel="Krauss" {DRIVER}/>
  <vType id="jeepney" vClass="bus" accel="1.6" decel="4.0" sigma="0.7" length="7.0" minGap="1.25" maxSpeed="19.4" carFollowModel="Krauss" {DRIVER}/>
  <vType id="motorcycle" vClass="motorcycle" accel="3.5" decel="5.5" sigma="0.8" length="2.2" width="0.8" minGap="0.5" minGapLat="0.3" maxSpeed="25.0" carFollowModel="Krauss" latAlignment="arbitrary" {DRIVER}/>
  <vType id="bus" vClass="bus" accel="1.2" decel="4.0" sigma="0.5" length="12.0" minGap="1.25" maxSpeed="19.4" carFollowModel="Krauss" {DRIVER}/>
  <vType id="truck" vClass="truck" accel="1.0" decel="4.0" sigma="0.5" length="10.0" minGap="1.25" maxSpeed="16.7" carFollowModel="Krauss" {DRIVER}/>
  <vType id="tricycle" vClass="motorcycle" accel="1.5" decel="4.0" sigma="0.7" length="2.8" width="1.4" minGap="0.5" minGapLat="0.3" maxSpeed="11.1" carFollowModel="Krauss" latAlignment="arbitrary" {DRIVER}/>
"""

#: SUMO options the calibrated vehicle types need.
SUMO_OPTIONS = ["--step-length", "0.5", "--lateral-resolution", "0.8"]

#: Weight routeSampler gives to using fewer vehicles. Without it a vehicle
#: that passes both Lerma and Lacson is as likely to be two vehicles, one
#: per count, and demand on the corridor doubles.
MINIMIZE = 0.9

PERIODS = {"AM": "AM", "PM": "PM", "DAY": "06-20"}


def sumo_tools() -> Path:
    import sumo
    return Path(os.path.dirname(sumo.__file__)) / "tools"


def load_counts(period: str) -> dict[str, dict[str, dict[str, int]]]:
    """counts[junction][movement][class] for one period (AM, PM or DAY).

    DAY counts cover 06:00-20:00 and are divided by 14 to give a mean hour.
    """
    tag = PERIODS[period]
    out: dict[str, dict[str, dict[str, int]]] = {}
    for j, spec in JUNCTIONS.items():
        out[j] = {}
        with (MMDA / spec["file"]).open() as fh:
            for row in csv.DictReader(fh):
                if not row["period"].startswith(tag) or row["flow"] not in spec["moves"]:
                    continue
                scale = 1 / 14 if period == "DAY" else 1.0
                out[j][row["flow"]] = {
                    cls: round(sum(int(row[c]) for c in cols) * scale) for cls, cols in CLASSES.items()
                }
    return out


# --------------------------------------------------------------------------
# 1. Turn-count files
# --------------------------------------------------------------------------

#: Signal at each counted junction; every turn it controls that MMDA did not
#: count is a turn nobody made during the count.
JUNCTION_TLS = {"lerma": "cluster_1124655504", "lacson": "cluster_104977310", "blumentritt": "cluster_130167616"}
_UNCOUNTED: dict[str, list[tuple[str, str]]] = {}


def uncounted_turns(junction: str) -> list[tuple[str, str]]:
    """Turns possible in the network at a counted junction but absent from the count.

    MMDA's sheets list every movement observed, so a turn missing from the
    sheet carried no traffic. Without pinning these to zero, routeSampler
    is free to send traffic through them (it sent enough left turns from
    Blumentritt onto España to earn a protected phase), which takes green
    time from the movements that were counted.
    """
    if junction not in _UNCOUNTED:
        import sumolib
        net = sumolib.net.readNet(str(NET), withPrograms=True)
        tls = next(t for t in net.getTrafficLights() if t.getID().startswith(JUNCTION_TLS[junction]))
        counted = set(JUNCTIONS[junction]["moves"].values())
        pairs = {(i.getEdge().getID(), o.getEdge().getID()) for i, o, _ in tls.getConnections()}
        _UNCOUNTED[junction] = sorted(pairs - counted)
    return _UNCOUNTED[junction]


def write_turns(period: str, junctions: list[str], horizon: int, work: Path = OUT) -> dict[str, Path]:
    """One edgeRelation file per vehicle class, for the junctions listed."""
    counts = load_counts(period)
    work.mkdir(parents=True, exist_ok=True)
    paths = {}
    for cls in CLASSES:
        p = work / f"turns_{period}_{cls}_{'-'.join(junctions)}.xml"
        with p.open("w") as fh:
            fh.write(f'<data>\n  <interval id="{period}" begin="0" end="{horizon}">\n')
            for j in junctions:
                for mv, (a, b) in JUNCTIONS[j]["moves"].items():
                    n = counts[j].get(mv, {}).get(cls, 0)
                    fh.write(f'    <edgeRelation from="{a}" to="{b}" count="{n}"/>  <!-- {j} {mv} -->\n')
                for a, b in uncounted_turns(j):
                    fh.write(f'    <edgeRelation from="{a}" to="{b}" count="0"/>  <!-- {j} not counted -->\n')
            fh.write("  </interval>\n</data>\n")
        paths[cls] = p
    return paths


# --------------------------------------------------------------------------
# 2. Route pool
# --------------------------------------------------------------------------

def build_pool(n_trips: int, seed: int) -> Path:
    """Candidate routes: the Hive corridors plus random fringe-to-fringe paths.

    Random trips are routed with duarouter (shortest free-flow path). Only
    routes that use at least one counted movement are useful to the sampler,
    which drops the rest itself.
    """
    OUT.mkdir(parents=True, exist_ok=True)
    tools = sumo_tools()
    rnd = OUT / "pool_random.rou.xml"
    subprocess.run([
        sys.executable, str(tools / "randomTrips.py"), "-n", str(NET), "-r", str(rnd),
        "-b", "0", "-e", str(n_trips), "-p", "1", "--fringe-factor", "5",
        "--seed", str(seed), "--validate", "--remove-loops",
        "--vclass", "passenger", "--min-distance", "300",
    ], check=True, capture_output=True)

    routes: set[tuple[str, ...]] = set()
    import sumolib
    net = sumolib.net.readNet(str(NET))
    ends = set(_endpoints(net))
    for v in sumolib.xml.parse_fast(str(rnd), "route", ["edges"]):
        r = tuple(v.edges.split())
        if r[0] in ends and r[-1] in ends:
            routes.add(r)
    data = json.loads(CORRIDORS.read_text())
    for g in data.get("groups") or [data]:
        for c in g["corridors"]:
            routes.add(tuple(c["edges"]))
    routes |= _via_routes(per_move=150, seed=seed)
    before = len(routes)
    routes = _plausible(net, routes)
    print(f"kept {len(routes)} of {before} routes within {MAX_DETOUR:g}x the shortest path")

    pool = OUT / "pool.rou.xml"
    with pool.open("w") as fh:
        fh.write("<routes>\n")
        for i, r in enumerate(sorted(routes)):
            fh.write(f'  <route id="p{i}" edges="{" ".join(r)}"/>\n')
        fh.write("</routes>\n")
    print(f"route pool: {len(routes)} distinct routes -> {pool}")
    return pool


#: Road classes a trip may start or end on. Trips are counted on arterials;
#: letting the sampler start thousands of them on a residential street
#: (which it otherwise does, because that is where random paths begin)
#: blocks the street within minutes and the demand never enters.
ENDPOINT_TYPES = {"highway.motorway", "highway.trunk", "highway.primary", "highway.secondary",
                  "highway.tertiary", "highway.primary_link", "highway.secondary_link"}
MIN_ENDPOINT_LENGTH = 80.0


#: A route longer than this multiple of the shortest path between its ends
#: is dropped. Without the limit, routeSampler (asked to use few vehicles)
#: favours absurd loops that pass all three counted junctions, so one
#: vehicle covers several counts: the median sampled route was 1.8x its
#: shortest path, a tenth were 7x, and the network jammed under traffic
#: that no driver would generate.
MAX_DETOUR = 1.25


def _plausible(net, routes: set[tuple[str, ...]]) -> set[tuple[str, ...]]:
    shortest: dict[tuple[str, str], float | None] = {}
    keep = set()
    for r in routes:
        key = (r[0], r[-1])
        if key not in shortest:
            p, _ = net.getShortestPath(net.getEdge(r[0]), net.getEdge(r[-1]), vClass="passenger")
            shortest[key] = sum(e.getLength() for e in p) if p else None
        ref = shortest[key]
        length = sum(net.getEdge(e).getLength() for e in r)
        if ref and length <= MAX_DETOUR * ref:
            keep.add(r)
    return keep


def _endpoints(net) -> list[str]:
    """Edges where a trip may begin or end: arterials long enough to insert on."""
    return [e.getID() for e in net.getEdges()
            if e.getFunction() == "" and e.getType() in ENDPOINT_TYPES and e.allows("passenger")
            and e.getLength() >= MIN_ENDPOINT_LENGTH]


def _via_routes(per_move: int, seed: int) -> set[tuple[str, ...]]:
    """Plausible routes forced through each counted movement.

    Shortest paths between random endpoints almost never make some of the
    counted turns (the right turn from Lerma into N. Reyes, say), so the
    sampler would have nothing to match those counts with. For every
    movement this finds every endpoint that can reach its from-edge and
    every endpoint reachable from its to-edge, then keeps pairs whose
    combined path is within MAX_DETOUR of their own shortest path: routes
    a driver would actually take through that turn.
    """
    import sumolib
    net = sumolib.net.readNet(str(NET))
    rng = random.Random(seed)
    ends = [net.getEdge(e) for e in _endpoints(net)]
    length = lambda path: sum(e.getLength() for e in path)
    direct: dict[tuple[str, str], float | None] = {}

    def shortest(s, d) -> float | None:
        key = (s.getID(), d.getID())
        if key not in direct:
            p, _ = net.getShortestPath(s, d, vClass="passenger")
            direct[key] = length(p) if p else None
        return direct[key]

    out: set[tuple[str, ...]] = set()
    for spec in JUNCTIONS.values():
        for a, b in spec["moves"].values():
            ea, eb = net.getEdge(a), net.getEdge(b)
            into = {}
            for s in ends:
                p, _ = net.getShortestPath(s, ea, vClass="passenger")
                if p:
                    into[s.getID()] = p
            outof = {}
            for d in ends:
                p, _ = net.getShortestPath(eb, d, vClass="passenger")
                if p:
                    outof[d.getID()] = p
            pairs = [(s, d) for s in into for d in outof if s != d]
            rng.shuffle(pairs)
            got = 0
            for s, d in pairs:
                if got >= per_move:
                    break
                r = [e.getID() for e in into[s]] + [e.getID() for e in outof[d]]
                if len(set(r)) != len(r):      # no loops
                    continue
                ref = shortest(net.getEdge(s), net.getEdge(d))
                if ref and length(into[s]) + length(outof[d]) <= MAX_DETOUR * ref:
                    out.add(tuple(r))
                    got += 1
    return out


# --------------------------------------------------------------------------
# 3. Sampling
# --------------------------------------------------------------------------

def _allowed(net, edges: list[str], vclass: str) -> bool:
    return all(net.getEdge(e).allows(vclass) for e in edges)


def sample(period: str, fit: list[str], horizon: int, seed: int, scale: float = 1.0,
           out_path: Path | None = None) -> Path:
    """Run routeSampler once per vehicle class and merge the results.

    Each class gets its own pool, restricted to routes its vClass may use,
    so a truck is never given a route through a street closed to trucks.
    ``scale`` multiplies every count (demand growth or sensitivity runs).
    """
    import sumolib
    net = sumolib.net.readNet(str(NET))
    vclass_of = {"car": "passenger", "motorcycle": "motorcycle", "jeepney": "bus",
                 "bus": "bus", "truck": "truck", "tricycle": "motorcycle"}
    pool = [(r.id, r.edges.split()) for r in sumolib.xml.parse_fast(str(OUT / "pool.rou.xml"), "route", ["id", "edges"])]
    # intermediate files go in their own folder so several samples can run at once
    import tempfile
    OUT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="sample_", dir=OUT))
    turns = write_turns(period, fit, horizon, work)
    if scale != 1.0:
        for p in turns.values():
            txt = p.read_text()
            import re
            p.write_text(re.sub(r'count="(\d+)"', lambda m: f'count="{round(int(m.group(1)) * scale)}"', txt))

    tools = sumo_tools()
    vehicles: list[tuple[float, str, str, str]] = []
    for cls, tfile in turns.items():
        cpool = work / f"pool_{cls}.rou.xml"
        with cpool.open("w") as fh:
            fh.write("<routes>\n")
            for rid, edges in pool:
                if _allowed(net, edges, vclass_of[cls]):
                    fh.write(f'  <route id="{rid}" edges="{" ".join(edges)}"/>\n')
            fh.write("</routes>\n")
        out = work / f"sampled_{period}_{cls}.rou.xml"
        res = subprocess.run([
            sys.executable, str(tools / "routeSampler.py"), "-r", str(cpool), "-t", str(tfile),
            "-o", str(out), "--seed", str(seed), "--optimize", "full", "--min-count", "1", "--minimize-vehicles", str(MINIMIZE),
            "-b", "0", "-e", str(horizon), "--prefix", f"{cls}_",
        ], capture_output=True, text=True)
        if res.returncode != 0:
            raise SystemExit(f"routeSampler failed for {cls}:\n{res.stderr[-2000:]}")
        for veh in sumolib.xml.parse(str(out), "vehicle"):
            edges = veh.route[0].edges
            vehicles.append((float(veh.depart), veh.id, cls, edges))

    rng = random.Random(seed)
    # routeSampler spreads departures uniformly over the interval; keep that
    # (a counted peak hour is already the peak) but jitter ties
    vehicles.sort(key=lambda v: (v[0], rng.random()))
    tag = f"{period}_{'-'.join(fit)}" + (f"_x{scale:g}" if scale != 1.0 else "")
    path = out_path or OUT / f"mmda_{tag}.rou.xml"
    with path.open("w") as fh:
        fh.write("<routes>\n" + VTYPES)
        for depart, vid, cls, edges in vehicles:
            fh.write(f'  <vehicle id="{vid}" type="{cls}" depart="{depart:.1f}" departLane="best" departSpeed="max">\n'
                     f'    <route edges="{edges}"/>\n  </vehicle>\n')
        fh.write("</routes>\n")
    mix = defaultdict(int)
    for v in vehicles:
        mix[v[2]] += 1
    print(f"wrote {path}: {len(vehicles)} vehicles " + ", ".join(f"{k} {n}" for k, n in sorted(mix.items())))
    import shutil
    shutil.rmtree(work, ignore_errors=True)
    return path


# --------------------------------------------------------------------------
# 4. Validation
# --------------------------------------------------------------------------

def geh(model: float, obs: float) -> float:
    """GEH statistic for hourly flows: sqrt(2 (M - C)^2 / (M + C))."""
    return 0.0 if model + obs == 0 else math.sqrt(2 * (model - obs) ** 2 / (model + obs))


def simulate_counts(routes: Path, horizon: int, seed: int, extra: list[str] | None = None,
                    teleport: int = 300) -> dict:
    """Run SUMO for the counting hour and count each counted movement.

    Uses SUMO's own route output with per-edge exit times, so short edges
    (some are under a metre long) are counted as reliably as long ones. A
    movement a -> b counts if the vehicle left edge a within the hour; a
    vehicle still queued on a when the hour ends is not counted, as in a
    real count. Also returns how many vehicles were still waiting to enter
    the network, which shows when the network cannot take the demand.
    """
    import sumolib
    pairs = {mv for spec in JUNCTIONS.values() for mv in spec["moves"].values()}
    import tempfile
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="validate_", dir=OUT))   # one per run, so runs can go in parallel
    vr, summ = tmp / "vehroutes.xml", tmp / "summary.xml"
    cmd = ["sumo", "-n", str(NET), "-r", str(routes), "--seed", str(seed), "--no-step-log", "true",
           "--no-warnings", "true", "--time-to-teleport", str(teleport), "--ignore-route-errors", "true",
           "--end", str(horizon), "--vehroute-output", str(vr), "--vehroute-output.exit-times", "true",
           "--vehroute-output.write-unfinished", "true", "--summary-output", str(summ)] + (extra or [])
    subprocess.run(cmd, check=True)
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for v in sumolib.xml.parse(str(vr), "vehicle"):
        r = v.route[-1] if isinstance(v.route, list) else v.route
        edges = r.edges.split()
        exits = (r.exitTimes or "").split()
        for i, (a, b) in enumerate(zip(edges, edges[1:])):
            if (a, b) in pairs and i < len(exits) and float(exits[i]) <= horizon:
                counts[(a, b)] += 1
    last = list(sumolib.xml.parse(str(summ), "step"))[-1]
    stats = {k: float(getattr(last, k)) for k in ("inserted", "running", "waiting", "ended", "meanTravelTime") if getattr(last, k, None) is not None}
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    return {"counts": counts, "stats": stats}


def validate(period: str, routes: Path, horizon: int, seed: int, fit: list[str], report: Path,
             scale: float = 1.0, teleport: int = 300) -> dict:
    """Simulate the counting hour and compare with the counts (times ``scale``).

    Signals are timed for this demand first (pipeline.signal_timing), and
    the run uses the calibrated SUMO options.
    """
    from pipeline import signal_timing
    signals = routes.with_name(routes.stem.replace(".rou", "") + ".signals.add.xml")
    signal_timing.write(routes, signals, horizon)
    obs = load_counts(period)
    if scale != 1.0:
        obs = {j: {m: {c: n * scale for c, n in cl.items()} for m, cl in mv.items()} for j, mv in obs.items()}
    res = simulate_counts(routes, horizon, seed, SUMO_OPTIONS + ["-a", str(signals)], teleport)
    sim, stats = res["counts"], res["stats"]
    rows = []
    for j, spec in JUNCTIONS.items():
        for mv, pair in spec["moves"].items():
            o = sum(obs[j].get(mv, {}).values())
            m = sim.get(pair, 0)
            o = round(o)
            rows.append({"junction": j, "movement": mv, "observed": o, "simulated": m,
                         "geh": round(geh(m, o), 2), "role": "fit" if j in fit else "hold-out"})
    summary = {}
    for role in ("fit", "hold-out"):
        sel = [r for r in rows if r["role"] == role]
        if sel:
            summary[role] = {
                "movements": len(sel),
                "share_geh_below_5": round(sum(r["geh"] < 5 for r in sel) / len(sel), 3),
                "mean_geh": round(sum(r["geh"] for r in sel) / len(sel), 2),
                "observed_total": sum(r["observed"] for r in sel),
                "simulated_total": sum(r["simulated"] for r in sel),
            }
    result = {"period": period, "demand_scale": scale, "teleport_s": teleport, "routes": str(routes), "seed": seed, "network_state_at_end": stats,
              "summary": summary, "movements": rows}
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(result, indent=2))
    for r in rows:
        print(f"{r['junction']:12s} {r['movement']:>4s}  obs {r['observed']:5d}  sim {r['simulated']:5d}  GEH {r['geh']:5.2f}  {r['role']}")
    print(json.dumps({"end_of_hour": stats, **summary}, indent=2))
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["turns", "pool", "sample", "validate"])
    ap.add_argument("--period", default="AM", choices=list(PERIODS))
    ap.add_argument("--fit", default="lerma,lacson", help="junctions the demand is fitted to")
    ap.add_argument("--horizon", type=int, default=3600)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--pool-trips", type=int, default=30000)
    ap.add_argument("--routes", type=Path)
    ap.add_argument("--teleport", type=int, default=300, help="gridlock release time in seconds")
    args = ap.parse_args()
    fit = args.fit.split(",")
    if args.step == "turns":
        for p in write_turns(args.period, list(JUNCTIONS), args.horizon).values():
            print(p)
    elif args.step == "pool":
        build_pool(args.pool_trips, args.seed)
    elif args.step == "sample":
        sample(args.period, fit, args.horizon, args.seed, args.scale)
    else:
        tag = f"{args.period}_{'-'.join(fit)}" + (f"_x{args.scale:g}" if args.scale != 1.0 else "")
        routes = args.routes or OUT / f"mmda_{tag}.rou.xml"
        name = tag + (f"_tp{args.teleport}" if args.teleport != 300 else "")
        validate(args.period, routes, args.horizon, args.seed, fit, Path(f"data/out/validation_{name}.json"),
                 args.scale, args.teleport)


if __name__ == "__main__":
    main()
