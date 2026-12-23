"""Post-drive diagnostic analysis engine for Ford Focus Mk2.5 4F27E telemetry."""

from analysis.ratios import (
    DetectedAnomaly,
    DetectionThresholds,
    GearRatioBand,
    SessionAnalysisResult,
    analyze_session,
    compute_4f27e_gear_bands,
)
from analysis.report import (
    DiagnosticExportResult,
    build_report_dict,
    export_diagnostic_report,
    export_fault_windows_parquet,
    render_markdown_report,
)

__all__ = [
    "DetectedAnomaly",
    "DetectionThresholds",
    "DiagnosticExportResult",
    "GearRatioBand",
    "SessionAnalysisResult",
    "analyze_session",
    "build_report_dict",
    "compute_4f27e_gear_bands",
    "export_diagnostic_report",
    "export_fault_windows_parquet",
    "render_markdown_report",
]
