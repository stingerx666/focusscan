"""Abstract transport interface, connection state, metrics, and response normalization."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Self

from models import ConnectionState, TransportMetrics, TransportType


class TransportError(RuntimeError):
    """Base error raised by transport implementations."""


class TransportNotConnectedError(TransportError):
    """Raised when sending a command on a disconnected transport."""


class TransportTimeoutError(TransportError):
    """Raised when an adapter does not reply with prompt '>' before timeout."""


@dataclass(slots=True)
class DiscoveredDevice:
    name: str
    address: str
    transport_type: TransportType
    rssi: int | None = None


def clean_elm_response(raw: str) -> str:
    """Normalize ELM327/STN response lines and strip the trailing '>' prompt."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in normalized.split("\n"):
        cleaned = line.replace(">", "").strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


class BaseTransport(ABC):
    """Asynchronous transport contract decoupled from OBD/UDS logic and Qt UI."""

    def __init__(self, transport_type: TransportType, device_info: str = "") -> None:
        self._transport_type = transport_type
        self._state = ConnectionState.DISCONNECTED
        self._metrics = TransportMetrics()
        self._device_info = device_info

    @property
    def transport_type(self) -> TransportType:
        return self._transport_type

    @property
    def state(self) -> ConnectionState:
        return self._state

    @property
    def is_connected(self) -> bool:
        return self._state == ConnectionState.CONNECTED

    @property
    def metrics(self) -> TransportMetrics:
        return self._metrics

    @property
    def device_info(self) -> str:
        return self._device_info

    @abstractmethod
    async def connect(self) -> None:
        """Open transport connection."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close transport connection cleanly."""

    @abstractmethod
    async def send_command(self, command: str, timeout: float = 2.0) -> str:
        """Send an AT/OBD/UDS command and return cleaned response text."""

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.disconnect()
