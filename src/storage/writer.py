"""Dedicated background worker thread for batched, non-blocking SQLite WAL persistence."""

from __future__ import annotations

import contextlib
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from models import DtcRecord, SessionEvent, SessionMeta, TelemetrySample
from storage.schema import SCHEMA_VERSION, initialize_database, open_wal_connection


@dataclass(slots=True)
class WriterStats:
    samples_written: int = 0
    events_written: int = 0
    dtcs_written: int = 0
    batches_committed: int = 0
    last_error: str | None = None


@dataclass(slots=True)
class _StartSessionCmd:
    meta: SessionMeta


@dataclass(slots=True)
class _EndSessionCmd:
    session_id: str
    ended_at_utc_ms: int
    notes: str | None = None


@dataclass(slots=True)
class _UpdateMetaCmd:
    session_id: str
    ecu_trans_address: str | None = None
    adapter_info: str | None = None


@dataclass(slots=True)
class _SampleCmd:
    sample: TelemetrySample


@dataclass(slots=True)
class _EventCmd:
    event: SessionEvent


@dataclass(slots=True)
class _DtcBatchCmd:
    records: list[DtcRecord]


@dataclass(slots=True)
class _FlushCmd:
    done: threading.Event
    checkpoint: bool = False


class _StopCmd:
    pass


_QueueItem = (
    _StartSessionCmd
    | _EndSessionCmd
    | _UpdateMetaCmd
    | _SampleCmd
    | _EventCmd
    | _DtcBatchCmd
    | _FlushCmd
    | _StopCmd
)

_INSERT_SAMPLE_SQL = """
INSERT INTO samples (
    session_id, ts_mono_ms, ts_utc_ms,
    rpm, vss_kmh, tps_pct, load_pct, gear_cmd, rpm_vss_ratio,
    tft_c, ect_c, tss_rpm, oss_rpm, epc_kpa, solenoids_mask, extra_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_EVENT_SQL = """
