"""Displacement calibration models and voltage resolution."""

from __future__ import annotations

import csv
import json
import math
import operator
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import Any

from loguru import logger

from droplet_lab.config import MAX_AMPLITUDE_VPP, DisplacementConfig, ExperimentConfig
from droplet_lab.devices.base import FunctionGenerator, Oscilloscope
from droplet_lab.state import ExperimentState
from droplet_lab.storage import utc_now_filename_safe, utc_now_iso


@dataclass(frozen=True, slots=True)
class VoltageLimitPoint:
    frequency_hz: float
    max_voltage_v: float


@dataclass(frozen=True, slots=True)
class CalibrationMeasurement:
    set_amplitude_vpp: float
    median_scope_vpp_v: float
    median_displacement_um: float
    samples: list[float]


@dataclass(frozen=True, slots=True)
class CalibrationCurve:
    frequency_hz: float
    safe_max_amplitude_vpp: float
    measurements: list[CalibrationMeasurement]


@dataclass(frozen=True, slots=True)
class CalibrationModel:
    version: int
    created_at_utc: str
    vibrometer_factor_um_per_v: float
    amplifier_gain: float
    curves: list[CalibrationCurve]


@dataclass(frozen=True, slots=True)
class ResolvedDisplacement:
    frequency_hz: float
    target_displacement_um: float
    amplitude_vpp: float


@dataclass(frozen=True, slots=True)
class ValidationResult:
    frequency_hz: float
    target_displacement_um: float
    amplitude_vpp: float
    measured_displacement_um: float | None
    abs_error_um: float | None
    percent_error: float | None
    warning: bool
    iterations: int = 0
    stop_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CalibrationFilterResult:
    model: CalibrationModel
    skipped_measurements: list[CalibrationMeasurement]


def calibration_frequencies(cfg: DisplacementConfig) -> list[float]:
    out: list[float] = []
    current = cfg.calibration_start_hz
    # Small tolerance keeps decimal steps from missing the endpoint.
    while current <= cfg.calibration_stop_hz + 1e-9:
        out.append(round(current, 10))
        current += cfg.calibration_step_hz
    return out


def voltage_steps(
    max_amplitude_vpp: float,
    count: int,
    *,
    min_amplitude_vpp: float | None = None,
) -> list[float]:
    if count <= 0:
        raise ValueError("voltage step count must be positive")
    if min_amplitude_vpp is not None:
        step = (max_amplitude_vpp - min_amplitude_vpp) / (count - 1)
        # Reject a configured minimum at or above this frequency's safe maximum.
        math.log(step)
        return [min_amplitude_vpp + step * i for i in range(count)]
    return [max_amplitude_vpp * i / count for i in range(1, count + 1)]


def load_voltage_limits_csv(path: Path) -> list[VoltageLimitPoint]:
    if path.is_dir():
        raise ValueError(f"{path}: expected a CSV file, got a directory")

    with path.open("r", encoding="utf-8-sig", newline="") as fp:
        sample = fp.read(4096)
        fp.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(fp, dialect))

    if not rows:
        raise ValueError(f"{path}: CSV file is empty")
    headers = [cell.strip() for cell in rows[0]]
    try:
        frequency_idx = headers.index("Frequency [Hz]")
        max_voltage_idx = headers.index("max. Voltage [V]")
    except ValueError as exc:
        raise ValueError(
            f"{path}: expected headers 'Frequency [Hz]' and 'max. Voltage [V]'"
        ) from exc

    points: list[VoltageLimitPoint] = []
    for row in rows[1:]:
        if frequency_idx >= len(row) or max_voltage_idx >= len(row):
            continue
        raw_freq = row[frequency_idx]
        raw_max = row[max_voltage_idx]
        if not raw_freq.strip() or not raw_max.strip():
            continue
        points.append(
            VoltageLimitPoint(
                frequency_hz=_parse_table_float(raw_freq),
                max_voltage_v=_parse_table_float(raw_max),
            )
        )
    if len(points) < 2:
        raise ValueError(f"{path}: expected at least two voltage limit rows")
    return sorted(points, key=lambda p: p.frequency_hz)


