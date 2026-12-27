"""Deterministic ELM327 v1.5 / STN + Ford Focus Mk2.5 4F27E simulator transport.

Supports:
- Standard ELM327 AT commands (ATZ, ATWS, ATE0/1, ATL0/1, ATS0/1, ATH0/1, ATSP6, ATSH, ATCRA, ATRV)
- Configurable transmission module address (TCM 7E1 or PCM 7E0) for autodetection testing
- Primary TFT DID (221674) and fallback TFT DID (221E1C) testing modes
- Single-frame and multi-frame ISO-TP CAN responses (0x10 First Frame + 0x2x Consecutive Frames)
- Reproducible 4F27E fault scenario: 3rd-gear slip -> 4th-gear loss + pending/stored/UDS DTCs
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from models import ConnectionState, TransportType
from transport.base import (
    BaseTransport,
    TransportNotConnectedError,
    clean_elm_response,
)

# Nominal 4F27E RPM/VSS factors for Focus Mk2.5 (tire 1.985m, final drive 4.06):
# factor = (1000 / 60) / 1.985 * 4.06 * gear_ratio
_BASE_RPM_PER_KMH = (1000.0 / 60.0) / 1.985 * 4.06
_GEAR_RATIOS = {1: 2.816, 2: 1.498, 3: 1.000, 4: 0.726}


@dataclass(slots=True)
class MockScenarioConfig:
    scenario: str = "slip_3_loss_4"  # "normal" | "slip_3_loss_4"
    trans_ecu: str = "7E1"  # "7E1" (TCM) or "7E0" (PCM)
    tft_mode: str = "primary"  # "primary" (221674+221E1C) | "fallback_only" (only 221E1C)
    adapter_id: str = "ELM327 v1.5"
    latency_ms: float = 0.0
    manual_clock: bool = False
    initial_time_s: float = 0.0
    gear_half_step_encoding: bool = True  # True: 2=1st, 4=2nd, 6=3rd, 8=4th
    dtc_protocol: str = "uds"  # "uds" | "uds_8f_only" | "kwp_1800_only"
    pcm_functional_only: bool = False  # True mimics Focus Mk2.5 PCM rejecting 7E0 Mode 01/03/07


@dataclass(slots=True)
class Simulated4F27EState:
    sim_time_s: float
    rpm: float
    vss_kmh: float
    tps_pct: float
    load_pct: float
    gear_cmd: int
    tft_c: float
    ect_c: float
    tss_rpm: float
    oss_rpm: float
    epc_kpa: float
    solenoids_mask: int
    fault_phase: str  # "normal" | "slip_3" | "loss_4"


def _encode_sae_dtc_bytes(code: str) -> bytes:
    """Encode standard 5-char SAE J2012 DTC (e.g. 'P0733') into 2 bytes."""
    prefix_map = {"P": 0, "C": 1, "B": 2, "U": 3}
    first_nibble = (prefix_map[code[0].upper()] << 2) | int(code[1], 16)
    byte1 = (first_nibble << 4) | int(code[2], 16)
    byte2 = int(code[3:5], 16)
    return bytes([byte1, byte2])


def _format_isotp_frames(
    payload: bytes,
    rx_header: str,
    headers_on: bool,
    spaces_on: bool,
) -> str:
    """Format a CAN payload as single-frame or ISO-TP multi-frame ELM327 response lines."""
    sep = " " if spaces_on else ""
    prefix = f"{rx_header}{sep}" if headers_on else ""

    if len(payload) <= 7:
        if headers_on:
            frame = bytes([len(payload)]) + payload
            return prefix + sep.join(f"{b:02X}" for b in frame)
        return sep.join(f"{b:02X}" for b in payload)

    # Multi-frame ISO-TP: First Frame (6 payload bytes) + Consecutive Frames (7 payload bytes each)
    length = len(payload)
    ff = bytes([0x10 | ((length >> 8) & 0x0F), length & 0xFF]) + payload[:6]
    lines: list[str] = []
    if headers_on:
        lines.append(prefix + sep.join(f"{b:02X}" for b in ff))
    else:
        # Standard ELM327 ATH0 multi-frame display: total length hex line followed by 0:/1:/2:
        lines.append(f"{length:03X}")
        lines.append("0:" + sep + sep.join(f"{b:02X}" for b in payload[:6]))

    idx = 6
    seq = 1
    while idx < length:
        chunk = payload[idx : idx + 7]
        if headers_on:
            cf = bytes([0x20 | (seq & 0x0F)]) + chunk
            lines.append(prefix + sep.join(f"{b:02X}" for b in cf))
        else:
            lines.append(f"{seq & 0x0F}:" + sep + sep.join(f"{b:02X}" for b in chunk))
        idx += 7
        seq += 1

    return "\n".join(lines)


class MockElm327Transport(BaseTransport):
    """In-memory ELM327/STN transport with deterministic 4F27E fault physics."""

    def __init__(self, config: MockScenarioConfig | None = None) -> None:
        cfg = config or MockScenarioConfig()
        super().__init__(
            transport_type=TransportType.MOCK,
            device_info=f"{cfg.adapter_id} (Mock 4F27E:{cfg.scenario})",
        )
        self.config = cfg
        self._connected_at_mono: float = 0.0
        self._sim_time_s: float = cfg.initial_time_s

        # ELM327 internal protocol state
        self._echo: bool = True
        self._linefeeds: bool = True
        self._spaces: bool = True
        self._headers: bool = False
        self._protocol: str = "6"
        self._tx_header: str = "7DF"
        self._rx_filter: str | None = None

        # Fault latching state (mimics 4F27E resetting temporarily on ignition cycle)
        self._ignition_cleared_until_s: float = -1.0
        self._forced_fault_phase: str | None = None
        self.command_history: list[str] = []

    async def connect(self) -> None:
        self._state = ConnectionState.CONNECTING
        self._connected_at_mono = time.monotonic()
        self._state = ConnectionState.CONNECTED

    async def disconnect(self) -> None:
        self._state = ConnectionState.DISCONNECTED

    def advance_time(self, delta_s: float) -> None:
        """Advance simulated clock explicitly (useful in deterministic tests)."""
        self._sim_time_s += max(0.0, delta_s)

    def set_time(self, sim_time_s: float) -> None:
        """Jump simulated driving timeline to an exact timestamp in seconds."""
        self._sim_time_s = max(0.0, sim_time_s)
        if not self.config.manual_clock:
            self._connected_at_mono = time.monotonic()

    def reset_live_timeline(self) -> None:
        """Reset live demo clock to t=0 without erasing explicitly forced TCM faults."""
        if not self.config.manual_clock and self._forced_fault_phase is None:
            self._sim_time_s = self.config.initial_time_s
            self._connected_at_mono = time.monotonic()
            self._ignition_cleared_until_s = -1.0

    def simulate_ignition_cycle(self) -> None:
        """Reset latched 4th-gear limp state temporarily as seen after key-off/key-on."""
        self._forced_fault_phase = None
        self._ignition_cleared_until_s = self.current_sim_time_s() + 15.0

    def force_fault_phase(self, phase: str | None) -> None:
        """Force a specific transmission fault phase ('normal', 'slip_3', 'loss_4', or None)."""
        self._forced_fault_phase = phase

    def current_sim_time_s(self) -> float:
        if self.config.manual_clock:
            return self._sim_time_s
        if self._connected_at_mono == 0.0:
            return self._sim_time_s
        return self._sim_time_s + (time.monotonic() - self._connected_at_mono)

    def get_current_state(self) -> Simulated4F27EState:
        """Compute deterministic Focus Mk2.5 4F27E telemetry at current simulated time."""
        t_raw = self.current_sim_time_s()
        # In live demo mode, cycle every 48s (pull 1->4 + decel) so RPM never flatlines
        if not self.config.manual_clock and self._forced_fault_phase is None:
            t = t_raw % 48.0
        else:
            t = t_raw

        in_fault_scenario = (
            self.config.scenario == "slip_3_loss_4" and t_raw >= self._ignition_cleared_until_s
        )

        # Thermal warm-up: ECT stabilizes near 90°C, TFT climbs from 68°C to ~95°C during slip
        ect_c = min(91.0, 74.0 + t_raw * 0.55)
        tft_c = min(98.0, 68.0 + t_raw * 0.85)

        if t < 8.0:
            gear = 1
            vss = 5.0 + (t / 8.0) * 23.0
            tps = 24.0
            load = 42.0
            phase = "normal"
        elif t < 16.0:
            gear = 2
            vss = 28.0 + ((t - 8.0) / 8.0) * 24.0
            tps = 26.0
            load = 46.0
            phase = "normal"
        elif t < 28.0:
            gear = 3
            vss = 52.0 + ((t - 16.0) / 12.0) * 26.0
            tps = 28.0
            load = 50.0
            phase = "slip_3" if (in_fault_scenario and t >= 20.0) else "normal"
        elif t < 38.0 or self.config.manual_clock:
            gear = 4
            vss = min(96.0, 78.0 + (t - 28.0) * 1.4)
            tps = 22.0
            load = 40.0
            phase = "loss_4" if in_fault_scenario else "normal"
        else:
            # Smooth coast/braking deceleration back to 1st gear in live looping demo (38s..48s)
            decel_frac = (t - 38.0) / 10.0
            vss = max(8.0, 92.0 - decel_frac * 84.0)
            tps = 6.0
            load = 18.0
            phase = "normal"
            if vss >= 65.0:
                gear = 4
            elif vss >= 40.0:
                gear = 3
            elif vss >= 20.0:
                gear = 2
            else:
                gear = 1

        if self._forced_fault_phase is not None:
            phase = self._forced_fault_phase
            if phase == "slip_3":
                gear = 3
                vss = max(vss, 64.0)
            elif phase == "loss_4":
                gear = 4
                vss = max(vss, 84.0)

        nominal_ratio = _BASE_RPM_PER_KMH * _GEAR_RATIOS[gear]
        # Normal converter slight slip (~4% in lower gears, ~1.5% locked in 3rd/4th)
        slip_mult = 1.04 if gear in (1, 2) else 1.015
        rpm = max(780.0, vss * nominal_ratio * slip_mult)
        oss_rpm = vss * _BASE_RPM_PER_KMH
        tss_rpm = rpm * 0.96
        epc_kpa = 420.0 + load * 3.2
        solenoids = {1: 0x01, 2: 0x03, 3: 0x06, 4: 0x24}[gear]

        if phase == "slip_3":
            # 3-4 circuit / direct clutch leak: engine flares under load while VSS lags
            tps = 48.0
            load = 74.0
            tft_c = max(tft_c, 91.5)
            rpm = vss * nominal_ratio * 1.45  # +45% slip above nominal 3rd ratio
            tss_rpm = rpm * 0.94
            epc_kpa = 310.0  # Pressure drop in 3-4 circuit
            solenoids = 0x06  # SSA/SSB/SSC commanded for 3rd
        elif phase == "loss_4":
            # 4th gear commanded (2211B3=4) but transmission slips back toward 3rd ratio or worse
            tps = 36.0
            load = 64.0
            tft_c = max(tft_c, 95.5)
            ratio_3rd = _BASE_RPM_PER_KMH * _GEAR_RATIOS[3]
            rpm = vss * ratio_3rd * 1.12  # RPM stays above 3rd ratio despite 4th commanded!
            tss_rpm = rpm * 0.92
            epc_kpa = 285.0
            solenoids = 0x04  # SSA anomaly / OD band unable to hold

        return Simulated4F27EState(
            sim_time_s=t,
            rpm=round(rpm, 1),
            vss_kmh=round(vss, 1),
            tps_pct=round(tps, 1),
            load_pct=round(load, 1),
            gear_cmd=gear,
            tft_c=round(tft_c, 2),
            ect_c=round(ect_c, 1),
            tss_rpm=round(tss_rpm, 1),
            oss_rpm=round(oss_rpm, 1),
            epc_kpa=round(epc_kpa, 1),
            solenoids_mask=solenoids,
            fault_phase=phase,
        )

    def _active_dtcs(self) -> tuple[list[str], list[str], list[tuple[str, int]]]:
        """Return (stored_mode03, pending_mode07, uds_list[(code, status_byte)])."""
        state = self.get_current_state()
        t = state.sim_time_s
        if self.config.scenario != "slip_3_loss_4" and self._forced_fault_phase in (None, "normal"):
            return [], [], []
        if t < self._ignition_cleared_until_s and self._forced_fault_phase in (None, "normal"):
            return [], [], []

        if state.fault_phase == "slip_3":
            # Pending P0733 during initial 3rd-gear slip (before MIL latches)
            return (
                [],
                ["P0733"],
                [("P0733", 0x24)],  # testFailedSinceLastClear + pendingDTC
            )
        if state.fault_phase == "loss_4":
            # Confirmed P0733/P0734 + pending P0750 (SSA solenoid) during 4th-gear loss
            stored = (
                ["P0733", "P0734"] if (t >= 30.0 or self._forced_fault_phase == "loss_4") else []
            )
            pending = ["P0733", "P0734", "P0750"]
            uds = [
                ("P0733", 0x68),  # confirmed + testFailedSinceLastClear
                ("P0734", 0x6D),  # testFailed + pending + confirmed
                ("P0750", 0x25),  # testFailed + pending
            ]
            return stored, pending, uds

        return [], [], []

    async def send_command(self, command: str, timeout: float = 2.0) -> str:
        if not self.is_connected:
            raise TransportNotConnectedError("MockElm327Transport no está conectado")

        started = time.monotonic()
        cmd = command.strip().upper()
        self.command_history.append(cmd)
        tx_bytes = len(cmd.encode("ascii")) + 1

        if self.config.latency_ms > 0:
            await asyncio.sleep(self.config.latency_ms / 1000.0)

        raw_response = self._handle_command(cmd)
        cleaned = clean_elm_response(raw_response)

        elapsed_ms = (time.monotonic() - started) * 1000.0
        self._metrics.record_ok(elapsed_ms, tx_bytes, len(raw_response.encode("ascii")))
        return cleaned

    def _handle_command(self, cmd: str) -> str:
        compact = cmd.replace(" ", "")
        if compact.startswith("AT"):
            return self._handle_at(compact)
        return self._handle_obd_uds(compact)

    def _handle_at(self, cmd: str) -> str:
        if cmd in ("ATZ", "ATWS"):
            self._echo = True
            self._linefeeds = True
            self._spaces = True
            self._headers = False
            self._tx_header = "7DF"
            self._rx_filter = None
            self.reset_live_timeline()
            return f"\r\n{self.config.adapter_id}\r\n>"
        if cmd == "ATI":
            return f"{self.config.adapter_id}\r\n>"
        if cmd == "ATE0":
            self._echo = False
            return "OK\r\n>"
        if cmd == "ATE1":
            self._echo = True
            return "OK\r\n>"
        if cmd == "ATL0":
            self._linefeeds = False
            return "OK\r\n>"
        if cmd == "ATL1":
            self._linefeeds = True
            return "OK\r\n>"
        if cmd == "ATS0":
            self._spaces = False
            return "OK\r\n>"
        if cmd == "ATS1":
            self._spaces = True
            return "OK\r\n>"
        if cmd == "ATH0":
            self._headers = False
            return "OK\r\n>"
        if cmd == "ATH1":
            self._headers = True
            return "OK\r\n>"
        if cmd.startswith("ATSP"):
            self._protocol = cmd[4:] or "6"
            return "OK\r\n>"
        if cmd.startswith("ATSH"):
            self._tx_header = cmd[4:].zfill(3)
            return "OK\r\n>"
        if cmd.startswith("ATCRA"):
            self._rx_filter = cmd[5:] or None
            return "OK\r\n>"
        if cmd in ("ATAR", "ATAT0", "ATAT1", "ATAT2") or cmd.startswith("ATST"):
            return "OK\r\n>"
        if cmd == "ATDP":
            return "ISO 15765-4 (CAN 11/500)\r\n>"
        if cmd == "ATDPN":
            return f"A{self._protocol}\r\n>"
        if cmd == "ATRV":
            return "14.1V\r\n>"
        return "?\r\n>"

    def _rx_header_for(self, tx_header: str) -> str:
        if tx_header == "7E1":
            return "7E9"
        return "7E8"

    def _handle_obd_uds(self, cmd: str) -> str:
        # Strip optional ELM327 single-digit expected-response-count suffix (e.g. 010C1, 2211B31)
        if len(cmd) >= 5 and len(cmd) % 2 == 1 and cmd[-1] in "123456789":
            cmd = cmd[:-1]

        state = self.get_current_state()
        target = self._tx_header
        trans_ecu = self.config.trans_ecu.upper()
        pcm_rx = "7E8"
        trans_rx = self._rx_header_for(trans_ecu)

        # Standard SAE J1979 Mode 01 (PCM responds on 7DF or 7E0)
        if cmd.startswith("01") and target in ("7DF", "7E0"):
            if self.config.pcm_functional_only and target == "7E0":
                payload = bytes([0x7F, 0x01, 0x11])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            if cmd == "0100":
                payload = bytes([0x41, 0x00, 0xBE, 0x3F, 0xB8, 0x13])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            if cmd == "010C":
                raw_rpm = max(0, min(65535, int(round(state.rpm * 4.0))))
                payload = bytes([0x41, 0x0C, (raw_rpm >> 8) & 0xFF, raw_rpm & 0xFF])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            if cmd == "010D":
                raw_vss = max(0, min(255, int(round(state.vss_kmh))))
                payload = bytes([0x41, 0x0D, raw_vss])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            if cmd == "0111":
                raw_tps = max(0, min(255, int(round(state.tps_pct * 255.0 / 100.0))))
                payload = bytes([0x41, 0x11, raw_tps])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            if cmd == "0104":
                raw_load = max(0, min(255, int(round(state.load_pct * 255.0 / 100.0))))
                payload = bytes([0x41, 0x04, raw_load])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            if cmd == "0105":
                raw_ect = max(0, min(255, int(round(state.ect_c + 40.0))))
                payload = bytes([0x41, 0x05, raw_ect])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"

        # Mode 03 (stored), Mode 07 (pending), and Mode 0A (permanent DTCs)
        if cmd in ("03", "07", "0A"):
            if self.config.pcm_functional_only and target == "7E0":
                svc_req = int(cmd, 16)
                payload = bytes([0x7F, svc_req, 0x11])
                return _format_isotp_frames(payload, pcm_rx, self._headers, self._spaces) + "\r\n>"
            stored, pending, _ = self._active_dtcs()
            dtcs = stored if cmd in ("03", "0A") else pending
            # Report transmission DTCs only for trans_ecu or unfiltered 7DF broadcast
            if (
                target == "7DF" and self._rx_filter == "7E8" and trans_ecu != "7E0"
            ) or target not in ("7DF", trans_ecu):
                dtcs = []
            svc_resp = {"03": 0x43, "07": 0x47, "0A": 0x4A}[cmd]
            payload = bytearray([svc_resp, len(dtcs)])
            for code in dtcs:
                payload.extend(_encode_sae_dtc_bytes(code))
            rx_hdr = self._rx_header_for(trans_ecu if target == "7DF" else target)
            return (
                _format_isotp_frames(bytes(payload), rx_hdr, self._headers, self._spaces) + "\r\n>"
            )

        # UDS Service 19 02 FF / 19 02 8F (ReadDTCInformation: reportDTCByStatusMask)
        if cmd.startswith("1902"):
            if target not in ("7E0", "7E1"):
                return "NO DATA\r\n>"
            rx_hdr = self._rx_header_for(target)
            if self.config.dtc_protocol == "kwp_1800_only":
                payload = bytes([0x7F, 0x19, 0x11])  # serviceNotSupported
                return _format_isotp_frames(payload, rx_hdr, self._headers, self._spaces) + "\r\n>"
            if self.config.dtc_protocol == "uds_8f_only" and cmd == "1902FF":
                payload = bytes([0x7F, 0x19, 0x12])  # subFunctionNotSupported
                return _format_isotp_frames(payload, rx_hdr, self._headers, self._spaces) + "\r\n>"
            _, _, uds_list = self._active_dtcs()
            active = uds_list if target == trans_ecu else []
            # Response: 59 02 <availabilityMask=FF> [<dtcHi> <dtcMid> <dtcLo=00> <status>]...
            payload = bytearray([0x59, 0x02, 0xFF])
            for code, status_byte in active:
                dtc_2b = _encode_sae_dtc_bytes(code)
                payload.extend([dtc_2b[0], dtc_2b[1], 0x00, status_byte])
            return (
                _format_isotp_frames(bytes(payload), rx_hdr, self._headers, self._spaces) + "\r\n>"
            )

        # Ford KWP2000-over-CAN Service 18 00 FF 00 (readDiagnosticTroubleCodesByStatus)
        if cmd.startswith("1800"):
            if target not in ("7E0", "7E1"):
                return "NO DATA\r\n>"
            rx_hdr = self._rx_header_for(target)
            _, _, uds_list = self._active_dtcs()
            active = uds_list if target == trans_ecu else []
            # Response: 58 <count> [<dtcHi> <dtcLo> <status>]...
            payload = bytearray([0x58, len(active)])
            for code, status_byte in active:
                dtc_2b = _encode_sae_dtc_bytes(code)
                payload.extend([dtc_2b[0], dtc_2b[1], status_byte])
            return (
                _format_isotp_frames(bytes(payload), rx_hdr, self._headers, self._spaces) + "\r\n>"
            )

        # Ford Mode 22 (ReadDataByIdentifier) on transmission ECU (7E1 or 7E0)
        if cmd.startswith("22"):
            if target != trans_ecu:
                return "NO DATA\r\n>"
            did = cmd[2:6]
            if did == "11B3":
                raw_gear = (
                    state.gear_cmd * 2 if self.config.gear_half_step_encoding else state.gear_cmd
                )
                payload = bytes([0x62, 0x11, 0xB3, raw_gear & 0xFF])
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )
            if did == "1674":
                if self.config.tft_mode == "fallback_only":
                    # Negative Response 7F 22 31 (requestOutOfRange)
                    payload = bytes([0x7F, 0x22, 0x31])
                    return (
                        _format_isotp_frames(payload, trans_rx, self._headers, self._spaces)
                        + "\r\n>"
                    )
                # 221674 encoded in 1/8 °F signed 16-bit
                tft_f = state.tft_c * 9.0 / 5.0 + 32.0
                raw_val = int(round(tft_f * 8.0))
                payload = bytes([0x62, 0x16, 0x74]) + raw_val.to_bytes(2, "big", signed=True)
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )
            if did == "1E1C":
                # 221E1C encoded in 1/16 °C signed 16-bit
                raw_val = int(round(state.tft_c * 16.0))
                payload = bytes([0x62, 0x1E, 0x1C]) + raw_val.to_bytes(2, "big", signed=True)
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )
            if did == "11BD":
                raw_tss = max(0, min(65535, int(round(state.tss_rpm * 4.0))))
                payload = bytes([0x62, 0x11, 0xBD]) + raw_tss.to_bytes(2, "big", signed=False)
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )
            if did == "11B5":
                raw_oss = max(0, min(65535, int(round(state.oss_rpm * 4.0))))
                payload = bytes([0x62, 0x11, 0xB5]) + raw_oss.to_bytes(2, "big", signed=False)
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )
            if did == "11B4":
                raw_epc = max(0, min(65535, int(round(state.epc_kpa / 0.0689476))))
                payload = bytes([0x62, 0x11, 0xB4]) + raw_epc.to_bytes(2, "big", signed=False)
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )
            if did == "11B2":
                payload = bytes([0x62, 0x11, 0xB2, state.solenoids_mask & 0xFF])
                return (
                    _format_isotp_frames(payload, trans_rx, self._headers, self._spaces) + "\r\n>"
                )

        return "NO DATA\r\n>"
