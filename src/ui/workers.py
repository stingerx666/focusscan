"""Non-blocking Qt worker threads for Bluetooth/OBD2 polling, SQLite WAL, and Parquet export."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from config import FocusScanConfig
from models import (
    DtcRecord,
    DtcTrigger,
    EventSource,
    SessionEvent,
    TelemetrySample,
    TransportType,
)
from obd.dtc import read_transmission_dtcs
from obd.elm327 import Elm327Client
from obd.scheduler import PollingScheduler, SchedulerMetrics
from storage.parquet_export import ParquetExportResult, export_session_to_parquet
from storage.writer import StorageWriter
from transport.base import BaseTransport, TransportNotConnectedError
from transport.ble import BleTransport, discover_ble_adapters
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig
from transport.rfcomm import RfcommSerialTransport, RfcommSocketTransport


@dataclass(slots=True)
class TransportRequest:
    transport_type: TransportType
    address: str = ""
    channel: int = 1
    baudrate: int = 115200
    mock_scenario: str = "slip_3_loss_4"
    mock_trans_ecu: str = "7E1"
    mock_latency_ms: float = 12.0
    mock_manual_clock: bool = False


class AcquisitionWorker(QThread):
    """Dedicated worker owning the asyncio loop for Bluetooth, OBD2 polling, and SQLite WAL.

    Guarantees:
    - Zero Bluetooth, ELM327, or SQLite I/O runs on the Qt GUI thread.
    - Every sample is persisted at full adapter Hz through StorageWriter.
    - GUI plot updates are throttled (~25 FPS) to keep PySide6/pyqtgraph fluid.
    """

    connection_changed = Signal(bool, str, str)  # connected, status_text, device_info
    session_started = Signal(object, object, list)  # SessionMeta, DetectedEcuProfile, initial_dtcs
    session_stopped = Signal(str, list)  # session_id, end_dtcs
    samples_batch_ready = Signal(list, object)  # list[TelemetrySample], SchedulerMetrics
    event_recorded = Signal(object)  # SessionEvent
    dtc_snapshot_ready = Signal(str, list)  # trigger, list[DtcRecord]
    transmission_dtc_scan_completed = Signal(object)  # TransmissionDtcScanResult
    ble_devices_found = Signal(list)  # list[DiscoveredDevice]
    ble_scan_failed = Signal(str)
    error_occurred = Signal(str)

    def __init__(
        self,
        config: FocusScanConfig,
        ui_refresh_interval_s: float = 0.04,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._ui_refresh_interval_s = max(0.015, ui_refresh_interval_s)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_ready = threading.Event()
        self._transport: BaseTransport | None = None
        self._client: Elm327Client | None = None
        self._writer: StorageWriter | None = None
        self._scheduler: PollingScheduler | None = None
        self._last_session_id: str | None = None
        self._last_db_path: Path | None = None

        self._pending_samples: list[TelemetrySample] = []
        self._pending_metrics: SchedulerMetrics | None = None
        self._pending_lock = threading.Lock()
        self._ui_flush_task: asyncio.Task[None] | None = None

    @property
    def last_session_id(self) -> str | None:
        return self._last_session_id

    @property
    def last_db_path(self) -> Path | None:
        return self._last_db_path

    def start_worker(self) -> None:
        if not self.isRunning():
            self._loop_ready.clear()
            self.start()
            self._loop_ready.wait(timeout=5.0)

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ui_flush_task = loop.create_task(self._ui_batch_flusher())
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                with contextlib.suppress(Exception):
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()
            self._loop = None

    def _schedule(self, coro) -> None:
        if self._loop is None or self._loop.is_closed():
            self.start_worker()
        assert self._loop is not None
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def _ui_batch_flusher(self) -> None:
        while True:
            await asyncio.sleep(self._ui_refresh_interval_s)
            self._emit_pending_samples()

    def _emit_pending_samples(self) -> None:
        with self._pending_lock:
            if not self._pending_samples or self._pending_metrics is None:
                return
            batch = list(self._pending_samples)
            metrics = self._pending_metrics
            self._pending_samples.clear()
        self.samples_batch_ready.emit(batch, metrics)

    def _on_scheduler_sample(self, sample: TelemetrySample, metrics: SchedulerMetrics) -> None:
        with self._pending_lock:
            self._pending_samples.append(sample)
            self._pending_metrics = SchedulerMetrics(
                cycles_completed=metrics.cycles_completed,
                effective_hz=metrics.effective_hz,
                last_cycle_ms=metrics.last_cycle_ms,
                avg_cycle_ms=metrics.avg_cycle_ms,
                signal_errors=metrics.signal_errors,
                fault_snapshots_taken=metrics.fault_snapshots_taken,
                auto_fault_count=metrics.auto_fault_count,
                header_switches=metrics.header_switches,
            )

    def _on_scheduler_event(self, event: SessionEvent) -> None:
        self._emit_pending_samples()
        self.event_recorded.emit(event)

    def _on_scheduler_dtc(self, trigger: str, records: list[DtcRecord]) -> None:
        self.dtc_snapshot_ready.emit(trigger, records)

    def _on_scheduler_error(self, exc: Exception) -> None:
        self.error_occurred.emit(f"Error de sondeo OBD2: {exc}")
        if isinstance(exc, TransportNotConnectedError) and self._loop is not None:
            self._loop.create_task(self._handle_link_lost_coro())

    async def _handle_link_lost_coro(self) -> None:
        await self._stop_recording_coro()
        if self._transport is not None:
            with contextlib.suppress(Exception):
                await self._transport.disconnect()
            self._transport = None
        self._client = None
        self.connection_changed.emit(False, "Enlace perdido", "")

    def _build_transport(self, req: TransportRequest) -> BaseTransport:
        if req.transport_type == TransportType.MOCK:
            return MockElm327Transport(
                MockScenarioConfig(
                    scenario=req.mock_scenario,
                    trans_ecu=req.mock_trans_ecu,
                    latency_ms=req.mock_latency_ms,
                    manual_clock=req.mock_manual_clock,
                )
            )
        if req.transport_type == TransportType.BLE:
            if not req.address.strip():
                raise ValueError("Selecciona o ingresa la dirección BLE del adaptador")
            return BleTransport(address=req.address.strip())
        if req.transport_type == TransportType.RFCOMM_SOCKET:
            if not req.address.strip():
                raise ValueError("Ingresa la dirección MAC Bluetooth (ej. 00:1D:A5:68:98:8A)")
            return RfcommSocketTransport(mac_address=req.address.strip(), channel=req.channel)
        if req.transport_type == TransportType.RFCOMM_SERIAL:
            if not req.address.strip():
                raise ValueError("Ingresa el dispositivo Linux RFCOMM (ej. /dev/rfcomm0)")
            return RfcommSerialTransport(device_path=req.address.strip(), baudrate=req.baudrate)
        raise ValueError(f"Transporte no soportado: {req.transport_type}")

    def connect_transport(self, req: TransportRequest) -> None:
        self._schedule(self._connect_transport_coro(req))

    async def _connect_transport_coro(self, req: TransportRequest) -> None:
        try:
            await self._stop_recording_coro()
            await self._disconnect_transport_coro(emit_signal=False)

            transport = self._build_transport(req)
            await transport.connect()
            self._transport = transport
            self._client = Elm327Client(transport)
            self.connection_changed.emit(True, "Conectado", transport.device_info)
        except Exception as exc:
            self._transport = None
            self._client = None
            self.connection_changed.emit(False, "Error de conexión", "")
            self.error_occurred.emit(str(exc))

    def disconnect_transport(self) -> None:
        self._schedule(self._disconnect_transport_coro(emit_signal=True))

    async def _disconnect_transport_coro(self, emit_signal: bool = True) -> None:
        await self._stop_recording_coro()
        if self._transport is not None:
            with contextlib.suppress(Exception):
                await self._transport.disconnect()
            self._transport = None
        self._client = None
        if emit_signal:
            self.connection_changed.emit(False, "Desconectado", "")

    def start_recording(
        self,
        profile_key: str,
        db_path: Path,
        notes: str = "",
    ) -> None:
        self._schedule(self._start_recording_coro(profile_key, db_path, notes))

    async def _start_recording_coro(
        self,
        profile_key: str,
        db_path: Path,
        notes: str = "",
    ) -> None:
        try:
            if self._client is None or self._transport is None or not self._transport.is_connected:
                raise RuntimeError("Conecta un adaptador (o el simulador Mock) antes de grabar")
            if self._scheduler is not None and self._scheduler.is_running:
                return

            writer = StorageWriter(db_path=db_path, batch_size=30, flush_interval_s=0.25)
            writer.start()
            self._writer = writer
            self._last_db_path = db_path

            scheduler = PollingScheduler(
                client=self._client,
                config=self.config,
                writer=writer,
                profile_key=profile_key,
                on_sample=self._on_scheduler_sample,
                on_event=self._on_scheduler_event,
                on_dtc_snapshot=self._on_scheduler_dtc,
                on_error=self._on_scheduler_error,
            )
            self._scheduler = scheduler
            start_res = await scheduler.start(notes=notes)
            self._last_session_id = start_res.meta.session_id
            self.session_started.emit(
                start_res.meta,
                start_res.detected_ecu,
                start_res.initial_dtcs,
            )
        except Exception as exc:
            await self._cleanup_writer()
            self._scheduler = None
            self.error_occurred.emit(f"No se pudo iniciar la grabación: {exc}")

    def stop_recording(self) -> None:
        self._schedule(self._stop_recording_coro())

    async def _cleanup_writer(self) -> None:
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.stop(timeout=5.0)
            self._writer = None

    async def _stop_recording_coro(self) -> None:
        if self._scheduler is None:
            await self._cleanup_writer()
            return
        scheduler = self._scheduler
        self._scheduler = None
        end_dtcs: list[DtcRecord] = []
        session_id = scheduler.session_meta.session_id if scheduler.session_meta else ""
        try:
            end_dtcs = await scheduler.stop()
            self._emit_pending_samples()
        except Exception as exc:
            self.error_occurred.emit(f"Error al detener grabación: {exc}")
        finally:
            await self._cleanup_writer()
        if session_id:
            self.session_stopped.emit(session_id, end_dtcs)

    def trigger_fault_snapshot(
        self,
        label: str = "Falla marcada por conductor",
        source: str = EventSource.TOUCH,
    ) -> None:
        self._schedule(self._trigger_fault_coro(label, source))

    async def _trigger_fault_coro(self, label: str, source: str) -> None:
        if self._scheduler is None or not self._scheduler.is_running:
            self.error_occurred.emit("Inicia una grabación activa para marcar falla y leer DTCs")
            return
        try:
            await self._scheduler.trigger_fault_snapshot(label=label, source=source)
        except Exception as exc:
            self.error_occurred.emit(f"Error capturando snapshot DTC: {exc}")

    def read_transmission_dtcs(self) -> None:
        """Scan TCM (7E1) & PCM (7E0) DTCs on demand (works both while idle and while recording)."""
        self._schedule(self._read_transmission_dtcs_coro())

    async def _read_transmission_dtcs_coro(self) -> None:
        if self._client is None or self._transport is None or not self._transport.is_connected:
            self.error_occurred.emit("Conecta un adaptador (o el simulador Mock) para leer DTCs")
            return
        try:
            veh = self.config.vehicle
            ecus = (veh.tcm_tx, veh.pcm_tx)
            if self._scheduler is not None and self._scheduler.is_running:
                scan_res = await self._scheduler.scan_transmission_dtcs_now(
                    trigger=DtcTrigger.MANUAL_SCAN
                )
                self.transmission_dtc_scan_completed.emit(scan_res)
                return

            # Standalone parked scan (not recording): ensure ELM327 HS-CAN is initialized once
            if self._client.capabilities is None:
                await self._client.initialize(protocol=veh.protocol)

            scan_res = await read_transmission_dtcs(
                client=self._client,
                session_id=self._last_session_id or "manual_scan",
                trigger=DtcTrigger.MANUAL_SCAN,
                ecus=ecus,
            )
            self.dtc_snapshot_ready.emit(DtcTrigger.MANUAL_SCAN, scan_res.all_records)
            self.transmission_dtc_scan_completed.emit(scan_res)
        except TransportNotConnectedError as exc:
            self.error_occurred.emit(f"Conexión perdida leyendo DTCs: {exc}")
            await self._handle_link_lost_coro()
        except Exception as exc:
            self.error_occurred.emit(f"Error leyendo DTCs de transmisión: {exc}")

    def change_polling_profile(self, profile_key: str) -> None:
        self._schedule(self._change_profile_coro(profile_key))

    async def _change_profile_coro(self, profile_key: str) -> None:
        if self._scheduler is not None:
            try:
                self._scheduler.set_profile(profile_key)
            except Exception as exc:
                self.error_occurred.emit(str(exc))

    def scan_ble_adapters(self, timeout: float = 4.0) -> None:
        self._schedule(self._scan_ble_coro(timeout))

    async def _scan_ble_coro(self, timeout: float) -> None:
        try:
            devices = await discover_ble_adapters(timeout=timeout)
            self.ble_devices_found.emit(devices)
        except Exception as exc:
            msg = f"Error escaneando BLE (BlueZ): {exc}"
            self.ble_scan_failed.emit(msg)
            self.error_occurred.emit(msg)

    def mock_jump_to_fault(self, phase: str = "loss_4") -> None:
        """Interactive helper for Mock mode: jump timeline directly to 3rd slip / 4th loss."""
        self._schedule(self._mock_jump_coro(phase))

    async def _mock_jump_coro(self, phase: str) -> None:
        if isinstance(self._transport, MockElm327Transport):
            if phase == "slip_3":
                self._transport.set_time(24.0)
                self._transport.force_fault_phase("slip_3")
            elif phase == "loss_4":
                self._transport.set_time(34.0)
                self._transport.force_fault_phase("loss_4")
            elif phase == "ignition_cycle":
                self._transport.simulate_ignition_cycle()

    def flush_storage_sync(self, timeout: float = 2.0) -> None:
        """Flush buffered SQLite WAL writes (safe to call from background export thread)."""
        writer = self._writer
        if writer is not None and writer.is_running:
            with contextlib.suppress(Exception):
                writer.flush(timeout=timeout)

    def shutdown(self, timeout_ms: int = 4000) -> None:
        """Stop polling, close SQLite WAL, disconnect Bluetooth, and terminate worker QThread."""
        if self._loop is not None and not self._loop.is_closed():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown_coro(), self._loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=timeout_ms / 1000.0)
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self.isRunning():
            self.wait(timeout_ms)

    async def _shutdown_coro(self) -> None:
        if self._ui_flush_task is not None:
            self._ui_flush_task.cancel()
        await self._disconnect_transport_coro(emit_signal=False)


class ParquetExportWorker(QObject):
    """Non-blocking Parquet export worker backed by a standard daemon Python thread.

    Using QObject + threading.Thread avoids Qt QThread premature-destruction aborts and
    runs pyarrow C++ I/O cleanly off the Qt GUI thread.
    """

    export_finished = Signal(object)  # ParquetExportResult
    export_failed = Signal(str)

    def __init__(
        self,
        db_path: Path,
        session_id: str,
        output_dir: Path,
        flush_callback=None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db_path = db_path
        self.session_id = session_id
        self.output_dir = output_dir
        self._flush_callback = flush_callback
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout_ms: int = 3000) -> bool:
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_ms / 1000.0)
        return not self.is_running()

    def start(self) -> None:
        if self.is_running():
            return
        self._thread = threading.Thread(
            target=self._run,
            name="focusscan-parquet-export",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            if self._flush_callback is not None:
                self._flush_callback()
            result: ParquetExportResult = export_session_to_parquet(
                db_path=self.db_path,
                session_id=self.session_id,
                output_dir=self.output_dir,
            )
            self.export_finished.emit(result)
        except Exception as exc:
            self.export_failed.emit(f"Error exportando Parquet: {exc}")
