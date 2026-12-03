import csv
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from droplet_lab.config import FlowRateConfig, load_experiment
from droplet_lab.devices.base import Pump, Scale
from droplet_lab.devices.pump_fake import FakePump
from droplet_lab.devices.scale_fake import FakeScale
from droplet_lab.flow_rate import (
    FlowRateMeasurement,
    WeightSample,
    _calibration_output_paths,
    _paired_flow_quartiles,
    _read_valid_weight,
    _select_weight_sample,
    _write_artifact_with_fallback,
    calibration_speeds,
    fit_calibration,
    load_calibration_model,
    resolve_mass_flow,
    run_flow_rate_calibration,
    save_calibration_model,
    write_calibration_csv,
    write_calibration_graph,
)


def _point(rpm: int, flow: float) -> FlowRateMeasurement:
    return FlowRateMeasurement(
        set_speed_rpm=rpm,
        start_weight_g=10.0,
        end_weight_g=9.0,
        measurement_s=100.0,
        mass_difference_g=1.0,
        mass_flow_g_per_h=flow,
        start_samples=[],
        end_samples=[],
    )


def test_calibration_speed_grid_uses_start_and_step() -> None:
    cfg = FlowRateConfig(calibration_start_rpm=200, calibration_steps=3, calibration_step_rpm=150)
    assert calibration_speeds(cfg) == [200, 350, 500]


def test_linear_fit_includes_intercept_and_r_squared() -> None:
    model = fit_calibration([_point(100, 70), _point(200, 120), _point(300, 170)])
    assert model.slope_g_per_h_per_rpm == pytest.approx(0.5)
    assert model.intercept_g_per_h == pytest.approx(20)
    assert model.r_squared == pytest.approx(1.0)


def test_fit_requires_two_points_and_positive_slope() -> None:
    with pytest.raises(ValueError, match="at least two"):
        fit_calibration([_point(100, 50)])
    with pytest.raises(ValueError, match="positive"):
        fit_calibration([_point(100, 100), _point(200, 50)])


def test_resolve_rejects_extrapolation_unless_enabled() -> None:
    model = fit_calibration(
        [_point(100, 70), _point(300, 170)],
        experiment_id="FLOW_TEST_01",
        nozzle_id="G12_A",
    )
    with pytest.raises(ValueError, match="outside calibrated range"):
        resolve_mass_flow(
            model,
            target_mass_flow_g_per_h=200,
            allow_extrapolation=False,
            max_speed_rpm=1000,
        )
    assert (
        resolve_mass_flow(
            model,
            target_mass_flow_g_per_h=200,
            allow_extrapolation=True,
            max_speed_rpm=1000,
        )
        == 360
    )


def test_model_csv_and_graph_artifacts(tmp_path: Path) -> None:
    model = fit_calibration(
        [_point(100, 70), _point(300, 170)],
        experiment_id="FLOW_TEST_01",
        nozzle_id="G12_A",
    )
    json_path = tmp_path / "flow_rate_calibration.json"
    csv_path = json_path.with_suffix(".csv")
    graph_path = json_path.with_suffix(".jpg")
    save_calibration_model(model, json_path)
    write_calibration_csv(model, csv_path)
    write_calibration_graph(model, graph_path)
    loaded = load_calibration_model(json_path)
    assert loaded.r_squared == pytest.approx(1.0)
    assert loaded.experiment_id == "FLOW_TEST_01"
    assert loaded.nozzle_id == "G12_A"
    assert '"experiment_id": "FLOW_TEST_01"' in json_path.read_text()
    assert '"nozzle_id": "G12_A"' in json_path.read_text()
    assert "mass_flow_g_per_h" in csv_path.read_text()
    assert graph_path.read_bytes().startswith(b"\xff\xd8\xff")


