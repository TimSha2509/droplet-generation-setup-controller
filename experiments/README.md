# Experiments

Each experiment is one YAML file. Run it with:

```bash
uv run droplet run experiments/<your_file>.yaml
```

## Field Reference

| Field | Type | Unit | Description |
|---|---|---|---|
| `experiment_id` | string | - | Free-form identifier; appears in the output folder name. |
| `nozzle_id` | string | - | Free-form nozzle identifier. |
| `vibrometer.factor_um_per_v` | float > 0 | um/V | Calibration factor; multiplied by Vpp on CH1 to get peak-to-peak displacement. |
| `sweep.speeds_rpm` | list[int > 0] | rpm | Pump speeds used in the full cross-product. Use either this or `sweep.target_mass_flows_g_per_h`, not both. |
| `sweep.target_mass_flows_g_per_h` | list[float > 0] | g/h | Target mass flows resolved to RPM using `flow_rate.model_path`. |
| `sweep.frequencies_hz` | list[float > 0] | Hz | Driving frequencies used in the full cross-product. |
| `sweep.frequency_interval_hz` | [start, stop] | Hz | Inclusive frequency interval. Use instead of `frequencies_hz`. |
| `sweep.frequency_resolution_hz` | float > 0 | Hz | Spacing for `frequency_interval_hz`; it must divide the interval exactly. |
| `sweep.amplitudes_vpp` | list[float > 0] | Vpp | Driving amplitudes used in the full cross-product. Use either this or `sweep.displacements_um`, not both. |
| `sweep.displacements_um` | list[float > 0] | um | Target peak-to-peak displacement values. Requires `displacement.model_path`; resolved to Vpp before the run. |
| `sweep.relative_displacements` | list[0 < float <= 1] | fraction | Fractions of the calibrated maximum displacement at each frequency. Use instead of `amplitudes_vpp` and `displacements_um`. |
| `sweep.hold_s` | float > 0 | s | Total time spent at each combination. Imaging duration = `hold_s - stabilization_s`. |
| `sweep.random` | bool | - | Default `false`. If `true`, the full cross-product is executed in deterministic Fisher-Yates shuffled order using Python `random.Random(seed=0)`. Folder names keep the same `combo_NNN_rpm...` structure. |
| `sweep.base_measurement` | bool | - | Default `false`. If `true`, add one measurement per pump setting with generator output disabled and frequency, amplitude, and target displacement recorded as zero. Uses the same hold and capture timing. Comes first for each pump setting in ordered runs; participates in the shuffle when `random: true`. |
| `timing.stabilization_rpm_change_s` | float >= 0 | s | Wait time after a pump speed change. |
| `timing.stabilization_freq_change_s` | float >= 0 | s | Wait time after a frequency-only change. |
| `timing.stabilization_amp_change_s` | float >= 0 | s | Wait time after an amplitude-only change. |
| `timing.image_interval_s` | float > 0 | s | Time between camera triggers. |
| `timing.camera_latency_tolerance_s` | float >= 0 | s | Extra wait after the planned imaging window before declaring the camera done. |
| `timing.wait_time_camera` | float >= 0 | s | Extra wait after a successful imaging step before moving to the next combo folder. Use this to let camera buffers clear before DigiCamControl switches folders. Default `0.0`. |
| `limits.max_speed_rpm` | int > 0 | rpm | Hard cap; sweep validation rejects speeds above this. |
| `displacement.model_path` | path or null | - | Calibration model JSON used for displacement-mode runs. Required when `sweep.displacements_um` is set. Calibration writes here when provided. |
| `displacement.max_voltage_table_path` | path or null | - | CSV file with `Frequency [Hz]` and `max. Voltage [V]` columns for calibration safety limits. Comma, semicolon, and tab delimiters are accepted. |
| `displacement.amplifier_gain` | float > 0 | - | Default `2.0`. CSV max voltages are divided by this gain before setting the function generator. |
| `displacement.calibration_start_hz` | float > 0 | Hz | Default `10.0`. First calibration frequency. |
| `displacement.calibration_stop_hz` | float > 0 | Hz | Default `120.0`. Last calibration frequency. |
| `displacement.calibration_step_hz` | float > 0 | Hz | Default `10.0`. Calibration frequency increment. |
| `displacement.voltage_steps` | int > 0 | - | Number of positive voltage steps from `max/N` through max at each frequency. |
| `displacement.measurement_s` | float > 0 | s | Default `10.0`. Measurement duration per calibration or validation point. |
| `displacement.scope_interval_s` | float > 0 | s | Default `0.5`. Time between oscilloscope measurements during calibration or validation. |
| `displacement.validation_enabled` | bool | - | If `true`, validate unique frequency/displacement pairs before running. |
| `displacement.validation_threshold_percent` | float > 0 | % | Default `10.0`. Warnings are printed when validation exceeds this percent error. |
| `flow_rate.model_path` | path or null | - | Linear RPM/mass-flow calibration JSON. Required for target mass-flow sweeps. |
| `flow_rate.calibration_start_rpm` | int > 0 | rpm | First calibration speed. Default `300`. |
| `flow_rate.calibration_steps` | int >= 2 | - | Number of calibration points. Default `3`. |
| `flow_rate.calibration_step_rpm` | int > 0 | rpm | RPM increment between points. Default `300`. |
| `flow_rate.pre_measurement_run_s` | float >= 0 | s | Pump run-in before the starting weight window. Default `30`. |
| `flow_rate.measurement_s` | float > 0 | s | Time between centers of the start/end median windows. Default `100`. |
| `flow_rate.median_samples` | int >= 1 | - | Scale readings per median window. Default `4`. |
| `flow_rate.median_sample_interval_s` | float > 0 | s | Interval between median-window readings. Default `5`. |
| `flow_rate.allow_extrapolation` | bool | - | Permit targets outside the measured flow range. Default `false`. |
| `devices.pump.port` | string | - | COM port on Windows or `/dev/tty...` on Linux/macOS. |
| `devices.pump.baudrate` | int > 0 | baud | Default `9600`. |
| `devices.oscilloscope.visa_resource` | string | - | VISA resource string from `droplet list-devices`. |
| `devices.oscilloscope.timeout_ms` | int > 0 | ms | SCPI query timeout. |
| `devices.camera.digicam_url` | string | - | DigiCamControl HTTP server URL. Default `http://localhost:5513`. |
| `devices.camera.request_timeout_s` | float > 0 | s | HTTP request timeout. |
| `devices.camera.trigger_backend` | `digicam` or `arduino` | - | Trigger source. `digicam` uses DigiCamControl for folder setting and shutter trigger. `arduino` uses DigiCamControl for folder setting and an Arduino serial shutter trigger. Default `digicam`. |
| `devices.camera.shutter_port` | string or null | - | Arduino serial port. Required when `trigger_backend: arduino`. |
| `devices.camera.shutter_baudrate` | int > 0 | baud | Arduino serial baudrate. Default `9600`. |
| `devices.camera.shutter_pulse_ms` | int > 0 | ms | Shutter pulse sent as `shoot <ms>`. Default `300`. |
| `devices.camera.shutter_read_timeout_s` | float > 0 | s | Timeout while waiting for the Arduino `OK shoot...` response. Default `2.0`. |
| `devices.function_generator.port` | string | - | Function generator serial port. |
| `devices.function_generator.channel` | `1` or `2` | - | Function generator output channel. Default `1`. |
| `devices.function_generator.baudrate` | int > 0 | baud | Default `115200`. |
| `devices.scale.enabled` | bool | - | If `false`, scale is not opened and `scale.csv` is not written. |
| `devices.scale.port` | string or null | - | Scale serial port. Required by real hardware when `enabled: true`. |
| `devices.scale.baudrate` | int > 0 | baud | Default `1200`. |
| `devices.scale.interval_s` | float > 0 | s | Time between scale reads. |
| `output.base_dir` | path | - | Parent directory for run outputs. The actual run folder is `<UTC-timestamp>__<experiment_id>` inside it. |

