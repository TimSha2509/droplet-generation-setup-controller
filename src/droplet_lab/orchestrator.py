"""Experiment orchestrator.

Owns the lifecycle of one experiment run:

* Build the ``ExperimentDirectory``, persist ``experiment.json``.
* Read an initial scale weight (if enabled) before any worker starts.
* Spawn ``PumpWorker`` / ``ScopeWorker`` (and optional ``ScaleWorker``).
* Walk the sweep cross-product (rpm x freq x amp), driving the function
  generator directly, signalling speed changes via the pump command queue,
  running camera capture, and appending one ``runs.csv`` row per combo.
* Watch for ``error_event`` / ``stop_event`` and shut down deterministically.
"""

from __future__ import annotations

import json
import math
import queue
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from loguru import logger

from droplet_lab.config import ExperimentConfig
from droplet_lab.devices.base import (
    Camera,
    FunctionGenerator,
    Oscilloscope,
    Pump,
    Scale,
)
from droplet_lab.devices.camera_fake import FakeCamera
from droplet_lab.devices.function_generator_fake import FakeFunctionGenerator
from droplet_lab.devices.oscilloscope_fake import FakeOscilloscope
from droplet_lab.devices.pump_fake import FakePump
from droplet_lab.devices.scale_fake import FakeScale
from droplet_lab.displacement import resolve_sweep_displacements, resolve_sweep_relative_targets
from droplet_lab.flow_rate import resolve_sweep_mass_flows
from droplet_lab.logging_setup import setup_logging
from droplet_lab.state import (
    CameraStatus,
    ExperimentState,
    ExperimentStatus,
    StepStatus,
)
from droplet_lab.storage import (
    ExperimentDirectory,
    RunsRow,
    ScaleRow,
    utc_now_iso,
)
from droplet_lab.sweep import ChangedKind, SweepCombination, expand_sweep
from droplet_lab.trial_resolution import ResolvedCondition, TrialResolver
from droplet_lab.workers.camera_worker import (
    CameraResult,
    CameraResultStatus,
    run_camera_capture,
)
from droplet_lab.workers.pump_worker import PumpWorker, SetSpeedCommand
from droplet_lab.workers.scale_worker import ScaleWorker
from droplet_lab.workers.scope_worker import ScopeWorker


class DeviceBundle(TypedDict):
    pump: Pump
    scope: Oscilloscope
    camera: Camera
    function_generator: FunctionGenerator
    scale: Scale


@dataclass(frozen=True, slots=True)
class OrchestratorResult:
    status: ExperimentStatus
    experiment_dir: ExperimentDirectory
    failure_reason: str | None = None


_PUMP_LOG_INTERVAL_S = 5.0
_SCOPE_LOG_INTERVAL_S = 15.0


class _SessionStoppedError(RuntimeError):
    """A stop was requested before the controller opened devices."""