def safe_amplitude_limit_vpp(
    frequency_hz: float,
    *,
    limits: list[VoltageLimitPoint],
    amplifier_gain: float,
) -> float:
    max_voltage_v = _interpolate_by_frequency(
        frequency_hz,
        [(p.frequency_hz, p.max_voltage_v) for p in limits],
        label="voltage-limit frequency",
    )
    return min(MAX_AMPLITUDE_VPP, max_voltage_v / amplifier_gain)


def save_calibration_model(model: CalibrationModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(model), indent=2), encoding="utf-8")


def load_calibration_model(path: Path) -> CalibrationModel:
    raw = json.loads(path.read_text(encoding="utf-8"))
    curves = [
        CalibrationCurve(
            frequency_hz=float(curve["frequency_hz"]),
            safe_max_amplitude_vpp=float(curve["safe_max_amplitude_vpp"]),
            measurements=[
                CalibrationMeasurement(
                    set_amplitude_vpp=float(measurement["set_amplitude_vpp"]),
                    median_scope_vpp_v=float(measurement["median_scope_vpp_v"]),
                    median_displacement_um=float(measurement["median_displacement_um"]),
                    samples=[float(v) for v in measurement.get("samples", [])],
                )
                for measurement in curve["measurements"]
            ],
        )
        for curve in raw["curves"]
    ]
    model = CalibrationModel(
        version=int(raw["version"]),
        created_at_utc=str(raw["created_at_utc"]),
        vibrometer_factor_um_per_v=float(raw["vibrometer_factor_um_per_v"]),
        amplifier_gain=float(raw["amplifier_gain"]),
        curves=curves,
    )
    validate_calibration_model(model)
    return model


def validate_calibration_model(model: CalibrationModel) -> None:
    if model.version != 1:
        raise ValueError(f"unsupported displacement calibration model version {model.version}")
    if len(model.curves) < 1:
        raise ValueError("displacement calibration model has no frequency curves")
    seen_freqs: set[float] = set()
    for curve in model.curves:
        if curve.frequency_hz in seen_freqs:
            raise ValueError(f"duplicate calibration frequency {curve.frequency_hz}")
        seen_freqs.add(curve.frequency_hz)
        if len(curve.measurements) < 2:
            raise ValueError(f"frequency {curve.frequency_hz} needs at least two measurements")
        previous_disp = -math.inf
        previous_amp = -math.inf
        for measurement in sorted(curve.measurements, key=lambda m: m.set_amplitude_vpp):
            if measurement.set_amplitude_vpp <= previous_amp:
                raise ValueError(f"frequency {curve.frequency_hz} has duplicate voltage points")
            if measurement.median_displacement_um <= previous_disp:
                raise ValueError(
                    f"frequency {curve.frequency_hz} displacement is not monotonic with voltage: "
                    f"{measurement.set_amplitude_vpp:g} Vpp measured "
                    f"{measurement.median_displacement_um:g} um after {previous_amp:g} Vpp "
                    f"measured {previous_disp:g} um"
                )
            previous_amp = measurement.set_amplitude_vpp
            previous_disp = measurement.median_displacement_um


def resolve_displacement(
    model: CalibrationModel,
    *,
    frequency_hz: float,
    target_displacement_um: float,
    allow_extrapolation: bool = False,
) -> float:
    validate_calibration_model(model)
    lower, upper = _frequency_curves(model, frequency_hz)
    if lower is upper:
        amplitude = _resolve_on_curve(lower, target_displacement_um, allow_extrapolation)
        _ensure_safe_amplitude(amplitude, lower)
        return amplitude
    amplitude = _amplitude_at(
        frequency_hz, target_displacement_um, lower, upper, allow_extrapolation
    )
    limit = _calibrated_voltage_limit(frequency_hz, lower, upper)
    if amplitude > limit:
        raise ValueError(
            f"resolved amplitude {amplitude:.4g} Vpp exceeds safe limit "
            f"{limit:.4g} Vpp at {frequency_hz:g} Hz"
        )
    return amplitude