def test_scale_read_retries_transient_missing_values(monkeypatch: pytest.MonkeyPatch) -> None:
    class IntermittentScale:
        def __init__(self) -> None:
            self.values = iter([None, None, 12.5])

        def read_weight_g(self) -> float | None:
            return next(self.values)

    monkeypatch.setattr("droplet_lab.flow_rate.time.sleep", lambda _seconds: None)
    assert _read_valid_weight(IntermittentScale()) == 12.5  # type: ignore[arg-type]


def test_locked_artifact_uses_timestamped_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = fit_calibration(
        [_point(100, 70), _point(300, 170)],
        experiment_id="FLOW_TEST_01",
        nozzle_id="G12_A",
    )
    intended = tmp_path / "flow.csv"
    written: list[Path] = []

    def writer(_model: object, path: Path) -> None:
        if path == intended:
            raise PermissionError(path)
        written.append(path)

    monkeypatch.setattr(
        "droplet_lab.flow_rate.utc_now_filename_safe",
        lambda: "2026-07-20T13-00-00",
    )
    actual = _write_artifact_with_fallback(writer, model, intended)
    assert actual == tmp_path / "flow_2026-07-20T13-00-00.csv"
    assert written == [actual]


def test_configured_model_uses_timestamped_history_and_stable_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_experiment(Path("experiments/example_hpmc.yaml"))
    cfg = cfg.model_copy(
        update={"flow_rate": FlowRateConfig(model_path=tmp_path / "flow_rate_calibration.json")}
    )
    monkeypatch.setattr(
        "droplet_lab.flow_rate.utc_now_filename_safe",
        lambda: "2026-07-20T14-00-00",
    )
    model, csv_path, graph, latest = _calibration_output_paths(cfg)
    history = tmp_path / "2026-07-20T14-00-00__flow_rate_calibration"
    assert model == history / "flow_rate_calibration.json"
    assert csv_path == history / "flow_rate_calibration.csv"
    assert graph == history / "flow_rate_calibration.jpg"
    assert latest == tmp_path / "flow_rate_calibration.json"


@pytest.mark.parametrize(
    ("weights", "selected_index"),
    [
        ([100.0, 99.0, 105.0, 98.0, 97.0], 1),
        ([100.0, 99.0, 105.0, 98.0], 1),
        ([99.0], 0),
        ([99.0, 99.0, 99.0, 99.0], 1),
    ],
    ids=["odd", "even-lower-middle", "single", "stable-ties"],
)
def test_weight_selection_preserves_measurement_timestamp(
    weights: list[float], selected_index: int
) -> None:
    samples = [WeightSample(float(index), weight) for index, weight in enumerate(weights)]
    original = samples.copy()
    selected = _select_weight_sample(samples)
    assert selected is samples[selected_index]
    assert samples == original


def test_weight_selection_rejects_empty_window() -> None:
    with pytest.raises(ValueError, match="at least one sample"):
        _select_weight_sample([])


