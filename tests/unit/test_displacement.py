from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from droplet_lab.config import DisplacementConfig
from droplet_lab.devices.base import ScopeMeasurement
from droplet_lab.devices.function_generator_fake import FakeFunctionGenerator
from droplet_lab.displacement import (
    CalibrationCurve,
    CalibrationMeasurement,
    CalibrationModel,
    ValidationResult,
    VoltageLimitPoint,
    _write_artifact_with_fallback,
    calibration_frequencies,
    filter_non_monotonic_measurements,
    iteratively_adjust_displacement_targets,
    load_calibration_model,
    load_voltage_limits_csv,
    maximum_displacement_um,
    resolve_displacement,
    resolve_sweep_relative_targets,
    safe_amplitude_limit_vpp,
    save_calibration_model,
    validate_calibration_model,
    voltage_steps,
    write_calibration_graphs,
)


def _model() -> CalibrationModel:
    return CalibrationModel(
        version=1,
        created_at_utc="2026-06-19T00:00:00Z",
        vibrometer_factor_um_per_v=1000.0,
        amplifier_gain=2.0,
        curves=[
            CalibrationCurve(
                frequency_hz=10.0,
                safe_max_amplitude_vpp=5.0,
                measurements=[
                    CalibrationMeasurement(1.0, 1.0, 1000.0, [1000.0]),
                    CalibrationMeasurement(3.0, 3.0, 3000.0, [3000.0]),
                ],
            ),
            CalibrationCurve(
                frequency_hz=20.0,
                safe_max_amplitude_vpp=4.0,
                measurements=[
                    CalibrationMeasurement(2.0, 1.0, 1000.0, [1000.0]),
                    CalibrationMeasurement(4.0, 2.0, 2000.0, [2000.0]),
                ],
            ),
        ],
    )


def test_locked_artifact_uses_timestamped_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intended = tmp_path / "displacement.csv"
    written: list[Path] = []

    def writer(_model: CalibrationModel, path: Path) -> None:
        if path == intended:
            raise PermissionError(path)
        written.append(path)

    monkeypatch.setattr(
        "droplet_lab.displacement.utc_now_filename_safe",
        lambda: "2026-07-27T13-00-00",
    )
    actual = _write_artifact_with_fallback(writer, _model(), intended)
    assert actual == tmp_path / "displacement_2026-07-27T13-00-00.csv"
    assert written == [actual]


def test_calibration_frequency_grid() -> None:
    cfg = DisplacementConfig(
        calibration_start_hz=10, calibration_stop_hz=30, calibration_step_hz=10
    )
    assert calibration_frequencies(cfg) == [10.0, 20.0, 30.0]


def test_voltage_steps_are_positive_and_end_at_max() -> None:
    assert voltage_steps(6.0, 3) == [2.0, 4.0, 6.0]


def test_voltage_steps_can_start_at_configured_minimum():
    assert voltage_steps(6.0, 3, min_amplitude_vpp=1.0) == [1.0, 3.5, 6.0]


def test_voltage_steps_reject_minimum_at_safe_maximum():
    with pytest.raises(ValueError):
        voltage_steps(6.0, 3, min_amplitude_vpp=6.0)


def test_safe_limit_applies_amplifier_gain_and_global_cap() -> None:
    limits = [
        VoltageLimitPoint(10.0, 12.0),
        VoltageLimitPoint(20.0, 20.0),
    ]
    assert safe_amplitude_limit_vpp(10.0, limits=limits, amplifier_gain=2.0) == 6.0
    assert safe_amplitude_limit_vpp(20.0, limits=limits, amplifier_gain=2.0) == 9.5
    assert safe_amplitude_limit_vpp(15.0, limits=limits, amplifier_gain=2.0) == 8.0


def test_safe_limit_reports_frequency_outside_voltage_table() -> None:
    limits = [
        VoltageLimitPoint(10.7, 12.0),
        VoltageLimitPoint(20.0, 20.0),
    ]

    with pytest.raises(ValueError, match="voltage-limit frequency value 10"):
        safe_amplitude_limit_vpp(10.0, limits=limits, amplifier_gain=2.0)


