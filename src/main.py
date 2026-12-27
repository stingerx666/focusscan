"""Unified CLI and PySide6 GUI launcher for FocusScan (Ubuntu & SteamOS / Steam Deck)."""

from __future__ import annotations

import argparse
import contextlib
import faulthandler
import sys
from pathlib import Path
from typing import TextIO

from config import ensure_user_dirs, load_pid_config

_CRASH_LOG_HANDLE: TextIO | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="focusscan",
        description="FocusScan — Diagnóstico y telemetría 4F27E (Ford Focus Mk2.5 2010)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Seleccionar y auto-conectar el simulador MockElm327Transport (sin Bluetooth físico)",
    )
    parser.add_argument(
        "--scenario",
        default="slip_3_loss_4",
        choices=["normal", "slip_3_loss_4"],
        help="Escenario del simulador Mock 4F27E",
    )
    parser.add_argument(
        "--steamdeck",
        action="store_true",
        help="Optimizar ventana y controles táctiles para Steam Deck (1280x800)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Ruta opcional a un archivo TOML personalizado de PIDs/DIDs",
    )
    parser.add_argument(
        "--no-gamepad",
        action="store_true",
        help="Desactivar escucha de gamepad Linux (/dev/input/js*)",
    )
    parser.add_argument(
        "--rfcomm",
        type=str,
        default=None,
        metavar="MAC",
        help="Seleccionar y auto-conectar Bluetooth Clásico RFCOMM por dirección MAC",
    )
    parser.add_argument(
        "--ble",
        type=str,
        default=None,
        metavar="ADDR",
        help="Seleccionar y auto-conectar adaptador Bluetooth BLE por dirección",
    )
    return parser


def _install_crash_handler() -> None:
    """Enable Python faulthandler to stderr and ~/.local/share/focusscan/crash.log."""
    global _CRASH_LOG_HANDLE
    faulthandler.enable(all_threads=True)
    with contextlib.suppress(OSError):
        _, sessions_dir, _ = ensure_user_dirs()
        crash_log = sessions_dir.parent / "crash.log"
        _CRASH_LOG_HANDLE = crash_log.open("a", encoding="utf-8")
        faulthandler.enable(file=_CRASH_LOG_HANDLE, all_threads=True)


def main(argv: list[str] | None = None) -> int:
    _install_crash_handler()
    parser = build_parser()
    args = parser.parse_args(argv)

    config = load_pid_config(args.config)

    from PySide6.QtWidgets import QApplication

    from models import TransportType
    from ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(
        config=config,
        default_mock=args.mock,
        default_scenario=args.scenario,
        steamdeck_mode=args.steamdeck,
        enable_gamepad=not args.no_gamepad,
    )
    if args.rfcomm and not args.mock:
        idx = window.controls.transport_combo.findData(TransportType.RFCOMM_SOCKET)
        if idx >= 0:
            window.controls.transport_combo.setCurrentIndex(idx)
        window.controls.mac_input.setText(args.rfcomm.strip().upper())
    elif args.ble and not args.mock:
        idx = window.controls.transport_combo.findData(TransportType.BLE)
        if idx >= 0:
            window.controls.transport_combo.setCurrentIndex(idx)
        window.controls.address_combo.setEditText(args.ble.strip())

    window.show()

    if args.mock or args.rfcomm or args.ble:
        window.controls.connect_button.click()

    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
