# Changelog

## Unreleased - 2026-12-03

Compared with `origin/codex/changelog-controller-updates` at `059bbd0`.
The local branch and fetched GitHub branch had no committed differences;
this entry describes the local working-tree changes.

### Added

- Added `droplet calibrate-flow-rate` to calibrate pump RPM against source-vessel
  weight loss, fit a linear mass-flow model with an intercept and R2, and export
  timestamped JSON, CSV, and JPG artifacts while maintaining a latest-model JSON.
- Added target mass-flow sweeps resolved to RPM with calibrated-range and pump
  speed checks. Target mass flow is carried through experiment state, CSV rows,
  and step metadata.
- Added lower-median weight-window selection using the selected readings' own
  timestamps, scale-read retries, paired-flow percentile bars, and compatibility
  with older flow models without stored sampling windows.
- Added inclusive frequency intervals with an exact resolution, relative
  displacement targets, and optional baseline measurements with generator output
  disabled. Baselines participate in deterministic sweep randomization.
- Added configurable minimum displacement-calibration voltage, optional
  extrapolation below the calibrated displacement range, and per-frequency JPG
  calibration plots showing accepted/rejected points, fitted lines, and R2.
- Added interactive iterative voltage adjustment for displacement-validation
  failures, bounded by iteration count, minimum voltage step, and safe voltage
  limits. Successful corrections apply to the current run without replacing the
  calibration model.
- Added flow-rate and screening experiment examples, an Arduino IDE-compatible
  shutter sketch directory, and regression coverage for calibration, sweep axes,
  baseline execution, serial behavior, and metadata.

### Changed

- Kept Arduino serial read timeouts fixed while the port is open, using polling
  and overall deadlines to avoid Windows USB-UART timeout reconfiguration issues.
- Stopped discarding the first scale line after clearing its input buffer.
- Updated experiment configurations and documentation for the expanded sweep and
  calibration options; added Matplotlib and its locked dependencies for plots.
- Changed configured output/model path normalization to preserve symlink paths
  and added alternate artifact filenames when calibration outputs are locked.

### Validation

- `uv run --extra dev pytest -q`: 243 passed, 2 failed. The full-sweep integration
  test expects eight combinations but the current mini YAML defines two; the
  screening YAML test expects 2.8–3.0 Hz but the example now defines 8–15 Hz.
- Repository checks report 5 Ruff lint errors, 16 files needing formatting, and
  10 mypy errors (camera-worker logger typing and displacement test doubles).
- `git diff --check` passed. Real hardware was not exercised.

## Unreleased - 2026-06-24

### Changed

- Reworked the Arduino shutter v2 sketch to parse serial commands with a
  fixed-size character buffer instead of heap-allocating `String` objects,
  preventing repeated continuous-capture commands from being corrupted on the
  controller.
- Updated the active glycerol and displacement experiment YAMLs for the current
  timestamped glycerol test setup, COM-port assignments, and displacement
  frequency list.

## Unreleased - 2026-06-23

Compared with `origin/codex/changelog-controller-updates`.

### Added

- Added the `docs/arduino_shutter_controller_v2.ino` sketch with a nonce-based
  serial protocol (`READY shutter-v2`, `ping <id>`, `press <id>`,
  `release <id>`, and `shoot <ms> <id>`).
- Added a runtime-checkable `ContinuousCamera` protocol so camera backends can
  expose press/release capture windows without changing DigiCamControl or fake
  camera behavior.
- Added CLI validation that rejects fully real runs when the Arduino shutter
  port is also assigned to another real serial device such as the pump, function
  generator, or scale.
- Added tests for Arduino startup handshakes, nonce-matched responses, stale
  response handling, retry exhaustion, continuous press/release capture, and COM
  port conflict validation.

### Changed

- Reworked the Arduino camera backend to require the v2 startup handshake,
  clear stale serial input, use command IDs, retry commands up to five total
  attempts, and ignore stale responses from earlier command IDs.
- Changed Arduino-backed imaging from repeated `shoot` commands to one
  `press` command at the start of the imaging window and one `release` command
  at the end.
- Updated camera capture orchestration to use continuous press/release mode only
  for cameras that implement `ContinuousCamera`; DigiCamControl and fake cameras
  still use the existing interval-based trigger loop.
- Updated Arduino shutter documentation and experiment examples to point to the
  v2 sketch and Arduino trigger configuration.

### Notes

- Local generated outputs such as `DATA_TEST/`, `Thumbs.db`, exploratory plots,
  and personal experiment files are not part of this changelog entry.

## Unreleased - 2026-06-19

### Added

- Added displacement-mode sweeps with `sweep.displacements_um`, calibration-model
  loading, and resolved function-generator Vpp values.
- Added `droplet calibrate-displacement` to build frequency/voltage/displacement
  calibration JSON and CSV artifacts from oscilloscope readings.
- Added frequency-dependent max-voltage safety limits from CSV tables with
  amplifier gain confirmation before calibration and validation.
- Added optional pre-run displacement validation with terminal error reporting
  and warnings above the configured percent threshold.

### Changed

- Extended run metadata and CSV rows with target displacement alongside resolved
  Vpp values when displacement mode is active.
- Removed the spreadsheet dependency from calibration limit loading.
- Calibration now filters non-monotonic voltage/displacement points before
  writing the usable displacement model and keeps raw calibration rows in a
  `.raw.csv` file when filtering was needed.

## Unreleased - 2026-06-18

### Added

- Added deterministic sweep randomization with `sweep.random`, preserving stable
  combo folder names while executing the full cross-product in a seeded
  Fisher-Yates order.
- Added Arduino shutter triggering as an alternate camera backend while keeping
  DigiCamControl responsible for output-folder routing.
- Added camera timing support with `timing.wait_time_camera` so runs can pause
  between completed imaging steps before switching to the next combo.
- Added tests for randomized sweep order, recomputed stabilization change flags,
  Arduino trigger behavior, camera wait handling, and config validation.

### Changed

- Updated CLI dry-run output and generated config templates to show the sweep
  randomization setting.
- Updated orchestration so execution order is tracked independently from
  stable combo indices.
- Refreshed experiment examples and documentation for the current sweep schema,
  Arduino shutter configuration, and camera wait timing.

### Notes

- Local generated outputs such as `DATA_TEST/`, `Thumbs.db`, and exploratory
  plots are not part of this changelog entry.
