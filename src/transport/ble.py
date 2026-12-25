"""Bluetooth Low Energy (BLE) transport for Linux BlueZ using bleak."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from models import ConnectionState, TransportType
from transport.base import (
    BaseTransport,
    DiscoveredDevice,
    TransportError,
    TransportNotConnectedError,
    TransportTimeoutError,
    clean_elm_response,
)

# Common GATT (write_uuid, notify_uuid) profiles for ELM327 BLE & Vgate vLinker FD+/MC+
KNOWN_OBD_GATT_PROFILES: tuple[tuple[str, str], ...] = (
    # Vgate vLinker / standard FFF0 OBD2 BLE
    ("0000fff2-0000-1000-8000-00805f9b34fb", "0000fff1-0000-1000-8000-00805f9b34fb"),
    # Generic HM-10 / ELM327 BLE FFE0
    ("0000ffe1-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb"),
    # Microchip / IOSiX / vLinker alternate GATT
    ("e7810a71-73ae-499d-8c15-faa9aef0c3f2", "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f"),
    # Nordic UART Service (NUS)
    ("6e400002-b5a3-f393-e0a9-e50e24dcca9e", "6e400003-b5a3-f393-e0a9-e50e24dcca9e"),
)


async def discover_ble_adapters(timeout: float = 5.0) -> list[DiscoveredDevice]:
    """Scan nearby BLE devices via BlueZ without requiring root privileges."""
    from bleak import BleakScanner

    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    discovered: list[DiscoveredDevice] = []
    for _addr, (dev, adv) in devices.items():
        name = dev.name or adv.local_name or "BLE desconocido"
        discovered.append(
            DiscoveredDevice(
                name=name,
                address=dev.address,
                transport_type=TransportType.BLE,
                rssi=adv.rssi,
            )
        )
    discovered.sort(key=lambda d: (d.rssi is None, -(d.rssi or -999)))
    return discovered


class BleTransport(BaseTransport):
    """Non-blocking BLE GATT transport backed by bleak on Linux BlueZ."""

    def __init__(
        self,
        address: str,
        write_uuid: str | None = None,
        notify_uuid: str | None = None,
        connect_timeout: float = 10.0,
    ) -> None:
        super().__init__(transport_type=TransportType.BLE, device_info=f"BLE {address}")
        self.address = address
        self._preferred_write_uuid = write_uuid.lower() if write_uuid else None
        self._preferred_notify_uuid = notify_uuid.lower() if notify_uuid else None
        self._connect_timeout = connect_timeout

        self._client: Any = None
        self._write_char: str | None = None
        self._notify_char: str | None = None
        self._write_with_response: bool = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._rx_buffer = bytearray()
        self._prompt_event = asyncio.Event()

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        self._rx_buffer.extend(data)
        if b">" in data:
            self._prompt_event.set()

    def _on_disconnected(self, _client: Any) -> None:
        self._state = ConnectionState.DISCONNECTED
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._prompt_event.set)
        else:
            self._prompt_event.set()

    @staticmethod
    def _needs_write_response(props: set[str]) -> bool:
        """Use write-without-response only when explicitly supported by the GATT characteristic."""
        if "write-without-response" in props:
            return False
        return "write" in props

    def _resolve_characteristics(self, services: Any) -> tuple[str, str]:
        available: dict[str, set[str]] = {}
        for service in services:
            for char in service.characteristics:
                available[char.uuid.lower()] = set(char.properties)

        if self._preferred_write_uuid and self._preferred_notify_uuid:
            props = available.get(self._preferred_write_uuid, set())
            self._write_with_response = self._needs_write_response(props)
            return self._preferred_write_uuid, self._preferred_notify_uuid

        for write_uuid, notify_uuid in KNOWN_OBD_GATT_PROFILES:
            if write_uuid in available and notify_uuid in available:
                self._write_with_response = self._needs_write_response(available[write_uuid])
                return write_uuid, notify_uuid

        # Generic fallback: pick first writable and first notifiable characteristic
        write_fallback = next(
            (
                u
                for u, props in available.items()
                if "write" in props or "write-without-response" in props
            ),
            None,
        )
        notify_fallback = next(
            (u for u, props in available.items() if "notify" in props or "indicate" in props),
            None,
        )
        if write_fallback and notify_fallback:
            self._write_with_response = self._needs_write_response(available[write_fallback])
            return write_fallback, notify_fallback

        raise TransportError(
            f"No se encontraron características GATT compatibles (write/notify) en {self.address}"
        )

    async def connect(self) -> None:
        from bleak import BleakClient

        self._state = ConnectionState.CONNECTING
        self._loop = asyncio.get_running_loop()
        try:
            client = BleakClient(
                self.address,
                timeout=self._connect_timeout,
                disconnected_callback=self._on_disconnected,
            )
            await client.connect()
            # Store client immediately so partial setup failure disconnects cleanly
            self._client = client
            write_uuid, notify_uuid = self._resolve_characteristics(client.services)
            self._write_char = write_uuid
            self._notify_char = notify_uuid
            self._rx_buffer.clear()
            self._prompt_event.clear()
            await client.start_notify(notify_uuid, self._on_notify)
            self._state = ConnectionState.CONNECTED
        except Exception as exc:
            self._state = ConnectionState.ERROR
            await self.disconnect()
            raise TransportError(f"Error al conectar BLE {self.address}: {exc}") from exc

    async def disconnect(self) -> None:
        client = self._client
        self._client = None
        notify_char = self._notify_char
        self._write_char = None
        self._notify_char = None
        if client is not None:
            try:
                if notify_char and getattr(client, "is_connected", False):
                    await client.stop_notify(notify_char)
            except Exception:
                pass
            try:
                if getattr(client, "is_connected", False):
                    await client.disconnect()
            except Exception:
                pass
        self._state = ConnectionState.DISCONNECTED

    async def send_command(self, command: str, timeout: float = 2.0) -> str:
        if not self.is_connected or self._client is None or self._write_char is None:
            raise TransportNotConnectedError("BleTransport no está conectado")

        payload = (command.strip() + "\r").encode("ascii")
        async with self._lock:
            if not self.is_connected or self._client is None or self._write_char is None:
                raise TransportNotConnectedError("BleTransport se desconectó")
            self._rx_buffer.clear()
            self._prompt_event.clear()
            started = time.monotonic()
            try:
                await self._client.write_gatt_char(
                    self._write_char,
                    payload,
                    response=self._write_with_response,
                )
                await asyncio.wait_for(self._prompt_event.wait(), timeout=timeout)
            except TimeoutError as exc:
                self._metrics.record_timeout(len(payload))
                raise TransportTimeoutError(
                    f"Timeout BLE ({timeout:.1f}s) esperando respuesta a '{command}'"
                ) from exc
            except Exception as exc:
                self._metrics.record_error(len(payload))
                if self._client is not None and not getattr(self._client, "is_connected", True):
                    self._state = ConnectionState.DISCONNECTED
                raise TransportError(f"Error BLE enviando '{command}': {exc}") from exc

            if not self.is_connected:
                self._metrics.record_error(len(payload))
                raise TransportNotConnectedError(
                    f"El adaptador BLE {self.address} se desconectó durante '{command}'"
                )

            raw_bytes = bytes(self._rx_buffer)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            self._metrics.record_ok(elapsed_ms, len(payload), len(raw_bytes))
            return clean_elm_response(raw_bytes.decode("ascii", errors="ignore"))
