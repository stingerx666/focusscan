"""Unit tests for ELM327 HS-CAN client, ISO-TP parser, PID decoder, and PCM/TCM autodetection."""

from __future__ import annotations

import pytest

from config import load_pid_config
from obd.ecus import autodetect_transmission_ecu, group_signals_by_header
from obd.elm327 import (
    Elm327Client,
    ObdNegativeResponseError,
    ObdNoDataError,
    ObdProtocolError,
    parse_obd_response,
)
from obd.pids import SignalDecoder
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig


def test_parse_obd_response_single_and_noise() -> None:
    assert parse_obd_response("41 0C 1F 40") == bytes([0x41, 0x0C, 0x1F, 0x40])
    assert parse_obd_response("410C1F40") == bytes([0x41, 0x0C, 0x1F, 0x40])
    assert parse_obd_response("SEARCHING...\nBUS INIT: OK\n62 11 B3 06") == bytes(
        [0x62, 0x11, 0xB3, 0x06]
    )


def test_parse_obd_response_ath0_multiframe_isotp() -> None:
    raw = "00F\n0: 59 02 FF 07 33 00\n1: 68 07 34 00 6D 07 50\n2: 00 25"
    payload = parse_obd_response(raw)
    assert len(payload) == 15
    assert payload.hex().upper() == "5902FF073300680734006D07500025"


def test_parse_obd_response_ath1_single_and_multiframe_with_pending_78() -> None:
    # Single frame with explicit 11-bit CAN ID
    assert parse_obd_response("7E8 04 41 0C 1F 40") == bytes([0x41, 0x0C, 0x1F, 0x40])

    # Multi-frame ISO-TP with initial NRC 0x78 responsePending frame ignored
    raw = (
        "7E9 03 7F 19 78\n"
        "7E9 10 0F 59 02 FF 07 33 00\n"
        "7E9 21 68 07 34 00 6D 07 50\n"
        "7E9 22 00 25 AA AA AA AA AA"
    )
    payload = parse_obd_response(raw)
    assert len(payload) == 15
    assert payload.hex().upper() == "5902FF073300680734006D07500025"


def test_parse_obd_response_errors_and_negative_response() -> None:
    for err in ("NO DATA", "STOPPED", "CAN ERROR", "UNABLE TO CONNECT", "?"):
        with pytest.raises(ObdNoDataError):
            parse_obd_response(err)

    with pytest.raises(ObdNegativeResponseError) as exc_info:
        parse_obd_response("7F 22 31")
    assert exc_info.value.service == 0x22
    assert exc_info.value.nrc == 0x31


async def test_elm327_init_and_header_caching() -> None:
    mock = MockElm327Transport(
        MockScenarioConfig(adapter_id="STN2120 vLinker FD+", manual_clock=True)
    )
    async with mock:
        client = Elm327Client(mock)
        caps = await client.initialize(protocol="ATSP6")
        assert caps.is_stn is True
        assert caps.battery_voltage == pytest.approx(14.1)
        assert "CAN 11/500" in caps.protocol_desc

        for required_cmd in ("ATZ", "ATE0", "ATL0", "ATS1", "ATH0", "ATSP6"):
            assert required_cmd in mock.command_history

        # Repeated set_header to same ECU must NOT resend ATSH
        await client.set_header("7E0")
        await client.set_header("7E0")
        await client.set_header("7E0")
        assert client.header_switches == 1

        await client.set_header("7E1")
        assert client.header_switches == 2


