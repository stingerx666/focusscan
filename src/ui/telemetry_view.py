"""Real-time telemetry dashboard with KPI cards, pyqtgraph plots, and live DTC table."""

from __future__ import annotations

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import FocusScanConfig
from models import DtcRecord, EventType, SessionEvent, TelemetrySample
from obd.dtc import TransmissionDtcScanResult, is_transmission_dtc
from obd.scheduler import SchedulerMetrics
from ui.plot_helpers import DualAxisRpmVssPlot
from ui.theme import COLORS


class _KpiCard(QFrame):
    """Compact high-contrast numeric KPI card readable while driving."""

    def __init__(
        self,
        title: str,
        initial: str = "--",
        accent: str = COLORS["text"],
        is_gear: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(2)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("KpiTitle")
        self.value_label = QLabel(initial)
        self.value_label.setObjectName("GearValue" if is_gear else "KpiValue")
        self.value_label.setStyleSheet(f"color: {accent};")
        self.value_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)

    def set_value(self, text: str, color: str | None = None) -> None:
        self.value_label.setText(text)
        if color is not None:
            self.value_label.setStyleSheet(f"color: {color};")


class TelemetryRingBuffer:
    """Fixed-capacity numpy ring buffer for zero-reallocation real-time pyqtgraph plotting."""

    def __init__(self, capacity: int = 1200) -> None:
        self.capacity = capacity
        self._t = np.zeros(capacity, dtype=np.float64)
        self._rpm = np.full(capacity, np.nan, dtype=np.float64)
        self._vss = np.full(capacity, np.nan, dtype=np.float64)
        self._tps = np.full(capacity, np.nan, dtype=np.float64)
        self._gear = np.full(capacity, np.nan, dtype=np.float64)
        self._ratio = np.full(capacity, np.nan, dtype=np.float64)
        self._tft = np.full(capacity, np.nan, dtype=np.float64)
        self._ect = np.full(capacity, np.nan, dtype=np.float64)
        self._count = 0
        self._head = 0
        self._t0_mono_ms: int | None = None

    def clear(self) -> None:
        self._count = 0
        self._head = 0
        self._t0_mono_ms = None

    def relative_time_s(self, ts_mono_ms: int) -> float:
        if self._t0_mono_ms is None:
            self._t0_mono_ms = ts_mono_ms
        return max(0.0, (ts_mono_ms - self._t0_mono_ms) / 1000.0)

    def append(self, sample: TelemetrySample) -> float:
        t_s = self.relative_time_s(sample.ts_mono_ms)
        idx = self._head
        self._t[idx] = t_s
        self._rpm[idx] = sample.rpm if sample.rpm is not None else np.nan
        self._vss[idx] = sample.vss_kmh if sample.vss_kmh is not None else np.nan
        self._tps[idx] = sample.tps_pct if sample.tps_pct is not None else np.nan
        self._gear[idx] = float(sample.gear_cmd) if sample.gear_cmd is not None else np.nan
        self._ratio[idx] = sample.rpm_vss_ratio if sample.rpm_vss_ratio is not None else np.nan
        self._tft[idx] = sample.tft_c if sample.tft_c is not None else np.nan
        self._ect[idx] = sample.ect_c if sample.ect_c is not None else np.nan

        self._head = (idx + 1) % self.capacity
        if self._count < self.capacity:
            self._count += 1
        return t_s

    def _ordered(self, arr: np.ndarray) -> np.ndarray:
        if self._count < self.capacity:
            return arr[: self._count]
        return np.concatenate((arr[self._head :], arr[: self._head]))

    def arrays(self) -> dict[str, np.ndarray]:
        return {
            "t": self._ordered(self._t),
            "rpm": self._ordered(self._rpm),
            "vss": self._ordered(self._vss),
            "tps": self._ordered(self._tps),
            "gear": self._ordered(self._gear),
            "ratio": self._ordered(self._ratio),
            "tft": self._ordered(self._tft),
            "ect": self._ordered(self._ect),
        }


