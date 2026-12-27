"""ELM327 / STN HS-CAN client, ISO-TP multi-frame reassembler, and CAN response parser."""

from __future__ import annotations

import re
from dataclasses import dataclass

from transport.base import BaseTransport

_ERROR_TOKENS = (
    "NO DATA",
    "UNABLE TO CONNECT",
    "CAN ERROR",
    "BUS ERROR",
    "DATA ERROR",
    "BUFFER FULL",
    "FB ERROR",
    "STOPPED",
    "ACT ALERT",
    "LP ALERT",
)

_NOISE_PREFIXES = (
    "SEARCHING",
    "BUS INIT",
    "AUTO",
)

_HEX_BYTE_RE = re.compile(r"^[0-9A-F]{2}$")
_CAN_ID_11BIT_RE = re.compile(r"^[0-7][0-9A-F]{2}$")
_INDEXED_LINE_RE = re.compile(r"^([0-9A-F]):\s*(.+)$")
_MULTIFRAME_LEN_RE = re.compile(r"^[0-9A-F]{3}$")


class ObdProtocolError(RuntimeError):
    """Base error for OBD2/UDS protocol parsing or adapter initialization failures."""


class ObdNoDataError(ObdProtocolError):
    """Raised when the ECU returns NO DATA / STOPPED / no positive CAN frame."""


class ObdNegativeResponseError(ObdProtocolError):
    """Raised when an ECU responds with UDS Negative Response (0x7F <service> <nrc>)."""

    def __init__(self, service: int, nrc: int, raw: str = "") -> None:
        self.service = service
        self.nrc = nrc
        self.raw = raw
        super().__init__(f"Respuesta negativa UDS 7F {service:02X} {nrc:02X} (raw='{raw}')")


@dataclass(slots=True)
class AdapterCapabilities:
    adapter_id: str
    is_stn: bool
    protocol_desc: str = ""
    battery_voltage: float | None = None


def _tokens_to_bytes(text: str) -> bytes:
    """Convert space-separated or compact uppercase hex string into raw bytes."""
    compact = text.replace(" ", "").strip().upper()
    if not compact or len(compact) % 2 != 0:
        raise ObdProtocolError(f"Cadena hexadecimal inválida: '{text}'")
    try:
        return bytes.fromhex(compact)
    except ValueError as exc:
        raise ObdProtocolError(f"Caracteres no hexadecimales en '{text}'") from exc


def _check_negative_response(payload: bytes, raw: str) -> None:
    if len(payload) >= 3 and payload[0] == 0x7F:
        raise ObdNegativeResponseError(service=payload[1], nrc=payload[2], raw=raw)


def _strip_noise_lines(raw_response: str) -> list[str]:
    lines: list[str] = []
    for raw_line in raw_response.splitlines():
        line = raw_line.strip().upper()
        if not line:
            continue
        if any(line.startswith(prefix) for prefix in _NOISE_PREFIXES):
            continue
        if line == "?" or any(tok in line for tok in _ERROR_TOKENS):
            raise ObdNoDataError(f"Sin datos del bus CAN: '{line}'")
        lines.append(line)
    if not lines:
        raise ObdNoDataError("Respuesta vacía del adaptador")
    return lines


def _parse_ath0_indexed_multiframe(lines: list[str], raw_response: str) -> bytes:
    """Parse ELM327 ATH0 multi-frame response (optional 3-hex length + '0: ...', '1: ...')."""
    expected_len: int | None = None
    start_idx = 0
    if _MULTIFRAME_LEN_RE.match(lines[0]) and len(lines) > 1 and _INDEXED_LINE_RE.match(lines[1]):
        expected_len = int(lines[0], 16)
        start_idx = 1

    assembled = bytearray()
    for line in lines[start_idx:]:
        match = _INDEXED_LINE_RE.match(line)
        if not match:
            continue
        frame_seq = int(match.group(1), 16)
        # If a second ECU begins a fresh '0:' sequence on functional requests, keep first ECU only
        if frame_seq == 0 and assembled:
            break
        assembled.extend(_tokens_to_bytes(match.group(2)))

    if not assembled:
        raise ObdProtocolError(f"No se pudieron ensamblar tramas ISO-TP en '{raw_response}'")

    if expected_len is not None and len(assembled) < expected_len:
        raise ObdProtocolError(
            f"Trama ISO-TP truncada: esperaba {expected_len} bytes, recibió {len(assembled)} "
            f"en '{raw_response}'"
        )

    payload = bytes(assembled[:expected_len]) if expected_len is not None else bytes(assembled)
    _check_negative_response(payload, raw_response)
    return payload