## Tips

* Run `uv run droplet validate <yaml>` after editing to catch typos and missing fields.
* Use `--simulate` for a dry run with fake hardware:
  ```bash
  uv run droplet run experiments/example_hpmc.yaml --simulate
  ```
* Use `--dry-run` to preview the exact sweep order before touching hardware.
* The shipped `example_hpmc.yaml` is a working reference. Copy and edit it for your runs.

## Arduino shutter trigger

DigiCamControl still handles image download and per-combo folder routing. To trigger
the camera through the Arduino remote-shutter sketch, set the camera trigger backend
and choose the Arduino COM port. Upload `docs/arduino_shutter_controller_v2.ino`
to the Arduino; the Python driver expects its `READY shutter-v2` protocol.

```yaml
timing:
  wait_time_camera: 5

devices:
  camera:
    digicam_url: "http://localhost:5513"
    trigger_backend: arduino
    shutter_port: COM7
    shutter_baudrate: 9600
    shutter_pulse_ms: 300
```

## Displacement mode

Use peak-to-peak displacement targets by replacing `sweep.amplitudes_vpp` with
`sweep.displacements_um` and pointing to a calibration model:

```yaml
sweep:
  speeds_rpm: [1125, 1175]
  frequencies_hz: [10.7, 20, 30]
  displacements_um: [1000, 1500]
  hold_s: 120

displacement:
  model_path: ./DATA/displacement_calibration.json
  max_voltage_table_path: ../VIBROMETER/CALIBRATION_V2/MaxDisplacement_init.csv
  amplifier_gain: 2.0
  calibration_start_hz: 10.7
  voltage_steps: 5
  measurement_s: 10
  validation_enabled: true
  validation_threshold_percent: 10
```

