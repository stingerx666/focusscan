"""Unit tests for 4F27E ratio model, 3rd-slip/4th-loss detector, and diagnostic reports."""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow.parquet as pq

from analysis.ratios import analyze_session, compute_4f27e_gear_bands
from analysis.report import export_diagnostic_report
from config import load_pid_config
from models import (
    DtcRecord,
    DtcTrigger,
    EventSource,
    EventType,
    SessionEvent,
    SessionMeta,
    TelemetrySample,
    now_timestamps,
)
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig


def _simulate_samples(scenario: str, duration_s: int = 38) -> list[TelemetrySample]:
    mock = MockElm327Transport(
        MockScenarioConfig(scenario=scenario, manual_clock=True, initial_time_s=0.0)
    )
    mono0, utc0 = now_timestamps()
    samples: list[TelemetrySample] = []
    for t_s in range(0, duration_s + 1):
        mock.set_time(float(t_s))
        st = mock.get_current_state()
        ratio = st.rpm / st.vss_kmh if st.vss_kmh >= 5.0 else None
        samples.append(
            TelemetrySample(
                session_id=f"sim_{scenario}",
                ts_mono_ms=mono0 + t_s * 1000,
                ts_utc_ms=utc0 + t_s * 1000,
                rpm=st.rpm,
                vss_kmh=st.vss_kmh,
                tps_pct=st.tps_pct,
                load_pct=st.load_pct,
                gear_cmd=st.gear_cmd,
                rpm_vss_ratio=ratio,
                tft_c=st.tft_c,
                ect_c=st.ect_c,
                tss_rpm=st.tss_rpm,
                oss_rpm=st.oss_rpm,
                epc_kpa=st.epc_kpa,
                solenoids_mask=st.solenoids_mask,
            )
        )
    return samples


def test_4f27e_gear_bands_ordered_monotonically() -> None:
    cfg = load_pid_config()
    bands = compute_4f27e_gear_bands(cfg.vehicle)
    assert set(bands) == {1, 2, 3, 4}
    assert bands[1].nominal_rpm_per_kmh > bands[2].nominal_rpm_per_kmh
    assert bands[2].nominal_rpm_per_kmh > bands[3].nominal_rpm_per_kmh
    assert bands[3].nominal_rpm_per_kmh > bands[4].nominal_rpm_per_kmh
    for b in bands.values():
        assert b.lower_rpm_per_kmh < b.nominal_rpm_per_kmh < b.upper_rpm_per_kmh


def test_detects_slip_3rd_and_loss_4th_with_tft_and_dtc_correlation(tmp_path: Path) -> None:
    cfg = load_pid_config()
    samples = _simulate_samples("slip_3_loss_4", duration_s=38)
    t0_mono = samples[0].ts_mono_ms
    t0_utc = samples[0].ts_utc_ms

    meta = SessionMeta(
        session_id="sim_slip_3_loss_4",
        started_at_utc_ms=t0_utc,
        started_at_mono_ms=t0_mono,
        ecu_trans_address="7E1",
    )
    manual_ev = SessionEvent(
        session_id=meta.session_id,
        ts_mono_ms=t0_mono + 24_000,
        ts_utc_ms=t0_utc + 24_000,
        event_type=EventType.MANUAL_FAULT,
        label="Golpe y patinamiento en 3a",
        source=EventSource.TOUCH,
    )
    dtcs = [
        DtcRecord(
            session_id=meta.session_id,
            event_id=manual_ev.event_id,
            ts_mono_ms=t0_mono + 24_200,
            ts_utc_ms=t0_utc + 24_200,
            trigger=DtcTrigger.MANUAL_FAULT,
            ecu_address="7E1",
            service="07",
            code="P0733",
            description="Relación incorrecta en 3.ª",
        ),
        DtcRecord(
            session_id=meta.session_id,
            ts_mono_ms=t0_mono + 34_000,
            ts_utc_ms=t0_utc + 34_000,
            trigger=DtcTrigger.SESSION_END,
            ecu_address="7E1",
            service="1902FF",
            code="P0734",
            status_byte=0x6D,
            description="Relación incorrecta en 4.ª",
        ),
    ]

    result = analyze_session(meta, samples, [manual_ev], dtcs, cfg.vehicle)
    types_found = [a.anomaly_type for a in result.anomalies]
    assert "slip_3rd" in types_found
    assert "loss_4th" in types_found

    slip3 = next(a for a in result.anomalies if a.anomaly_type == "slip_3rd")
    assert slip3.excess_slip_pct > 30.0
    assert slip3.tft_at_peak_c is not None and slip3.tft_at_peak_c >= 90.0
    assert manual_ev.event_id in slip3.related_event_ids
    assert "P0733" in slip3.related_dtc_codes

    loss4 = next(a for a in result.anomalies if a.anomaly_type == "loss_4th")
    assert loss4.gear_cmd == 4
    assert loss4.excess_slip_pct > 35.0
    assert "P0734" in loss4.related_dtc_codes
    assert any("end cover" in note.lower() for note in result.diagnostic_notes)

    # Export JSON + Markdown + fault-window Parquet (strictly no CSV)
    exp = export_diagnostic_report(result, samples, tmp_path / "reports")
    assert exp.json_path.is_file()
    assert exp.markdown_path.is_file()
    assert exp.fault_windows_parquet_path is not None
    assert exp.fault_windows_parquet_path.is_file()
    assert exp.fault_window_sample_count > 0
    assert list((tmp_path / "reports").glob("*.csv")) == []

    report_json = json.loads(exp.json_path.read_text(encoding="utf-8"))
    assert report_json["summary"]["anomaly_count"] == len(result.anomalies)
    assert "P0733" in exp.markdown_path.read_text(encoding="utf-8")
    assert pq.read_table(exp.fault_windows_parquet_path).num_rows == exp.fault_window_sample_count