INSERT INTO events (
    event_id, session_id, ts_mono_ms, ts_utc_ms, event_type, label, source, notes
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_DTC_SQL = """
INSERT INTO dtc_snapshots (
    session_id, event_id, ts_mono_ms, ts_utc_ms,
    trigger, ecu_address, service, code, status_byte, raw_hex, description
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class StorageWriter:
    """Asynchronous SQLite WAL writer executing batched transactions on a dedicated worker thread.

    Guarantees:
    - Never blocks the Qt GUI thread or OBD acquisition loop on enqueue calls.
    - Batches high-frequency telemetry samples by count (`batch_size`) or time (`flush_interval_s`).
    - Immediately flushes buffered samples and commits on manual fault events and DTC snapshots
      so critical diagnostic evidence survives abrupt power loss.
    """

    def __init__(
        self,
        db_path: Path | str,
        batch_size: int = 50,
        flush_interval_s: float = 0.25,
    ) -> None:
        self.db_path = Path(db_path).expanduser()
        self.batch_size = max(1, batch_size)
        self.flush_interval_s = max(0.02, flush_interval_s)

        self._queue: queue.Queue[_QueueItem] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._stats = WriterStats()
        self._stats_lock = threading.Lock()
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    @property
    def stats(self) -> WriterStats:
        with self._stats_lock:
            return WriterStats(
                samples_written=self._stats.samples_written,
                events_written=self._stats.events_written,
                dtcs_written=self._stats.dtcs_written,
                batches_committed=self._stats.batches_committed,
                last_error=self._stats.last_error,
            )

    def start(self) -> None:
        if self.is_running:
            return
        self._ready.clear()
        self._startup_error = None
        self._running = True
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="focusscan-sqlite-writer",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            self._running = False
            raise TimeoutError("Timeout esperando inicialización de StorageWriter SQLite WAL")
        if self._startup_error is not None:
            self._running = False
            raise RuntimeError(f"Error iniciando StorageWriter: {self._startup_error}") from (
                self._startup_error
            )

    def stop(self, timeout: float = 5.0) -> None:
        if not self._running and self._thread is None:
            return
        self._running = False
        self._queue.put(_StopCmd())
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    def _ensure_running(self) -> None:
        if not self.is_running:
            raise RuntimeError("StorageWriter no está iniciado; llama start() primero")

    def start_session(self, meta: SessionMeta) -> None:
        self._ensure_running()
        self._queue.put(_StartSessionCmd(meta=meta))

    def end_session(
        self,
        session_id: str,
        ended_at_utc_ms: int,
        notes: str | None = None,
    ) -> None:
        self._ensure_running()
        self._queue.put(
            _EndSessionCmd(
                session_id=session_id,
                ended_at_utc_ms=ended_at_utc_ms,
                notes=notes,
            )
        )

    def update_session_metadata(
        self,
        session_id: str,
        ecu_trans_address: str | None = None,
        adapter_info: str | None = None,
    ) -> None:
        self._ensure_running()
        self._queue.put(
            _UpdateMetaCmd(
                session_id=session_id,
                ecu_trans_address=ecu_trans_address,
                adapter_info=adapter_info,
            )
        )

    def enqueue_sample(self, sample: TelemetrySample) -> None:
        self._ensure_running()
        self._queue.put(_SampleCmd(sample=sample))

    def enqueue_event(self, event: SessionEvent) -> None:
        self._ensure_running()
        self._queue.put(_EventCmd(event=event))

    def enqueue_dtcs(self, records: list[DtcRecord]) -> None:
        self._ensure_running()
        if not records:
            return
        self._queue.put(_DtcBatchCmd(records=list(records)))

    def flush(self, timeout: float = 5.0, checkpoint: bool = False) -> bool:
        """Wait until all previously enqueued items are committed in SQLite WAL."""
        self._ensure_running()
        done = threading.Event()
        self._queue.put(_FlushCmd(done=done, checkpoint=checkpoint))
        return done.wait(timeout=timeout)

    @staticmethod
    def _safe_rollback(conn: sqlite3.Connection) -> None:
        if conn.in_transaction:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")

    def _record_error(self, exc: Exception) -> None:
        with self._stats_lock:
            self._stats.last_error = f"{type(exc).__name__}: {exc}"

    def _flush_sample_buffer(
        self,
        conn: sqlite3.Connection,
        buffer: list[TelemetrySample],
    ) -> None:
        if not buffer:
            return
        rows = [
            (
                s.session_id,
                s.ts_mono_ms,
                s.ts_utc_ms,
                s.rpm,
                s.vss_kmh,
                s.tps_pct,
                s.load_pct,
                s.gear_cmd,
                s.rpm_vss_ratio,
                s.tft_c,
                s.ect_c,
                s.tss_rpm,
                s.oss_rpm,
                s.epc_kpa,
                s.solenoids_mask,
                s.extra_json,
            )
            for s in buffer
        ]
        conn.execute("BEGIN")
        try:
            conn.executemany(_INSERT_SAMPLE_SQL, rows)
            conn.execute("COMMIT")
            written = len(buffer)
            buffer.clear()
            with self._stats_lock:
                self._stats.samples_written += written
                self._stats.batches_committed += 1
        except sqlite3.IntegrityError as exc:
            # Isolate bad row(s) (e.g. FK mismatch) so valid samples in the batch are preserved
            self._safe_rollback(conn)
            self._record_error(exc)
            saved = 0
            conn.execute("BEGIN")
            try:
                for row in rows:
                    try:
                        conn.execute(_INSERT_SAMPLE_SQL, row)
                        saved += 1
                    except sqlite3.IntegrityError:
                        continue
                conn.execute("COMMIT")
            except Exception:
                self._safe_rollback(conn)
                raise
            finally:
                buffer.clear()
            if saved:
                with self._stats_lock:
                    self._stats.samples_written += saved
                    self._stats.batches_committed += 1
        except Exception:
            self._safe_rollback(conn)
            # Keep buffer for retry up to a safe memory ceiling
            max_keep = self.batch_size * 10
            if len(buffer) > max_keep:
                del buffer[: len(buffer) - max_keep]
            raise

    def _process_item(
        self,
        conn: sqlite3.Connection,
        item: _QueueItem,
        sample_buffer: list[TelemetrySample],
        last_flush: float,
    ) -> tuple[bool, float]:
        """Process a single queue command; return (should_stop, updated_last_flush)."""
        if isinstance(item, _SampleCmd):
            sample_buffer.append(item.sample)
            if (
                len(sample_buffer) >= self.batch_size
                or (time.monotonic() - last_flush) >= self.flush_interval_s
            ):
                self._flush_sample_buffer(conn, sample_buffer)
                last_flush = time.monotonic()
            return False, last_flush

        if isinstance(item, _StartSessionCmd):
            if sample_buffer:
                self._flush_sample_buffer(conn, sample_buffer)
            m = item.meta
            conn.execute("BEGIN")
            try:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, started_at_utc_ms, started_at_mono_ms, ended_at_utc_ms,
                        vehicle_profile, adapter_info, transport_type,
                        ecu_trans_address, polling_profile, notes, schema_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m.session_id,
                        m.started_at_utc_ms,
                        m.started_at_mono_ms,
                        m.ended_at_utc_ms,
                        m.vehicle_profile,
                        m.adapter_info,
                        m.transport_type,
                        m.ecu_trans_address,
                        m.polling_profile,
                        m.notes,
                        SCHEMA_VERSION,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                self._safe_rollback(conn)
                raise
            return False, time.monotonic()

        if isinstance(item, _UpdateMetaCmd):
            updates: list[str] = []
            params: list[object] = []
            if item.ecu_trans_address is not None:
                updates.append("ecu_trans_address = ?")
                params.append(item.ecu_trans_address)
            if item.adapter_info is not None:
                updates.append("adapter_info = ?")
                params.append(item.adapter_info)
            if updates:
                params.append(item.session_id)
                conn.execute("BEGIN")
                try:
                    conn.execute(
                        f"UPDATE sessions SET {', '.join(updates)} WHERE session_id = ?",
                        params,
                    )
                    conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback(conn)
                    raise
            return False, last_flush

        if isinstance(item, _EventCmd):
            # Immediate flush + commit for fault marker durability
            if sample_buffer:
                self._flush_sample_buffer(conn, sample_buffer)
            ev = item.event
            conn.execute("BEGIN")
            try:
                conn.execute(
                    _INSERT_EVENT_SQL,
                    (
                        ev.event_id,
                        ev.session_id,
                        ev.ts_mono_ms,
                        ev.ts_utc_ms,
                        ev.event_type,
                        ev.label,
                        ev.source,
                        ev.notes,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                self._safe_rollback(conn)
                raise
            with self._stats_lock:
                self._stats.events_written += 1
            return False, time.monotonic()

        if isinstance(item, _DtcBatchCmd):
            # Immediate flush + commit for DTC snapshot durability
            if sample_buffer:
                self._flush_sample_buffer(conn, sample_buffer)
            rows = [
                (
                    r.session_id,
                    r.event_id,
                    r.ts_mono_ms,
                    r.ts_utc_ms,
                    r.trigger,
                    r.ecu_address,
                    r.service,
                    r.code,
                    r.status_byte,
                    r.raw_hex,
                    r.description,
                )
                for r in item.records
            ]
            conn.execute("BEGIN")
            try:
                conn.executemany(_INSERT_DTC_SQL, rows)
                conn.execute("COMMIT")
            except Exception:
                self._safe_rollback(conn)
                raise
            with self._stats_lock:
                self._stats.dtcs_written += len(rows)
            return False, time.monotonic()

        if isinstance(item, _EndSessionCmd):
            if sample_buffer:
                self._flush_sample_buffer(conn, sample_buffer)
            conn.execute("BEGIN")
            try:
                if item.notes is not None:
                    conn.execute(
                        "UPDATE sessions SET ended_at_utc_ms = ?, notes = ? WHERE session_id = ?",
                        (item.ended_at_utc_ms, item.notes, item.session_id),
                    )
                else:
                    conn.execute(
                        "UPDATE sessions SET ended_at_utc_ms = ? WHERE session_id = ?",
                        (item.ended_at_utc_ms, item.session_id),
                    )
                conn.execute("COMMIT")
            except Exception:
                self._safe_rollback(conn)
                raise
            return False, time.monotonic()

        if isinstance(item, _FlushCmd):
            try:
                if sample_buffer:
                    self._flush_sample_buffer(conn, sample_buffer)
                if item.checkpoint:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                last_flush = time.monotonic()
            finally:
                item.done.set()
            return False, last_flush

        if isinstance(item, _StopCmd):
            if sample_buffer:
                self._flush_sample_buffer(conn, sample_buffer)
            with contextlib.suppress(Exception):
                conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            return True, last_flush

        return False, last_flush

    def _wake_remaining_flushes(self) -> None:
        while True:
            try:
                pending = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(pending, _FlushCmd):
                pending.done.set()

    def _worker_loop(self) -> None:
        conn: sqlite3.Connection | None = None
        sample_buffer: list[TelemetrySample] = []
        last_flush = time.monotonic()

        try:
            conn = open_wal_connection(self.db_path)
            initialize_database(conn)
        except BaseException as exc:
            self._startup_error = exc
            self._running = False
            self._ready.set()
            return

        self._ready.set()

        try:
            while True:
                now = time.monotonic()
                wait_s = max(0.01, self.flush_interval_s - (now - last_flush))
                try:
                    item = self._queue.get(timeout=wait_s)
                except queue.Empty:
                    if sample_buffer:
                        try:
                            self._flush_sample_buffer(conn, sample_buffer)
                            last_flush = time.monotonic()
                        except Exception as exc:
                            self._safe_rollback(conn)
                            self._record_error(exc)
                    continue

                try:
                    should_stop, last_flush = self._process_item(
                        conn, item, sample_buffer, last_flush
                    )
                    if should_stop:
                        break
                except Exception as exc:
                    self._safe_rollback(conn)
                    self._record_error(exc)
                    if isinstance(item, _FlushCmd):
                        item.done.set()
                    if isinstance(item, _StopCmd):
                        break
        finally:
            self._running = False
            self._wake_remaining_flushes()
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