def test_calibration_uses_selected_timestamps_and_preserves_window_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    class ScriptedScale(FakeScale):
        def __init__(self) -> None:
            super().__init__()
            self.weights = iter(
                [
                    100.0,
                    99.0,
                    105.0,
                    98.0,
                    96.0,
                    97.0,
                    95.0,
                    94.0,
                    100.0,
                    99.0,
                    105.0,
                    98.0,
                    92.0,
                    95.0,
                    93.0,
                    91.0,
                ]
            )

        def read_weight_g(self) -> float | None:
            return next(self.weights)

    monkeypatch.setattr("droplet_lab.flow_rate.time.monotonic", lambda: now)
    monkeypatch.setattr("droplet_lab.flow_rate.time.sleep", sleep)
    cfg = load_experiment(Path("experiments/example_hpmc.yaml"))
    cfg = cfg.model_copy(
        update={
            "flow_rate": FlowRateConfig(
                calibration_start_rpm=100,
                calibration_steps=2,
                calibration_step_rpm=100,
                pre_measurement_run_s=0,
                measurement_s=10,
                median_samples=4,
                median_sample_interval_s=1,
            ),
            "output": cfg.output.model_copy(update={"base_dir": tmp_path}),
        }
    )
    pump = FakePump()
    model, model_path, csv_path, graph_path = run_flow_rate_calibration(
        cfg=cfg, pump=pump, scale=ScriptedScale()
    )
    first, second = model.measurements
    assert first.start_weight_g == 99.0
    assert first.end_weight_g == 95.0
    assert first.measurement_s == 11.0  # Selected samples at t=1 and t=12.
    assert first.mass_difference_g == 4.0
    assert first.mass_flow_g_per_h == pytest.approx(4.0 / 11.0 * 3600.0)
    assert second.start_weight_g == 99.0
    assert second.end_weight_g == 92.0
    assert second.measurement_s == 9.0  # Selected samples at t=14 and t=23.
    assert second.mass_flow_g_per_h == pytest.approx(7.0 / 9.0 * 3600.0)
    assert [sample.elapsed_s for sample in first.start_samples] == [0, 1, 2, 3]
    assert [sample.elapsed_s for sample in first.end_samples] == [10, 11, 12, 13]
    assert [sample.elapsed_s for sample in second.end_samples] == [23, 24, 25, 26]
    assert sleeps == [1, 1, 1, 7, 1, 1, 1] * 2
    assert pump.get_target_speed_rpm() == 0
    assert load_calibration_model(model_path) == model
    with csv_path.open(encoding="utf-8", newline="") as fp:
        rows = list(csv.DictReader(fp, delimiter=";"))
    assert float(rows[0]["measurement_s"]) == 11.0
    assert float(rows[0]["mass_flow_g_per_h"]) == first.mass_flow_g_per_h
    assert graph_path.read_bytes().startswith(b"\xff\xd8\xff")


