"""Pure resolution of adaptive physical targets through controller calibrations."""

from __future__ import annotations

from bisect import bisect_left
from math import isfinite

from pydantic import BaseModel, ConfigDict, PositiveFloat, PositiveInt, model_validator

from droplet_lab.config import MAX_AMPLITUDE_VPP, ExperimentConfig
from droplet_lab.devices.function_generator_psg9080 import command_units
from droplet_lab.displacement import (
    CalibrationModel,
    VoltageLimitPoint,
    predict_displacement_um,
    resolve_displacement,
    safe_amplitude_limit_vpp,
    validate_calibration_model,
)
from droplet_lab.flow_rate import (
    FlowRateCalibrationModel,
    resolve_mass_flow,
)
from droplet_lab.flow_rate import (
    validate_calibration_model as validate_flow_model,
)


class PhysicalCondition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    mass_flow_g_h: PositiveFloat
    frequency_hz: PositiveFloat
    displacement_pp_um: PositiveFloat


class CommandSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    speed_rpm: PositiveInt
    frequency_millihz: PositiveInt
    amplitude_millivpp: PositiveInt

    @property
    def frequency_hz(self) -> float:
        return self.frequency_millihz / 1000

    @property
    def amplitude_vpp(self) -> float:
        return self.amplitude_millivpp / 1000

    @property
    def key(self) -> tuple[int, int, int]:
        return self.speed_rpm, self.frequency_millihz, self.amplitude_millivpp


class ResolvedCondition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    requested: PhysicalCondition
    commands: CommandSettings
    predicted: PhysicalCondition


class TrialEnvelope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    mass_flow_g_h: tuple[PositiveFloat, PositiveFloat]
    frequency_hz: tuple[PositiveFloat, PositiveFloat]
    displacement_pp_um: tuple[PositiveFloat, PositiveFloat]
    speed_rpm: tuple[PositiveInt, PositiveInt]
    amplitude_vpp: tuple[PositiveFloat, PositiveFloat]
    # Optional piecewise-linear frequency and approved maximum displacement.
    displacement_ceiling: tuple[tuple[PositiveFloat, PositiveFloat], ...] = ()

    @model_validator(mode="after")
    def ordered_limits(self) -> TrialEnvelope:
        for bounds in (*self.physical_bounds, self.speed_rpm, self.amplitude_vpp):
            if bounds[0] > bounds[1]:
                raise ValueError("envelope minimum exceeds maximum")
        if self.displacement_ceiling:
            frequencies = [frequency for frequency, _ in self.displacement_ceiling]
            if frequencies != sorted(set(frequencies)):
                raise ValueError("displacement ceiling frequencies must be strictly increasing")
            if frequencies[0] > self.frequency_hz[0] or frequencies[-1] < self.frequency_hz[1]:
                raise ValueError("displacement ceiling must cover the operating frequency range")
        return self

    @property
    def physical_bounds(self) -> tuple[tuple[float, float], ...]:
        return self.mass_flow_g_h, self.frequency_hz, self.displacement_pp_um

    def check_physical(self, condition: PhysicalCondition) -> None:
        _check_range("mass flow", condition.mass_flow_g_h, self.mass_flow_g_h)
        _check_range("frequency", condition.frequency_hz, self.frequency_hz)
        _check_range("displacement", condition.displacement_pp_um, self.displacement_pp_um)
        table = self.displacement_ceiling
        if table:
            index = bisect_left([frequency for frequency, _ in table], condition.frequency_hz)
            high_f, high_d = table[index]
            ceiling = high_d
            if high_f != condition.frequency_hz:
                low_f, low_d = table[index - 1]
                ceiling = low_d + (high_d - low_d) * (condition.frequency_hz - low_f) / (
                    high_f - low_f
                )
            if condition.displacement_pp_um > ceiling:
                raise ValueError("displacement exceeds the frequency-dependent operating limit")


def _check_range(label: str, value: float, bounds: tuple[float, float]) -> None:
    if not bounds[0] <= value <= bounds[1]:
        raise ValueError(f"{label} value {value:g} is outside {bounds[0]:g}..{bounds[1]:g}")


