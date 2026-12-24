# MMDA count data — España Boulevard

Transcribed by hand from the scanned MMDA sheets (`Espana_Blvd_AADT_2020-2024.pdf`, `Espana_Boulevard.pdf`).
Every row was checked: vehicle classes add up to the printed total, and every approach total and exit total
printed on the sheets equals the sum of its movements.

| File | What it holds |
|---|---|
| `aadt_espana_2020_2024.csv` | Annual average daily traffic per España segment, 2020–2024, by vehicle class |
| `tmc_lerma_2024-11-13.csv` | Turning counts, España–N. Reyes–Lerma, Nov 13 2024 (sheet says Friday; the date was a Wednesday): 06–20 h, AM 07–08, PM 17–18 |
| `tmc_lacson_2023-10-23.csv` | Turning counts, España–A.H. Lacson, Mon Oct 23 2023: 06–20 h, AM 08–09, PM 17–18 |
| `tmc_blumentritt_2023-05-25.csv` | Turning counts, España–Blumentritt, Thu May 25 2023: 06–20 h, AM 09–10, PM 15–16 |

Columns: `car, puj` (jeepney), `bus` (MMDA "Pub"), `uv` (UV Express), `taxi, truck, trailer, mc` (motorcycle),
`tricycle, total` (motor vehicles), `bike` (bicycles, not in `total`).

Legs (`from_leg`, `to_leg`):
- **Lerma:** W = Quezon Blvd / Lerma, E = España toward P. Noval, SW = N. Reyes (toward C.M. Recto), S = P. Paredes.
- **A.H. Lacson:** N = España toward M. de la Fuente / Blumentritt, S = España toward P. Noval / Lerma,
  W = A.H. Lacson (P. Florentino side), E = A.H. Lacson (S.H. Loyola side).
- **Blumentritt:** N = España toward Welcome Rotonda, S = España toward A. Maceda,
  W = Dapitan side, E = Sto. Tomas / Blumentritt side. Flow `10a` is a U-turn from the E leg.

Correction made during transcription: Lacson flow 2 (06–20 h) bus count reads like "36" on the scan; it must be
38 for the row total (2,043) and the south-approach total (bus 357) to hold.