def test_resolve_displacement_interpolates_within_and_between_curves() -> None:
    assert resolve_displacement(_model(), frequency_hz=10.0, target_displacement_um=2000.0) == 2.0
    assert resolve_displacement(_model(), frequency_hz=15.0, target_displacement_um=1500.0) == 2.25


def test_resolve_displacement_rejects_out_of_range_target() -> None:
    with pytest.raises(ValueError, match="outside range"):
        resolve_displacement(_model(), frequency_hz=10.0, target_displacement_um=5000.0)


def test_resolve_displacement_extrapolates_below_range():
    result = resolve_displacement(
        _model(), frequency_hz=10.0, target_displacement_um=500.0, allow_extrapolation=True
    )
    assert result == 0.5


def test_maximum_displacement_interpolates_between_calibration_curves() -> None:
    assert maximum_displacement_um(_model(), 10.0) == 3000.0
    assert maximum_displacement_um(_model(), 15.0) == 2500.0


def test_relative_targets_scale_each_frequency_maximum(tmp_path: Path) -> None:
    model_path = tmp_path / "model.json"
    save_calibration_model(_model(), model_path)
    cfg: Any = SimpleNamespace(
        sweep=SimpleNamespace(
            relative_displacements=[0.5, 1.0],
            measurement_frequencies_hz=lambda: [10.0, 20.0],
        ),
        displacement=SimpleNamespace(model_path=model_path),
    )
    assert resolve_sweep_relative_targets(cfg) == {
        (10.0, 0.5): 1500.0, (10.0, 1.0): 3000.0,
        (20.0, 0.5): 1000.0, (20.0, 1.0): 2000.0,
    }


def test_validate_model_rejects_non_monotonic_curve() -> None:
    model = CalibrationModel(
        version=1,
        created_at_utc="2026-06-19T00:00:00Z",
        vibrometer_factor_um_per_v=1000.0,
        amplifier_gain=2.0,
        curves=[
            CalibrationCurve(
                frequency_hz=10.0,
                safe_max_amplitude_vpp=5.0,
                measurements=[
                    CalibrationMeasurement(1.0, 1.0, 1000.0, [1000.0]),
                    CalibrationMeasurement(2.0, 0.9, 900.0, [900.0]),
                ],
            )
        ],
    )
    with pytest.raises(ValueError, match="2 Vpp measured 900 um after 1 Vpp measured 1000 um"):
        validate_calibration_model(model)


def test_filter_non_monotonic_measurements_keeps_increasing_envelope() -> None:
    model = CalibrationModel(
        version=1,
        created_at_utc="2026-06-19T00:00:00Z",
        vibrometer_factor_um_per_v=1000.0,
        amplifier_gain=2.0,
        curves=[
            CalibrationCurve(
                frequency_hz=60.7,
                safe_max_amplitude_vpp=5.0,
                measurements=[
                    CalibrationMeasurement(1.0, 1.0, 1000.0, [1000.0]),
                    CalibrationMeasurement(2.0, 0.9, 900.0, [900.0]),
                    CalibrationMeasurement(3.0, 1.5, 1500.0, [1500.0]),
                ],
            )
        ],
    )

    result = filter_non_monotonic_measurements(model)

    assert [m.set_amplitude_vpp for m in result.model.curves[0].measurements] == [1.0, 3.0]
    assert [m.set_amplitude_vpp for m in result.skipped_measurements] == [2.0]
    validate_calibration_model(result.model)


def test_save_and_load_calibration_model(tmp_path: Path) -> None:
    path = tmp_path / "model.json"
    save_calibration_model(_model(), path)
    loaded = load_calibration_model(path)
    assert loaded.curves[0].measurements[0].median_displacement_um == 1000.0


def test_calibration_graph_filename_replaces_frequency_decimal(tmp_path: Path) -> None:
    raw = _model()
    curve = raw.curves[0]
    raw.curves[0] = CalibrationCurve(
        frequency_hz=10.5,
        safe_max_amplitude_vpp=curve.safe_max_amplitude_vpp,
        measurements=curve.measurements,
    )
    paths = write_calibration_graphs(raw, raw, tmp_path / "graphs")
    assert paths[0].name == "displacement_calibration_10--5Hz.jpg"
    assert paths[0].read_bytes().startswith(b"\xff\xd8\xff")


