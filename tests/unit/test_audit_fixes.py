"""Regression tests covering all diagnostic, transport, storage, analysis, and UI audit fixes."""

from __future__ import annotations

import asyncio
import socket
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from analysis.ratios import analyze_session
from config import load_pid_config
from models import (
    ConnectionState,
    DtcRecord,
    DtcTrigger,
    SessionEvent,
    SessionMeta,
    TelemetrySample,
    TransportType,
    now_timestamps,
)
from obd.dtc import (
    TransmissionDtcScanResult,
    parse_kwp_1800,
    parse_obd_mode03_07,
    read_transmission_dtcs,
)
from obd.ecus import autodetect_transmission_ecu, resolve_tx_header
from obd.elm327 import Elm327Client, ObdProtocolError, parse_obd_response
from obd.pids import SignalDecoder
from obd.scheduler import PollingScheduler, SchedulerMetrics
from storage.parquet_export import export_session_to_parquet, load_session_from_parquet
from storage.reader import StorageReader
from storage.writer import StorageWriter
from transport.base import BaseTransport, TransportNotConnectedError, TransportTimeoutError
from transport.ble import BleTransport
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig
from transport.rfcomm import RfcommSocketTransport
from ui.analysis_view import AnalysisView
from ui.controls import ControlsBar
from ui.plot_helpers import DualAxisRpmVssPlot
from ui.telemetry_view import TelemetryView


class _ScriptedTransport(BaseTransport):
    """Minimal scripted transport for deterministic protocol edge-case tests."""

    def __init__(self, handler) -> None:
        super().__init__(transport_type=TransportType.MOCK, device_info="Scripted")
        self._handler = handler
        self.commands: list[str] = []

    async def connect(self) -> None:
        self._state = ConnectionState.CONNECTED

    async def disconnect(self) -> None:
        self._state = ConnectionState.DISCONNECTED

    async def send_command(self, command: str, timeout: float = 2.0) -> str:
        if not self.is_connected:
            raise TransportNotConnectedError("Desconectado")
        cmd = command.strip().upper()
        self.commands.append(cmd)
        return self._handler(cmd)


# ---------------------------------------------------------------------------
# 1. Transport layer fixes (BLE & RFCOMM)
# ---------------------------------------------------------------------------


def test_ble_respects_write_with_response_only_gatt() -> None:
    @dataclass
    class _FakeChar:
        uuid: str
        properties: list[str]

    @dataclass
    class _FakeService:
        characteristics: list[_FakeChar]

    ble = BleTransport("AA:BB:CC:DD:EE:FF")
    services = [
        _FakeService(
            characteristics=[
                _FakeChar("0000fff1-0000-1000-8000-00805f9b34fb", ["notify"]),
                _FakeChar("0000fff2-0000-1000-8000-00805f9b34fb", ["write"]),
            ]
        )
    ]
    w_uuid, n_uuid = ble._resolve_characteristics(services)
    assert w_uuid == "0000fff2-0000-1000-8000-00805f9b34fb"
    assert n_uuid == "0000fff1-0000-1000-8000-00805f9b34fb"
    assert ble._write_with_response is True

    # Disconnected callback immediately marks transport disconnected
    ble._state = ConnectionState.CONNECTED
    ble._on_disconnected(None)
    assert not ble.is_connected


async def test_rfcomm_socket_drains_stale_rx_bytes_before_next_command() -> None:
    """Late bytes sitting in the socket buffer must be discarded before the next command."""
    sock_client, sock_server = socket.socketpair()
    try:
        tr = RfcommSocketTransport("00:1D:A5:68:98:8A", channel=1)
        tr._sock = sock_client
        tr._state = ConnectionState.CONNECTED

        # Simulate stale late response from a previous timed-out command still in RX buffer
        sock_server.sendall(b"41 0C 00 00\r\n>")

        async def _server_responder() -> None:
            data = await asyncio.to_thread(sock_server.recv, 64)
            assert data == b"010D\r"
            sock_server.sendall(b"41 0D 50\r\n>")

        responder = asyncio.create_task(_server_responder())
        reply = await tr.send_command("010D", timeout=1.5)
        await responder
        assert reply == "41 0D 50"

        # Closing server side marks transport disconnected cleanly
        sock_server.close()
        with pytest.raises(TransportNotConnectedError):
            await tr.send_command("010C", timeout=1.0)
        assert not tr.is_connected
    finally:
        sock_client.close()
        sock_server.close()


