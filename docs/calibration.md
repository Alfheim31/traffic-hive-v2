# Calibration against MMDA counts (work in progress)

Status as of Dec 24, 2026. The numbers below come from
`data/out/validation_{AM,PM}_lerma-lacson-blumentritt_x0.5.json`.

## Data
MMDA turning-movement counts at three España junctions: N. Reyes–Lerma (Nov 13, 2024),
A.H. Lacson (Oct 23, 2023) and Blumentritt (May 25, 2023), plus AADT for 2020–2024. These are
transcribed in `data/mmda/` and checked against every total printed on the sheets. 23 counted
movements map onto the network. Two more are tiny and have no matching turn in the OSM map.

## Demand (`pipeline/mmda_demand.py`)
- **Route pool:** random arterial-to-arterial trips, plus routes forced through every counted
  turn. Every route must be within 1.25× the shortest path between its ends. Without that limit,
  routeSampler chose loops through all three junctions, and the network jammed.
- **Uncounted turns:** turns that exist at a counted junction but are missing from MMDA's sheet
  are pinned to zero. Otherwise routeSampler sent traffic through them, for example enough left
  turns from Blumentritt onto España to earn a protected phase, and they took green time from the
  movements that were counted.
- **Fitting:** routeSampler is run separately for each vehicle class (car/taxi/UV, motorcycle,
  jeepney, bus, truck/trailer, tricycle). All 23 counted movements are matched.
- **Vehicle mix:** taken from the counts. Motorcycles are about 48%, up from the 32% guessed
  before.

## Signals (`pipeline/signal_timing.py`)
No field signal plans were available.
- Every signal is retimed with Webster's method from the demand crossing it, using PCUs of
  1.0/0.5/1.5/2.0/2.5/1.0 for car/motorcycle/jeepney/bus/truck/tricycle.
- The critical ratio of a phase is the larger of two values: approach flow divided by approach
  lanes, and any single movement's flow divided by the lanes that movement can use. The second
  catches a heavy left turn made from a single lane.
- Cycles are kept between 90 and 150 s.
- A permissive left carrying over 300 PCU/h gets a leading protected phase. This applies, for
  example, to España SB → Lacson.

## Driver behaviour
These parameters were chosen on España southbound in isolation:
- SUMO defaults carried at most about 2,300 vehicles/h through the signals.
- The calibrated set carries about 3,200 vehicles/h. It uses τ = 0.6 s, halved gaps, motorcycles
  sharing lanes (sublane model, `--lateral-resolution 0.8`), small accepted gaps at unsignalised
  turns, and moving off just after red.
- Drivers do not enter a junction box they cannot leave. Allowing it locked España–Lacson with
  vehicles from four directions stopped inside the box.

## Results
GEH < 5 is the usual acceptance target, required for at least 85% of movements. Each figure is
over the 23 counted movements.

| Demand (share of counted peak hour) | Seeds | Movements with GEH < 5 | Mean GEH |
|---|---|---|---|
| 50% AM (calibration) | 3 | 23/23 on every seed | 0.30–0.33 |
| 50% PM (validation; method fixed on AM) | 1 | 22/23 (96%) | 0.50 |
| 60% AM | 3 | 21, 21, 18 | 0.71–2.49 |
| 70% AM | 2 | 19, 19 | 1.96–2.27 |
| 100% AM | 1 | 13 | 8.9 |

The official reports are in `data/out/validation_{AM,PM}_lerma-lacson-blumentritt_x0.5.json`.

## Reading
- The model reproduces the turning counts at all three junctions at half the counted peak hour.
  It is robust across seeds, and it carries over to the PM peak.
- Above about 60%, the A.H. Lacson Avenue through movements and España northbound through at
  Blumentritt fall short first.
- At the full counted peak, the OSM-based network cannot move the traffic MMDA counted:
  - España southbound alone needs about 4,300 vehicles/h at Lacson. The calibrated model
    carries about 3,200.
  - Real throughput relies on motorcycle filtering and lane discipline that a lane-based model
    only partly represents.
- Experiments therefore run at 50% of the counted peak (calibrated), and at higher levels
  reported as stress tests.

## Results for the paper (Dec 25, 2026)

All runs were made on the MacBook with `pipeline.mmda_batch`, using AM demand at 50% of the
counted peak and 30 seeds. Every table has 30/30 complete runs.

**Metric:**
- Vehicle-hours count time on the road plus time spent waiting to enter it.
- "Never in" is the number of vehicles that never entered the network.
- Comparisons are paired by seed and tested with the Wilcoxon signed-rank test.

**Superseded results:** the tables further down, under "Experiments on the calibrated demand",
come from before two fixes:
- runs that crashed part-way are now detected and rerun;
- time waiting to enter is now counted.

