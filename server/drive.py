"""Driver-in-the-loop mode: a tester drives one car and relies on Traffic Hive.

Built on the live mode (server.live). The same two simulations run side by
side on identical demand, selfish routing and Traffic Hive with live
rerouting. The tester takes over one car in the Hive simulation:

* speed: the tester sets the speed they want (keys or buttons); SUMO keeps
  the car safe, so it still stops behind other cars and at red lights;
* turns: before each junction the tester may pick any turn the road allows.
  If they pick none, the car follows the route the app recommends;
* navigation: Traffic Hive recalculates the recommended route from wherever
  the car is, every RECALC_S seconds, after every turn the tester makes and
  while the car is stopped. It changes the recommendation only when the
  new route is clearly better (MIN_GAIN and MIN_GAIN_S, as in the
  rerouting controller), so the phone does not flip between routes.

The same car in the selfish simulation drives itself on the selfish app's
route, so when both arrive the tester sees what the trip would have taken
without Hive. Each finished trip is logged to data/live/drive_trips.jsonl,
and the System Usability Scale answers to data/live/sus.jsonl.

Endpoints (mounted by server.app):

    WS   /drive/ws    commands in, frames out
    POST /drive/sus   {"tester", "trip_id", "answers": [10 x 1-5]}

Commands, in addition to those of live mode:

    {"cmd": "take", "vid": "v42", "tester": "Amiere"}  # drive this car
    {"cmd": "random"}                                    # drive a car that just set off
    {"cmd": "speed_target", "kmh": 40}                   # or null: let SUMO drive the speed
    {"cmd": "turn", "edge": "123#0"}                     # take this road at the next junction
    {"cmd": "release"}                                   # hand the car back

Frames carry, besides the live-mode fields, "drive": the car's state, the
turn options at the next junction, the recommended route and the log of
navigation events.

How the recommendation is chosen: for the car's current road and its
destination, up to three structurally different routes are found
(pipeline.corridors.discover, arterials first). Each is priced with the
Traffic Hive rule, the marginal cost T0 + (n+1)(T - T0) from measured travel
times, among routes no slower than (1 + epsilon) times the fastest; the
cheapest is recommended. One car's choice cannot be a population split, so
the softmax of the corridor controller reduces to its most likely choice.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import traci
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from pipeline import corridors
from server import live

router = APIRouter(prefix="/drive")

RECALC_S = 5.0          # simulated seconds between recalculations
MIN_GAIN = 0.15         # a new route must cost at least this much less ...
MIN_GAIN_S = 30.0       # ... and at least this many seconds less
EPSILON = 0.25          # fairness bound of the Hive rule
TURN_TOO_LATE_M = 12.0  # a turn chosen closer than this to the junction cannot be made
TRIPS = live.LIVE_DIR / "drive_trips.jsonl"
SUS = live.LIVE_DIR / "sus.jsonl"


def _dir_word(d: str) -> str:
    return {"s": "straight", "l": "left", "L": "left", "r": "right", "R": "right",
            "t": "U-turn", "T": "U-turn"}.get(d, "straight")


class Driver:
    """The tester's car in the Hive simulation and its navigator."""

    def __init__(self, vid: str, tester: str, lane: live._Lane, twin: live._Lane | None, now: float) -> None:
        self.vid, self.tester, self.lane, self.twin = vid, tester or "tester", lane, twin
        self.start = now
        self.target_kmh: float | None = None
        self.route: list[str] = []
        self.dest = ""
        self.last_calc = -1e9
        self.events: list[dict] = []
        self.deviations = 0
        self.recalcs = 0
        self.switches = 0
        self.stops = 0
        self._stopped_since: float | None = None
        self._locked: tuple[str, str] | None = None   # (road, next road) the tester chose
        self._last_check_log = -1e9
        self.state = "driving"
        self.trip_s: float | None = None
        self.twin_trip_s: float | None = None
        self.logged = False
        self.trip_id = f"{int(time.time())}-{vid}"
        self._cands: dict[tuple[str, str], list[list[str]]] = {}
        c = lane.conn
        route = list(c.vehicle.getRoute(vid))
        self.dest = route[-1]
        self.origin = route[0]
        self.depart = lane.trip.get(vid, {}).get("depart", now)
        # the routing controller must leave this car alone from now on
        ctl = lane.controller
        if hasattr(ctl, "_switches"):
            ctl._switches[vid] = getattr(ctl, "MAX_SWITCHES", 2)
        self.route = route[c.vehicle.getRouteIndex(vid):]
        self.log(now, "start", f"You are driving car {vid} to {self._name(self.dest) or 'its destination'}.")
        self.recalculate(now, force=True, reason="start")

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _name(e: str) -> str:
        try:
            return live._sumolib_net().getEdge(e).getName() or ""
        except KeyError:
            return ""

    @staticmethod
    def _len(e: str) -> float:
        try:
            return live._sumolib_net().getEdge(e).getLength()
        except KeyError:
            return 0.0

    def log(self, now: float, kind: str, text: str, **extra) -> None:
        self.events.append({"t": round(now, 1), "kind": kind, "text": text, **extra})
        self.events = self.events[-30:]

    def _times(self, route: list[str]) -> tuple[float, float]:
        """(measured, free-flow) travel time of a route, in seconds."""
        c, t_obs, t0 = self.lane.conn, 0.0, 0.0
        for e in route:
            free = self._len(e) / max(1.0, live._sumolib_net().getEdge(e).getSpeed())
            try:
                tt = min(300.0, c.edge.getTraveltime(e))
            except traci.TraCIException:
                tt = free
            t_obs += max(tt, free)
            t0 += free
        return t_obs, t0

    def _hive_cost(self, route: list[str]) -> tuple[float, float]:
        n = getattr(self.lane.controller, "BPR_N", 1.0)
        t, t0 = self._times(route)
        return t0 + (n + 1) * (t - t0), t

    def _candidates(self, start: str) -> list[list[str]]:
        key = (start, self.dest)
        if key not in self._cands:
            try:
                d = corridors.discover(live.NET, 3, start, self.dest, _net=live._sumolib_net(), minor_penalty=3.0)
                self._cands[key] = [c["edges"] for c in d["corridors"]]
            except SystemExit:
                self._cands[key] = []
        return self._cands[key]

    def _best(self, start: str) -> tuple[list[str] | None, float, float]:
        """Hive's choice from `start`: (route, its cost, its measured time)."""
        cands = self._candidates(start)
        if not cands:
            return None, 0.0, 0.0
        priced = [(r, *self._hive_cost(r)) for r in cands]
        fastest = min(t for _, _, t in priced)
        kept = [p for p in priced if p[2] <= fastest * (1 + EPSILON)] or priced
        return min(kept, key=lambda p: p[1])

    # ------------------------------------------------------------ navigation
    def recalculate(self, now: float, force: bool = False, reason: str = "periodic") -> None:
        c = self.lane.conn
        try:
            road = c.vehicle.getRoadID(self.vid)
        except traci.TraCIException:
            return
        if road.startswith(":"):
            return
        self.last_calc = now
        self.recalcs += 1
        current = list(c.vehicle.getRoute(self.vid))
        rest = current[current.index(road):] if road in current else [road]
        if self._locked and self._locked[0] == road:
            # the tester has chosen the next road: plan from there, keep the choice
            best, cost_new, t_new = self._best(self._locked[1])
            if best is not None:
                best = [road] + best
        else:
            self._locked = None
            best, cost_new, t_new = self._best(road)
        if best is None:
            return
        cost_cur, t_cur = self._hive_cost(rest)
        better = cost_cur - cost_new >= max(MIN_GAIN_S, MIN_GAIN * cost_cur)
        if best != rest and (force or better):
            try:
                c.vehicle.setRoute(self.vid, best)
                self.route = best
                if not force:
                    self.switches += 1
                    saved = t_cur - t_new
                    if saved >= MIN_GAIN_S:
                        text = f"Faster route found: about {round(saved)} s sooner. Follow the new route."
                    else:
                        # the Hive rule prices the delay a car adds to others, so
                        # it can move a driver for the common good at little
                        # personal gain; say so rather than promise a saving
                        text = ("New route: about the same time for you, and it keeps you off "
                                "a road that is filling up, so others are delayed less.")
                    self.log(now, "switch", text, saved_s=round(saved))
                elif reason == "turn":
                    self.log(now, "reroute", f"New route from {self._name(road) or 'here'}: about {round(t_new / 60)} min to go.")
            except traci.TraCIException:
                self.route = rest
        else:
            self.route = rest
            if reason == "stopped" and now - self._last_check_log >= 30:
                self._last_check_log = now
                self.log(now, "check", "Stopped. Hive checked again: your route is still the best.")

    def turn(self, now: float, edge: str) -> str | None:
        """The tester picks the road to take at the next junction."""
        c = self.lane.conn
        try:
            road = c.vehicle.getRoadID(self.vid)
            pos = c.vehicle.getLanePosition(self.vid)
        except traci.TraCIException:
            return "The car is not on the road."
        if road.startswith(":"):
            return "Already in the junction."
        if self._len(road) - pos < TURN_TOO_LATE_M:
            return "Too late for that turn."
        net = live._sumolib_net()
        if net.getEdge(edge) not in net.getEdge(road).getOutgoing():
            return "That road does not continue from here."
        recommended = self.route[1] if len(self.route) > 1 else None
        if edge == recommended:
            return None
        best, _, t_new = self._best(edge)
        if best is None:
            return "No way to the destination from that road."
        try:
            c.vehicle.setRoute(self.vid, [road] + best)
        except traci.TraCIException:
            return "That turn is not possible from this lane."
        self.route = [road] + best
        self._locked = (road, edge)
        self.deviations += 1
        self.last_calc = now
        self.log(now, "deviate", f"You turned onto {self._name(edge) or 'another road'}. Hive recalculated: about {round(t_new / 60)} min from there.")
        return None

    def set_speed(self, kmh: float | None) -> None:
        self.target_kmh = None if kmh is None else max(0.0, min(80.0, float(kmh)))
        try:
            self.lane.conn.vehicle.setSpeed(self.vid, -1 if self.target_kmh is None else self.target_kmh / 3.6)
        except traci.TraCIException:
            pass

    def step(self, now: float) -> None:
        if self.state != "driving":
            if self.twin_trip_s is None and self.twin is not None:
                t = self.twin.trip.get(self.vid, {})
                if "arrive" in t:
                    self.twin_trip_s = t["arrive"] - t["depart"]
            if not self.logged and (self.twin_trip_s is not None or now - self.start > 3600):
                self._write_log()
            return
        trip = self.lane.trip.get(self.vid, {})
        if "arrive" in trip:
            self.state = "arrived"
            self.trip_s = trip["arrive"] - trip["depart"]
            self.log(now, "arrive", f"You arrived after {self.trip_s / 60:.1f} min.")
            self.step(now)
            return
        c = self.lane.conn
        try:
            speed = c.vehicle.getSpeed(self.vid)
        except traci.TraCIException:
            self.state = "gone"
            return
        if speed < 0.1:
            if self._stopped_since is None:
                self._stopped_since = now
                if self.target_kmh == 0:
                    self.stops += 1
        else:
            self._stopped_since = None
        if now - self.last_calc >= RECALC_S:
            stopped = (self.target_kmh == 0 and self._stopped_since is not None
                       and now - self._stopped_since >= RECALC_S)
            self.recalculate(now, reason="stopped" if stopped else "periodic")

    def _write_log(self) -> None:
        self.logged = True
        rec = {"trip_id": self.trip_id, "tester": self.tester, "vid": self.vid, "rule": self.lane.rule,
               "origin": self.origin, "destination": self.dest,
               "trip_s": round(self.trip_s, 1) if self.trip_s else None,
               "selfish_twin_trip_s": round(self.twin_trip_s, 1) if self.twin_trip_s else None,
               "deviations": self.deviations, "recalculations": self.recalcs,
               "route_switches": self.switches, "stops": self.stops, "logged_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        TRIPS.parent.mkdir(parents=True, exist_ok=True)
        with TRIPS.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")

    def frame(self, now: float) -> dict:
        out = {"vid": self.vid, "tester": self.tester, "trip_id": self.trip_id, "state": self.state,
               "target_kmh": self.target_kmh, "events": self.events[-8:],
               "deviations": self.deviations, "recalcs": self.recalcs, "switches": self.switches,
               "trip_s": self.trip_s, "twin_trip_s": self.twin_trip_s}
        twin = self.twin.trip.get(self.vid, {}) if self.twin else {}
        out["twin_state"] = "arrived" if "arrive" in twin else ("driving" if twin else "waiting")
        if self.state != "driving":
            return out
        c, net = self.lane.conn, live._sumolib_net()
        try:
            road = c.vehicle.getRoadID(self.vid)
            pos = c.vehicle.getLanePosition(self.vid)
            out["speed_kmh"] = round(c.vehicle.getSpeed(self.vid) * 3.6, 1)
            out["limit_kmh"] = round(c.vehicle.getAllowedSpeed(self.vid) * 3.6)
            x, y = c.vehicle.getPosition(self.vid)
            out["angle"] = round(c.vehicle.getAngle(self.vid), 1)
            route = list(c.vehicle.getRoute(self.vid))
            idx = c.vehicle.getRouteIndex(self.vid)
        except traci.TraCIException:
            return out
        cx, cy = live._net_cache["centre"]
        out["x"], out["y"] = round(x - cx, 1), round(y - cy, 1)
        rest = route[idx:]
        out["route"] = rest[:120]
        out["elapsed_s"] = round(now - self.depart, 1)
        t_rest, _ = self._times(rest)
        out["remaining_s"] = round(t_rest)
        out["remaining_m"] = round(max(0.0, sum(self._len(e) for e in rest) - (pos if rest and rest[0] == road else 0.0)))
        out["street"] = self._name(road if not road.startswith(":") else (rest[0] if rest else "")) or ""
        out["to"] = self._name(self.dest) or "destination"
        # options at the end of the current road
        options = []
        if not road.startswith(":"):
            e = net.getEdge(road)
            recommended = rest[1] if len(rest) > 1 and rest[0] == road else None
            for nxt, conns in e.getOutgoing().items():
                if nxt.getFunction() or not nxt.allows("passenger"):
                    continue
                d = conns[0].getDirection()
                options.append({"edge": nxt.getID(), "dir": _dir_word(d), "street": nxt.getName() or "",
                                "recommended": nxt.getID() == recommended})
            order = {"left": 0, "U-turn": -1, "straight": 1, "right": 2}
            options.sort(key=lambda o: order.get(o["dir"], 1))
            out["to_junction_m"] = round(max(0.0, e.getLength() - pos))
        out["options"] = options
        # next instruction: first change of street along the route
        dist, here = 0.0, out["street"]
        for k, e in enumerate(rest):
            seg = self._len(e) - (pos if k == 0 and e == road else 0.0)
            n = self._name(e)
            if n and n != here and k > 0:
                prev = net.getEdge(rest[k - 1]) if not rest[k - 1].startswith(":") else None
                d = "straight"
                if prev is not None and net.getEdge(e) in prev.getOutgoing():
                    d = _dir_word(prev.getOutgoing()[net.getEdge(e)][0].getDirection())
                out["next"] = {"street": n, "in_m": round(dist), "dir": d}
                break
            dist += max(0.0, seg)
        return out


class DriveRun(live.LiveRun):
    """Live mode with one car driven by the tester."""

    def __init__(self, params: dict, emit) -> None:
        params = {"speed": 1, "rules": ["ue_corridor", "hive_reroute_corridor"], **params}
        super().__init__(params, emit)
        self.driver: Driver | None = None

    def _hive_lane(self, lanes):
        return lanes[-1]

    def _apply_command(self, lanes, cmd: dict, now: float) -> None:
        kind = cmd.get("cmd")
        if kind in ("take", "random"):
            lane = self._hive_lane(lanes)
            vid = cmd.get("vid")
            if kind == "random" or not vid:
                fresh = [v for v, t in lane.trip.items() if "arrive" not in t and now - t["depart"] < 120]
                vid = fresh[-1] if fresh else None
            if not vid or vid not in lane.trip or "arrive" in lane.trip[vid]:
                self.emit({"type": "notice", "message": "Pick a car that is on the road."})
                return
            try:
                self.driver = Driver(vid, str(cmd.get("tester", "")), lane, lanes[0] if len(lanes) > 1 else None, now)
                self.follow_id = vid
                self.driver.set_speed(cmd.get("kmh", 30))
            except traci.TraCIException as exc:
                self.emit({"type": "notice", "message": f"Could not take that car: {exc}"})
        elif kind == "speed_target" and self.driver:
            self.driver.set_speed(cmd.get("kmh"))
        elif kind == "turn" and self.driver:
            msg = self.driver.turn(now, str(cmd.get("edge", "")))
            if msg:
                self.emit({"type": "notice", "message": msg})
        elif kind == "release" and self.driver:
            self.driver.set_speed(None)
            self.driver = None
        else:
            super()._apply_command(lanes, cmd, now)

    def _after_step(self, lanes, now: float) -> None:
        if self.driver is not None:
            self.driver.step(now)

    def _extra_frame(self, lanes, now: float) -> dict:
        return {"drive": self.driver.frame(now) if self.driver else None}


@router.get("/net")
def drive_net() -> dict:
    return live.live_net()


@router.websocket("/ws")
async def drive_socket(ws: WebSocket) -> None:
    await ws.accept()
    loop = asyncio.get_running_loop()
    outbox: asyncio.Queue = asyncio.Queue(maxsize=8)
    run: DriveRun | None = None

    def emit(msg: dict) -> None:
        def put() -> None:
            if msg.get("type") == "frame" and outbox.full():
                try:
                    outbox.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                outbox.put_nowait(msg)
            except asyncio.QueueFull:
                pass
        loop.call_soon_threadsafe(put)

    async def sender() -> None:
        while True:
            msg = await outbox.get()
            await ws.send_text(json.dumps(msg, separators=(",", ":")))

    send_task = asyncio.create_task(sender())
    try:
        while True:
            cmd = json.loads(await ws.receive_text())
            if cmd.get("cmd") == "start":
                if run is not None:
                    run.stopped = True
                run = DriveRun(cmd, emit)
                run.start()
            elif run is not None:
                run.commands.put(cmd)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if run is not None:
            run.stopped = True
        send_task.cancel()


class SusAnswers(BaseModel):
    tester: str = ""
    trip_id: str = ""
    answers: list[int]


@router.post("/sus")
def save_sus(body: SusAnswers) -> dict:
    """Store one System Usability Scale response and return its score (0-100).

    Odd items are positive statements (score = answer - 1), even items
    negative (score = 5 - answer); the sum times 2.5 is the SUS score.
    """
    a = body.answers
    if len(a) != 10 or any(x not in (1, 2, 3, 4, 5) for x in a):
        return {"ok": False, "error": "Ten answers from 1 to 5 are needed."}
    score = 2.5 * sum((x - 1) if i % 2 == 0 else (5 - x) for i, x in enumerate(a))
    SUS.parent.mkdir(parents=True, exist_ok=True)
    with SUS.open("a") as fh:
        fh.write(json.dumps({"tester": body.tester, "trip_id": body.trip_id, "answers": a, "score": score,
                             "logged_at": time.strftime("%Y-%m-%d %H:%M:%S")}) + "\n")
    return {"ok": True, "score": score}