async def test_autodetect_tcm_vs_pcm_and_tft_fallback() -> None:
    cfg = load_pid_config()

    # Case 1: TCM on 7E1 with primary TFT 221674
    mock_tcm = MockElm327Transport(
        MockScenarioConfig(
            trans_ecu="7E1", tft_mode="primary", manual_clock=True, initial_time_s=18
        )
    )
    async with mock_tcm:
        client = Elm327Client(mock_tcm)
        await client.initialize()
        detected = await autodetect_transmission_ecu(client, cfg, probe_optional=True)
        assert detected.trans_tx == "7E1"
        assert detected.trans_rx == "7E9"
        assert detected.gear_cmd_supported is True
        assert detected.tft_signal_key == "tft_primary"
        assert detected.tft_did == "221674"
        assert set(detected.supported_optional_signals) >= {"tss", "oss", "epc", "solenoids"}

    # Case 2: Transmission integrated in PCM 7E0 + fallback TFT 221E1C only
    mock_pcm = MockElm327Transport(
        MockScenarioConfig(
            trans_ecu="7E0",
            tft_mode="fallback_only",
            manual_clock=True,
            initial_time_s=18,
        )
    )
    async with mock_pcm:
        client = Elm327Client(mock_pcm)
        await client.initialize()
        detected = await autodetect_transmission_ecu(client, cfg)
        assert detected.trans_tx == "7E0"
        assert detected.trans_rx == "7E8"
        assert detected.gear_cmd_supported is True
        assert detected.tft_signal_key == "tft_fallback"
        assert detected.tft_did == "221E1C"

        # Grouping signals when trans_tx == pcm_tx keeps everything under one header (7E0)
        grouped = group_signals_by_header(["rpm", "gear_cmd", "vss", "tps"], detected, cfg)
        assert {hdr for _, hdr in grouped} == {"7E0"}


def test_signal_decoder_prefix_ratio_and_solenoids() -> None:
    cfg = load_pid_config()
    dec = SignalDecoder(cfg)

    assert dec.decode_payload("rpm", bytes([0x41, 0x0C, 0x1F, 0x40])) == pytest.approx(2000.0)
    with pytest.raises(ObdProtocolError):
        dec.decode_payload("rpm", bytes([0x41, 0x0D, 0x50]))

    assert dec.compute_rpm_vss_ratio(2500.0, 2.0) is None
    assert dec.compute_rpm_vss_ratio(2500.0, 75.0) == pytest.approx(2500.0 / 75.0)

    sol = dec.decode_solenoids(0x24)
    assert sol["SSC"] is True
    assert sol["TCC"] is True
    assert sol["SSA"] is False


async def test_pcm_functional_7df_fallback_for_focus_mk25() -> None:
    """Reproduce real 2010 Focus Mk2.5 where physical 7E0 rejects Mode 01/03/07 with 7F xx 11."""
    from obd.dtc import read_transmission_dtcs
    from obd.scheduler import PollingScheduler

    cfg = load_pid_config()
    mock = MockElm327Transport(
        MockScenarioConfig(
            trans_ecu="7E1",
            dtc_protocol="kwp_1800_only",
            pcm_functional_only=True,
            manual_clock=True,
            initial_time_s=18.0,
        )
    )
    async with mock:
        client = Elm327Client(mock)
        sched = PollingScheduler(client=client, config=cfg, profile_key="diag_3_4_max_hz")
        start_res = await sched.prepare_session()

        assert start_res.detected_ecu.pcm_obd_ok is True
        assert start_res.detected_ecu.pcm_tx == "7DF"
        assert start_res.detected_ecu.trans_tx == "7E1"
        assert "PCM:7DF" in start_res.meta.adapter_info

        # Polling must succeed on all PCM (7DF) and TCM (7E1) signals with 1-frame hint
        sample = await sched.poll_once(force_low_priority=True)
        assert sample.rpm is not None and sample.rpm > 500
        assert sample.vss_kmh is not None
        assert sample.tps_pct is not None
        assert sample.load_pct is not None
        assert sample.ect_c is not None
        assert sample.gear_cmd is not None
        assert sample.tft_c is not None
        assert "010C1" in mock.command_history
        assert "2211B31" in mock.command_history

        # DTC scan must retry Mode 03/07 on 7DF + ATCRA 7E8 for PCM and clear with ATCRA + ATAR
        dtc_res = await read_transmission_dtcs(client, session_id="s1", trigger="manual_scan")
        assert "7E0:03(7DF)" in dtc_res.protocols_responded
        assert "7E0:07(7DF)" in dtc_res.protocols_responded
        assert "7E0:1800FF00" in dtc_res.protocols_responded
        assert "7E1:03" in dtc_res.protocols_responded
        assert "7E1:1800FF00" in dtc_res.protocols_responded
        assert "ATCRA" in mock.command_history
        assert "ATAR" in mock.command_history
