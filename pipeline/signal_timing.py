"""Signal timings sized to the counted demand (Webster's method).

MMDA did not provide signal plans, and the network's own plans are
netconvert's defaults: a 90 s cycle split evenly between phases. With the
counted volumes that gives España too little green; at Blumentritt it gets
about a quarter of the cycle while carrying most of the traffic, and the
corridor jams within half an hour.

This module times every signal from the demand that crosses it, the way a
traffic engineer would without field plans:

* flow per movement is read from a route file and converted to passenger
  car units (PCU);
* each green phase's critical flow ratio is y = max over approaches of
  (PCU/h served in that phase) / (lanes x saturation flow);
* Webster's optimum cycle C0 = (1.5 L + 5) / (1 - Y), bounded to
  [MIN_CYCLE, MAX_CYCLE], with green split in proportion to y.

Amber and all-red phases keep their durations; they make up the lost time
L. The output is a SUMO additional file of fixed-time programs.

Usage::

    python -m pipeline.signal_timing --routes data/demand/mmda_AM_lerma-lacson-blumentritt.rou.xml \
        --out data/demand/webster_AM.add.xml
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path

NET = Path("data/net/corridor.net.xml")

#: Passenger car equivalents. Car 1.0 by definition; the others are the
#: values commonly used for Philippine urban roads (motorcycle 0.5,
#: jeepney 1.5, bus 2.0, truck 2.5, tricycle 1.0). They are assumptions of
#: this model and are reported as such.
PCU = {"car": 1.0, "motorcycle": 0.5, "jeepney": 1.5, "bus": 2.0, "truck": 2.5, "tricycle": 1.0}
SATURATION = 1800.0          # PCU per hour of green per lane
MIN_CYCLE, MAX_CYCLE = 90.0, 150.0
MIN_GREEN = 7.0
#: ratio used when Y approaches 1: Webster's formula diverges there, and
#: the cycle is held at its maximum instead
Y_CAP = 0.9


def movement_flows(routes: Path, horizon: float) -> dict[tuple[str, str], float]:
    """PCU per hour on every consecutive edge pair used by the route file."""
    import sumolib
    flows: dict[tuple[str, str], float] = defaultdict(float)
    vtype_pcu: dict[str, float] = {}
    for vt in sumolib.xml.parse(str(routes), "vType"):
        vtype_pcu[vt.id] = PCU.get(vt.id, 1.0)
    for v in sumolib.xml.parse(str(routes), "vehicle"):
        w = vtype_pcu.get(v.type, 1.0) * 3600.0 / horizon
        edges = v.route[0].edges.split()
        for a, b in zip(edges, edges[1:]):
            flows[(a, b)] += w
    return flows


class _Phase:
    def __init__(self, duration: float, state: str) -> None:
        self.duration, self.state = duration, state


#: A permissive left turn ("g": turn when there is a gap in oncoming
#: traffic) carrying more than this many PCU/h gets its own protected
#: phase. At España-A.H. Lacson about 1,100 vehicles an hour turn left
#: from España southbound onto Lacson against about 1,700 oncoming; as a
#: permissive turn they wait in a through lane, block it, and the queue
#: reaches back up España. The count itself says the turn is served, so
#: the junction must give it time.
LEFT_PROTECT_PCU = 300.0
PROTECTED_LEFT_S = 10.0


def protect_lefts(phases: list[_Phase], links, turn, flows) -> tuple[list[_Phase], list[str]]:
    """Insert a leading protected phase for each heavy permissive left turn.

    The new phase runs just before the phase that served the turn
    permissively. In it, every movement from the turning approach that was
    green goes with priority and everything else stops; the following
    phase then continues the approach's through traffic, so no amber is
    needed between them. Its length is set later by Webster like any other.
    """
    out: list[_Phase] = []
    added: list[str] = []
    # a left that already has priority green in some phase is protected
    already = {i for ph in phases for i, c in enumerate(ph.state) if c == "G"}
    for ph in phases:
        heavy_edges = []
        for idx, ch in enumerate(ph.state):
            if ch == "g" and turn.get(idx) in ("l", "L") and idx in links and idx not in already:
                a, b, _n = links[idx]
                if flows.get((a, b), 0.0) >= LEFT_PROTECT_PCU and a not in heavy_edges and a not in added:
                    heavy_edges.append(a)
        for a in heavy_edges:
            st = "".join("G" if (i in links and links[i][0] == a and c in "Gg") else "r"
                         for i, c in enumerate(ph.state))
            out.append(_Phase(PROTECTED_LEFT_S, st))
            added.append(a)
        out.append(ph)
    return out, added


def webster(net, flows: dict[tuple[str, str], float]) -> tuple[str, dict]:
    """Return the additional-file text and a per-signal report."""
    lines = ["<additional>"]
    report = {}
    for tls in net.getTrafficLights():
        prog = next(iter(tls.getPrograms().values()))
        # link index -> (from edge, to edge, from-lane count)
        links: dict[int, tuple[str, str, int]] = {}
        turn: dict[int, str] = {}
        for in_lane, out_lane, idx in tls.getConnections():
            e_in, e_out = in_lane.getEdge(), out_lane.getEdge()
            links[idx] = (e_in.getID(), e_out.getID(), e_in.getLaneNumber())
            for c in e_in.getConnections(e_out):
                if c.getFromLane() == in_lane and c.getToLane() == out_lane:
                    turn[idx] = c.getDirection()
        phases, added = protect_lefts(
            [_Phase(p.duration, p.state) for p in prog.getPhases()], links, turn, flows)

        green = [i for i, p in enumerate(phases) if "y" not in p.state.lower() and any(c in "Gg" for c in p.state)]
        lost = sum(p.duration for i, p in enumerate(phases) if i not in green)
        # each movement is credited to the green phase that serves it with
        # priority (G) for longest, so a movement is counted once
        served: dict[tuple[str, str], int] = {}
        for idx, (a, b, _n) in links.items():
            best = None
            for i in green:
                st = phases[i].state
                if idx < len(st) and st[idx] in "Gg":
                    rank = (st[idx] == "G", phases[i].duration)
                    if best is None or rank > best[0]:
                        best = (rank, i)
            if best:
                served[(a, b)] = best[1]
        y = {}
        # lanes each movement may use (one link per lane), and lanes per approach
        move_lanes: dict[tuple[str, str], int] = defaultdict(int)
        for (a, b, n) in links.values():
            move_lanes[(a, b)] += 1
        for i in green:
            pairs = {(a, b) for (a, b, n) in links.values() if served.get((a, b)) == i}
            per_edge: dict[str, float] = defaultdict(float)
            lanes = {a: n for (a, b, n) in links.values()}
            for (a, b) in pairs:
                per_edge[a] += flows.get((a, b), 0.0)
            # an approach is critical either as a whole or through one
            # movement squeezed into few lanes (a left turn from one lane)
            by_edge = max((per_edge[a] / (lanes[a] * SATURATION) for a in per_edge), default=0.0)
            by_move = max((flows.get(m, 0.0) / (move_lanes[m] * SATURATION) for m in pairs), default=0.0)
            y[i] = max(by_edge, by_move)

        Y = sum(y.values())
        if Y <= 0:
            continue
        L = max(lost, 4.0 * len(green))
        cycle = MAX_CYCLE if Y >= Y_CAP else min(MAX_CYCLE, max(MIN_CYCLE, (1.5 * L + 5) / (1 - Y)))
        effective = cycle - lost
        # every phase gets its minimum, the remainder is split by y
        spare = max(0.0, effective - MIN_GREEN * len(green))
        durations = {i: MIN_GREEN + spare * (y[i] / Y) for i in green}
        lines.append(f'  <tlLogic id="{tls.getID()}" type="static" programID="webster" offset="0">')
        for i, p in enumerate(phases):
            d = durations.get(i, p.duration)
            lines.append(f'    <phase duration="{d:.0f}" state="{p.state}"/>')
        lines.append("  </tlLogic>")
        report[tls.getID()] = {"protected_left_from": added, "Y": round(Y, 3), "cycle": round(cycle), "green": [round(durations[i]) for i in green],
                               "default_green": [round(phases[i].duration) for i in green]}
    lines.append("</additional>")
    return "\n".join(lines) + "\n", report


def write(routes: Path, out: Path, horizon: float = 3600.0) -> dict:
    import json
    import sumolib
    net = sumolib.net.readNet(str(NET), withPrograms=True)
    text, report = webster(net, movement_flows(routes, horizon))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    out.with_suffix(".json").write_text(json.dumps(report, indent=2))
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--routes", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--horizon", type=float, default=3600.0)
    a = ap.parse_args()
    rep = write(a.routes, a.out, a.horizon)
    for k, v in rep.items():
        print(k[:40], v)


if __name__ == "__main__":
    main()
