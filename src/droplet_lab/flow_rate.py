"""Pump mass-flow calibration and target-flow resolution."""

from __future__ import annotations

import csv
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from math import isfinite
from pathlib import Path
from statistics import median, quantiles

from loguru import logger

from droplet_lab.config import ExperimentConfig, FlowRateConfig
from droplet_lab.devices.base import Pump, Scale
from droplet_lab.storage import utc_now_filename_safe, utc_now_iso


@dataclass(frozen=True, slots=True)
class WeightSample:
    elapsed_s: float
    weight_g: float


@dataclass(frozen=True, slots=True)
class FlowRateMeasurement:
    set_speed_rpm: int
    start_weight_g: float
    end_weight_g: float
    measurement_s: float
    mass_difference_g: float
    mass_flow_g_per_h: float
    start_samples: list[WeightSample]
    end_samples: list[WeightSample]


@dataclass(frozen=True, slots=True)
class FlowRateCalibrationModel:
    version: int
    created_at_utc: str
    slope_g_per_h_per_rpm: float
    intercept_g_per_h: float
    r_squared: float
    min_rpm: int
    max_rpm: int
    min_mass_flow_g_per_h: float
    max_mass_flow_g_per_h: float
    measurements: list[FlowRateMeasurement]
    experiment_id: str | None = None
    nozzle_id: str | None = None


def calibration_speeds(cfg: FlowRateConfig) -> list[int]:
    return [
        cfg.calibration_start_rpm + index * cfg.calibration_step_rpm
        for index in range(cfg.calibration_steps)
    ]


def fit_calibration(
    measurements: list[FlowRateMeasurement],
    *,
    experiment_id: str | None = None,
    nozzle_id: str | None = None,
) -> FlowRateCalibrationModel:
    if len(measurements) < 2:
        raise ValueError("flow-rate calibration requires at least two measurement points")
    xs = [float(point.set_speed_rpm) for point in measurements]
    ys = [point.mass_flow_g_per_h for point in measurements]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator <= 0:
        raise ValueError("flow-rate calibration needs at least two distinct RPM values")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    slope /= denominator
    intercept = mean_y - slope * mean_x
    if slope <= 0:
        raise ValueError(f"flow-rate calibration slope must be positive, got {slope:g}")
    predictions = [slope * x + intercept for x in xs]
    residual_sum = sum((y - prediction) ** 2 for y, prediction in zip(ys, predictions, strict=True))
    total_sum = sum((y - mean_y) ** 2 for y in ys)
    r_squared = 1.0 if total_sum == 0 and residual_sum == 0 else 1.0 - residual_sum / total_sum
    return FlowRateCalibrationModel(
        version=1,
        created_at_utc=utc_now_iso(),
        slope_g_per_h_per_rpm=slope,
        intercept_g_per_h=intercept,
        r_squared=r_squared,
        min_rpm=min(point.set_speed_rpm for point in measurements),
        max_rpm=max(point.set_speed_rpm for point in measurements),
        min_mass_flow_g_per_h=min(ys),
        max_mass_flow_g_per_h=max(ys),
        measurements=measurements,
        experiment_id=experiment_id,
        nozzle_id=nozzle_id,
    )


def validate_calibration_model(model: FlowRateCalibrationModel) -> None:
    if model.version != 1:
        raise ValueError(f"unsupported flow-rate calibration model version {model.version}")
    if len(model.measurements) < 2:
        raise ValueError("flow-rate calibration requires at least two measurement points")
    if model.slope_g_per_h_per_rpm <= 0:
        raise ValueError("flow-rate calibration slope must be positive")
    if not 0.0 <= model.r_squared <= 1.0:
        raise ValueError(
            f"flow-rate calibration R2 must be between 0 and 1, got {model.r_squared:g}"
        )


def resolve_mass_flow(
    model: FlowRateCalibrationModel,
    *,
    target_mass_flow_g_per_h: float,
    allow_extrapolation: bool,
    max_speed_rpm: int,
) -> int:
    validate_calibration_model(model)
    if not allow_extrapolation and not (
        model.min_mass_flow_g_per_h <= target_mass_flow_g_per_h <= model.max_mass_flow_g_per_h
    ):
        raise ValueError(
            f"target mass flow {target_mass_flow_g_per_h:g} g/h is outside calibrated range "
            f"{model.min_mass_flow_g_per_h:g}..{model.max_mass_flow_g_per_h:g} g/h"
        )
    rpm = round((target_mass_flow_g_per_h - model.intercept_g_per_h) / model.slope_g_per_h_per_rpm)
    if rpm <= 0:
        raise ValueError(f"resolved pump speed {rpm} rpm must be positive")
    if rpm > max_speed_rpm:
        raise ValueError(
            f"resolved pump speed {rpm} rpm exceeds limits.max_speed_rpm={max_speed_rpm}"
        )
    return rpm


