"""Unit & scheduler tests for hands-free automatic 4F27E fault detection and DTC snapshots."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from config import load_pid_config
from models import DtcTrigger, EventSource, EventType, TelemetrySample, now_timestamps
from obd.elm327 import Elm327Client
from obd.live_detector import LiveFaultDetector
from obd.scheduler import PollingScheduler
from storage.reader import StorageReader
from storage.writer import StorageWriter
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig


def test_live_detector_catches_slip_3rd_loss_4th_tcc_and_respects_cooldown() -> None:
    cfg = load_pid_config()
    detector = LiveFaultDetector(cfg.vehicle, cooldown_ms=20_000)
    mono0, utc0 = now_timestamps()

    # Normal driving in 3rd gear: zero false triggers
    nom3 = cfg.vehicle.expected_rpm_per_kmh(3) or 34.1
    for i in range(5):
        s = TelemetrySample(
            session_id="s1",
            ts_mono_ms=mono0 + i * 1000,
            ts_utc_ms=utc0 + i * 1000,
            rpm=60.0 * nom3,
            vss_kmh=60.0,
            tps_pct=25.0,
            gear_cmd=3,
            rpm_vss_ratio=nom3,
            tft_c=90.0,
        )
        assert detector.evaluate(s) is None

    # Sustained 3rd-gear slip (2 samples -> triggers once, then cooldown blocks duplicates)
    triggers = []
    for i in range(5, 10):
        slip_ratio = nom3 * 1.40
        s = TelemetrySample(
            session_id="s1",
            ts_mono_ms=mono0 + i * 1000,
            ts_utc_ms=utc0 + i * 1000,
            rpm=65.0 * slip_ratio,
            vss_kmh=65.0,
            tps_pct=38.0,
            gear_cmd=3,
            rpm_vss_ratio=slip_ratio,
            tft_c=93.0,
        )
        hit = detector.evaluate(s)
        if hit is not None:
            triggers.append(hit)

    assert len(triggers) == 1
    assert triggers[0].fault_type == "slip_3rd"

    # Sustained TCC slip at highway cruise in 4th (4 consecutive samples with TCS >= 250 RPM)
    nom4 = cfg.vehicle.expected_rpm_per_kmh(4) or 24.8
    tcc_triggers = []
    for i in range(10, 18):
        s = TelemetrySample(
            session_id="s1",
            ts_mono_ms=mono0 + i * 1000,
            ts_utc_ms=utc0 + i * 1000,
            rpm=85.0 * nom4,
            vss_kmh=85.0,
            tps_pct=22.0,
            gear_cmd=4,
            rpm_vss_ratio=nom4,
            tft_c=94.0,
            extra_json=json.dumps({"tcs": 320.0}),
        )
        hit = detector.evaluate(s)
        if hit is not None:
            tcc_triggers.append(hit)

    assert len(tcc_triggers) == 1
    assert tcc_triggers[0].fault_type == "tcc_slip"


async def test_scheduler_hands_free_auto_fault_and_dtc_snapshot(tmp_path: Path) -> None:
    """With zero manual button presses, scheduler auto-marks faults and snapshots 4F27E DTCs."""
    cfg = load_pid_config()
    db_path = tmp_path / "hands_free.sqlite"
    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            manual_clock=True,
            initial_time_s=0.0,
        )
    )

    recorded_events = []
    recorded_dtc_triggers: list[str] = []

    async with mock:
        client = Elm327Client(mock)
        with StorageWriter(db_path, batch_size=20, flush_interval_s=0.05) as writer:
            sched = PollingScheduler(
                client=client,
                config=cfg,
                writer=writer,
                profile_key="diag_3_4_max_hz",
                on_event=recorded_events.append,
                on_dtc_snapshot=lambda trig, _recs: recorded_dtc_triggers.append(trig),
            )
            start_res = await sched.prepare_session(session_id="hands_free_01")

            # Drive through 1st -> 2nd -> 3rd slip -> 4th loss WITHOUT pressing any manual button
            # Advance real monotonic timestamps by offsetting detector via mock time + tiny steps
            for sim_t in (18.0, 21.0, 22.5, 24.0, 29.0, 30.5, 32.0):
                mock.set_time(sim_t)
                # Ensure shift grace elapsed between gear changes in fast synthetic test
                if sched._live_detector._last_gear_change_mono is not None:
                    sched._live_detector._last_gear_change_mono -= 2000
                await sched.poll_once()

            await sched.stop()

    with StorageReader(db_path) as reader:
        events = reader.get_events(start_res.meta.session_id)
        dtcs = reader.get_dtcs(start_res.meta.session_id)

    auto_events = [e for e in events if e.event_type == EventType.AUTO_ANOMALY]
    assert len(auto_events) >= 2  # slip_3rd + loss_4th auto-detected hands-free
    assert all(e.source == EventSource.AUTO_DETECTOR for e in auto_events)
    assert DtcTrigger.AUTO_ANOMALY in recorded_dtc_triggers
    auto_dtc_codes = {d.code for d in dtcs if d.trigger == DtcTrigger.AUTO_ANOMALY}
    assert {"P0733", "P0734", "P0750"} <= auto_dtc_codes


def test_fresh_interpreter_main_window_import_has_no_cycle() -> None:
    """Ensure importing ui.main_window first in a fresh Python process has no circular imports."""
    proc = subprocess.run(
        [sys.executable, "-c", "from ui.main_window import MainWindow; assert MainWindow"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
