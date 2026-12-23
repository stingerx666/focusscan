"""Decoupled Bluetooth and simulated transport layer for FocusScan."""

from transport.base import (
    BaseTransport,
    DiscoveredDevice,
    TransportError,
    TransportNotConnectedError,
    TransportTimeoutError,
    clean_elm_response,
)
from transport.ble import BleTransport, discover_ble_adapters
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig, Simulated4F27EState
from transport.rfcomm import (
    RfcommSerialTransport,
    RfcommSocketTransport,
    list_rfcomm_serial_devices,
)

__all__ = [
    "BaseTransport",
    "BleTransport",
    "DiscoveredDevice",
    "MockElm327Transport",
    "MockScenarioConfig",
    "RfcommSerialTransport",
    "RfcommSocketTransport",
    "Simulated4F27EState",
    "TransportError",
    "TransportNotConnectedError",
    "TransportTimeoutError",
    "clean_elm_response",
    "discover_ble_adapters",
    "list_rfcomm_serial_devices",
]
