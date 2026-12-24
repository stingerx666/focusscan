"""Unit tests for Mode 03, Mode 07, UDS 19 02 FF DTC parsing, and Ford 4F27E catalog."""

from __future__ import annotations

from models import DtcTrigger
from obd.dtc import (
    decode_sae_dtc,
    decode_uds_status_flags,
    describe_dtc,
    is_transmission_dtc,
    parse_kwp_1800,
    parse_obd_mode03_07,
    parse_uds_1902,
    read_all_dtcs,
    read_transmission_dtcs,
)
from obd.elm327 import Elm327Client
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig


def test_decode_sae_dtc_all_prefixes() -> None:
    assert decode_sae_dtc(0x07, 0x33) == "P0733"
    assert decode_sae_dtc(0x07, 0x34) == "P0734"
    assert decode_sae_dtc(0x07, 0x50) == "P0750"
    assert decode_sae_dtc(0x40, 0x35) == "C0035"
    assert decode_sae_dtc(0x92, 0x34) == "B1234"
    assert decode_sae_dtc(0xC1, 0x01) == "U0101"
    assert decode_sae_dtc(0x00, 0x00) is None


def test_parse_mode03_07_can_and_fallback_formats() -> None:
    assert parse_obd_mode03_07(bytes([0x43, 0x00]), 0x43) == []
    assert parse_obd_mode03_07(bytes([0x47, 0x01, 0x07, 0x33]), 0x47) == ["P0733"]
    assert parse_obd_mode03_07(
        bytes([0x47, 0x03, 0x07, 0x33, 0x07, 0x34, 0x07, 0x50]),
        0x47,
    ) == ["P0733", "P0734", "P0750"]
    # Fallback without CAN count byte
    assert parse_obd_mode03_07(bytes([0x43, 0x07, 0x33, 0x07, 0x34]), 0x43) == [
        "P0733",
        "P0734",
    ]


def test_parse_uds_1902_with_ftb_and_status_flags() -> None:
    payload = bytes.fromhex("5902FF0733006807341C6D07500025")
    entries = parse_uds_1902(payload)
    assert len(entries) == 3

    assert entries[0].code == "P0733"
    assert entries[0].status_byte == 0x68
    assert "confirmedDTC" in entries[0].status_flags

    assert entries[1].code == "P0734-1C"
    assert entries[1].base_code == "P0734"
    assert entries[1].ftb == 0x1C
    assert {"testFailed", "pendingDTC", "confirmedDTC"} <= set(entries[1].status_flags)

    assert entries[2].code == "P0750"
    assert "pendingDTC" in decode_uds_status_flags(entries[2].status_byte)


def test_parse_kwp_1800_and_is_transmission_dtc() -> None:
    assert parse_kwp_1800(bytes([0x58, 0x00])) == []
    entries = parse_kwp_1800(bytes.fromhex("580307336807346D075025"))
    assert [e.code for e in entries] == ["P0733", "P0734", "P0750"]
    assert entries[1].status_byte == 0x6D

    assert is_transmission_dtc("P0733", "7E0") is True
    assert is_transmission_dtc("P1744", "7E0") is True
    assert is_transmission_dtc("U0101", "7E0") is True
    assert is_transmission_dtc("P0300", "7E1") is True  # Any code from TCM 7E1
    assert is_transmission_dtc("P0300", "7E0") is False  # Engine misfire on PCM


def test_describe_dtc_offline_ford_4f27e_catalog() -> None:
    assert "3.ª" in describe_dtc("P0733")
    assert "4.ª" in describe_dtc("P0734-1C")
    assert "SSA" in describe_dtc("P0750")
    assert "TCM" in describe_dtc("U0101")
    assert "red" in describe_dtc("U0999").lower()


async def test_read_all_dtcs_scans_both_pcm_and_tcm_and_restores_header() -> None:
    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            manual_clock=True,
            initial_time_s=34.0,
        )
    )
    async with mock:
        client = Elm327Client(mock)
        await client.initialize()
        await client.set_header("7E0")

        records = await read_all_dtcs(
            client,
            session_id="dtc_unit_sess",
            trigger=DtcTrigger.MANUAL_FAULT,
            event_id="ev_123",
            ecus=("7E0", "7E1"),
        )
        # Header restored cleanly after scanning both 7E0 and 7E1
        assert client.current_tx_header == "7E0"

        by_service = {(r.ecu_address, r.service, r.code) for r in records}
        assert ("7E1", "03", "P0733") in by_service
        assert ("7E1", "03", "P0734") in by_service
        assert ("7E1", "0A", "P0734") in by_service
        assert ("7E1", "07", "P0750") in by_service
        assert ("7E1", "1902FF", "P0733") in by_service
        assert ("7E1", "1902FF", "P0734") in by_service
        assert ("7E1", "1902FF", "P0750") in by_service
        assert all(r.event_id == "ev_123" for r in records)


async def test_read_transmission_dtcs_uds_8f_and_kwp_1800_fallbacks() -> None:
    # 1. ECU rejects 19 02 FF (NRC 12) -> automatically falls back to 19 02 8F
    mock_8f = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            dtc_protocol="uds_8f_only",
            manual_clock=True,
            initial_time_s=34.0,
        )
    )
    async with mock_8f:
        client = Elm327Client(mock_8f)
        await client.initialize()
        res = await read_transmission_dtcs(
            client,
            session_id="s_8f",
            trigger=DtcTrigger.MANUAL_SCAN,
        )
        assert any(r.service == "19028F" and r.code == "P0734" for r in res.transmission_records)

    # 2. Older Ford Focus Mk2/Mk2.5 module rejects UDS 19 (NRC 11) -> falls back to KWP 18 00 FF 00
    mock_kwp = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            dtc_protocol="kwp_1800_only",
            manual_clock=True,
            initial_time_s=34.0,
        )
    )
    async with mock_kwp:
        client = Elm327Client(mock_kwp)
        await client.initialize()
        res = await read_transmission_dtcs(
            client,
            session_id="s_kwp",
            trigger=DtcTrigger.MANUAL_SCAN,
        )
        kwp_codes = {r.code for r in res.transmission_records if r.service == "1800FF00"}
        assert {"P0733", "P0734", "P0750"} <= kwp_codes