# ---------------------------------------------------------------------------
# 2. ELM327, ISO-TP, ECU autodetection, DTC & Scheduler fixes
# ---------------------------------------------------------------------------


def test_isotp_rejects_truncated_multiframe_and_strips_echo() -> None:
    # Truncated ATH0 multi-frame (claims 0x0F = 15 bytes, only provides 6 bytes)
    with pytest.raises(ObdProtocolError, match="truncada"):
        parse_obd_response("00F\n0: 59 02 FF 07 33 00")

    # Truncated ATH1 multi-frame (claims 0x0F = 15 bytes, only provides 6 bytes)
    with pytest.raises(ObdProtocolError, match="truncada"):
        parse_obd_response("7E9 10 0F 59 02 FF 07 33 00")

    # Multi-ECU ATH0 keeps only the first ECU's 0: sequence
    multi_ecu = "00A\n0: 59 02 FF 07 33 00\n1: 24 07 34 00 6D 00 00\n0: 59 02 FF 00 00 00"
    payload = parse_obd_response(multi_ecu)
    assert len(payload) == 10
    assert payload.startswith(bytes.fromhex("5902FF07330024073400"))

    # Clone echoing command despite ATE0
    echoed = "010C\n41 0C 1F 40"
    assert parse_obd_response(echoed, sent_command="010C") == bytes.fromhex("410C1F40")


def test_mode03_odd_padding_and_kwp_status_flags() -> None:
    # 1 extra padding byte (0x00) after 1 DTC must NOT fabricate P0107 / P3300
    assert parse_obd_mode03_07(bytes.fromhex("4301073300"), 0x43) == ["P0733"]
    assert parse_obd_mode03_07(bytes.fromhex("43000000"), 0x43) == []

    # KWP2000 status flags must use KWP labels, not ISO 14229-1 UDS labels
    entries = parse_kwp_1800(bytes.fromhex("5801073360"))
    assert len(entries) == 1
    assert entries[0].code == "P0733"
    assert "kwpValidated" in entries[0].status_flags
    assert "confirmedDTC" not in entries[0].status_flags


async def test_dtc_scan_relaxes_atst_and_never_reports_false_negative_on_disconnect() -> None:
    mock = MockElm327Transport(MockScenarioConfig(scenario="normal", manual_clock=True))
    async with mock:
        client = Elm327Client(mock)
        await client.initialize()
        assert client.current_timeout_hex == "19"

        res = await read_transmission_dtcs(client, session_id="s1", trigger=DtcTrigger.MANUAL_SCAN)
        assert res.communication_ok is True
        assert "ATST 64" in mock.command_history
        assert client.current_timeout_hex == "19"

    # Disconnected transport must raise, never silently return 0 DTCs
    with pytest.raises(TransportNotConnectedError):
        await read_transmission_dtcs(client, session_id="s1", trigger=DtcTrigger.MANUAL_SCAN)

    # All-timeout transport must also raise instead of false-negative 0 DTCs
    def _timeout_handler(cmd: str) -> str:
        if cmd.startswith("AT"):
            return "OK"
        raise TransportTimeoutError("Timeout simulado")

    tr_timeout = _ScriptedTransport(_timeout_handler)
    async with tr_timeout:
        c_timeout = Elm327Client(tr_timeout)
        with pytest.raises(TransportTimeoutError):
            await read_transmission_dtcs(c_timeout, session_id="s2", trigger=DtcTrigger.MANUAL_SCAN)


