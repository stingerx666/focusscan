"""Post-drive interactive analysis view for SQLite WAL & Parquet sessions (3rd slip / 4th loss)."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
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

_PRNDL_5M5P_MAP: dict[int, str] = {
    0x8C: "P (Park)",
    0x78: "R (Reversa)",
    0x64: "N (Neutral)",
    0x58: "D (Drive)",
    0x14: "M / 1 / L",
}

_HEX_CHANNEL_KEYS = {
    "tr_mask",
    "tcm_tr_aux",
    "tcm_flags",
    "tcm_aux_11c0",
    "tcm_aux_090b",
    "tcm_aux_0920",
}

_EXTRA_LABELS: dict[str, tuple[str, str]] = {
    "tcs": ("Desliz. convertidor (TCS 2211B8)", "RPM"),
    "tss_oss_ratio": ("Relación interna TSS/OSS", ""),
    "conv_ratio": ("Relación convertidor (2211BA)", ""),
    "tft_v": ("Voltaje sensor TFT (2211BD)", "V"),
    "tcm_tr_aux": ("Selector PRNDL (2211B6)", ""),
    "tr_mask": ("Máscara rango TR_D (2211B7)", ""),
    "tcm_aux_11c0": ("Presión línea / EPC (2211C0)", ""),
    "tcm_vpwr": ("Voltaje TCM VPWR (0142)", "V"),
    "baro_kpa": ("Presión barométrica (0133)", "kPa"),
    "tcm_flags": ("Banderas digitales (221100)", ""),
    "tcm_aux_094a": ("Canal auxiliar TCM (22094A)", ""),
    "tcm_aux_0920": ("Registro extendido (220920)", ""),
    "tcm_aux_090b": ("Registro auxiliar (22090B)", ""),
    "tcm_aux_11b0": ("Registro interno (2211B0)", ""),
    "tcm_aux_11c1": ("Registro interno (2211C1)", ""),
    "tcm_aux_163b": ("Registro interno (22163B)", ""),
}


def _parse_extra_json(raw: str | None) -> dict[str, float]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): float(v) for k, v in parsed.items() if isinstance(v, (int, float))}
    except (ValueError, TypeError):
        pass
    return {}


def _decode_prndl(extra: dict[str, float]) -> str:
    raw = extra.get("tcm_tr_aux")
    if raw is None:
        return "--"
    code = int(round(raw))
    return _PRNDL_5M5P_MAP.get(code, f"0x{code:02X}")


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
        self._ordered_samples: list[TelemetrySample] = []
        self._ordered_extras: list[dict[str, float]] = []
        self._sample_times_s: np.ndarray = np.array([], dtype=np.float64)
        self._overlay_items: list[tuple[pg.PlotWidget, object]] = []
        self._row_focus_times: list[tuple[float, str]] = []
        self._load_request_seq: int = 0
        self._list_worker: _SessionListWorker | None = None
        self._load_worker: _SessionLoadWorker | None = None
        self._report_worker: _ReportExportWorker | None = None

        # Interactive playback state
        self._is_playing: bool = False
        self._playback_time_s: float = 0.0
        self._playback_index: int = 0
        self._last_tick_mono: float = 0.0
        self._syncing_cursor: bool = False
        self._playback_timer = QTimer(self)
        self._playback_timer.setInterval(33)
        self._playback_timer.timeout.connect(self._on_playback_tick)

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

        # 1b. Interactive playback control bar (Play/Pause, step, speed, timeline scrubber)
        playback_bar = QFrame()
        playback_bar.setObjectName("Card")
        pb_layout = QHBoxLayout(playback_bar)
        pb_layout.setContentsMargins(10, 6, 10, 6)
        pb_layout.setSpacing(8)

        self.play_button = QPushButton("▶ Reproducir")
        self.play_button.setObjectName("CompactButton")
        self.play_button.setMinimumWidth(120)
        self.play_button.setEnabled(False)
        self.play_button.clicked.connect(self.toggle_playback)
        pb_layout.addWidget(self.play_button)

        self.step_back_button = QPushButton("⏮ -1")
        self.step_back_button.setObjectName("CompactButton")
        self.step_back_button.setEnabled(False)
        self.step_back_button.clicked.connect(lambda: self.step_sample(-1))
        pb_layout.addWidget(self.step_back_button)

        self.step_fwd_button = QPushButton("+1 ⏭")
        self.step_fwd_button.setObjectName("CompactButton")
        self.step_fwd_button.setEnabled(False)
        self.step_fwd_button.clicked.connect(lambda: self.step_sample(1))
        pb_layout.addWidget(self.step_fwd_button)

        self.speed_combo = QComboBox()
        for mult in (0.5, 1.0, 2.0, 4.0, 8.0):
            self.speed_combo.addItem(f"{mult:g}×", mult)
        self.speed_combo.setCurrentIndex(1)  # 1x default
        self.speed_combo.setMinimumWidth(72)
        self.speed_combo.setEnabled(False)
        pb_layout.addWidget(self.speed_combo)

        self.timeline_slider = QSlider(Qt.Orientation.Horizontal)
        self.timeline_slider.setMinimum(0)
        self.timeline_slider.setMaximum(0)
        self.timeline_slider.setEnabled(False)
        self.timeline_slider.valueChanged.connect(self._on_slider_changed)
        pb_layout.addWidget(self.timeline_slider, stretch=1)

        self.time_label = QLabel("00:00.0 / 00:00.0  (#0/0)")
        self.time_label.setObjectName("StatusBadge")
        self.time_label.setMinimumWidth(190)
        pb_layout.addWidget(self.time_label)

        root.addWidget(playback_bar)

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

        # 4th synchronized plot: TCM Turbine (TSS), Output Shaft (OSS), Converter Slip (TCS)
        self.plot_tcm = pg.PlotWidget()
        self.plot_tcm.showGrid(x=True, y=True, alpha=0.25)
        self.plot_tcm.setClipToView(True)
        self.plot_tcm.setLabel("left", "TCM (RPM)")
        self.plot_tcm.setLabel("bottom", "Tiempo de sesión (s)")
        self.plot_tcm.getAxis("left").setWidth(56)
        self.plot_tcm.showAxis("right")
        self.plot_tcm.getAxis("right").setStyle(showValues=False)
        self.plot_tcm.getAxis("right").setWidth(52)
        self.plot_tcm.addLegend(
            offset=(8, 4),
            colCount=3,
            horSpacing=12,
            brush=pg.mkBrush(11, 15, 20, 185),
            pen=pg.mkPen(COLORS["border"], width=1),
        )
        self.plot_tcm.setXLink(self.plot_rpm_vss)
        self.curve_tss = self.plot_tcm.plot(
            pen=pg.mkPen(COLORS["cyan"], width=2.0), name="TSS (Turbina)", connect="finite"
        )
        self.curve_oss = self.plot_tcm.plot(
            pen=pg.mkPen(COLORS["green"], width=2.0), name="OSS (Salida)", connect="finite"
        )
        self.curve_tcs = self.plot_tcm.plot(
            pen=pg.mkPen(COLORS["red"], width=1.8), name="TCS (Desliz.)", connect="finite"
        )
        self.plot_tcm.setVisible(False)
        plots_layout.addWidget(self.plot_tcm, stretch=3)

        # Synchronized draggable playback cursor across all plots
        self._cursor_lines: list[pg.InfiniteLine] = []
        cursor_pen = pg.mkPen("#F8FAFC", width=1.8)
        for plot in (self.plot_rpm_vss, self.plot_ratio, self.plot_temps, self.plot_tcm):
            line = pg.InfiniteLine(pos=0.0, angle=90, movable=True, pen=cursor_pen)
            line.setZValue(50)
            line.setVisible(False)
            line.sigPositionChanged.connect(self._on_cursor_dragged)
            plot.addItem(line)
            self._cursor_lines.append(line)

        splitter.addWidget(plots_widget)

        # Right side: Live cursor telemetry inspector + tabs (Findings/DTCs & Hidden TCM Channels)
        side_widget = QWidget()
        side_layout = QVBoxLayout(side_widget)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)

        inspector_group = QGroupBox("Inspector en Cursor (Reproducción)")
        insp_grid = QGridLayout(inspector_group)
        insp_grid.setContentsMargins(8, 6, 8, 6)
        insp_grid.setSpacing(5)

        self._insp_labels: dict[str, QLabel] = {}
        card_specs = [
            ("prndl_gear", "PRNDL / Marcha", 0, 0),
            ("rpm_vss", "RPM / VSS", 0, 1),
            ("tps_load", "TPS / Carga", 1, 0),
            ("tss_oss", "TSS / OSS", 1, 1),
            ("tcs_ratio", "TCS / TSS÷OSS", 2, 0),
            ("temps", "TFT (TFTV) / ECT", 2, 1),
            ("epc_vpwr", "EPC (11C0) / VPWR", 3, 0),
            ("rpm_vss_rat", "RPM/VSS · Conv.", 3, 1),
        ]
        for key, title, row_idx, col_idx in card_specs:
            lbl = QLabel(f"{title}: --")
            lbl.setObjectName("StatusBadge")
            lbl.setWordWrap(True)
            insp_grid.addWidget(lbl, row_idx, col_idx)
            self._insp_labels[key] = lbl
        side_layout.addWidget(inspector_group)

        self.right_tabs = QTabWidget()

        # Right Tab 1: Clickable Anomalies / Events / DTCs list + diagnostic notes
        findings_tab = QWidget()
        fg_layout = QVBoxLayout(findings_tab)
        fg_layout.setContentsMargins(4, 6, 4, 4)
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
        self.detail_box.setMaximumHeight(135)
        self.detail_box.setPlaceholderText("Conclusiones diagnósticas y detalle del evento...")
        fg_layout.addWidget(self.detail_box, stretch=1)
        self.right_tabs.addTab(findings_tab, "Hallazgos y DTCs (±15 s)")

        # Right Tab 2: All extra_json / hidden TCM channels at cursor + session hidden metadata
        hidden_tab = QWidget()
        ht_layout = QVBoxLayout(hidden_tab)
        ht_layout.setContentsMargins(4, 6, 4, 4)
        ht_layout.setSpacing(6)

        self.hidden_table = QTableWidget(0, 2)
        self.hidden_table.setHorizontalHeaderLabels(["Canal TCM / Oculto", "Valor en cursor"])
        self.hidden_table.setAlternatingRowColors(True)
        self.hidden_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.hidden_table.verticalHeader().setVisible(False)
        hhdr = self.hidden_table.horizontalHeader()
        hhdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hhdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ht_layout.addWidget(self.hidden_table, stretch=3)

        self.meta_box = QPlainTextEdit()
        self.meta_box.setReadOnly(True)
        self.meta_box.setMaximumHeight(120)
        self.meta_box.setPlaceholderText("Metadatos ocultos del TCM (0904, 1A80, contadores)...")
        ht_layout.addWidget(self.meta_box, stretch=1)
        self.right_tabs.addTab(hidden_tab, "Canales Ocultos TCM")

        side_layout.addWidget(self.right_tabs, stretch=1)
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
        self.pause_playback()
        self._ordered_samples = []
        self._ordered_extras = []
        self._sample_times_s = np.array([], dtype=np.float64)
        self.plot_rpm_vss.clear_curves()
        for curve in (
            self.curve_ratio,
            self.curve_tps,
            self.curve_tft,
            self.curve_ect,
            self.curve_tss,
            self.curve_oss,
            self.curve_tcs,
        ):
            curve.setData([], [])
        self.plot_tcm.setVisible(False)
        for line in self._cursor_lines:
            line.setVisible(False)
        self._set_playback_enabled(False)
        self.hidden_table.setRowCount(0)
        self.meta_box.clear()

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

        self.pause_playback()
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
        extras = [_parse_extra_json(s.extra_json) for s in ordered]
        self._ordered_samples = ordered
        self._ordered_extras = extras
        self._sample_times_s = t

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
        tss = np.array(
            [s.tss_rpm if s.tss_rpm is not None else np.nan for s in ordered], dtype=np.float64
        )
        oss = np.array(
            [s.oss_rpm if s.oss_rpm is not None else np.nan for s in ordered], dtype=np.float64
        )
        tcs = np.array([ex.get("tcs", np.nan) for ex in extras], dtype=np.float64)
        has_tcm_plot = bool(
            np.any(np.isfinite(tss)) or np.any(np.isfinite(oss)) or np.any(np.isfinite(tcs))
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
        self.plot_tcm.setVisible(has_tcm_plot)
        if has_tcm_plot:
            self.curve_tss.setData(t, tss)
            self.curve_oss.setData(t, oss)
            self.curve_tcs.setData(t, tcs)
        else:
            self.curve_tss.setData([], [])
            self.curve_oss.setData([], [])
            self.curve_tcs.setData([], [])

        overlay_plots = [self.plot_rpm_vss, self.plot_ratio, self.plot_temps]
        if has_tcm_plot:
            overlay_plots.append(self.plot_tcm)

        # Overlay detected anomalies (vertical shaded regions) + populate clickable table
        for anom in analysis.anomalies:
            brush = (
                pg.mkBrush(239, 68, 68, 55)
                if anom.anomaly_type == "loss_4th"
                else pg.mkBrush(245, 158, 11, 55)
            )
            span_end = max(anom.end_rel_s, anom.start_rel_s + 0.5)
            for plot in overlay_plots:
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

        # Overlay manual & automatic fault events (vertical dashed lines)
        for ev in analysis.events:
            if ev.event_type not in (EventType.MANUAL_FAULT, EventType.AUTO_ANOMALY):
                continue
            ev_s = max(0.0, (ev.ts_mono_ms - t0) / 1000.0)
            is_auto = ev.event_type == EventType.AUTO_ANOMALY
            line_color = COLORS["amber"] if is_auto else COLORS["red"]
            pen = pg.mkPen(line_color, width=2, style=Qt.PenStyle.DashLine)
            for plot in overlay_plots:
                self._add_overlay(plot, pg.InfiniteLine(pos=ev_s, angle=90, pen=pen))
            kind_txt = "AUTO-FALLA" if is_auto else "EVENTO"
            detail_txt = (
                f"Detección automática en t={ev_s:.1f}s: {ev.label}"
                + (f" ({ev.notes})" if ev.notes else "")
                if is_auto
                else f"Marcador manual ({ev.source}) en t={ev_s:.1f}s: {ev.label}"
            )
            self._append_finding_row(
                kind=kind_txt,
                time_s=ev_s,
                detail=ev.label,
                extra=ev.source,
                color=line_color,
                full_detail=detail_txt,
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

        self._populate_session_meta_box(analysis)
        self._set_playback_enabled(True)
        self.timeline_slider.blockSignals(True)
        self.timeline_slider.setMinimum(0)
        self.timeline_slider.setMaximum(max(0, len(ordered) - 1))
        self.timeline_slider.setValue(0)
        self.timeline_slider.blockSignals(False)
        for line in self._cursor_lines:
            line.setVisible(True)
        self.seek_to_index(0)

        self.reset_zoom_button.setEnabled(True)
        self.export_report_button.setEnabled(True)
        self.reset_zoom()
        self.status_message.emit(
            f"Análisis completado: {len(analysis.anomalies)} anomalía(s) detectada(s)."
        )
        self.analysis_ready.emit(analysis)

    def _set_playback_enabled(self, enabled: bool) -> None:
        self.play_button.setEnabled(enabled)
        self.step_back_button.setEnabled(enabled)
        self.step_fwd_button.setEnabled(enabled)
        self.speed_combo.setEnabled(enabled)
        self.timeline_slider.setEnabled(enabled)
        if not enabled:
            self.play_button.setText("▶ Reproducir")
            self.time_label.setText("00:00.0 / 00:00.0  (#0/0)")
            for lbl in self._insp_labels.values():
                title = lbl.text().split(":", 1)[0]
                lbl.setText(f"{title}: --")

    def toggle_playback(self) -> None:
        """Start or pause synchronized telemetry playback."""
        if not self._ordered_samples:
            return
        if self._is_playing:
            self.pause_playback()
            return
        if self._playback_index >= len(self._ordered_samples) - 1:
            self.seek_to_index(0)
        self._is_playing = True
        self._last_tick_mono = time.monotonic()
        self.play_button.setText("⏸ Pausar")
        self._playback_timer.start()

    def pause_playback(self) -> None:
        self._is_playing = False
        self._playback_timer.stop()
        self.play_button.setText("▶ Reproducir")

    def step_sample(self, delta: int) -> None:
        """Advance or rewind playback cursor by `delta` samples."""
        if not self._ordered_samples:
            return
        self.pause_playback()
        target = max(0, min(len(self._ordered_samples) - 1, self._playback_index + delta))
        self.seek_to_index(target)

    def _on_playback_tick(self) -> None:
        if not self._is_playing or len(self._sample_times_s) == 0:
            self.pause_playback()
            return
        now = time.monotonic()
        dt = max(0.0, min(0.25, now - self._last_tick_mono))
        self._last_tick_mono = now
        speed = float(self.speed_combo.currentData() or 1.0)
        self._playback_time_s += dt * speed

        max_t = float(self._sample_times_s[-1])
        if self._playback_time_s >= max_t:
            self._playback_time_s = max_t
            self.seek_to_index(len(self._ordered_samples) - 1)
            self.pause_playback()
            return

        idx = int(np.searchsorted(self._sample_times_s, self._playback_time_s, side="right")) - 1
        idx = max(0, min(len(self._ordered_samples) - 1, idx))
        if idx != self._playback_index:
            self.seek_to_index(idx, preserve_time=True)
        else:
            self._move_cursor_lines(self._playback_time_s)
            self._update_time_label(self._playback_time_s, idx)

    def _on_slider_changed(self, value: int) -> None:
        if self._syncing_cursor or not self._ordered_samples:
            return
        self.seek_to_index(value)

    def _on_cursor_dragged(self, line: pg.InfiniteLine) -> None:
        if self._syncing_cursor or len(self._sample_times_s) == 0:
            return
        self.pause_playback()
        self.seek_to_time(float(line.value()))

    def _move_cursor_lines(self, time_s: float) -> None:
        self._syncing_cursor = True
        try:
            for line in self._cursor_lines:
                line.setValue(time_s)
        finally:
            self._syncing_cursor = False

    def _update_time_label(self, time_s: float, idx: int) -> None:
        total_s = float(self._sample_times_s[-1]) if len(self._sample_times_s) else 0.0
        cur_m, cur_rem = divmod(max(0.0, time_s), 60.0)
        tot_m, tot_rem = divmod(max(0.0, total_s), 60.0)
        n = len(self._ordered_samples)
        self.time_label.setText(
            f"{int(cur_m):02d}:{cur_rem:04.1f} / {int(tot_m):02d}:{tot_rem:04.1f}  (#{idx + 1}/{n})"
        )

    def seek_to_time(self, time_s: float) -> None:
        """Snap playback cursor and live inspector to the sample nearest `time_s`."""
        if len(self._sample_times_s) == 0:
            return
        clamped = max(0.0, min(float(self._sample_times_s[-1]), time_s))
        idx = int(np.argmin(np.abs(self._sample_times_s - clamped)))
        self.seek_to_index(idx)

    def seek_to_index(self, idx: int, preserve_time: bool = False) -> None:
        """Move playback cursor, slider, and live inspector to sample index `idx`."""
        if not self._ordered_samples:
            return
        idx = max(0, min(len(self._ordered_samples) - 1, idx))
        self._playback_index = idx
        sample_t = float(self._sample_times_s[idx])
        if not preserve_time:
            self._playback_time_s = sample_t

        self._syncing_cursor = True
        try:
            self.timeline_slider.setValue(idx)
            for line in self._cursor_lines:
                line.setValue(self._playback_time_s)
        finally:
            self._syncing_cursor = False

        self._update_time_label(self._playback_time_s, idx)
        self._update_inspector_at(idx)

    def _update_inspector_at(self, idx: int) -> None:
        s = self._ordered_samples[idx]
        ex = self._ordered_extras[idx]

        prndl = _decode_prndl(ex)
        gear_txt = f"{s.gear_cmd}.ª" if s.gear_cmd is not None and s.gear_cmd > 0 else "--"
        self._insp_labels["prndl_gear"].setText(f"PRNDL: {prndl}  |  G: {gear_txt}")

        rpm_txt = f"{s.rpm:.0f}" if s.rpm is not None else "--"
        vss_txt = f"{s.vss_kmh:.1f}" if s.vss_kmh is not None else "--"
        self._insp_labels["rpm_vss"].setText(f"RPM: {rpm_txt}  |  VSS: {vss_txt} km/h")

        tps_txt = f"{s.tps_pct:.1f}%" if s.tps_pct is not None else "--"
        ld_txt = f"{s.load_pct:.1f}%" if s.load_pct is not None else "--"
        self._insp_labels["tps_load"].setText(f"TPS: {tps_txt}  |  Carga: {ld_txt}")

        tss_txt = f"{s.tss_rpm:.0f}" if s.tss_rpm is not None else "--"
        oss_txt = f"{s.oss_rpm:.0f}" if s.oss_rpm is not None else "--"
        self._insp_labels["tss_oss"].setText(f"TSS: {tss_txt}  |  OSS: {oss_txt} RPM")

        tcs_val = ex.get("tcs")
        tcs_txt = f"{tcs_val:.1f} RPM" if tcs_val is not None else "--"
        int_rat = ex.get("tss_oss_ratio")
        int_txt = f"{int_rat:.3f}" if int_rat is not None else "--"
        self._insp_labels["tcs_ratio"].setText(f"TCS: {tcs_txt}  |  TSS/OSS: {int_txt}")

        tft_txt = f"{s.tft_c:.1f}°C" if s.tft_c is not None else "--"
        tftv_val = ex.get("tft_v")
        tftv_txt = f" ({tftv_val:.2f}V)" if tftv_val is not None else ""
        ect_txt = f"{s.ect_c:.0f}°C" if s.ect_c is not None else "--"
        self._insp_labels["temps"].setText(f"TFT: {tft_txt}{tftv_txt}  |  ECT: {ect_txt}")

        epc_val = ex.get("tcm_aux_11c0")
        if epc_val is not None:
            epc_int = int(round(epc_val))
            epc_txt = f"{epc_int} (0x{epc_int:02X})"
        elif s.epc_kpa is not None:
            epc_txt = f"{s.epc_kpa:.0f} kPa"
        else:
            epc_txt = "--"
        vpwr_val = ex.get("tcm_vpwr")
        vpwr_txt = f"{vpwr_val:.2f}V" if vpwr_val is not None else "--"
        self._insp_labels["epc_vpwr"].setText(f"EPC: {epc_txt}  |  VPWR: {vpwr_txt}")

        rv_txt = f"{s.rpm_vss_ratio:.1f}" if s.rpm_vss_ratio is not None else "--"
        cr_val = ex.get("conv_ratio")
        cr_txt = f"{cr_val:.3f}" if cr_val is not None else "--"
        self._insp_labels["rpm_vss_rat"].setText(f"RPM/VSS: {rv_txt}  |  Conv: {cr_txt}")

        # Populate hidden / extra_json channels table for current sample
        ordered_keys = [k for k in _EXTRA_LABELS if k in ex] + sorted(
            k for k in ex if k not in _EXTRA_LABELS
        )
        self.hidden_table.setRowCount(len(ordered_keys))
        for row_i, key in enumerate(ordered_keys):
            val = ex[key]
            label, unit = _EXTRA_LABELS.get(key, (key, ""))
            if key == "tcm_tr_aux":
                code = int(round(val))
                val_txt = f"{_decode_prndl(ex)} ({code} / 0x{code:02X})"
            elif key in _HEX_CHANNEL_KEYS:
                code = int(round(val))
                val_txt = f"{code} (0x{code:X})"
            else:
                val_txt = f"{val:.3f} {unit}".strip() if unit else f"{val:.4f}"
            self.hidden_table.setItem(row_i, 0, QTableWidgetItem(label))
            self.hidden_table.setItem(row_i, 1, QTableWidgetItem(val_txt))

    def _populate_session_meta_box(self, analysis: SessionAnalysisResult) -> None:
        lines: list[str] = [
            f"Adaptador: {analysis.meta.adapter_info or 'N/D'}",
            f"Perfil: {analysis.meta.polling_profile} · Transporte: {analysis.meta.transport_type}",
        ]
        if analysis.meta.notes:
            try:
                meta_obj = json.loads(analysis.meta.notes)
                if isinstance(meta_obj, dict):
                    for k, v in meta_obj.items():
                        lines.append(f"{k}: {v}")
                else:
                    lines.append(analysis.meta.notes)
            except ValueError:
                lines.append(analysis.meta.notes)
        self.meta_box.setPlainText("\n".join(lines))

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
            self.pause_playback()
            self.center_plots_on(time_s, half_window_s=15.0)
            self.seek_to_time(time_s)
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
        self.pause_playback()
        for attr in ("_list_worker", "_load_worker", "_report_worker"):
            w = getattr(self, attr)
            if w is not None:
                if w.is_running():
                    w.wait(2500)
                w.deleteLater()
                setattr(self, attr, None)