def test_no_false_positives_during_normal_driving_and_shifts() -> None:
    cfg = load_pid_config()
    samples = _simulate_samples("normal", duration_s=40)
    # Inject a brief 1-sample hydraulic shift transient immediately upon entering 3rd (within grace)
    for s in samples:
        if s.gear_cmd == 3:
            s.rpm = (s.vss_kmh or 55.0) * 48.0
            s.rpm_vss_ratio = 48.0
            break

    meta = SessionMeta(
        session_id="sim_normal",
        started_at_utc_ms=samples[0].ts_utc_ms,
        started_at_mono_ms=samples[0].ts_mono_ms,
        ecu_trans_address="7E1",
    )
    result = analyze_session(meta, samples, [], [], cfg.vehicle)
    assert result.anomalies == []
    assert any("No se detectaron anomalías" in n for n in result.diagnostic_notes)


def test_unexpected_4_to_3_cruise_drop_vs_normal_kickdown() -> None:
    cfg = load_pid_config()
    mono0, utc0 = now_timestamps()
    nom4 = cfg.vehicle.expected_rpm_per_kmh(4) or 24.8
    nom3 = cfg.vehicle.expected_rpm_per_kmh(3) or 34.1

    def _build_cruise(tps_on_drop: float) -> list[TelemetrySample]:
        rows: list[TelemetrySample] = []
        for i in range(6):
            gear = 4 if i < 4 else 3
            ratio = nom4 if gear == 4 else nom3
            vss = 82.0
            tps = 22.0 if i < 4 else tps_on_drop
            rows.append(
                TelemetrySample(
                    session_id="drop_test",
                    ts_mono_ms=mono0 + i * 1000,
                    ts_utc_ms=utc0 + i * 1000,
                    rpm=vss * ratio,
                    vss_kmh=vss,
                    tps_pct=tps,
                    gear_cmd=gear,
                    rpm_vss_ratio=ratio,
                    tft_c=92.0,
                )
            )
        return rows

    meta = SessionMeta(
        session_id="drop_test",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        ecu_trans_address="7E1",
    )

    # Low TPS steady cruise drop 4->3 -> anomaly detected
    res_anom = analyze_session(meta, _build_cruise(tps_on_drop=22.0), [], [], cfg.vehicle)
    assert [a.anomaly_type for a in res_anom.anomalies] == ["unexpected_drop_4_to_3"]

    # High TPS driver kickdown 4->3 -> NOT an anomaly
    res_kickdown = analyze_session(meta, _build_cruise(tps_on_drop=78.0), [], [], cfg.vehicle)
    assert res_kickdown.anomalies == []


def test_incomplete_session_without_pcm_warns_instead_of_false_ok() -> None:
    cfg = load_pid_config()
    mono0, utc0 = now_timestamps()
    rows = [
        TelemetrySample(
            session_id="no_pcm",
            ts_mono_ms=mono0 + i * 600,
            ts_utc_ms=utc0 + i * 600,
            rpm=None,
            vss_kmh=None,
            gear_cmd=3,
            tft_c=27.0 + i * 0.1,
        )
        for i in range(10)
    ]
    meta = SessionMeta(
        session_id="no_pcm",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        ecu_trans_address="7E1",
    )
    res = analyze_session(meta, rows, [], [], cfg.vehicle)
    assert res.anomalies == []
    assert any("Sesión incompleta" in n for n in res.diagnostic_notes)
    assert not any("No se detectaron anomalías" in n for n in res.diagnostic_notes)