### Main comparison: gridlock release 120 s, 60% of cars and motorcycles on the app

| Rule | Veh-h mean (sd) | Median | Unfinished | Never in | App users' loss (s) | Others' loss (s) |
|---|---|---|---|---|---|---|
| No app (fixed) | 707.2 (53.8) | 696.4 | 380.5 | 98.6 | 248.1 | 241.4 |
| Selfish app (UE) | **513.3** (20.7) | 506.4 | 4.1 | 0.0 | 148.4 | 154.7 |
| Hive, η = 0.03 (default) | 525.0 (18.0) | 517.8 | 5.1 | 0.0 | 152.0 | 158.1 |
| Hive, η = 0.1 | 524.8 (22.4) | 517.5 | 3.4 | 0.0 | 152.1 | 158.3 |
| Hive, η = 0.3 | 518.0 (8.8) | 518.0 | 4.0 | 0.0 | 148.7 | 152.7 |

Paired comparisons:
- **Selfish app vs no app:** −27.4%, lower in 30/30 seeds, p < 0.001.
- **Hive vs no app:** −25.8%, lower in 30/30 seeds, p < 0.001.
- **Hive vs selfish app:** Hive is worse at every setting.
  - η = 0.03: +2.3%, Hive lower in 8/30 seeds, p = 0.003.
  - η = 0.1: +2.2%, Hive lower in 7/30, p = 0.003.
  - η = 0.3: +0.9%, Hive lower in 7/30, p = 0.009.

### Adoption sweep: gridlock release 300 s

Veh-h difference for each pair; n = 30 for every cell.

| App use | Hive vs UE | Hive vs no app | UE vs no app | Hive+rr vs UE+rr |
|---|---|---|---|---|
| 10% | −0.3% (p 0.72) | −4.9% (p 0.47) | −4.5% (p 0.92) | −5.5% (p 0.95) |
| 30% | −2.8% (p 0.95) | **−15.0% (p 0.008)** | −12.6% (p 0.055) | −5.7% (p 0.79) |
| 60% | −4.2% (p 0.34) | **−24.6% (p < 0.001)** | **−21.3% (p < 0.001)** | −4.7% (p 0.14) |
| 100% | +3.0% (p 0.54) | **−12.2% (p 0.047)** | **−14.8% (p 0.015)** | −2.9% (p 0.37) |

With the 300 s release, spreads are 60–330 veh-h because junction lock-ups are left to spread.
The 120 s run above has spreads of 9–22 for the app rules, and it is the one that resolves
Hive against UE.

### Reading
1. **Routing guidance works on calibrated traffic.**
   - With 60% adoption, total vehicle-hours fall by about 26% with either app, in every one of
     30 seeds.
   - Without guidance, about 100 vehicles never manage to enter the network. With guidance,
     none fail to enter.
2. **Hive's marginal-cost pricing does not beat selfish guidance here.**
   - It is 1–2% worse, and the difference is significant.
   - The gap shrinks as η rises, that is, as Hive spreads drivers less and behaves more like
     plain best-route guidance.
   - Under 300 s gridlock noise, Hive looked a few percent better. That was noise, and it went
     away once lock-ups were released.
3. **Live rerouting gives no meaningful gain without incidents.**
4. **Likely reason:** Hive prices congestion with a link-flow (BPR) term, but delay on España is
   dominated by signal and junction delay. Sending drivers to longer corridors therefore costs
   distance without relieving the delay that matters.
   - The synthetic network, where Hive did beat UE, is link-congestion dominated.
   - Pricing junction delay is the natural next step.

### Obstacles on the calibrated demand

The obstacle file is `examples/obstacles_espana_mmda.json`:
- It has the same 12 España obstacles as the synthetic study.
- The two timed incidents are stretched to the one-hour window: the stalled jeepney runs 480–1920 s and
  the Maceda road repair 1200–3600 s.
- Runs use 60% app use, gridlock release 120 s and 30 seeds, with 30/30 complete runs per rule.

```bash
python -m pipeline.mmda_batch --seeds 11-40 --penetration 0.6 --teleport 120 \
    --obstacles examples/obstacles_espana_mmda.json --workers 4
```

| Rule | Veh-h mean (sd) | Median | Unfinished | Never in | App users' loss (s) | Others' loss (s) |
|---|---|---|---|---|---|---|
| No app (fixed) | 917.7 (51.4) | 918.5 | 794.1 | 148.2 | 285.1 | 316.6 |
| Selfish app (UE) | 720.8 (33.3) | 718.6 | 332.8 | 22.0 | 206.2 | 280.3 |
| Hive | 707.7 (37.0) | 701.5 | 279.5 | 9.3 | 205.2 | 276.9 |
| UE + reroute | **676.4** (29.9) | 667.4 | 265.3 | 12.9 | 188.7 | 266.1 |
| Hive + reroute | 689.4 (37.1) | 680.5 | 263.6 | 16.5 | 189.4 | 278.7 |

