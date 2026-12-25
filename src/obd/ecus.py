"""Autodetection of Ford 4F27E transmission module (TCM 7E1 vs PCM 7E0) and ATSH optimization."""

from __future__ import annotations

from dataclasses import dataclass, field

from config import FocusScanConfig
from obd.elm327 import Elm327Client, ObdProtocolError
from obd.pids import SignalDecoder
from transport.base import TransportError


@dataclass(slots=True)
class DetectedEcuProfile:
    pcm_tx: str
    pcm_rx: str
    trans_tx: str
    trans_rx: str
    trans_module_name: str
    gear_cmd_supported: bool
    tft_signal_key: str | None = None
    tft_did: str | None = None
    supported_optional_signals: list[str] = field(default_factory=list)
    tft_tx: str | None = None


async def _probe_tft_on_ecu(
    client: Elm327Client,
    decoder: SignalDecoder,
    config: FocusScanConfig,
    tx_header: str,
) -> tuple[str | None, str | None]:
    """Try primary TFT DID (221674) and automatically fall back to secondary DID (221E1C)."""
    cal = config.tft_calibration
    for candidate_key in (cal.primary_signal, cal.fallback_signal):
        if candidate_key not in config.signals:
            continue
        try:
            temp_c = await decoder.read_signal(client, candidate_key, tx_header=tx_header)
            if cal.is_plausible(temp_c):
                return candidate_key, config.signals[candidate_key].command
        except (ObdProtocolError, TransportError, ValueError):
            continue
    return None, None


async def autodetect_transmission_ecu(
    client: Elm327Client,
    config: FocusScanConfig,
    decoder: SignalDecoder | None = None,
    probe_optional: bool = False,
) -> DetectedEcuProfile:
    """Probe TCM (7E1/7E9) first, then PCM (7E0/7E8), to locate 4F27E gear & TFT DIDs."""
    dec = decoder or SignalDecoder(config)
    veh = config.vehicle

    candidates = [
        ("TCM", veh.tcm_tx, veh.tcm_rx),
        ("PCM", veh.pcm_tx, veh.pcm_rx),
    ]

    gear_hit: tuple[str, str, str] | None = None
    tft_hit: tuple[str, str, str, str, str] | None = None
    optional_by_ecu: dict[str, list[str]] = {}

    for role_name, tx_addr, rx_addr in candidates:
        gear_ok = False
        try:
            gear_raw = await dec.read_signal(client, "gear_cmd", tx_header=tx_addr)
            dec.decode_gear(gear_raw)
            gear_ok = True
        except (ObdProtocolError, TransportError, ValueError):
            gear_ok = False

        tft_key: str | None = None
        tft_did: str | None = None
        if tft_hit is None:
            tft_key, tft_did = await _probe_tft_on_ecu(client, dec, config, tx_addr)

        if gear_ok and gear_hit is None:
            gear_hit = (role_name, tx_addr, rx_addr)
        if tft_key is not None and tft_did is not None and tft_hit is None:
            tft_hit = (role_name, tx_addr, rx_addr, tft_key, tft_did)

        if probe_optional and (gear_ok or tft_key is not None):
            opt_ok: list[str] = []
            for sig_key, sig in config.signals.items():
                if not sig.optional or sig_key == config.tft_calibration.fallback_signal:
                    continue
                try:
                    await dec.read_signal(client, sig_key, tx_header=tx_addr)
                    opt_ok.append(sig_key)
                except (ObdProtocolError, TransportError, ValueError):
                    continue
            optional_by_ecu[tx_addr] = opt_ok

        # Fast-path exit when both gear & TFT were verified on this ECU
        if gear_hit is not None and tft_hit is not None:
            break

    if gear_hit is not None or tft_hit is not None:
        primary = gear_hit if gear_hit is not None else (tft_hit[0], tft_hit[1], tft_hit[2])  # type: ignore[index]
        role_name, trans_tx, trans_rx = primary
        tft_tx = tft_hit[1] if tft_hit is not None else None
        tft_key = tft_hit[3] if tft_hit is not None else None
        tft_did = tft_hit[4] if tft_hit is not None else None

        module_name = f"{role_name} ({trans_tx})"
        if tft_tx is not None and tft_tx != trans_tx:
            module_name = f"{role_name} ({trans_tx}) + TFT ({tft_tx})"

        return DetectedEcuProfile(
            pcm_tx=veh.pcm_tx,
            pcm_rx=veh.pcm_rx,
            trans_tx=trans_tx,
            trans_rx=trans_rx,
            trans_module_name=module_name,
            gear_cmd_supported=gear_hit is not None,
            tft_signal_key=tft_key,
            tft_did=tft_did,
            supported_optional_signals=optional_by_ecu.get(trans_tx, []),
            tft_tx=tft_tx,
        )

    # Fallback when neither TCM nor PCM answers Mode 22 (standard OBD2-only fallback)
    return DetectedEcuProfile(
        pcm_tx=veh.pcm_tx,
        pcm_rx=veh.pcm_rx,
        trans_tx=veh.pcm_tx,
        trans_rx=veh.pcm_rx,
        trans_module_name=f"PCM ({veh.pcm_tx} sin DIDs 4F27E)",
        gear_cmd_supported=False,
        tft_signal_key=None,
        tft_did=None,
    )


def resolve_tx_header(
    signal_key: str,
    detected: DetectedEcuProfile,
    config: FocusScanConfig,
) -> str:
    """Resolve CAN TX address for a signal using autodetected transmission ECU."""
    if signal_key == detected.tft_signal_key and detected.tft_tx:
        return detected.tft_tx
    sig = config.signals[signal_key]
    if sig.ecu == "trans":
        return detected.trans_tx
    if sig.ecu == "pcm":
        return detected.pcm_tx
    return config.vehicle.functional_tx


def group_signals_by_header(
    signal_keys: list[str],
    detected: DetectedEcuProfile,
    config: FocusScanConfig,
) -> list[tuple[str, str]]:
    """Order (signal_key, tx_header) grouped by ECU header to minimize ATSH switches per cycle."""
    buckets: dict[str, list[str]] = {}
    order: list[str] = []
    for key in signal_keys:
        hdr = resolve_tx_header(key, detected, config)
        if hdr not in buckets:
            buckets[hdr] = []
            order.append(hdr)
        buckets[hdr].append(key)

    grouped: list[tuple[str, str]] = []
    for hdr in order:
        for key in buckets[hdr]:
            grouped.append((key, hdr))
    return grouped