def resolve_sweep_mass_flows(cfg: ExperimentConfig) -> dict[float, int] | None:
    targets = cfg.sweep.target_mass_flows_g_per_h
    if targets is None:
        return None
    if cfg.flow_rate.model_path is None:
        raise ValueError("flow_rate.model_path is required")
    model = load_calibration_model(cfg.flow_rate.model_path)
    return {
        float(target): resolve_mass_flow(
            model,
            target_mass_flow_g_per_h=float(target),
            allow_extrapolation=cfg.flow_rate.allow_extrapolation,
            max_speed_rpm=cfg.limits.max_speed_rpm,
        )
        for target in targets
    }


def measure_window_flow(
    start_samples: list[WeightSample], end_samples: list[WeightSample]
) -> tuple[float, WeightSample, WeightSample]:
    """Mass flow in g/h using the selected weights and their actual sample times."""
    start = _select_weight_sample(start_samples)
    end = _select_weight_sample(end_samples)
    elapsed = end.elapsed_s - start.elapsed_s
    mass_loss = start.weight_g - end.weight_g
    if not isfinite(elapsed) or elapsed <= 0:
        raise ValueError("flow-rate measurement elapsed time must be positive")
    if not isfinite(mass_loss) or mass_loss <= 0:
        raise ValueError("flow-rate measurement mass difference must be positive")
    return mass_loss / elapsed * 3600.0, start, end


def run_flow_rate_calibration(
    *,
    cfg: ExperimentConfig,
    pump: Pump,
    scale: Scale,
) -> tuple[FlowRateCalibrationModel, Path, Path, Path]:
    flow_cfg = cfg.flow_rate
    speeds = calibration_speeds(flow_cfg)
    if speeds[-1] > cfg.limits.max_speed_rpm:
        raise ValueError(
            f"calibration speed {speeds[-1]} rpm exceeds "
            f"limits.max_speed_rpm={cfg.limits.max_speed_rpm}"
        )
    measurements: list[FlowRateMeasurement] = []
    started_at = time.monotonic()
    try:
        pump.stop()
        for rpm in speeds:
            pump.set_speed(rpm)
            set_simulated_rate = getattr(scale, "set_simulated_rate_for_rpm", None)
            if callable(set_simulated_rate):
                set_simulated_rate(rpm)
            _sleep_and_advance(pump, scale, flow_cfg.pre_measurement_run_s)
            start_samples = _read_weight_window(pump, scale, flow_cfg, started_at)
            start_window_time = median(sample.elapsed_s for sample in start_samples)
            window_center_offset = (
                (flow_cfg.median_samples - 1) * flow_cfg.median_sample_interval_s / 2.0
            )
            deadline = (
                started_at + start_window_time + flow_cfg.measurement_s - window_center_offset
            )
            remaining = deadline - time.monotonic()
            if remaining > 0:
                _sleep_and_advance(pump, scale, remaining)
            end_samples = _read_weight_window(pump, scale, flow_cfg, started_at)
            flow, start_sample, end_sample = measure_window_flow(start_samples, end_samples)
            elapsed = end_sample.elapsed_s - start_sample.elapsed_s
            mass_difference = start_sample.weight_g - end_sample.weight_g
            measurements.append(
                FlowRateMeasurement(
                    set_speed_rpm=rpm,
                    start_weight_g=start_sample.weight_g,
                    end_weight_g=end_sample.weight_g,
                    measurement_s=elapsed,
                    mass_difference_g=mass_difference,
                    mass_flow_g_per_h=flow,
                    start_samples=start_samples,
                    end_samples=end_samples,
                )
            )
            pump.stop()
    finally:
        pump.stop()

    model = fit_calibration(
        measurements,
        experiment_id=cfg.experiment_id,
        nozzle_id=cfg.nozzle_id,
    )
    model_path, csv_path, graph_path, latest_model_path = _calibration_output_paths(cfg)
    model_path = _write_artifact_with_fallback(save_calibration_model, model, model_path)
    csv_path = _write_artifact_with_fallback(write_calibration_csv, model, csv_path)
    graph_path = _write_artifact_with_fallback(write_calibration_graph, model, graph_path)
    if latest_model_path is not None:
        try:
            save_calibration_model(model, latest_model_path)
        except PermissionError as exc:
            raise PermissionError(
                f"calibration history was saved to {model_path.parent}, but the latest-model "
                f"path is locked: {latest_model_path}"
            ) from exc
    return model, model_path, csv_path, graph_path