async def test_autodetect_split_ecus_and_rejects_bogus_gear_byte() -> None:
    cfg = load_pid_config()
    dec = SignalDecoder(cfg)
    with pytest.raises(ValueError):
        dec.decode_gear(127.5)

    # Scripted ECU: 7E1 answers valid gear_cmd (0x06 -> 3rd) but NO TFT; 7E0 answers TFT (221E1C)
    state = {"hdr": "7DF"}

    def _handler(cmd: str) -> str:
        if cmd.startswith("ATSH"):
            state["hdr"] = cmd.split()[-1]
            return "OK"
        if cmd.startswith("AT"):
            return "OK"
        if cmd == "2211B3":
            if state["hdr"] == "7E1":
                return "62 11 B3 06"
            return "62 11 B3 FF"  # Bogus out-of-range gear on 7E0
        if cmd == "221E1C" and state["hdr"] == "7E0":
            raw = int(round(85.0 * 16.0)).to_bytes(2, "big", signed=True).hex().upper()
            return f"62 1E 1C {raw[:2]} {raw[2:]}"
        return "NO DATA"

    tr = _ScriptedTransport(_handler)
    async with tr:
        client = Elm327Client(tr)
        detected = await autodetect_transmission_ecu(client, cfg, decoder=dec)
        assert detected.trans_tx == "7E1"
        assert detected.gear_cmd_supported is True
        assert detected.tft_signal_key == "tft_fallback"
        assert detected.tft_tx == "7E0"
        assert resolve_tx_header("gear_cmd", detected, cfg) == "7E1"
        assert resolve_tx_header("tft_fallback", detected, cfg) == "7E0"


async def test_scheduler_flushes_manual_fault_with_zero_dtcs_and_expires_stale_tft(
    tmp_path: Path,
) -> None:
    cfg = load_pid_config()
    db_path = tmp_path / "sched.sqlite"
    mock = MockElm327Transport(MockScenarioConfig(scenario="normal", manual_clock=True))

    async with mock:
        client = Elm327Client(mock)
        with StorageWriter(db_path, batch_size=100, flush_interval_s=10.0) as writer:
            sched = PollingScheduler(client=client, config=cfg, writer=writer)
            start_res = await sched.prepare_session(session_id="zero_dtc_flush")

            # Mark manual fault while 0 DTCs exist -> event must still be flushed immediately
            ev, dtcs = await sched.trigger_fault_snapshot(label="Golpe sin DTC")
            assert dtcs == []
            with StorageReader(db_path) as reader:
                events = reader.get_events(start_res.meta.session_id)
                assert any(e.event_id == ev.event_id for e in events)

            # Poll once to populate TFT cache, then expire timestamp -> stale TFT becomes None
            sample_ok = await sched.poll_once(force_low_priority=True)
            assert sample_ok.tft_c is not None
            tft_key = sched.detected_ecu.tft_signal_key
            assert tft_key is not None
            val, _ts = sched._cached_low_values[tft_key]
            sched._cached_low_values[tft_key] = (val, time.monotonic() - 120.0)
            sample_stale = await sched.poll_once(force_low_priority=False)
            assert sample_stale.tft_c is None


# ---------------------------------------------------------------------------
# 3. Storage & Parquet resilience fixes
# ---------------------------------------------------------------------------


def test_storage_writer_survives_integrity_error_and_reader_is_readonly(tmp_path: Path) -> None:
    db_path = tmp_path / "resilient.sqlite"
    missing_path = tmp_path / "does_not_exist.sqlite"

    # StorageReader must NOT silently create empty DB files
    with pytest.raises(FileNotFoundError), StorageReader(missing_path):
        pass
    assert not missing_path.exists()

    mono, utc = now_timestamps()
    meta = SessionMeta(session_id="s_ok", started_at_utc_ms=utc, started_at_mono_ms=mono)

    with StorageWriter(db_path, batch_size=5, flush_interval_s=0.05) as writer:
        writer.start_session(meta)
        # Inject an invalid event referencing a non-existent session (FK IntegrityError)
        bad_ev = SessionEvent(
            session_id="nonexistent_session",
            ts_mono_ms=mono,
            ts_utc_ms=utc,
            event_type="manual_fault",
            label="bad",
        )
        writer.enqueue_event(bad_ev)
        # Worker must survive and commit subsequent valid sample & flush cleanly!
        good_sample = TelemetrySample(
            session_id="s_ok",
            ts_mono_ms=mono + 100,
            ts_utc_ms=utc + 100,
            rpm=2400.0,
            vss_kmh=70.0,
            gear_cmd=3,
            solenoids_mask=40000,  # > int16 max (32767) -> verifies int32 Parquet schema
        )
        writer.enqueue_sample(good_sample)
        assert writer.flush(timeout=3.0) is True
        assert writer.is_running is True
        assert writer.stats.last_error is not None
        assert writer.stats.samples_written == 1

    # Parquet roundtrip with solenoids_mask > 32767
    res = export_session_to_parquet(db_path, "s_ok", tmp_path / "exports")
    _m, samples, _evs, _dtcs = load_session_from_parquet(res.samples_path)
    assert len(samples) == 1
    assert samples[0].solenoids_mask == 40000


