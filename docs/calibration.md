# Calibration against MMDA counts (work in progress)

Status as of Dec 24, 2026. The numbers below come from
`data/out/validation_{AM,PM}_lerma-lacson-blumentritt_x0.5.json`.

## Data
MMDA turning-movement counts at three España junctions: N. Reyes–Lerma (Nov 13, 2024),
A.H. Lacson (Oct 23, 2023) and Blumentritt (May 25, 2023), plus AADT for 2020–2024. These are
transcribed in `data/mmda/` and checked against every total printed on the sheets. 23 counted
movements map onto the network. Two more are tiny and have no matching turn in the OSM map.

## Demand (`pipeline/mmda_demand.py`)
- **Route pool:** random arterial-to-arterial trips plus routes forced through each counted turn.
  Routes longer than 1.25× the shortest path are dropped. Without that limit, routeSampler chose
  loops through all three junctions; the median route was 1.8× the shortest path and the network
  jammed.
- **Fitting:** routeSampler is run separately for each class (car/taxi/UV, motorcycle, jeepney,
  bus, truck/trailer, tricycle). The demand fits 22 of 23 counts exactly. The one miss is Lerma
  movement 9 (Quezon Blvd → N. Reyes right turn, 88 vehicles/h), for which no plausible route
  exists in the pool.
- **Vehicle mix:** this now comes from the counts. Motorcycles are about 48%, up from the 32%
  guessed before.

## Signals (`pipeline/signal_timing.py`)
No field signal plans were available.
- Every signal is retimed with Webster's method from the demand that crosses it, using PCUs of
  1.0/0.5/1.5/2.0/2.5/1.0 for car/motorcycle/jeepney/bus/truck/tricycle.
- A permissive left carrying over 300 PCU/h gets a leading protected phase. This applies, for
  example, to España SB → Lacson, about 1,100 vehicles/h.

## Driver behaviour
These parameters were chosen on España southbound in isolation:
- SUMO defaults carried at most about 2,300 vehicles/h through the signals.
- The calibrated set carries about 3,200 vehicles/h. It uses τ = 0.6 s, halved gaps,
  motorcycles sharing lanes (sublane model, `--lateral-resolution 0.8`), and assertive
  junction behaviour.

## Results
GEH < 5 is the usual acceptance target, required for at least 85% of movements.

| Demand | Movements with GEH < 5 | Mean GEH |
|---|---|---|
| 50% of AM peak (calibration) | 87% (20/23) | 1.77 |
| 50% of PM peak (validation; driver and signal method fixed from AM) | 87% (20/23) | 1.88 |
| 70% of AM peak | 74% | — |
| 100% of AM peak | 43–48% | ~11 |

The movements that fail at 50% demand:
- Lerma 9, which has no route in the pool.
- A.H. Lacson Avenue through traffic in both directions, which reaches about 60% of the count
  because España–Lacson locks up with vehicles from four directions stopped inside the junction.

## Reading
At half the counted peak, the model reproduces the turning pattern at all three junctions, and
it does so in both peaks. At the full counted peak, it cannot move the traffic MMDA counted:
- España southbound alone needs about 4,300 vehicles/h at Lacson. The calibrated model carries
  about 3,200.
- Real throughput depends on motorcycle filtering and lane discipline that a lane-based model
  only partly represents.

## Next
- Remove the España–Lacson deadlock and add the missing Lerma route.
- Raise the demand level that passes GEH, aiming for 70% of the peak or more.
- Run the routing experiments at the highest calibrated level and at the scaled multiples
  (0.8× to 1.3× of it), and state the scale in the paper.
