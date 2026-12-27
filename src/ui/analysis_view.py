"""Post-drive interactive analysis view for SQLite WAL & Parquet sessions (3rd slip / 4th loss)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from analysis.ratios import SessionAnalysisResult, analyze_session
from analysis.report import DiagnosticExportResult, export_diagnostic_report
from config import FocusScanConfig
from models import EventType, TelemetrySample
from storage.parquet_export import load_session_from_parquet
from storage.reader import SessionSummary, StorageReader
from ui.plot_helpers import DualAxisRpmVssPlot
from ui.theme import COLORS


class _SessionListWorker(QObject):
    """List SQLite WAL session summaries off the Qt main thread."""

    listed = Signal(list)  # list[SessionSummary]
    failed = Signal(str)

    def __init__(self, db_path: Path, parent=None) -> None:
        super().__init__(parent)
        self.db_path = db_path
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout_ms: int = 2500) -> bool:
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_ms / 1000.0)
        return not self.is_running()

    def start(self) -> None:
        if self.is_running():
            return
        self._thread = threading.Thread(
            target=self._run,
            name="focusscan-session-list",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            if not self.db_path.is_file():
                self.listed.emit([])
                return
            with StorageReader(self.db_path) as reader:
                summaries = reader.list_sessions()
            self.listed.emit(summaries)
        except Exception as exc:
            self.failed.emit(f"Error listando sesiones SQLite: {exc}")


class _SessionLoadWorker(QObject):
    """Load SQLite WAL or Apache Parquet session and run 4F27E analysis off the Qt thread."""

    loaded = Signal(int, object, list)  # request_id, SessionAnalysisResult, list[TelemetrySample]
    failed = Signal(int, str)  # request_id, error

    def __init__(
        self,
        config: FocusScanConfig,
        request_id: int = 0,
        db_path: Path | None = None,
        session_id: str | None = None,
        parquet_samples_path: Path | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.request_id = request_id
        self.db_path = db_path
        self.session_id = session_id
        self.parquet_samples_path = parquet_samples_path
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout_ms: int = 2500) -> bool:
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_ms / 1000.0)
        return not self.is_running()

    def start(self) -> None:
        if self.is_running():
            return
        self._thread = threading.Thread(
            target=self._run,
            name="focusscan-session-load",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            if self.parquet_samples_path is not None:
                meta, samples, events, dtcs = load_session_from_parquet(self.parquet_samples_path)
                source_label = f"Apache Parquet ({self.parquet_samples_path.name})"
            elif self.db_path is not None and self.session_id is not None:
                with StorageReader(self.db_path) as reader:
                    meta = reader.get_session(self.session_id)
                    if meta is None:
                        raise KeyError(f"Sesión '{self.session_id}' no encontrada")
                    samples = reader.get_samples(self.session_id)
                    events = reader.get_events(self.session_id)
                    dtcs = reader.get_dtcs(self.session_id)
                source_label = "SQLite WAL"
            else:
                raise ValueError("Especifica db_path+session_id o parquet_samples_path")

            analysis = analyze_session(
                meta=meta,
                samples=samples,
                events=events,
                dtcs=dtcs,
                vehicle=self.config.vehicle,
                source_label=source_label,
            )
            self.loaded.emit(self.request_id, analysis, samples)
        except Exception as exc:
            self.failed.emit(self.request_id, f"Error cargando sesión: {exc}")


class _ReportExportWorker(QObject):
    """Export JSON/Markdown diagnostic report + Parquet fault windows off the Qt thread."""

    exported = Signal(object)  # DiagnosticExportResult
    failed = Signal(str)

    def __init__(
        self,
        analysis: SessionAnalysisResult,
        samples: list[TelemetrySample],
        output_dir: Path,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.analysis = analysis
        self.samples = samples
        self.output_dir = output_dir
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout_ms: int = 2500) -> bool:
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_ms / 1000.0)
        return not self.is_running()

    def start(self) -> None:
        if self.is_running():
            return
        self._thread = threading.Thread(
            target=self._run,
            name="focusscan-report-export",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            res = export_diagnostic_report(
                analysis=self.analysis,
                samples=self.samples,
                output_dir=self.output_dir,
            )
            self.exported.emit(res)
        except Exception as exc:
            self.failed.emit(f"Error exportando reporte diagnóstico: {exc}")


class AnalysisView(QWidget):
    """Interactive post-drive inspector for 4F27E 3rd-gear slip and 4th-gear loss."""

    analysis_ready = Signal(object)  # SessionAnalysisResult
    report_exported = Signal(object)  # DiagnosticExportResult
    sessions_refreshed = Signal(list)  # list[SessionSummary]
    status_message = Signal(str)

    def __init__(
        self,
        config: FocusScanConfig,
        db_path: Path,
        exports_dir: Path,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.db_path = db_path
        self.exports_dir = exports_dir

        self._current_analysis: SessionAnalysisResult | None = None
        self._current_samples: list[TelemetrySample] = []
        self._overlay_items: list[tuple[pg.PlotWidget, object]] = []
        self._row_focus_times: list[tuple[float, str]] = []
        self._load_request_seq: int = 0
        self._list_worker: _SessionListWorker | None = None
        self._load_worker: _SessionLoadWorker | None = None
        self._report_worker: _ReportExportWorker | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 6)
        root.setSpacing(8)

        # 1. Top toolbar: SQLite session picker + Parquet file loader + Report export
        toolbar = QFrame()
        toolbar.setObjectName("Card")
        tb_layout = QHBoxLayout(toolbar)
        tb_layout.setContentsMargins(10, 8, 10, 8)
        tb_layout.setSpacing(8)

        self.session_combo = QComboBox()
        self.session_combo.setMinimumWidth(420)
        tb_layout.addWidget(self.session_combo, stretch=4)

        self.load_sqlite_button = QPushButton("Analizar SQLite")
        self.load_sqlite_button.setObjectName("PrimaryButton")
        self.load_sqlite_button.setMinimumWidth(145)
        self.load_sqlite_button.clicked.connect(self.load_selected_sqlite_session)
        tb_layout.addWidget(self.load_sqlite_button)

        self.refresh_button = QPushButton("Refrescar")
        self.refresh_button.setObjectName("CompactButton")
        self.refresh_button.clicked.connect(self.refresh_sessions_async)
        tb_layout.addWidget(self.refresh_button)

        self.open_parquet_button = QPushButton("Abrir Parquet...")
        self.open_parquet_button.setObjectName("CompactButton")
        self.open_parquet_button.clicked.connect(self._on_open_parquet_clicked)
        tb_layout.addWidget(self.open_parquet_button)

        self.reset_zoom_button = QPushButton("Ver Todo")
        self.reset_zoom_button.setObjectName("CompactButton")
        self.reset_zoom_button.setEnabled(False)
        self.reset_zoom_button.clicked.connect(self.reset_zoom)
        tb_layout.addWidget(self.reset_zoom_button)

        self.export_report_button = QPushButton("Exportar Reporte")
        self.export_report_button.setObjectName("CompactButton")
        self.export_report_button.setEnabled(False)
        self.export_report_button.clicked.connect(self.export_current_report)
        tb_layout.addWidget(self.export_report_button)

        root.addWidget(toolbar)

        # 2. Diagnostic summary banner
        self.summary_banner = QLabel(
            "Selecciona una sesión SQLite WAL o abre un archivo *_samples.parquet para analizar."
        )
        self.summary_banner.setObjectName("StatusBadge")
        self.summary_banner.setWordWrap(True)
        root.addWidget(self.summary_banner)

        # 3. Main split: navigable synchronized plots (left) + clickable findings table (right)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(6)

        plots_widget = QWidget()
        plots_layout = QVBoxLayout(plots_widget)
        plots_layout.setContentsMargins(0, 0, 0, 0)
        plots_layout.setSpacing(6)

        self.plot_rpm_vss = DualAxisRpmVssPlot()
        self.curve_rpm = self.plot_rpm_vss.curve_rpm
        self.curve_vss = self.plot_rpm_vss.curve_vss
        plots_layout.addWidget(self.plot_rpm_vss, stretch=4)

        self.plot_ratio = pg.PlotWidget()
        self.plot_ratio.showGrid(x=True, y=True, alpha=0.25)
        self.plot_ratio.setClipToView(True)
        self.plot_ratio.setLabel("left", "RPM/VSS & TPS%")
        self.plot_ratio.getAxis("left").setWidth(56)
        self.plot_ratio.showAxis("right")
        self.plot_ratio.getAxis("right").setStyle(showValues=False)
        self.plot_ratio.getAxis("right").setWidth(52)
        self.plot_ratio.addLegend(
            offset=(8, 4),
            colCount=2,
            horSpacing=14,
            brush=pg.mkBrush(11, 15, 20, 185),
            pen=pg.mkPen(COLORS["border"], width=1),
        )
        self.plot_ratio.setXLink(self.plot_rpm_vss)
        self.curve_ratio = self.plot_ratio.plot(
            pen=pg.mkPen(COLORS["violet"], width=2.4), name="RPM/VSS", connect="finite"
        )
        self.curve_tps = self.plot_ratio.plot(
            pen=pg.mkPen(COLORS["amber"], width=1.6), name="TPS (%)", connect="finite"
        )
        plots_layout.addWidget(self.plot_ratio, stretch=3)

        self.plot_temps = pg.PlotWidget()
        self.plot_temps.showGrid(x=True, y=True, alpha=0.25)
        self.plot_temps.setClipToView(True)
        self.plot_temps.setLabel("left", "Temp (°C)")
        self.plot_temps.setLabel("bottom", "Tiempo de sesión (s)")
        self.plot_temps.getAxis("left").setWidth(56)
        self.plot_temps.showAxis("right")
        self.plot_temps.getAxis("right").setStyle(showValues=False)
        self.plot_temps.getAxis("right").setWidth(52)
        self.plot_temps.addLegend(
            offset=(8, 4),
            colCount=2,
            horSpacing=14,
            brush=pg.mkBrush(11, 15, 20, 185),
            pen=pg.mkPen(COLORS["border"], width=1),
        )
        self.plot_temps.setXLink(self.plot_rpm_vss)
        self.curve_tft = self.plot_temps.plot(
            pen=pg.mkPen(COLORS["amber"], width=2.2), name="TFT", connect="finite"
        )
        self.curve_ect = self.plot_temps.plot(
            pen=pg.mkPen(COLORS["blue"], width=1.8), name="ECT", connect="finite"
        )
        plots_layout.addWidget(self.plot_temps, stretch=2)

        splitter.addWidget(plots_widget)

        # Right side: Clickable Anomalies / Events / DTCs list + diagnostic notes
        side_widget = QWidget()
        side_layout = QVBoxLayout(side_widget)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)

        findings_group = QGroupBox("Hallazgos y DTCs (clic ±15 s)")
        fg_layout = QVBoxLayout(findings_group)
        fg_layout.setSpacing(6)

        self.findings_table = QTableWidget(0, 4)
        self.findings_table.setHorizontalHeaderLabels(["Tipo", "t (s)", "Detalle", "TFT / DTC"])
        self.findings_table.setAlternatingRowColors(True)
        self.findings_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.findings_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.findings_table.verticalHeader().setVisible(False)
        hdr = self.findings_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.findings_table.cellClicked.connect(self._on_finding_clicked)
        fg_layout.addWidget(self.findings_table, stretch=3)

        self.detail_box = QPlainTextEdit()
        self.detail_box.setReadOnly(True)
        self.detail_box.setMaximumHeight(165)
        self.detail_box.setPlaceholderText("Conclusiones diagnósticas y detalle del evento...")
        fg_layout.addWidget(self.detail_box, stretch=1)

        side_layout.addWidget(findings_group, stretch=1)
        splitter.addWidget(side_widget)
        splitter.setStretchFactor(0, 66)
        splitter.setStretchFactor(1, 34)
        splitter.setSizes([820, 420])
        root.addWidget(splitter, stretch=1)

        self.refresh_sessions_async()

    @property
    def current_analysis(self) -> SessionAnalysisResult | None:
        return self._current_analysis

    def _apply_session_summaries(self, summaries: list[SessionSummary]) -> None:
        self.session_combo.clear()
        if not self.db_path.is_file():
            self.session_combo.addItem("(Sin sesiones SQLite aún)", "")
            self.load_sqlite_button.setEnabled(False)
            return

        if not summaries:
            self.session_combo.addItem("(Base SQLite vacía)", "")
            self.load_sqlite_button.setEnabled(False)
            return

        for s in summaries:
            dt_txt = datetime.fromtimestamp(s.meta.started_at_utc_ms / 1000.0, tz=UTC).strftime(
                "%Y-%m-%d %H:%M"
            )
            tft_txt = f"{s.max_tft_c:.0f}°C" if s.max_tft_c is not None else "--"
            label = (
                f"{dt_txt} · {s.meta.session_id[:8]} · {s.duration_s:.0f}s · "
                f"{s.avg_hz:.1f}Hz · TFTmax {tft_txt} · {s.event_count} ev · {s.dtc_count} DTC"
            )
            self.session_combo.addItem(label, s.meta.session_id)
        self.load_sqlite_button.setEnabled(True)

    def refresh_sessions_async(self) -> None:
        """Refresh SQLite WAL session dropdown in a background thread (never blocks Qt UI)."""
        if self._list_worker is not None and self._list_worker.is_running():
            return
        self.refresh_button.setEnabled(False)
        worker = _SessionListWorker(db_path=self.db_path, parent=self)
        worker.listed.connect(self._on_sessions_listed)
        worker.failed.connect(self._on_sessions_list_failed)
        self._list_worker = worker
        worker.start()

    def _cleanup_list_worker(self) -> None:
        if self._list_worker is not None:
            self._list_worker.wait(2000)
            self._list_worker.deleteLater()
            self._list_worker = None
        self.refresh_button.setEnabled(True)

    def _on_sessions_listed(self, summaries: list[SessionSummary]) -> None:
        self._cleanup_list_worker()
        self._apply_session_summaries(summaries)
        self.sessions_refreshed.emit(summaries)

    def _on_sessions_list_failed(self, err: str) -> None:
        self._cleanup_list_worker()
        self.session_combo.clear()
        self.session_combo.addItem("(Error leyendo SQLite)", "")
        self.load_sqlite_button.setEnabled(False)
        self.status_message.emit(err)

    def refresh_sessions(self) -> list[SessionSummary]:
        """Synchronously populate session dropdown from SQLite WAL (for CLI/tests)."""
        if not self.db_path.is_file():
            self._apply_session_summaries([])
            return []

        try:
            with StorageReader(self.db_path) as reader:
                summaries = reader.list_sessions()
        except Exception as exc:
            self.status_message.emit(f"Error listando sesiones SQLite: {exc}")
            self.load_sqlite_button.setEnabled(False)
            return []

        self._apply_session_summaries(summaries)
        return summaries

    def load_selected_sqlite_session(self) -> None:
        session_id = str(self.session_combo.currentData() or "")
        if not session_id:
            return
        self.load_sqlite_session(session_id)

    def load_sqlite_session(self, session_id: str) -> None:
        self._start_load_worker(db_path=self.db_path, session_id=session_id)

    def load_parquet_file(self, samples_path: Path | str) -> None:
        self._start_load_worker(parquet_samples_path=Path(samples_path))

    def _on_open_parquet_clicked(self) -> None:
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Abrir sesión exportada (Apache Parquet)",
            str(self.exports_dir),
            "Parquet de muestras (*_samples.parquet *.parquet)",
            options=QFileDialog.Option.DontUseNativeDialog,
        )
        if file_path:
            self.load_parquet_file(file_path)

    def _cleanup_load_worker(self) -> None:
        if self._load_worker is not None:
            self._load_worker.wait(2000)
            self._load_worker.deleteLater()
            self._load_worker = None

    def _start_load_worker(
        self,
        db_path: Path | None = None,
        session_id: str | None = None,
        parquet_samples_path: Path | None = None,
    ) -> None:
        if self._load_worker is not None:
            if self._load_worker.is_running():
                self._load_worker.wait(2000)
            if not self._load_worker.is_running():
                self._load_worker.deleteLater()
                self._load_worker = None

        self._load_request_seq += 1
        req_id = self._load_request_seq
        self.status_message.emit("Cargando y analizando sesión 4F27E...")
        worker = _SessionLoadWorker(
            config=self.config,
            request_id=req_id,
            db_path=db_path,
            session_id=session_id,
            parquet_samples_path=parquet_samples_path,
            parent=self,
        )
        worker.loaded.connect(self._on_session_loaded)
        worker.failed.connect(self._on_load_failed)
        self._load_worker = worker
        worker.start()

    def _clear_overlays(self) -> None:
        for plot, item in self._overlay_items:
            plot.removeItem(item)
        self._overlay_items.clear()

    def _clear_all_plots(self) -> None:
        self.plot_rpm_vss.clear_curves()
        for curve in (self.curve_ratio, self.curve_tps, self.curve_tft, self.curve_ect):
            curve.setData([], [])

    def _add_overlay(self, plot: pg.PlotWidget, item: object) -> None:
        plot.addItem(item)
        self._overlay_items.append((plot, item))

    def _on_session_loaded(
        self,
        request_id: int,
        analysis: SessionAnalysisResult,
        samples: list[TelemetrySample],
    ) -> None:
        if request_id != self._load_request_seq:
            return
        self._cleanup_load_worker()

        self._current_analysis = analysis
        self._current_samples = samples
        self._clear_overlays()
        self._row_focus_times.clear()
        self.findings_table.setRowCount(0)

        ordered = sorted(samples, key=lambda s: s.ts_mono_ms)
        if not ordered:
            self._clear_all_plots()
            self.summary_banner.setText("La sesión seleccionada no tiene muestras.")
            self.detail_box.setPlainText("\n".join(f"• {n}" for n in analysis.diagnostic_notes))
            self.reset_zoom_button.setEnabled(False)
            self.export_report_button.setEnabled(False)
            self.analysis_ready.emit(analysis)
            return

        t0 = ordered[0].ts_mono_ms
        t = np.array([(s.ts_mono_ms - t0) / 1000.0 for s in ordered], dtype=np.float64)
        rpm = np.array([s.rpm if s.rpm is not None else np.nan for s in ordered], dtype=np.float64)
        vss = np.array(
            [s.vss_kmh if s.vss_kmh is not None else np.nan for s in ordered], dtype=np.float64
        )
        gear = np.array(
            [float(s.gear_cmd) if s.gear_cmd is not None else np.nan for s in ordered],
            dtype=np.float64,
        )
        ratio = np.array(
            [s.rpm_vss_ratio if s.rpm_vss_ratio is not None else np.nan for s in ordered],
            dtype=np.float64,
        )
        tps = np.array(
            [s.tps_pct if s.tps_pct is not None else np.nan for s in ordered], dtype=np.float64
        )
        tft = np.array(
            [s.tft_c if s.tft_c is not None else np.nan for s in ordered], dtype=np.float64
        )
        ect = np.array(
            [s.ect_c if s.ect_c is not None else np.nan for s in ordered], dtype=np.float64
        )

        # Draw shaded expected RPM/VSS bands per 4F27E gear (1st-4th)
        band_brushes = {
            1: (100, 116, 139, 32),
            2: (56, 189, 248, 32),
            3: (245, 158, 11, 38),
            4: (34, 197, 94, 38),
        }
        for g, band in analysis.bands.items():
            region = pg.LinearRegionItem(
                values=(band.lower_rpm_per_kmh, band.upper_rpm_per_kmh),
                orientation="horizontal",
                movable=False,
                brush=pg.mkBrush(*band_brushes.get(g, (148, 163, 184, 25))),
                pen=pg.mkPen(None),
            )
            self._add_overlay(self.plot_ratio, region)

        # Plot telemetry curves
        self.plot_rpm_vss.update_series(t, rpm, vss, gear)
        self.curve_ratio.setData(t, ratio)
        self.curve_tps.setData(t, tps)
        self.curve_tft.setData(t, tft)
        self.curve_ect.setData(t, ect)

        # Overlay detected anomalies (vertical shaded regions) + populate clickable table
        for anom in analysis.anomalies:
            brush = (
                pg.mkBrush(239, 68, 68, 55)
                if anom.anomaly_type == "loss_4th"
                else pg.mkBrush(245, 158, 11, 55)
            )
            span_end = max(anom.end_rel_s, anom.start_rel_s + 0.5)
            for plot in (self.plot_rpm_vss, self.plot_ratio, self.plot_temps):
                v_reg = pg.LinearRegionItem(
                    values=(anom.start_rel_s, span_end),
                    orientation="vertical",
                    movable=False,
                    brush=brush,
                    pen=pg.mkPen(COLORS["red"], width=1),
                )
                self._add_overlay(plot, v_reg)

            label_map = {
                "slip_3rd": "PATIN. 3.ª",
                "loss_4th": "PÉRDIDA 4.ª",
                "unexpected_drop_4_to_3": "CAÍDA 4→3",
            }
            tft_s = f"{anom.tft_at_peak_c:.1f}°C" if anom.tft_at_peak_c is not None else "--"
            dtc_s = ",".join(anom.related_dtc_codes[:2]) if anom.related_dtc_codes else ""
            self._append_finding_row(
                kind=label_map.get(anom.anomaly_type, anom.anomaly_type),
                time_s=anom.peak_rel_s,
                detail=f"+{anom.excess_slip_pct:.0f}% (R={anom.peak_ratio:.1f})",
                extra=f"{tft_s} {dtc_s}".strip(),
                color=COLORS["red"],
                full_detail=anom.summary,
            )

        # Overlay manual fault events (bright red vertical dashed lines)
        for ev in analysis.events:
            if ev.event_type != EventType.MANUAL_FAULT:
                continue
            ev_s = max(0.0, (ev.ts_mono_ms - t0) / 1000.0)
            pen = pg.mkPen(COLORS["red"], width=2, style=Qt.PenStyle.DashLine)
            for plot in (self.plot_rpm_vss, self.plot_ratio, self.plot_temps):
                self._add_overlay(plot, pg.InfiniteLine(pos=ev_s, angle=90, pen=pen))
            self._append_finding_row(
                kind="EVENTO",
                time_s=ev_s,
                detail=ev.label,
                extra=ev.source,
                color=COLORS["amber"],
                full_detail=f"Marcador manual ({ev.source}) en t={ev_s:.1f}s: {ev.label}",
            )

        # Overlay DTC snapshots (amber dotted lines) & add unique rows
        seen_dtc_markers: set[tuple[int, str]] = set()
        for dtc in analysis.dtcs:
            dtc_s = max(0.0, (dtc.ts_mono_ms - t0) / 1000.0)
            marker_key = (int(round(dtc_s)), dtc.code)
            if marker_key in seen_dtc_markers:
                continue
            seen_dtc_markers.add(marker_key)
            pen = pg.mkPen(COLORS["amber"], width=1.5, style=Qt.PenStyle.DotLine)
            self._add_overlay(self.plot_ratio, pg.InfiniteLine(pos=dtc_s, angle=90, pen=pen))
            self._append_finding_row(
                kind=f"DTC {dtc.service}",
                time_s=dtc_s,
                detail=f"{dtc.code} ({dtc.ecu_address})",
                extra=dtc.trigger,
                color=COLORS["cyan"],
                full_detail=f"{dtc.code} [{dtc.ecu_address} / {dtc.service}]: {dtc.description}",
            )

        # Update summary banner & diagnostic notes
        tft_max_txt = f"{analysis.max_tft_c:.1f} °C" if analysis.max_tft_c is not None else "N/D"
        self.summary_banner.setText(
            f"{analysis.source_label} · Sesión {analysis.meta.session_id[:8]} · "
            f"{analysis.sample_count} muestras ({analysis.duration_s:.1f} s · "
            f"{analysis.avg_hz:.1f} Hz) · "
            f"TFT máx: {tft_max_txt} · Anomalías: {len(analysis.anomalies)} · "
            f"DTCs: {len(analysis.dtcs)}"
        )
        self.detail_box.setPlainText("\n".join(f"• {n}" for n in analysis.diagnostic_notes))

        self.reset_zoom_button.setEnabled(True)
        self.export_report_button.setEnabled(True)
        self.reset_zoom()
        self.status_message.emit(
            f"Análisis completado: {len(analysis.anomalies)} anomalía(s) detectada(s)."
        )
        self.analysis_ready.emit(analysis)

    def _append_finding_row(
        self,
        kind: str,
        time_s: float,
        detail: str,
        extra: str,
        color: str,
        full_detail: str,
    ) -> None:
        row = self.findings_table.rowCount()
        self.findings_table.insertRow(row)
        kind_item = QTableWidgetItem(kind)
        kind_item.setForeground(pg.mkColor(color))
        self.findings_table.setItem(row, 0, kind_item)
        self.findings_table.setItem(row, 1, QTableWidgetItem(f"{time_s:.1f}"))
        self.findings_table.setItem(row, 2, QTableWidgetItem(detail))
        self.findings_table.setItem(row, 3, QTableWidgetItem(extra))
        self._row_focus_times.append((time_s, full_detail))

    def _on_finding_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._row_focus_times):
            time_s, full_detail = self._row_focus_times[row]
            self.center_plots_on(time_s, half_window_s=15.0)
            self.detail_box.setPlainText(full_detail)

    def center_plots_on(self, time_s: float, half_window_s: float = 15.0) -> None:
        """Center synchronized X-axis across all 3 plots on [time_s - 15s, time_s + 15s]."""
        x_min = max(0.0, time_s - half_window_s)
        x_max = time_s + half_window_s
        self.plot_rpm_vss.setXRange(x_min, x_max, padding=0.02)
        self.plot_rpm_vss._sync_vss_viewbox()

    def reset_zoom(self) -> None:
        if self._current_analysis is None:
            return
        dur = max(1.0, self._current_analysis.duration_s)
        self.plot_rpm_vss.setXRange(0.0, dur, padding=0.02)
        self.plot_rpm_vss._sync_vss_viewbox()

    def _cleanup_report_worker(self) -> None:
        if self._report_worker is not None:
            self._report_worker.wait(2000)
            self._report_worker.deleteLater()
            self._report_worker = None

    def export_current_report(self) -> None:
        if self._current_analysis is None:
            return
        if self._report_worker is not None and self._report_worker.is_running():
            return
        self.export_report_button.setEnabled(False)
        self.status_message.emit("Exportando reporte diagnóstico (JSON/MD + Parquet)...")
        worker = _ReportExportWorker(
            analysis=self._current_analysis,
            samples=self._current_samples,
            output_dir=self.exports_dir,
            parent=self,
        )
        worker.exported.connect(self._on_report_exported)
        worker.failed.connect(self._on_report_failed)
        self._report_worker = worker
        worker.start()

    def _on_report_exported(self, result: DiagnosticExportResult) -> None:
        self._cleanup_report_worker()
        self.export_report_button.setEnabled(True)
        self.status_message.emit(
            f"Reporte guardado: {result.markdown_path.name} "
            f"(ventana falla: {result.fault_window_sample_count} muestras Parquet)"
        )
        self.report_exported.emit(result)

    def _on_report_failed(self, err: str) -> None:
        self._cleanup_report_worker()
        self.export_report_button.setEnabled(True)
        self.status_message.emit(err)

    def _on_load_failed(self, request_id: int, err: str) -> None:
        if request_id != self._load_request_seq:
            return
        self._cleanup_load_worker()
        self.status_message.emit(err)

    def shutdown(self) -> None:
        for attr in ("_list_worker", "_load_worker", "_report_worker"):
            w = getattr(self, attr)
            if w is not None:
                if w.is_running():
                    w.wait(2500)
                w.deleteLater()
                setattr(self, attr, None)