Run `uv run droplet calibrate-displacement <yaml>` first to create the model,
then `uv run droplet run <yaml> --validate-displacement` to check the target
points before the actual experiment.

If a measured displacement point dips below the previous voltage step during
calibration, it is omitted from the usable model. The unfiltered measurements
are kept next to the model as `<model-name>.raw.csv`.

## Flow-rate mode

Place the pump source vessel on the scale, enable the scale, and configure the
calibration RPM grid. Each point stops the pump, runs it for the configured
run-in time, and calculates mass flow from `start_weight - end_weight`.

```yaml
sweep:
  target_mass_flows_g_per_h: [100, 200, 300]
  frequencies_hz: [3, 6, 10]
  amplitudes_vpp: [2, 3]
  hold_s: 120

flow_rate:
  model_path: ./DATA/flow_rate_calibration.json
  calibration_start_rpm: 300
  calibration_steps: 3
  calibration_step_rpm: 300
  pre_measurement_run_s: 30
  measurement_s: 100
  median_samples: 4
  median_sample_interval_s: 5
  allow_extrapolation: false
```

Run `uv run droplet calibrate-flow-rate <yaml>`. Every calibration writes JSON,
CSV raw data, and a JPG graph into a timestamped `<timestamp>__flow_rate_calibration`
folder, so previous runs are retained. When `flow_rate.model_path` is configured,
that JSON is also updated as the stable latest model used by experiments. The graph
shows the measured points, fitted line, equation, and R2. The fitted slope must be
positive and at least two points are required. Target flows outside the measured
range are rejected unless extrapolation is enabled.

### Displacement calibration voltage and extrapolation

Set `displacement.calibration_min_voltage_vpp` to choose the first function-generator
voltage measured at every calibration frequency. The remaining voltage points are
evenly spaced up to that frequency's safe maximum. If omitted, the legacy first
point of `safe maximum / voltage_steps` is retained.

Set `displacement.allow_extrapolation: true` to permit linear extrapolation for
target displacements below the calibrated range. Targets above the calibrated
range and frequencies outside the calibrated frequency range remain invalid.