Paired comparisons:
- **Hive vs UE:** −1.8%, lower in 22/30 seeds, p = 0.020.
- **Hive + reroute vs UE + reroute:** +1.9% (Hive worse), lower in 8/30 seeds, p = 0.043.
- **Hive vs no app:** −22.9%, lower in 30/30 seeds. **UE vs no app:** −21.5%, 30/30.

**Reading:**
- With capacity taken away by obstacles, Hive's departure rule beats selfish routing and strands fewer
  vehicles. This is the setting the link-based cost was designed for.
- Rerouting helps both rules: −6.2% for UE and −2.6% for Hive.
- Hive's cautious rerouting (gain thresholds, cooldown, +2 s charge on the new route) gains less than
  plain selfish rerouting.

## Experiments on the calibrated demand
Commands:
- `python -m pipeline.run_scenarios --scenario <name> --demand mmda --level 0.5 --penetration 0.3 --seed <s>`
- `python -m pipeline.mmda_evaluate data/out/AM_x0.5_p0.3_s*`

Setup:
- A share of cars and motorcycles use the app (`--penetration`). Their ids start with `app_`,
  and only they are routed.
- Everyone else, and every jeepney, bus, truck and tricycle, keeps the route the counts implied.
- `fixed` is the no-app baseline.

First runs, before the arterial-first change, at 50% AM and 30% penetration. These are total vehicle-hours over the whole population;
unfinished trips are in brackets.

| Seed | fixed (no app) | UE (selfish app) | Hive | UE + live reroute | Hive + live reroute |
|---|---|---|---|---|---|
| 11 | 604.6 (272) | 726.9 (306) | 570.4 (61) | 711.8 (165) | 740.2 (283) |
| 12 | 863.0 (606) | 576.9 (53) | 616.0 (116) | 632.6 (151) | 610.2 (138) |
| 13 | 612.4 (309) | 551.0 (51) | 721.6 (203) | 598.0 (53) | 634.9 (171) |
| Mean | 693.3 | 618.3 | 636.0 | 647.5 | 661.8 |

**Reading:**
- On the calibrated demand, differences between seeds (about 550 to 860 vehicle-hours) are larger
  than differences between rules. Each run's outcome is set mostly by whether and where a
  junction locks up. The number of unfinished trips ranges from 51 to 606 for the same rule.
- With 3 seeds, no rule is distinguishable from another. Every app rule averages below the no-app
  baseline.
- Hive's advantage on the synthetic demand (all vehicles on the app, 16 OD pairs) is not yet
  shown here.

### With arterial-first alternatives (current code)
The app users' alternatives are now found arterials first (`minor_penalty = 3` in
`pipeline.mmda_scenario`). Before, the second and third routes ran 30–50% along residential
streets; now they average 9% and 15%. Selfish (UE) vs Hive, 6 seeds, 50% AM, 30% penetration:

| Seed | UE veh-h (unfinished) | Hive veh-h (unfinished) |
|---|---|---|
| 11 | 645.3 (153) | 611.4 (76) |
| 12 | 755.0 (210) | 555.1 (12) |
| 13 | 710.2 (270) | 1051.4 (564) |
| 14 | 1019.9 (508) | 684.7 (225) |
| 15 | 634.0 (124) | 682.2 (204) |
| 16 | 772.4 (872) | 644.6 (94) |
| Mean | 756.1 (356) | 704.9 (196) |

- Hive is lower in 4 of 6 seeds, with a mean saving of 6.8%.
- The difference is not yet significant (Wilcoxon p = 0.69, n = 6), and one bad seed (13) weighs
  heavily.
- The full 30-seed batch decides it:

```bash
python -m pipeline.mmda_batch --seeds 11-40 --level 0.5 --penetration 0.3
```

### 30 seeds (run on the MacBook, Dec 24)
`python -m pipeline.mmda_batch --seeds 11-40 --level 0.5 --penetration 0.3`, giving AM demand at
50% of the counted peak with 30% of cars and motorcycles on the app.

| Scenario | Veh-h mean | Median | Unfinished | App users' time loss (s) | Others' time loss (s) |
|---|---|---|---|---|---|
| fixed (no app) | 760.1 | 685.2 | 625.1 | 279.0 | 274.2 |
| UE (selfish app) | 702.2 | 639.0 | 363.5 | 173.7 | 279.3 |
| Hive | 682.5 | 617.9 | 328.1 | 169.9 | 265.5 |
| UE + live reroute | 653.0 | 619.7 | 238.4 | 171.7 | 261.2 |
| Hive + live reroute | 708.1 | 679.8 | 444.1 | 182.0 | 262.4 |

