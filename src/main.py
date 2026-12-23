"""Unified CLI and PySide6 GUI launcher for FocusScan (Ubuntu & SteamOS / Steam Deck)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from config import load_pid_config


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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config = load_pid_config(args.config)

    from PySide6.QtWidgets import QApplication

    from ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(
        config=config,
        default_mock=args.mock,
        default_scenario=args.scenario,
        steamdeck_mode=args.steamdeck,
        enable_gamepad=not args.no_gamepad,
    )
    window.show()

    if args.mock:
        window.controls.connect_button.click()

    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
