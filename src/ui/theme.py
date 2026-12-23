"""High-contrast dark Qt stylesheet and pyqtgraph palette for Ubuntu and Steam Deck (1280x800)."""

from __future__ import annotations

import pyqtgraph as pg

COLORS = {
    "bg": "#0B0F14",
    "surface": "#141B24",
    "surface_alt": "#1B2533",
    "border": "#2A394D",
    "text": "#F3F6FA",
    "text_muted": "#9BB0C9",
    "cyan": "#00E5FF",
    "green": "#22C55E",
    "amber": "#F59E0B",
    "red": "#EF4444",
    "red_hover": "#DC2626",
    "red_pressed": "#B91C1C",
    "violet": "#C084FC",
    "blue": "#3B82F6",
    "plot_bg": "#0E141D",
}

DARK_STYLESHEET = f"""
QMainWindow, QWidget {{
    background-color: {COLORS["bg"]};
    color: {COLORS["text"]};
    font-family: "Inter", "Ubuntu", "Noto Sans", "DejaVu Sans", sans-serif;
    font-size: 13px;
}}

QFrame#Card, QGroupBox {{
    background-color: {COLORS["surface"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 10px;
}}

QGroupBox {{
    margin-top: 10px;
    padding-top: 10px;
    font-weight: 700;
    color: {COLORS["text_muted"]};
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
}}

QLabel#KpiTitle {{
    color: {COLORS["text_muted"]};
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.6px;
}}

QLabel#KpiValue {{
    color: {COLORS["text"]};
    font-size: 26px;
    font-weight: 800;
}}

QLabel#GearValue {{
    color: {COLORS["amber"]};
    font-size: 38px;
    font-weight: 900;
}}

QLabel#StatusBadge {{
    background-color: {COLORS["surface_alt"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
    padding: 6px 10px;
    font-weight: 700;
}}

QPushButton {{
    background-color: {COLORS["surface_alt"]};
    color: {COLORS["text"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 10px;
    min-height: 56px;
    padding: 6px 14px;
    font-size: 14px;
    font-weight: 700;
}}

QPushButton:hover {{
    background-color: #243245;
    border-color: {COLORS["cyan"]};
}}

QPushButton:pressed {{
    background-color: #192433;
}}

QPushButton:disabled {{
    background-color: #11161E;
    color: #5C6B7E;
    border-color: #1D2633;
}}

QPushButton#PrimaryButton {{
    background-color: #14532D;
    border: 2px solid {COLORS["green"]};
    color: #FFFFFF;
}}

QPushButton#PrimaryButton:hover {{
    background-color: #166534;
}}

QPushButton#RecordActiveButton {{
    background-color: #7C2D12;
    border: 2px solid {COLORS["amber"]};
    color: #FFFFFF;
}}

QPushButton#FaultButton {{
    background-color: {COLORS["red"]};
    border: 3px solid #FCA5A5;
    color: #FFFFFF;
    min-height: 68px;
    font-size: 18px;
    font-weight: 900;
    letter-spacing: 0.8px;
}}

QPushButton#FaultButton:hover {{
    background-color: {COLORS["red_hover"]};
}}

QPushButton#FaultButton:pressed {{
    background-color: {COLORS["red_pressed"]};
}}

QPushButton#CompactButton {{
    min-height: 40px;
    padding: 4px 10px;
    font-size: 13px;
}}

QComboBox, QLineEdit, QDoubleSpinBox {{
    background-color: {COLORS["surface_alt"]};
    color: {COLORS["text"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
    min-height: 44px;
    padding: 4px 10px;
    font-size: 13px;
    font-weight: 600;
}}

QComboBox::drop-down {{
    border: none;
    width: 28px;
}}

QTabWidget::pane {{
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
    background-color: {COLORS["bg"]};
}}

QTabBar::tab {{
    background-color: {COLORS["surface"]};
    color: {COLORS["text_muted"]};
    border: 1px solid {COLORS["border"]};
    border-bottom: none;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    min-height: 44px;
    min-width: 170px;
    padding: 6px 16px;
    font-size: 14px;
    font-weight: 700;
}}

QTabBar::tab:selected {{
    background-color: {COLORS["surface_alt"]};
    color: {COLORS["cyan"]};
    border-color: {COLORS["cyan"]};
}}

QTableWidget {{
    background-color: {COLORS["plot_bg"]};
    alternate-background-color: {COLORS["surface"]};
    gridline-color: {COLORS["border"]};
    color: {COLORS["text"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
    font-size: 12px;
}}

QHeaderView::section {{
    background-color: {COLORS["surface_alt"]};
    color: {COLORS["text_muted"]};
    padding: 6px;
    border: none;
    border-bottom: 1px solid {COLORS["border"]};
    font-weight: 700;
}}

QStatusBar {{
    background-color: {COLORS["surface"]};
    color: {COLORS["text_muted"]};
    border-top: 1px solid {COLORS["border"]};
}}
"""


def configure_pyqtgraph_theme() -> None:
    """Configure pyqtgraph defaults for crisp high-contrast dark telemetry plots."""
    pg.setConfigOptions(
        background=COLORS["plot_bg"],
        foreground=COLORS["text"],
        antialias=False,  # Crisp high-FPS rendering on Steam Deck & Ubuntu laptops
    )
