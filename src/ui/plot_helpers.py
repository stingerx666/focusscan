"""Reusable high-contrast pyqtgraph dual-axis RPM / VSS plot widget for live & post-drive views."""

from __future__ import annotations

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt

from ui.theme import COLORS


class DualAxisRpmVssPlot(pg.PlotWidget):
    """Synchronized dual-Y-axis plot: true RPM on left axis (cyan), true VSS km/h on right (green).

    Avoids artificial scaling factors (like VSS×30 or Gear×500), prevents negative RPM Y-ranges,
    handles NaN gaps cleanly via `connect="finite"`, and displays commanded gear changes along
    the top edge without cluttering the RPM curve.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.showGrid(x=True, y=True, alpha=0.25)
        self.setClipToView(True)

        # Left Y-axis: Engine RPM (cyan)
        left_axis = self.getAxis("left")
        left_axis.setLabel("RPM", color=COLORS["cyan"])
        left_axis.setTextPen(pg.mkPen(COLORS["cyan"]))
        left_axis.setWidth(56)

        # Right Y-axis: Vehicle Speed in true km/h (green) via linked secondary ViewBox
        self.showAxis("right")
        right_axis = self.getAxis("right")
        right_axis.setLabel("VSS (km/h)", color=COLORS["green"])
        right_axis.setTextPen(pg.mkPen(COLORS["green"]))
        right_axis.setWidth(52)

        self.vss_viewbox = pg.ViewBox()
        self.plotItem.scene().addItem(self.vss_viewbox)
        right_axis.linkToView(self.vss_viewbox)
        self.vss_viewbox.setXLink(self.getViewBox())
        self.vss_viewbox.setMouseEnabled(x=True, y=False)
        self.getViewBox().sigResized.connect(self._sync_vss_viewbox)

        # Compact single-row horizontal legend at top-left
        self.legend = self.addLegend(
            offset=(8, 4),
            colCount=2,
            horSpacing=14,
            brush=pg.mkBrush(11, 15, 20, 185),
            pen=pg.mkPen(COLORS["border"], width=1),
        )

        # Primary RPM curve on left ViewBox
        self.curve_rpm = self.plot(
            pen=pg.mkPen(COLORS["cyan"], width=2.4),
            name="RPM (eje izq.)",
            connect="finite",
        )

        # Secondary VSS curve on right ViewBox (register dummy legend entry cleanly)
        self.curve_vss = pg.PlotDataItem(
            pen=pg.mkPen(COLORS["green"], width=2.0),
            connect="finite",
        )
        self.vss_viewbox.addItem(self.curve_vss)
        self.legend.addItem(self.curve_vss, "VSS km/h (eje der.)")

        # Gear transition markers rendered cleanly as subtle vertical ticks + top labels
        self._gear_items: list[object] = []
        self._gear_marker_signature: list[tuple[int, int]] = []

        # Default physical Y ranges (strictly non-negative!)
        self._rpm_y_max = 4500.0
        self._vss_y_max = 120.0
        self.setYRange(0.0, self._rpm_y_max, padding=0.0)
        self.vss_viewbox.setYRange(0.0, self._vss_y_max, padding=0.0)
        self._sync_vss_viewbox()

    def _sync_vss_viewbox(self) -> None:
        self.vss_viewbox.setGeometry(self.getViewBox().sceneBoundingRect())
        self.vss_viewbox.linkedViewChanged(self.getViewBox(), self.vss_viewbox.XAxis)

    def clear_curves(self) -> None:
        self.curve_rpm.setData([], [])
        self.curve_vss.setData([], [])
        self._clear_gear_markers()
        self._rpm_y_max = 4500.0
        self._vss_y_max = 120.0
        self.setYRange(0.0, self._rpm_y_max, padding=0.0)
        self.vss_viewbox.setYRange(0.0, self._vss_y_max, padding=0.0)

    def _clear_gear_markers(self) -> None:
        for item in self._gear_items:
            self.removeItem(item)
        self._gear_items.clear()
        self._gear_marker_signature.clear()

    def update_series(
        self,
        t: np.ndarray,
        rpm: np.ndarray,
        vss: np.ndarray,
        gear: np.ndarray | None = None,
        show_gear_markers: bool = True,
    ) -> None:
        """Update RPM (left axis), VSS (right axis), and clean gear-shift annotations."""
        self.curve_rpm.setData(t, rpm)
        self.curve_vss.setData(t, vss)

        # Compute clean non-negative Y ceilings with comfortable headroom
        finite_rpm = rpm[np.isfinite(rpm)] if rpm.size else np.array([])
        if finite_rpm.size:
            peak_rpm = float(np.max(finite_rpm))
            target_rpm_max = max(3500.0, np.ceil((peak_rpm * 1.15) / 500.0) * 500.0)
            if target_rpm_max != self._rpm_y_max:
                self._rpm_y_max = target_rpm_max
                self.setYRange(0.0, self._rpm_y_max, padding=0.0)

        finite_vss = vss[np.isfinite(vss)] if vss.size else np.array([])
        if finite_vss.size:
            peak_vss = float(np.max(finite_vss))
            target_vss_max = max(100.0, np.ceil((peak_vss * 1.18) / 20.0) * 20.0)
            if target_vss_max != self._vss_y_max:
                self._vss_y_max = target_vss_max
                self.vss_viewbox.setYRange(0.0, self._vss_y_max, padding=0.0)

        self._sync_vss_viewbox()

        if show_gear_markers and gear is not None and t.size and gear.size:
            self._update_gear_markers(t, gear)

    def _update_gear_markers(self, t: np.ndarray, gear: np.ndarray) -> None:
        """Place subtle amber gear-transition badges (1.ª..4.ª) only when transitions change."""
        n = min(t.size, gear.size)
        if n == 0:
            if self._gear_items:
                self._clear_gear_markers()
            return

        t_slice = t[:n]
        g_slice = gear[:n]
        valid_mask = np.isfinite(g_slice)
        if not np.any(valid_mask):
            if self._gear_items:
                self._clear_gear_markers()
            return

        t_valid = t_slice[valid_mask]
        g_int = np.rint(g_slice[valid_mask]).astype(np.int32)
        pos_mask = g_int > 0
        if not np.any(pos_mask):
            if self._gear_items:
                self._clear_gear_markers()
            return

        t_pos = t_valid[pos_mask]
        g_pos = g_int[pos_mask]
        change_indices = np.flatnonzero(np.diff(g_pos) != 0) + 1
        candidate_indices = np.concatenate(([0], change_indices))

        transitions: list[tuple[float, int]] = []
        signature: list[tuple[int, int]] = []
        last_t = -999.0
        for idx in candidate_indices:
            ts = float(t_pos[idx])
            gear_num = int(g_pos[idx])
            if (ts - last_t) < 0.4:
                continue
            transitions.append((ts, gear_num))
            signature.append((int(round(ts * 100.0)), gear_num))
            last_t = ts

        if signature == self._gear_marker_signature:
            return

        self._clear_gear_markers()
        self._gear_marker_signature = signature
        for ts, gear_num in transitions:
            line = pg.InfiniteLine(
                pos=ts,
                angle=90,
                pen=pg.mkPen(COLORS["amber"], width=1, style=Qt.PenStyle.DotLine),
                label=f"{gear_num}.ª",
                labelOpts={
                    "position": 0.10,
                    "color": COLORS["amber"],
                    "fill": pg.mkBrush(11, 15, 20, 200),
                },
            )
            self.addItem(line)
            self._gear_items.append(line)
