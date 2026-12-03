"""Cross-product expansion of the experiment sweep.

A sweep is RPM, frequency, and either function-generator amplitude or target
peak-to-peak displacement. ``expand_sweep`` produces the full cross-product with
RPM outermost and the actuation axis innermost. When requested, that full
cross-product is shuffled with a deterministic Fisher-Yates shuffle before
execution.

Each combination carries a ``changed`` flag that names the slowest parameter
that differs from the previous executed combination. The orchestrator uses that
to pick the right stabilization time.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

ChangedKind = Literal["initial", "rpm", "freq", "amp"]
RANDOM_SHUFFLE_SEED = 0
RANDOMIZATION_ALGORITHM = "Fisher-Yates shuffle using Python random.Random(seed=0)"


@dataclass(frozen=True, slots=True)
class SweepCombination:
    combo_index: int
    set_speed_rpm: int
    frequency_hz: float
    amplitude_vpp: float
    hold_s: float
    changed: ChangedKind
    target_displacement_um: float | None = None
    target_mass_flow_g_per_h: float | None = None


def expand_sweep(
    *,
    speeds_rpm: list[int] | None = None,
    target_mass_flows_g_per_h: list[float] | None = None,
    resolved_speeds_rpm: dict[float, int] | None = None,
    frequencies_hz: list[float],
    amplitudes_vpp: list[float] | None = None,
    displacements_um: list[float] | None = None,
    relative_displacements: list[float] | None = None,
    resolved_amplitudes_vpp: dict[tuple[float, float], float] | None = None,
    resolved_displacements_um: dict[tuple[float, float], float] | None = None,
    hold_s: float,
    randomize: bool = False,
    base_measurement: bool = False,
) -> list[SweepCombination]:
    if (speeds_rpm is None) == (target_mass_flows_g_per_h is None):
        raise ValueError("exactly one of speeds_rpm or target_mass_flows_g_per_h is required")
    if target_mass_flows_g_per_h is not None and resolved_speeds_rpm is None:
        raise ValueError("resolved_speeds_rpm is required for target mass-flow sweeps")
    if target_mass_flows_g_per_h is not None:
        assert resolved_speeds_rpm is not None
    resolved_flow_speeds = resolved_speeds_rpm or {}
    if sum(axis is not None for axis in (amplitudes_vpp, displacements_um, relative_displacements)) != 1:
        raise ValueError(
            "exactly one of amplitudes_vpp, displacements_um, or relative_displacements is required"
        )
    if (displacements_um is not None or relative_displacements is not None) and resolved_amplitudes_vpp is None:
        raise ValueError("resolved_amplitudes_vpp is required for displacement sweeps")
    if relative_displacements is not None and resolved_displacements_um is None:
        raise ValueError("resolved_displacements_um is required for relative displacement sweeps")

    out: list[SweepCombination] = []
    idx = 0
    pump_points = (
        [(int(rpm), None) for rpm in speeds_rpm]
        if speeds_rpm is not None
        else [
            (int(resolved_flow_speeds[float(target)]), float(target))
            for target in target_mass_flows_g_per_h or []
        ]
    )
    for rpm, target_mass_flow_g_per_h in pump_points:
        if base_measurement:
            idx += 1
            out.append(
                SweepCombination(
                    combo_index=idx,
                    set_speed_rpm=rpm,
                    frequency_hz=0.0,
                    amplitude_vpp=0.0,
                    target_displacement_um=0.0,
                    target_mass_flow_g_per_h=target_mass_flow_g_per_h,
                    hold_s=hold_s,
                    changed="initial",
                )
            )
        for freq in frequencies_hz:
            for amp, target_displacement_um in _actuation_points(
                freq,
                amplitudes_vpp=amplitudes_vpp,
                displacements_um=displacements_um,
                relative_displacements=relative_displacements,
                resolved_amplitudes_vpp=resolved_amplitudes_vpp,
                resolved_displacements_um=resolved_displacements_um,
            ):
                idx += 1
                out.append(
                    SweepCombination(
                        combo_index=idx,
                        set_speed_rpm=rpm,
                        frequency_hz=float(freq),
                        amplitude_vpp=float(amp),
                        target_displacement_um=target_displacement_um,
                        target_mass_flow_g_per_h=target_mass_flow_g_per_h,
                        hold_s=hold_s,
                        changed="initial",
                    )
                )
    if randomize:
        _fisher_yates_shuffle(out, seed=RANDOM_SHUFFLE_SEED)
    return _with_execution_changes(out)


def _fisher_yates_shuffle(combos: list[SweepCombination], *, seed: int) -> None:
    rng = random.Random(seed)
    for i in range(len(combos) - 1, 0, -1):
        j = rng.randrange(i + 1)
        combos[i], combos[j] = combos[j], combos[i]


def _with_execution_changes(combos: list[SweepCombination]) -> list[SweepCombination]:
    out: list[SweepCombination] = []
    prev_rpm: int | None = None
    prev_freq: float | None = None
    for combo in combos:
        if prev_rpm is None:
            changed: ChangedKind = "initial"
        elif combo.set_speed_rpm != prev_rpm:
            changed = "rpm"
        elif combo.frequency_hz != prev_freq:
            changed = "freq"
        else:
            changed = "amp"
        out.append(
            SweepCombination(
                combo_index=combo.combo_index,
                set_speed_rpm=combo.set_speed_rpm,
                frequency_hz=combo.frequency_hz,
                amplitude_vpp=combo.amplitude_vpp,
                target_displacement_um=combo.target_displacement_um,
                target_mass_flow_g_per_h=combo.target_mass_flow_g_per_h,
                hold_s=combo.hold_s,
                changed=changed,
            )
        )
        prev_rpm = combo.set_speed_rpm
        prev_freq = combo.frequency_hz
    return out


def _actuation_points(
    frequency_hz: float,
    *,
    amplitudes_vpp: list[float] | None,
    displacements_um: list[float] | None,
    relative_displacements: list[float] | None,
    resolved_amplitudes_vpp: dict[tuple[float, float], float] | None,
    resolved_displacements_um: dict[tuple[float, float], float] | None,
) -> list[tuple[float, float | None]]:
    if amplitudes_vpp is not None:
        return [(float(amp), None) for amp in amplitudes_vpp]
    assert resolved_amplitudes_vpp is not None
    values = displacements_um if displacements_um is not None else relative_displacements
    assert values is not None
    if displacements_um is None:
        assert resolved_displacements_um is not None
    resolved_targets = resolved_displacements_um or {}
    return [
        (
            float(
                resolved_amplitudes_vpp[
                    (
                        float(frequency_hz),
                        float(value)
                        if displacements_um is not None
                        else float(
                            resolved_targets[(float(frequency_hz), float(value))]
                        ),
                    )
                ]
            ),
            float(value)
            if displacements_um is not None
            else float(resolved_targets[(float(frequency_hz), float(value))]),
        )
        for value in values
    ]
