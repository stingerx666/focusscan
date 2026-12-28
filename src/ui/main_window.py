"""Main FocusScan window combining live telemetry, fault shortcuts, gamepad, and Parquet export."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import FocusScanConfig, ensure_user_dirs
from models import DtcRecord, EventSource, EventType, SessionEvent, SessionMeta, TelemetrySample
from obd.dtc import TransmissionDtcScanResult
from obd.ecus import DetectedEcuProfile
from obd.scheduler import SchedulerMetrics
from storage.parquet_export import ParquetExportResult
from ui.analysis_view import AnalysisView
from ui.controls import ControlsBar
from ui.gamepad import GamepadListener
from ui.telemetry_view import TelemetryView
from ui.theme import DARK_STYLESHEET, configure_pyqtgraph_theme
from ui.workers import AcquisitionWorker, ParquetExportWorker, TransportRequest


class MainWindow(QMainWindow):
    """Responsive dark-mode desktop window for Ubuntu and Steam Deck (1280x800)."""

    parquet_exported = Signal(object)  # ParquetExportResult

    def __init__(
        self,
        config: FocusScanConfig,
        default_mock: bool = False,
        default_scenario: str = "slip_3_loss_4",
        steamdeck_mode: bool = False,
        db_path: Path | None = None,
        exports_dir: Path | None = None,
        enable_gamepad: bool = True,
        mock_latency_ms: float = 12.0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        configure_pyqtgraph_theme()
        self.setStyleSheet(DARK_STYLESHEET)

        self.config = config
        self.steamdeck_mode = steamdeck_mode
        _, default_sessions_dir, default_exports_dir = ensure_user_dirs()
        self.db_path = db_path or (default_sessions_dir / "focusscan.sqlite")
        self.exports_dir = exports_dir or default_exports_dir

        self._active_ecu_label = "ECU: --"
        self._active_tft_did: str | None = None
        self._is_recording = False
        self._auto_fault_count = 0
        self._export_worker: ParquetExportWorker | None = None

        self.setWindowTitle("FocusScan — Diagnóstico y Telemetría 4F27E (Focus Mk2.5)")
        if steamdeck_mode:
            self.resize(1280, 800)
        else:
            self.resize(1360, 820)
        self.setMinimumSize(1024, 680)

        # Central tabs
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        # Tab 1: Live Telemetry
        live_page = QWidget()
        live_layout = QVBoxLayout(live_page)
        live_layout.setContentsMargins(8, 8, 8, 6)
        live_layout.setSpacing(8)

        self.controls = ControlsBar(
            config=config,
            default_mock=default_mock,
            default_scenario=default_scenario,
            mock_latency_ms=mock_latency_ms,
        )
        self.telemetry_view = TelemetryView(config=config)

        live_layout.addWidget(self.controls)
        live_layout.addWidget(self.telemetry_view, stretch=1)
        self.tabs.addTab(live_page, "Telemetría en Vivo")

        # Tab 2: Post-drive Analysis (SQLite WAL & Parquet)
        self.analysis_view = AnalysisView(
            config=config,
            db_path=self.db_path,
            exports_dir=self.exports_dir,
        )
        self.tabs.addTab(self.analysis_view, "Análisis Post-Recorrido")

        # Status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.analysis_view.status_message.connect(self.status_bar.showMessage)
        self.status_bar.showMessage(f"Listo · {config.vehicle.name} · SQLite WAL: {self.db_path}")

        # Spacebar global shortcut for hands-free MARCAR FALLA + SNAPSHOT DTC
        self.space_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
        self.space_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self.space_shortcut.activated.connect(self._on_space_shortcut)

        # Non-blocking acquisition worker
        self.worker = AcquisitionWorker(config=config, parent=self)
        self._wire_signals()
        self.worker.start_worker()

        # Optional Linux user-space gamepad listener (/dev/input/js*)
        self.gamepad: GamepadListener | None = None
        if enable_gamepad:
            self.gamepad = GamepadListener(parent=self)
            self.gamepad.fault_button_pressed.connect(self._on_gamepad_fault)
            self.gamepad.device_status_changed.connect(self.status_bar.showMessage)
            self.gamepad.start()

    def _wire_signals(self) -> None:
        self.controls.connect_requested.connect(self._on_connect_requested)
        self.controls.disconnect_requested.connect(self.worker.disconnect_transport)
        self.controls.start_recording_requested.connect(self._on_start_recording)
        self.controls.stop_recording_requested.connect(self.worker.stop_recording)
        self.controls.fault_snapshot_requested.connect(
            lambda: self.trigger_fault_snapshot(source=EventSource.TOUCH)
        )
        self.controls.export_parquet_requested.connect(self.export_last_session_to_parquet)
        self.controls.profile_changed.connect(self.worker.change_polling_profile)
        self.controls.ble_scan_requested.connect(self.worker.scan_ble_adapters)
        self.controls.mock_inject_fault_requested.connect(self.worker.mock_jump_to_fault)
        self.telemetry_view.read_trans_dtcs_requested.connect(self.read_transmission_dtcs)

        self.worker.connection_changed.connect(self._on_connection_changed)
        self.worker.session_started.connect(self._on_session_started)
        self.worker.session_stopped.connect(self._on_session_stopped)
        self.worker.samples_batch_ready.connect(self._on_samples_batch)
        self.worker.event_recorded.connect(self._on_event_recorded)
        self.worker.dtc_snapshot_ready.connect(self._on_dtc_snapshot)
        self.worker.transmission_dtc_scan_completed.connect(self._on_transmission_dtc_scan)
        self.worker.ble_devices_found.connect(self.controls.populate_ble_devices)
        self.worker.ble_scan_failed.connect(self.controls.on_ble_scan_failed)
        self.worker.error_occurred.connect(self._on_worker_error)

    def _on_connect_requested(self, req: TransportRequest) -> None:
        self.status_bar.showMessage("Conectando adaptador OBD2...")
        self.worker.connect_transport(req)

    def _on_connection_changed(self, connected: bool, status_text: str, device_info: str) -> None:
        self.controls.set_connected_state(connected, status_text, device_info)
        self.telemetry_view.set_dtc_scan_enabled(connected)
        self.status_bar.showMessage(f"{status_text} {device_info}".strip())

    def _on_start_recording(self, profile_key: str) -> None:
        self.telemetry_view.reset_session()
        self.status_bar.showMessage(
            f"Inicializando HS-CAN (ATSP6) y autodetectando PCM/TCM ({profile_key})..."
        )
        self.worker.start_recording(profile_key=profile_key, db_path=self.db_path)

    def _on_session_started(
        self,
        meta: SessionMeta,
        detected_ecu: DetectedEcuProfile,
        _initial_dtcs: list[DtcRecord],
    ) -> None:
        self._is_recording = True
        self._auto_fault_count = 0
        self._active_ecu_label = detected_ecu.trans_module_name
        self._active_tft_did = detected_ecu.tft_did
        self.controls.set_recording_state(True)
        self.controls.set_export_enabled(True)
        self.controls.update_ecu_and_hz(self._active_ecu_label, 0.0, self._active_tft_did)
        self.status_bar.showMessage(
            f"Grabando sesión {meta.session_id[:8]} · {detected_ecu.trans_module_name} · "
            f"TFT {detected_ecu.tft_did or 'N/D'} · WAL activo"
        )

    def _on_session_stopped(self, session_id: str, end_dtcs: list[DtcRecord]) -> None:
        self._is_recording = False
        self.controls.set_recording_state(False)
        self.controls.set_export_enabled(True)
        self.analysis_view.refresh_sessions_async()
        self.status_bar.showMessage(
            f"Sesión {session_id[:8]} guardada en SQLite WAL ({len(end_dtcs)} DTCs al cierre). "
            "Lista para analizar o exportar a Apache Parquet."
        )

    def _on_samples_batch(
        self,
        samples: list[TelemetrySample],
        metrics: SchedulerMetrics,
    ) -> None:
        self.telemetry_view.ingest_samples(samples, metrics)
        self.controls.update_ecu_and_hz(
            self._active_ecu_label,
            metrics.effective_hz,
            self._active_tft_did,
        )

    def _on_event_recorded(self, event: SessionEvent) -> None:
        self.telemetry_view.add_event_marker(event)
        if event.event_type == EventType.AUTO_ANOMALY:
            self._auto_fault_count += 1
            self.controls.update_auto_monitor_status(
                recording=self._is_recording,
                auto_faults=self._auto_fault_count,
                last_label=event.label,
            )
            self.status_bar.showMessage(
                f"Detección automática 4F27E: {event.label} ({event.notes})"
            )

    def _on_dtc_snapshot(self, trigger: str, records: list[DtcRecord]) -> None:
        self.telemetry_view.add_dtc_records(trigger, records)
        self.status_bar.showMessage(
            f"Snapshot DTC ({trigger}): {len(records)} códigos capturados (03/07/0A/UDS/KWP)"
        )

    def _on_transmission_dtc_scan(self, result: TransmissionDtcScanResult) -> None:
        self.telemetry_view.show_scan_summary(result)
        ecus = "/".join(result.ecus_scanned)
        if not result.communication_ok:
            self.status_bar.showMessage(
                f"Advertencia: ningún módulo ({ecus}) respondió al escaneo DTC. "
                "Verifica encendido en ON y adaptador OBD2."
            )
            return
        self.status_bar.showMessage(
            f"Lectura DTC transmisión ({ecus}): {len(result.transmission_records)} código(s) 4F27E "
            f"({len(result.all_records)} totales)."
        )

    def _on_worker_error(self, message: str) -> None:
        # Ensure record button recovers if start_recording or stop_recording failed
        self.controls.set_recording_state(self._is_recording)
        self.status_bar.showMessage(f"Aviso: {message}")

    def _on_space_shortcut(self) -> None:
        if self.tabs.currentIndex() != 0:
            return
        if isinstance(QApplication.focusWidget(), (QLineEdit, QAbstractSpinBox, QPlainTextEdit)):
            return
        if self._is_recording:
            self.trigger_fault_snapshot(source=EventSource.KEYBOARD_SPACE)

    def _on_gamepad_fault(self, button_num: int) -> None:
        if self._is_recording:
            self.trigger_fault_snapshot(
                label=f"Falla marcada (Gamepad btn {button_num})",
                source=EventSource.GAMEPAD,
            )

    def read_transmission_dtcs(self) -> None:
        """Read transmission DTCs on demand (TCM 7E1 + PCM 7E0) whether parked or recording."""
        self.status_bar.showMessage("Leyendo DTCs de transmisión 4F27E en TCM (7E1) y PCM (7E0)...")
        self.worker.read_transmission_dtcs()

    def trigger_fault_snapshot(
        self,
        label: str = "Falla marcada por conductor",
        source: str = EventSource.TOUCH,
    ) -> None:
        """Fire atomic fault marker + immediate Mode 03/07/0A/UDS/KWP DTC scan."""
        if not self._is_recording:
            self.status_bar.showMessage("Inicia la grabación antes de marcar una falla")
            return
        self.status_bar.showMessage("Capturando marca de falla + snapshot DTC (7E0/7E1)...")
        self.worker.trigger_fault_snapshot(label=label, source=source)

    def export_last_session_to_parquet(self) -> None:
        """Export latest recorded SQLite WAL session to Apache Parquet off the Qt thread."""
        try:
            session_id = self.worker.last_session_id
            db_path = self.worker.last_db_path or self.db_path
            if not session_id or not db_path.is_file():
                self.status_bar.showMessage("No hay sesión grabada disponible para exportar")
                return
            if self._export_worker is not None and self._export_worker.is_running():
                return

            self.controls.set_export_enabled(False)
            self.status_bar.showMessage(f"Exportando sesión {session_id[:8]} a Apache Parquet...")
            exp = ParquetExportWorker(
                db_path=db_path,
                session_id=session_id,
                output_dir=self.exports_dir,
                flush_callback=self.worker.flush_storage_sync,
                parent=self,
            )
            exp.export_finished.connect(self._on_export_finished)
            exp.export_failed.connect(self._on_export_failed)
            self._export_worker = exp
            exp.start()
        except Exception as exc:
            self.controls.set_export_enabled(True)
            self.status_bar.showMessage(f"Error iniciando exportación Parquet: {exc}")

    def _on_export_finished(self, result: ParquetExportResult) -> None:
        if self._export_worker is not None:
            self._export_worker.wait(2000)
            self._export_worker.deleteLater()
            self._export_worker = None
        self.controls.set_export_enabled(True)
        self.status_bar.showMessage(
            f"Parquet exportado ({result.sample_count} muestras, {result.dtc_count} DTCs): "
            f"{result.samples_path}"
        )
        self.parquet_exported.emit(result)

    def _on_export_failed(self, err: str) -> None:
        if self._export_worker is not None:
            self._export_worker.wait(2000)
            self._export_worker.deleteLater()
            self._export_worker = None
        self.controls.set_export_enabled(True)
        self.status_bar.showMessage(err)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self.gamepad is not None:
            self.gamepad.stop()
        self.analysis_view.shutdown()
        if self._export_worker is not None and self._export_worker.is_running():
            self._export_worker.wait(3000)
        self.worker.shutdown()
        super().closeEvent(event)