class Orchestrator:
    def __init__(
        self,
        *,
        config: ExperimentConfig,
        devices: DeviceBundle,
        state: ExperimentState,
        install_signal_handler: bool = False,
        resolved_amplitudes_vpp: dict[tuple[float, float], float] | None = None,
    ) -> None:
        self._cfg = config
        self._devices = devices
        self._state = state
        self._stop = threading.Event()
        self._error = threading.Event()
        self._install_signal_handler = install_signal_handler
        self._resolved_amplitudes_vpp = resolved_amplitudes_vpp
        self._log = logger.bind(component="orchestrator")
        self._initial_weight_g: float | None = None

    def request_stop(self) -> None:
        self._stop.set()

    def _handle_sigint(self, _signum: int, _frame: Any) -> None:
        self._stop.set()
        self._log.warning("Ctrl-C received; aborting experiment")
        raise KeyboardInterrupt

    def run(self) -> OrchestratorResult:
        exp = self._begin_run()
        status = ExperimentStatus.RUNNING
        failure_reason: str | None = None
        previous_sigint_handler: Any = None
        try:
            if self._install_signal_handler:
                previous_sigint_handler = signal.getsignal(signal.SIGINT)
                signal.signal(signal.SIGINT, self._handle_sigint)
            combos = self._fixed_combos()
            first_folder = exp.create_combo_folder(combos[0])
            self._activate_combo(combos[0])
            with self._device_session(exp) as (cmd_q, fg):
                status, failure_reason = self._walk_sweep(
                    exp=exp,
                    combos=combos,
                    first_folder=first_folder,
                    cmd_q=cmd_q,
                    camera=self._devices["camera"],
                    fg=fg,
                )
            if self._error.is_set() and status is ExperimentStatus.COMPLETED:
                status, failure_reason = ExperimentStatus.FAILED, "worker thread reported error"
        except KeyboardInterrupt:
            status, failure_reason = ExperimentStatus.ABORTED, "interrupted by Ctrl-C"
        except _SessionStoppedError as error:
            status, failure_reason = self._final_status_after_break(), str(error)
        except Exception as error:
            self._log.exception("orchestrator crashed")
            status, failure_reason = ExperimentStatus.FAILED, str(error)
        finally:
            if previous_sigint_handler is not None:
                signal.signal(signal.SIGINT, previous_sigint_handler)

        self._write_experiment_json(exp, status=status, failure_reason=failure_reason)
        return OrchestratorResult(status=status, experiment_dir=exp, failure_reason=failure_reason)

    def _begin_run(self) -> ExperimentDirectory:
        exp = ExperimentDirectory.create(
            base_dir=self._cfg.output.base_dir,
            experiment_id=self._cfg.experiment_id,
        )
        setup_logging(exp.root)
        self._log.info("experiment dir: {}", exp.root)
        self._write_experiment_json(exp, status=ExperimentStatus.RUNNING)
        return exp

    def _fixed_combos(self) -> list[SweepCombination]:
        return expand_sweep(
            speeds_rpm=(
                list(self._cfg.sweep.speeds_rpm) if self._cfg.sweep.speeds_rpm is not None else None
            ),
            target_mass_flows_g_per_h=(
                list(self._cfg.sweep.target_mass_flows_g_per_h)
                if self._cfg.sweep.target_mass_flows_g_per_h is not None
                else None
            ),
            resolved_speeds_rpm=resolve_sweep_mass_flows(self._cfg),
            frequencies_hz=self._cfg.sweep.measurement_frequencies_hz(),
            amplitudes_vpp=(
                list(self._cfg.sweep.amplitudes_vpp)
                if self._cfg.sweep.amplitudes_vpp is not None
                else None
            ),
            displacements_um=(
                list(self._cfg.sweep.displacements_um)
                if self._cfg.sweep.displacements_um is not None
                else None
            ),
            relative_displacements=(
                list(self._cfg.sweep.relative_displacements)
                if self._cfg.sweep.relative_displacements is not None
                else None
            ),
            resolved_amplitudes_vpp=(
                self._resolved_amplitudes_vpp
                if self._resolved_amplitudes_vpp is not None
                else resolve_sweep_displacements(self._cfg)
            ),
            resolved_displacements_um=resolve_sweep_relative_targets(self._cfg),
            hold_s=self._cfg.sweep.hold_s,
            randomize=self._cfg.sweep.random,
            base_measurement=self._cfg.sweep.base_measurement,
        )

    def _activate_combo(self, combo: SweepCombination) -> None:
        self._state.update(
            combo_index=combo.combo_index,
            set_speed_rpm=combo.set_speed_rpm,
            set_frequency_hz=combo.frequency_hz,
            set_amplitude_vpp=combo.amplitude_vpp,
            target_displacement_um=combo.target_displacement_um,
            target_mass_flow_g_per_h=combo.target_mass_flow_g_per_h,
        )

    @contextmanager
    def _device_session(
        self, exp: ExperimentDirectory
    ) -> Iterator[tuple[queue.Queue[SetSpeedCommand], FunctionGenerator]]:
        if self._stop.is_set():
            raise _SessionStoppedError("stop requested before opening devices")
        cmd_q: queue.Queue[SetSpeedCommand] = queue.Queue()
        threads: list[threading.Thread] = []
        with ExitStack() as stack:
            pump = stack.enter_context(self._devices["pump"])
            scope = stack.enter_context(self._devices["scope"])
            fg = stack.enter_context(self._devices["function_generator"])
            stack.enter_context(self._devices["camera"])
            scale_cm = (
                stack.enter_context(self._devices["scale"])
                if self._cfg.devices.scale.enabled
                else None
            )

            if scale_cm is not None:
                self._initial_weight_g = scale_cm.read_weight_g()
                exp.append_scale_row(
                    ScaleRow(
                        timestamp_utc=utc_now_iso(),
                        elapsed_s=0.0,
                        phase="initial",
                        combo_index=None,
                        set_speed_rpm=None,
                        set_frequency_hz=None,
                        set_amplitude_vpp=None,
                        weight_g=self._initial_weight_g,
                        target_displacement_um=None,
                        target_mass_flow_g_per_h=None,
                    )
                )
                self._write_experiment_json(exp, status=ExperimentStatus.RUNNING)
                self._log.info("initial weight: {} g", self._initial_weight_g)

            # Belt-and-suspenders: PSG9080.__enter__ also does this, but if a non-PSG9080
            # driver is in the bundle the orchestrator must enforce the safe-defaults itself.
            fg.set_sine()
            fg.enable_output(False)

            try:
                pump_worker = PumpWorker(
                    pump=pump,
                    state=self._state,
                    command_queue=cmd_q,
                    stop_event=self._stop,
                    error_event=self._error,
                    log_interval_s=_PUMP_LOG_INTERVAL_S,
                    experiment_dir=exp,
                )
                scope_worker = ScopeWorker(
                    scope=scope,
                    state=self._state,
                    stop_event=self._stop,
                    error_event=self._error,
                    log_interval_s=_SCOPE_LOG_INTERVAL_S,
                    vibrometer_factor_um_per_v=self._cfg.vibrometer.factor_um_per_v,
                    experiment_dir=exp,
                )
                pump_thread = threading.Thread(target=pump_worker.run, name="pump", daemon=True)
                scope_thread = threading.Thread(target=scope_worker.run, name="scope", daemon=True)
                pump_thread.start()
                threads.append(pump_thread)
                scope_thread.start()
                threads.append(scope_thread)

                scale_thread: threading.Thread | None = None
                if scale_cm is not None:
                    scale_worker = ScaleWorker(
                        scale=scale_cm,
                        state=self._state,
                        stop_event=self._stop,
                        error_event=self._error,
                        log_interval_s=self._cfg.devices.scale.interval_s,
                        experiment_dir=exp,
                    )
                    scale_thread = threading.Thread(
                        target=scale_worker.run, name="scale", daemon=True
                    )
                    scale_thread.start()
                    threads.append(scale_thread)

                yield cmd_q, fg
            finally:
                self._stop.set()
                for thread in threads:
                    thread.join(timeout=10.0)
                    if thread.is_alive():
                        self._error.set()
                        self._log.error("worker {} did not exit", thread.name)

    def _set_adaptive_speed(self, cmd_q: queue.Queue[SetSpeedCommand], rpm: int) -> None:
        if self._stop.is_set() or self._error.is_set():
            raise RuntimeError("controller stopped before pump command")
        completed = threading.Event()
        cmd_q.put(SetSpeedCommand(rpm=rpm, completed=completed))
        deadline = time.monotonic() + 10
        while not completed.wait(0.02):
            if self._stop.is_set() or self._error.is_set() or time.monotonic() >= deadline:
                self._error.set()
                self._stop.set()
                raise RuntimeError("pump command was not acknowledged")

    @contextmanager
    def open_fake_adaptive(self, resolver: TrialResolver) -> Iterator[AdaptiveSession]:
        """Open a sequential fake-device session with verified frame completion."""
        camera = self._devices["camera"]
        if not (
            isinstance(camera, FakeCamera)
            and camera.has_completed_images
            and isinstance(self._devices["pump"], FakePump)
            and isinstance(self._devices["scope"], FakeOscilloscope)
            and isinstance(self._devices["function_generator"], FakeFunctionGenerator)
            and isinstance(self._devices["scale"], FakeScale)
        ):
            raise ValueError("adaptive session requires fake devices and a completed-frame source")
        if resolver.config != self._cfg:
            raise ValueError("resolver and controller configurations differ")
        if self._cfg.sweep.hold_s <= self._cfg.timing.stabilization_rpm_change_s:
            raise ValueError("adaptive trial requires a positive imaging duration")
        exp = self._begin_run()
        status = ExperimentStatus.COMPLETED
        failure_reason: str | None = None
        try:
            with self._device_session(exp) as (cmd_q, fg):
                session = AdaptiveSession(self, resolver, exp, cmd_q, camera, fg)
                try:
                    yield session
                finally:
                    session.active = False
        except BaseException as error:
            status = ExperimentStatus.FAILED if self._error.is_set() else ExperimentStatus.ABORTED
            failure_reason = str(error)
            raise
        finally:
            if self._error.is_set():
                status = ExperimentStatus.FAILED
            self._write_experiment_json(exp, status=status, failure_reason=failure_reason)

    def _walk_sweep(
        self,
        *,
        exp: ExperimentDirectory,
        combos: list[SweepCombination],
        first_folder: Path,
        cmd_q: queue.Queue[SetSpeedCommand],
        camera: Camera,
        fg: FunctionGenerator,
        trial_id: str | None = None,
        on_frame: Callable[[int, str], None] | None = None,
    ) -> tuple[ExperimentStatus, str | None]:
        for execution_index, combo in enumerate(combos):
            if self._stop.is_set() or self._error.is_set():
                return self._final_status_after_break(), None

            step_folder = first_folder if execution_index == 0 else exp.create_combo_folder(combo)

            if execution_index > 0:
                self._activate_combo(combo)

            if combo.changed in ("initial", "rpm"):
                if trial_id is None:
                    cmd_q.put(SetSpeedCommand(rpm=combo.set_speed_rpm))
                else:
                    self._set_adaptive_speed(cmd_q, combo.set_speed_rpm)

            if combo.frequency_hz == 0.0:
                fg.enable_output(False)
            else:
                if combo.changed in ("initial", "rpm", "freq"):
                    fg.set_frequency_hz(combo.frequency_hz)
                fg.set_amplitude_vpp(combo.amplitude_vpp)
                if execution_index == 0 or combos[execution_index - 1].frequency_hz == 0.0:
                    fg.enable_output(True)

            step_meta = self._initial_step_meta(combo)
            if trial_id is not None:
                step_meta["trial_id"] = trial_id
            self._write_step_json(step_folder, step_meta)

            stabilization = self._stabilization_for(combo.changed)
            self._log.info(
                "combo {} rpm={} freq={}Hz amp={}Vpp changed={} - stabilizing {}s",
                combo.combo_index,
                combo.set_speed_rpm,
                combo.frequency_hz,
                combo.amplitude_vpp,
                combo.changed,
                stabilization,
            )
            step_meta["status"] = StepStatus.STABILIZING.value
            self._write_step_json(step_folder, step_meta)

            if self._wait(stabilization):
                step_meta["status"] = StepStatus.ABORTED.value
                step_meta["end_time_utc"] = utc_now_iso()
                self._write_step_json(step_folder, step_meta)
                self._append_runs_row(exp, combo, step_folder, step_meta, "aborted", None)
                return self._final_status_after_break(), None

            imaging_duration = max(0.0, combo.hold_s - stabilization)
            step_meta["status"] = StepStatus.IMAGING.value
            step_meta["imaging_planned_s"] = imaging_duration
            self._write_step_json(step_folder, step_meta)

            result: CameraResult = run_camera_capture(
                camera=camera,
                output_folder=step_folder / "images",
                interval_s=self._cfg.timing.image_interval_s,
                duration_s=imaging_duration,
                latency_tolerance_s=(
                    0.0 if on_frame is not None else self._cfg.timing.camera_latency_tolerance_s
                ),
                stop_event=self._stop,
                on_frame=on_frame,
            )
            step_meta["imaging_start_utc"] = result.imaging_start_utc
            step_meta["imaging_end_utc"] = result.imaging_end_utc
            step_meta["captures"] = result.captures

            match result.status:
                case CameraResultStatus.COMPLETED:
                    if self._error.is_set():
                        step_meta["status"] = StepStatus.ABORTED.value
                        step_meta["end_time_utc"] = utc_now_iso()
                        self._write_step_json(step_folder, step_meta)
                        self._append_runs_row(
                            exp, combo, step_folder, step_meta, "aborted", "worker failed"
                        )
                        return ExperimentStatus.FAILED, "worker thread reported error"
                    if self._wait_after_camera_if_needed(
                        execution_index=execution_index,
                        n_combos=len(combos),
                    ):
                        step_meta["status"] = StepStatus.ABORTED.value
                        step_meta["camera_status"] = CameraStatus.ABORTED.value
                        step_meta["end_time_utc"] = utc_now_iso()
                        self._write_step_json(step_folder, step_meta)
                        self._append_runs_row(exp, combo, step_folder, step_meta, "aborted", None)
                        return self._final_status_after_break(), None
                    step_meta["status"] = StepStatus.COMPLETED.value
                    step_meta["camera_status"] = CameraStatus.COMPLETED.value
                    step_meta["end_time_utc"] = utc_now_iso()
                    self._write_step_json(step_folder, step_meta)
                    self._append_runs_row(exp, combo, step_folder, step_meta, "completed", None)
                case CameraResultStatus.NO_IMAGING:
                    step_meta["status"] = StepStatus.COMPLETED_NO_IMAGING.value
                    step_meta["camera_status"] = CameraStatus.NOT_STARTED.value
                    step_meta["end_time_utc"] = utc_now_iso()
                    self._write_step_json(step_folder, step_meta)
                    self._append_runs_row(
                        exp, combo, step_folder, step_meta, "completed_no_imaging", None
                    )
                case CameraResultStatus.ABORTED:
                    step_meta["status"] = StepStatus.ABORTED.value
                    step_meta["camera_status"] = CameraStatus.ABORTED.value
                    step_meta["end_time_utc"] = utc_now_iso()
                    self._write_step_json(step_folder, step_meta)
                    self._append_runs_row(exp, combo, step_folder, step_meta, "aborted", None)
                    return self._final_status_after_break(), None
                case CameraResultStatus.FAILED:
                    step_meta["status"] = StepStatus.CAMERA_FAILED.value
                    step_meta["camera_status"] = CameraStatus.FAILED.value
                    step_meta["camera_error"] = result.error
                    step_meta["end_time_utc"] = utc_now_iso()
                    self._write_step_json(step_folder, step_meta)
                    self._append_runs_row(
                        exp, combo, step_folder, step_meta, "camera_failed", result.error
                    )
                    return ExperimentStatus.FAILED, f"camera failed at combo {combo.combo_index}"

        return ExperimentStatus.COMPLETED, None

    def _wait(self, seconds: float) -> bool:
        """Cooperative wait. Returns True if stop_event/error_event tripped."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._stop.is_set() or self._error.is_set():
                return True
            time.sleep(0.05)
        return False

    def _wait_after_camera_if_needed(self, *, execution_index: int, n_combos: int) -> bool:
        wait_s = self._cfg.timing.wait_time_camera
        if wait_s <= 0 or execution_index >= n_combos - 1:
            return False
        self._log.info("waiting {}s for camera buffer before next combo", wait_s)
        return self._wait(wait_s)

    def _final_status_after_break(self) -> ExperimentStatus:
        if self._error.is_set():
            return ExperimentStatus.FAILED
        return ExperimentStatus.ABORTED

    def _stabilization_for(self, changed: ChangedKind) -> float:
        t = self._cfg.timing
        if changed in ("initial", "rpm"):
            return t.stabilization_rpm_change_s
        if changed == "freq":
            return t.stabilization_freq_change_s
        return t.stabilization_amp_change_s

    def _initial_step_meta(self, combo: SweepCombination) -> dict[str, Any]:
        return {
            "experiment_id": self._cfg.experiment_id,
            "nozzle_id": self._cfg.nozzle_id,
            "vibrometer_factor_um_per_v": self._cfg.vibrometer.factor_um_per_v,
            "combo_index": combo.combo_index,
            "set_speed_rpm": combo.set_speed_rpm,
            "set_frequency_hz": combo.frequency_hz,
            "set_amplitude_vpp": combo.amplitude_vpp,
            "target_displacement_um": combo.target_displacement_um,
            "target_mass_flow_g_per_h": combo.target_mass_flow_g_per_h,
            "changed": combo.changed,
            "hold_s": combo.hold_s,
            "stabilization_s": self._stabilization_for(combo.changed),
            "image_interval_s": self._cfg.timing.image_interval_s,
            "camera_latency_tolerance_s": self._cfg.timing.camera_latency_tolerance_s,
            "wait_time_camera_s": self._cfg.timing.wait_time_camera,
            "start_time_utc": utc_now_iso(),
            "status": StepStatus.PLANNED.value,
            "camera_status": CameraStatus.NOT_STARTED.value,
            "captures": 0,
            "pump_csv": "pump.csv",
            "oscilloscope_csv": "oscilloscope.csv",
            "scale_csv": "../../scale.csv" if self._cfg.devices.scale.enabled else None,
        }

    def _write_step_json(self, folder: Path, payload: dict[str, Any]) -> None:
        ExperimentDirectory.write_json(folder / "step.json", payload)

    def _append_runs_row(
        self,
        exp: ExperimentDirectory,
        combo: SweepCombination,
        step_folder: Path,
        step_meta: dict[str, Any],
        status: str,
        failure_reason: str | None,
    ) -> None:
        exp.append_runs_row(
            RunsRow(
                timestamp_utc=utc_now_iso(),
                combo_index=combo.combo_index,
                experiment_id=self._cfg.experiment_id,
                nozzle_id=self._cfg.nozzle_id,
                set_speed_rpm=combo.set_speed_rpm,
                set_frequency_hz=combo.frequency_hz,
                set_amplitude_vpp=combo.amplitude_vpp,
                hold_s=combo.hold_s,
                step_folder=str(step_folder.relative_to(exp.root)),
                status=status,
                n_captures=int(step_meta.get("captures", 0)),
                failure_reason=failure_reason,
                target_displacement_um=combo.target_displacement_um,
                target_mass_flow_g_per_h=combo.target_mass_flow_g_per_h,
            )
        )

    def _write_experiment_json(
        self,
        exp: ExperimentDirectory,
        *,
        status: ExperimentStatus,
        failure_reason: str | None = None,
    ) -> None:
        payload = self._cfg.model_dump(mode="json")
        payload["status"] = status.value
        payload["failure_reason"] = failure_reason
        payload["initial_weight_g"] = self._initial_weight_g
        payload["written_at_utc"] = utc_now_iso()
        ExperimentDirectory.write_json(exp.root / "experiment.json", payload)


@dataclass(frozen=True, slots=True)
class CompletedFrame:
    index: int
    path: Path
    available_utc: str


@dataclass(frozen=True, slots=True)
class CompletedTrial:
    trial_id: str
    frames: tuple[CompletedFrame, ...]
    imaging_start_utc: str
    imaging_end_utc: str
    expected_images: int
    trigger_count: int
    step_json: Path
    device_logs: dict[str, Path]


class AdaptiveSession:
    """One condition at a time through the same executor used by fixed sweeps."""

    def __init__(
        self,
        orch: Orchestrator,
        resolver: TrialResolver,
        experiment: ExperimentDirectory,
        cmd_q: queue.Queue[SetSpeedCommand],
        camera: FakeCamera,
        fg: FunctionGenerator,
    ) -> None:
        self._orch = orch
        self._resolver = resolver
        self._exp = experiment
        self._cmd_q = cmd_q
        self._camera = camera
        self._fg = fg
        self._sequence = 0
        self._gate = threading.Lock()
        self.active = True

    def abort(self) -> None:
        self._orch.request_stop()

    @property
    def faulted(self) -> bool:
        return self._orch._error.is_set()

    def run_trial(
        self,
        trial_id: str,
        condition: ResolvedCondition,
        on_image: Callable[[CompletedFrame], None],
    ) -> CompletedTrial:
        if not self._gate.acquire(blocking=False):
            raise RuntimeError("another condition is active")
        try:
            return self._run_trial(trial_id, condition, on_image)
        finally:
            self._gate.release()

    def _run_trial(
        self,
        trial_id: str,
        condition: ResolvedCondition,
        on_image: Callable[[CompletedFrame], None],
    ) -> CompletedTrial:
        orch = self._orch
        if not self.active or orch._stop.is_set() or orch._error.is_set():
            raise RuntimeError("controller session is closed or faulted")
        if self._resolver.resolve(condition.requested) != condition:
            raise ValueError("trial no longer matches the calibrated executable condition")
        self._sequence += 1
        commands = condition.commands
        cfg = self._resolver.config
        combo = SweepCombination(
            combo_index=self._sequence,
            set_speed_rpm=commands.speed_rpm,
            frequency_hz=commands.frequency_hz,
            amplitude_vpp=commands.amplitude_vpp,
            hold_s=cfg.sweep.hold_s,
            changed="initial",
            target_displacement_um=condition.requested.displacement_pp_um,
            target_mass_flow_g_per_h=condition.requested.mass_flow_g_h,
        )
        folder = self._exp.create_combo_folder(combo)
        orch._activate_combo(combo)
        frames: list[CompletedFrame] = []

        def accept_frame(index: int, available_utc: str) -> None:
            path = self._camera.last_completed_image
            if path is None:
                raise RuntimeError("camera did not confirm a completed image")
            frame = CompletedFrame(index=index, path=path, available_utc=available_utc)
            frames.append(frame)
            on_image(frame)

        try:
            status, reason = orch._walk_sweep(
                exp=self._exp,
                combos=[combo],
                first_folder=folder,
                cmd_q=self._cmd_q,
                camera=self._camera,
                fg=self._fg,
                trial_id=trial_id,
                on_frame=accept_frame,
            )
            if status is not ExperimentStatus.COMPLETED:
                raise RuntimeError(reason or f"controller trial {status.value}")
        except BaseException:
            orch._error.set()
            orch.request_stop()
            raise
        finally:
            try:
                self._fg.enable_output(False)
            finally:
                if not (orch._stop.is_set() or orch._error.is_set()):
                    orch._set_adaptive_speed(self._cmd_q, 0)
        step = folder / "step.json"
        metadata = json.loads(step.read_bytes())
        expected = math.ceil(
            (combo.hold_s - cfg.timing.stabilization_rpm_change_s) / cfg.timing.image_interval_s
        )
        logs = {"pump": folder / "pump.csv", "scope": folder / "oscilloscope.csv"}
        if cfg.devices.scale.enabled:
            logs["scale"] = self._exp.scale_csv_path
        return CompletedTrial(
            trial_id,
            tuple(frames),
            metadata["imaging_start_utc"],
            metadata["imaging_end_utc"],
            expected,
            metadata["captures"],
            step,
            logs,
        )
