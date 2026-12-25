"""Apache Parquet compaction and export engine (pyarrow) — strictly no CSV."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from models import DtcRecord, SessionEvent, SessionMeta, TelemetrySample
from storage.reader import StorageReader

META_KEY = b"focusscan_session_meta"

_SESSION_META_FIELDS = {f.name for f in fields(SessionMeta)}
_SAMPLE_FIELDS = {f.name for f in fields(TelemetrySample)}
_EVENT_FIELDS = {f.name for f in fields(SessionEvent)}
_DTC_FIELDS = {f.name for f in fields(DtcRecord)}

SAMPLES_ARROW_SCHEMA = pa.schema(
    [
        pa.field("session_id", pa.string(), nullable=False),
        pa.field("ts_mono_ms", pa.int64(), nullable=False),
        pa.field("ts_utc_ms", pa.int64(), nullable=False),
        pa.field("rpm", pa.float64(), nullable=True),
        pa.field("vss_kmh", pa.float64(), nullable=True),
        pa.field("tps_pct", pa.float64(), nullable=True),
        pa.field("load_pct", pa.float64(), nullable=True),
        pa.field("gear_cmd", pa.int32(), nullable=True),
        pa.field("rpm_vss_ratio", pa.float64(), nullable=True),
        pa.field("tft_c", pa.float64(), nullable=True),
        pa.field("ect_c", pa.float64(), nullable=True),
        pa.field("tss_rpm", pa.float64(), nullable=True),
        pa.field("oss_rpm", pa.float64(), nullable=True),
        pa.field("epc_kpa", pa.float64(), nullable=True),
        pa.field("solenoids_mask", pa.int32(), nullable=True),
        pa.field("extra_json", pa.string(), nullable=True),
    ]
)

EVENTS_ARROW_SCHEMA = pa.schema(
    [
        pa.field("event_id", pa.string(), nullable=False),
        pa.field("session_id", pa.string(), nullable=False),
        pa.field("ts_mono_ms", pa.int64(), nullable=False),
        pa.field("ts_utc_ms", pa.int64(), nullable=False),
        pa.field("event_type", pa.string(), nullable=False),
        pa.field("label", pa.string(), nullable=False),
        pa.field("source", pa.string(), nullable=False),
        pa.field("notes", pa.string(), nullable=False),
    ]
)

DTCS_ARROW_SCHEMA = pa.schema(
    [
        pa.field("session_id", pa.string(), nullable=False),
        pa.field("event_id", pa.string(), nullable=True),
        pa.field("ts_mono_ms", pa.int64(), nullable=False),
        pa.field("ts_utc_ms", pa.int64(), nullable=False),
        pa.field("trigger", pa.string(), nullable=False),
        pa.field("ecu_address", pa.string(), nullable=False),
        pa.field("service", pa.string(), nullable=False),
        pa.field("code", pa.string(), nullable=False),
        pa.field("status_byte", pa.int16(), nullable=True),
        pa.field("raw_hex", pa.string(), nullable=False),
        pa.field("description", pa.string(), nullable=False),
    ]
)


@dataclass(slots=True)
class ParquetExportResult:
    session_id: str
    output_dir: Path
    samples_path: Path
    events_path: Path
    dtcs_path: Path
    sample_count: int
    event_count: int
    dtc_count: int


def _with_meta(schema: pa.Schema, meta: SessionMeta) -> pa.Schema:
    payload = json.dumps(asdict(meta), ensure_ascii=False).encode("utf-8")
    existing = dict(schema.metadata or {})
    existing[META_KEY] = payload
    return schema.with_metadata(existing)


def _samples_to_table(samples: list[TelemetrySample], meta: SessionMeta) -> pa.Table:
    schema = _with_meta(SAMPLES_ARROW_SCHEMA, meta)
    data = {
        "session_id": [s.session_id for s in samples],
        "ts_mono_ms": [s.ts_mono_ms for s in samples],
        "ts_utc_ms": [s.ts_utc_ms for s in samples],
        "rpm": [s.rpm for s in samples],
        "vss_kmh": [s.vss_kmh for s in samples],
        "tps_pct": [s.tps_pct for s in samples],
        "load_pct": [s.load_pct for s in samples],
        "gear_cmd": [s.gear_cmd for s in samples],
        "rpm_vss_ratio": [s.rpm_vss_ratio for s in samples],
        "tft_c": [s.tft_c for s in samples],
        "ect_c": [s.ect_c for s in samples],
        "tss_rpm": [s.tss_rpm for s in samples],
        "oss_rpm": [s.oss_rpm for s in samples],
        "epc_kpa": [s.epc_kpa for s in samples],
        "solenoids_mask": [s.solenoids_mask for s in samples],
        "extra_json": [s.extra_json for s in samples],
    }
    return pa.Table.from_pydict(data, schema=schema)


def _events_to_table(events: list[SessionEvent], meta: SessionMeta) -> pa.Table:
    schema = _with_meta(EVENTS_ARROW_SCHEMA, meta)
    data = {
        "event_id": [e.event_id for e in events],
        "session_id": [e.session_id for e in events],
        "ts_mono_ms": [e.ts_mono_ms for e in events],
        "ts_utc_ms": [e.ts_utc_ms for e in events],
        "event_type": [e.event_type for e in events],
        "label": [e.label for e in events],
        "source": [e.source for e in events],
        "notes": [e.notes for e in events],
    }
    return pa.Table.from_pydict(data, schema=schema)


def _dtcs_to_table(dtcs: list[DtcRecord], meta: SessionMeta) -> pa.Table:
    schema = _with_meta(DTCS_ARROW_SCHEMA, meta)
    data = {
        "session_id": [d.session_id for d in dtcs],
        "event_id": [d.event_id for d in dtcs],
        "ts_mono_ms": [d.ts_mono_ms for d in dtcs],
        "ts_utc_ms": [d.ts_utc_ms for d in dtcs],
        "trigger": [d.trigger for d in dtcs],
        "ecu_address": [d.ecu_address for d in dtcs],
        "service": [d.service for d in dtcs],
        "code": [d.code for d in dtcs],
        "status_byte": [d.status_byte for d in dtcs],
        "raw_hex": [d.raw_hex for d in dtcs],
        "description": [d.description for d in dtcs],
    }
    return pa.Table.from_pydict(data, schema=schema)


def write_parquet_atomic(table: pa.Table, target_path: Path, compression: str = "zstd") -> None:
    """Write Parquet table atomically with safe codec fallback for all Linux builds."""
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    codecs = [compression]
    for fallback in ("snappy", "none"):
        if fallback not in codecs:
            codecs.append(fallback)

    last_exc: Exception | None = None
    for codec in codecs:
        try:
            pq.write_table(table, tmp_path, compression=codec)
            tmp_path.replace(target_path)
            return
        except Exception as exc:
            last_exc = exc
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    assert last_exc is not None
    raise last_exc


_write_parquet_atomic = write_parquet_atomic


def export_session_to_parquet(
    db_path: Path | str,
    session_id: str,
    output_dir: Path | str,
    compression: str = "zstd",
) -> ParquetExportResult:
    """Export an entire SQLite WAL session (samples, events, DTCs + metadata) to Parquet files."""
    out_dir = Path(output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    with StorageReader(db_path) as reader:
        meta = reader.get_session(session_id)
        if meta is None:
            raise KeyError(f"Sesión '{session_id}' no encontrada en {db_path}")
        samples = reader.get_samples(session_id)
        events = reader.get_events(session_id)
        dtcs = reader.get_dtcs(session_id)

    prefix = f"session_{session_id}"
    samples_path = out_dir / f"{prefix}_samples.parquet"
    events_path = out_dir / f"{prefix}_events.parquet"
    dtcs_path = out_dir / f"{prefix}_dtcs.parquet"

    write_parquet_atomic(_samples_to_table(samples, meta), samples_path, compression)
    write_parquet_atomic(_events_to_table(events, meta), events_path, compression)
    write_parquet_atomic(_dtcs_to_table(dtcs, meta), dtcs_path, compression)

    return ParquetExportResult(
        session_id=session_id,
        output_dir=out_dir,
        samples_path=samples_path,
        events_path=events_path,
        dtcs_path=dtcs_path,
        sample_count=len(samples),
        event_count=len(events),
        dtc_count=len(dtcs),
    )


def _filter_dict(raw: dict[str, object], allowed: set[str]) -> dict[str, object]:
    return {k: v for k, v in raw.items() if k in allowed}


def load_session_from_parquet(
    samples_path: Path | str,
) -> tuple[SessionMeta, list[TelemetrySample], list[SessionEvent], list[DtcRecord]]:
    """Reload a previously exported FocusScan Parquet session bundle."""
    s_path = Path(samples_path).expanduser()
    samples_table = pq.read_table(s_path, use_threads=False)
    raw_meta = (samples_table.schema.metadata or {}).get(META_KEY)
    if raw_meta is None:
        raise ValueError(f"El archivo Parquet {s_path} no contiene metadatos de sesión FocusScan")
    meta_dict = json.loads(raw_meta.decode("utf-8"))
    meta = SessionMeta(**_filter_dict(meta_dict, _SESSION_META_FIELDS))  # type: ignore[arg-type]

    samples = [
        TelemetrySample(**_filter_dict(row, _SAMPLE_FIELDS))  # type: ignore[arg-type]
        for row in samples_table.to_pylist()
    ]

    events: list[SessionEvent] = []
    dtcs: list[DtcRecord] = []

    if s_path.name.endswith("_samples.parquet"):
        base = s_path.name[: -len("_samples.parquet")]
        events_path = s_path.with_name(f"{base}_events.parquet")
        dtcs_path = s_path.with_name(f"{base}_dtcs.parquet")
        if events_path.is_file():
            events = [
                SessionEvent(**_filter_dict(row, _EVENT_FIELDS))  # type: ignore[arg-type]
                for row in pq.read_table(events_path, use_threads=False).to_pylist()
            ]
        if dtcs_path.is_file():
            dtcs = [
                DtcRecord(**_filter_dict(row, _DTC_FIELDS))  # type: ignore[arg-type]
                for row in pq.read_table(dtcs_path, use_threads=False).to_pylist()
            ]

    return meta, samples, events, dtcs
