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
from obd.dtc import TransmissionDtcScanResult, read_transmission_dtcs
from obd.ecus import (
    DetectedEcuProfile,
    autodetect_transmission_ecu,
    group_signals_by_header,
    read_tcm_hidden_metadata,
)
from obd.elm327 import AdapterCapabilities, Elm327Client, ObdProtocolError
from obd.live_detector import LiveFaultDetector
from obd.pids import SignalDecoder
from storage.writer import StorageWriter
from transport.base import TransportError, TransportNotConnectedError


@dataclass(slots=True)
class SchedulerMetrics:
    cycles_completed: int = 0
    effective_hz: float = 0.0
    last_cycle_ms: float = 0.0
    avg_cycle_ms: float = 0.0
    signal_errors: int = 0
    fault_snapshots_taken: int = 0
    auto_fault_count: int = 0
    header_switches: int = 0


@dataclass(slots=True)
class _PriorityDtcRequest:
    trigger: str
    event: SessionEvent | None
    future: asyncio.Future[TransmissionDtcScanResult]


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
      scans Mode 03 + Mode 07 + Mode 0A + UDS 19 02 + KWP 18 00 on PCM (7E0) and TCM (7E1),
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
        self._cached_low_values: dict[str, tuple[float, float]] = {}
        self._cycle_timestamps: deque[float] = deque(maxlen=25)
        self._metrics = SchedulerMetrics()
        self._consecutive_transport_error_cycles: int = 0
        self._signal_fail_counts: dict[str, int] = {}
        self._signal_ok_counts: dict[str, int] = {}
        self._backoff_threshold: int = 5
        self._backoff_stride: int = 20

        # Hands-free automatic fault detection & lightweight 0101 MIL/DTC watch
        self._live_detector = LiveFaultDetector(config.vehicle)
        self._last_dtc_watch_mono: float = 0.0
        self._dtc_watch_interval_s: float = 15.0
        self._last_mil_dtc_state: tuple[bool, int] | None = None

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
        targets = [veh.tcm_tx, veh.pcm_tx]
        if self._detected_ecu and self._detected_ecu.trans_tx not in targets:
            targets.append(self._detected_ecu.trans_tx)
        return tuple(targets)

    def _should_skip_signal(self, sig_key: str, cycle_idx: int) -> bool:
        """Back off persistently unsupported signals so they do not throttle overall Hz."""
        fails = self._signal_fail_counts.get(sig_key, 0)
        if fails < self._backoff_threshold:
            return False
        # Retry periodically in case the module wakes up later
        return (cycle_idx % self._backoff_stride) != 0

    def _get_fresh_low_value(self, key: str | None, now_mono: float) -> float | None:
        """Return cached low-priority reading only if not stale (>4 intervals / 15 s)."""
        if not key:
            return None
        entry = self._cached_low_values.get(key)
        if entry is None:
            return None
        val, updated_at = entry
        max_age_s = max(15.0, self._profile.low_priority_interval_s * 4.0)
        if (now_mono - updated_at) > max_age_s:
            return None
        return val

    def _fail_pending_priority_requests(self, reason: str) -> None:
        while not self._priority_queue.empty():
            req = self._priority_queue.get_nowait()
            if not req.future.done():
                req.future.set_exception(RuntimeError(reason))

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
        self._consecutive_transport_error_cycles = 0
        self._signal_fail_counts.clear()
        self._signal_ok_counts.clear()
        self._live_detector.reset()
        self._last_dtc_watch_mono = time.monotonic()
        self._last_mil_dtc_state = None

        tcm_meta = await read_tcm_hidden_metadata(
            self.client,
            trans_tx=detected.trans_tx,
            trans_rx=detected.trans_rx,
        )

        adapter_parts = [caps.adapter_id]
        if caps.battery_voltage is not None:
            adapter_parts.append(f"{caps.battery_voltage:.1f}V")
        if detected.pcm_tx != self.config.vehicle.pcm_tx:
            adapter_parts.append(f"PCM:{detected.pcm_tx}")
        if "cal_id" in tcm_meta:
            adapter_parts.append(str(tcm_meta["cal_id"]))
        adapter_summary = " · ".join(adapter_parts)

        session_notes = notes
        if not session_notes and tcm_meta:
            session_notes = json.dumps(tcm_meta, ensure_ascii=False)

        ts_mono, ts_utc = now_timestamps()
        meta = SessionMeta(
            session_id=session_id or new_id(),
            started_at_utc_ms=ts_utc,
            started_at_mono_ms=ts_mono,
            vehicle_profile=self.config.vehicle.name,
            adapter_info=adapter_summary,
            transport_type=str(self.client.transport.transport_type),
            ecu_trans_address=detected.trans_tx,
            polling_profile=self._profile.key,
            notes=session_notes,
        )

        scan_res = await read_transmission_dtcs(
            self.client,
            session_id=meta.session_id,
            trigger=DtcTrigger.SESSION_START,
            ecus=self._ecu_scan_targets(),
        )
        start_notes_dict: dict[str, object] = {}
        if tcm_meta:
            start_notes_dict["tcm_meta"] = tcm_meta
        if scan_res.protocols_responded:
            start_notes_dict["dtc_protocols_ok"] = scan_res.protocols_responded

        start_event = SessionEvent(
            session_id=meta.session_id,
            ts_mono_ms=ts_mono,
            ts_utc_ms=ts_utc,
            event_type=EventType.SESSION_START,
            label=f"Inicio de sesión ({detected.trans_module_name})",
            source=EventSource.SYSTEM,
            notes=json.dumps(start_notes_dict, ensure_ascii=False) if start_notes_dict else "",
        )
        for rec in scan_res.all_records:
            rec.event_id = start_event.event_id

        if self.writer is not None:
            self.writer.start_session(meta)
            self.writer.enqueue_event(start_event)
        self._session_meta = meta
        if self._on_event is not None:
            self._on_event(start_event)

        if not detected.pcm_obd_ok and self._on_error is not None:
            self._on_error(
                RuntimeError(
                    "Advertencia: el PCM no respondió en 7E0 ni 7DF "
                    "(RPM/VSS/TPS podrían quedar vacíos). "
                    "Verifica llave en contacto o motor encendido."
                )
            )

        initial_dtcs = scan_res.all_records
        if self.writer is not None:
            if initial_dtcs:
                self.writer.enqueue_dtcs(initial_dtcs)
            self.writer.flush(timeout=3.0)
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

        # Never leave callers awaiting a priority DTC future after loop exit
        self._fail_pending_priority_requests("Sesión detenida antes de completar el snapshot DTC")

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
                try:
                    scan_res = await read_transmission_dtcs(
                        self.client,
                        session_id=meta.session_id,
                        trigger=DtcTrigger.SESSION_END,
                        event_id=end_event.event_id,
                        ecus=self._ecu_scan_targets(),
                    )
                    end_dtcs = scan_res.all_records
                    if end_dtcs and self.writer is not None:
                        self.writer.enqueue_dtcs(end_dtcs)
                    if self._on_dtc_snapshot is not None:
                        self._on_dtc_snapshot(DtcTrigger.SESSION_END, end_dtcs)
                except TransportError as exc:
                    if self._on_error is not None:
                        self._on_error(exc)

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
        """Atomically mark a manual fault event and run immediate Mode 03/07/0A/UDS/KWP scan."""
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

        if self._running and self._loop_task is not None and not self._loop_task.done():
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[TransmissionDtcScanResult] = loop.create_future()
            await self._priority_queue.put(
                _PriorityDtcRequest(trigger=DtcTrigger.MANUAL_FAULT, event=event, future=fut)
            )
            scan_res = await fut
            return event, scan_res.all_records

        # If called synchronously outside continuous loop (e.g. deterministic step test)
        scan_res = await self._execute_dtc_scan(trigger=DtcTrigger.MANUAL_FAULT, event=event)
        return event, scan_res.all_records

    async def scan_transmission_dtcs_now(
        self,
        trigger: str = DtcTrigger.MANUAL_SCAN,
    ) -> TransmissionDtcScanResult:
        """Run an on-demand TCM/PCM DTC scan atomically and return full scan metadata."""
        if self._session_meta is None:
            raise RuntimeError("No hay una sesión activa en PollingScheduler")

        if self._running and self._loop_task is not None and not self._loop_task.done():
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[TransmissionDtcScanResult] = loop.create_future()
            await self._priority_queue.put(
                _PriorityDtcRequest(trigger=trigger, event=None, future=fut)
            )
            return await fut

        return await self._execute_dtc_scan(trigger=trigger, event=None)

    async def scan_dtcs_now(
        self,
        trigger: str = DtcTrigger.MANUAL_SCAN,
    ) -> list[DtcRecord]:
        """Run an on-demand TCM/PCM DTC scan atomically without disrupting live polling."""
        scan_res = await self.scan_transmission_dtcs_now(trigger=trigger)
        return scan_res.all_records

    async def _execute_dtc_scan(
        self,
        trigger: str,
        event: SessionEvent | None,
    ) -> TransmissionDtcScanResult:
        assert self._session_meta is not None
        try:
            scan_res = await read_transmission_dtcs(
                self.client,
                session_id=self._session_meta.session_id,
                trigger=trigger,
                event_id=event.event_id if event is not None else None,
                ecus=self._ecu_scan_targets(),
            )
        finally:
            # Always flush manual fault marker immediately even if DTC scan fails or finds 0 DTCs
            if event is not None and self.writer is not None and self.writer.is_running:
                with contextlib.suppress(Exception):
                    self.writer.flush(timeout=3.0)

        records = scan_res.all_records
        self._metrics.fault_snapshots_taken += 1
        if self.writer is not None and self.writer.is_running:
            if records:
                self.writer.enqueue_dtcs(records)
            if records or event is not None:
                self.writer.flush(timeout=3.0)
        if self._on_dtc_snapshot is not None:
            self._on_dtc_snapshot(trigger, records)
        return scan_res

    async def _drain_priority_requests(self) -> None:
        while not self._priority_queue.empty():
            req = self._priority_queue.get_nowait()
            try:
                scan_res = await self._execute_dtc_scan(trigger=req.trigger, event=req.event)
                if not req.future.done():
                    req.future.set_result(scan_res)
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
        high_plan = list(self._high_plan)
        low_plan = list(self._low_plan)
        cycle_transport_errors = 0
        last_transport_exc: TransportError | None = None

        # High-frequency signals (every cycle, with smart backoff for unsupported signals)
        cycle_idx = self._metrics.cycles_completed
        for sig_key, tx_hdr in high_plan:
            if not self._priority_queue.empty():
                await self._drain_priority_requests()
            if self._should_skip_signal(sig_key, cycle_idx):
                continue
            try:
                values[sig_key] = await self.decoder.read_signal(
                    self.client, sig_key, tx_header=tx_hdr
                )
                self._signal_fail_counts[sig_key] = 0
                self._signal_ok_counts[sig_key] = self._signal_ok_counts.get(sig_key, 0) + 1
            except TransportNotConnectedError:
                raise
            except TransportError as exc:
                self._metrics.signal_errors += 1
                self._signal_fail_counts[sig_key] = self._signal_fail_counts.get(sig_key, 0) + 1
                cycle_transport_errors += 1
                last_transport_exc = exc
            except (ObdProtocolError, ValueError):
                self._metrics.signal_errors += 1
                self._signal_fail_counts[sig_key] = self._signal_fail_counts.get(sig_key, 0) + 1

        # Alert if every single high-priority read failed at the transport layer consecutively
        if high_plan and not values and cycle_transport_errors == len(high_plan):
            self._consecutive_transport_error_cycles += 1
            if (
                self._consecutive_transport_error_cycles % 5 == 0
                and last_transport_exc is not None
                and self._on_error is not None
            ):
                self._on_error(last_transport_exc)
        else:
            self._consecutive_transport_error_cycles = 0

        # Low-frequency signals (TFT, ECT) every low_priority_interval_s seconds
        now_mono = time.monotonic()
        low_due = (
            force_low_priority
            or self._last_low_poll_mono == 0.0
            or (now_mono - self._last_low_poll_mono) >= self._profile.low_priority_interval_s
        )
        if low_due and low_plan:
            for sig_key, tx_hdr in low_plan:
                if not self._priority_queue.empty():
                    await self._drain_priority_requests()
                try:
                    val = await self.decoder.read_signal(self.client, sig_key, tx_header=tx_hdr)
                    self._cached_low_values[sig_key] = (val, time.monotonic())
                except TransportNotConnectedError:
                    raise
                except (ObdProtocolError, TransportError, ValueError):
                    self._metrics.signal_errors += 1
            self._last_low_poll_mono = time.monotonic()

        # Merge fresh cached low-frequency thermal signals (expire if sensor stops responding)
        sample_now = time.monotonic()
        tft_key = self._detected_ecu.tft_signal_key
        tft_c = self._get_fresh_low_value(tft_key, sample_now)
        ect_c = self._get_fresh_low_value("ect", sample_now)

        rpm = values.get("rpm")
        vss = values.get("vss")
        ratio = self.decoder.compute_rpm_vss_ratio(rpm, vss)
        gear_val = values.get("gear_cmd")
        gear_cmd: int | None = None
        if gear_val is not None:
            try:
                gear_cmd = self.decoder.decode_gear(gear_val)
            except ValueError:
                self._metrics.signal_errors += 1
        sol_val = values.get("solenoids")
        solenoids_mask = int(round(sol_val)) if sol_val is not None else None

        tss_rpm = values.get("tss")
        if tss_rpm is None:
            tss_rpm = values.get("tss_5m5p")
        oss_rpm = values.get("oss")
        if tss_rpm is not None and oss_rpm is not None and oss_rpm >= 100.0:
            extra["tss_oss_ratio"] = round(tss_rpm / oss_rpm, 4)

        known_keys = {
            "rpm",
            "vss",
            "tps",
            "load",
            "gear_cmd",
            "tss",
            "tss_5m5p",
            "oss",
            "epc",
            "solenoids",
            "ect",
            self.config.tft_calibration.primary_signal,
            self.config.tft_calibration.fallback_signal,
        }
        for k, v in values.items():
            if k not in known_keys:
                extra[k] = round(v, 5)
        for k, _hdr in low_plan:
            if k not in known_keys:
                fresh_val = self._get_fresh_low_value(k, sample_now)
                if fresh_val is not None:
                    extra[k] = round(fresh_val, 5)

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
            tss_rpm=tss_rpm,
            oss_rpm=oss_rpm,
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

        # Hands-free automatic fault detection + immediate DTC snapshot (no driver input needed)
        auto_trigger = self._live_detector.evaluate(sample)
        if auto_trigger is not None:
            await self._handle_auto_fault(
                label=auto_trigger.label,
                notes=auto_trigger.notes,
                ts_mono_ms=sample.ts_mono_ms,
                ts_utc_ms=sample.ts_utc_ms,
                scan_dtcs=auto_trigger.should_scan_dtcs,
            )

        # Lightweight periodic 0101 MIL/DTC-count watch (1 single CAN frame every ~15 s)
        watch_now = time.monotonic()
        if (watch_now - self._last_dtc_watch_mono) >= self._dtc_watch_interval_s:
            self._last_dtc_watch_mono = watch_now
            await self._poll_mil_dtc_watch()

        return sample

    async def _handle_auto_fault(
        self,
        label: str,
        notes: str,
        ts_mono_ms: int,
        ts_utc_ms: int,
        scan_dtcs: bool = True,
    ) -> None:
        assert self._session_meta is not None
        event = SessionEvent(
            session_id=self._session_meta.session_id,
            ts_mono_ms=ts_mono_ms,
            ts_utc_ms=ts_utc_ms,
            event_type=EventType.AUTO_ANOMALY,
            label=label,
            source=EventSource.AUTO_DETECTOR,
            notes=notes,
        )
        self._metrics.auto_fault_count += 1
        if self.writer is not None and self.writer.is_running:
            self.writer.enqueue_event(event)
            self.writer.flush(timeout=3.0)
        if self._on_event is not None:
            self._on_event(event)
        if scan_dtcs:
            with contextlib.suppress(ObdProtocolError, TransportError):
                await self._execute_dtc_scan(trigger=DtcTrigger.AUTO_ANOMALY, event=event)

    async def _poll_mil_dtc_watch(self) -> None:
        """Check Mode 0101 MIL/DTC-count byte; trigger full DTC scan if a new code appears."""
        if self._detected_ecu is None or not self._detected_ecu.pcm_obd_ok:
            return
        try:
            payload = await self.client.request_bytes(
                "0101",
                tx_header=self._detected_ecu.pcm_tx,
                timeout=0.6,
                expected_frames=1,
            )
            if not payload.startswith(b"\x41\x01") or len(payload) < 3:
                return
            status_byte = payload[2]
            mil_on = bool(status_byte & 0x80)
            dtc_count = status_byte & 0x7F
            state = (mil_on, dtc_count)
            prev = self._last_mil_dtc_state
            self._last_mil_dtc_state = state
            if prev is not None and (dtc_count > prev[1] or (mil_on and not prev[0])):
                ts_mono, ts_utc = now_timestamps()
                await self._handle_auto_fault(
                    label=f"Auto: Nuevo DTC/MIL detectado ({dtc_count} código(s))",
                    notes=f"0101 MIL={'ON' if mil_on else 'OFF'}, count={dtc_count}",
                    ts_mono_ms=ts_mono,
                    ts_utc_ms=ts_utc,
                    scan_dtcs=True,
                )
        except TransportNotConnectedError:
            raise
        except (ObdProtocolError, TransportError, ValueError):
            return

    async def _polling_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    await self.poll_once()
                    # Yield control briefly so UI / fault interrupt coroutines execute promptly
                    await asyncio.sleep(0)
                except asyncio.CancelledError:
                    break
                except TransportNotConnectedError as exc:
                    self._running = False
                    self._stop_event.set()
                    if self._on_error is not None:
                        self._on_error(exc)
                    break
                except Exception as exc:
                    if self._on_error is not None:
                        self._on_error(exc)
                    await asyncio.sleep(0.05)
        finally:
            self._fail_pending_priority_requests("El bucle de sondeo OBD2 finalizó")