@pytest.mark.parametrize(
    ("end_sample", "error"),
    [
        (WeightSample(1.0, 9.0), "elapsed time must be positive"),
        (WeightSample(0.0, 9.0), "elapsed time must be positive"),
        (WeightSample(11.0, 10.0), "mass difference.*must be positive"),
        (WeightSample(11.0, 11.0), "mass difference.*must be positive"),
    ],
    ids=["zero-duration", "negative-duration", "zero-mass-loss", "negative-mass-loss"],
)
def test_calibration_stops_pump_on_invalid_measurement(
    end_sample: WeightSample, error: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows = iter([[WeightSample(1.0, 10.0)], [end_sample]])

    def read_window(
        pump: Pump, scale: Scale, cfg: FlowRateConfig, started_at: float
    ) -> list[WeightSample]:
        return next(windows)

    monkeypatch.setattr("droplet_lab.flow_rate._read_weight_window", read_window)
    monkeypatch.setattr("droplet_lab.flow_rate.time.monotonic", lambda: 0.0)
    monkeypatch.setattr("droplet_lab.flow_rate.time.sleep", lambda _seconds: None)
    cfg = load_experiment(Path("experiments/example_hpmc.yaml"))
    pump = FakePump()
    with pytest.raises(ValueError, match=error):
        run_flow_rate_calibration(cfg=cfg, pump=pump, scale=FakeScale())
    assert pump.get_target_speed_rpm() == 0


def test_paired_flow_quartiles_use_each_pairs_elapsed_time() -> None:
    point = replace(
        _point(100, 1000),
        start_samples=[WeightSample(float(index), 10.0) for index in range(4)],
        end_samples=[
            WeightSample(100.0, 9.0),
            WeightSample(201.0, 6.0),
            WeightSample(102.0, 5.0),
            WeightSample(53.0, 5.0),
        ],
    )
    # Paired flows are 36, 72, 180, 360 g/h: interpolate at indices 0.75 and 2.25.
    assert _paired_flow_quartiles(point) == pytest.approx((63.0, 225.0))


@pytest.mark.parametrize(
    ("start_samples", "end_samples"),
    [
        ([], []),
        ([], [WeightSample(10.0, 9.0)]),
        ([WeightSample(0.0, 10.0)], []),
        ([WeightSample(0.0, 10.0)], [WeightSample(10.0, 9.0), WeightSample(11.0, 8.0)]),
        ([WeightSample(0.0, 10.0)], [WeightSample(0.0, 9.0)]),
        ([WeightSample(1.0, 10.0)], [WeightSample(0.0, 9.0)]),
        ([WeightSample(0.0, float("nan"))], [WeightSample(10.0, 9.0)]),
        ([WeightSample(float("inf"), 10.0)], [WeightSample(10.0, 9.0)]),
        ([WeightSample(0.0, 10.0)], [WeightSample(float("nan"), 9.0)]),
        ([WeightSample(0.0, 10.0)], [WeightSample(10.0, float("inf"))]),
        ([WeightSample(0.0, 1e308)], [WeightSample(1.0, -1e308)]),
    ],
)
def test_paired_flow_quartiles_omit_unusable_windows(
    start_samples: list[WeightSample], end_samples: list[WeightSample]
) -> None:
    point = replace(_point(100, 70), start_samples=start_samples, end_samples=end_samples)
    assert _paired_flow_quartiles(point) is None


def test_paired_flow_quartiles_exclude_invalid_pairs() -> None:
    point = replace(
        _point(100, 70),
        start_samples=[WeightSample(0.0, 10.0)] * 5,
        end_samples=[
            WeightSample(100.0, 9.0),
            WeightSample(100.0, float("nan")),
            WeightSample(0.0, 9.0),
            WeightSample(-1.0, 9.0),
            WeightSample(float("inf"), 9.0),
        ],
    )
    assert _paired_flow_quartiles(point) == (36.0, 36.0)


def test_paired_flow_quartiles_retain_finite_negative_flows() -> None:
    point = replace(
        _point(100, 70),
        start_samples=[WeightSample(0.0, 10.0)] * 3,
        end_samples=[WeightSample(100.0, weight) for weight in (11.0, 10.0, 9.0)],
    )
    assert _paired_flow_quartiles(point) == (-18.0, 18.0)


def test_graph_renders_exact_bounds_independently_of_measured_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.container import ErrorbarContainer

    first = replace(
        _point(100, 1000),
        start_samples=[WeightSample(0.0, 10.0)] * 4,
        end_samples=[WeightSample(100.0, weight) for weight in (9.0, 8.0, 5.0, 0.0)],
    )
    second = replace(
        _point(200, 2000),
        start_samples=[WeightSample(0.0, 10.0)],
        end_samples=[WeightSample(100.0, 9.0)],
    )
    model = fit_calibration([first, second, _point(300, 3000)])
    figure, axes = plt.subplots()
    monkeypatch.setattr(plt, "subplots", lambda **_kwargs: (figure, axes))
    path = tmp_path / "percentiles.jpg"
    write_calibration_graph(model, path)
    assert path.read_bytes().startswith(b"\xff\xd8\xff")
    assert np.asarray(axes.collections[0].get_offsets()).tolist() == [
        [100, 1000],
        [200, 2000],
        [300, 3000],
    ]
    assert len(axes.containers) == 2  # No bar for the legacy point without samples.
    first_bar, second_bar = axes.containers
    assert isinstance(first_bar, ErrorbarContainer)
    assert isinstance(second_bar, ErrorbarContainer)
    assert first_bar.lines[2][0].get_segments()[0].tolist() == [[100, 63], [100, 225]]
    assert second_bar.lines[2][0].get_segments()[0].tolist() == [[200, 36], [200, 36]]
    assert np.asarray(first_bar.lines[1][0].get_ydata()).tolist() == [63]
    assert np.asarray(first_bar.lines[1][1].get_ydata()).tolist() == [225]
    assert (
        axes.get_legend_handles_labels()[1].count("25th\u201375th percentile of paired flows") == 1
    )
    assert not plt.fignum_exists(figure.number)
