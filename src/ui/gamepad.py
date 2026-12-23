"""Non-blocking Linux user-space gamepad listener (/dev/input/js*) for fault marking (no root)."""

from __future__ import annotations

import contextlib
import glob
import os
import select
import struct
import time

from PySide6.QtCore import QThread, Signal

# Linux joystick API event struct: uint32 time, int16 value, uint8 type, uint8 number
_JS_EVENT_FMT = "<IhBB"
_JS_EVENT_SIZE = struct.calcsize(_JS_EVENT_FMT)
_JS_EVENT_BUTTON = 0x01
_JS_EVENT_INIT = 0x80


class GamepadListener(QThread):
    """Listen to Linux /dev/input/js* button presses in a background thread (no root needed).

    On Steam Deck / Ubuntu, pressing any trigger button (A/X/LB/RB by default) emits
    `fault_button_pressed` with debounce to trigger MARCAR FALLA + SNAPSHOT DTC hands-free.
    """

    fault_button_pressed = Signal(int)
    device_status_changed = Signal(str)

    def __init__(
        self,
        trigger_buttons: tuple[int, ...] = (0, 2, 4, 5),
        debounce_ms: int = 600,
        device_glob: str = "/dev/input/js*",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._trigger_buttons = set(trigger_buttons)
        self._debounce_s = max(0.1, debounce_ms / 1000.0)
        self._device_glob = device_glob
        self._stop_requested = False
        self._last_trigger_mono = 0.0

    def stop(self) -> None:
        self._stop_requested = True
        if self.isRunning():
            self.wait(1500)

    def _find_device(self) -> str | None:
        candidates = sorted(glob.glob(self._device_glob))
        return candidates[0] if candidates else None

    def run(self) -> None:
        fd: int | None = None
        active_path: str | None = None

        while not self._stop_requested:
            if fd is None:
                path = self._find_device()
                if path is None:
                    self.msleep(400)
                    continue
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    active_path = path
                    self.device_status_changed.emit(f"Gamepad activo: {path}")
                except OSError:
                    fd = None
                    self.msleep(1000)
                    continue

            try:
                ready, _, _ = select.select([fd], [], [], 0.15)
                if not ready:
                    continue
                data = os.read(fd, _JS_EVENT_SIZE)
                if len(data) < _JS_EVENT_SIZE:
                    continue
                _ts, value, ev_type, number = struct.unpack(_JS_EVENT_FMT, data)
                # Ignore synthetic init events; trigger on rising edge (value == 1)
                if (ev_type & _JS_EVENT_INIT) != 0:
                    continue
                if ev_type == _JS_EVENT_BUTTON and value == 1 and number in self._trigger_buttons:
                    now = time.monotonic()
                    if (now - self._last_trigger_mono) >= self._debounce_s:
                        self._last_trigger_mono = now
                        self.fault_button_pressed.emit(int(number))
            except OSError:
                with contextlib.suppress(OSError):
                    os.close(fd)
                fd = None
                if active_path:
                    self.device_status_changed.emit("Gamepad desconectado")
                    active_path = None
                self.msleep(500)

        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