# ---------------------------------------------------------------------------
# 4. 4F27E analyzer fixes (braking guard, duration filter, gap tolerance)
# ---------------------------------------------------------------------------


def test_analyzer_braking_4_to_3_not_flagged_and_brief_transient_filtered() -> None:
    cfg = load_pid_config()
    mono0, utc0 = now_timestamps()
    nom4 = cfg.vehicle.expected_rpm_per_kmh(4) or 24.8
    nom3 = cfg.vehicle.expected_rpm_per_kmh(3) or 34.1
    meta = SessionMeta(session_id="an_test", started_at_utc_ms=utc0, started_at_mono_ms=mono0)

    # 1. Coasting / braking (TPS = 0%) 4->3 downshift at 75 km/h must NOT trigger false anomaly
    brake_samples = []
    for i in range(6):
        gear = 4 if i < 4 else 3
        vss = 82.0 if i < 4 else 72.0
        tps = 20.0 if i < 4 else 0.0
        ratio = nom4 if gear == 4 else nom3
        brake_samples.append(
            TelemetrySample(
                session_id="an_test",
                ts_mono_ms=mono0 + i * 1000,
                ts_utc_ms=utc0 + i * 1000,
                rpm=vss * ratio,
                vss_kmh=vss,
                tps_pct=tps,
                gear_cmd=gear,
                rpm_vss_ratio=ratio,
            )
        )
    res_brake = analyze_session(meta, brake_samples, [], [], cfg.vehicle)
    assert res_brake.anomalies == []

    # 2. Ultra-brief 2-sample (100 ms) high-Hz spike in 3rd must NOT trigger slip_3rd
    brief_samples = [
        TelemetrySample(
            session_id="an_test",
            ts_mono_ms=mono0 + i * 50,
            ts_utc_ms=utc0 + i * 50,
            rpm=60.0 * (nom3 * (1.35 if i in (25, 26) else 1.02)),
            vss_kmh=60.0,
            tps_pct=30.0,
            gear_cmd=3,
            rpm_vss_ratio=nom3 * (1.35 if i in (25, 26) else 1.02),
        )
        for i in range(40)
    ]
    res_brief = analyze_session(meta, brief_samples, [], [], cfg.vehicle)
    assert res_brief.anomalies == []

    # 3. Single missing gear_cmd sample mid-slip must NOT fragment a sustained slip episode
    gap_samples = []
    for i in range(10):
        is_slip = i >= 2
        gap_samples.append(
            TelemetrySample(
                session_id="an_test",
                ts_mono_ms=mono0 + i * 500,
                ts_utc_ms=utc0 + i * 500,
                rpm=60.0 * nom3 * (1.42 if is_slip else 1.02),
                vss_kmh=60.0,
                tps_pct=35.0,
                gear_cmd=None if i == 5 else 3,
                rpm_vss_ratio=nom3 * (1.42 if is_slip else 1.02),
            )
        )
    res_gap = analyze_session(meta, gap_samples, [], [], cfg.vehicle)
    assert len(res_gap.anomalies) == 1
    assert res_gap.anomalies[0].anomaly_type == "slip_3rd"


# ---------------------------------------------------------------------------
# 5. UI regression fixes (BLE scan button, TFT cal safety, plot cache, DTC status)
# ---------------------------------------------------------------------------


