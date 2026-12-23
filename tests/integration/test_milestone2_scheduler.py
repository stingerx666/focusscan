"""Milestone 2 E2E integration tests: PollingScheduler + Mock 4F27E + SQLite WAL + Parquet."""

from __future__ import annotations

import asyncio
from pathlib import Path

from config import load_pid_config
from models import DtcTrigger, EventSource, EventType, TelemetrySample
from obd.elm327 import Elm327Client
from obd.scheduler import PollingScheduler, SchedulerMetrics
from storage.parquet_export import export_session_to_parquet, load_session_from_parquet
from storage.reader import StorageReader
from storage.writer import StorageWriter
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig


async def test_scheduler_full_4f27e_fault_session_wal_and_parquet(tmp_path: Path) -> None:
    cfg = load_pid_config()
    db_path = tmp_path / "focusscan_m2.sqlite"
    export_dir = tmp_path / "exports"

    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            tft_mode="primary",
            manual_clock=True,
            initial_time_s=18.0,  # Start in normal 3rd gear
        )
    )

    received_samples: list[TelemetrySample] = []
    dtc_callbacks: list[tuple[str, int]] = []

    def _on_sample(sample: TelemetrySample, _metrics: SchedulerMetrics) -> None:
        received_samples.append(sample)

    def _on_dtc(trigger: str, records: list) -> None:
        dtc_callbacks.append((trigger, len(records)))

    async with mock:
        client = Elm327Client(mock)
        with StorageWriter(db_path, batch_size=15, flush_interval_s=0.05) as writer:
            scheduler = PollingScheduler(
                client=client,
                config=cfg,
                writer=writer,
                profile_key="diag_3_4_max_hz",
                on_sample=_on_sample,
                on_dtc_snapshot=_on_dtc,
            )
            start_res = await scheduler.start(session_id="m2_e2e_01")
            assert start_res.detected_ecu.trans_tx == "7E1"
            assert start_res.detected_ecu.tft_did == "221674"
            assert start_res.initial_dtcs == []  # Clean at t=18s before slip starts

            # Let live loop gather normal 3rd-gear samples
            while len(received_samples) < 8:
                await asyncio.sleep(0.002)

            # Verify low-priority TFT/ECT were NOT queried on every fast cycle
            tft_queries_before = sum(1 for c in mock.command_history if c == "221674")
            assert tft_queries_before <= 3  # 1 autodetect + 1 initial low-priority cycle

            # Advance into 3rd-gear slip (t=24s) and fire atomic MARCAR FALLA + SNAPSHOT DTC
            mock.set_time(24.0)
            target_count = len(received_samples) + 5
            while len(received_samples) < target_count:
                await asyncio.sleep(0.002)

            ev_slip, dtcs_slip = await scheduler.trigger_fault_snapshot(
                label="Patinamiento severo en 3a",
                source=EventSource.KEYBOARD_SPACE,
            )
            assert ev_slip.event_type == EventType.MANUAL_FAULT
            assert {d.code for d in dtcs_slip} == {"P0733"}
            assert {d.service for d in dtcs_slip} == {"07", "1902FF"}

            # Advance into 4th-gear loss (t=34s) and fire second snapshot while loop keeps running
            mock.set_time(34.0)
            target_count = len(received_samples) + 5
            while len(received_samples) < target_count:
                await asyncio.sleep(0.002)

            ev_loss, dtcs_loss = await scheduler.trigger_fault_snapshot(
                label="Perdida de 4a velocidad",
                source=EventSource.TOUCH,
            )
            assert {"P0733", "P0734", "P0750"} <= {d.code for d in dtcs_loss}
            assert {"03", "07", "1902FF"} <= {d.service for d in dtcs_loss}

            # Stop session -> captures end-of-session DTCs and flushes WAL
            end_dtcs = await scheduler.stop(notes="Prueba M2 completada")
            assert {"P0733", "P0734", "P0750"} <= {d.code for d in end_dtcs}
            assert scheduler.metrics.effective_hz > 0.0
            assert scheduler.metrics.fault_snapshots_taken == 2
            assert writer.stats.last_error is None

    # Verify SQLite WAL contents
    with StorageReader(db_path) as reader:
        assert reader.get_journal_mode() == "wal"
        samples = reader.get_samples("m2_e2e_01")
        events = reader.get_events("m2_e2e_01")
        dtcs = reader.get_dtcs("m2_e2e_01")

        assert len(samples) == len(received_samples)
        assert len(samples) >= 18
        assert all(s.tft_c is not None and s.ect_c is not None for s in samples)
        assert {s.gear_cmd for s in samples} == {3, 4}

        event_types = [e.event_type for e in events]
        assert event_types[0] == EventType.SESSION_START
        assert event_types.count(EventType.MANUAL_FAULT) == 2
        assert event_types[-1] == EventType.SESSION_END

        triggers_seen = {d.trigger for d in dtcs}
        assert DtcTrigger.MANUAL_FAULT in triggers_seen
        assert DtcTrigger.SESSION_END in triggers_seen
        assert any(d.event_id == ev_slip.event_id and d.code == "P0733" for d in dtcs)
        assert any(d.event_id == ev_loss.event_id and d.code == "P0734" for d in dtcs)

    # Export to Parquet and verify exact parity + zero CSV files
    pq_res = export_session_to_parquet(db_path, "m2_e2e_01", export_dir)
    assert list(export_dir.glob("*.csv")) == []
    pq_meta, pq_samples, pq_events, pq_dtcs = load_session_from_parquet(pq_res.samples_path)
    assert pq_meta.ecu_trans_address == "7E1"
    assert len(pq_samples) == len(samples)
    assert len(pq_events) == len(events)
    assert len(pq_dtcs) == len(dtcs)


async def test_scheduler_pcm_integrated_and_tft_fallback_zero_atsh_overhead() -> None:
    """When 4F27E is integrated in PCM 7E0 + TFT fallback 221E1C, polling needs 0 ATSH switches."""
    cfg = load_pid_config()
    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="normal",
            trans_ecu="7E0",
            tft_mode="fallback_only",
            manual_clock=True,
            initial_time_s=22.0,
        )
    )
    async with mock:
        client = Elm327Client(mock)
        scheduler = PollingScheduler(client=client, config=cfg, profile_key="full_4f27e")
        start_res = await scheduler.prepare_session(session_id="m2_pcm_fallback")
        assert start_res.detected_ecu.trans_tx == "7E0"
        assert start_res.detected_ecu.tft_did == "221E1C"

        # Prime first sample and record ATSH counter after initial header setup
        s1 = await scheduler.poll_once()
        assert s1.gear_cmd == 3
        assert s1.tft_c is not None and 70.0 <= s1.tft_c <= 110.0
        assert s1.tss_rpm is not None and s1.oss_rpm is not None and s1.epc_kpa is not None
        switches_after_first = client.header_switches

        # Subsequent cycles should perform ZERO ATSH header switches because all signals are on 7E0
        for _ in range(5):
            await scheduler.poll_once()
        assert client.header_switches == switches_after_first
