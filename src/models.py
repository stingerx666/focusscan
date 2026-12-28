"""Core domain models shared across transport, OBD, storage, analysis, and UI."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from enum import StrEnum


def now_timestamps() -> tuple[int, int]:
    """Return dual timestamps: (monotonic_ms, utc_epoch_ms)."""
    return (time.monotonic_ns() // 1_000_000, time.time_ns() // 1_000_000)


def new_id() -> str:
    """Return a compact unique identifier (UUID4 hex)."""
    return uuid.uuid4().hex


class TransportType(StrEnum):
    MOCK = "mock"
    BLE = "ble"
    RFCOMM_SOCKET = "rfcomm_socket"
    RFCOMM_SERIAL = "rfcomm_serial"


class ConnectionState(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    ERROR = "error"


class EventType(StrEnum):
    SESSION_START = "session_start"
    MANUAL_FAULT = "manual_fault"
    SESSION_END = "session_end"
    AUTO_ANOMALY = "auto_anomaly"
    NOTE = "note"


class EventSource(StrEnum):
    SYSTEM = "system"
    AUTO_DETECTOR = "auto_detector"
    TOUCH = "touch"
    KEYBOARD_SPACE = "keyboard_space"
    GAMEPAD = "gamepad"
    CLI = "cli"


class DtcTrigger(StrEnum):
    SESSION_START = "session_start"
    AUTO_ANOMALY = "auto_anomaly"
    MANUAL_FAULT = "manual_fault"
    SESSION_END = "session_end"
    MANUAL_SCAN = "manual_scan"


@dataclass(slots=True)
class SessionMeta:
    session_id: str
    started_at_utc_ms: int
    started_at_mono_ms: int
    ended_at_utc_ms: int | None = None
    vehicle_profile: str = "Ford Focus Europa Mk2.5 (2010) 4F27E"
    adapter_info: str = ""
    transport_type: str = TransportType.MOCK
    ecu_trans_address: str = ""
    polling_profile: str = "diag_3_4_max_hz"
    notes: str = ""


@dataclass(slots=True)
class TelemetrySample:
    session_id: str
    ts_mono_ms: int
    ts_utc_ms: int
    rpm: float | None = None
    vss_kmh: float | None = None
    tps_pct: float | None = None
    load_pct: float | None = None
    gear_cmd: int | None = None
    rpm_vss_ratio: float | None = None
    tft_c: float | None = None
    ect_c: float | None = None
    tss_rpm: float | None = None
    oss_rpm: float | None = None
    epc_kpa: float | None = None
    solenoids_mask: int | None = None
    extra_json: str | None = None


@dataclass(slots=True)
class SessionEvent:
    session_id: str
    ts_mono_ms: int
    ts_utc_ms: int
    event_type: str
    label: str
    source: str = EventSource.TOUCH
    notes: str = ""
    event_id: str = ""

    def __post_init__(self) -> None:
        if not self.event_id:
            self.event_id = new_id()


@dataclass(slots=True)
class DtcRecord:
    session_id: str
    ts_mono_ms: int
    ts_utc_ms: int
    trigger: str
    ecu_address: str
    service: str
    code: str
    status_byte: int | None = None
    raw_hex: str = ""
    description: str = ""
    event_id: str | None = None


@dataclass(slots=True)
class TransportMetrics:
    commands_sent: int = 0
    responses_ok: int = 0
    timeouts: int = 0
    errors: int = 0
    bytes_tx: int = 0
    bytes_rx: int = 0
    last_latency_ms: float = 0.0
    avg_latency_ms: float = 0.0

    def record_ok(self, latency_ms: float, tx_bytes: int, rx_bytes: int) -> None:
        self.commands_sent += 1
        self.responses_ok += 1
        self.bytes_tx += tx_bytes
        self.bytes_rx += rx_bytes
        self.last_latency_ms = latency_ms
        n = self.responses_ok
        self.avg_latency_ms += (latency_ms - self.avg_latency_ms) / n

    def record_timeout(self, tx_bytes: int) -> None:
        self.commands_sent += 1
        self.timeouts += 1
        self.bytes_tx += tx_bytes

    def record_error(self, tx_bytes: int) -> None:
        self.commands_sent += 1
        self.errors += 1
        self.bytes_tx += tx_bytes