def test_ui_audit_regressions(qtbot, tmp_path: Path) -> None:
    cfg = load_pid_config()
    orig_offset = cfg.tft_calibration.offset_c
    orig_unit = cfg.tft_calibration.output_unit

    # 1. BLE scan failure re-enables scan_button
    controls = ControlsBar(config=cfg, default_mock=False)
    qtbot.addWidget(controls)
    ble_idx = controls.transport_combo.findData(TransportType.BLE)
    controls.transport_combo.setCurrentIndex(ble_idx)
    controls._on_scan_clicked()
    assert not controls.scan_button.isEnabled()
    controls.on_ble_scan_failed("Bluetooth apagado")
    assert controls.scan_button.isEnabled()
    assert controls.scan_button.text() == "Escanear BLE"

    # 2. TFT calibration is display-only (never mutates shared config) and updates KPI/plot
    tv = TelemetryView(config=cfg)
    qtbot.addWidget(tv)
    mono, utc = now_timestamps()
    tv.ingest_samples(
        [
            TelemetrySample(
                session_id="ui_s",
                ts_mono_ms=mono,
                ts_utc_ms=utc,
                rpm=2200.0,
                vss_kmh=65.0,
                gear_cmd=3,
                tft_c=80.0,
                ect_c=88.0,
            )
        ],
        SchedulerMetrics(effective_hz=12.0),
    )
    tv.tft_offset_spin.setValue(5.0)
    assert cfg.tft_calibration.offset_c == orig_offset
    assert cfg.tft_calibration.output_unit == orig_unit
    assert "85.0 °C" in tv.kpi_tft.value_label.text()

    # 3. DTC status escalation (0x24 -> 0x68) is NOT dropped by dedup
    tv.add_dtc_records(
        "manual_fault",
        [
            DtcRecord(
                session_id="ui_s",
                ts_mono_ms=mono,
                ts_utc_ms=utc,
                trigger="manual_fault",
                ecu_address="7E1",
                service="1902FF",
                code="P0733",
                status_byte=0x24,
                description="Pendiente",
            )
        ],
    )
    tv.add_dtc_records(
        "manual_fault",
        [
            DtcRecord(
                session_id="ui_s",
                ts_mono_ms=mono + 5000,
                ts_utc_ms=utc + 5000,
                trigger="manual_fault",
                ecu_address="7E1",
                service="1902FF",
                code="P0733",
                status_byte=0x68,
                description="Confirmado",
            )
        ],
    )
    assert tv.dtc_table.rowCount() == 2

    # 4. show_scan_summary warns clearly when communication_ok=False
    tv.show_scan_summary(
        TransmissionDtcScanResult(
            all_records=[],
            transmission_records=[],
            ecus_scanned=["7E1", "7E0"],
            protocols_responded=[],
            communication_ok=False,
        )
    )
    assert "Sin respuesta" in tv.events_summary_label.text()

    # 5. DualAxisRpmVssPlot caches gear markers instead of recreating them every frame
    plot = DualAxisRpmVssPlot()
    qtbot.addWidget(plot)
    t = np.array([0.0, 1.0, 2.0, 3.0], dtype=np.float64)
    rpm = np.array([1500.0, 2200.0, 1800.0, 2400.0], dtype=np.float64)
    vss = np.array([20.0, 35.0, 50.0, 65.0], dtype=np.float64)
    gear = np.array([1.0, 1.0, 2.0, 2.0], dtype=np.float64)
    plot.update_series(t, rpm, vss, gear)
    first_items = list(plot._gear_items)
    assert len(first_items) == 2
    plot.update_series(t, rpm, vss, gear)
    assert plot._gear_items == first_items

    # 6. AnalysisView async refresh completes cleanly off-thread
    av = AnalysisView(config=cfg, db_path=tmp_path / "empty.sqlite", exports_dir=tmp_path / "exp")
    qtbot.addWidget(av)
    with qtbot.waitSignal(av.sessions_refreshed, timeout=3000):
        av.refresh_sessions_async()
    av.shutdown()