Paired comparisons (Wilcoxon signed-rank, n = 30):
- **Hive vs no app:** 10.2% fewer vehicle-hours, lower in 21/30 seeds, p = 0.045. This is the only
  significant difference.
- **Selfish app vs no app:** 7.6% fewer, lower in 20/30 seeds, p = 0.15.
- **Hive vs selfish app:** 2.8% lower on average, but the median favours selfish; Hive was lower
  in 12/30 seeds, p = 0.99. No difference.
- **Hive + reroute vs UE + reroute:** 8.4% higher, lower in 12/30 seeds, p = 0.12.

### Live rerouting on the MMDA demand
- Every reroute decision was logged on seed 12. 58% of reroutes moved app users onto new
  residential streets.
- Those detours looked about 3 minutes faster, because an empty street reads as free-flowing. They
  were not faster: the turn back onto the arterial has to yield, and the streets jammed. Hive +
  reroute ended at 850 vehicle-hours, against 555 for Hive without rerouting.
- As a test, detours on the MMDA demand were limited to at most 5 s of free-flow time on new
  residential streets. This applied to UE + reroute too, since it uses the same controller.
- Four seeds after the change:

| Seed | UE | Hive | Hive + reroute (before) | Hive + reroute (after) |
|---|---|---|---|---|
| 11 | 645.3 | 611.4 | — | 1148.5 (864 unfinished) |
| 12 | 755.0 | 555.1 | 849.5 | 537.8 |
| 13 | 710.2 | 1051.4 | — | 558.0 |
| 14 | 1019.9 | 684.7 | — | 656.0 |

The change helped on three seeds out of four. Seed 11 locked up anyway.

**The 30-seed rerun reversed this, and the change was removed.**

| Scenario | Before the change | With the change |
|---|---|---|
| UE + reroute | 653.0 veh-h (238 unfinished) | 757.6 (454) |
| Hive + reroute | 708.1 (444) | 720.4 (378) |

- With the change, Hive + reroute was 4.9% below UE + reroute (lower in 15/30 seeds, p = 0.87).
- Neither rerouting rule beat its rule without rerouting. Non-users lost more time with either
  rerouting rule (294–320 s against 266–279 s).
- The 4-seed check was misleading, a direct lesson in this demand's seed variance.
- **Conclusion:** live rerouting does not help on the calibrated demand when there is no incident.
  Its value on the synthetic network came with obstacles, which is the case still to test on the
  MMDA demand.

### Penetration sweep (30 seeds each, 50% AM)
Veh-h difference, with the share of seeds where the rule was lower in brackets.

| App use | Hive vs UE | Hive vs no app | UE vs no app |
|---|---|---|---|
| 10% | −0.4% (15/30, p 0.75) | −3.1% (p 0.69) | −2.7% (p 0.64) |
| 30% | −2.8% (12/30, p 0.99) | **−10.2% (p 0.045)** | −7.6% (p 0.15) |
| 60% | −4.2% (15/30, p 0.34); unfinished 90 vs 130 | **−19.2% (26/30, p < 0.001)** | **−15.6% (p 0.003)** |
| 100% | +3.1% (12/30, p 0.50) | −5.9% (p 0.72) | −8.8% (p 0.36) |

**Reading:**
- Routing guidance reduces total travel time on the calibrated demand, most at 60% adoption.
- Hive's system-aware pricing adds 0–4% over selfish guidance, which is not statistically
  significant. At 100% adoption, both rules lose most of the benefit.
- The no-app runs are the same demand in every batch, yet their 30-seed mean ranged from 751 to 817
  veh-h, about ±4% from lock-ups alone. Differences under about 8% are inside that noise.

### Gridlock release
- SUMO lifts a vehicle out after it has stood blocked for `--time-to-teleport` seconds. The
  default here is 300.
- A 5-minute release lets a locked junction spill back across the network, and that is the main
  source of seed-to-seed variance.
- 120 s (`--teleport 120`) stands in for a traffic enforcer clearing a blocked box. The
  calibration holds with it:

| Demand, gridlock release 120 s | Movements with GEH < 5 | Mean GEH |
|---|---|---|
| 50% AM | 23/23 | 0.31 |
| 50% PM | 23/23 | 0.46 |
| 60% AM | 21/23 | 0.78 |
| 70% AM | 19/23 | 1.45 |

The reports are in `data/out/validation_{AM,PM}_lerma-lacson-blumentritt_x0.5_tp120.json`.

**Next:**
- 30 seeds per condition (`pipeline.mmda_batch`), to get the means and paired differences.
- Junction lock-ups are rare events that need many seeds.
- Penetration levels 10–100% and demand levels 0.4–0.6.
- Check the corridor sets discovered for the 27 MMDA OD pairs. Some may route through residential
  streets.
