"""Unit tests for PID/DID TOML configuration, TFT calibration, and XDG user paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from config import (
    TftCalibration,
    ensure_user_dirs,
    get_config_dir,
    get_data_dir,
    load_pid_config,
)


def test_load_default_focus_4f27e_config() -> None:
    cfg = load_pid_config()
    assert cfg.vehicle.protocol == "ATSP6"
    assert cfg.vehicle.pcm_tx == "7E0"
    assert cfg.vehicle.pcm_rx == "7E8"
    assert cfg.vehicle.tcm_tx == "7E1"
    assert cfg.vehicle.tcm_rx == "7E9"

    # Expected 4F27E nominal RPM/kmh ratios must decrease monotonically 1 -> 4
    ratios = [cfg.vehicle.expected_rpm_per_kmh(g) for g in (1, 2, 3, 4)]
    assert all(r is not None and r > 0 for r in ratios)
    assert ratios[0] > ratios[1] > ratios[2] > ratios[3]  # type: ignore[operator]

    # Required polling profiles and signals exist
    diag = cfg.get_profile("diag_3_4_max_hz")
    assert set(diag.high_priority) == {"rpm", "vss", "tps", "load", "gear_cmd"}
    assert "tft_primary" in diag.low_priority
    assert "ect" in diag.low_priority

    full = cfg.get_profile("full_4f27e")
    for extended in ("tss", "oss", "epc", "solenoids"):
        assert extended in full.high_priority
        assert extended in cfg.signals

    road = cfg.get_profile("road_5m5p_complete")
    for key in ("rpm", "vss", "tps", "load", "gear_cmd", "tss_5m5p", "oss", "tcs"):
        assert key in road.high_priority
    for key in ("tft_primary", "tft_v", "conv_ratio", "tr_mask", "tcm_vpwr", "baro_kpa", "ect"):
        assert key in road.low_priority
    # Verified live 5M5P-14C337-EA byte decodings
    assert cfg.signals["tss_5m5p"].decode_bytes(bytes([0x0A, 0xAC])) == pytest.approx(683.0)
    assert cfg.signals["tcs"].decode_bytes(bytes([0x00, 0xCF])) == pytest.approx(51.75)
    assert cfg.signals["conv_ratio"].decode_bytes(bytes([0x3A, 0xC0])) == pytest.approx(
        15040 / 16384
    )
    assert cfg.signals["tft_v"].decode_bytes(bytes([0x87, 0x80])) == pytest.approx(
        0x8780 * 5.0 / 65536
    )
    assert cfg.signals["tcm_vpwr"].decode_bytes(bytes([0x34, 0x8A])) == pytest.approx(13.45)


def test_signal_decoding_standard_and_ford_dids() -> None:
    cfg = load_pid_config()

    # RPM: 0x1F40 = 8000 -> 8000 * 0.25 = 2000.0 rpm
    assert cfg.signals["rpm"].decode_bytes(bytes([0x1F, 0x40])) == pytest.approx(2000.0)

    # VSS: 0x50 = 80 km/h
    assert cfg.signals["vss"].decode_bytes(bytes([0x50])) == pytest.approx(80.0)

    # ECT: 0x82 = 130 -> 130 - 40 = 90 °C
    assert cfg.signals["ect"].decode_bytes(bytes([0x82])) == pytest.approx(90.0)

    # Gear 2211B3 half-step: 0x06 -> 3rd gear, 0x08 -> 4th gear
    assert cfg.signals["gear_cmd"].decode_bytes(bytes([0x06])) == pytest.approx(3.0)
    assert cfg.signals["gear_cmd"].decode_bytes(bytes([0x08])) == pytest.approx(4.0)

    # TFT 221674 signed 1/8 °F: 194 °F = 90 °C -> raw = 194 * 8 = 1552 = 0x0610
    raw_tft_f = cfg.signals["tft_primary"].decode_bytes(bytes([0x06, 0x10]))
    assert raw_tft_f == pytest.approx(194.0)
    assert cfg.tft_calibration.to_celsius(raw_tft_f, "F") == pytest.approx(90.0)

    # TFT 221E1C signed 1/16 °C negative cold start: -10 °C -> raw = -160
    raw_cold = (-160).to_bytes(2, "big", signed=True)
    assert cfg.signals["tft_fallback"].decode_bytes(raw_cold) == pytest.approx(-10.0)


def test_tft_calibration_units_and_plausibility() -> None:
    cal = TftCalibration(output_unit="F", scale=1.0, offset_c=1.5)
    assert cal.to_celsius(212.0, "F") == pytest.approx(101.5)
    val, unit = cal.format_display(100.0)
    assert val == pytest.approx(212.0)
    assert unit == "°F"
    assert cal.is_plausible(92.0)
    assert not cal.is_plausible(220.0)


def test_xdg_user_directories_respect_env_without_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))

    assert get_data_dir() == tmp_path / "data" / "focusscan"
    assert get_config_dir() == tmp_path / "cfg" / "focusscan"
    cfg_dir, sessions_dir, exports_dir = ensure_user_dirs()
    assert cfg_dir.is_dir()
    assert sessions_dir.is_dir()
    assert exports_dir.is_dir()


def test_invalid_profile_signal_raises(tmp_path: Path) -> None:
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text(
        """
[vehicle]
name = "Test"
protocol = "ATSP6"
pcm_tx = "7E0"
pcm_rx = "7E8"
tcm_tx = "7E1"
tcm_rx = "7E9"
tire_circumference_m = 1.985
final_drive_ratio = 4.06

[polling_profiles.broken]
high_priority = ["does_not_exist"]
low_priority = []

[signals.rpm]
name = "RPM"
command = "010C"
response_prefix = "410C"
ecu = "pcm"
priority = "high"
data_bytes = 2
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="does_not_exist"):
        load_pid_config(bad_toml)
