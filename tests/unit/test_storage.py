"""Unit tests for SQLite WAL batching writer, concurrent reader, and Parquet exporter."""

from __future__ import annotations

import threading
from pathlib import Path

import pyarrow.parquet as pq
import pytest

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
from storage.parquet_export import (
    DTCS_ARROW_SCHEMA,
    EVENTS_ARROW_SCHEMA,
    SAMPLES_ARROW_SCHEMA,
    export_session_to_parquet,
    load_session_from_parquet,
)
from storage.reader import StorageReader
from storage.writer import StorageWriter


def test_sqlite_wal_mode_and_batched_background_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "focusscan.sqlite"
    mono0, utc0 = now_timestamps()
    meta = SessionMeta(
        session_id="sess_wal_01",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        adapter_info="ELM327 v1.5",
        ecu_trans_address="7E1",
    )

    with StorageWriter(db_path, batch_size=25, flush_interval_s=0.05) as writer:
        assert writer._thread is not None
        assert writer._thread.ident != threading.get_ident()

        writer.start_session(meta)
        for i in range(120):
            writer.enqueue_sample(
                TelemetrySample(
                    session_id=meta.session_id,
                    ts_mono_ms=mono0 + i * 50,
                    ts_utc_ms=utc0 + i * 50,
                    rpm=2000.0 + i * 10.0,
                    vss_kmh=60.0 + i * 0.2,
                    tps_pct=30.0,
                    load_pct=52.0,
                    gear_cmd=3,
                    rpm_vss_ratio=(2000.0 + i * 10.0) / (60.0 + i * 0.2),
                    tft_c=88.5,
                    ect_c=90.0,
                )
            )
        assert writer.flush(timeout=5.0)
        stats = writer.stats
        assert stats.last_error is None
        assert stats.samples_written == 120
        assert stats.batches_committed >= 4

    with StorageReader(db_path) as reader:
        assert reader.get_journal_mode() == "wal"
        loaded_meta = reader.get_session(meta.session_id)
        assert loaded_meta is not None
        assert loaded_meta.ecu_trans_address == "7E1"

        samples = reader.get_samples(meta.session_id)
        assert len(samples) == 120
        assert samples[0].ts_mono_ms == mono0
        assert samples[-1].ts_mono_ms == mono0 + 119 * 50


def test_immediate_flush_durability_for_fault_event_and_dtcs(tmp_path: Path) -> None:
    """Events and DTC snapshots commit immediately while writer stays open (power-loss safe)."""
    db_path = tmp_path / "durability.sqlite"
    mono0, utc0 = now_timestamps()
    meta = SessionMeta(
        session_id="sess_fault_01",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        ecu_trans_address="7E1",
    )

    # Large batch_size + long flush_interval ensures only immediate event/DTC flush commits them
    with StorageWriter(db_path, batch_size=500, flush_interval_s=30.0) as writer:
        writer.start_session(meta)
        writer.enqueue_sample(
            TelemetrySample(
                session_id=meta.session_id,
                ts_mono_ms=mono0 + 100,
                ts_utc_ms=utc0 + 100,
                rpm=3500.0,
                vss_kmh=64.0,
                gear_cmd=3,
                rpm_vss_ratio=3500.0 / 64.0,
                tft_c=93.0,
            )
        )
        ev = SessionEvent(
            session_id=meta.session_id,
            ts_mono_ms=mono0 + 120,
            ts_utc_ms=utc0 + 120,
            event_type=EventType.MANUAL_FAULT,
            label="Patinamiento 3a -> perdida 4a",
            source=EventSource.KEYBOARD_SPACE,
        )
        writer.enqueue_event(ev)
        writer.enqueue_dtcs(
            [
                DtcRecord(
                    session_id=meta.session_id,
                    event_id=ev.event_id,
                    ts_mono_ms=mono0 + 150,
                    ts_utc_ms=utc0 + 150,
                    trigger=DtcTrigger.MANUAL_FAULT,
                    ecu_address="7E1",
                    service="1902FF",
                    code="P0733",
                    status_byte=0x24,
                    raw_hex="5902FF07330024",
                    description="Gear 3 Incorrect Ratio",
                )
            ]
        )
        assert writer.flush(timeout=3.0)

        # Read concurrently while writer is still running (WAL concurrent read)
        with StorageReader(db_path) as reader:
            assert len(reader.get_samples(meta.session_id)) == 1
            events = reader.get_events(meta.session_id)
            assert len(events) == 1
            assert events[0].event_id == ev.event_id
            dtcs = reader.get_dtcs(meta.session_id)
            assert len(dtcs) == 1
            assert dtcs[0].event_id == ev.event_id
            assert dtcs[0].code == "P0733"
            assert dtcs[0].status_byte == 0x24


def test_parquet_export_schema_roundtrip_and_no_csv(tmp_path: Path) -> None:
    db_path = tmp_path / "export_test.sqlite"
    out_dir = tmp_path / "parquet_out"
    mono0, utc0 = now_timestamps()
    meta = SessionMeta(
        session_id="sess_pq_01",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        ended_at_utc_ms=utc0 + 5000,
        ecu_trans_address="7E0",
        notes="Prueba de ruta 4F27E",
    )

    with StorageWriter(db_path) as writer:
        writer.start_session(meta)
        for i in range(10):
            writer.enqueue_sample(
                TelemetrySample(
                    session_id=meta.session_id,
                    ts_mono_ms=mono0 + i * 100,
                    ts_utc_ms=utc0 + i * 100,
                    rpm=2400.0 + i * 50,
                    vss_kmh=80.0,
                    gear_cmd=4,
                    rpm_vss_ratio=(2400.0 + i * 50) / 80.0,
                    tft_c=91.0,
                    ect_c=90.0,
                )
            )
        writer.end_session(meta.session_id, utc0 + 5000)

    res = export_session_to_parquet(db_path, meta.session_id, out_dir)
    assert res.sample_count == 10
    assert res.event_count == 0
    assert res.dtc_count == 0
    assert res.samples_path.is_file()
    assert res.events_path.is_file()
    assert res.dtcs_path.is_file()

    # Strict negative constraint: never emit CSV files
    assert list(out_dir.glob("*.csv")) == []

    # Verify exact Arrow schema column names & types (ignoring metadata)
    assert pq.read_schema(res.samples_path).remove_metadata().equals(SAMPLES_ARROW_SCHEMA)
    assert pq.read_schema(res.events_path).remove_metadata().equals(EVENTS_ARROW_SCHEMA)
    assert pq.read_schema(res.dtcs_path).remove_metadata().equals(DTCS_ARROW_SCHEMA)

    # Full roundtrip reload
    reloaded_meta, samples, events, dtcs = load_session_from_parquet(res.samples_path)
    assert reloaded_meta.session_id == meta.session_id
    assert reloaded_meta.ecu_trans_address == "7E0"
    assert len(samples) == 10
    assert samples[0].rpm == pytest.approx(2400.0)
    assert events == []
    assert dtcs == []
