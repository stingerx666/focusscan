"""Configuration loading (TOML PIDs/DIDs, polling profiles, and user-space XDG paths)."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_DIR_NAME = "focusscan"
DEFAULT_PID_CONFIG_FILENAME = "pids_focus_4f27e.toml"
UI_STATE_FILENAME = "ui_state.json"


def get_data_dir() -> Path:
    """Return user-space XDG data directory (never requires root/sudo)."""
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / APP_DIR_NAME


def get_config_dir() -> Path:
    """Return user-space XDG config directory."""
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / APP_DIR_NAME


def get_sessions_dir() -> Path:
    """Return directory for SQLite WAL session databases."""
    return get_data_dir() / "sessions"


def get_exports_dir() -> Path:
    """Return directory for exported Apache Parquet files."""
    return get_data_dir() / "exports"


def ensure_user_dirs() -> tuple[Path, Path, Path]:
    """Create user-space XDG directories if missing and return (config, sessions, exports)."""
    cfg = get_config_dir()
    sessions = get_sessions_dir()
    exports = get_exports_dir()
    for directory in (cfg, sessions, exports):
        directory.mkdir(parents=True, exist_ok=True)
    return cfg, sessions, exports


def load_ui_state() -> dict[str, Any]:
    """Load persisted user-space UI preferences (last Bluetooth transport/MAC/profile)."""
    path = get_config_dir() / UI_STATE_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_ui_state(state: dict[str, Any]) -> None:
    """Persist user-space UI preferences atomically under ~/.config/focusscan/."""
    try:
        cfg_dir = get_config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        target = cfg_dir / UI_STATE_FILENAME
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
    except OSError:
        pass


def find_default_pid_config_path() -> Path:
    """Locate user override TOML or repository default config/pids_focus_4f27e.toml."""
    user_override = get_config_dir() / DEFAULT_PID_CONFIG_FILENAME
    if user_override.is_file():
        return user_override

    repo_default = Path(__file__).resolve().parent.parent / "config" / DEFAULT_PID_CONFIG_FILENAME
    if repo_default.is_file():
        return repo_default

    cwd_default = Path.cwd() / "config" / DEFAULT_PID_CONFIG_FILENAME
    if cwd_default.is_file():
        return cwd_default

    raise FileNotFoundError(
        f"No se encontró {DEFAULT_PID_CONFIG_FILENAME} en {user_override} ni en {repo_default}"
    )


@dataclass(slots=True)
class VehicleConfig:
    name: str
    protocol: str
    pcm_tx: str
    pcm_rx: str
    tcm_tx: str
    tcm_rx: str
    functional_tx: str
    tire_circumference_m: float
    final_drive_ratio: float
    min_vss_for_ratio_kmh: float
    gear_ratios: dict[int, float] = field(default_factory=dict)

    def expected_rpm_per_kmh(self, gear: int) -> float | None:
        """Compute theoretical engine RPM per km/h (locked TCC) for a given 4F27E gear."""
        ratio = self.gear_ratios.get(gear)
        if ratio is None or self.tire_circumference_m <= 0:
            return None
        # wheel_rpm = (vss_kmh * 1000 / 60) / tire_circumference_m
        # engine_rpm = wheel_rpm * final_drive_ratio * gear_ratio
        return (1000.0 / 60.0) / self.tire_circumference_m * self.final_drive_ratio * ratio


@dataclass(slots=True)
class TftCalibration:
    output_unit: str = "C"
    primary_signal: str = "tft_primary"
    fallback_signal: str = "tft_fallback"
    plausible_min_c: float = -40.0
    plausible_max_c: float = 160.0
    scale: float = 1.0
    offset_c: float = 0.0

    def to_celsius(self, raw_scaled: float, raw_unit: str = "C") -> float:
        """Convert scaled sensor reading (in raw_unit 'C' or 'F') into calibrated °C."""
        unit = raw_unit.upper()
        temp_c = (raw_scaled - 32.0) * (5.0 / 9.0) if unit == "F" else raw_scaled
        return temp_c * self.scale + self.offset_c

    def is_plausible(self, temp_c: float) -> bool:
        return self.plausible_min_c <= temp_c <= self.plausible_max_c

    def format_display(self, temp_c: float) -> tuple[float, str]:
        if self.output_unit.upper() == "F":
            return (temp_c * 9.0 / 5.0 + 32.0, "°F")
        return (temp_c, "°C")


@dataclass(slots=True)
class PollingProfile:
    key: str
    label: str
    description: str
    high_priority: list[str]
    low_priority: list[str]
    low_priority_interval_s: float = 3.0


@dataclass(slots=True)
class SignalDefinition:
    key: str
    name: str
    command: str
    response_prefix: str
    ecu: str
    priority: str
    data_bytes: int
    signed: bool = False
    scale: float = 1.0
    offset: float = 0.0
    unit: str = ""
    raw_unit: str | None = None
    optional: bool = False
    bit_labels: list[str] = field(default_factory=list)

    def decode_bytes(self, payload: bytes) -> float:
        """Decode big-endian payload bytes into engineering units."""
        if len(payload) < self.data_bytes:
            raise ValueError(
                f"Señal '{self.key}' requiere {self.data_bytes} bytes, recibió {len(payload)}"
            )
        raw_int = int.from_bytes(payload[: self.data_bytes], byteorder="big", signed=self.signed)
        return raw_int * self.scale + self.offset


@dataclass(slots=True)
class FocusScanConfig:
    vehicle: VehicleConfig
    tft_calibration: TftCalibration
    polling_profiles: dict[str, PollingProfile]
    signals: dict[str, SignalDefinition]
    source_path: Path

    def get_profile(self, profile_key: str) -> PollingProfile:
        if profile_key not in self.polling_profiles:
            valid = ", ".join(sorted(self.polling_profiles))
            raise KeyError(f"Perfil de sondeo '{profile_key}' no existe. Disponibles: {valid}")
        return self.polling_profiles[profile_key]


def load_pid_config(path: Path | str | None = None) -> FocusScanConfig:
    """Load and validate FocusScan PID/DID TOML configuration."""
    resolved = Path(path).expanduser() if path is not None else find_default_pid_config_path()
    with resolved.open("rb") as fh:
        raw = tomllib.load(fh)

    v = raw["vehicle"]
    gear_ratios = {int(k): float(val) for k, val in v.get("gear_ratios", {}).items()}
    vehicle = VehicleConfig(
        name=str(v["name"]),
        protocol=str(v["protocol"]),
        pcm_tx=str(v["pcm_tx"]).upper(),
        pcm_rx=str(v["pcm_rx"]).upper(),
        tcm_tx=str(v["tcm_tx"]).upper(),
        tcm_rx=str(v["tcm_rx"]).upper(),
        functional_tx=str(v.get("functional_tx", "7DF")).upper(),
        tire_circumference_m=float(v["tire_circumference_m"]),
        final_drive_ratio=float(v["final_drive_ratio"]),
        min_vss_for_ratio_kmh=float(v.get("min_vss_for_ratio_kmh", 5.0)),
        gear_ratios=gear_ratios,
    )

    tft_raw = raw.get("calibration", {}).get("tft", {})
    tft_cal = TftCalibration(
        output_unit=str(tft_raw.get("output_unit", "C")).upper(),
        primary_signal=str(tft_raw.get("primary_signal", "tft_primary")),
        fallback_signal=str(tft_raw.get("fallback_signal", "tft_fallback")),
        plausible_min_c=float(tft_raw.get("plausible_min_c", -40.0)),
        plausible_max_c=float(tft_raw.get("plausible_max_c", 160.0)),
        scale=float(tft_raw.get("scale", 1.0)),
        offset_c=float(tft_raw.get("offset_c", 0.0)),
    )

    signals: dict[str, SignalDefinition] = {}
    for key, sig in raw.get("signals", {}).items():
        signals[key] = SignalDefinition(
            key=key,
            name=str(sig["name"]),
            command=str(sig["command"]).replace(" ", "").upper(),
            response_prefix=str(sig["response_prefix"]).replace(" ", "").upper(),
            ecu=str(sig["ecu"]).lower(),
            priority=str(sig["priority"]).lower(),
            data_bytes=int(sig["data_bytes"]),
            signed=bool(sig.get("signed", False)),
            scale=float(sig.get("scale", 1.0)),
            offset=float(sig.get("offset", 0.0)),
            unit=str(sig.get("unit", "")),
            raw_unit=str(sig["raw_unit"]).upper() if "raw_unit" in sig else None,
            optional=bool(sig.get("optional", False)),
            bit_labels=[str(lbl) for lbl in sig.get("bit_labels", [])],
        )

    profiles: dict[str, PollingProfile] = {}
    for key, prof in raw.get("polling_profiles", {}).items():
        high = [str(s) for s in prof.get("high_priority", [])]
        low = [str(s) for s in prof.get("low_priority", [])]
        for sig_key in (*high, *low):
            if sig_key not in signals:
                raise ValueError(
                    f"Perfil '{key}' referencia la señal inexistente '{sig_key}' en {resolved}"
                )
        profiles[key] = PollingProfile(
            key=key,
            label=str(prof.get("label", key)),
            description=str(prof.get("description", "")),
            high_priority=high,
            low_priority=low,
            low_priority_interval_s=float(prof.get("low_priority_interval_s", 3.0)),
        )

    if not profiles:
        raise ValueError(f"No se definieron polling_profiles en {resolved}")

    return FocusScanConfig(
        vehicle=vehicle,
        tft_calibration=tft_cal,
        polling_profiles=profiles,
        signals=signals,
        source_path=resolved,
    )
