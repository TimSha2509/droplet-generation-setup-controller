import pytest

from droplet_lab.config import SweepConfig
from droplet_lab.sweep import expand_sweep


@pytest.mark.parametrize("enabled", [False, True])
def test_base_measurement_config_and_order(enabled: bool) -> None:
    cfg = SweepConfig(
        speeds_rpm=[200, 400],
        frequencies_hz=[20.0],
        amplitudes_vpp=[3.0],
        hold_s=1.0,
        base_measurement=enabled,
    )
    combos = expand_sweep(
        speeds_rpm=cfg.speeds_rpm,
        frequencies_hz=[20.0],
        amplitudes_vpp=[3.0],
        hold_s=cfg.hold_s,
        base_measurement=cfg.base_measurement,
    )
    assert len(combos) == (4 if enabled else 2)
    if enabled:
        assert [c.frequency_hz for c in combos] == [0, 20, 0, 20]
        assert [c.changed for c in combos] == ["initial", "freq", "rpm", "freq"]
        for combo in combos[::2]:
            assert combo.amplitude_vpp == combo.target_displacement_um == 0
            assert combo.hold_s == 1.0


def test_base_measurements_join_shuffle_and_preserve_flow_targets() -> None:
    combos = expand_sweep(
        target_mass_flows_g_per_h=[100.0, 200.0],
        resolved_speeds_rpm={100.0: 200, 200.0: 400},
        frequencies_hz=[20.0],
        displacements_um=[10.0],
        resolved_amplitudes_vpp={(20.0, 10.0): 3.0},
        hold_s=1.0,
        base_measurement=True,
        randomize=True,
    )
    assert [c.combo_index for c in combos] == [3, 1, 2, 4]
    bases = [c for c in combos if c.frequency_hz == 0]
    assert {c.target_mass_flow_g_per_h for c in bases} == {100.0, 200.0}
    assert all(c.target_displacement_um == 0 for c in bases)
