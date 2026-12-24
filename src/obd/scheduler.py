"""Priority OBD2/UDS polling scheduler with atomic fault + DTC snapshot interruption."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from config import FocusScanConfig, PollingProfile
from models import (
    DtcRecord,
    DtcTrigger,
    EventSource,
    EventType,
    SessionEvent,
    SessionMeta,
    TelemetrySample,
    new_id,
    now_timestamps,
)
from obd.dtc import read_all_dtcs
from obd.ecus import (
    DetectedEcuProfile,
    autodetect_transmission_ecu,
    group_signals_by_header,
)
from obd.elm327 import AdapterCapabilities, Elm327Client, ObdProtocolError
from obd.pids import SignalDecoder
from storage.writer import StorageWriter
from transport.base import TransportError


@dataclass(slots=True)
class SchedulerMetrics:
    cycles_completed: int = 0
    effective_hz: float = 0.0
    last_cycle_ms: float = 0.0
    avg_cycle_ms: float = 0.0
    signal_errors: int = 0
    fault_snapshots_taken: int = 0
    header_switches: int = 0


@dataclass(slots=True)
class _PriorityDtcRequest:
    trigger: str
    event: SessionEvent | None
    future: asyncio.Future[list[DtcRecord]]


@dataclass(slots=True)
class SessionStartResult:
    meta: SessionMeta
    capabilities: AdapterCapabilities
    detected_ecu: DetectedEcuProfile
    initial_dtcs: list[DtcRecord] = field(default_factory=list)


class PollingScheduler:
    """High-frequency priority polling engine for Ford Focus Mk2.5 4F27E diagnostics.

    - High priority (every cycle): RPM, VSS, TPS, Load, Commanded Gear (2211B3), RPM/VSS,
      plus optional extended DIDs enabled in the active polling profile.
    - Low priority (every 2-5 s): TFT (221674 or fallback 221E1C) and ECT (0105).
    - Atomic fault interrupt: pauses polling immediately, records manual fault event,
      scans Mode 03 + Mode 07 + UDS 19 02 FF on both PCM (7E0) and TCM (7E1),
      flushes to SQLite WAL, and resumes polling seamlessly.
    """

    def __init__(
        self,
        client: Elm327Client,
        config: FocusScanConfig,
        writer: StorageWriter | None = None,
        profile_key: str = "diag_3_4_max_hz",
        on_sample: Callable[[TelemetrySample, SchedulerMetrics], None] | None = None,
        on_event: Callable[[SessionEvent], None] | None = None,
        on_dtc_snapshot: Callable[[str, list[DtcRecord]], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.writer = writer
        self.decoder = SignalDecoder(config)

        self._profile: PollingProfile = config.get_profile(profile_key)
        self._on_sample = on_sample
        self._on_event = on_event
        self._on_dtc_snapshot = on_dtc_snapshot
        self._on_error = on_error

        self._session_meta: SessionMeta | None = None
        self._capabilities: AdapterCapabilities | None = None
        self._detected_ecu: DetectedEcuProfile | None = None
        self._high_plan: list[tuple[str, str]] = []
        self._low_plan: list[tuple[str, str]] = []

        self._last_low_poll_mono: float = 0.0
        self._cached_low_values: dict[str, float] = {}
        self._cycle_timestamps: deque[float] = deque(maxlen=25)
        self._metrics = SchedulerMetrics()

        self._running = False
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._priority_queue: asyncio.Queue[_PriorityDtcRequest] = asyncio.Queue()

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def session_meta(self) -> SessionMeta | None:
        return self._session_meta

    @property
    def detected_ecu(self) -> DetectedEcuProfile | None:
        return self._detected_ecu

    @property
    def capabilities(self) -> AdapterCapabilities | None:
        return self._capabilities

    @property
    def metrics(self) -> SchedulerMetrics:
        self._metrics.header_switches = self.client.header_switches
        return self._metrics

    @property
    def profile(self) -> PollingProfile:
        return self._profile

    def set_profile(self, profile_key: str) -> None:
        """Switch active polling profile and rebuild ECU-grouped polling plans."""
        self._profile = self.config.get_profile(profile_key)
        if self._detected_ecu is not None:
            self._rebuild_plans(self._detected_ecu)

    def _rebuild_plans(self, detected: DetectedEcuProfile) -> None:
        high_keys: list[str] = []
        for key in self._profile.high_priority:
            if key == "gear_cmd" and not detected.gear_cmd_supported:
                continue
            high_keys.append(key)

        low_keys: list[str] = []
        cal = self.config.tft_calibration
        for key in self._profile.low_priority:
            if key in (cal.primary_signal, cal.fallback_signal):
                if detected.tft_signal_key is not None:
                    low_keys.append(detected.tft_signal_key)
                continue
            low_keys.append(key)

        self._high_plan = group_signals_by_header(high_keys, detected, self.config)
        self._low_plan = group_signals_by_header(low_keys, detected, self.config)

    def _ecu_scan_targets(self) -> tuple[str, ...]:
        veh = self.config.vehicle
        targets = [veh.pcm_tx, veh.tcm_tx]
        if self._detected_ecu and self._detected_ecu.trans_tx not in targets:
            targets.append(self._detected_ecu.trans_tx)
        return tuple(targets)

    async def prepare_session(
        self,
        session_id: str | None = None,
        notes: str = "",
        warm_start: bool = False,
        probe_optional: bool = False,
    ) -> SessionStartResult:
        """Init ELM327 HS-CAN, autodetect PCM/TCM, open storage session, and read start DTCs."""
        caps = await self.client.initialize(
            protocol=self.config.vehicle.protocol,
            warm_start=warm_start,
        )
        detected = await autodetect_transmission_ecu(
            self.client,
            self.config,
            decoder=self.decoder,
            probe_optional=probe_optional,
        )

        self._capabilities = caps
        self._detected_ecu = detected
        self._rebuild_plans(detected)
        self._last_low_poll_mono = 0.0
        self._cached_low_values.clear()
        self._cycle_timestamps.clear()
        self._metrics = SchedulerMetrics()

        ts_mono, ts_utc = now_timestamps()
        meta = SessionMeta(
            session_id=session_id or new_id(),
            started_at_utc_ms=ts_utc,
            started_at_mono_ms=ts_mono,
            vehicle_profile=self.config.vehicle.name,
            adapter_info=caps.adapter_id,
            transport_type=str(self.client.transport.transport_type),
            ecu_trans_address=detected.trans_tx,
            polling_profile=self._profile.key,
            notes=notes,
        )
        self._session_meta = meta

        start_event = SessionEvent(
            session_id=meta.session_id,
            ts_mono_ms=ts_mono,
            ts_utc_ms=ts_utc,
            event_type=EventType.SESSION_START,
            label=f"Inicio de sesión ({detected.trans_module_name})",
            source=EventSource.SYSTEM,
        )

        if self.writer is not None:
            self.writer.start_session(meta)
            self.writer.enqueue_event(start_event)
        if self._on_event is not None:
            self._on_event(start_event)

        initial_dtcs = await read_all_dtcs(
            self.client,
            session_id=meta.session_id,
            trigger=DtcTrigger.SESSION_START,
            event_id=start_event.event_id,
            ecus=self._ecu_scan_targets(),
        )
        if initial_dtcs and self.writer is not None:
            self.writer.enqueue_dtcs(initial_dtcs)
        if self._on_dtc_snapshot is not None:
            self._on_dtc_snapshot(DtcTrigger.SESSION_START, initial_dtcs)

        return SessionStartResult(
            meta=meta,
            capabilities=caps,
            detected_ecu=detected,
            initial_dtcs=initial_dtcs,
        )

    async def start(
        self,
        session_id: str | None = None,
        notes: str = "",
        warm_start: bool = False,
        probe_optional: bool = False,
    ) -> SessionStartResult:
        """Prepare session and start the continuous background asyncio polling loop."""
        if self._running:
            raise RuntimeError("PollingScheduler ya está en ejecución")
        result = await self.prepare_session(
            session_id=session_id,
            notes=notes,
            warm_start=warm_start,
            probe_optional=probe_optional,
        )
        self._stop_event.clear()
        self._running = True
        self._loop_task = asyncio.create_task(self._polling_loop(), name="focusscan-obd-polling")
        return result

    async def stop(self, notes: str | None = None) -> list[DtcRecord]:
        """Stop polling loop, capture end-of-session DTCs, and close SQLite session cleanly."""
        self._running = False
        self._stop_event.set()
        if self._loop_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

        end_dtcs: list[DtcRecord] = []
        meta = self._session_meta
        if meta is not None:
            ts_mono, ts_utc = now_timestamps()
            end_event = SessionEvent(
                session_id=meta.session_id,
                ts_mono_ms=ts_mono,
                ts_utc_ms=ts_utc,
                event_type=EventType.SESSION_END,
                label="Fin de sesión",
                source=EventSource.SYSTEM,
            )
            if self.writer is not None:
                self.writer.enqueue_event(end_event)
            if self._on_event is not None:
                self._on_event(end_event)

            if self.client.transport.is_connected:
                end_dtcs = await read_all_dtcs(
                    self.client,
                    session_id=meta.session_id,
                    trigger=DtcTrigger.SESSION_END,
                    event_id=end_event.event_id,
                    ecus=self._ecu_scan_targets(),
                )
                if end_dtcs and self.writer is not None:
                    self.writer.enqueue_dtcs(end_dtcs)
                if self._on_dtc_snapshot is not None:
                    self._on_dtc_snapshot(DtcTrigger.SESSION_END, end_dtcs)

            if self.writer is not None:
                self.writer.end_session(meta.session_id, ended_at_utc_ms=ts_utc, notes=notes)
                self.writer.flush(timeout=5.0, checkpoint=True)

        return end_dtcs

    async def trigger_fault_snapshot(
        self,
        label: str = "Falla marcada por conductor",
        source: str = EventSource.TOUCH,
        notes: str = "",
    ) -> tuple[SessionEvent, list[DtcRecord]]:
        """Atomically mark a manual fault event and run immediate Mode 03/07/UDS DTC scan."""
        if self._session_meta is None:
            raise RuntimeError("No hay una sesión activa para marcar falla")

        ts_mono, ts_utc = now_timestamps()
        event = SessionEvent(
            session_id=self._session_meta.session_id,
            ts_mono_ms=ts_mono,
            ts_utc_ms=ts_utc,
            event_type=EventType.MANUAL_FAULT,
            label=label,
            source=source,
            notes=notes,
        )
        if self.writer is not None:
            self.writer.enqueue_event(event)
        if self._on_event is not None:
            self._on_event(event)

        if self._running and self._loop_task is not None:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[list[DtcRecord]] = loop.create_future()
            await self._priority_queue.put(
                _PriorityDtcRequest(trigger=DtcTrigger.MANUAL_FAULT, event=event, future=fut)
            )
            dtcs = await fut
            return event, dtcs

        # If called synchronously outside continuous loop (e.g. deterministic step test)
        dtcs = await self._execute_dtc_scan(trigger=DtcTrigger.MANUAL_FAULT, event=event)
        return event, dtcs

    async def scan_dtcs_now(
        self,
        trigger: str = DtcTrigger.MANUAL_SCAN,
    ) -> list[DtcRecord]:
        """Run an on-demand TCM/PCM DTC scan atomically without disrupting live polling."""
        if self._session_meta is None:
            raise RuntimeError("No hay una sesión activa en PollingScheduler")

        if self._running and self._loop_task is not None:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[list[DtcRecord]] = loop.create_future()
            await self._priority_queue.put(
                _PriorityDtcRequest(trigger=trigger, event=None, future=fut)
            )
            return await fut

        return await self._execute_dtc_scan(trigger=trigger, event=None)

    async def _execute_dtc_scan(
        self,
        trigger: str,
        event: SessionEvent | None,
    ) -> list[DtcRecord]:
        assert self._session_meta is not None
        records = await read_all_dtcs(
            self.client,
            session_id=self._session_meta.session_id,
            trigger=trigger,
            event_id=event.event_id if event is not None else None,
            ecus=self._ecu_scan_targets(),
        )
        self._metrics.fault_snapshots_taken += 1
        if records and self.writer is not None:
            self.writer.enqueue_dtcs(records)
            self.writer.flush(timeout=3.0)
        if self._on_dtc_snapshot is not None:
            self._on_dtc_snapshot(trigger, records)
        return records

    async def _drain_priority_requests(self) -> None:
        while not self._priority_queue.empty():
            req = self._priority_queue.get_nowait()
            try:
                records = await self._execute_dtc_scan(trigger=req.trigger, event=req.event)
                if not req.future.done():
                    req.future.set_result(records)
            except Exception as exc:
                if not req.future.done():
                    req.future.set_exception(exc)

    async def poll_once(self, force_low_priority: bool = False) -> TelemetrySample:
        """Execute a single priority polling cycle, honoring any queued fault DTC interrupts."""
        if self._session_meta is None or self._detected_ecu is None:
            raise RuntimeError("Debes llamar prepare_session() o start() antes de sondear")

        # Handle pending fault snapshot interrupt before starting new telemetry frame
        await self._drain_priority_requests()

        cycle_start = time.monotonic()
        values: dict[str, float] = {}
        extra: dict[str, float] = {}

        # High-frequency signals (every cycle)
        for sig_key, tx_hdr in self._high_plan:
            if not self._priority_queue.empty():
                await self._drain_priority_requests()
            try:
                values[sig_key] = await self.decoder.read_signal(
                    self.client, sig_key, tx_header=tx_hdr
                )
            except (ObdProtocolError, TransportError, ValueError):
                self._metrics.signal_errors += 1

        # Low-frequency signals (TFT, ECT) every low_priority_interval_s seconds
        now_mono = time.monotonic()
        low_due = (
            force_low_priority
            or self._last_low_poll_mono == 0.0
            or (now_mono - self._last_low_poll_mono) >= self._profile.low_priority_interval_s
        )
        if low_due and self._low_plan:
            for sig_key, tx_hdr in self._low_plan:
                if not self._priority_queue.empty():
                    await self._drain_priority_requests()
                try:
                    val = await self.decoder.read_signal(self.client, sig_key, tx_header=tx_hdr)
                    self._cached_low_values[sig_key] = val
                except (ObdProtocolError, TransportError, ValueError):
                    self._metrics.signal_errors += 1
            self._last_low_poll_mono = time.monotonic()

        # Merge cached low-frequency thermal signals
        tft_key = self._detected_ecu.tft_signal_key
        tft_c = self._cached_low_values.get(tft_key) if tft_key else None
        ect_c = self._cached_low_values.get("ect")

        rpm = values.get("rpm")
        vss = values.get("vss")
        ratio = self.decoder.compute_rpm_vss_ratio(rpm, vss)
        gear_val = values.get("gear_cmd")
        gear_cmd = self.decoder.decode_gear(gear_val) if gear_val is not None else None
        sol_val = values.get("solenoids")
        solenoids_mask = int(round(sol_val)) if sol_val is not None else None

        known_keys = {
            "rpm",
            "vss",
            "tps",
            "load",
            "gear_cmd",
            "tss",
            "oss",
            "epc",
            "solenoids",
        }
        for k, v in values.items():
            if k not in known_keys:
                extra[k] = v

        ts_mono, ts_utc = now_timestamps()
        sample = TelemetrySample(
            session_id=self._session_meta.session_id,
            ts_mono_ms=ts_mono,
            ts_utc_ms=ts_utc,
            rpm=rpm,
            vss_kmh=vss,
            tps_pct=values.get("tps"),
            load_pct=values.get("load"),
            gear_cmd=gear_cmd,
            rpm_vss_ratio=ratio,
            tft_c=tft_c,
            ect_c=ect_c,
            tss_rpm=values.get("tss"),
            oss_rpm=values.get("oss"),
            epc_kpa=values.get("epc"),
            solenoids_mask=solenoids_mask,
            extra_json=json.dumps(extra) if extra else None,
        )

        # Update real Hz & cycle latency metrics
        cycle_end = time.monotonic()
        cycle_ms = (cycle_end - cycle_start) * 1000.0
        self._cycle_timestamps.append(cycle_end)
        self._metrics.cycles_completed += 1
        self._metrics.last_cycle_ms = cycle_ms
        n = self._metrics.cycles_completed
        self._metrics.avg_cycle_ms += (cycle_ms - self._metrics.avg_cycle_ms) / n
        if len(self._cycle_timestamps) >= 2:
            span = self._cycle_timestamps[-1] - self._cycle_timestamps[0]
            if span > 0:
                self._metrics.effective_hz = (len(self._cycle_timestamps) - 1) / span
        self._metrics.header_switches = self.client.header_switches

        if self.writer is not None:
            self.writer.enqueue_sample(sample)
        if self._on_sample is not None:
            self._on_sample(sample, self._metrics)

        return sample

    async def _polling_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.poll_once()
                # Yield control briefly so UI / fault interrupt coroutines execute promptly
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._on_error is not None:
                    self._on_error(exc)
                await asyncio.sleep(0.05)
