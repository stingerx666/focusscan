"""4F27E gear ratio model and post-drive detector for 3rd-gear slip and 4th-gear loss."""

from __future__ import annotations

from dataclasses import dataclass, field

from config import VehicleConfig
from models import DtcRecord, EventType, SessionEvent, SessionMeta, TelemetrySample
from obd.dtc import is_transmission_dtc


@dataclass(slots=True)
class GearRatioBand:
    gear: int
    nominal_rpm_per_kmh: float
    lower_rpm_per_kmh: float
    upper_rpm_per_kmh: float


@dataclass(slots=True)
class DetectionThresholds:
    min_vss_kmh_3rd: float = 35.0
    min_vss_kmh_4th: float = 55.0
    min_tps_for_slip_3rd: float = 15.0
    slip_3rd_ratio_factor: float = 1.22
    loss_4th_ratio_factor: float = 1.22
    shift_grace_ms: int = 800
    min_consecutive_samples: int = 2
    min_episode_duration_ms: int = 350
    max_missing_gap_samples: int = 1
    drop_4_to_3_min_tps: float = 10.0
    drop_4_to_3_max_tps: float = 35.0
    drop_4_to_3_min_vss_kmh: float = 65.0
    drop_4_to_3_max_decel_kmh: float = 4.0
    correlation_window_ms: int = 15_000


@dataclass(slots=True)
class DetectedAnomaly:
    anomaly_id: str
    anomaly_type: str  # "slip_3rd" | "loss_4th" | "unexpected_drop_4_to_3"
    severity: str  # "high" | "medium"
    start_mono_ms: int
    end_mono_ms: int
    peak_mono_ms: int
    start_rel_s: float
    end_rel_s: float
    peak_rel_s: float
    gear_cmd: int
    nominal_ratio: float
    peak_ratio: float
    excess_slip_pct: float
    peak_rpm: float
    vss_at_peak_kmh: float
    tft_at_peak_c: float | None
    tps_at_peak_pct: float | None
    sample_count: int
    related_event_ids: list[str] = field(default_factory=list)
    related_dtc_codes: list[str] = field(default_factory=list)
    summary: str = ""


@dataclass(slots=True)
class SessionAnalysisResult:
    meta: SessionMeta
    source_label: str
    bands: dict[int, GearRatioBand]
    sample_count: int
    duration_s: float
    avg_hz: float
    min_tft_c: float | None
    max_tft_c: float | None
    max_ect_c: float | None
    anomalies: list[DetectedAnomaly]
    events: list[SessionEvent]
    dtcs: list[DtcRecord]
    diagnostic_notes: list[str]


def compute_4f27e_gear_bands(vehicle: VehicleConfig) -> dict[int, GearRatioBand]:
    """Compute expected RPM/VSS bands for 4F27E gears 1-4 from tire & final drive calibration."""
    bands: dict[int, GearRatioBand] = {}
    for gear in sorted(vehicle.gear_ratios):
        nominal = vehicle.expected_rpm_per_kmh(gear)
        if nominal is None:
            continue
        # Lower gears operate mostly with unlocked TCC, so allow a wider upper slip tolerance
        upper_mult = 1.28 if gear in (1, 2) else 1.18
        lower_mult = 0.88
        bands[gear] = GearRatioBand(
            gear=gear,
            nominal_rpm_per_kmh=nominal,
            lower_rpm_per_kmh=nominal * lower_mult,
            upper_rpm_per_kmh=nominal * upper_mult,
        )
    return bands


def _sample_ratio(sample: TelemetrySample, min_vss: float) -> float | None:
    if sample.rpm_vss_ratio is not None:
        return sample.rpm_vss_ratio
    if sample.rpm is not None and sample.vss_kmh is not None and sample.vss_kmh >= min_vss:
        return sample.rpm / sample.vss_kmh
    return None