def _parse_ath1_can_frames(lines: list[str], raw_response: str) -> bytes:
    """Parse explicit 11-bit CAN header frames (ATH1), supporting single and ISO-TP multi-frame."""
    frames: list[tuple[str, bytes]] = []
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or not _CAN_ID_11BIT_RE.match(parts[0]):
            continue
        can_id = parts[0]
        frame_bytes = _tokens_to_bytes(" ".join(parts[1:]))
        # Skip UDS 7F xx 78 (responsePending) if followed by real response
        if len(frame_bytes) >= 4 and frame_bytes[1] == 0x7F and frame_bytes[3] == 0x78:
            continue
        frames.append((can_id, frame_bytes))

    if not frames:
        raise ObdNoDataError(f"No se encontraron tramas CAN válidas en '{raw_response}'")

    # Keep frames belonging to the first responding ECU arbitration ID
    primary_id = frames[0][0]
    ecu_frames = [fb for cid, fb in frames if cid == primary_id]

    first = ecu_frames[0]
    pci_type = (first[0] & 0xF0) >> 4

    # Single Frame (PCI = 0x0N)
    if pci_type == 0x0:
        length = first[0] & 0x0F
        if len(first) < 1 + length:
            raise ObdProtocolError(
                f"Trama CAN simple truncada: esperaba {length} bytes, recibió {len(first) - 1}"
            )
        payload = first[1 : 1 + length]
        _check_negative_response(payload, raw_response)
        return payload

    # Multi-Frame ISO-TP: First Frame (PCI = 0x1X YY) + Consecutive Frames (PCI = 0x2S)
    if pci_type == 0x1 and len(first) >= 2:
        total_len = ((first[0] & 0x0F) << 8) | first[1]
        assembled = bytearray(first[2:])
        for cf in ecu_frames[1:]:
            if not cf or ((cf[0] & 0xF0) >> 4) != 0x2:
                continue
            assembled.extend(cf[1:])
        if len(assembled) < total_len:
            raise ObdProtocolError(
                f"Trama CAN ISO-TP truncada: esperaba {total_len} bytes, recibió {len(assembled)}"
            )
        payload = bytes(assembled[:total_len])
        _check_negative_response(payload, raw_response)
        return payload

    # Fallback: treat raw frame bytes without PCI
    payload = first
    _check_negative_response(payload, raw_response)
    return payload


def parse_obd_response(raw_response: str, sent_command: str | None = None) -> bytes:
    """Parse ELM327/STN response (ATH0 single/multi-frame or ATH1 ISO-TP) into payload bytes."""
    lines = _strip_noise_lines(raw_response)

    # Strip echoed command line if an ELM327 clone ignored ATE0
    if sent_command and len(lines) > 1:
        sent_compact = sent_command.replace(" ", "").upper()
        first_compact = lines[0].replace(" ", "")
        if first_compact == sent_compact or (
            len(first_compact) == len(sent_compact) + 1
            and first_compact.startswith(sent_compact)
            and first_compact[-1] in "123456789"
        ):
            lines = lines[1:]

    # Case 1: ATH0 indexed multi-frame ('00F' + '0: ...' / '1: ...')
    if any(_INDEXED_LINE_RE.match(line) for line in lines):
        return _parse_ath0_indexed_multiframe(lines, raw_response)

    # Case 2: ATH1 explicit 11-bit CAN IDs ('7E8 04 41 0C 1F 40' or '7E9 10 0F ...')
    first_parts = lines[0].split()
    if len(first_parts) >= 2 and _CAN_ID_11BIT_RE.match(first_parts[0]):
        return _parse_ath1_can_frames(lines, raw_response)

    # Case 3: Standard ATH0 single-frame (or multi-ECU reply; ignore 7F xx 78 pending lines)
    for line in lines:
        payload = _tokens_to_bytes(line)
        if len(payload) >= 3 and payload[0] == 0x7F and payload[2] == 0x78:
            continue
        _check_negative_response(payload, raw_response)
        return payload

    raise ObdNoDataError(f"Solo se recibieron respuestas pendientes en '{raw_response}'")


