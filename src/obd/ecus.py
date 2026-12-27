"""Autodetection of Ford 4F27E transmission module (TCM 7E1 vs PCM 7E0) and ATSH optimization."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import Any

from config import FocusScanConfig
from obd.elm327 import Elm327Client, ObdProtocolError
from obd.pids import SignalDecoder
from transport.base import TransportError, TransportNotConnectedError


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
    pcm_obd_ok: bool = True


async def _probe_pcm_obd_header(
    client: Elm327Client,
    decoder: SignalDecoder,
    config: FocusScanConfig,
) -> tuple[str, bool]:
    """Detect whether PCM answers standard Mode 01 on physical 7E0 or functional 7DF only.

    Some Ford Focus Mk2.5 (2010) PCM calibrations reject Mode 01 on physical 7E0 with
    7F 01 11 (serviceNotSupported) while responding normally to functional 7DF.
    """
    veh = config.vehicle
    candidates: list[str] = [veh.pcm_tx]
    if veh.functional_tx not in candidates:
        candidates.append(veh.functional_tx)

    for tx_addr in candidates:
        # Try standard PID 010C (RPM) first, then 0100 (supported PIDs bitmap)
        try:
            await decoder.read_signal(client, "rpm", tx_header=tx_addr, timeout=1.2)
            return tx_addr, True
        except (ObdProtocolError, TransportError, ValueError):
            pass
        try:
            payload = await client.request_bytes(
                "0100", tx_header=tx_addr, timeout=1.2, expected_frames=1
            )
            if payload.startswith(b"\x41\x00"):
                return tx_addr, True
        except (ObdProtocolError, TransportError, ValueError):
            continue

    return veh.pcm_tx, False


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
    """Probe PCM Mode 01 addressing (7E0 vs 7DF) and TCM (7E1) / PCM (7E0) 4F27E DIDs."""
    dec = decoder or SignalDecoder(config)
    veh = config.vehicle

    pcm_tx, pcm_obd_ok = await _probe_pcm_obd_header(client, dec, config)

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
        if pcm_tx != veh.pcm_tx:
            module_name = f"{module_name} · PCM {pcm_tx}"
        elif not pcm_obd_ok:
            module_name = f"{module_name} · PCM sin resp."

        return DetectedEcuProfile(
            pcm_tx=pcm_tx,
            pcm_rx=veh.pcm_rx,
            trans_tx=trans_tx,
            trans_rx=trans_rx,
            trans_module_name=module_name,
            gear_cmd_supported=gear_hit is not None,
            tft_signal_key=tft_key,
            tft_did=tft_did,
            supported_optional_signals=optional_by_ecu.get(trans_tx, []),
            tft_tx=tft_tx,
            pcm_obd_ok=pcm_obd_ok,
        )

    # Fallback when neither TCM nor PCM answers Mode 22 (standard OBD2-only fallback)
    fallback_label = (
        f"PCM ({pcm_tx} sin DIDs 4F27E)"
        if pcm_obd_ok
        else f"PCM ({pcm_tx} sin respuesta OBD2/4F27E)"
    )
    return DetectedEcuProfile(
        pcm_tx=pcm_tx,
        pcm_rx=veh.pcm_rx,
        trans_tx=veh.pcm_tx,
        trans_rx=veh.pcm_rx,
        trans_module_name=fallback_label,
        gear_cmd_supported=False,
        tft_signal_key=None,
        tft_did=None,
        pcm_obd_ok=pcm_obd_ok,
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


def _extract_ascii(raw: bytes) -> str:
    """Extract clean printable ASCII characters from ECU identification payloads."""
    chars = [chr(b) for b in raw if 0x20 <= b <= 0x7E]
    return "".join(chars).strip()


async def read_tcm_hidden_metadata(
    client: Elm327Client,
    trans_tx: str = "7E1",
    trans_rx: str = "7E9",
) -> dict[str, Any]:
    """Capture one-time hidden TCM identity & OBD2 counters (0904, 1A80, 011F/30/31/33/42, E2xx).

    Runs strictly read-only at session start and always restores CAN header & RX filter.
    """
    previous_header = client.current_tx_header
    meta: dict[str, Any] = {}

    try:
        # 1. Mode 09 Cal ID + Mode 01 TCM hidden counters via functional 7DF isolated to trans_rx
        await client.set_header("7DF", rx_filter=trans_rx, use_rx_filter=True)

        try:
            cal_bytes = await client.request_bytes("0904", timeout=1.5)
            if cal_bytes.startswith(b"\x49\x04") and len(cal_bytes) > 3:
                cal_id = _extract_ascii(cal_bytes[3:])
                if cal_id:
                    meta["cal_id"] = cal_id
        except TransportNotConnectedError:
            raise
        except (ObdProtocolError, TransportError, ValueError):
            pass

        counter_specs: tuple[tuple[str, str, bytes], ...] = (
            ("runtime_s", "011F", b"\x41\x1f"),
            ("dist_mil_km", "0121", b"\x41\x21"),
            ("warmups_since_clear", "0130", b"\x41\x30"),
            ("dist_since_clear_km", "0131", b"\x41\x31"),
            ("baro_kpa", "0133", b"\x41\x33"),
            ("tcm_vpwr_v", "0142", b"\x41\x42"),
        )
        for key, cmd_hex, prefix in counter_specs:
            try:
                payload = await client.request_bytes(cmd_hex, timeout=0.8, expected_frames=1)
                if not payload.startswith(prefix):
                    continue
                body = payload[len(prefix) :]
                if not body:
                    continue
                val = int.from_bytes(body, "big", signed=False)
                meta[key] = round(val * 0.001, 3) if key == "tcm_vpwr_v" else val
            except TransportNotConnectedError:
                raise
            except (ObdProtocolError, TransportError, ValueError):
                continue

        # 2. Physical TCM KWP/Ford identity DIDs (1A80, 22E21A, 22E200, 22E217)
        await client.set_header(trans_tx, rx_filter=trans_rx, use_rx_filter=True)

        try:
            kwp_id = await client.request_bytes("1A80", timeout=1.5)
            if kwp_id.startswith(b"\x5a\x80"):
                hw_str = _extract_ascii(kwp_id[2:])
                if hw_str:
                    meta["kwp_1a80"] = hw_str
        except TransportNotConnectedError:
            raise
        except (ObdProtocolError, TransportError, ValueError):
            pass

        for key, cmd_hex, prefix in (
            ("part_prefix", "22E21A", b"\x62\xe2\x1a"),
            ("cfg_e200", "22E200", b"\x62\xe2\x00"),
            ("cfg_e217", "22E217", b"\x62\xe2\x17"),
        ):
            try:
                payload = await client.request_bytes(cmd_hex, timeout=0.8, expected_frames=1)
                if not payload.startswith(prefix):
                    continue
                body = payload[len(prefix) :]
                if key == "part_prefix":
                    txt = _extract_ascii(body)
                    if txt:
                        meta[key] = txt
                elif body:
                    meta[key] = body.hex().upper()
            except TransportNotConnectedError:
                raise
            except (ObdProtocolError, TransportError, ValueError):
                continue
    finally:
        with contextlib.suppress(Exception):
            await client.set_header(previous_header, rx_filter=None, use_rx_filter=True)

    return meta
