"""Milestone 4 E2E + pytest-qt integration tests for post-drive AnalysisView (SQLite & Parquet)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt

from config import load_pid_config
from models import EventSource
from obd.elm327 import Elm327Client
from obd.scheduler import PollingScheduler
from storage.parquet_export import export_session_to_parquet
from storage.writer import StorageWriter
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig
from ui.main_window import MainWindow


async def _record_simulated_fault_drive(db_path: Path, export_dir: Path) -> tuple[str, Path]:
    """Generate a real SQLite WAL + Parquet drive session with 3rd-slip & 4th-loss via Scheduler."""
    cfg = load_pid_config()
    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            manual_clock=True,
            initial_time_s=0.0,
        )
    )
    session_id = "m4_drive_001"

    async with mock:
        client = Elm327Client(mock)
        scheduler = PollingScheduler(
            client=client,
            config=cfg,
            writer=None,
            profile_key="diag_3_4_max_hz",
        )
        start_res = await scheduler.prepare_session(session_id=session_id)
        base_mono = start_res.meta.started_at_mono_ms
        base_utc = start_res.meta.started_at_utc_ms

        with StorageWriter(db_path, batch_size=20, flush_interval_s=0.05) as writer:
            writer.start_session(start_res.meta)

            # Poll across simulated driving timeline (2s -> 37s, 1-second steps)
            for t_s in range(2, 38, 1):
                mock.set_time(float(t_s))
                sample = await scheduler.poll_once(force_low_priority=(t_s % 3 == 0))
                sample.ts_mono_ms = base_mono + t_s * 1000
                sample.ts_utc_ms = base_utc + t_s * 1000
                writer.enqueue_sample(sample)

                if t_s == 24:
                    ev, dtcs = await scheduler.trigger_fault_snapshot(
                        label="Patinamiento en 3a",
                        source=EventSource.TOUCH,
                    )
                    ev.ts_mono_ms = base_mono + t_s * 1000 + 50
                    ev.ts_utc_ms = base_utc + t_s * 1000 + 50
                    for d in dtcs:
                        d.ts_mono_ms = base_mono + t_s * 1000 + 80
                        d.ts_utc_ms = base_utc + t_s * 1000 + 80
                    writer.enqueue_event(ev)
                    writer.enqueue_dtcs(dtcs)
                elif t_s == 34:
                    ev, dtcs = await scheduler.trigger_fault_snapshot(
                        label="Perdida de 4a",
                        source=EventSource.KEYBOARD_SPACE,
                    )
                    ev.ts_mono_ms = base_mono + t_s * 1000 + 50
                    ev.ts_utc_ms = base_utc + t_s * 1000 + 50
                    for d in dtcs:
                        d.ts_mono_ms = base_mono + t_s * 1000 + 80
                        d.ts_utc_ms = base_utc + t_s * 1000 + 80
                    writer.enqueue_event(ev)
                    writer.enqueue_dtcs(dtcs)

            end_dtcs = await scheduler.stop()
            for d in end_dtcs:
                d.event_id = None
                d.ts_mono_ms = base_mono + 38_000
                d.ts_utc_ms = base_utc + 38_000
            writer.enqueue_dtcs(end_dtcs)
            writer.end_session(session_id, ended_at_utc_ms=base_utc + 38_000)
            assert writer.flush(timeout=5.0)
            assert writer.stats.last_error is None

    pq_res = export_session_to_parquet(db_path, session_id, export_dir)
    return session_id, pq_res.samples_path


async def test_analysis_view_sqlite_and_parquet_in_steamdeck_1280x800(
    qtbot,
    tmp_path: Path,
) -> None:
    cfg = load_pid_config()
    db_path = tmp_path / "sessions" / "focusscan.sqlite"
    export_dir = tmp_path / "exports"

    session_id, parquet_samples_path = await _record_simulated_fault_drive(db_path, export_dir)

    window = MainWindow(
        config=cfg,
        default_mock=True,
        steamdeck_mode=True,
        db_path=db_path,
        exports_dir=export_dir,
        enable_gamepad=False,
        mock_latency_ms=0.0,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    assert window.width() == 1280
    assert window.height() == 800

    # Switch to Tab 2: Análisis Post-Recorrido
    window.tabs.setCurrentWidget(window.analysis_view)
    summaries = window.analysis_view.refresh_sessions()
    assert len(summaries) == 1
    assert summaries[0].meta.session_id == session_id

    # 1. Load & analyze from SQLite WAL off the Qt thread
    with qtbot.waitSignal(window.analysis_view.analysis_ready, timeout=5000) as sql_sig:
        qtbot.mouseClick(window.analysis_view.load_sqlite_button, Qt.MouseButton.LeftButton)
    sql_analysis = sql_sig.args[0]
    found_types = {a.anomaly_type for a in sql_analysis.anomalies}
    assert {"slip_3rd", "loss_4th"} <= found_types
    assert sql_analysis.max_tft_c is not None and sql_analysis.max_tft_c >= 93.0
    assert window.analysis_view.findings_table.rowCount() >= 4

    # 2. Clicking the first anomaly row centers all synchronized plots within ±15 s
    first_time_s, _detail = window.analysis_view._row_focus_times[0]
    window.analysis_view._on_finding_clicked(0, 0)
    x_min, x_max = window.analysis_view.plot_rpm_vss.viewRange()[0]
    assert x_min <= first_time_s <= x_max
    assert (x_max - x_min) <= 35.0  # ±15s window plus small padding

    # 3. Export diagnostic report (JSON + Markdown + fault-window Parquet, zero CSV)
    with qtbot.waitSignal(window.analysis_view.report_exported, timeout=5000) as rep_sig:
        qtbot.mouseClick(window.analysis_view.export_report_button, Qt.MouseButton.LeftButton)
    rep_res = rep_sig.args[0]
    assert rep_res.json_path.is_file()
    assert rep_res.markdown_path.is_file()
    assert rep_res.fault_windows_parquet_path is not None
    assert rep_res.fault_windows_parquet_path.is_file()
    assert list(export_dir.glob("*.csv")) == []

    # 4. Load the exact same session from Apache Parquet and confirm parity
    with qtbot.waitSignal(window.analysis_view.analysis_ready, timeout=5000) as pq_sig:
        window.analysis_view.load_parquet_file(parquet_samples_path)
    pq_analysis = pq_sig.args[0]
    assert "Parquet" in pq_analysis.source_label
    assert {a.anomaly_type for a in pq_analysis.anomalies} == found_types
    assert len(pq_analysis.dtcs) == len(sql_analysis.dtcs)

    # 5. Exercise interactive playback controls (step, slider, play/pause)
    av = window.analysis_view
    assert av.play_button.isEnabled()
    assert av.timeline_slider.maximum() == pq_analysis.sample_count - 1
    av.seek_to_index(0)
    av.step_sample(3)
    assert av.timeline_slider.value() == 3
    av.step_sample(-1)
    assert av.timeline_slider.value() == 2
    av.toggle_playback()
    assert av._is_playing is True
    av.pause_playback()
    assert av._is_playing is False

    window.close()


async def test_analysis_view_playback_and_hidden_tcm_inspector(
    qtbot,
    tmp_path: Path,
) -> None:
    """Verify 4th TCM plot, PRNDL decoding, EPC/VPWR inspector, and hidden channels table."""
    import json

    from models import SessionMeta, TelemetrySample, now_timestamps

    cfg = load_pid_config()
    db_path = tmp_path / "sessions" / "focusscan.sqlite"
    export_dir = tmp_path / "exports"
    mono0, utc0 = now_timestamps()

    meta = SessionMeta(
        session_id="tcm_5m5p_play",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        ended_at_utc_ms=utc0 + 3000,
        adapter_info="ELM327 v2.3 · 12.3V · PCM:7DF · 5M5P-14C337-EA",
        transport_type="rfcomm_socket",
        ecu_trans_address="7E1",
        polling_profile="road_5m5p_complete",
        notes=json.dumps({"cal_id": "5M5P-14C337-EA", "warmups_since_clear": 178}),
    )
    samples = [
        TelemetrySample(
            session_id=meta.session_id,
            ts_mono_ms=mono0,
            ts_utc_ms=utc0,
            rpm=755.0,
            vss_kmh=0.0,
            tps_pct=14.9,
            load_pct=22.7,
            gear_cmd=3,
            tft_c=46.6,
            ect_c=83.0,
            tss_rpm=705.0,
            oss_rpm=0.0,
            extra_json=json.dumps(
                {
                    "tcs": 50.0,
                    "tft_v": 1.93,
                    "conv_ratio": 0.933,
                    "tcm_tr_aux": 140.0,  # 0x8C = Park
                    "tr_mask": 16384.0,
                    "tcm_aux_11c0": 118.0,  # 0x76
                    "tcm_vpwr": 13.4,
                }
            ),
        ),
        TelemetrySample(
            session_id=meta.session_id,
            ts_mono_ms=mono0 + 1500,
            ts_utc_ms=utc0 + 1500,
            rpm=740.0,
            vss_kmh=0.0,
            tps_pct=15.7,
            load_pct=31.0,
            gear_cmd=3,
            tft_c=46.8,
            ect_c=83.0,
            tss_rpm=0.0,
            oss_rpm=0.0,
            extra_json=json.dumps(
                {
                    "tcs": 740.0,
                    "tft_v": 1.92,
                    "conv_ratio": 0.0,
                    "tcm_tr_aux": 120.0,  # 0x78 = Reverse
                    "tr_mask": 43401.0,
                    "tcm_aux_11c0": 177.0,  # 0xB1 (+50% EPC in Reverse)
                    "tcm_vpwr": 13.45,
                }
            ),
        ),
    ]
    with StorageWriter(db_path, batch_size=10, flush_interval_s=0.05) as writer:
        writer.start_session(meta)
        for sample in samples:
            writer.enqueue_sample(sample)
        writer.end_session(meta.session_id, ended_at_utc_ms=utc0 + 3000)
        assert writer.flush(timeout=5.0)

    window = MainWindow(
        config=cfg,
        default_mock=True,
        steamdeck_mode=True,
        db_path=db_path,
        exports_dir=export_dir,
        enable_gamepad=False,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    av = window.analysis_view
    window.tabs.setCurrentWidget(av)
    av.refresh_sessions()
    with qtbot.waitSignal(av.analysis_ready, timeout=5000):
        qtbot.mouseClick(av.load_sqlite_button, Qt.MouseButton.LeftButton)

    assert av.plot_tcm.isVisible()
    assert "P (Park)" in av._insp_labels["prndl_gear"].text()
    assert "118 (0x76)" in av._insp_labels["epc_vpwr"].text()
    assert av.hidden_table.rowCount() >= 7
    assert "5M5P-14C337-EA" in av.meta_box.toPlainText()

    # Step to sample 1 (Reverse) and verify inspector updates live
    av.step_sample(1)
    assert "R (Reversa)" in av._insp_labels["prndl_gear"].text()
    assert "177 (0xB1)" in av._insp_labels["epc_vpwr"].text()
    assert "740.0 RPM" in av._insp_labels["tcs_ratio"].text()

    window.close()
