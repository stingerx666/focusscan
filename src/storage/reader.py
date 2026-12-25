"""Read-only SQLite WAL session reader for analysis, UI inspection, and Parquet export."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from models import DtcRecord, SessionEvent, SessionMeta, TelemetrySample
from storage.schema import open_readonly_connection


@dataclass(slots=True)
class SessionSummary:
    meta: SessionMeta
    sample_count: int
    event_count: int
    dtc_count: int
    duration_s: float
    avg_hz: float
    max_tft_c: float | None


class StorageReader:
    """Concurrent-safe reader for FocusScan SQLite WAL session databases."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).expanduser()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        if self._conn is None:
            self._conn = open_readonly_connection(self.db_path)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _conn_or_open(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def get_journal_mode(self) -> str:
        conn = self._conn_or_open()
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else ""

    def _row_to_meta(self, row: sqlite3.Row) -> SessionMeta:
        return SessionMeta(
            session_id=str(row["session_id"]),
            started_at_utc_ms=int(row["started_at_utc_ms"]),
            started_at_mono_ms=int(row["started_at_mono_ms"]),
            ended_at_utc_ms=int(row["ended_at_utc_ms"])
            if row["ended_at_utc_ms"] is not None
            else None,
            vehicle_profile=str(row["vehicle_profile"]),
            adapter_info=str(row["adapter_info"]),
            transport_type=str(row["transport_type"]),
            ecu_trans_address=str(row["ecu_trans_address"]),
            polling_profile=str(row["polling_profile"]),
            notes=str(row["notes"]),
        )

    def get_session(self, session_id: str) -> SessionMeta | None:
        conn = self._conn_or_open()
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return self._row_to_meta(row) if row is not None else None

    def list_sessions(self) -> list[SessionSummary]:
        conn = self._conn_or_open()
        rows = conn.execute("SELECT * FROM sessions ORDER BY started_at_utc_ms DESC").fetchall()

        summaries: list[SessionSummary] = []
        for row in rows:
            meta = self._row_to_meta(row)
            sid = meta.session_id
            s_agg = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       MIN(ts_mono_ms) AS min_ts,
                       MAX(ts_mono_ms) AS max_ts,
                       MAX(tft_c) AS max_tft
                FROM samples
                WHERE session_id = ?
                """,
                (sid,),
            ).fetchone()
            ev_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM events WHERE session_id = ?",
                    (sid,),
                ).fetchone()[0]
            )
            dtc_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM dtc_snapshots WHERE session_id = ?",
                    (sid,),
                ).fetchone()[0]
            )

            sample_count = int(s_agg["cnt"]) if s_agg else 0
            min_ts = s_agg["min_ts"] if s_agg else None
            max_ts = s_agg["max_ts"] if s_agg else None
            duration_s = (
                max(0.0, (int(max_ts) - int(min_ts)) / 1000.0)
                if min_ts is not None and max_ts is not None
                else 0.0
            )
            avg_hz = (sample_count / duration_s) if duration_s > 0.0 else 0.0
            max_tft_c = float(s_agg["max_tft"]) if s_agg and s_agg["max_tft"] is not None else None

            summaries.append(
                SessionSummary(
                    meta=meta,
                    sample_count=sample_count,
                    event_count=ev_cnt,
                    dtc_count=dtc_cnt,
                    duration_s=duration_s,
                    avg_hz=avg_hz,
                    max_tft_c=max_tft_c,
                )
            )
        return summaries

    def get_samples(
        self,
        session_id: str,
        start_mono_ms: int | None = None,
        end_mono_ms: int | None = None,
    ) -> list[TelemetrySample]:
        conn = self._conn_or_open()
        clauses = ["session_id = ?"]
        params: list[object] = [session_id]
        if start_mono_ms is not None:
            clauses.append("ts_mono_ms >= ?")
            params.append(start_mono_ms)
        if end_mono_ms is not None:
            clauses.append("ts_mono_ms <= ?")
            params.append(end_mono_ms)

        sql = f"SELECT * FROM samples WHERE {' AND '.join(clauses)} ORDER BY ts_mono_ms ASC, id ASC"
        rows = conn.execute(sql, params).fetchall()
        return [
            TelemetrySample(
                session_id=str(r["session_id"]),
                ts_mono_ms=int(r["ts_mono_ms"]),
                ts_utc_ms=int(r["ts_utc_ms"]),
                rpm=float(r["rpm"]) if r["rpm"] is not None else None,
                vss_kmh=float(r["vss_kmh"]) if r["vss_kmh"] is not None else None,
                tps_pct=float(r["tps_pct"]) if r["tps_pct"] is not None else None,
                load_pct=float(r["load_pct"]) if r["load_pct"] is not None else None,
                gear_cmd=int(r["gear_cmd"]) if r["gear_cmd"] is not None else None,
                rpm_vss_ratio=float(r["rpm_vss_ratio"]) if r["rpm_vss_ratio"] is not None else None,
                tft_c=float(r["tft_c"]) if r["tft_c"] is not None else None,
                ect_c=float(r["ect_c"]) if r["ect_c"] is not None else None,
                tss_rpm=float(r["tss_rpm"]) if r["tss_rpm"] is not None else None,
                oss_rpm=float(r["oss_rpm"]) if r["oss_rpm"] is not None else None,
                epc_kpa=float(r["epc_kpa"]) if r["epc_kpa"] is not None else None,
                solenoids_mask=int(r["solenoids_mask"])
                if r["solenoids_mask"] is not None
                else None,
                extra_json=str(r["extra_json"]) if r["extra_json"] is not None else None,
            )
            for r in rows
        ]

    def get_events(self, session_id: str) -> list[SessionEvent]:
        conn = self._conn_or_open()
        rows = conn.execute(
            "SELECT * FROM events WHERE session_id = ? ORDER BY ts_mono_ms ASC",
            (session_id,),
        ).fetchall()
        return [
            SessionEvent(
                event_id=str(r["event_id"]),
                session_id=str(r["session_id"]),
                ts_mono_ms=int(r["ts_mono_ms"]),
                ts_utc_ms=int(r["ts_utc_ms"]),
                event_type=str(r["event_type"]),
                label=str(r["label"]),
                source=str(r["source"]),
                notes=str(r["notes"]),
            )
            for r in rows
        ]

    def get_dtcs(self, session_id: str) -> list[DtcRecord]:
        conn = self._conn_or_open()
        rows = conn.execute(
            "SELECT * FROM dtc_snapshots WHERE session_id = ? ORDER BY ts_mono_ms ASC, id ASC",
            (session_id,),
        ).fetchall()
        return [
            DtcRecord(
                session_id=str(r["session_id"]),
                event_id=str(r["event_id"]) if r["event_id"] is not None else None,
                ts_mono_ms=int(r["ts_mono_ms"]),
                ts_utc_ms=int(r["ts_utc_ms"]),
                trigger=str(r["trigger"]),
                ecu_address=str(r["ecu_address"]),
                service=str(r["service"]),
                code=str(r["code"]),
                status_byte=int(r["status_byte"]) if r["status_byte"] is not None else None,
                raw_hex=str(r["raw_hex"]),
                description=str(r["description"]),
            )
            for r in rows
        ]