def predict_displacement_um(
    model: CalibrationModel, *, frequency_hz: float, amplitude_vpp: float
) -> float:
    """Invert the same piecewise interpolation after command quantisation."""
    validate_calibration_model(model)
    lower, upper = _frequency_curves(model, frequency_hz)
    if amplitude_vpp > _calibrated_voltage_limit(frequency_hz, lower, upper):
        raise ValueError("amplitude exceeds the calibrated voltage limit")
    lower_sizes = {m.median_displacement_um for m in lower.measurements}
    upper_sizes = {m.median_displacement_um for m in upper.measurements}
    support_min = max(min(lower_sizes), min(upper_sizes))
    support_max = min(max(lower_sizes), max(upper_sizes))
    knots = [
        (_amplitude_at(frequency_hz, size, lower, upper), size)
        for size in lower_sizes | upper_sizes
        if support_min <= size <= support_max
    ]
    if not knots:
        raise ValueError("calibration curves do not have common displacement support")
    return _interpolate_by_frequency(amplitude_vpp, knots, label="commanded amplitude")


def _frequency_curves(
    model: CalibrationModel, frequency_hz: float
) -> tuple[CalibrationCurve, CalibrationCurve]:
    curves = sorted(model.curves, key=lambda c: c.frequency_hz)
    if frequency_hz < curves[0].frequency_hz or frequency_hz > curves[-1].frequency_hz:
        raise ValueError(
            f"frequency {frequency_hz} Hz is outside calibrated range "
            f"{curves[0].frequency_hz}..{curves[-1].frequency_hz} Hz"
        )

    for index, curve in enumerate(curves):
        if curve.frequency_hz == frequency_hz:
            return curve, curve
        if curve.frequency_hz > frequency_hz:
            return curves[index - 1], curve
    raise ValueError(f"invalid calibration frequency {frequency_hz}")


def _amplitude_at(
    frequency_hz: float,
    target_displacement_um: float,
    lower: CalibrationCurve,
    upper: CalibrationCurve,
    allow_extrapolation: bool = False,
) -> float:
    lower_amp = _resolve_on_curve(lower, target_displacement_um, allow_extrapolation)
    if lower is upper:
        return lower_amp
    upper_amp = _resolve_on_curve(upper, target_displacement_um, allow_extrapolation)
    return _linear_interpolate(
        frequency_hz,
        lower.frequency_hz,
        lower_amp,
        upper.frequency_hz,
        upper_amp,
    )


def _calibrated_voltage_limit(
    frequency_hz: float, lower: CalibrationCurve, upper: CalibrationCurve
) -> float:
    return _linear_interpolate(
        frequency_hz,
        lower.frequency_hz,
        lower.safe_max_amplitude_vpp,
        upper.frequency_hz,
        upper.safe_max_amplitude_vpp,
    )


def resolve_sweep_displacements(cfg: ExperimentConfig) -> dict[tuple[float, float], float] | None:
    if cfg.sweep.displacements_um is None and cfg.sweep.relative_displacements is None:
        return None
    if cfg.displacement.model_path is None:
        raise ValueError("displacement.model_path is required")
    model = load_calibration_model(cfg.displacement.model_path)
    frequencies = cfg.sweep.measurement_frequencies_hz()
    if cfg.sweep.relative_displacements is not None:
        targets = resolve_sweep_relative_targets(cfg, model=model)
        return {
            (key[0], target_um): resolve_displacement(
                model,
                frequency_hz=key[0],
                target_displacement_um=target_um,
                allow_extrapolation=cfg.displacement.allow_extrapolation,
            )
            for key, target_um in targets.items()
        }
    assert cfg.sweep.displacements_um is not None
    return {
        (float(freq), float(disp)): resolve_displacement(
            model,
            frequency_hz=float(freq),
            target_displacement_um=float(disp),
            allow_extrapolation=cfg.displacement.allow_extrapolation,
        )
        for freq in frequencies
        for disp in cfg.sweep.displacements_um
    }


def maximum_displacement_um(model: CalibrationModel, frequency_hz: float) -> float:
    """Return the calibrated maximum displacement, interpolated by frequency."""
    validate_calibration_model(model)
    curves = sorted(model.curves, key=lambda curve: curve.frequency_hz)
    if frequency_hz < curves[0].frequency_hz or frequency_hz > curves[-1].frequency_hz:
        raise ValueError(
            f"frequency {frequency_hz:g} Hz is outside calibrated range "
            f"{curves[0].frequency_hz:g}..{curves[-1].frequency_hz:g} Hz"
        )
    points = [
        (curve.frequency_hz, curve.measurements[-1].median_displacement_um) for curve in curves
    ]
    return _interpolate_by_frequency(frequency_hz, points, label="frequency")