class TelemetryView(QWidget):
    """Live telemetry dashboard: KPI cards, 3 synchronized pyqtgraph plots, DTC panel, TFT cal."""

    read_trans_dtcs_requested = Signal()

    def __init__(self, config: FocusScanConfig, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.buffer = TelemetryRingBuffer(capacity=1200)
        self._fault_lines: list[pg.InfiniteLine] = []
        self._dtc_keys_seen: set[tuple[str, str, str, str, int | None]] = set()
        self._all_dtc_records: list[tuple[str, DtcRecord]] = []
        self._last_tft_c: float | None = None
        self._base_tft_offset_c: float = float(config.tft_calibration.offset_c)
        self._display_tft_offset_c: float = self._base_tft_offset_c
        self._display_tft_unit: str = config.tft_calibration.output_unit.upper()
        self._event_count: int = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # 1. Top KPI strip
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)

        self.kpi_gear = _KpiCard("MARCHA", "--", COLORS["amber"], is_gear=True)
        self.kpi_rpm = _KpiCard("RPM", "--", COLORS["cyan"])
        self.kpi_vss = _KpiCard("VSS (km/h)", "--", COLORS["green"])
        self.kpi_ratio = _KpiCard("RPM / VSS", "--", COLORS["violet"])
        self.kpi_tft = _KpiCard("TFT", "--", COLORS["amber"])
        self.kpi_tps_load = _KpiCard("TPS / CARGA", "--", COLORS["text"])
        self.kpi_hz = _KpiCard("FREC. REAL", "0.0 Hz", COLORS["cyan"])

        for card in (
            self.kpi_gear,
            self.kpi_rpm,
            self.kpi_vss,
            self.kpi_ratio,
            self.kpi_tft,
            self.kpi_tps_load,
            self.kpi_hz,
        ):
            kpi_row.addWidget(card)
        root.addLayout(kpi_row)

        # 2. Main split: real-time plots (left) + DTC & TFT calibration panel (right)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(6)

        plots_container = QWidget()
        plots_layout = QVBoxLayout(plots_container)
        plots_layout.setContentsMargins(0, 0, 0, 0)
        plots_layout.setSpacing(6)

        # Plot 1: True dual-axis RPM (left, cyan) + VSS km/h (right, green) + gear shift markers
        self.plot_rpm_vss = DualAxisRpmVssPlot()
        self.curve_rpm = self.plot_rpm_vss.curve_rpm
        self.curve_vss = self.plot_rpm_vss.curve_vss
        plots_layout.addWidget(self.plot_rpm_vss, stretch=4)

        # Plot 2: RPM/VSS Ratio + 4F27E gear reference bands + TPS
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
            pen=pg.mkPen(COLORS["amber"], width=1.8), name="TPS (%)", connect="finite"
        )
        self._add_gear_ratio_reference_lines()
        plots_layout.addWidget(self.plot_ratio, stretch=3)

        # Plot 3: TFT & ECT thermal trend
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

        splitter.addWidget(plots_container)

        # Right panel: DTC table + Quick TFT Calibration
        side_panel = QWidget()
        side_layout = QVBoxLayout(side_panel)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(8)

        # Quick TFT calibration group
        tft_group = QGroupBox("Calibración TFT rápida")
        tft_row = QHBoxLayout(tft_group)
        tft_row.setSpacing(6)
        self.tft_unit_combo = QComboBox()
        self.tft_unit_combo.addItem("°C", "C")
        self.tft_unit_combo.addItem("°F", "F")
        unit_idx = self.tft_unit_combo.findData(self.config.tft_calibration.output_unit.upper())
        if unit_idx >= 0:
            self.tft_unit_combo.setCurrentIndex(unit_idx)
        self.tft_unit_combo.currentIndexChanged.connect(self._on_tft_cal_changed)

        self.tft_offset_spin = QDoubleSpinBox()
        self.tft_offset_spin.setRange(-25.0, 25.0)
        self.tft_offset_spin.setSingleStep(0.5)
        self.tft_offset_spin.setSuffix(" °C")
        self.tft_offset_spin.setValue(self.config.tft_calibration.offset_c)
        self.tft_offset_spin.valueChanged.connect(self._on_tft_cal_changed)

        tft_row.addWidget(QLabel("Unidad:"))
        tft_row.addWidget(self.tft_unit_combo)
        tft_row.addWidget(QLabel("Offset:"))
        tft_row.addWidget(self.tft_offset_spin)
        side_layout.addWidget(tft_group)

        # DTC snapshot table group
        dtc_group = QGroupBox("DTCs Transmisión (03/07/0A/UDS/KWP)")
        dtc_layout = QVBoxLayout(dtc_group)
        dtc_layout.setSpacing(6)

        dtc_actions = QHBoxLayout()
        dtc_actions.setSpacing(6)
        self.read_trans_dtcs_button = QPushButton("Leer DTCs 4F27E")
        self.read_trans_dtcs_button.setObjectName("CompactButton")
        self.read_trans_dtcs_button.setEnabled(False)
        self.read_trans_dtcs_button.setToolTip(
            "Lee DTCs almacenados, pendientes, permanentes, UDS (19 02) y Ford KWP (18 00) "
            "en TCM 7E1 y PCM 7E0"
        )
        self.read_trans_dtcs_button.clicked.connect(self.read_trans_dtcs_requested)
        dtc_actions.addWidget(self.read_trans_dtcs_button, stretch=1)

        self.trans_only_checkbox = QCheckBox("Solo 4F27E")
        self.trans_only_checkbox.setChecked(True)
        self.trans_only_checkbox.setToolTip(
            "Filtrar códigos de transmisión (TCM 7E1, P07xx/P08xx/P17xx, U0101)"
        )
        self.trans_only_checkbox.toggled.connect(self._rebuild_dtc_table)
        dtc_actions.addWidget(self.trans_only_checkbox)
        dtc_layout.addLayout(dtc_actions)

        self.events_summary_label = QLabel("Marcadores de falla: 0  |  DTCs: 0")
        self.events_summary_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-weight: 700;")
        dtc_layout.addWidget(self.events_summary_label)

        self.dtc_table = QTableWidget(0, 4)
        self.dtc_table.setHorizontalHeaderLabels(["Código", "ECU", "Serv.", "Descripción"])
        self.dtc_table.setAlternatingRowColors(True)
        self.dtc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.dtc_table.verticalHeader().setVisible(False)
        hdr = self.dtc_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        dtc_layout.addWidget(self.dtc_table)
        side_layout.addWidget(dtc_group, stretch=1)

        splitter.addWidget(side_panel)
        splitter.setStretchFactor(0, 72)
        splitter.setStretchFactor(1, 28)
        root.addWidget(splitter, stretch=1)

    def _add_gear_ratio_reference_lines(self) -> None:
        gear_colors = {1: "#64748B", 2: "#38BDF8", 3: "#F59E0B", 4: "#22C55E"}
        for gear in (1, 2, 3, 4):
            nominal = self.config.vehicle.expected_rpm_per_kmh(gear)
            if nominal is None:
                continue
            line = pg.InfiniteLine(
                pos=nominal,
                angle=0,
                pen=pg.mkPen(gear_colors[gear], width=1, style=Qt.PenStyle.DotLine),
                label=f"{gear}.ª ({nominal:.0f})",
                labelOpts={"position": 0.96, "color": gear_colors[gear]},
            )
            self.plot_ratio.addItem(line)

    def _tft_display_delta_c(self) -> float:
        return self._display_tft_offset_c - self._base_tft_offset_c

    def _redraw_temp_curves(self, arr: dict[str, np.ndarray] | None = None) -> None:
        data = arr if arr is not None else self.buffer.arrays()
        t = data["t"]
        if not t.size:
            return
        tft_adj = data["tft"] + self._tft_display_delta_c()
        ect = data["ect"]
        if self._display_tft_unit == "F":
            self.curve_tft.setData(t, tft_adj * 9.0 / 5.0 + 32.0)
            self.curve_ect.setData(t, ect * 9.0 / 5.0 + 32.0)
        else:
            self.curve_tft.setData(t, tft_adj)
            self.curve_ect.setData(t, ect)

    def _on_tft_cal_changed(self) -> None:
        """Apply TFT unit/offset for UI display only (never mutates SQLite/worker config)."""
        self._display_tft_unit = str(self.tft_unit_combo.currentData()).upper()
        self._display_tft_offset_c = float(self.tft_offset_spin.value())
        if self._last_tft_c is not None:
            self._update_tft_kpi(self._last_tft_c)
        unit_sym = "°F" if self._display_tft_unit == "F" else "°C"
        self.plot_temps.setLabel("left", f"Temp ({unit_sym})")
        self._redraw_temp_curves()

    def _update_tft_kpi(self, tft_c: float) -> None:
        adj_c = tft_c + self._tft_display_delta_c()
        if self._display_tft_unit == "F":
            val, unit = adj_c * 9.0 / 5.0 + 32.0, "°F"
        else:
            val, unit = adj_c, "°C"
        color = COLORS["green"]
        if adj_c >= 105.0:
            color = COLORS["red"]
        elif adj_c >= 92.0:
            color = COLORS["amber"]
        self.kpi_tft.set_value(f"{val:.1f} {unit}", color)

    def reset_session(self) -> None:
        """Clear live buffers, fault marker lines, and DTC table for a fresh recording."""
        self.buffer.clear()
        self._dtc_keys_seen.clear()
        self._all_dtc_records.clear()
        self._last_tft_c = None
        self._event_count = 0
        self.dtc_table.setRowCount(0)
        self.events_summary_label.setText("Marcadores de falla: 0  |  DTCs: 0")

        for line in self._fault_lines:
            for plot in (self.plot_rpm_vss, self.plot_ratio, self.plot_temps):
                plot.removeItem(line)
        self._fault_lines.clear()

        self.plot_rpm_vss.clear_curves()
        for curve in (
            self.curve_ratio,
            self.curve_tps,
            self.curve_tft,
            self.curve_ect,
        ):
            curve.setData([], [])
        self.plot_rpm_vss.setXRange(0.0, 10.0, padding=0.02)
        self.plot_ratio.enableAutoRange(axis="y", enable=True)
        self.plot_temps.enableAutoRange(axis="y", enable=True)

    def ingest_samples(self, samples: list[TelemetrySample], metrics: SchedulerMetrics) -> None:
        """Append batched samples from AcquisitionWorker and refresh KPIs + plots."""
        if not samples:
            return
        for s in samples:
            self.buffer.append(s)

        latest = samples[-1]
        self.kpi_gear.set_value(
            str(latest.gear_cmd) if latest.gear_cmd not in (None, 0) else "N/P",
            COLORS["amber"],
        )
        self.kpi_rpm.set_value(f"{latest.rpm:.0f}" if latest.rpm is not None else "--")
        self.kpi_vss.set_value(f"{latest.vss_kmh:.0f}" if latest.vss_kmh is not None else "--")

        if latest.rpm_vss_ratio is not None:
            ratio_color = COLORS["violet"]
            if latest.gear_cmd in (3, 4):
                nominal = self.config.vehicle.expected_rpm_per_kmh(latest.gear_cmd)
                if nominal is not None and latest.rpm_vss_ratio > nominal * 1.22:
                    ratio_color = COLORS["red"]
            self.kpi_ratio.set_value(f"{latest.rpm_vss_ratio:.1f}", ratio_color)
        else:
            self.kpi_ratio.set_value("--", COLORS["violet"])

        if latest.tft_c is not None:
            self._last_tft_c = latest.tft_c
            self._update_tft_kpi(latest.tft_c)
        else:
            self.kpi_tft.set_value("--", COLORS["amber"])

        tps_str = f"{latest.tps_pct:.0f}%" if latest.tps_pct is not None else "--"
        load_str = f"{latest.load_pct:.0f}%" if latest.load_pct is not None else "--"
        self.kpi_tps_load.set_value(f"{tps_str} / {load_str}")
        self.kpi_hz.set_value(f"{metrics.effective_hz:.1f} Hz")

        # Update pyqtgraph curves from ring buffer
        arr = self.buffer.arrays()
        t = arr["t"]
        self.plot_rpm_vss.update_series(t, arr["rpm"], arr["vss"], arr["gear"])
        self.curve_ratio.setData(t, arr["ratio"])
        self.curve_tps.setData(t, arr["tps"])
        self._redraw_temp_curves(arr)

        # Smooth live sliding X-window (last 60s) keeping RPM & linked plots framed cleanly
        if t.size:
            t_end = float(t[-1])
            t_start = max(0.0, t_end - 60.0)
            x_max = max(t_start + 10.0, t_end + 0.5)
            self.plot_rpm_vss.setXRange(t_start, x_max, padding=0.01)
            self.plot_rpm_vss._sync_vss_viewbox()

    def add_event_marker(self, event: SessionEvent) -> None:
        """Draw synchronized vertical marker on all plots on automatic or co-pilot fault events."""
        if event.event_type not in (EventType.MANUAL_FAULT, EventType.AUTO_ANOMALY):
            return
        self._event_count += 1
        t_s = self.buffer.relative_time_s(event.ts_mono_ms)
        pen = pg.mkPen(COLORS["red"], width=2, style=Qt.PenStyle.DashLine)
        for plot in (self.plot_rpm_vss, self.plot_ratio, self.plot_temps):
            line = pg.InfiniteLine(pos=t_s, angle=90, pen=pen)
            plot.addItem(line)
            self._fault_lines.append(line)
        self._refresh_summary_label()

    def set_dtc_scan_enabled(self, enabled: bool) -> None:
        self.read_trans_dtcs_button.setEnabled(enabled)

    def add_dtc_records(self, trigger: str, records: list[DtcRecord]) -> None:
        """Append newly captured DTCs (including status-byte escalations) into live table."""
        added = False
        for rec in records:
            dedup_key = (trigger, rec.ecu_address, rec.service, rec.code, rec.status_byte)
            if dedup_key in self._dtc_keys_seen:
                continue
            self._dtc_keys_seen.add(dedup_key)
            self._all_dtc_records.append((trigger, rec))
            added = True

        if added:
            self._rebuild_dtc_table()
        else:
            self._refresh_summary_label()

    def _rebuild_dtc_table(self) -> None:
        trans_only = self.trans_only_checkbox.isChecked()
        self.dtc_table.setRowCount(0)
        for _trigger, rec in self._all_dtc_records:
            if trans_only and not is_transmission_dtc(rec.code, rec.ecu_address):
                continue
            row = self.dtc_table.rowCount()
            self.dtc_table.insertRow(row)
            code_item = QTableWidgetItem(rec.code)
            color = (
                COLORS["red"] if is_transmission_dtc(rec.code, rec.ecu_address) else COLORS["amber"]
            )
            code_item.setForeground(pg.mkColor(color))
            ecu_item = QTableWidgetItem(rec.ecu_address)
            svc_item = QTableWidgetItem(rec.service)
            desc_item = QTableWidgetItem(rec.description)

            self.dtc_table.setItem(row, 0, code_item)
            self.dtc_table.setItem(row, 1, ecu_item)
            self.dtc_table.setItem(row, 2, svc_item)
            self.dtc_table.setItem(row, 3, desc_item)

        self._refresh_summary_label()

    def show_scan_summary(self, result: TransmissionDtcScanResult) -> None:
        """Display explicit scan feedback (distinguishing clean 0-DTC from ECU non-response)."""
        ecus_txt = "/".join(result.ecus_scanned)
        if not result.communication_ok:
            self.events_summary_label.setText(
                f"Sin respuesta de {ecus_txt} — verifica encendido ON / adaptador"
            )
            self.events_summary_label.setStyleSheet(f"color: {COLORS['amber']}; font-weight: 700;")
            return

        trans_cnt = len(result.transmission_records)
        total_cnt = len(result.all_records)
        if trans_cnt == 0 and total_cnt == 0:
            self.events_summary_label.setText(
                f"Escaneo {ecus_txt}: sin DTCs activos  |  Marcas: {self._event_count}"
            )
            self.events_summary_label.setStyleSheet(f"color: {COLORS['green']}; font-weight: 700;")
        else:
            self.events_summary_label.setText(
                f"Marcas: {self._event_count}  |  4F27E: {trans_cnt} (Total: {total_cnt})"
            )
            self.events_summary_label.setStyleSheet(f"color: {COLORS['red']}; font-weight: 700;")

    def _refresh_summary_label(self) -> None:
        self.events_summary_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-weight: 700;")
        self.events_summary_label.setText(
            f"Marcadores de falla: {self._event_count}  |  DTCs: {self.dtc_table.rowCount()}"
        )
