"""Structured diagnostic report generator (JSON/Markdown) and Parquet fault-window exporter."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from analysis.ratios import SessionAnalysisResult
from models import EventType, TelemetrySample
from storage.parquet_export import _samples_to_table, write_parquet_atomic


@dataclass(slots=True)
class DiagnosticExportResult:
    json_path: Path
    markdown_path: Path
    fault_windows_parquet_path: Path | None
    fault_window_sample_count: int


def _fmt_utc_ms(ts_utc_ms: int | None) -> str:
    if ts_utc_ms is None:
        return "N/D"
    return datetime.fromtimestamp(ts_utc_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def build_report_dict(analysis: SessionAnalysisResult) -> dict[str, Any]:
    """Build a JSON-serializable diagnostic summary of a FocusScan session."""
    return {
        "session": asdict(analysis.meta),
        "source": analysis.source_label,
        "summary": {
            "sample_count": analysis.sample_count,
            "duration_s": round(analysis.duration_s, 2),
            "avg_hz": round(analysis.avg_hz, 2),
            "min_tft_c": round(analysis.min_tft_c, 2) if analysis.min_tft_c is not None else None,
            "max_tft_c": round(analysis.max_tft_c, 2) if analysis.max_tft_c is not None else None,
            "max_ect_c": round(analysis.max_ect_c, 2) if analysis.max_ect_c is not None else None,
            "anomaly_count": len(analysis.anomalies),
            "manual_event_count": sum(
                1 for e in analysis.events if e.event_type == EventType.MANUAL_FAULT
            ),
            "auto_event_count": sum(
                1 for e in analysis.events if e.event_type == EventType.AUTO_ANOMALY
            ),
            "dtc_count": len(analysis.dtcs),
        },
        "gear_bands": {str(g): asdict(b) for g, b in analysis.bands.items()},
        "anomalies": [asdict(a) for a in analysis.anomalies],
        "events": [asdict(e) for e in analysis.events],
        "dtcs": [asdict(d) for d in analysis.dtcs],
        "diagnostic_notes": list(analysis.diagnostic_notes),
    }


def render_markdown_report(analysis: SessionAnalysisResult) -> str:
    """Render a readable Spanish Markdown diagnostic report for offline review."""
    m = analysis.meta
    tft_range = (
        f"{analysis.min_tft_c:.1f} °C – {analysis.max_tft_c:.1f} °C"
        if analysis.min_tft_c is not None and analysis.max_tft_c is not None
        else "N/D"
    )
    lines: list[str] = [
        f"# Reporte Diagnóstico FocusScan — Sesión `{m.session_id}`",
        "",
        "## Resumen de sesión",
        f"- **Vehículo:** {m.vehicle_profile}",
        f"- **Inicio:** {_fmt_utc_ms(m.started_at_utc_ms)}",
        f"- **Fuente:** {analysis.source_label} · "
        f"**ECU transmisión:** `{m.ecu_trans_address or 'N/D'}`",
        f"- **Muestras:** {analysis.sample_count} · "
        f"**Duración:** {analysis.duration_s:.1f} s · "
        f"**Frecuencia media:** {analysis.avg_hz:.1f} Hz",
        f"- **Rango TFT:** {tft_range} · **ECT máx.:** "
        + (f"{analysis.max_ect_c:.1f} °C" if analysis.max_ect_c is not None else "N/D"),
        "",
        "## Conclusiones diagnósticas",
    ]
    for note in analysis.diagnostic_notes:
        lines.append(f"- {note}")

    lines.extend(["", "## Anomalías detectadas (3.ª / 4.ª)"])
    if not analysis.anomalies:
        lines.append("_Sin anomalías detectadas._")
    else:
        lines.append(
            "| ID | Tipo | Tiempo (s) | Marcha | RPM/VSS pico | Exceso | TFT (°C) | DTCs |"
        )
        lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
        for a in analysis.anomalies:
            tft_s = f"{a.tft_at_peak_c:.1f}" if a.tft_at_peak_c is not None else "N/D"
            gear_s = f"{a.gear_cmd}.ª" if a.gear_cmd > 0 else "N/D"
            dtcs_s = ", ".join(a.related_dtc_codes) if a.related_dtc_codes else "—"
            lines.append(
                f"| `{a.anomaly_id}` | `{a.anomaly_type}` | "
                f"{a.start_rel_s:.1f}–{a.end_rel_s:.1f} | {gear_s} | "
                f"{a.peak_ratio:.1f} (nom {a.nominal_ratio:.1f}) | +{a.excess_slip_pct:.0f}% | "
                f"{tft_s} | {dtcs_s} |"
            )

    lines.extend(["", "## Línea de tiempo de DTCs"])
    if not analysis.dtcs:
        lines.append("_No se capturaron códigos de falla en esta sesión._")
    else:
        lines.append("| Disparador | ECU | Servicio | Código | Estado | Descripción |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for d in analysis.dtcs:
            st = f"0x{d.status_byte:02X}" if d.status_byte is not None else "—"
            lines.append(
                f"| `{d.trigger}` | `{d.ecu_address}` | `{d.service}` | "
                f"**{d.code}** | `{st}` | {d.description} |"
            )

    lines.append("")
    return "\n".join(lines)


def export_fault_windows_parquet(
    analysis: SessionAnalysisResult,
    samples: list[TelemetrySample],
    output_dir: Path | str,
    window_s: float = 15.0,
    compression: str = "zstd",
) -> tuple[Path | None, int]:
    """Export samples within ±window_s of anomalies or manual faults to Parquet (no CSV)."""
    centers_ms: list[int] = [a.peak_mono_ms for a in analysis.anomalies]
    centers_ms.extend(
        e.ts_mono_ms
        for e in analysis.events
        if e.event_type in (EventType.MANUAL_FAULT, EventType.AUTO_ANOMALY)
    )
    if not centers_ms or not samples:
        return None, 0

    half_ms = int(window_s * 1000.0)
    selected = [
        s
        for s in samples
        if any((c - half_ms) <= s.ts_mono_ms <= (c + half_ms) for c in centers_ms)
    ]
    if not selected:
        return None, 0

    out_dir = Path(output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"session_{analysis.meta.session_id}_fault_windows.parquet"
    table = _samples_to_table(selected, analysis.meta)
    write_parquet_atomic(table, out_path, compression=compression)
    return out_path, len(selected)


def export_diagnostic_report(
    analysis: SessionAnalysisResult,
    samples: list[TelemetrySample],
    output_dir: Path | str,
    window_s: float = 15.0,
) -> DiagnosticExportResult:
    """Write JSON report, Markdown summary, and optional fault-window Parquet slice."""
    out_dir = Path(output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"session_{analysis.meta.session_id}"

    json_path = out_dir / f"{prefix}_report.json"
    md_path = out_dir / f"{prefix}_report.md"

    report_dict = build_report_dict(analysis)
    json_path.write_text(
        json.dumps(report_dict, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_path.write_text(render_markdown_report(analysis), encoding="utf-8")

    pq_path, pq_count = export_fault_windows_parquet(
        analysis=analysis,
        samples=samples,
        output_dir=out_dir,
        window_s=window_s,
    )
    return DiagnosticExportResult(
        json_path=json_path,
        markdown_path=md_path,
        fault_windows_parquet_path=pq_path,
        fault_window_sample_count=pq_count,
    )