def resolve_sweep_relative_targets(
    cfg: ExperimentConfig, *, model: CalibrationModel | None = None
) -> dict[tuple[float, float], float]:
    if cfg.sweep.relative_displacements is None:
        return {}
    if model is None:
        if cfg.displacement.model_path is None:
            raise ValueError("displacement.model_path is required")
        model = load_calibration_model(cfg.displacement.model_path)
    return {
        (frequency_hz, float(relative)): maximum_displacement_um(model, frequency_hz)
        * float(relative)
        for frequency_hz in cfg.sweep.measurement_frequencies_hz()
        for relative in cfg.sweep.relative_displacements
    }


def run_displacement_calibration(
    *,
    cfg: ExperimentConfig,
    fg: FunctionGenerator,
    scope: Oscilloscope,
    state: ExperimentState | None = None,
) -> tuple[CalibrationModel, Path, Path]:
    displacement = cfg.displacement
    if displacement.max_voltage_table_path is None:
        raise ValueError("displacement.max_voltage_table_path is required for calibration")
    limits = load_voltage_limits_csv(displacement.max_voltage_table_path)
    curves: list[CalibrationCurve] = []
    fg.set_sine()
    fg.enable_output(False)
    for frequency_hz in calibration_frequencies(displacement):
        safe_limit = safe_amplitude_limit_vpp(
            frequency_hz,
            limits=limits,
            amplifier_gain=displacement.amplifier_gain,
        )
        fg.set_frequency_hz(frequency_hz)
        fg.enable_output(True)
        measurements: list[CalibrationMeasurement] = []
        for amplitude_vpp in voltage_steps(
            safe_limit,
            displacement.voltage_steps,
            min_amplitude_vpp=displacement.calibration_min_voltage_vpp,
        ):
            fg.set_amplitude_vpp(amplitude_vpp)
            if state is not None:
                state.update(
                    combo_index=0,
                    set_speed_rpm=0,
                    set_frequency_hz=frequency_hz,
                    set_amplitude_vpp=amplitude_vpp,
                    target_displacement_um=None,
                )
            samples = _measure_displacement_samples(
                scope=scope,
                vibrometer_factor_um_per_v=cfg.vibrometer.factor_um_per_v,
                measurement_s=displacement.measurement_s,
                interval_s=displacement.scope_interval_s,
            )
            measurements.append(
                CalibrationMeasurement(
                    set_amplitude_vpp=amplitude_vpp,
                    median_scope_vpp_v=median(samples) / cfg.vibrometer.factor_um_per_v,
                    median_displacement_um=median(samples),
                    samples=samples,
                )
            )
        curves.append(
            CalibrationCurve(
                frequency_hz=frequency_hz,
                safe_max_amplitude_vpp=safe_limit,
                measurements=measurements,
            )
        )
    fg.enable_output(False)
    raw_model = CalibrationModel(
        version=1,
        created_at_utc=utc_now_iso(),
        vibrometer_factor_um_per_v=cfg.vibrometer.factor_um_per_v,
        amplifier_gain=displacement.amplifier_gain,
        curves=curves,
    )
    model_path = _default_model_path(cfg)
    csv_path = model_path.with_suffix(".csv")
    filter_result = filter_non_monotonic_measurements(raw_model)
    model = filter_result.model
    if filter_result.skipped_measurements:
        raw_csv_path = model_path.with_suffix(".raw.csv")
        raw_csv_path = _write_artifact_with_fallback(write_calibration_csv, raw_model, raw_csv_path)
        logger.warning(
            "filtered {} non-monotonic calibration measurement(s); raw rows written to {}",
            len(filter_result.skipped_measurements),
            raw_csv_path,
        )
    try:
        validate_calibration_model(model)
    except ValueError as exc:
        invalid_model_path = model_path.with_suffix(".invalid.json")
        invalid_csv_path = model_path.with_suffix(".invalid.csv")
        invalid_model_path = _write_artifact_with_fallback(
            save_calibration_model, model, invalid_model_path
        )
        invalid_csv_path = _write_artifact_with_fallback(
            write_calibration_csv, model, invalid_csv_path
        )
        raise ValueError(
            f"{exc}; raw calibration written to {invalid_model_path} and {invalid_csv_path}"
        ) from exc
    model_path = _write_artifact_with_fallback(save_calibration_model, model, model_path)
    csv_path = _write_artifact_with_fallback(write_calibration_csv, model, csv_path)
    graph_folder = model_path.parent / f"{utc_now_filename_safe()}__displacement_calibration_graphs"
    write_calibration_graphs(raw_model, model, graph_folder)
    return model, model_path, csv_path