class TrialResolver:
    """Resolves and checks predicted physical coordinates of PSG9080 commands."""

    def __init__(
        self,
        config: ExperimentConfig,
        envelope: TrialEnvelope,
        flow: FlowRateCalibrationModel,
        displacement: CalibrationModel,
        voltage_limits: tuple[VoltageLimitPoint, ...] = (),
    ) -> None:
        if config.displacement.validation_enabled:
            raise ValueError("adaptive execution requires displacement adjustment disabled")
        if config.displacement.amplifier_gain != displacement.amplifier_gain:
            raise ValueError("amplifier gain does not match the displacement calibration")
        if config.vibrometer.factor_um_per_v != displacement.vibrometer_factor_um_per_v:
            raise ValueError("vibrometer factor does not match the displacement calibration")
        if flow.nozzle_id is not None and flow.nozzle_id != config.nozzle_id:
            raise ValueError("flow calibration nozzle does not match the controller nozzle")
        validate_flow_model(flow)
        validate_calibration_model(displacement)
        flow_rates = [point.mass_flow_g_per_h for point in flow.measurements]
        speeds = [point.set_speed_rpm for point in flow.measurements]
        if (
            not all(
                isfinite(value)
                for value in (flow.slope_g_per_h_per_rpm, flow.intercept_g_per_h, *flow_rates)
            )
            or min(flow_rates) != flow.min_mass_flow_g_per_h
            or max(flow_rates) != flow.max_mass_flow_g_per_h
            or min(speeds) != flow.min_rpm
            or max(speeds) != flow.max_rpm
            or min(speeds) >= max(speeds)
        ):
            raise ValueError("flow calibration support does not match finite measured points")
        for curve in displacement.curves:
            values = [curve.frequency_hz, curve.safe_max_amplitude_vpp]
            for point in curve.measurements:
                values.extend((point.set_amplitude_vpp, point.median_displacement_um))
            if not all(isfinite(value) and value > 0 for value in values):
                raise ValueError("displacement calibration points must be finite and positive")
        self.config = config
        self.envelope = envelope
        self.flow = flow
        self.displacement = displacement
        self.voltage_limits = voltage_limits

    def resolve(self, requested: PhysicalCondition) -> ResolvedCondition:
        self.envelope.check_physical(requested)
        rpm = resolve_mass_flow(
            self.flow,
            target_mass_flow_g_per_h=requested.mass_flow_g_h,
            allow_extrapolation=False,
            max_speed_rpm=self.config.limits.max_speed_rpm,
        )
        frequency = command_units(requested.frequency_hz)
        amplitude = resolve_displacement(
            self.displacement,
            frequency_hz=frequency / 1000,
            target_displacement_um=requested.displacement_pp_um,
        )
        commands = CommandSettings(
            speed_rpm=rpm,
            frequency_millihz=frequency,
            amplitude_millivpp=command_units(amplitude),
        )
        return ResolvedCondition(
            requested=requested, commands=commands, predicted=self.predict(commands)
        )

    def predict(self, commands: CommandSettings) -> PhysicalCondition:
        """Check exact commands and return their executable physical coordinates."""
        rpm, frequency, amplitude = (
            commands.speed_rpm,
            commands.frequency_hz,
            commands.amplitude_vpp,
        )
        _check_range("command RPM", rpm, self.envelope.speed_rpm)
        _check_range("calibrated RPM", rpm, (self.flow.min_rpm, self.flow.max_rpm))
        _check_range("controller RPM", rpm, (1, self.config.limits.max_speed_rpm))
        _check_range("command Vpp", amplitude, self.envelope.amplitude_vpp)
        _check_range("generator Vpp", amplitude, (0, MAX_AMPLITUDE_VPP))
        if self.voltage_limits:
            limit = safe_amplitude_limit_vpp(
                frequency,
                limits=list(self.voltage_limits),
                amplifier_gain=self.config.displacement.amplifier_gain,
            )
            _check_range("amplified command Vpp", amplitude, (0, limit))
        flow = self.flow.slope_g_per_h_per_rpm * rpm + self.flow.intercept_g_per_h
        _check_range(
            "calibrated flow g/h",
            flow,
            (self.flow.min_mass_flow_g_per_h, self.flow.max_mass_flow_g_per_h),
        )
        predicted = PhysicalCondition(
            mass_flow_g_h=flow,
            frequency_hz=frequency,
            displacement_pp_um=predict_displacement_um(
                self.displacement, frequency_hz=frequency, amplitude_vpp=amplitude
            ),
        )
        self.envelope.check_physical(predicted)
        return predicted