class Elm327Client:
    """High-level Ford HS-CAN ELM327/STN client with ATSH header caching for maximum Hz."""

    def __init__(self, transport: BaseTransport) -> None:
        self.transport = transport
        self._current_tx_header: str = "7DF"
        self._current_rx_filter: str | None = None
        self._current_timeout_hex: str = "19"
        self._capabilities: AdapterCapabilities | None = None
        self._header_switches: int = 0
        self._supports_frame_count_hint: bool = True
        self._frame_count_hint_verified: bool = False

    @property
    def capabilities(self) -> AdapterCapabilities | None:
        return self._capabilities

    @property
    def current_tx_header(self) -> str:
        return self._current_tx_header

    @property
    def current_timeout_hex(self) -> str:
        return self._current_timeout_hex

    @property
    def header_switches(self) -> int:
        """Number of physical ATSH commands transmitted (tracked for Hz optimization)."""
        return self._header_switches

    async def initialize(
        self,
        protocol: str = "ATSP6",
        warm_start: bool = False,
        adaptive_timing: bool = True,
        timeout_hex: str = "19",
    ) -> AdapterCapabilities:
        """Initialize ELM327/STN adapter for Ford HS-CAN 11-bit 500 kbps (ATSP6)."""
        reset_cmd = "ATWS" if warm_start else "ATZ"
        banner = await self.transport.send_command(reset_cmd, timeout=3.0)
        adapter_id = banner.splitlines()[-1].strip() if banner else ""
        if not adapter_id or adapter_id.upper() == "OK":
            adapter_id = await self.transport.send_command("ATI", timeout=1.5)

        # Mandatory HS-CAN base sequence (AGENTS.md)
        for cmd in ("ATE0", "ATL0", "ATS1", "ATH0", protocol.upper()):
            resp = await self.transport.send_command(cmd, timeout=1.5)
            if "ERROR" in resp.upper():
                raise ObdProtocolError(f"Error inicializando '{cmd}': {resp}")

        # Optional performance tuning tolerated safely by ELM327 v1.5 clones and STN/vLinker
        if adaptive_timing:
            await self.transport.send_command("ATAT1", timeout=1.0)
        if timeout_hex:
            self._current_timeout_hex = timeout_hex.strip().upper()
            await self.transport.send_command(f"ATST {self._current_timeout_hex}", timeout=1.0)

        proto_desc = await self.transport.send_command("ATDP", timeout=1.0)
        voltage = await self._read_voltage()

        self._current_tx_header = "7DF"
        self._current_rx_filter = None
        self._header_switches = 0
        self._supports_frame_count_hint = True
        self._frame_count_hint_verified = False

        upper_id = adapter_id.upper()
        is_stn = any(tag in upper_id for tag in ("STN", "VLINKER", "OBDLINK"))
        if not is_stn:
            try:
                sti_resp = await self.transport.send_command("STI", timeout=0.8)
                if (
                    sti_resp
                    and "?" not in sti_resp
                    and "ERROR" not in sti_resp.upper()
                    and any(tag in sti_resp.upper() for tag in ("STN", "VLINKER", "OBDLINK"))
                ):
                    is_stn = True
                    adapter_id = f"{adapter_id} ({sti_resp.splitlines()[-1].strip()})"
            except Exception:
                pass
        self._capabilities = AdapterCapabilities(
            adapter_id=adapter_id or "ELM327",
            is_stn=is_stn,
            protocol_desc=proto_desc,
            battery_voltage=voltage,
        )
        return self._capabilities

    async def set_can_timeout(self, timeout_hex: str) -> None:
        """Adjust ELM327 ATST CAN response timeout (1 unit = 4 ms) when changed."""
        norm = timeout_hex.strip().upper()
        if not norm or norm == self._current_timeout_hex:
            return
        resp = await self.transport.send_command(f"ATST {norm}", timeout=1.0)
        if "?" not in resp and "ERROR" not in resp.upper():
            self._current_timeout_hex = norm

    async def _read_voltage(self) -> float | None:
        try:
            raw = await self.transport.send_command("ATRV", timeout=1.0)
            match = re.search(r"(\d+(?:\.\d+)?)", raw)
            return float(match.group(1)) if match else None
        except Exception:
            return None

    async def set_header(
        self,
        tx_header: str,
        rx_filter: str | None = None,
        use_rx_filter: bool = False,
    ) -> None:
        """Switch CAN TX header (ATSH) only when changed to avoid wasting bus time."""
        target = tx_header.strip().upper().zfill(3)
        if target != self._current_tx_header:
            resp = await self.transport.send_command(f"ATSH {target}", timeout=1.0)
            if "OK" not in resp.upper():
                raise ObdProtocolError(f"Fallo cambiando cabecera ATSH {target}: {resp}")
            self._current_tx_header = target
            self._header_switches += 1

        if use_rx_filter:
            norm_filter = rx_filter.strip().upper().zfill(3) if rx_filter else None
            if norm_filter != self._current_rx_filter:
                if norm_filter:
                    resp = await self.transport.send_command(f"ATCRA {norm_filter}", timeout=1.0)
                    if "?" not in resp and "ERROR" not in resp.upper():
                        self._current_rx_filter = norm_filter
                else:
                    # Send both ATCRA (no args) and ATAR to clear CAN filters reliably across
                    # genuine ELM327 v1.4b+/v2.3, Vgate, and clone firmwares.
                    await self.transport.send_command("ATCRA", timeout=1.0)
                    resp = await self.transport.send_command("ATAR", timeout=1.0)
                    if "?" not in resp and "ERROR" not in resp.upper():
                        self._current_rx_filter = None

    async def request_raw(
        self,
        command: str,
        tx_header: str | None = None,
        timeout: float = 1.5,
        expected_frames: int | None = None,
    ) -> str:
        """Send an OBD/UDS command with optional cached header switch and return cleaned text."""
        if tx_header is not None:
            await self.set_header(tx_header)
        cmd = command.strip().upper().replace(" ", "")
        use_hint = (
            self._supports_frame_count_hint
            and expected_frames is not None
            and 1 <= expected_frames <= 9
        )
        wire_cmd = f"{cmd}{expected_frames}" if use_hint else cmd
        raw = await self.transport.send_command(wire_cmd, timeout=timeout)
        if use_hint:
            upper_raw = raw.strip().upper()
            if upper_raw == "?" or (
                not self._frame_count_hint_verified
                and any(tok in upper_raw for tok in ("NO DATA", "ERROR"))
            ):
                # Fallback cleanly if adapter/clone does not understand trailing frame-count digit
                retry_raw = await self.transport.send_command(cmd, timeout=timeout)
                retry_upper = retry_raw.strip().upper()
                if upper_raw == "?" or (
                    retry_upper
                    and retry_upper != "?"
                    and not any(tok in retry_upper for tok in _ERROR_TOKENS)
                ):
                    self._supports_frame_count_hint = False
                return retry_raw
            if upper_raw and not any(tok in upper_raw for tok in _ERROR_TOKENS):
                self._frame_count_hint_verified = True
        return raw

    async def request_bytes(
        self,
        command: str,
        tx_header: str | None = None,
        timeout: float = 1.5,
        expected_frames: int | None = None,
    ) -> bytes:
        """Send an OBD/UDS command and return reassembled ISO-TP payload bytes."""
        cmd = command.strip().upper().replace(" ", "")
        raw = await self.request_raw(
            cmd,
            tx_header=tx_header,
            timeout=timeout,
            expected_frames=expected_frames,
        )
        return parse_obd_response(raw, sent_command=cmd)