def _finalize_episode(
    episode_idx: int,
    anomaly_type: str,
    episode_samples: list[tuple[TelemetrySample, float]],
    nominal_ratio: float,
    t0_mono_ms: int,
    events: list[SessionEvent],
    dtcs: list[DtcRecord],
    correlation_window_ms: int,
) -> DetectedAnomaly:
    first_s = episode_samples[0][0]
    last_s = episode_samples[-1][0]
    peak_s, peak_ratio = max(episode_samples, key=lambda pair: pair[1])
    raw_excess_pct = ((peak_ratio / nominal_ratio) - 1.0) * 100.0 if nominal_ratio > 0 else 0.0
    excess_pct = (
        max(0.0, raw_excess_pct) if anomaly_type == "unexpected_drop_4_to_3" else raw_excess_pct
    )

    # Correlate manual fault events & DTC snapshots near this episode
    win_start = first_s.ts_mono_ms - correlation_window_ms
    win_end = last_s.ts_mono_ms + correlation_window_ms
    end_dtc_max_gap = correlation_window_ms * 8  # Associate session_end trans DTCs within ~2 min

    rel_events = [
        ev.event_id
        for ev in events
        if ev.event_type in (EventType.MANUAL_FAULT, EventType.AUTO_ANOMALY)
        and win_start <= ev.ts_mono_ms <= win_end
    ]
    rel_dtcs = sorted(
        {
            d.code
            for d in dtcs
            if (win_start <= d.ts_mono_ms <= win_end)
            or (
                d.trigger == "session_end"
                and d.ts_mono_ms >= first_s.ts_mono_ms
                and (d.ts_mono_ms - last_s.ts_mono_ms) <= end_dtc_max_gap
                and is_transmission_dtc(d.code, d.ecu_address)
            )
        }
    )

    if anomaly_type == "unexpected_drop_4_to_3":
        severity = "high" if excess_pct >= 28.0 else "medium"
    else:
        severity = "high" if excess_pct >= 28.0 or anomaly_type == "loss_4th" else "medium"
    tft_txt = f"{peak_s.tft_c:.1f} °C" if peak_s.tft_c is not None else "N/D"
    dtc_txt = ", ".join(rel_dtcs) if rel_dtcs else "ninguno"

    if anomaly_type == "slip_3rd":
        summary = (
            f"Patinamiento en 3.ª: RPM/VSS pico {peak_ratio:.1f} vs nominal {nominal_ratio:.1f} "
            f"(+{excess_pct:.0f}%), TFT {tft_txt}, DTCs: {dtc_txt}"
        )
    elif anomaly_type == "loss_4th":
        summary = (
            f"Pérdida/rechazo de 4.ª: marcha 4 comandada con RPM/VSS {peak_ratio:.1f} "
            f"(nominal 4.ª {nominal_ratio:.1f}, +{excess_pct:.0f}%), TFT {tft_txt}, DTCs: {dtc_txt}"
        )
    else:
        summary = (
            f"Caída anómala 4.ª→3.ª en crucero estable ({peak_s.vss_kmh or 0:.0f} km/h, "
            f"TPS {peak_s.tps_pct or 0:.0f}%), TFT {tft_txt}, DTCs: {dtc_txt}"
        )

    return DetectedAnomaly(
        anomaly_id=f"anom_{episode_idx:03d}",
        anomaly_type=anomaly_type,
        severity=severity,
        start_mono_ms=first_s.ts_mono_ms,
        end_mono_ms=last_s.ts_mono_ms,
        peak_mono_ms=peak_s.ts_mono_ms,
        start_rel_s=max(0.0, (first_s.ts_mono_ms - t0_mono_ms) / 1000.0),
        end_rel_s=max(0.0, (last_s.ts_mono_ms - t0_mono_ms) / 1000.0),
        peak_rel_s=max(0.0, (peak_s.ts_mono_ms - t0_mono_ms) / 1000.0),
        gear_cmd=peak_s.gear_cmd or 0,
        nominal_ratio=nominal_ratio,
        peak_ratio=peak_ratio,
        excess_slip_pct=excess_pct,
        peak_rpm=peak_s.rpm or 0.0,
        vss_at_peak_kmh=peak_s.vss_kmh or 0.0,
        tft_at_peak_c=peak_s.tft_c,
        tps_at_peak_pct=peak_s.tps_pct,
        sample_count=len(episode_samples),
        related_event_ids=rel_events,
        related_dtc_codes=rel_dtcs,
        summary=summary,
    )


