"""End-to-end Milestone 1 integration test: Mock 4F27E -> SQLite WAL worker -> Apache Parquet."""

from __future__ import annotations

from pathlib import Path

import pytest

from config import load_pid_config
from models import (
    DtcRecord,
    DtcTrigger,
    EventSource,
    EventType,
    SessionEvent,
    SessionMeta,
    TelemetrySample,
    TransportType,
    now_timestamps,
)
from storage.parquet_export import export_session_to_parquet, load_session_from_parquet
from storage.reader import StorageReader
from storage.writer import StorageWriter
from transport.mock_elm327 import MockElm327Transport, MockScenarioConfig


def _hex_payload(response: str, expected_prefix: str) -> bytes:
    tokens = response.replace(" ", "")
    assert tokens.startswith(expected_prefix), f"Esperaba {expected_prefix}, obtuve {response}"
    return bytes.fromhex(tokens[len(expected_prefix) :])


async def test_mock_4f27e_slip_and_4th_loss_to_sqlite_wal_and_parquet(tmp_path: Path) -> None:
    cfg = load_pid_config()
    db_path = tmp_path / "sessions" / "focusscan.sqlite"
    export_dir = tmp_path / "exports"

    mock = MockElm327Transport(
        MockScenarioConfig(
            scenario="slip_3_loss_4",
            trans_ecu="7E1",
            manual_clock=True,
            initial_time_s=0.0,
        )
    )

    mono0, utc0 = now_timestamps()
    meta = SessionMeta(
        session_id="integ_4f27e_001",
        started_at_utc_ms=utc0,
        started_at_mono_ms=mono0,
        adapter_info=mock.device_info,
        transport_type=TransportType.MOCK,
        ecu_trans_address="7E1",
        polling_profile="full_4f27e",
    )

    async with mock:
        # Basic ELM327 HS-CAN init
        for cmd in ("ATZ", "ATE0", "ATL0", "ATS1", "ATH0", "ATSP6"):
            await mock.send_command(cmd)

        with StorageWriter(db_path, batch_size=10, flush_interval_s=0.05) as writer:
            writer.start_session(meta)

            # Simulate driving from t=2s through 1st, 2nd, 3rd normal, 3rd slip, and 4th loss
            for step_idx, sim_t in enumerate(range(2, 38, 2)):
                mock.set_time(float(sim_t))

                # Read PCM standard PIDs
                await mock.send_command("ATSH 7E0")
                rpm = cfg.signals["rpm"].decode_bytes(
                    _hex_payload(await mock.send_command("010C"), "410C")
                )
                vss = cfg.signals["vss"].decode_bytes(
                    _hex_payload(await mock.send_command("010D"), "410D")
                )
                tps = cfg.signals["tps"].decode_bytes(
                    _hex_payload(await mock.send_command("0111"), "4111")
                )
                load = cfg.signals["load"].decode_bytes(
                    _hex_payload(await mock.send_command("0104"), "4104")
                )
                ect = cfg.signals["ect"].decode_bytes(
                    _hex_payload(await mock.send_command("0105"), "4105")
                )

                # Read TCM 4F27E Mode 22 DIDs
                await mock.send_command("ATSH 7E1")
                gear = int(
                    round(
                        cfg.signals["gear_cmd"].decode_bytes(
                            _hex_payload(await mock.send_command("2211B3"), "6211B3")
                        )
                    )
                )
                tft_raw_f = cfg.signals["tft_primary"].decode_bytes(
                    _hex_payload(await mock.send_command("221674"), "621674")
                )
                tft_c = cfg.tft_calibration.to_celsius(tft_raw_f, "F")
                tss = cfg.signals["tss"].decode_bytes(
                    _hex_payload(await mock.send_command("2211BD"), "6211BD")
                )
                oss = cfg.signals["oss"].decode_bytes(
                    _hex_payload(await mock.send_command("2211B5"), "6211B5")
                )
                epc = cfg.signals["epc"].decode_bytes(
                    _hex_payload(await mock.send_command("2211B4"), "6211B4")
                )
                solenoids = int(
                    cfg.signals["solenoids"].decode_bytes(
                        _hex_payload(await mock.send_command("2211B2"), "6211B2")
                    )
                )

                ratio = (rpm / vss) if vss >= cfg.vehicle.min_vss_for_ratio_kmh else None
                ts_mono = mono0 + step_idx * 2000
                ts_utc = utc0 + step_idx * 2000

                writer.enqueue_sample(
                    TelemetrySample(
                        session_id=meta.session_id,
                        ts_mono_ms=ts_mono,
                        ts_utc_ms=ts_utc,
                        rpm=rpm,
                        vss_kmh=vss,
                        tps_pct=tps,
                        load_pct=load,
                        gear_cmd=gear,
                        rpm_vss_ratio=ratio,
                        tft_c=tft_c,
                        ect_c=ect,
                        tss_rpm=tss,
                        oss_rpm=oss,
                        epc_kpa=epc,
                        solenoids_mask=solenoids,
                    )
                )

                # Driver hits MARCAR FALLA + SNAPSHOT DTC during 4th-gear loss (t=34s)
                if sim_t == 34:
                    ev = SessionEvent(
                        session_id=meta.session_id,
                        ts_mono_ms=ts_mono + 10,
                        ts_utc_ms=ts_utc + 10,
                        event_type=EventType.MANUAL_FAULT,
                        label="Perdida de 4a tras patinamiento en 3a",
                        source=EventSource.TOUCH,
                    )
                    writer.enqueue_event(ev)

                    raw_03 = await mock.send_command("03")
                    raw_07 = await mock.send_command("07")
                    raw_uds = await mock.send_command("1902FF")

                    writer.enqueue_dtcs(
                        [
                            DtcRecord(
                                session_id=meta.session_id,
                                event_id=ev.event_id,
                                ts_mono_ms=ts_mono + 50,
                                ts_utc_ms=ts_utc + 50,
                                trigger=DtcTrigger.MANUAL_FAULT,
                                ecu_address="7E1",
                                service="03",
                                code="P0734",
                                raw_hex=raw_03,
                                description="Gear 4 Incorrect Ratio",
                            ),
                            DtcRecord(
                                session_id=meta.session_id,
                                event_id=ev.event_id,
                                ts_mono_ms=ts_mono + 60,
                                ts_utc_ms=ts_utc + 60,
                                trigger=DtcTrigger.MANUAL_FAULT,
                                ecu_address="7E1",
                                service="07",
                                code="P0750",
                                raw_hex=raw_07,
                                description="Shift Solenoid A Malfunction",
                            ),
                            DtcRecord(
                                session_id=meta.session_id,
                                event_id=ev.event_id,
                                ts_mono_ms=ts_mono + 70,
                                ts_utc_ms=ts_utc + 70,
                                trigger=DtcTrigger.MANUAL_FAULT,
                                ecu_address="7E1",
                                service="1902FF",
                                code="P0733",
                                status_byte=0x68,
                                raw_hex=raw_uds,
                                description="Gear 3 Incorrect Ratio",
                            ),
                        ]
                    )

            writer.end_session(meta.session_id, utc0 + 38_000)
            assert writer.flush(timeout=5.0)
            assert writer.stats.last_error is None

    # Verify SQLite WAL contents
    with StorageReader(db_path) as reader:
        assert reader.get_journal_mode() == "wal"
        summaries = reader.list_sessions()
        assert len(summaries) == 1
        assert summaries[0].sample_count == 18
        assert summaries[0].event_count == 1
        assert summaries[0].dtc_count == 3
        assert summaries[0].max_tft_c is not None and summaries[0].max_tft_c >= 94.0

        sql_samples = reader.get_samples(meta.session_id)
        gears_seen = {s.gear_cmd for s in sql_samples}
        assert gears_seen == {1, 2, 3, 4}

        # Confirm 4th-gear loss ratio is abnormally high compared to nominal 4th (~24.8 RPM/kmh)
        gear4_ratios = [
            s.rpm_vss_ratio for s in sql_samples if s.gear_cmd == 4 and s.rpm_vss_ratio is not None
        ]
        assert gear4_ratios
        assert max(gear4_ratios) > 35.0

    # Export to Parquet and verify exact parity with SQLite
    pq_res = export_session_to_parquet(db_path, meta.session_id, export_dir)
    assert pq_res.sample_count == 18
    assert pq_res.event_count == 1
    assert pq_res.dtc_count == 3
    assert list(export_dir.glob("*.csv")) == []

    pq_meta, pq_samples, pq_events, pq_dtcs = load_session_from_parquet(pq_res.samples_path)
    assert pq_meta.session_id == meta.session_id
    assert len(pq_samples) == 18
    assert len(pq_events) == 1
    assert len(pq_dtcs) == 3
    assert pq_samples[-1].gear_cmd == 4
    assert pq_samples[-1].tft_c == pytest.approx(sql_samples[-1].tft_c)
    assert {d.code for d in pq_dtcs} == {"P0733", "P0734", "P0750"}
