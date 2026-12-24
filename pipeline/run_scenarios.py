"""Generate demand and run headless SUMO scenarios for Traffic Hive.

Each scenario differs only in the *rule* applied, never in the network,
demand, or seed. That isolation is what makes the comparison defensible:
any difference in the output metrics is attributable to the rule alone.

Scenarios
---------
fixed       static signal timing, shortest-path routing (naive baseline)
actuated    gap-based actuated signals, shortest-path routing
ue          actuated signals, greedy per-vehicle rerouting (user equilibrium,
            i.e. what commercial navigation apps do)
hive        actuated signals, HPDM softmax route assignment

Usage:
    python -m pipeline.run_scenarios --scenario hive --vehicles 1000
    python -m pipeline.run_scenarios --all --vehicles 1000
"""

from __future__ import annotations

import argparse
import json
import math
import random
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

NET = Path("data/net/corridor.net.xml")
OUT = Path("data/out")


@dataclass(frozen=True)
class Scenario:
    """A single experimental condition."""

    name: str
    tls_type: str  # "static" | "actuated"
    routing: str  # "shortest" | "ue" | "hpdm"
    label: str
    eta: float = 0.03  # HPDM softmax sharpness; see findings, eta=0.03
    reroute_period: int = 30  # seconds between routing decisions
    # "travel_time" reproduces Stochastic User Equilibrium; "marginal" is the
    # System Optimum rule. See RoutingController._route_cost for the
    # derivation of why these differ by a factor of (n+1) on the BPR term.
    cost_basis: str = "travel_time"
    # Fairness tolerance. When set, candidate routes costing more than
    # (1 + epsilon) times the cheapest candidate are discarded before the
    # softmax draw. None disables the constraint.
    epsilon: float | None = None


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in [
        Scenario("fixed", "static", "shortest", "Fixed-time"),
        Scenario("actuated", "actuated", "shortest", "Actuated"),
        Scenario("ue", "actuated", "ue", "User equilibrium"),
        Scenario(
            "hive",
            "actuated",
            "hpdm",
            "Traffic Hive (HPDM)",
            cost_basis="marginal",
            epsilon=0.25,
        ),
        # Ablation: HPDM without the marginal-cost correction, i.e. softmax
        # over plain travel time. Retained to demonstrate that this
        # degenerates to Stochastic User Equilibrium.
        Scenario("hive_sue", "actuated", "hpdm", "HPDM (travel-time cost)"),
        # Corridor-level assignment. Routes are precomputed by
        # pipeline.corridors, so assignment is a softmax over K numbers
        # rather than a shortest-path search per vehicle. This is both the
        # formulation the manuscript describes and the reason ten thousand
        # vehicles is tractable.
        Scenario(
            "hive_corridor",
            "actuated",
            "corridor",
            "Traffic Hive (corridor)",
            cost_basis="marginal",
            epsilon=0.25,
            reroute_period=10,
        ),
        # Learned corridor assignment: 16 OD-pair agents trained with MAPPO
        # (pipeline.marl). Same corridors and decision epoch as the rules
        # above; the split is chosen by the trained policy instead of a
        # formula. Needs models/marl_policy.npz.
        Scenario(
            "marl_corridor",
            "actuated",
            "corridor_marl",
            "Traffic Hive (MARL)",
            reroute_period=10,
        ),
        # Residual MARL: the Traffic Hive rule assigns every vehicle, and the
        # trained agents adjust its corridor prices each epoch. With no
        # adjustment it is exactly hive_corridor. Needs
        # models/marl_residual_policy.npz (python -m pipeline.marl train --mode residual).
        Scenario(
            "hive_marl_corridor",
            "actuated",
            "corridor_hive_marl",
            "Traffic Hive + MARL",
            reroute_period=10,
        ),
        # Traffic Hive with damped en-route reassignment: departures are
        # assigned exactly as hive_corridor, and vehicles already driving
        # are reconsidered when their remaining route degrades (an incident
        # or a queue ahead). See HiveRerouteController.
        Scenario(
            "hive_reroute_corridor",
            "actuated",
            "corridor_reroute",
            "Traffic Hive (live rerouting)",
            cost_basis="marginal",
            epsilon=0.25,
            reroute_period=10,
        ),
        # Baseline for the above: selfish departure choice plus the same
        # en-route rerouting, so a degraded vehicle is sent to its currently
        # fastest route (navigation-app behaviour). The two differ only in
        # how departing vehicles are assigned.
        Scenario(
            "ue_reroute_corridor",
            "actuated",
            "corridor_ue_reroute",
            "User equilibrium (live rerouting)",
            cost_basis="travel_time",
            reroute_period=10,
        ),
        Scenario(
            "ue_corridor",
            "actuated",
            "corridor_ue",
            "User equilibrium (corridor)",
            cost_basis="travel_time",
            reroute_period=10,
        ),
    ]
}


# --------------------------------------------------------------------------
# Demand
# --------------------------------------------------------------------------

