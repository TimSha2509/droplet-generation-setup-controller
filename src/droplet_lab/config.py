"""Pydantic v2 models for experiment configuration.

A complete experiment is one YAML file under ``experiments/``. ``load_experiment``
parses, validates, and returns an ``ExperimentConfig``. Any structural problem in
the YAML (typo, wrong type, missing field, value out of range) raises
``ValidationError`` with a precise location.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Final, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    field_validator,
    model_validator,
)

MAX_AMPLITUDE_VPP: Final[float] = 9.5


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class VibrometerConfig(_StrictModel):
    factor_um_per_v: PositiveFloat


class SweepConfig(_StrictModel):
    speeds_rpm: Annotated[list[PositiveInt], Field(min_length=1)] | None = None
    target_mass_flows_g_per_h: Annotated[list[PositiveFloat], Field(min_length=1)] | None = None
    frequencies_hz: Annotated[list[PositiveFloat], Field(min_length=1)] | None = None
    frequency_interval_hz: tuple[PositiveFloat, PositiveFloat] | None = None
    frequency_resolution_hz: PositiveFloat | None = None
    amplitudes_vpp: Annotated[list[PositiveFloat], Field(min_length=1)] | None = None
    displacements_um: Annotated[list[PositiveFloat], Field(min_length=1)] | None = None
    relative_displacements: Annotated[list[float], Field(min_length=1)] | None = None
    hold_s: PositiveFloat
    random: bool = False
    base_measurement: bool = False

    @field_validator("amplitudes_vpp")
    @classmethod
    def _amplitudes_within_hardware_limit(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return value
        for amp in value:
            if amp > MAX_AMPLITUDE_VPP:
                raise ValueError(
                    f"amplitude {amp} Vpp exceeds hardware limit {MAX_AMPLITUDE_VPP} Vpp"
                )
        return value

    @model_validator(mode="after")
    def _exactly_one_actuation_axis(self) -> SweepConfig:
        has_amplitudes = self.amplitudes_vpp is not None
        has_displacements = self.displacements_um is not None
        has_relative = self.relative_displacements is not None
        if sum((has_amplitudes, has_displacements, has_relative)) != 1:
            raise ValueError(
                "exactly one of sweep.amplitudes_vpp, sweep.displacements_um, or "
                "sweep.relative_displacements is required"
            )
        return self

    @model_validator(mode="after")
    def _frequency_axis_valid(self) -> SweepConfig:
        has_values = self.frequencies_hz is not None
        has_interval = self.frequency_interval_hz is not None
        if has_values == has_interval:
            raise ValueError(
                "exactly one of sweep.frequencies_hz or sweep.frequency_interval_hz is required"
            )
        if has_interval != (self.frequency_resolution_hz is not None):
            raise ValueError(
                "sweep.frequency_resolution_hz is required with frequency_interval_hz and "
                "must not be used with frequencies_hz"
            )
        if has_interval:
            assert self.frequency_interval_hz is not None
            if self.frequency_interval_hz[1] < self.frequency_interval_hz[0]:
                raise ValueError("frequency_interval_hz stop must be >= start")
            self.measurement_frequencies_hz()
        return self

    @field_validator("relative_displacements")
    @classmethod
    def _relative_displacements_in_range(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and any(relative <= 0 or relative > 1 for relative in value):
            raise ValueError("relative displacements must be greater than 0 and at most 1.0")
        return value

    def measurement_frequencies_hz(self) -> list[float]:
        if self.frequencies_hz is not None:
            return [float(value) for value in self.frequencies_hz]
        assert self.frequency_interval_hz is not None
        assert self.frequency_resolution_hz is not None
        start, stop = map(float, self.frequency_interval_hz)
        resolution = float(self.frequency_resolution_hz)
        count = int((stop - start) / resolution + 1e-9)
        values = [round(start + index * resolution, 12) for index in range(count + 1)]
        if values[-1] < stop - 1e-9:
            raise ValueError("frequency_resolution_hz must divide the frequency interval exactly")
        values[-1] = stop
        return values

    @model_validator(mode="after")
    def _exactly_one_pump_axis(self) -> SweepConfig:
        if (self.speeds_rpm is None) == (self.target_mass_flows_g_per_h is None):
            raise ValueError("exactly one pump axis is required")
        return self


class TimingConfig(_StrictModel):
    stabilization_rpm_change_s: NonNegativeFloat
    stabilization_freq_change_s: NonNegativeFloat
    stabilization_amp_change_s: NonNegativeFloat
    image_interval_s: PositiveFloat
    camera_latency_tolerance_s: NonNegativeFloat = 0.0
    wait_time_camera: NonNegativeFloat = 0.0


class LimitsConfig(_StrictModel):
    max_speed_rpm: PositiveInt = 1000


class PumpConfig(_StrictModel):
    port: str
    baudrate: PositiveInt = 9600


class OscilloscopeConfig(_StrictModel):
    visa_resource: str
    timeout_ms: PositiveInt = 5000


class CameraConfig(_StrictModel):
    digicam_url: str = "http://localhost:5513"
    request_timeout_s: PositiveFloat = 10.0
    trigger_backend: Literal["digicam", "arduino"] = "digicam"
    shutter_port: str | None = None
    shutter_baudrate: PositiveInt = 9600
    shutter_pulse_ms: PositiveInt = 300
    shutter_read_timeout_s: PositiveFloat = 2.0

    @model_validator(mode="after")
    def _arduino_requires_port(self) -> CameraConfig:
        if self.trigger_backend == "arduino" and not self.shutter_port:
            raise ValueError("devices.camera.shutter_port is required for Arduino triggering")
        return self


class FunctionGeneratorConfig(_StrictModel):
    port: str
    channel: Literal[1, 2] = 1
    baudrate: PositiveInt = 115200


class ScaleConfig(_StrictModel):
    enabled: bool = False
    port: str | None = None
    baudrate: PositiveInt = 1200
    interval_s: PositiveFloat = 5.0


class DisplacementConfig(_StrictModel):
    model_path: Path | None = None
    max_voltage_table_path: Path | None = None
    amplifier_gain: PositiveFloat = 2.0
    calibration_start_hz: PositiveFloat = 10.0
    calibration_stop_hz: PositiveFloat = 120.0
    calibration_step_hz: PositiveFloat = 10.0
    calibration_min_voltage_vpp: Annotated[float, Field(gt=0, lt=MAX_AMPLITUDE_VPP)] | None = None
    voltage_steps: Annotated[int, Field(ge=2)] = 5
    measurement_s: PositiveFloat = 10.0
    scope_interval_s: PositiveFloat = 0.5
    validation_enabled: bool = False
    validation_threshold_percent: PositiveFloat = 10.0
    validation_max_iterations: Annotated[int, Field(ge=1)] = 8
    validation_min_voltage_step_vpp: Annotated[float, Field(gt=0, lt=MAX_AMPLITUDE_VPP)] = 0.01
    allow_extrapolation: bool = False

    @field_validator("model_path", "max_voltage_table_path", mode="after")
    @classmethod
    def _resolve_optional_path(cls, value: Path | None) -> Path | None:
        if value is None:
            return value
        return value.expanduser().absolute()

    @model_validator(mode="after")
    def _calibration_range_valid(self) -> DisplacementConfig:
        if self.calibration_stop_hz < self.calibration_start_hz:
            raise ValueError("displacement.calibration_stop_hz must be >= calibration_start_hz")
        return self


class FlowRateConfig(_StrictModel):
    model_path: Path | None = None
    calibration_start_rpm: PositiveInt = 300
    calibration_steps: Annotated[int, Field(ge=2)] = 3
    calibration_step_rpm: PositiveInt = 300
    pre_measurement_run_s: NonNegativeFloat = 30.0
    measurement_s: PositiveFloat = 100.0
    median_samples: Annotated[int, Field(ge=1)] = 4
    median_sample_interval_s: PositiveFloat = 5.0
    allow_extrapolation: bool = False

    @field_validator("model_path", mode="after")
    @classmethod
    def _resolve_optional_path(cls, value: Path | None) -> Path | None:
        return None if value is None else value.expanduser().absolute()

    @model_validator(mode="after")
    def _measurement_long_enough_for_windows(self) -> FlowRateConfig:
        window_s = (self.median_samples - 1) * self.median_sample_interval_s
        if self.measurement_s < window_s:
            raise ValueError(
                "flow_rate.measurement_s must be at least the duration of one median window "
                f"({window_s:g}s)"
            )
        return self


class DevicesConfig(_StrictModel):
    pump: PumpConfig
    oscilloscope: OscilloscopeConfig
    camera: CameraConfig
    function_generator: FunctionGeneratorConfig
    scale: ScaleConfig = Field(default_factory=ScaleConfig)


class OutputConfig(_StrictModel):
    base_dir: Path

    @field_validator("base_dir", mode="after")
    @classmethod
    def _resolve(cls, value: Path) -> Path:
        return value.expanduser().absolute()


class ExperimentConfig(_StrictModel):
    experiment_id: str = Field(min_length=1)
    nozzle_id: str = Field(min_length=1)
    vibrometer: VibrometerConfig
    sweep: SweepConfig
    timing: TimingConfig
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    displacement: DisplacementConfig = Field(default_factory=DisplacementConfig)
    flow_rate: FlowRateConfig = Field(default_factory=FlowRateConfig)
    devices: DevicesConfig
    output: OutputConfig

    @model_validator(mode="after")
    def _speeds_within_limits(self) -> ExperimentConfig:
        max_rpm = self.limits.max_speed_rpm
        for i, rpm in enumerate(self.sweep.speeds_rpm or []):
            if rpm > max_rpm:
                raise ValueError(
                    f"sweep.speeds_rpm[{i}]={rpm} exceeds limits.max_speed_rpm={max_rpm}"
                )
        return self

    @model_validator(mode="after")
    def _flow_mode_requires_model_path(self) -> ExperimentConfig:
        if self.sweep.target_mass_flows_g_per_h is not None and self.flow_rate.model_path is None:
            raise ValueError(
                "flow_rate.model_path is required when using sweep.target_mass_flows_g_per_h"
            )
        return self

    @model_validator(mode="after")
    def _displacement_mode_requires_model_path(self) -> ExperimentConfig:
        if (
            self.sweep.displacements_um is not None
            or self.sweep.relative_displacements is not None
        ) and self.displacement.model_path is None:
            raise ValueError(
                "displacement.model_path is required when using sweep.displacements_um"
            )
        return self

    @model_validator(mode="after")
    def _hold_s_covers_rpm_stabilization(self) -> ExperimentConfig:
        if self.sweep.hold_s < self.timing.stabilization_rpm_change_s:
            raise ValueError(
                f"sweep.hold_s={self.sweep.hold_s} must be >= "
                f"timing.stabilization_rpm_change_s={self.timing.stabilization_rpm_change_s}"
            )
        return self


def load_experiment(path: Path | str) -> ExperimentConfig:
    """Load and validate an experiment YAML file."""
    raw = Path(path).read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at the YAML root")
    return ExperimentConfig.model_validate(data)