def filter_non_monotonic_measurements(model: CalibrationModel) -> CalibrationFilterResult:
    curves: list[CalibrationCurve] = []
    skipped: list[CalibrationMeasurement] = []
    for curve in model.curves:
        kept: list[CalibrationMeasurement] = []
        previous_disp = -math.inf
        for measurement in sorted(curve.measurements, key=lambda m: m.set_amplitude_vpp):
            if measurement.median_displacement_um > previous_disp:
                kept.append(measurement)
                previous_disp = measurement.median_displacement_um
            else:
                skipped.append(measurement)
        if len(kept) < 2:
            raise ValueError(
                f"frequency {curve.frequency_hz} has fewer than two monotonic calibration "
                "points after filtering noisy measurements"
            )
        curves.append(
            CalibrationCurve(
                frequency_hz=curve.frequency_hz,
                safe_max_amplitude_vpp=curve.safe_max_amplitude_vpp,
                measurements=kept,
            )
        )
    return CalibrationFilterResult(
        model=CalibrationModel(
            version=model.version,
            created_at_utc=model.created_at_utc,
            vibrometer_factor_um_per_v=model.vibrometer_factor_um_per_v,
            amplifier_gain=model.amplifier_gain,
            curves=curves,
        ),
        skipped_measurements=skipped,
    )


def validate_displacement_targets(
    *,
    cfg: ExperimentConfig,
    fg: FunctionGenerator,
    scope: Oscilloscope,
    resolved: dict[tuple[float, float], float],
    state: ExperimentState | None = None,
) -> list[ValidationResult]:
    if cfg.sweep.displacements_um is None and cfg.sweep.relative_displacements is None:
        return []
    fg.set_sine()
    fg.enable_output(False)
    results: list[ValidationResult] = []
    try:
        relative_targets = resolve_sweep_relative_targets(cfg)
        target_pairs = (
            list(relative_targets.items())
            if cfg.sweep.relative_displacements is not None
            else [
                ((frequency_hz, target_um), target_um)
                for frequency_hz, target_um in _unique_frequency_displacements(
                    cfg.sweep.measurement_frequencies_hz(), cfg.sweep.displacements_um or []
                )
            ]
        )
        for (frequency_hz, _configured_value), target_um in target_pairs:
            results.append(
                _measure_validation_point(
                    cfg=cfg,
                    fg=fg,
                    scope=scope,
                    frequency_hz=frequency_hz,
                    target_um=target_um,
                    amplitude_vpp=resolved[(frequency_hz, target_um)],
                    state=state,
                )
            )
        return results
    finally:
        fg.enable_output(False)


def iteratively_adjust_displacement_targets(
    *,
    cfg: ExperimentConfig,
    fg: FunctionGenerator,
    scope: Oscilloscope,
    results: list[ValidationResult],
    resolved: dict[tuple[float, float], float],
    state: ExperimentState | None = None,
) -> list[ValidationResult]:
    if cfg.displacement.model_path is None:
        raise ValueError("displacement.model_path is required")
    model = load_calibration_model(cfg.displacement.model_path)
    adjusted: list[ValidationResult] = []
    fg.set_sine()
    fg.enable_output(False)
    try:
        for result in results:
            if not result.warning:
                adjusted.append(result)
                continue
            safe_max = _safe_model_amplitude_at(model, result.frequency_hz)
            final = _adjust_validation_point(cfg, fg, scope, result, safe_max, state)
            adjusted.append(final)
            if not final.warning:
                key = (final.frequency_hz, final.target_displacement_um)
                resolved[key] = final.amplitude_vpp
        return adjusted
    finally:
        fg.enable_output(False)


