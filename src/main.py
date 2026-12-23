"""CLI entry point for FocusScan (GUI launched in Milestone 3)."""

from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="focusscan",
        description="FocusScan — Diagnóstico y telemetría 4F27E (Ford Focus Mk2.5 2010)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Usar simulador MockElm327Transport (sin adaptador Bluetooth físico)",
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
        help="Optimizar geometría y controles táctiles para Steam Deck (1280x800)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    print(
        f"FocusScan core inicializado (mock={args.mock}, scenario={args.scenario}, "
        f"steamdeck={args.steamdeck}). La GUI PySide6 se activa en el Hito 3."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