def save_calibration_model(model: FlowRateCalibrationModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(model), indent=2), encoding="utf-8")


def load_calibration_model(path: Path) -> FlowRateCalibrationModel:
    raw = json.loads(path.read_text(encoding="utf-8"))
    measurements = [
        FlowRateMeasurement(
            set_speed_rpm=int(point["set_speed_rpm"]),
            start_weight_g=float(point["start_weight_g"]),
            end_weight_g=float(point["end_weight_g"]),
            measurement_s=float(point["measurement_s"]),
            mass_difference_g=float(point["mass_difference_g"]),
            mass_flow_g_per_h=float(point["mass_flow_g_per_h"]),
            start_samples=[
                WeightSample(float(sample["elapsed_s"]), float(sample["weight_g"]))
                for sample in point.get("start_samples", [])
            ],
            end_samples=[
                WeightSample(float(sample["elapsed_s"]), float(sample["weight_g"]))
                for sample in point.get("end_samples", [])
            ],
        )
        for point in raw["measurements"]
    ]
    model = FlowRateCalibrationModel(
        version=int(raw["version"]),
        created_at_utc=str(raw["created_at_utc"]),
        slope_g_per_h_per_rpm=float(raw["slope_g_per_h_per_rpm"]),
        intercept_g_per_h=float(raw["intercept_g_per_h"]),
        r_squared=float(raw["r_squared"]),
        min_rpm=int(raw["min_rpm"]),
        max_rpm=int(raw["max_rpm"]),
        min_mass_flow_g_per_h=float(raw["min_mass_flow_g_per_h"]),
        max_mass_flow_g_per_h=float(raw["max_mass_flow_g_per_h"]),
        measurements=measurements,
        experiment_id=(str(raw["experiment_id"]) if raw.get("experiment_id") is not None else None),
        nozzle_id=str(raw["nozzle_id"]) if raw.get("nozzle_id") is not None else None,
    )
    validate_calibration_model(model)
    return model