def _adjust_validation_point(
    cfg: ExperimentConfig,
    fg: FunctionGenerator,
    scope: Oscilloscope,
    initial: ValidationResult,
    safe_max_vpp: float,
    state: ExperimentState | None,
) -> ValidationResult:
    current = initial
    minimum_step = cfg.displacement.validation_min_voltage_step_vpp
    for iteration in range(1, cfg.displacement.validation_max_iterations + 1):
        measured_um = current.measured_displacement_um
        if measured_um is None or measured_um <= 0:
            return _with_stop_reason(current, iteration - 1, "invalid measurement")
        candidate = current.amplitude_vpp * current.target_displacement_um / measured_um
        delta = candidate - current.amplitude_vpp
        if abs(delta) < minimum_step:
            direction = 1.0 if measured_um < current.target_displacement_um else -1.0
            candidate = current.amplitude_vpp + direction * minimum_step
        candidate = min(safe_max_vpp, max(minimum_step, candidate))
        if math.isclose(candidate, current.amplitude_vpp, abs_tol=minimum_step / 10):
            boundary = "safe maximum" if candidate >= safe_max_vpp else "minimum voltage"
            return _with_stop_reason(current, iteration - 1, f"reached {boundary}")
        current = _measure_validation_point(
            cfg=cfg,
            fg=fg,
            scope=scope,
            frequency_hz=current.frequency_hz,
            target_um=current.target_displacement_um,
            amplitude_vpp=candidate,
            state=state,
            iterations=iteration,
        )
        if not current.warning:
            return current
    return _with_stop_reason(
        current, cfg.displacement.validation_max_iterations, "maximum iterations reached"
    )


def _measure_validation_point(
    *,
    cfg: ExperimentConfig,
    fg: FunctionGenerator,
    scope: Oscilloscope,
    frequency_hz: float,
    target_um: float,
    amplitude_vpp: float,
    state: ExperimentState | None,
    iterations: int = 0,
) -> ValidationResult:
    fg.set_frequency_hz(frequency_hz)
    fg.set_amplitude_vpp(amplitude_vpp)
    fg.enable_output(True)
    if state is not None:
        state.update(
            combo_index=0,
            set_speed_rpm=0,
            set_frequency_hz=frequency_hz,
            set_amplitude_vpp=amplitude_vpp,
            target_displacement_um=target_um,
        )
    samples = _measure_displacement_samples(
        scope=scope,
        vibrometer_factor_um_per_v=cfg.vibrometer.factor_um_per_v,
        measurement_s=cfg.displacement.measurement_s,
        interval_s=cfg.displacement.scope_interval_s,
    )
    measured_um = median(samples)
    abs_error = abs(measured_um - target_um)
    percent_error = abs_error / target_um * 100.0
    return ValidationResult(
        frequency_hz=frequency_hz,
        target_displacement_um=target_um,
        amplitude_vpp=amplitude_vpp,
        measured_displacement_um=measured_um,
        abs_error_um=abs_error,
        percent_error=percent_error,
        warning=percent_error > cfg.displacement.validation_threshold_percent,
        iterations=iterations,
    )


def _with_stop_reason(
    result: ValidationResult, iterations: int, stop_reason: str
) -> ValidationResult:
    return ValidationResult(
        frequency_hz=result.frequency_hz,
        target_displacement_um=result.target_displacement_um,
        amplitude_vpp=result.amplitude_vpp,
        measured_displacement_um=result.measured_displacement_um,
        abs_error_um=result.abs_error_um,
        percent_error=result.percent_error,
        warning=True,
        iterations=iterations,
        stop_reason=stop_reason,
    )


def _safe_model_amplitude_at(model: CalibrationModel, frequency_hz: float) -> float:
    return _interpolate_by_frequency(
        frequency_hz,
        [(curve.frequency_hz, curve.safe_max_amplitude_vpp) for curve in model.curves],
        label="calibration frequency",
    )


