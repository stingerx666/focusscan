"""Classic Bluetooth SPP/RFCOMM transports for Linux (AF_BLUETOOTH socket and /dev/rfcomm*)."""

from __future__ import annotations

import asyncio
import contextlib
import glob
import re
import select
import socket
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

_WINDOWS_COM_PATTERN = re.compile(r"^COM\d+$", re.IGNORECASE)


def list_rfcomm_serial_devices() -> list[DiscoveredDevice]:
    """List bound Linux /dev/rfcomm* serial nodes without requiring root."""
    devices: list[DiscoveredDevice] = []
    for path in sorted(glob.glob("/dev/rfcomm*")):
        devices.append(
            DiscoveredDevice(
                name=f"Serial RFCOMM ({path})",
                address=path,
                transport_type=TransportType.RFCOMM_SERIAL,
            )
        )
    return devices


class RfcommSocketTransport(BaseTransport):
    """Direct Classic Bluetooth SPP connection via socket.AF_BLUETOOTH (no sudo / rfcomm bind)."""

    def __init__(self, mac_address: str, channel: int = 1, connect_timeout: float = 8.0) -> None:
        super().__init__(
            transport_type=TransportType.RFCOMM_SOCKET,
            device_info=f"RFCOMM {mac_address} ch:{channel}",
        )
        self.mac_address = mac_address.upper()
        self.channel = channel
        self._connect_timeout = connect_timeout
        self._sock: socket.socket | None = None
        self._lock = asyncio.Lock()

    def _connect_sync(self) -> socket.socket:
        if not hasattr(socket, "AF_BLUETOOTH") or not hasattr(socket, "BTPROTO_RFCOMM"):
            raise TransportError(
                "Esta compilación de Python/SO no expone socket.AF_BLUETOOTH / BTPROTO_RFCOMM"
            )
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        sock.settimeout(self._connect_timeout)
        sock.connect((self.mac_address, self.channel))
        return sock

    async def connect(self) -> None:
        self._state = ConnectionState.CONNECTING
        try:
            self._sock = await asyncio.to_thread(self._connect_sync)
            self._state = ConnectionState.CONNECTED
        except Exception as exc:
            self._state = ConnectionState.ERROR
            await self.disconnect()
            raise TransportError(
                f"No se pudo conectar vía RFCOMM a {self.mac_address} (canal {self.channel}): {exc}"
            ) from exc

    async def disconnect(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(sock.close)
        self._state = ConnectionState.DISCONNECTED

    @staticmethod
    def _drain_rx_sync(sock: socket.socket) -> None:
        """Discard stale unread bytes (e.g., late replies after a timeout) to prevent desync."""
        for _ in range(32):
            try:
                ready, _, _ = select.select([sock], [], [], 0.0)
            except (OSError, TypeError, ValueError):
                break
            if not ready:
                break
            chunk = sock.recv(1024)
            if not chunk:
                raise ConnectionResetError("El adaptador Bluetooth cerró la conexión RFCOMM")

    def _exchange_sync(self, payload: bytes, timeout: float) -> bytes:
        assert self._sock is not None
        self._drain_rx_sync(self._sock)
        self._sock.settimeout(timeout)
        self._sock.sendall(payload)
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RFCOMM read timeout")
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(1024)
            if not chunk:
                raise ConnectionResetError("El adaptador Bluetooth cerró la conexión RFCOMM")
            buf.extend(chunk)
            if b">" in chunk:
                return bytes(buf)

    async def send_command(self, command: str, timeout: float = 2.0) -> str:
        if not self.is_connected or self._sock is None:
            raise TransportNotConnectedError("RfcommSocketTransport no está conectado")

        payload = (command.strip() + "\r").encode("ascii")
        async with self._lock:
            if not self.is_connected or self._sock is None:
                raise TransportNotConnectedError("RfcommSocketTransport no está conectado")
            started = time.monotonic()
            try:
                raw_bytes = await asyncio.to_thread(self._exchange_sync, payload, timeout)
            except TimeoutError as exc:
                self._metrics.record_timeout(len(payload))
                raise TransportTimeoutError(
                    f"Timeout RFCOMM ({timeout:.1f}s) esperando respuesta a '{command}'"
                ) from exc
            except (ConnectionResetError, BrokenPipeError, OSError) as exc:
                self._metrics.record_error(len(payload))
                await self.disconnect()
                raise TransportNotConnectedError(
                    f"Enlace RFCOMM perdido enviando '{command}': {exc}"
                ) from exc
            except Exception as exc:
                self._metrics.record_error(len(payload))
                raise TransportError(f"Error RFCOMM enviando '{command}': {exc}") from exc

            elapsed_ms = (time.monotonic() - started) * 1000.0
            self._metrics.record_ok(elapsed_ms, len(payload), len(raw_bytes))
            return clean_elm_response(raw_bytes.decode("ascii", errors="ignore"))


class RfcommSerialTransport(BaseTransport):
    """Linux serial transport for /dev/rfcomm* (or Linux PTYs) via pyserial."""

    def __init__(self, device_path: str, baudrate: int = 115200) -> None:
        if _WINDOWS_COM_PATTERN.match(device_path.strip()):
            raise ValueError(
                f"Puerto Windows '{device_path}' no permitido; "
                "usa un dispositivo Linux como /dev/rfcomm0"
            )
        super().__init__(
            transport_type=TransportType.RFCOMM_SERIAL,
            device_info=f"Serial {device_path}@{baudrate}",
        )
        self.device_path = device_path
        self.baudrate = baudrate
        self._serial: Any = None
        self._lock = asyncio.Lock()

    def _connect_sync(self) -> Any:
        import serial

        return serial.Serial(
            port=self.device_path,
            baudrate=self.baudrate,
            timeout=0.2,
            write_timeout=1.0,
        )

    async def connect(self) -> None:
        self._state = ConnectionState.CONNECTING
        try:
            self._serial = await asyncio.to_thread(self._connect_sync)
            self._state = ConnectionState.CONNECTED
        except Exception as exc:
            self._state = ConnectionState.ERROR
            await self.disconnect()
            raise TransportError(f"No se pudo abrir {self.device_path}: {exc}") from exc

    async def disconnect(self) -> None:
        ser = self._serial
        self._serial = None
        if ser is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(ser.close)
        self._state = ConnectionState.DISCONNECTED

    def _exchange_sync(self, payload: bytes, timeout: float) -> bytes:
        assert self._serial is not None
        self._serial.reset_input_buffer()
        self._serial.write(payload)
        self._serial.flush()
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Serial RFCOMM read timeout")
            self._serial.timeout = min(0.1, remaining)
            chunk = self._serial.read(256)
            if chunk:
                buf.extend(chunk)
                if b">" in chunk:
                    return bytes(buf)

    async def send_command(self, command: str, timeout: float = 2.0) -> str:
        if not self.is_connected or self._serial is None:
            raise TransportNotConnectedError("RfcommSerialTransport no está conectado")

        payload = (command.strip() + "\r").encode("ascii")
        async with self._lock:
            if not self.is_connected or self._serial is None:
                raise TransportNotConnectedError("RfcommSerialTransport no está conectado")
            started = time.monotonic()
            try:
                raw_bytes = await asyncio.to_thread(self._exchange_sync, payload, timeout)
            except TimeoutError as exc:
                self._metrics.record_timeout(len(payload))
                raise TransportTimeoutError(
                    f"Timeout serial ({timeout:.1f}s) esperando respuesta a '{command}'"
                ) from exc
            except OSError as exc:
                self._metrics.record_error(len(payload))
                await self.disconnect()
                raise TransportNotConnectedError(
                    f"Dispositivo serial perdido enviando '{command}': {exc}"
                ) from exc
            except Exception as exc:
                self._metrics.record_error(len(payload))
                if type(exc).__name__ == "SerialException":
                    await self.disconnect()
                    raise TransportNotConnectedError(
                        f"Enlace serial RFCOMM perdido enviando '{command}': {exc}"
                    ) from exc
                raise TransportError(f"Error serial enviando '{command}': {exc}") from exc

            elapsed_ms = (time.monotonic() - started) * 1000.0
            self._metrics.record_ok(elapsed_ms, len(payload), len(raw_bytes))
            return clean_elm_response(raw_bytes.decode("ascii", errors="ignore"))