def write_calibration_csv(model: FlowRateCalibrationModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(
            fp,
            fieldnames=[
                "set_speed_rpm",
                "start_weight_g",
                "end_weight_g",
                "measurement_s",
                "mass_difference_g",
                "mass_flow_g_per_h",
            ],
            delimiter=";",
        )
        writer.writeheader()
        for measurement in model.measurements:
            row = asdict(measurement)
            row.pop("start_samples")
            row.pop("end_samples")
            writer.writerow(row)


def write_calibration_graph(model: FlowRateCalibrationModel, path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt

    path.parent.mkdir(parents=True, exist_ok=True)
    xs = [point.set_speed_rpm for point in model.measurements]
    ys = [point.mass_flow_g_per_h for point in model.measurements]
    line_x = [min(xs), max(xs)]
    line_y = [model.slope_g_per_h_per_rpm * rpm + model.intercept_g_per_h for rpm in line_x]
    figure, axes = plt.subplots(figsize=(8, 5))
    axes.scatter(xs, ys, label="Measured", color="tab:blue")
    percentile_label = "25th\u201375th percentile of paired flows"
    for point in model.measurements:
        bounds = _paired_flow_quartiles(point)
        if bounds is None:
            continue
        lower, upper = bounds
        # Anchor the bar at its midpoint independently of the measured marker.
        # The marker can lie outside the percentile interval.
        midpoint = lower / 2.0 + upper / 2.0
        axes.errorbar(
            [point.set_speed_rpm],
            [midpoint],
            yerr=[[midpoint - lower], [upper - midpoint]],
            fmt="none",
            ecolor="tab:blue",
            capsize=4,
            label=percentile_label,
        )
        percentile_label = "_nolegend_"
    axes.plot(line_x, line_y, label="Linear fit", color="tab:orange")
    axes.set_xlabel("Pump speed [rpm]")
    axes.set_ylabel("Mass flow [g/h]")
    axes.set_title("Flow-rate calibration")
    axes.grid(True, alpha=0.3)
    axes.legend()
    axes.text(
        0.03,
        0.97,
        f"flow = {model.slope_g_per_h_per_rpm:.6g} * rpm "
        f"+ {model.intercept_g_per_h:.6g}\nR2 = {model.r_squared:.6f}",
        transform=axes.transAxes,
        va="top",
    )
    figure.tight_layout()
    figure.savefig(path, dpi=150, format="jpg")
    plt.close(figure)


def _select_weight_sample(samples: list[WeightSample]) -> WeightSample:
    """Select the lower median weight with its timestamp, preserving ties' order."""
    if not samples:
        raise ValueError("weight window must contain at least one sample")
    ordered = sorted(samples, key=lambda sample: sample.weight_g)
    return ordered[(len(ordered) - 1) // 2]


def _paired_flow_quartiles(point: FlowRateMeasurement) -> tuple[float, float] | None:
    """Return interpolated quartiles of overlapping, acquisition-order paired flows."""
    if not point.start_samples or len(point.start_samples) != len(point.end_samples):
        return None
    flows: list[float] = []
    for start, end in zip(point.start_samples, point.end_samples, strict=True):
        if not all(
            isfinite(value)
            for value in (start.elapsed_s, start.weight_g, end.elapsed_s, end.weight_g)
        ):
            continue
        elapsed = end.elapsed_s - start.elapsed_s
        if elapsed <= 0 or not isfinite(elapsed):
            continue
        flow = (start.weight_g - end.weight_g) / elapsed * 3600.0
        if isfinite(flow):
            flows.append(flow)
    if not flows:
        return None
    if len(flows) == 1:
        return flows[0], flows[0]
    lower, _, upper = quantiles(flows, n=4, method="inclusive")
    return lower, upper


def _read_weight_window(
    pump: Pump, scale: Scale, cfg: FlowRateConfig, started_at: float
) -> list[WeightSample]:
    samples: list[WeightSample] = []
    for index in range(cfg.median_samples):
        weight = _read_valid_weight(scale)
        samples.append(WeightSample(time.monotonic() - started_at, weight))
        if index + 1 < cfg.median_samples:
            _sleep_and_advance(pump, scale, cfg.median_sample_interval_s)
    return samples


def _read_valid_weight(scale: Scale, *, attempts: int = 3, retry_s: float = 1.0) -> float:
    for attempt in range(1, attempts + 1):
        weight = scale.read_weight_g()
        if weight is not None:
            return weight
        if attempt < attempts:
            logger.warning(
                "scale returned no valid weight (attempt {}/{}); retrying in {}s",
                attempt,
                attempts,
                retry_s,
            )
            time.sleep(retry_s)
    raise ValueError(f"scale returned no valid weight after {attempts} attempts")


def _sleep_and_advance(pump: Pump, scale: Scale, seconds: float) -> None:
    if seconds <= 0:
        return
    time.sleep(seconds)
    advance_pump = getattr(pump, "advance", None)
    advance_scale = getattr(scale, "advance", None)
    if callable(advance_pump):
        advance_pump(seconds)
    if callable(advance_scale):
        advance_scale(seconds)


def _calibration_output_paths(
    cfg: ExperimentConfig,
) -> tuple[Path, Path, Path, Path | None]:
    timestamp = utc_now_filename_safe()
    if cfg.flow_rate.model_path is not None:
        latest_model_path = cfg.flow_rate.model_path
        folder = latest_model_path.parent / f"{timestamp}__flow_rate_calibration"
        model_path = folder / latest_model_path.name
        return (
            model_path,
            model_path.with_suffix(".csv"),
            model_path.with_suffix(".jpg"),
            latest_model_path,
        )
    folder = cfg.output.base_dir / f"{timestamp}__flow_rate_calibration"
    model_path = folder / "flow_rate_calibration.json"
    return model_path, model_path.with_suffix(".csv"), model_path.with_suffix(".jpg"), None


def _write_artifact_with_fallback(
    writer: Callable[[FlowRateCalibrationModel, Path], None],
    model: FlowRateCalibrationModel,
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