def write_calibration_csv(model: CalibrationModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(
            fp,
            fieldnames=[
                "frequency_hz",
                "set_amplitude_vpp",
                "median_scope_vpp_v",
                "median_displacement_um",
                "safe_max_amplitude_vpp",
            ],
            delimiter=";",
        )
        writer.writeheader()
        for curve in model.curves:
            for measurement in curve.measurements:
                writer.writerow(
                    {
                        "frequency_hz": curve.frequency_hz,
                        "set_amplitude_vpp": measurement.set_amplitude_vpp,
                        "median_scope_vpp_v": measurement.median_scope_vpp_v,
                        "median_displacement_um": measurement.median_displacement_um,
                        "safe_max_amplitude_vpp": curve.safe_max_amplitude_vpp,
                    }
                )


def write_calibration_graphs(
    raw_model: CalibrationModel, filtered_model: CalibrationModel, folder: Path
) -> list[Path]:
    paths: list[Path] = []
    for raw_curve, filtered_curve in zip(raw_model.curves, filtered_model.curves, strict=True):
        paths.append(_write_calibration_graph(folder, raw_curve, filtered_curve))
    return paths


def _write_calibration_graph(
    folder: Path, raw_curve: CalibrationCurve, filtered_curve: CalibrationCurve
) -> Path:
    accepted_ids = {id(point) for point in filtered_curve.measurements}
    accepted = [point for point in raw_curve.measurements if id(point) in accepted_ids]
    rejected = [point for point in raw_curve.measurements if id(point) not in accepted_ids]
    xs = [point.set_amplitude_vpp for point in accepted]
    ys = [point.median_displacement_um for point in accepted]
    return _render_calibration_graph(folder, raw_curve, rejected, xs, ys)


def _render_calibration_graph(
    folder: Path,
    curve: CalibrationCurve,
    rejected: list[CalibrationMeasurement],
    xs: list[float],
    ys: list[float],
) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt

    folder.mkdir(parents=True, exist_ok=True)
    slope, intercept, r_squared = _linear_fit_with_r_squared(xs, ys)
    if r_squared < 0.95:
        logger.warning(
            "low displacement calibration R2 at {} Hz: {:.6f} (threshold: 0.95)",
            curve.frequency_hz,
            r_squared,
        )
    figure, axes = plt.subplots(figsize=(8, 5))
    return _populate_calibration_graph(
        folder, figure, axes, curve, rejected, xs, ys, slope, intercept, r_squared
    )


def _populate_calibration_graph(
    folder: Path,
    figure: Any,
    axes: Any,
    curve: CalibrationCurve,
    rejected: list[CalibrationMeasurement],
    xs: list[float],
    ys: list[float],
    slope: float,
    intercept: float,
    r_squared: float,
) -> Path:
    axes.scatter(xs, ys, label="Accepted points", color="tab:blue")
    line_x = [min(xs), max(xs)]
    line_y = [slope * x + intercept for x in line_x]
    axes.plot(line_x, line_y, label="Linear fit", color="tab:orange")
    _plot_rejected_points(axes, rejected)
    return _label_and_save_graph(folder, figure, axes, curve, r_squared)


def _plot_rejected_points(axes: Any, rejected: list[CalibrationMeasurement]) -> None:
    if rejected:
        xs = [point.set_amplitude_vpp for point in rejected]
        ys = [point.median_displacement_um for point in rejected]
        axes.scatter(
            xs,
            ys,
            marker="x",
            color="tab:red",
            label="Rejected non-monotonic points",
        )


def _label_and_save_graph(
    folder: Path, figure: Any, axes: Any, curve: CalibrationCurve, r_squared: float
) -> Path:
    axes.set_xlabel("Amplitude [Vpp]")
    axes.set_ylabel("Displacement [µm]")
    axes.set_title(f"Displacement calibration at {curve.frequency_hz:g} Hz")
    axes.grid(True, alpha=0.3)
    axes.legend()
    axes.text(
        0.03,
        0.97,
        f"$R^2$ = {r_squared:.6f}",
        transform=axes.transAxes,
        va="top",
    )
    figure.tight_layout()
    frequency = f"{curve.frequency_hz:g}".replace(".", "--")
    path = folder / f"displacement_calibration_{frequency}Hz.jpg"
    figure.savefig(path, dpi=150, format="jpg")
    from matplotlib import pyplot as plt

    plt.close(figure)
    return path


def _linear_fit_with_r_squared(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    sum_xx = sum((value - mean_x) ** 2 for value in xs)
    slope = (
        sum(
            (x_value - mean_x) * (y_value - mean_y) for x_value, y_value in zip(xs, ys, strict=True)
        )
        / sum_xx
    )
    intercept = mean_y - slope * mean_x
    residual_sum = sum(
        (y_value - (slope * x_value + intercept)) ** 2
        for x_value, y_value in zip(xs, ys, strict=True)
    )
    total_sum = sum((value - mean_y) ** 2 for value in ys)
    r_squared = 1.0 if total_sum == 0 else 1.0 - residual_sum / total_sum
    return slope, intercept, r_squared


def _default_model_path(cfg: ExperimentConfig) -> Path:
    if cfg.displacement.model_path is not None:
        return cfg.displacement.model_path
    folder = cfg.output.base_dir / f"{utc_now_filename_safe()}__displacement_calibration"
    return folder / "displacement_calibration.json"


def _write_artifact_with_fallback(
    writer: Callable[[CalibrationModel, Path], None],
    model: CalibrationModel,
    path: Path,
) -> Path:
    try:
        writer(model, path)
        return path
    except PermissionError:
        fallback = path.with_name(f"{path.stem}_{utc_now_filename_safe()}{path.suffix}")
        logger.warning(
            "could not overwrite locked calibration artifact {}; writing {} instead",
            path,
            fallback,
        )
        writer(model, fallback)
        return fallback


def _measure_displacement_samples(
    *,
    scope: Oscilloscope,
    vibrometer_factor_um_per_v: float,
    measurement_s: float,
    interval_s: float,
) -> list[float]:
    deadline = time.monotonic() + measurement_s
    samples: list[float] = []
    while True:
        measurement = scope.measure()
        if measurement.vpp_v is not None:
            samples.append(measurement.vpp_v * vibrometer_factor_um_per_v)
        if time.monotonic() >= deadline:
            break
        time.sleep(interval_s)
    if not samples:
        raise ValueError("no valid oscilloscope displacement samples captured")
    return samples


def _unique_frequency_displacements(
    frequencies_hz: Iterable[float], displacements_um: Iterable[float]
) -> list[tuple[float, float]]:
    seen: set[tuple[float, float]] = set()
    out: list[tuple[float, float]] = []
    for frequency_hz in frequencies_hz:
        for displacement_um in displacements_um:
            key = (float(frequency_hz), float(displacement_um))
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _resolve_on_curve(
    curve: CalibrationCurve,
    target_displacement_um: float,
    allow_lower_extrapolation: bool = False,
) -> float:
    points = sorted(
        (
            (measurement.median_displacement_um, measurement.set_amplitude_vpp)
            for measurement in curve.measurements
        ),
        key=lambda point: point[0],
    )
    if allow_lower_extrapolation and operator.lt(target_displacement_um, points[0][0]):
        return _linear_interpolate(
            target_displacement_um,
            points[0][0],
            points[0][1],
            points[1][0],
            points[1][1],
        )
    return _interpolate_by_frequency(
        target_displacement_um,
        points,
        label=f"displacement at {curve.frequency_hz:g} Hz",
    )


def _ensure_safe_amplitude(amplitude_vpp: float, curve: CalibrationCurve) -> None:
    if amplitude_vpp > curve.safe_max_amplitude_vpp:
        raise ValueError(
            f"resolved amplitude {amplitude_vpp:.4g} Vpp exceeds safe limit "
            f"{curve.safe_max_amplitude_vpp:.4g} Vpp at {curve.frequency_hz:g} Hz"
        )


def _interpolate_by_frequency(
    value: float, points: list[tuple[float, float]], *, label: str
) -> float:
    ordered = sorted(points, key=lambda p: p[0])
    if value < ordered[0][0] or value > ordered[-1][0]:
        raise ValueError(
            f"{label} value {value:g} is outside range {ordered[0][0]:g}..{ordered[-1][0]:g}"
        )
    for x, y in ordered:
        if value == x:
            return y
    for (x0, y0), (x1, y1) in pairwise(ordered):
        if x0 <= value <= x1:
            return _linear_interpolate(value, x0, y0, x1, y1)
    raise ValueError(f"could not interpolate {label} at {value:g}")


def _linear_interpolate(x: float, x0: float, y0: float, x1: float, y1: float) -> float:
    if x1 == x0:
        return y0
    ratio = (x - x0) / (x1 - x0)
    return y0 + ratio * (y1 - y0)


def _parse_table_float(value: str) -> float:
    stripped = value.strip()
    if "," in stripped and "." not in stripped:
        stripped = stripped.replace(",", ".")
    return float(stripped)
