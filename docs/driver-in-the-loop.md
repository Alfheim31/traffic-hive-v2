# Driver-in-the-loop mode

A tester drives one car in the live simulation and relies on Traffic Hive for directions. This
mode supports the pilot test in Chapter 3: it measures how drivers use the recommendations, and
it collects a System Usability Scale (SUS) score.

## Running it

```bash
python -m server.app --serve
# open http://localhost:8000/hive-out/drive.html
```

1. Type the tester's name or code, then press **Start**. 1× is true real time.
2. Press **Drive a car** on the phone to take a car that has just set off. You can also click a car
   on the Traffic Hive map.
3. Drive the car with these controls:

   | Key | Action |
   |---|---|
   | ↑ / ↓ | Raise or lower your target speed by 5 km/h |
   | Space | Stop |
   | A | Let the car choose its own speed |
   | ← / → / Enter | Take the left / right / straight road at the next junction |
   | 1–4 | Pick a road from the list on the phone |

   With no choice made, the car follows the recommended road (marked ✓). SUMO keeps the car safe:
   it still stops behind other cars and at red lights.
4. When you arrive, the page shows two times: yours, and the same car on the selfish app (its twin
   in the left simulation, which drives itself). Then the ten SUS statements appear.

## What the app does

- **Recommended route:**
  - From the car's current road, up to three structurally different routes to its destination are
    found. Arterials are tried first (`pipeline.corridors.discover`, `minor_penalty = 3`).
  - Each route is priced with the Traffic Hive rule: the marginal cost `T0 + (n+1)(T − T0)`, from
    measured travel times, among routes no slower than `(1 + ε) ×` the fastest (ε = 0.25).
  - The cheapest route is recommended.
- **Recalculation:** every 5 simulated seconds, right after the tester takes a turn the app did
  not recommend (planning then starts from the road the tester chose), and while the tester waits
  at a stop.
- **Changing the recommendation:**
  - A new route must cost at least 15% and 30 s less than the current one. This is the same
  hysteresis as the rerouting controller, so the phone does not flip between routes.
  - Because the Hive rule counts the delay a car adds to others, a change can save the driver
    little time. In that case the phone says so, instead of promising a saving.

## Records

| File | Contents |
|---|---|
| `data/live/drive_trips.jsonl` | One line per trip: tester, car, origin and destination, trip time, the selfish twin's trip time, turns away from the recommendation, recalculations, route changes, stops |
| `data/live/sus.jsonl` | One line per questionnaire: answers 1–5 and the SUS score, 0–100 (odd items score answer − 1, even items 5 − answer, sum × 2.5) |

Both files are git-ignored (`data/live/`), so test data stays on the machine that collected it.

## Limits
- The traffic is the synthetic live-mode demand (16 origin–destination pairs), not the MMDA
  calibrated demand. That keeps the run smooth at 1× on a laptop.
- The tester's car is the only one steered by a person. All other cars follow their rule.
- A turn chosen within 12 m of the junction is refused as too late.