def _write_routes(out_path: Path, trips, rng) -> None:
    """Write a .rou.xml with a Metro Manila vehicle mix.

    The composition matters: a fleet of uniform passenger cars would not
    reproduce the acceleration and gap behaviour that shapes queueing on
    these roads, and would be the first thing a reviewer questioned.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<routes>\n')
        fh.write(
            '  <vType id="car" vClass="passenger" accel="2.6" decel="4.5" '
            'sigma="0.5" length="4.6" minGap="2.0" maxSpeed="27.8" '
            'carFollowModel="Krauss"/>\n'
        )
        fh.write(
            '  <vType id="jeepney" vClass="bus" accel="1.6" decel="4.0" '
            'sigma="0.7" length="7.0" minGap="2.5" maxSpeed="19.4" '
            'carFollowModel="Krauss"/>\n'
        )
        fh.write(
            '  <vType id="motorcycle" vClass="motorcycle" accel="3.5" decel="5.5" '
            'sigma="0.8" length="2.2" minGap="1.0" maxSpeed="25.0" '
            'carFollowModel="Krauss" latAlignment="arbitrary"/>\n'
        )
        for i, (depart, src, dst) in enumerate(trips):
            # Mix reflects Metro Manila composition rather than pure passenger
            roll = rng.random()
            vtype = "motorcycle" if roll < 0.32 else ("jeepney" if roll < 0.44 else "car")
            fh.write(
                f'  <trip id="v{i}" type="{vtype}" depart="{depart:.2f}" '
                f'from="{src}" to="{dst}"/>\n'
            )
        fh.write("</routes>\n")



def generate_demand(
    net_path: Path,
    out_path: Path,
    n_vehicles: int,
    horizon: int,
    seed: int,
    od: tuple[str, str] | None = None,
) -> None:
    """Write a .rou.xml with `n_vehicles` trips over `horizon` seconds.

    Departure times are drawn from a peaked profile rather than uniformly,
    so the run exhibits the rush-hour surge the evaluation is about. Origins
    and destinations are sampled from fringe edges to force trips that
    traverse the corridor rather than terminating inside it.
    """
    import sumolib

    rng = random.Random(seed)
    net = sumolib.net.readNet(str(net_path))

    fringe = [
        e for e in net.getEdges()
        if e.allows("passenger") and (len(e.getIncoming()) == 0 or len(e.getOutgoing()) == 0)
    ]
    if len(fringe) < 2:
        fringe = [e for e in net.getEdges() if e.allows("passenger")]

    sources = [e for e in fringe if e.getOutgoing()]
    sinks = [e for e in fringe if e.getIncoming()]

    def peaked_depart() -> float:
        """Triangular profile peaking at 40% through the horizon."""
        return min(horizon - 1, max(0.0, rng.triangular(0, horizon, horizon * 0.4)))

    # Real OSM extracts are not strongly connected: one-way streets, clipped
    # boundaries and stranded fragments mean many origin-destination pairs
    # have no legal path. Validate each pair before writing it, and cache the
    # verdict so the routing cost stays proportional to the number of distinct
    # pairs rather than the number of vehicles.
    routable: dict[tuple[str, str], bool] = {}

    def is_routable(src, dst) -> bool:
        key = (src.getID(), dst.getID())
        cached = routable.get(key)
        if cached is not None:
            return cached
        try:
            path, cost = net.getShortestPath(src, dst, vClass="passenger")
            ok = path is not None and cost < 1e9
        except Exception:
            ok = False
        routable[key] = ok
        return ok

    # Corridor scenarios fix the origin-destination pair, because a
    # mechanism that assigns among alternatives for one journey cannot be
    # evaluated on a population of vehicles that share no journey.
    if od is not None:
        # od is a list of (origin, destination) pairs. Cycling through them
        # spreads demand across the matrix, so both where vehicles start and
        # where they are going vary — without which the corridors converge
        # and congestion simply relocates to the shared destination.
        pairs = od if isinstance(od, list) else [od]
        trips = [
            (peaked_depart(), *pairs[i % len(pairs)])
            for i in range(n_vehicles)
        ]
        trips.sort(key=lambda x: x[0])
        _write_routes(out_path, trips, rng)
        print(f"wrote {out_path} ({n_vehicles} trips on the corridor OD pair)")
        return

    trips: list[tuple[float, str, str]] = []
    rejected = 0
    for _ in range(n_vehicles):
        for _attempt in range(40):
            src = rng.choice(sources)
            dst = rng.choice(sinks)
            if dst.getID() == src.getID():
                continue
            if is_routable(src, dst):
                trips.append((peaked_depart(), src.getID(), dst.getID()))
                break
            rejected += 1
        else:
            continue

    if not trips:
        raise SystemExit(
            "No routable origin-destination pairs found. The network is likely "
            "fragmented — inspect it with netedit, or re-clip the OSM extract "
            "to a contiguous area."
        )

    if len(trips) < n_vehicles:
        print(
            f"  warning: only {len(trips)} of {n_vehicles} trips were routable "
            f"({rejected} pairs rejected). The network may be fragmented."
        )

    trips.sort(key=lambda t: t[0])

    _write_routes(out_path, trips, rng)
    print(f"wrote {out_path} ({n_vehicles} trips, horizon {horizon}s, seed {seed})")


# --------------------------------------------------------------------------
# Signal programme override
# --------------------------------------------------------------------------

def write_tls_override(net_path: Path, out_path: Path, tls_type: str) -> None:
    """Emit an additional-file forcing every tlLogic to `tls_type`.

    Overriding via an additional file rather than editing the network keeps
    a single network file shared across all scenarios, which is what makes
    the comparison controlled.
    """
    tree = ET.parse(net_path)
    root = tree.getroot()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with out_path.open("w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<additional>\n')
        for logic in root.findall("tlLogic"):
            tl_id = logic.get("id")
            fh.write(
                f'  <tlLogic id="{tl_id}" type="{tls_type}" '
                f'programID="hive" offset="0">\n'
            )
            for phase in logic.findall("phase"):
                dur = phase.get("duration")
                state = phase.get("state")
                extra = ""
                if tls_type == "actuated" and "G" in state:
                    extra = ' minDur="6" maxDur="45"'
                fh.write(f'    <phase duration="{dur}" state="{state}"{extra}/>\n')
            fh.write("  </tlLogic>\n")
        fh.write("</additional>\n")


# --------------------------------------------------------------------------
# Routing policies
# --------------------------------------------------------------------------

def softmax_choice(costs: list[float], eta: float, rng: random.Random) -> int:
    """Return an index sampled from softmax(-eta * cost).

    eta controls sharpness. As eta grows the distribution collapses onto the
    argmin and HPDM degenerates into greedy user-equilibrium routing, which
    is exactly the failure mode the ablation is designed to detect. Keep
    eta small (0.03 validated) so alternates retain non-trivial mass.
    """
    if not costs:
        return 0
    lo = min(costs)
    weights = [math.exp(-eta * (c - lo)) for c in costs]
    total = sum(weights)
    if total <= 0 or not math.isfinite(total):
        return costs.index(lo)
    draw = rng.random() * total
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if draw <= acc:
            return i
    return len(costs) - 1


class CorridorController:
    """Assigns each departing vehicle to one of K precomputed corridors.

    The expensive part of the earlier controller was per-vehicle routing:
    two Dijkstra searches for every assignment. Here the routes already
    exist, so an assignment costs a softmax over K numbers. Corridor loads
    are refreshed once per epoch rather than per vehicle, which keeps the
    cost independent of demand and is what makes ten thousand vehicles
    practical.
    """

    # Volume-delay curve. The BPR textbook values (0.15, 4) stay nearly flat
    # until a corridor is close to full, so every vehicle sees the
    # free-flow-fastest corridor as cheapest and herds onto it. The values
    # fitted to this network by pipeline.calibrate respond to load much
    # earlier; they are read from data/out/calibration.json (committed with
    # the repository), with the same fit on the OSM-built network as the
    # fallback: beta = 0.304, n = 1.0 (R^2 = 0.962; n sits at the fit's
    # lower bound).
    BETA = 0.304422
    BPR_N = 1.0
    CALIBRATION = Path("data/out/calibration.json")

    def __init__(self, scenario: Scenario, seed: int, corridors_path: Path) -> None:
        self.scenario = scenario
        self.rng = random.Random(seed + 104729)
        if self.CALIBRATION.exists():
            try:
                fit = json.loads(self.CALIBRATION.read_text())["fit_free_exponent"]
                self.BETA, self.BPR_N = float(fit["beta"]), float(fit["n"])
            except (KeyError, ValueError, json.JSONDecodeError):
                pass

        data = json.loads(corridors_path.read_text())
        # Each entry point has its own corridor set: the alternatives
        # available from one origin are not those available from another,
        # so a vehicle must be assigned within the group it departed from.
        self.groups = data.get("groups") or [data]
        self.destination = data["destination"]
        # With MMDA demand only app users (ids starting "app_") are routed;
        # everyone else keeps the route the counts implied.
        self.app_only = bool(data.get("app_only"))
        self.routes: list[list[tuple[str, ...]]] = []
        self.t0: list[list[float]] = []
        self.capacity: list[list[float]] = []
        self._loads: list[list[float]] = []
        self._counts: list[list[int]] = []
        self._origin_to_group: dict[str, int] = {}
        self._time: list[list[float | None]] = []

        for gi, g in enumerate(self.groups):
            cs = g["corridors"]
            self.routes.append([tuple(c["edges"]) for c in cs])
            self.t0.append([float(c["t0"]) for c in cs])
            self.capacity.append([float(c["capacity"]) for c in cs])
            self._loads.append([0.0] * len(cs))
            self._time.append([None] * len(cs))

            self._counts.append([0] * len(cs))
            self._origin_to_group[(g["origin"], g["destination"])] = gi

        self._assigned = 0
        # every distinct edge used by any corridor, measured once per refresh
        self._edges = sorted({e for group in self.routes for route in group for e in route})
        self._edge_state: dict[str, tuple[float, float]] = {}

    #: cap on one edge's measured travel time, so a single stopped queue
    #: reads as "very slow" rather than as infinity
    EDGE_TIME_CAP = 300.0
    #: weight of the newest measurement in the smoothed corridor time;
    #: smoothing damps the oscillation that pure feedback routing causes
    SMOOTHING = 0.4

    def refresh_loads(self, traci) -> None:
        """Measure every corridor once per epoch.

        Two quantities per corridor: N, the vehicles currently on it, and
        T_obs, its current travel time summed from SUMO's per-edge
        estimates (edge length over current mean speed). Measuring T
        directly matters on signalised urban corridors: delay there comes
        from queues at junctions, which a link-capacity model badly
        underestimates, so a modelled cost stays near free flow and every
        vehicle keeps choosing the shortest corridor.
        """
        state = self._read_edges(traci)
        for gi, group in enumerate(self.routes):
            for i, route in enumerate(group):
                total, t_obs = 0, 0.0
                for edge in route:
                    if edge in state:
                        n, tt = state[edge]
                        total += n
                        t_obs += min(self.EDGE_TIME_CAP, tt)
                self._loads[gi][i] = float(total)
                prev = self._time[gi][i]
                t_obs = max(t_obs, self.t0[gi][i])
                self._time[gi][i] = t_obs if prev is None else (1 - self.SMOOTHING) * prev + self.SMOOTHING * t_obs

    def _read_edges(self, traci) -> dict[str, tuple[float, float]]:
        """Vehicle count and current travel time of every corridor edge.

        The 48 corridors list 2,594 edges but only 728 distinct ones, and
        asking for each edge of each corridor separately cost over 5,000
        TraCI round trips per refresh, which dominated the run time of the
        live mode. Each distinct edge is now asked once per refresh. The
        values are the same calls as before, so results do not change.
        (A subscription would avoid even these calls, but its reply has to
        be parsed on every simulation step, which costs more than it saves.)
        """
        state: dict[str, tuple[float, float]] = {}
        for edge in self._edges:
            try:
                state[edge] = (traci.edge.getLastStepVehicleNumber(edge), traci.edge.getTraveltime(edge))
            except traci.TraCIException:
                continue
        self._edge_state = state
        return state

    def _travel_times(self, gi: int) -> list[float]:
        """Current expected travel time per corridor (measured, smoothed)."""
        return [self._time[gi][i] if self._time[gi][i] is not None else self.t0[gi][i]
                for i in range(len(self.routes[gi]))]

    def _costs(self, gi: int) -> list[float]:
        """Cost of each corridor in one group under the scenario's basis.

        Marginal cost follows from BPR without needing capacity: since
        T - T0 = T0 beta (N/C)^n, the marginal cost
        MC = T0 [1 + (n+1) beta (N/C)^n] = T0 + (n+1)(T - T0).
        Each driver's choice is priced at the delay it adds to everyone
        already on the corridor, not just the time it will itself spend.
        """
        times = self._travel_times(gi)
        if self.scenario.cost_basis == "marginal":
            return [self.t0[gi][i] + (self.BPR_N + 1) * (times[i] - self.t0[gi][i])
                    for i in range(len(times))]
        return times

    def _bump(self, gi: int, i: int) -> None:
        """Account for a vehicle just assigned, before the next measurement.

        Its expected contribution to corridor delay is dT/dN = n (T - T0)/N
        under BPR; a small floor keeps empty corridors from looking free to
        an unlimited burst of departures.
        """
        t = self._travel_times(gi)[i]
        n_now = max(self._loads[gi][i], 5.0)
        self._time[gi][i] = t + max(0.3, self.BPR_N * (t - self.t0[gi][i]) / n_now)
        self._loads[gi][i] += 1.0

    def is_app(self, vid: str) -> bool:
        return not self.app_only or vid.startswith("app_")

    def assign(self, traci, vid: str) -> None:
        """Place one vehicle on a corridor within its own entry group."""
        if not self.is_app(vid):
            return
        try:
            route = traci.vehicle.getRoute(vid)
            key = (route[0], route[-1])
        except (traci.TraCIException, IndexError):
            return
        gi = self._origin_to_group.get(key)
        if gi is None:
            return
        costs = self._costs(gi)
        indices = list(range(len(costs)))

        if self.scenario.routing.startswith("corridor_ue"):
            # Selfish: always the cheapest corridor by travel time. Produces
            # the herding the cooperative rule is meant to avoid.
            pick = min(indices, key=lambda i: costs[i])
        else:
            if self.scenario.epsilon is not None and costs:
                # Fairness bounds what a driver experiences, so it is applied
                # to expected travel time, not to marginal cost: no driver is
                # sent on a corridor expected to take more than (1 + eps)
                # times the fastest one right now.
                times = self._travel_times(gi)
                limit = min(times) * (1.0 + self.scenario.epsilon)
                kept = [i for i in indices if times[i] <= limit]
                if kept:
                    indices = kept
            local = [costs[i] for i in indices]
            pick = indices[softmax_choice(local, self.scenario.eta, self.rng)]

        try:
            traci.vehicle.setRoute(vid, list(self.routes[gi][pick]))
            self._bump(gi, pick)
            self._counts[gi][pick] += 1
            self._assigned += 1
        except traci.TraCIException:
            pass

    def step(self, traci, t: int) -> None:
        """Assign vehicles that entered since the last call.

        Uses the departed list rather than scanning every vehicle in the
        network, so the per-step cost scales with arrivals rather than with
        the total population.
        """
        if t % max(1, self.scenario.reroute_period) == 0:
            self.refresh_loads(traci)
        try:
            departed = traci.simulation.getDepartedIDList()
        except traci.TraCIException:
            return
        for vid in departed:
            self.assign(traci, vid)

    def summary(self) -> dict:
        total = max(1, self._assigned)
        # Aggregate across entry points: corridor i of every group is the
        # i-th ranked alternative from that origin, so summing by index
        # reports how demand split between primary and alternate routes
        # overall.
        width = max(len(c) for c in self._counts)
        merged = [0] * width
        for counts in self._counts:
            for i, c in enumerate(counts):
                merged[i] += c
        # Normalised entropy of the split: 1.0 means demand divided evenly
        # across the available alternatives, 0.0 means everything took one
        # route. This is the direct measure of whether the mechanism is
        # distributing, rather than inferring it from downstream metrics.
        shares = [c / total for c in merged if c > 0]
        if len(shares) > 1:
            ent = -sum(s * math.log(s) for s in shares) / math.log(len(merged))
        else:
            ent = 0.0

        return {
            "assigned": self._assigned,
            "entry_points": len(self.groups),
            "spread_entropy": round(ent, 4),
            "split": merged,
            "share": [round(c / total, 4) for c in merged],
            "per_origin": self._counts,
        }


class HiveRerouteController(CorridorController):
    """Traffic Hive plus damped en-route reassignment.

    Departure-time assignment is unchanged (the parent class). Every
    REVIEW_S seconds the controller also looks at vehicles already on the
    road. A vehicle is a candidate when the measured travel time of the
    rest of its route exceeds its free-flow time by DEGRADED_RATIO and by at
    least DEGRADED_S seconds, which is what an incident or a spill-back
    ahead of it looks like. A fraction DAMPING of the candidates is
    reconsidered per review. A reconsidered vehicle is moved only if the
    new route saves at least MIN_GAIN of its remaining time and MIN_GAIN_S
    seconds, at most MAX_SWITCHES times and not again within COOLDOWN_S, so
    drivers are not sent back and forth, and each switch is charged to the
    edges it now uses, so later vehicles in the same review see them as
    busier. Those rules already stop the route flapping of naive dynamic
    rerouting, so thinning the candidates further only delays the response
    to an incident: on 10 seeds with the 12 España obstacles, DAMPING = 0.3,
    0.6 and 1.0 gave 137.3, 133.4 and 132.4 total vehicle-hours.
    """

    REVIEW_S = 30
    DEGRADED_RATIO = 1.5
    DEGRADED_S = 60.0
    DAMPING = 1.0
    MIN_GAIN = 0.15
    MIN_GAIN_S = 30.0
    COOLDOWN_S = 120.0
    MAX_SWITCHES = 2
    #: free-flow seconds of new residential street a detour may add (MMDA demand)
    MINOR_FREE_S = 5.0

    def __init__(self, scenario: Scenario, seed: int, corridors_path: Path) -> None:
        super().__init__(scenario, seed, corridors_path)
        self._switches: dict[str, int] = {}
        self._last_switch: dict[str, float] = {}
        self._saved_s: dict[str, float] = {}   # estimated seconds saved per rerouted vehicle
        self._free: dict[str, float] = {}
        self.reroutes = 0
        self.reviews = 0
        self.review_ms: list[float] = []
        self.rejected_minor = 0
        # On the MMDA demand a detour may not add residential streets. Logged
        # on one seed (12): 58% of the reroutes took new residential
        # streets, they looked about 3 minutes faster because an empty street
        # reads as free-flowing, and they were not: the turn back onto the
        # arterial yields, the streets jammed, and the run ended at 850
        # vehicle-hours against 555 without rerouting.
        self._minor: set[str] = set()
        if self.app_only:
            import sumolib
            from pipeline.corridors import MAIN_ROAD_TYPES
            net = sumolib.net.readNet(str(NET))
            self._minor = {e.getID() for e in net.getEdges()
                           if e.getFunction() == "" and e.getType() not in MAIN_ROAD_TYPES}

    def _free_time(self, traci, edge: str) -> float:
        t = self._free.get(edge)
        if t is None:
            try:
                lane = f"{edge}_0"
                t = traci.lane.getLength(lane) / max(1.0, traci.lane.getMaxSpeed(lane))
            except traci.TraCIException:
                t = 0.0
            self._free[edge] = t
        return t

    def _review(self, traci, now: float) -> None:
        import time as _time
        start = _time.perf_counter()
        # reviews fall on refresh steps (every 30 s vs every 10 s), so the
        # corridor edges were measured by refresh_loads in this same step;
        # other edges are asked for
        cache: dict[str, float] = {e: min(self.EDGE_TIME_CAP, tt) for e, (_, tt) in self._edge_state.items()}

        def edge_time(e: str) -> float:
            if e not in cache:
                try:
                    cache[e] = min(self.EDGE_TIME_CAP, traci.edge.getTraveltime(e))
                except traci.TraCIException:
                    cache[e] = 0.0
            return cache[e]

        for vid in traci.vehicle.getIDList():
            if not self.is_app(vid):
                continue
            if self._switches.get(vid, 0) >= self.MAX_SWITCHES:
                continue
            if now - self._last_switch.get(vid, -1e9) < self.COOLDOWN_S:
                continue
            try:
                route = traci.vehicle.getRoute(vid)
                idx = traci.vehicle.getRouteIndex(vid)
            except traci.TraCIException:
                continue
            rest = route[idx:]
            if len(rest) < 3 or rest[0].startswith(":"):
                continue
            t_rest = sum(edge_time(e) for e in rest)
            t_free = sum(self._free_time(traci, e) for e in rest)
            if t_rest < self.DEGRADED_RATIO * t_free or t_rest - t_free < self.DEGRADED_S:
                continue
            if self.rng.random() > self.DAMPING:
                continue
            try:
                traci.vehicle.rerouteTraveltime(vid, currentTravelTimes=True)
                new = traci.vehicle.getRoute(vid)
                new_rest = new[traci.vehicle.getRouteIndex(vid):]
            except traci.TraCIException:
                continue
            t_new = sum(edge_time(e) for e in new_rest)
            if self._minor:
                old = set(rest)
                if sum(self._free_time(traci, e) for e in new_rest if e in self._minor and e not in old) > self.MINOR_FREE_S:
                    self.rejected_minor += 1
                    try:
                        traci.vehicle.setRoute(vid, list(rest))
                    except traci.TraCIException:
                        pass
                    continue
            if t_new <= t_rest * (1 - self.MIN_GAIN) and t_rest - t_new >= self.MIN_GAIN_S:
                self._switches[vid] = self._switches.get(vid, 0) + 1
                self._last_switch[vid] = now
                self._saved_s[vid] = self._saved_s.get(vid, 0.0) + (t_rest - t_new)
                self.reroutes += 1
                # charge the switch to the edges it now uses, so the next
                # vehicle reviewed this round sees them as a little busier
                for e in new_rest:
                    cache[e] = edge_time(e) + 2.0
            else:
                try:
                    traci.vehicle.setRoute(vid, list(rest))
                except traci.TraCIException:
                    pass
        self.reviews += 1
        self.review_ms.append((_time.perf_counter() - start) * 1000)

    def step(self, traci, t: int) -> None:
        super().step(traci, t)
        now = traci.simulation.getTime()
        if t % self.REVIEW_S == 0 and now - t < 0.25:
            self._review(traci, now)

    def summary(self) -> dict:
        s = super().summary()
        ms = sorted(self.review_ms)
        s.update({"reroutes": self.reroutes, "reviews": self.reviews, "rejected_minor_road": self.rejected_minor,
                  "review_ms_median": round(ms[len(ms) // 2], 2) if ms else None,
                  "review_ms_p95": round(ms[int(len(ms) * 0.95)], 2) if ms else None})
        return s


class MarlController:
    """Corridor assignment by the trained MAPPO policy (see pipeline.marl).

    Every 10 s each OD-pair agent observes its corridors and the network,
    and the shared policy picks the split for its next departures. The
    observation, split and assignment code is the same CorridorCore used in
    training, so the policy sees exactly what it was trained on. Actions are
    greedy (most probable split) for reproducible evaluation.
    """

    POLICY = Path("models/marl_policy.npz")
    RESIDUAL_POLICY = Path("models/marl_residual_policy.npz")

    def __init__(self, seed: int, corridors_path: Path, horizon: int, routes: Path, residual: bool = False) -> None:
        import numpy as np
        from pipeline.marl import Policy
        from pipeline.marl_env import CorridorCore, EPOCH_S
        path = self.RESIDUAL_POLICY if residual else self.POLICY
        if not path.exists():
            sys.exit(f"this scenario needs a trained policy at {path}. Train one with: "
                     f"python -m pipeline.marl train{' --mode residual' if residual else ''}")
        self.np = np
        self.policy = Policy.load(path)
        mode = self.policy.meta.get("mode", "split")
        if mode != ("residual" if residual else "split"):
            sys.exit(f"{path} was trained in {mode} mode, which does not match this scenario.")
        self.core = CorridorCore(corridors_path, horizon, seed=seed, mode=mode)
        self.core.load_schedule(routes)
        if self.core.obs_dim != self.policy.p[0].shape[0]:
            sys.exit("models/marl_policy.npz was trained on a different corridors.json; retrain it.")
        self.epoch = EPOCH_S
        self._next = EPOCH_S
        self._last = 0.0
        self.rng = np.random.default_rng(seed)

    def step(self, traci, t: int) -> None:
        now = traci.simulation.getTime()
        self.core.on_step(traci, now, now - self._last)
        self._last = now
        if now + 1e-6 >= self._next:
            self._next += self.epoch
            self.core.measure(traci)
            obs, _ = self.core.observations(now)
            actions, _ = self.policy.act(obs, self.rng, greedy=True)
            self.core.apply(actions)

    def summary(self) -> dict:
        import math
        tot = self.core.assigned.sum(0)
        share = [round(float(x), 4) for x in tot / max(1.0, tot.sum())]
        nz = [x for x in share if x > 0]
        ent = -sum(x * math.log(x) for x in nz) / math.log(self.core.k) if len(nz) > 1 else 0.0
        return {"assigned": int(tot.sum()), "entry_points": self.core.n, "spread_entropy": round(ent, 4),
                "split": [int(x) for x in tot], "share": share,
                "per_origin": self.core.assigned.astype(int).tolist(),
                "policy_iteration": self.policy.meta.get("iteration")}


class RoutingController:
    """Applies a routing rule to in-network vehicles each decision epoch."""

    #: BPR calibration constant. Standard US Bureau of Public Roads value;
    #: see the calibration note in the README for fitting this from SUMO.
    BETA = 0.15
    #: BPR exponent.
    BPR_N = 4
    #: Effective vehicles per metre of lane at practical capacity. A jam
    #: density of roughly one vehicle per 7 m at 40 percent occupancy.
    VEH_PER_M = 0.4 / 7.0

    def __init__(self, scenario: Scenario, seed: int, net_path: Path) -> None:
        self.scenario = scenario
        self.rng = random.Random(seed + 7919)
        self._assigned: set[str] = set()
        self._t0: dict[str, float] = {}
        self._cap: dict[str, float] = {}
        self._load_bpr_parameters(net_path)

    def _load_bpr_parameters(self, net_path: Path) -> None:
        """Precompute per-edge free-flow time and effective capacity.

        Both are read once from the network rather than queried per decision:
        free-flow time is length over speed limit, and effective capacity is
        lane count times length times practical density. Computing these on
        every routing epoch would dominate the controller's cost without
        changing the values.
        """
        import sumolib

        net = sumolib.net.readNet(str(net_path))
        for edge in net.getEdges():
            eid = edge.getID()
            speed = max(edge.getSpeed(), 1.0)
            length = max(edge.getLength(), 1.0)
            lanes = max(len(edge.getLanes()), 1)
            self._t0[eid] = length / speed
            self._cap[eid] = max(lanes * length * self.VEH_PER_M, 1.0)

    def step(self, traci, t: int) -> None:
        mode = self.scenario.routing
        if mode == "shortest":
            return
        if t % self.scenario.reroute_period != 0:
            return

        for vid in traci.vehicle.getIDList():
            if mode == "ue":
                # Greedy: always take the currently cheapest path. This is
                # what produces route flapping and herding.
                traci.vehicle.rerouteTraveltime(vid, currentTravelTimes=True)
            elif mode == "hpdm":
                self._assign_hpdm(traci, vid)

    def _assign_hpdm(self, traci, vid: str) -> None:
        """Softmax assignment over candidate routes to the vehicle's target.

        Each vehicle is assigned once, at first decision epoch after entry.
        Re-drawing every epoch would reintroduce the oscillation that the
        softmax is meant to eliminate.
        """
        if vid in self._assigned:
            return
        try:
            target = traci.vehicle.getRoute(vid)[-1]
            current = traci.vehicle.getRoadID(vid)
        except traci.TraCIException:
            return
        if current.startswith(":"):
            return

        candidates = self._candidate_routes(traci, current, target)
        if len(candidates) <= 1:
            self._assigned.add(vid)
            return

        costs = [self._route_cost(traci, r) for r in candidates]

        # Fairness constraint. Penalising the spread of travel times has a
        # degenerate minimiser — concentrating all demand on one corridor
        # gives every vehicle an identical, uniformly poor time and so zero
        # variance. Constraining the feasible set instead cannot be gamed
        # that way: a concentrated allocation drives the loaded corridor
        # past the tolerance and is excluded outright.
        if self.scenario.epsilon is not None and costs:
            floor = min(costs)
            limit = floor * (1.0 + self.scenario.epsilon)
            kept = [(r, c) for r, c in zip(candidates, costs) if c <= limit]
            if kept:
                candidates = [r for r, _ in kept]
                costs = [c for _, c in kept]

        pick = softmax_choice(costs, self.scenario.eta, self.rng)
        try:
            traci.vehicle.setRoute(vid, candidates[pick])
            self._assigned.add(vid)
        except traci.TraCIException:
            pass

    @staticmethod
    def _candidate_routes(traci, src: str, dst: str) -> list[tuple[str, ...]]:
        """Fastest route plus perturbed alternates.

        Alternates are produced by temporarily inflating the cost of the
        fastest route's interior edges, which surfaces genuinely disjoint
        corridors rather than near-identical variants.
        """
        try:
            best = tuple(traci.simulation.findRoute(src, dst).edges)
        except traci.TraCIException:
            return []
        if not best:
            return []
        routes = [best]
        interior = best[1:-1]
        if len(interior) >= 2:
            mid = interior[len(interior) // 2]
            try:
                original = traci.edge.getAdaptedTraveltime(mid, 0)
                traci.edge.adaptTraveltime(mid, 9_000.0)
                alt = tuple(traci.simulation.findRoute(src, dst).edges)
                if original >= 0:
                    traci.edge.adaptTraveltime(mid, original)
                else:
                    traci.edge.adaptTraveltime(mid, traci.edge.getTraveltime(mid))
                if alt and alt != best:
                    routes.append(alt)
            except traci.TraCIException:
                pass
        return routes

    def _route_cost(self, traci, route: tuple[str, ...]) -> float:
        """Cost of a route under the scenario's cost basis, in seconds.

        Two bases are supported, and the distinction is the whole point of
        the mechanism.

        ``travel_time`` sums the travel time each edge currently exhibits.
        A softmax over this quantity converges to Stochastic User
        Equilibrium: every vehicle weighs only what the route costs *it*,
        which is precisely the selfish objective the study aims to improve
        upon. Retained as an ablation.

        ``marginal`` sums the marginal social cost instead. For the BPR
        function

            T(N) = T0 [ 1 + beta (N/C)^n ]

        total edge cost is Z(N) = N T(N) = T0 N + beta T0 N^(n+1) / C^n, and
        so

            MC(N) = dZ/dN = T0 [ 1 + (n+1) beta (N/C)^n ]

        The congestion coefficient is multiplied by (n+1) — with n = 4, beta
        rises from 0.15 to 0.75. That surplus is the externality each
        additional vehicle imposes on those already on the edge. Assigning
        on this quantity internalises the externality, which is the standard
        realisation of Wardrop's second principle and yields System Optimum
        rather than User Equilibrium.
        """
        total = 0.0
        marginal = self.scenario.cost_basis == "marginal"
        for edge in route:
            if edge.startswith(":"):
                continue
            try:
                if not marginal:
                    total += traci.edge.getTraveltime(edge)
                    continue
                load = traci.edge.getLastStepVehicleNumber(edge)
                t0 = self._t0.get(edge)
                cap = self._cap.get(edge)
                if t0 is None or cap is None:
                    total += traci.edge.getTraveltime(edge)
                    continue
                ratio = load / cap
                total += t0 * (1.0 + (self.BPR_N + 1) * self.BETA * ratio ** self.BPR_N)
            except traci.TraCIException:
                continue
        return total


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------

def run(
    scenario: Scenario,
    n_vehicles: int,
    horizon: int,
    seed: int,
    net_path: Path = NET,
    fcd_period: float = 0.5,
    obstacles=None,
    clearance: int = 600,
    mmda: dict | None = None,
    tag: str = "",
) -> dict[str, Path]:
    """Run one scenario headless and return the paths of its outputs.

    `obstacles` is a path, JSON string or list of obstacle dicts (see
    pipeline.obstacles). When given, they are applied through TraCI during
    the run, so their effect is in the trajectories rather than drawn on top.

    `mmda` takes the paths written by pipeline.mmda_scenario.build: the
    calibrated España demand (with app users marked), their corridor sets
    and demand-sized signal plans. `n_vehicles` is then ignored, and `tag`
    names the output folder so several demand levels can sit side by side.

    `clearance` is how long the run continues after the demand window so
    vehicles already in the network can finish. Comparisons between rules
    need it long enough that nearly every trip completes; otherwise per-trip
    averages exclude stranded vehicles and favour whichever rule strands more.
    """
    import traci
    from pipeline import obstacles as obstacle_model

    out_dir = OUT / (f"{tag}/{scenario.name}" if tag else scenario.name)
    out_dir.mkdir(parents=True, exist_ok=True)

    routes = out_dir / "demand.rou.xml"
    corridors_path = Path("data/net/corridors.json")
    od = None
    if mmda is not None:
        if scenario.routing in ("corridor_marl", "corridor_hive_marl") or not (
                scenario.routing.startswith("corridor") or scenario.routing == "shortest"):
            sys.exit(f"{scenario.name}: MMDA demand runs support the corridor scenarios and 'fixed' only")
        import shutil
        shutil.copy(mmda["routes"], routes)
        corridors_path = Path(mmda["corridors"])
    elif scenario.routing.startswith("corridor"):
        if not corridors_path.exists():
            sys.exit(
                "Corridor scenarios need data/net/corridors.json. "
                "Run: python -m pipeline.corridors --discover 3"
            )
        cdata = json.loads(corridors_path.read_text())
        groups = cdata.get("groups") or [cdata]
        od = [(g["origin"], g["destination"]) for g in groups]
    if mmda is None:
        generate_demand(net_path, routes, n_vehicles, horizon, seed, od=od)

    tls_add = out_dir / "tls.add.xml"
    if mmda is not None:
        import shutil
        shutil.copy(mmda["signals"], tls_add)
    else:
        write_tls_override(net_path, tls_add, scenario.tls_type)

    # Log every signal change so the driver view can show the real light a
    # vehicle faces (pack.pack_driver_data reads this).
    tls_log = out_dir / "tls_log.add.xml"
    tls_log.write_text(
        '<additional>\n  <timedEvent type="SaveTLSStates" '
        f'dest="{(out_dir / "tls_states.xml").resolve()}"/>\n</additional>\n'
    )

    obs = obstacle_model.resolve(obstacle_model.load(obstacles), net_path) if obstacles else []
    obs_ctl = obstacle_model.ObstacleController(obs) if obs else None

    paths = {
        "fcd": out_dir / "fcd.xml",
        "tripinfo": out_dir / "tripinfo.xml",
        "summary": out_dir / "summary.xml",
    }

    cmd = [
        "sumo",
        "-n", str(net_path),
        "-r", str(routes),
        "-a", f"{tls_add},{tls_log}",
        "--begin", "0",
        "--end", str(horizon + clearance),
        "--step-length", "0.5",
        "--fcd-output", str(paths["fcd"]),
        "--device.fcd.period", str(fcd_period),
        "--tripinfo-output", str(paths["tripinfo"]),
        "--summary-output", str(paths["summary"]),
        "--seed", str(seed),
        "--time-to-teleport", "300",
        # A single unroutable trip should degrade the run, not abort it.
        # Rejected vehicles are reported in the run summary.
        "--ignore-route-errors",
        "--no-step-log",
        "--no-warnings",
        "--duration-log.statistics",
        "--waiting-time-memory", "10000",
    ]
    if mmda is not None:
        # motorcycles share lanes in the calibrated model (docs/calibration.md)
        from pipeline.mmda_demand import SUMO_OPTIONS
        cmd += [o for o in SUMO_OPTIONS if o not in ("--step-length", "0.5")]

    needs_traci = scenario.routing != "shortest" or obs_ctl is not None
    if not needs_traci:
        print(f"[{scenario.name}] running headless (no TraCI)")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(result.stderr[-2000:], file=sys.stderr)
            sys.exit(f"sumo failed for scenario {scenario.name}")
    else:
        print(f"[{scenario.name}] running headless with {scenario.routing} controller")
        traci.start(cmd)
        if scenario.routing == "shortest":
            controller = None
        elif scenario.routing == "corridor_marl":
            controller = MarlController(seed, corridors_path, horizon, routes)
        elif scenario.routing == "corridor_hive_marl":
            controller = MarlController(seed, corridors_path, horizon, routes, residual=True)
        elif scenario.routing in ("corridor_reroute", "corridor_ue_reroute"):
            controller = HiveRerouteController(scenario, seed, corridors_path)
        elif scenario.routing.startswith("corridor"):
            controller = CorridorController(scenario, seed, corridors_path)
        else:
            controller = RoutingController(scenario, seed, net_path)
        step = 0
        try:
            while traci.simulation.getMinExpectedNumber() > 0:
                traci.simulationStep()
                now = traci.simulation.getTime()
                if obs_ctl is not None:
                    obs_ctl.step(traci, now)
                if controller is not None:
                    controller.step(traci, int(now))
                step += 1
                if step > (horizon + clearance) * 2:
                    break
        finally:
            traci.close()
        if isinstance(controller, (CorridorController, MarlController)):
            s = controller.summary()
            print(f"[{scenario.name}] corridor split {s['split']} "
                  f"shares {s['share']}")
            (out_dir / "assignment.json").write_text(json.dumps(s, indent=2))

    if obs:
        obstacle_model.write_report(obs, out_dir / "obstacles.json")
        paths["obstacles"] = out_dir / "obstacles.json"
    elif (out_dir / "obstacles.json").exists():
        (out_dir / "obstacles.json").unlink()

    print(f"[{scenario.name}] done -> {out_dir}")
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="hive")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--vehicles", type=int, default=1000)
    parser.add_argument("--horizon", type=int, default=900)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--net", type=Path, default=NET)
    parser.add_argument("--obstacles", type=Path, default=None,
                        help="JSON file of roadside obstacles (see pipeline/obstacles.py)")
    parser.add_argument("--fcd-period", type=float, default=0.5)
    parser.add_argument("--demand", choices=["synthetic", "mmda"], default="synthetic",
                        help="synthetic: the earlier 16-OD trips; mmda: calibrated España demand")
    parser.add_argument("--period", choices=["AM", "PM"], default="AM", help="mmda: count period")
    parser.add_argument("--level", type=float, default=0.5,
                        help="mmda: share of the counted peak hour (calibrated up to 0.5)")
    parser.add_argument("--penetration", type=float, default=0.3,
                        help="mmda: share of cars and motorcycles that use the app")
    parser.add_argument("--clearance", type=int, default=600)
    args = parser.parse_args()

    mmda, tag, horizon = None, "", args.horizon
    if args.demand == "mmda":
        from pipeline import mmda_scenario
        mmda = mmda_scenario.build(args.period, args.level, args.penetration, args.seed)
        tag = mmda["dir"].name
        horizon = 3600

    targets = list(SCENARIOS.values()) if args.all else [SCENARIOS[args.scenario]]
    for scenario in targets:
        run(scenario, args.vehicles, horizon, args.seed, args.net,
            fcd_period=args.fcd_period, obstacles=args.obstacles,
            clearance=args.clearance, mmda=mmda, tag=tag)


if __name__ == "__main__":
    main()
