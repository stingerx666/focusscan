"""Milestone 3 pytest-qt GUI tests (headless via QT_QPA_PLATFORM=offscreen)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from config import load_pid_config
from main import build_parser
from models import EventSource, EventType, TelemetrySample
from storage.parquet_export import load_session_from_parquet
from storage.reader import StorageReader
from ui.main_window import MainWindow
from ui.telemetry_view import TelemetryRingBuffer


def test_cli_parser_flags() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["--mock", "--scenario", "slip_3_loss_4", "--steamdeck", "--no-gamepad"]
    )
    assert args.mock is True
    assert args.scenario == "slip_3_loss_4"
    assert args.steamdeck is True
    assert args.no_gamepad is True


def test_telemetry_ring_buffer_wraparound() -> None:
    buf = TelemetryRingBuffer(capacity=4)
    for i in range(6):
        buf.append(
            TelemetrySample(
                session_id="s1",
                ts_mono_ms=1000 + i * 100,
                ts_utc_ms=2000 + i * 100,
                rpm=1000.0 + i * 100.0,
                vss_kmh=50.0,
                gear_cmd=3,
                rpm_vss_ratio=(1000.0 + i * 100.0) / 50.0,
                tft_c=85.0,
                ect_c=90.0,
            )
        )
    arr = buf.arrays()
    assert len(arr["t"]) == 4
    assert list(arr["rpm"]) == [1200.0, 1300.0, 1400.0, 1500.0]


def test_dual_axis_rpm_vss_plot_ranges_and_gear_markers(qtbot) -> None:
    import numpy as np

    from ui.plot_helpers import DualAxisRpmVssPlot

    plot = DualAxisRpmVssPlot()
    qtbot.addWidget(plot)
    plot.show()
    qtbot.waitExposed(plot)

    t = np.array([0.0, 1.0, 2.0, 3.0, 4.0])
    rpm = np.array([850.0, 2400.0, np.nan, 3100.0, 3800.0])
    vss = np.array([10.0, 30.0, 50.0, 70.0, 92.0])
    gear = np.array([1.0, 2.0, 3.0, 3.0, 4.0])
    plot.update_series(t, rpm, vss, gear)

    y_rpm_min, y_rpm_max = plot.viewRange()[1]
    y_vss_min, y_vss_max = plot.vss_viewbox.viewRange()[1]
    assert y_rpm_min >= -1.0
    assert y_rpm_max >= 4000.0
    assert y_vss_min >= -1.0
    assert y_vss_max >= 100.0
    assert len(plot._gear_items) == 4
    plot.close()


def test_steamdeck_1280x800_layout_and_touch_controls(qtbot, tmp_path: Path) -> None:
    cfg = load_pid_config()
    window = MainWindow(
        config=cfg,
        default_mock=True,
        default_scenario="slip_3_loss_4",
        steamdeck_mode=True,
        db_path=tmp_path / "deck.sqlite",
        exports_dir=tmp_path / "exports",
        enable_gamepad=False,
        mock_latency_ms=0.0,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    assert window.width() == 1280
    assert window.height() == 800
    assert window.controls.auto_status_badge.isVisible()
    assert window.controls.fault_button.objectName() == "CompactButton"
    assert window.controls.connect_button.height() >= 56
    assert window.controls.record_button.height() >= 56
    assert window.controls.export_button.height() >= 56
    assert window.tabs.count() == 2

    window.close()


def test_gui_end_to_end_mock_recording_fault_button_space_and_parquet(
    qtbot,
    tmp_path: Path,
) -> None:
    cfg = load_pid_config()
    db_path = tmp_path / "gui_e2e.sqlite"
    exports_dir = tmp_path / "exports"

    window = MainWindow(
        config=cfg,
        default_mock=True,
        default_scenario="slip_3_loss_4",
        steamdeck_mode=True,
        db_path=db_path,
        exports_dir=exports_dir,
        enable_gamepad=False,
        mock_latency_ms=1.0,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    # Acquisition worker must run on a separate thread from Qt main thread
    app = QApplication.instance()
    assert app is not None
    assert window.worker.isRunning()
    assert window.worker._loop is not None

    # 1. Connect Mock transport via button
    with qtbot.waitSignal(window.worker.connection_changed, timeout=4000) as conn_sig:
        qtbot.mouseClick(window.controls.connect_button, Qt.MouseButton.LeftButton)
    assert conn_sig.args[0] is True
    assert window.controls.record_button.isEnabled()

    # 2. Start recording via button
    with qtbot.waitSignal(window.worker.session_started, timeout=5000) as start_sig:
        qtbot.mouseClick(window.controls.record_button, Qt.MouseButton.LeftButton)
    meta, detected_ecu, _initial_dtcs = start_sig.args
    assert detected_ecu.trans_tx == "7E1"
    assert window.controls.fault_button.isEnabled()

    # 3. Wait for live throttled telemetry batch & verify KPIs/curves update
    with qtbot.waitSignal(window.worker.samples_batch_ready, timeout=4000):
        pass
    assert window.telemetry_view.kpi_rpm.value_label.text() != "--"
    assert len(window.telemetry_view.buffer.arrays()["t"]) >= 1

    # 4. Jump simulator to 4th-gear loss so DTCs P0733/P0734/P0750 are active
    window.worker.mock_jump_to_fault("loss_4")
    with qtbot.waitSignal(window.worker.samples_batch_ready, timeout=4000):
        pass

    # 5. Trigger optional co-pilot manual marker + DTC snapshot via compact button
    lines_before = len(window.telemetry_view._fault_lines)
    with qtbot.waitSignal(window.worker.dtc_snapshot_ready, timeout=5000) as dtc_sig:
        qtbot.mouseClick(window.controls.fault_button, Qt.MouseButton.LeftButton)
    trigger, dtc_records = dtc_sig.args
    assert trigger in ("manual_fault", "auto_anomaly")
    assert {"P0733", "P0734", "P0750"} <= {d.code for d in dtc_records}
    assert window.telemetry_view.dtc_table.rowCount() >= 3
    assert len(window.telemetry_view._fault_lines) >= lines_before + 3

    # 6. Trigger co-pilot marker via Spacebar shortcut
    lines_before_space = len(window.telemetry_view._fault_lines)
    with qtbot.waitSignal(window.worker.event_recorded, timeout=5000) as space_ev_sig:
        window.space_shortcut.activated.emit()
    assert space_ev_sig.args[0].source in (EventSource.KEYBOARD_SPACE, EventSource.AUTO_DETECTOR)
    assert space_ev_sig.args[0].event_type in (EventType.MANUAL_FAULT, EventType.AUTO_ANOMALY)
    assert len(window.telemetry_view._fault_lines) >= lines_before_space + 3

    # 7. Quick TFT unit toggle °C -> °F updates KPI immediately
    idx_f = window.telemetry_view.tft_unit_combo.findData("F")
    window.telemetry_view.tft_unit_combo.setCurrentIndex(idx_f)
    assert "°F" in window.telemetry_view.kpi_tft.value_label.text()

    # 8. Stop recording
    with qtbot.waitSignal(window.worker.session_stopped, timeout=5000) as stop_sig:
        qtbot.mouseClick(window.controls.record_button, Qt.MouseButton.LeftButton)
    stopped_sid, _end_dtcs = stop_sig.args
    assert stopped_sid == meta.session_id

    # 9. Export to Apache Parquet off the Qt thread
    with qtbot.waitSignal(window.parquet_exported, timeout=5000) as pq_sig:
        qtbot.mouseClick(window.controls.export_button, Qt.MouseButton.LeftButton)
    pq_res = pq_sig.args[0]
    assert pq_res.samples_path.is_file()
    assert list(exports_dir.glob("*.csv")) == []

    # 10. Verify SQLite WAL & Parquet parity
    with StorageReader(db_path) as reader:
        assert reader.get_journal_mode() == "wal"
        sql_samples = reader.get_samples(meta.session_id)
        sql_events = reader.get_events(meta.session_id)
        sql_dtcs = reader.get_dtcs(meta.session_id)

    assert len(sql_samples) >= 2
    manual_sources = {e.source for e in sql_events if e.event_type == EventType.MANUAL_FAULT}
    assert {EventSource.TOUCH, EventSource.KEYBOARD_SPACE} <= manual_sources
    assert {"P0733", "P0734", "P0750"} <= {d.code for d in sql_dtcs}

    pq_meta, pq_samples, pq_events, pq_dtcs = load_session_from_parquet(pq_res.samples_path)
    assert pq_meta.session_id == meta.session_id
    assert len(pq_samples) == len(sql_samples)
    assert len(pq_events) == len(sql_events)
    assert len(pq_dtcs) == len(sql_dtcs)

    window.close()


def test_gui_on_demand_transmission_dtc_scan_while_parked_and_filter(
    qtbot,
    tmp_path: Path,
) -> None:
    from models import DtcRecord, DtcTrigger

    cfg = load_pid_config()
    window = MainWindow(
        config=cfg,
        default_mock=True,
        default_scenario="slip_3_loss_4",
        steamdeck_mode=True,
        db_path=tmp_path / "parked_dtc.sqlite",
        exports_dir=tmp_path / "exports",
        enable_gamepad=False,
        mock_latency_ms=0.0,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    assert not window.telemetry_view.read_trans_dtcs_button.isEnabled()

    # Connect without starting a recording (parked vehicle)
    with qtbot.waitSignal(window.worker.connection_changed, timeout=4000):
        qtbot.mouseClick(window.controls.connect_button, Qt.MouseButton.LeftButton)
    assert window.telemetry_view.read_trans_dtcs_button.isEnabled()

    # Jump mock to 4th-gear loss so transmission DTCs exist, then click "Leer DTCs 4F27E"
    window.worker.mock_jump_to_fault("loss_4")
    with qtbot.waitSignal(window.worker.transmission_dtc_scan_completed, timeout=5000) as scan_sig:
        qtbot.mouseClick(window.telemetry_view.read_trans_dtcs_button, Qt.MouseButton.LeftButton)

    scan_res = scan_sig.args[0]
    assert {"P0733", "P0734", "P0750"} <= {r.code for r in scan_res.transmission_records}
    rows_before = window.telemetry_view.dtc_table.rowCount()
    assert rows_before >= 3

    # Engine-only PCM code (P0300) is hidden while "Solo 4F27E" is checked, shown when unchecked
    engine_dtc = DtcRecord(
        session_id="manual_scan",
        ts_mono_ms=1000,
        ts_utc_ms=2000,
        trigger=DtcTrigger.MANUAL_SCAN,
        ecu_address="7E0",
        service="03",
        code="P0300",
        description="Falla de encendido aleatoria",
    )
    window.telemetry_view.add_dtc_records("manual_scan", [engine_dtc])
    assert window.telemetry_view.dtc_table.rowCount() == rows_before

    window.telemetry_view.trans_only_checkbox.setChecked(False)
    assert window.telemetry_view.dtc_table.rowCount() == rows_before + 1

    window.close()