def test_load_voltage_limits_csv(tmp_path: Path) -> None:
    path = tmp_path / "limits.csv"
    path.write_text(
        "Frequency [Hz];max. Voltage [V]\n10.0;12.0\n20.0;14.0\n",
        encoding="utf-8",
    )

    assert load_voltage_limits_csv(path) == [
        VoltageLimitPoint(10.0, 12.0),
        VoltageLimitPoint(20.0, 14.0),
    ]


def test_load_voltage_limits_csv_accepts_decimal_comma(tmp_path: Path) -> None:
    path = tmp_path / "limits.csv"
    path.write_text(
        "Frequency [Hz];max. Voltage [V]\n10,0;12,5\n20,0;14,5\n",
        encoding="utf-8",
    )

    assert load_voltage_limits_csv(path) == [
        VoltageLimitPoint(10.0, 12.5),
        VoltageLimitPoint(20.0, 14.5),
    ]


def test_iterative_adjustment_updates_all_failed_points(tmp_path: Path) -> None:
    model_path = tmp_path / "model.json"
    save_calibration_model(_model(), model_path)
    fg = FakeFunctionGenerator()

    class ProportionalScope:
        def measure(self) -> ScopeMeasurement:
            return ScopeMeasurement(10.0, fg.amplitude_vpp, None, None)

    displacement = SimpleNamespace(
        model_path=model_path,
        measurement_s=0.0,
        scope_interval_s=0.001,
        validation_threshold_percent=1.0,
        validation_max_iterations=4,
        validation_min_voltage_step_vpp=0.01,
    )
    cfg = SimpleNamespace(
        displacement=displacement,
        vibrometer=SimpleNamespace(factor_um_per_v=1000.0),
    )
    results = [
        ValidationResult(10.0, 2000.0, 1.0, 1000.0, 1000.0, 50.0, True),
        ValidationResult(10.0, 3000.0, 1.5, 1500.0, 1500.0, 50.0, True),
        ValidationResult(10.0, 1000.0, 1.0, 1000.0, 0.0, 0.0, False),
    ]
    resolved = {(r.frequency_hz, r.target_displacement_um): r.amplitude_vpp for r in results}

    adjusted = iteratively_adjust_displacement_targets(
        cfg=cfg, fg=fg, scope=ProportionalScope(), results=results, resolved=resolved
    )

    assert [result.warning for result in adjusted] == [False, False, False]
    assert resolved[(10.0, 2000.0)] == pytest.approx(2.0)
    assert resolved[(10.0, 3000.0)] == pytest.approx(3.0)
    assert adjusted[2] is results[2]
    assert fg.output_on is False


def test_iterative_adjustment_stops_at_safe_maximum(tmp_path: Path) -> None:
    model_path = tmp_path / "model.json"
    save_calibration_model(_model(), model_path)
    fg = FakeFunctionGenerator()

    class ProportionalScope:
        def measure(self) -> ScopeMeasurement:
            return ScopeMeasurement(10.0, fg.amplitude_vpp, None, None)

    cfg = SimpleNamespace(
        displacement=SimpleNamespace(
            model_path=model_path,
            measurement_s=0.0,
            scope_interval_s=0.001,
            validation_threshold_percent=1.0,
            validation_max_iterations=4,
            validation_min_voltage_step_vpp=0.01,
        ),
        vibrometer=SimpleNamespace(factor_um_per_v=1000.0),
    )
    initial = ValidationResult(10.0, 6000.0, 4.0, 4000.0, 2000.0, 33.3, True)
    resolved = {(10.0, 6000.0): 4.0}

    adjusted = iteratively_adjust_displacement_targets(
        cfg=cfg, fg=fg, scope=ProportionalScope(), results=[initial], resolved=resolved
    )

    assert adjusted[0].amplitude_vpp == 5.0
    assert adjusted[0].warning is True
    assert adjusted[0].stop_reason == "reached safe maximum"
    assert resolved[(10.0, 6000.0)] == 4.0
