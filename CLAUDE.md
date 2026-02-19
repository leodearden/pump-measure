# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project purpose

`pump-measure` is a scientific instrument control script for characterising peristaltic pump behaviour. It drives pumps via a Smoothieboard (running G-code over USB serial) and measures the resulting fluid mass on a top-pan balance (connected via a second serial port). Results are saved as CSV files and analysed in a Jupyter notebook.

## Running the measurement script

```bash
source .venv/bin/activate
python pump-measure.py [options]
```

Key arguments:
- `--pump/-p X|Y|Z` — which pump axis to test
- `--fluid/-f water|S350` — adjusts test parameter sets
- `--test-scope/-s full|short|verification` — breadth/depth trade-off
- `--broad/-b N` — repeats per parameter combo in the broad suite (default 10)
- `--deep/-d N` — repeats for the deep suite (default 0, i.e. skip)
- `--controller/-c GLOB` — serial port for the Smoothieboard (default `/dev/tty.usbmodem*`)
- `--top-pan-balance/-t PORT` — serial port for balance (default `/dev/tty.usbserial`)
- `--result-path/-r DIR` — directory for output CSVs (must exist)
- `--wait/-w SECS` — settle time after pumping before weighing (default 2.5)
- `--mass-per-rev FLOAT` — grams delivered per revolution (default -0.69, negative = pump fills beaker on forward move)
- `--setting-rate RPM` — speed used when repositioning to the initial mass (default 100)
- `--calibrate-wait/-W` — auto-calibrate settle time before running tests
- `--calibrate-mass-per-rev/-M` — auto-calibrate mass-per-rev before running tests
- `--find-neutral-origin/-N` — binary-search for the mass reading with minimum drift
- `--skip N` — skip the first N tests (useful for resuming interrupted runs)

## Analysing results

Open and run the Jupyter notebook:

```bash
source .venv/bin/activate
jupyter notebook analyse/analyse-measurements.ipynb
```

The notebook reads a `pump-measure.*.csv` from `analyse/data/`, computes per-row mean/std/CoV of forward and reverse mass deltas, and writes a matching `summary.*.csv`. `summarise_all()` processes every file in `analyse/data/`.

## Architecture

### Hardware interfaces

- **Pump controller (Smoothieboard)**: connected via `printrun.printcore` (from the `Printrun/` submodule). Commands use G-code relative-positioning: `G0 {axis}{revolutions} F{rate_rpm}`. Axes X, Y, Z correspond to three peristaltic pumps.
- **Top-pan balance**: raw serial at 9600 baud, 0.5 s timeout. Continuously emits lines containing a reading like `123.456g`. Parsed by `parse_weight()`.

### Test execution flow

1. `set_to_weight()` repositions the balance to the target initial mass (iterative open-loop control, up to 4 correction passes via `set_to_weight_iterated`).
2. `Test.run()` cycles through `repeats` repetitions. Each repetition: reset to initial mass, read `weight_before`, send a forward G-code move, sleep for `duration + wait_s`, read `weight_after`; then repeat in reverse.
3. Columns written per repetition: `T{nnn}_F_before`, `T{nnn}_F_after`, `T{nnn}_F_d` (delta), `T{nnn}_F_n`/`_x` (min/max), and matching `R_*` columns, plus `T{nnn}_drift` (end − start of the full rep).

### Output file naming

```
pump-measure.{pump}.{fluid}.{scope}.{name}.{test_type}.{UTC_timestamp}.csv
```

e.g. `pump-measure.Y.S350.full.myrun.broad.2025-03-12T11:00:00.csv`

### Key functions

| Function | Purpose |
|---|---|
| `read_weight(sio, ser)` | Drain stale serial data, return a single fresh weight reading |
| `turn_pump(pump, rate, revs, wait)` | Send G0 command and sleep for motion + settle time |
| `set_to_weight(...)` | Drive balance to a target mass via iterative pump moves |
| `calibrate_mass_per_rev(...)` | Empirically measure grams per revolution |
| `calibrate_wait(...)` | Measure balance settling time after a pump impulse |
| `generate_tests(...)` | Build the test matrix, filtering out parameter combos that exceed `max_duration` |

### Dependencies

- Python 3.12, virtualenv at `.venv/`
- `pyserial`, `numpy`, `pandas`, `matplotlib`, `jupyter`
- `printrun.printcore` — imported from the `Printrun/` subdirectory (a separate git repo checked out in-tree, not installed as a package)

`analyse/deep.py` is a legacy Python 2 script (uses `print` statements and `.iterkeys()`); it is superseded by the notebook.
