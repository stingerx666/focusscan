"""OBD2 (Mode 03/07) and UDS (19 02 FF) DTC reader, decoder, and offline Ford 4F27E dictionary."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field

from models import DtcRecord, now_timestamps
from obd.elm327 import Elm327Client, ObdProtocolError, parse_obd_response
from transport.base import TransportError, TransportNotConnectedError

_DTC_PREFIXES = ("P", "C", "B", "U")

FORD_4F27E_DTC_CATALOG: dict[str, str] = {
    "P0700": "Solicitud de testigo MIL desde el sistema de control de transmisión (TCM)",
    "P0705": "Falla en circuito del sensor de rango de transmisión (TR/PRNDL)",
    "P0706": "Rango/rendimiento del circuito del sensor de rango de transmisión (TR)",
    "P0707": "Señal baja en circuito del sensor de rango de transmisión",
    "P0708": "Señal alta en circuito del sensor de rango de transmisión",
    "P0710": "Falla en circuito del sensor de temperatura del fluido de transmisión (TFT)",
    "P0711": "Rango/rendimiento del sensor TFT",
    "P0712": "Señal baja (cortocircuito) en sensor TFT",
    "P0713": "Señal alta (circuito abierto) en sensor TFT",
    "P0715": "Falla en circuito del sensor de velocidad de turbina (TSS)",
    "P0717": "Sin señal del sensor de velocidad de turbina (TSS)",
    "P0720": "Falla en circuito del sensor de velocidad de eje de salida (OSS)",
    "P0722": "Sin señal del sensor de velocidad de eje de salida (OSS)",
    "P0730": "Relación de engranaje incorrecta (patinamiento general 4F27E)",
    "P0731": "Relación de engranaje incorrecta en 1.ª velocidad",
    "P0732": "Relación de engranaje incorrecta en 2.ª velocidad",
    "P0733": (
        "Relación de engranaje incorrecta en 3.ª velocidad (posible fuga circuito 3-4 / end cover)"
    ),
    "P0734": (
        "Relación de engranaje incorrecta en 4.ª velocidad (pérdida 4.ª / banda OD / end cover)"
    ),
    "P0740": "Falla en circuito del embrague del convertidor de par (TCC)",
    "P0741": "Rendimiento o atascamiento en apagado del embrague del convertidor de par (TCC)",
    "P0743": "Falla eléctrica en solenoide del convertidor de par (TCC)",
    "P0744": "Falla intermitente en circuito del convertidor de par (TCC)",
    "P0745": "Falla en solenoide de control de presión de línea (EPC)",
    "P0748": "Falla eléctrica en solenoide de presión de línea (EPC)",
    "P0750": "Falla en solenoide de cambio A (SSA)",
    "P0751": "Rendimiento / atascado apagado en solenoide de cambio A (SSA)",
    "P0752": "Atascado encendido en solenoide de cambio A (SSA)",
    "P0753": "Falla eléctrica en circuito del solenoide de cambio A (SSA)",
    "P0755": "Falla en solenoide de cambio B (SSB)",
    "P0756": "Rendimiento / atascado apagado en solenoide de cambio B (SSB)",
    "P0758": "Falla eléctrica en circuito del solenoide de cambio B (SSB)",
    "P0760": "Falla en solenoide de cambio C (SSC)",
    "P0761": "Rendimiento / atascado apagado en solenoide de cambio C (SSC)",
    "P0763": "Falla eléctrica en circuito del solenoide de cambio C (SSC)",
    "P0765": "Falla en solenoide de cambio D (SSD)",
    "P0766": "Rendimiento / atascado apagado en solenoide de cambio D (SSD)",
    "P0768": "Falla eléctrica en circuito del solenoide de cambio D (SSD)",
    "P0770": "Falla en solenoide de cambio E (SSE)",
    "P0771": "Rendimiento / atascado apagado en solenoide de cambio E (SSE)",
    "P0773": "Falla eléctrica en circuito del solenoide de cambio E (SSE)",
    "P0775": "Falla en solenoide de control de presión B",
    "P0778": "Falla eléctrica en solenoide de control de presión B",
    "P0841": "Rango/rendimiento del sensor/interruptor de presión de fluido A",
    "P0882": "Tensión de alimentación baja hacia TCM",
    "P0883": "Tensión de alimentación alta hacia TCM",
    "P0894": "Deslizamiento detectado en componente interno de transmisión",
    "P1700": "Falla indeterminada de transmisión (falla en neutral)",
    "P1702": "Falla intermitente en circuito de sensor de rango de transmisión (TRS)",
    "P1705": "Sensor TRS fuera de rango en autodiagnóstico",
    "P1711": "Sensor TFT fuera de rango en autodiagnóstico",
    "P1744": "Deslizamiento excesivo del sistema de embrague del convertidor de par (TCC)",
    "P1780": "Interruptor de cancelación de sobremarcha (O/D) fuera de rango",
    "U0073": "Bus de comunicación CAN apagado (Bus Off)",
    "U0100": "Pérdida de comunicación con módulo de control del motor (PCM/ECM)",
    "U0101": "Pérdida de comunicación con módulo de control de transmisión (TCM)",
    "U0121": "Pérdida de comunicación con módulo ABS",
    "U0401": "Datos no válidos recibidos desde PCM/ECM",
    "U0402": "Datos no válidos recibidos desde TCM",
}


@dataclass(slots=True)
class UdsDtcEntry:
    code: str
    base_code: str
    ftb: int
    status_byte: int
    status_flags: list[str]


def decode_sae_dtc(byte0: int, byte1: int) -> str | None:
    """Decode two SAE J2012 bytes into a 5-character DTC (e.g. 'P0733'), or None for 00 00."""
    if byte0 == 0x00 and byte1 == 0x00:
        return None
    prefix = _DTC_PREFIXES[(byte0 & 0xC0) >> 6]
    digit2 = (byte0 & 0x30) >> 4
    digit3 = byte0 & 0x0F
    digit4 = (byte1 & 0xF0) >> 4
    digit5 = byte1 & 0x0F
    return f"{prefix}{digit2:X}{digit3:X}{digit4:X}{digit5:X}"


def decode_uds_status_flags(status_byte: int) -> list[str]:
    """Decode ISO 14229-1 UDS DTC status mask bits into human-readable labels."""
    bit_names = (
        (0x01, "testFailed"),
        (0x02, "testFailedThisOperationCycle"),
        (0x04, "pendingDTC"),
        (0x08, "confirmedDTC"),
        (0x10, "testNotCompletedSinceLastClear"),
        (0x20, "testFailedSinceLastClear"),
        (0x40, "testNotCompletedThisOperationCycle"),
        (0x80, "warningIndicatorRequested"),
    )
    return [name for mask, name in bit_names if status_byte & mask]


def decode_kwp_status_flags(status_byte: int) -> list[str]:
    """Decode ISO 14230 / Ford KWP2000 (Service 18) status byte without UDS misinterpretation."""
    flags: list[str] = []
    if status_byte & 0x80:
        flags.append("kwpWarningLamp")
    if status_byte & 0x40:
        flags.append("kwpValidated")
    if status_byte & 0x20:
        flags.append("kwpPresent")
    if not flags:
        flags.append(f"kwpStatus=0x{status_byte:02X}")
    return flags


def describe_dtc(code: str) -> str:
    """Return offline Spanish description for Ford 4F27E/OBD2/UDS DTCs."""
    upper = code.upper()
    if upper in FORD_4F27E_DTC_CATALOG:
        return FORD_4F27E_DTC_CATALOG[upper]
    base = upper.split("-", 1)[0]
    if base in FORD_4F27E_DTC_CATALOG:
        return FORD_4F27E_DTC_CATALOG[base]
    prefix_desc = {
        "P": "Código de tren motriz / transmisión",
        "C": "Código de chasis",
        "B": "Código de carrocería",
        "U": "Código de red de comunicación CAN",
    }
    return prefix_desc.get(base[:1], "Código de falla OBD2/UDS")


def parse_obd_mode03_07(payload: bytes, expected_response_sid: int) -> list[str]:
    """Parse SAE J1979 Mode 03 (0x43), Mode 07 (0x47), or Mode 0A (0x4A) CAN response."""
    if not payload or payload[0] != expected_response_sid:
        raise ObdProtocolError(
            f"Respuesta inesperada para servicio {expected_response_sid:02X}: "
            f"{payload.hex().upper()}"
        )
    if len(payload) == 1:
        return []

    # Standard ISO 15765-4 CAN format: [0x43|0x47|0x4A, count, dtc1_hi, dtc1_lo, ...]
    data = payload[1:]
    count = data[0]
    if count == 0 and all(b == 0x00 for b in data[1:]):
        return []

    # Validate ISO 15765-4 count byte: enough bytes for `count` DTCs and only 0x00 padding after
    end_idx = 1 + count * 2
    if count > 0 and end_idx <= len(data) and all(b == 0x00 for b in data[end_idx:]):
        dtc_bytes = data[1:end_idx]
    elif len(data) % 2 == 0:
        # Fallback for adapters/ECUs omitting the CAN DTC count byte
        dtc_bytes = data
    else:
        dtc_bytes = data[1:]

    codes: list[str] = []
    for idx in range(0, len(dtc_bytes) - 1, 2):
        code = decode_sae_dtc(dtc_bytes[idx], dtc_bytes[idx + 1])
        if code is not None:
            codes.append(code)
    return codes


def parse_uds_1902(payload: bytes) -> list[UdsDtcEntry]:
    """Parse UDS 19 02 FF/8F response (59 02 <availMask> [<hi> <mid> <ftb> <status>]...)."""
    if len(payload) < 3 or payload[0] != 0x59 or payload[1] != 0x02:
        raise ObdProtocolError(f"Respuesta UDS 19 02 inválida: {payload.hex().upper()}")
    body = payload[3:]
    entries: list[UdsDtcEntry] = []
    for idx in range(0, len(body) - 3, 4):
        hi, mid, ftb, status = body[idx], body[idx + 1], body[idx + 2], body[idx + 3]
        base = decode_sae_dtc(hi, mid)
        if base is None:
            continue
        full_code = f"{base}-{ftb:02X}" if ftb != 0x00 else base
        entries.append(
            UdsDtcEntry(
                code=full_code,
                base_code=base,
                ftb=ftb,
                status_byte=status,
                status_flags=decode_uds_status_flags(status),
            )
        )
    return entries


def parse_kwp_1800(payload: bytes) -> list[UdsDtcEntry]:
    """Parse Ford KWP2000-over-CAN 18 00 FF 00 response (58 <count> [<hi> <lo> <status>]...)."""
    if len(payload) < 2 or payload[0] != 0x58:
        raise ObdProtocolError(f"Respuesta Ford KWP 18 00 inválida: {payload.hex().upper()}")
    count = payload[1]
    if count == 0 or len(payload) == 2:
        return []
    body = payload[2:]
    entries: list[UdsDtcEntry] = []
    max_items = min(count, len(body) // 3)
    for item_idx in range(max_items):
        offset = item_idx * 3
        hi, lo, status = body[offset], body[offset + 1], body[offset + 2]
        base = decode_sae_dtc(hi, lo)
        if base is None:
            continue
        entries.append(
            UdsDtcEntry(
                code=base,
                base_code=base,
                ftb=0,
                status_byte=status,
                status_flags=decode_kwp_status_flags(status),
            )
        )
    return entries


def is_transmission_dtc(code: str, ecu_address: str = "") -> bool:
    """Return True if a DTC comes from TCM (7E1) or transmission/CAN fault groups."""
    if ecu_address.strip().upper() == "7E1":
        return True
    base = code.strip().upper().split("-", 1)[0]
    if base.startswith(("P07", "P08", "P09", "P17", "P18", "P19", "P27", "P28")):
        return True
    return base in {"U0073", "U0100", "U0101", "U0401", "U0402"}


@dataclass(slots=True)
class TransmissionDtcScanResult:
    all_records: list[DtcRecord]
    transmission_records: list[DtcRecord]
    ecus_scanned: list[str]
    protocols_responded: list[str]
    communication_ok: bool = True
    errors: list[str] = field(default_factory=list)


def _rx_filter_for_ecu(ecu_addr: str) -> str | None:
    if ecu_addr == "7E0":
        return "7E8"
    if ecu_addr == "7E1":
        return "7E9"
    return None


async def read_all_dtcs(
    client: Elm327Client,
    session_id: str,
    trigger: str,
    event_id: str | None = None,
    ecus: tuple[str, ...] = ("7E0", "7E1"),
    timeout: float = 2.0,
) -> list[DtcRecord]:
    """Read Mode 03/07/0A, UDS 19 02 FF (8F fallback), and Ford KWP 18 00 FF 00 across PCM/TCM.

    Always restores the previously active CAN header, RX filter, and ATST timeout.
    """
    result = await read_transmission_dtcs(
        client=client,
        session_id=session_id,
        trigger=trigger,
        event_id=event_id,
        ecus=ecus,
        timeout=timeout,
    )
    return result.all_records


async def read_transmission_dtcs(
    client: Elm327Client,
    session_id: str,
    trigger: str,
    event_id: str | None = None,
    ecus: tuple[str, ...] = ("7E1", "7E0"),
    timeout: float = 2.0,
    dtc_can_timeout_hex: str = "64",
) -> TransmissionDtcScanResult:
    """Scan TCM (7E1) and PCM (7E0) across OBD2 (03/07/0A), UDS (19 02 FF/8F), and Ford KWP (18)."""
    previous_header = client.current_tx_header
    previous_timeout_hex = client.current_timeout_hex
    records: list[DtcRecord] = []
    ecus_scanned: list[str] = []
    protocols_responded: set[str] = set()
    errors: list[str] = []
    last_transport_error: TransportError | None = None

    try:
        # Relax CAN response timeout (~400 ms) so multi-frame UDS/KWP DTC replies are not cut off
        with contextlib.suppress(ObdProtocolError):
            await client.set_can_timeout(dtc_can_timeout_hex)

        for ecu in ecus:
            ecu_addr = ecu.strip().upper().zfill(3)
            ecus_scanned.append(ecu_addr)
            rx_filter = _rx_filter_for_ecu(ecu_addr)
            await client.set_header(
                ecu_addr, rx_filter=rx_filter, use_rx_filter=rx_filter is not None
            )

            # Standard OBD2: Mode 03 (Stored), Mode 07 (Pending), Mode 0A (Permanent)
            # Some Ford Focus Mk2.5 PCMs reject physical 7E0 Mode 03/07 with 7F xx 11 and
            # require functional 7DF while keeping ATCRA 7E8 to isolate PCM replies.
            obd_functional_fallback = False
            for cmd, resp_sid in (("03", 0x43), ("07", 0x47), ("0A", 0x4A)):
                active_tx = "7DF" if obd_functional_fallback else ecu_addr
                try:
                    if active_tx != client.current_tx_header:
                        await client.set_header(
                            active_tx, rx_filter=rx_filter, use_rx_filter=rx_filter is not None
                        )
                    raw = await client.request_raw(cmd, timeout=timeout)
                    payload = parse_obd_response(raw, sent_command=cmd)
                    codes = parse_obd_mode03_07(payload, expected_response_sid=resp_sid)
                    proto_tag = (
                        f"{ecu_addr}:{cmd}(7DF)"
                        if active_tx == "7DF" and ecu_addr != "7DF"
                        else f"{ecu_addr}:{cmd}"
                    )
                    protocols_responded.add(proto_tag)
                    ts_mono, ts_utc = now_timestamps()
                    for code in codes:
                        records.append(
                            DtcRecord(
                                session_id=session_id,
                                event_id=event_id,
                                ts_mono_ms=ts_mono,
                                ts_utc_ms=ts_utc,
                                trigger=trigger,
                                ecu_address=ecu_addr,
                                service=cmd,
                                code=code,
                                status_byte=None,
                                raw_hex=payload.hex().upper(),
                                description=describe_dtc(code),
                            )
                        )
                except TransportNotConnectedError:
                    raise
                except TransportError as exc:
                    last_transport_error = exc
                    errors.append(f"{ecu_addr}:{cmd} -> {exc}")
                    continue
                except ObdProtocolError:
                    # Retry via functional 7DF + ATCRA rx_filter if physical ECU rejected service
                    if not obd_functional_fallback and ecu_addr != "7DF" and rx_filter is not None:
                        try:
                            await client.set_header("7DF", rx_filter=rx_filter, use_rx_filter=True)
                            raw = await client.request_raw(cmd, timeout=timeout)
                            payload = parse_obd_response(raw, sent_command=cmd)
                            codes = parse_obd_mode03_07(payload, expected_response_sid=resp_sid)
                            obd_functional_fallback = True
                            protocols_responded.add(f"{ecu_addr}:{cmd}(7DF)")
                            ts_mono, ts_utc = now_timestamps()
                            for code in codes:
                                records.append(
                                    DtcRecord(
                                        session_id=session_id,
                                        event_id=event_id,
                                        ts_mono_ms=ts_mono,
                                        ts_utc_ms=ts_utc,
                                        trigger=trigger,
                                        ecu_address=ecu_addr,
                                        service=cmd,
                                        code=code,
                                        status_byte=None,
                                        raw_hex=payload.hex().upper(),
                                        description=describe_dtc(code),
                                    )
                                )
                        except TransportNotConnectedError:
                            raise
                        except (TransportError, ObdProtocolError):
                            pass
                    continue

            # Restore physical ECU header before UDS 19 02 and Ford KWP 18 00
            if client.current_tx_header != ecu_addr:
                await client.set_header(
                    ecu_addr, rx_filter=rx_filter, use_rx_filter=rx_filter is not None
                )

            # UDS 19 02 FF (with automatic fallback to 19 02 8F for stricter Ford strategies)
            uds_ok = False
            for uds_cmd in ("1902FF", "19028F"):
                try:
                    raw = await client.request_raw(uds_cmd, timeout=timeout)
                    payload = parse_obd_response(raw, sent_command=uds_cmd)
                    uds_entries = parse_uds_1902(payload)
                    uds_ok = True
                    protocols_responded.add(f"{ecu_addr}:{uds_cmd}")
                    ts_mono, ts_utc = now_timestamps()
                    for entry in uds_entries:
                        flags_txt = ", ".join(entry.status_flags)
                        desc = describe_dtc(entry.base_code)
                        if flags_txt:
                            desc = f"{desc} [{flags_txt}]"
                        records.append(
                            DtcRecord(
                                session_id=session_id,
                                event_id=event_id,
                                ts_mono_ms=ts_mono,
                                ts_utc_ms=ts_utc,
                                trigger=trigger,
                                ecu_address=ecu_addr,
                                service=uds_cmd,
                                code=entry.code,
                                status_byte=entry.status_byte,
                                raw_hex=payload.hex().upper(),
                                description=desc,
                            )
                        )
                    break
                except TransportNotConnectedError:
                    raise
                except TransportError as exc:
                    last_transport_error = exc
                    errors.append(f"{ecu_addr}:{uds_cmd} -> {exc}")
                    continue
                except ObdProtocolError:
                    continue

            # Fallback for older Ford Focus Mk2/Mk2.5 KWP2000-over-CAN modules (Service 18 00 FF 00)
            if not uds_ok:
                try:
                    raw = await client.request_raw("1800FF00", timeout=timeout)
                    payload = parse_obd_response(raw, sent_command="1800FF00")
                    kwp_entries = parse_kwp_1800(payload)
                    protocols_responded.add(f"{ecu_addr}:1800FF00")
                    ts_mono, ts_utc = now_timestamps()
                    for entry in kwp_entries:
                        flags_txt = ", ".join(entry.status_flags)
                        desc = describe_dtc(entry.base_code)
                        if flags_txt:
                            desc = f"{desc} [{flags_txt}]"
                        records.append(
                            DtcRecord(
                                session_id=session_id,
                                event_id=event_id,
                                ts_mono_ms=ts_mono,
                                ts_utc_ms=ts_utc,
                                trigger=trigger,
                                ecu_address=ecu_addr,
                                service="1800FF00",
                                code=entry.code,
                                status_byte=entry.status_byte,
                                raw_hex=payload.hex().upper(),
                                description=desc,
                            )
                        )
                except TransportNotConnectedError:
                    raise
                except TransportError as exc:
                    last_transport_error = exc
                    errors.append(f"{ecu_addr}:1800FF00 -> {exc}")
                    continue
                except ObdProtocolError:
                    continue
    finally:
        with contextlib.suppress(Exception):
            await client.set_can_timeout(previous_timeout_hex)
        with contextlib.suppress(Exception):
            await client.set_header(previous_header, rx_filter=None, use_rx_filter=True)

    # Never report a false-negative "0 DTCs" if zero services answered due to transport failures
    if not protocols_responded and last_transport_error is not None:
        raise last_transport_error

    trans_only = [r for r in records if is_transmission_dtc(r.code, r.ecu_address)]
    return TransmissionDtcScanResult(
        all_records=records,
        transmission_records=trans_only,
        ecus_scanned=ecus_scanned,
        protocols_responded=sorted(protocols_responded),
        communication_ok=bool(protocols_responded),
        errors=errors,
    )
