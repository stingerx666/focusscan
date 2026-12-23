"""Unit tests for MockElm327Transport, BleTransport helpers, and Rfcomm constraints."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from transport.base import TransportNotConnectedError
from transport.ble import BleTransport
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig
from transport.rfcomm import RfcommSerialTransport


async def test_mock_requires_connection() -> None:
    transport = MockElm327Transport()
    with pytest.raises(TransportNotConnectedError):
        await transport.send_command("ATZ")


async def test_mock_elm327_at_init_and_ecu_routing() -> None:
    # Transmission on TCM 7E1
    tcm_mock = MockElm327Transport(
        MockScenarioConfig(trans_ecu="7E1", manual_clock=True, initial_time_s=18.0)
    )
    async with tcm_mock:
        assert "ELM327" in await tcm_mock.send_command("ATZ")
        assert await tcm_mock.send_command("ATE0") == "OK"
        assert await tcm_mock.send_command("ATL0") == "OK"
        assert await tcm_mock.send_command("ATS1") == "OK"
        assert await tcm_mock.send_command("ATH0") == "OK"
        assert await tcm_mock.send_command("ATSP6") == "OK"

        # Querying 2211B3 on PCM 7E0 returns NO DATA when TCM is 7E1
        await tcm_mock.send_command("ATSH 7E0")
        assert await tcm_mock.send_command("2211B3") == "NO DATA"

        # Querying 2211B3 on TCM 7E1 returns 3rd gear (0x06)
        await tcm_mock.send_command("ATSH 7E1")
        resp = await tcm_mock.send_command("2211B3")
        assert resp == "62 11 B3 06"
        assert tcm_mock.metrics.responses_ok > 0

    # Transmission integrated in PCM 7E0
    pcm_mock = MockElm327Transport(
        MockScenarioConfig(trans_ecu="7E0", manual_clock=True, initial_time_s=18.0)
    )
    async with pcm_mock:
        await pcm_mock.send_command("ATSH 7E1")
        assert await pcm_mock.send_command("2211B3") == "NO DATA"
        await pcm_mock.send_command("ATSH 7E0")
        assert await pcm_mock.send_command("2211B3") == "62 11 B3 06"


async def test_mock_tft_fallback_mode() -> None:
    mock = MockElm327Transport(
        MockScenarioConfig(
            trans_ecu="7E1",
            tft_mode="fallback_only",
            manual_clock=True,
            initial_time_s=10.0,
        )
    )
    async with mock:
        await mock.send_command("ATSH 7E1")
        # 221674 responds with UDS negative response 7F 22 31
        assert await mock.send_command("221674") == "7F 22 31"
        # Fallback 221E1C succeeds with 62 1E 1C + 2 bytes
        resp = await mock.send_command("221E1C")
        assert resp.startswith("62 1E 1C ")


async def test_mock_slip_3_loss_4_and_multiframe_uds_dtcs() -> None:
    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            manual_clock=True,
            initial_time_s=0.0,
        )
    )
    async with mock:
        # Phase 1: normal 3rd gear at t=18s -> no DTCs
        mock.set_time(18.0)
        normal_state = mock.get_current_state()
        assert normal_state.gear_cmd == 3
        assert normal_state.fault_phase == "normal"
        normal_ratio = normal_state.rpm / normal_state.vss_kmh
        assert 31.0 <= normal_ratio <= 38.0

        await mock.send_command("ATSH 7E1")
        assert await mock.send_command("07") == "47 00"

        # Phase 2: 3rd-gear slip at t=24s -> RPM/VSS flares + pending P0733
        mock.set_time(24.0)
        slip_state = mock.get_current_state()
        assert slip_state.gear_cmd == 3
        assert slip_state.fault_phase == "slip_3"
        assert (slip_state.rpm / slip_state.vss_kmh) > normal_ratio * 1.3
        assert await mock.send_command("07") == "47 01 07 33"

        # Phase 3: 4th-gear loss at t=34s -> commanded gear 4, multi-frame UDS 19 02 FF
        mock.set_time(34.0)
        loss_state = mock.get_current_state()
        assert loss_state.gear_cmd == 4
        assert loss_state.fault_phase == "loss_4"
        assert await mock.send_command("2211B3") == "62 11 B3 08"

        uds_resp = await mock.send_command("1902FF")
        # 3 DTCs * 4 bytes + 3 header bytes = 15 bytes (0x00F) -> ISO-TP multi-frame
        lines = uds_resp.splitlines()
        assert lines[0] == "00F"
        assert lines[1].startswith("0: 59 02 FF 07 33 00")
        reassembled = " ".join(line.split(":", 1)[1].strip() for line in lines[1:])
        assert reassembled.startswith("59 02 FF")
        assert "07 33 00" in reassembled
        assert "07 34 00" in reassembled
        assert "07 50 00" in reassembled

        # Ignition cycle temporarily recovers normal behavior
        mock.simulate_ignition_cycle()
        assert mock.get_current_state().fault_phase == "normal"
        assert await mock.send_command("07") == "47 00"


def test_rfcomm_serial_rejects_windows_com_ports() -> None:
    with pytest.raises(ValueError, match="Windows"):
        RfcommSerialTransport("COM4")

    # Linux device path is accepted
    linux_tr = RfcommSerialTransport("/dev/rfcomm0")
    assert linux_tr.device_path == "/dev/rfcomm0"


def test_ble_gatt_characteristic_resolution() -> None:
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
                _FakeChar("0000fff2-0000-1000-8000-00805f9b34fb", ["write-without-response"]),
            ]
        )
    ]
    w_uuid, n_uuid = ble._resolve_characteristics(services)
    assert w_uuid.startswith("0000fff2")
    assert n_uuid.startswith("0000fff1")