def analyze_session(
    meta: SessionMeta,
    samples: list[TelemetrySample],
    events: list[SessionEvent],
    dtcs: list[DtcRecord],
    vehicle: VehicleConfig,
    thresholds: DetectionThresholds | None = None,
    source_label: str = "SQLite WAL",
) -> SessionAnalysisResult:
    """Analyze a recorded FocusScan session for 4F27E 3rd-gear slip and 4th-gear loss."""
    cfg = thresholds or DetectionThresholds()
    bands = compute_4f27e_gear_bands(vehicle)
    ordered = sorted(samples, key=lambda s: s.ts_mono_ms)

    if not ordered:
        return SessionAnalysisResult(
            meta=meta,
            source_label=source_label,
            bands=bands,
            sample_count=0,
            duration_s=0.0,
            avg_hz=0.0,
            min_tft_c=None,
            max_tft_c=None,
            max_ect_c=None,
            anomalies=[],
            events=list(events),
            dtcs=list(dtcs),
            diagnostic_notes=["Sesión sin muestras de telemetría."],
        )

    t0 = ordered[0].ts_mono_ms
    t_end = ordered[-1].ts_mono_ms
    duration_s = max(0.0, (t_end - t0) / 1000.0)
    avg_hz = (len(ordered) / duration_s) if duration_s > 0 else 0.0

    tfts = [s.tft_c for s in ordered if s.tft_c is not None]
    ects = [s.ect_c for s in ordered if s.ect_c is not None]
    min_tft = min(tfts) if tfts else None
    max_tft = max(tfts) if tfts else None
    max_ect = max(ects) if ects else None

    nominal_3 = bands[3].nominal_rpm_per_kmh if 3 in bands else 34.1
    nominal_4 = bands[4].nominal_rpm_per_kmh if 4 in bands else 24.8

    anomalies: list[DetectedAnomaly] = []
    active_type: str | None = None
    active_samples: list[tuple[TelemetrySample, float]] = []
    active_nominal: float = nominal_3
    missing_gap_count = 0

    last_gear: int | None = None
    last_vss: float | None = None
    last_gear_change_mono: int = t0
    stable_4th_count = 0

    def _flush_active() -> None:
        nonlocal active_type, active_samples, missing_gap_count
        if active_type is not None and len(active_samples) >= cfg.min_consecutive_samples:
            ep_dur_ms = active_samples[-1][0].ts_mono_ms - active_samples[0][0].ts_mono_ms
            if ep_dur_ms >= cfg.min_episode_duration_ms:
                anomalies.append(
                    _finalize_episode(
                        episode_idx=len(anomalies) + 1,
                        anomaly_type=active_type,
                        episode_samples=active_samples,
                        nominal_ratio=active_nominal,
                        t0_mono_ms=t0,
                        events=events,
                        dtcs=dtcs,
                        correlation_window_ms=cfg.correlation_window_ms,
                    )
                )
        active_type = None
        active_samples = []
        missing_gap_count = 0

    for s in ordered:
        gear = s.gear_cmd
        vss = s.vss_kmh
        tps = s.tps_pct
        ratio = _sample_ratio(s, vehicle.min_vss_for_ratio_kmh)

        # Track gear command transitions & detect unexpected forced 4->3 drop at steady cruise
        if gear is not None and last_gear is not None and gear != last_gear:
            not_braking = last_vss is None or (
                vss is not None and (last_vss - vss) <= cfg.drop_4_to_3_max_decel_kmh
            )
            if (
                last_gear == 4
                and gear == 3
                and stable_4th_count >= 3
                and vss is not None
                and vss >= cfg.drop_4_to_3_min_vss_kmh
                and tps is not None
                and cfg.drop_4_to_3_min_tps <= tps <= cfg.drop_4_to_3_max_tps
                and not_braking
                and ratio is not None
            ):
                _flush_active()
                anomalies.append(
                    _finalize_episode(
                        episode_idx=len(anomalies) + 1,
                        anomaly_type="unexpected_drop_4_to_3",
                        episode_samples=[(s, ratio)],
                        nominal_ratio=nominal_3,
                        t0_mono_ms=t0,
                        events=events,
                        dtcs=dtcs,
                        correlation_window_ms=cfg.correlation_window_ms,
                    )
                )
            last_gear_change_mono = s.ts_mono_ms
            stable_4th_count = 0

        if gear is not None:
            last_gear = gear
        if vss is not None:
            last_vss = vss

        # Tolerate brief dropped CAN read without fragmenting an active anomaly episode
        if (gear is None or ratio is None or vss is None) and active_type is not None:
            missing_gap_count += 1
            if missing_gap_count <= cfg.max_missing_gap_samples:
                continue
            _flush_active()
            continue

        in_shift_grace = (s.ts_mono_ms - last_gear_change_mono) < cfg.shift_grace_ms
        detected_kind: str | None = None
        detected_nom: float = nominal_3

        if ratio is not None and vss is not None and not in_shift_grace:
            if (
                gear == 3
                and vss >= cfg.min_vss_kmh_3rd
                and (tps is None or tps >= cfg.min_tps_for_slip_3rd)
                and ratio >= nominal_3 * cfg.slip_3rd_ratio_factor
            ):
                detected_kind = "slip_3rd"
                detected_nom = nominal_3
            elif gear == 4 and vss >= cfg.min_vss_kmh_4th:
                if ratio >= nominal_4 * cfg.loss_4th_ratio_factor:
                    detected_kind = "loss_4th"
                    detected_nom = nominal_4
                else:
                    stable_4th_count += 1

        if detected_kind is None:
            _flush_active()
        elif detected_kind == active_type:
            assert ratio is not None
            missing_gap_count = 0
            active_samples.append((s, ratio))
        else:
            _flush_active()
            assert ratio is not None
            active_type = detected_kind
            active_nominal = detected_nom
            active_samples = [(s, ratio)]
            missing_gap_count = 0

    _flush_active()

    # Build Spanish diagnostic interpretation notes
    notes: list[str] = []
    slip3_list = [a for a in anomalies if a.anomaly_type == "slip_3rd"]
    loss4_list = [a for a in anomalies if a.anomaly_type == "loss_4th"]
    drop43_list = [a for a in anomalies if a.anomaly_type == "unexpected_drop_4_to_3"]
    all_dtc_codes = sorted({d.code.split("-", 1)[0] for d in dtcs})

    total_n = len(ordered)
    rpm_count = sum(1 for s in ordered if s.rpm is not None)
    vss_count = sum(1 for s in ordered if s.vss_kmh is not None)
    ratio_count = sum(
        1 for s in ordered if _sample_ratio(s, vehicle.min_vss_for_ratio_kmh) is not None
    )
    parked_gear3_count = sum(
        1 for s in ordered if s.gear_cmd == 3 and s.vss_kmh is not None and s.vss_kmh < 2.0
    )

    missing_core_pcm = rpm_count == 0 or vss_count == 0
    if missing_core_pcm:
        notes.append(
            f"ADVERTENCIA: Sesión incompleta — sin lecturas válidas de PCM "
            f"(RPM: {rpm_count}/{total_n}, VSS: {vss_count}/{total_n}). "
            "No fue posible evaluar relación RPM/VSS ni patinamiento en 3.ª/4.ª."
        )
    elif not anomalies:
        if ratio_count == 0:
            notes.append(
                "No se detectaron anomalías, pero el vehículo permaneció detenido o por debajo "
                f"de {vehicle.min_vss_for_ratio_kmh:.0f} km/h durante toda la sesión "
                "(sin muestras en movimiento para evaluar 3.ª/4.ª)."
            )
        else:
            notes.append(
                "No se detectaron anomalías de patinamiento en 3.ª ni pérdida de 4.ª "
                "en esta sesión."
            )
    else:
        if slip3_list:
            max_slip = max(a.excess_slip_pct for a in slip3_list)
            notes.append(
                f"Se detectaron {len(slip3_list)} episodio(s) de patinamiento en 3.ª "
                f"(deslizamiento pico +{max_slip:.0f}% sobre relación nominal)."
            )
        if loss4_list:
            notes.append(
                f"Se detectaron {len(loss4_list)} episodio(s) de pérdida/rechazo de 4.ª velocidad "
                "(marcha 4 comandada con RPM/VSS elevado)."
            )
        if drop43_list:
            notes.append(
                f"Se detectaron {len(drop43_list)} caída(s) anómala(s) 4.ª→3.ª en crucero estable."
            )

        hot_anoms = [
            a for a in anomalies if a.tft_at_peak_c is not None and a.tft_at_peak_c >= 88.0
        ]
        if hot_anoms:
            min_hot_tft = min(a.tft_at_peak_c for a in hot_anoms if a.tft_at_peak_c is not None)
            scope_txt = (
                "todas las anomalías aparecieron"
                if len(hot_anoms) == len(anomalies)
                else f"{len(hot_anoms)} de {len(anomalies)} anomalía(s) aparecieron"
            )
            notes.append(
                f"Correlación térmica: {scope_txt} con fluido caliente "
                f"(TFT ≥ {min_hot_tft:.1f} °C), patrón compatible con fuga interna en circuito 3-4 "
                "/ end cover o desgaste de sellos al bajar la viscosidad del ATF."
            )

        if slip3_list and loss4_list and ({"P0733", "P0734"} & set(all_dtc_codes)):
            notes.append(
                "Evidencia combinada 3.ª + 4.ª + DTCs P0733/P0734: revisar presión en circuito "
                "3-4 (end cover / anillos selladores del tambor directo), banda OD y solenoide SSA."
            )
        elif "P0750" in all_dtc_codes:
            notes.append(
                "DTC P0750 presente: verificar resistencia, arnés y válvula del solenoide SSA."
            )

    if parked_gear3_count >= 3:
        notes.append(
            f"Nota 4F27E: el DID 2211B3 reportó marcha '3' en {parked_gear3_count} muestra(s) "
            "con vehículo detenido (VSS < 2 km/h); comportamiento normal en Park/Neutral en "
            "algunas estrategias Ford 4F27E (ignorado por el detector de patinamiento)."
        )

    return SessionAnalysisResult(
        meta=meta,
        source_label=source_label,
        bands=bands,
        sample_count=len(ordered),
        duration_s=duration_s,
        avg_hz=avg_hz,
        min_tft_c=min_tft,
        max_tft_c=max_tft,
        max_ect_c=max_ect,
        anomalies=anomalies,
        events=list(events),
        dtcs=list(dtcs),
        diagnostic_notes=notes,
    )
