"""Real-time hands-free 4F27E fault detector for automatic event & DTC snapshot triggers."""

from __future__ import annotations

import json
from dataclasses import dataclass

from config import VehicleConfig
from models import TelemetrySample


@dataclass(slots=True)
class LiveDetectionThresholds:
    min_vss_kmh_3rd: float = 35.0
    min_vss_kmh_4th: float = 55.0
    min_tps_for_slip_3rd: float = 15.0
    slip_3rd_ratio_factor: float = 1.22
    loss_4th_ratio_factor: float = 1.22
    shift_grace_ms: int = 800
    min_consecutive_samples: int = 2
    drop_4_to_3_min_tps: float = 10.0
    drop_4_to_3_max_tps: float = 35.0
    drop_4_to_3_min_vss_kmh: float = 65.0
    drop_4_to_3_max_decel_kmh: float = 4.0


@dataclass(slots=True)
class LiveFaultTrigger:
    """Automatic fault detection event emitted during live road telemetry."""

    fault_type: str  # "slip_3rd" | "loss_4th" | "unexpected_drop_4_to_3" | "tcc_slip"
    label: str
    notes: str
    should_scan_dtcs: bool = True


class LiveFaultDetector:
    """Stateful O(1) per-sample detector for safe, hands-free highway 4F27E diagnostics.

    Evaluates each live sample against:
    - 3rd-gear slip (RPM/VSS or internal mechanical TSS/OSS above nominal band)
    - 4th-gear loss / rejection (4th commanded with elevated RPM/VSS or TSS/OSS)
    - Unexpected 4th -> 3rd drop at steady cruise (excluding kickdown & braking)
    - Sustained torque converter clutch (TCC) slip at highway cruise (TCS >= 250 RPM)

    A per-fault cooldown prevents repeated DTC scan pauses during one continuous episode.
    """

    def __init__(
        self,
        vehicle: VehicleConfig,
        thresholds: LiveDetectionThresholds | None = None,
        cooldown_ms: int = 25_000,
        tcc_slip_rpm_threshold: float = 250.0,
        tcc_min_consecutive_samples: int = 4,
    ) -> None:
        self.vehicle = vehicle
        self.thresholds = thresholds or LiveDetectionThresholds()
        self.cooldown_ms = max(1_000, cooldown_ms)
        self.tcc_slip_rpm_threshold = tcc_slip_rpm_threshold
        self.tcc_min_consecutive_samples = max(2, tcc_min_consecutive_samples)
        self._nom3 = vehicle.expected_rpm_per_kmh(3) or 34.1
        self._nom4 = vehicle.expected_rpm_per_kmh(4) or 24.8
        self.reset()

    def reset(self) -> None:
        self._last_gear: int | None = None
        self._last_vss: float | None = None
        self._last_gear_change_mono: int | None = None
        self._stable_4th_count: int = 0
        self._slip3_count: int = 0
        self._loss4_count: int = 0
        self._tcc_slip_count: int = 0
        self._last_trigger_mono: dict[str, int] = {}

    def _cooldown_ready(self, fault_type: str, ts_mono_ms: int) -> bool:
        prev = self._last_trigger_mono.get(fault_type)
        if prev is None:
            return True
        return (ts_mono_ms - prev) >= self.cooldown_ms

    def _mark_triggered(self, fault_type: str, ts_mono_ms: int) -> None:
        self._last_trigger_mono[fault_type] = ts_mono_ms

    @staticmethod
    def _extract_tcs(sample: TelemetrySample) -> float | None:
        if not sample.extra_json:
            return None
        try:
            data = json.loads(sample.extra_json)
            if isinstance(data, dict) and isinstance(data.get("tcs"), (int, float)):
                return float(data["tcs"])
        except (ValueError, TypeError):
            pass
        return None

    def _internal_ratio_exceeded(self, sample: TelemetrySample, gear: int) -> float | None:
        """Return internal mechanical TSS/OSS ratio if it exceeds the nominal 4F27E gear ratio."""
        if sample.tss_rpm is None or sample.oss_rpm is None or sample.oss_rpm < 100.0:
            return None
        nom_mech = self.vehicle.gear_ratios.get(gear)
        if nom_mech is None or nom_mech <= 0:
            return None
        actual = sample.tss_rpm / sample.oss_rpm
        if actual >= nom_mech * 1.18:
            return actual
        return None

    def evaluate(self, sample: TelemetrySample) -> LiveFaultTrigger | None:
        """Evaluate one live TelemetrySample and return a LiveFaultTrigger on confirmed onset."""
        cfg = self.thresholds
        gear = sample.gear_cmd
        vss = sample.vss_kmh
        tps = sample.tps_pct
        ts = sample.ts_mono_ms

        ratio = sample.rpm_vss_ratio
        if (
            ratio is None
            and sample.rpm is not None
            and vss is not None
            and vss >= self.vehicle.min_vss_for_ratio_kmh
        ):
            ratio = sample.rpm / vss

        if self._last_gear_change_mono is None:
            self._last_gear_change_mono = ts

        # 1. Track gear transitions & catch unexpected steady-cruise 4th -> 3rd drop
        drop_trigger: LiveFaultTrigger | None = None
        if gear is not None and self._last_gear is not None and gear != self._last_gear:
            not_braking = self._last_vss is None or (
                vss is not None and (self._last_vss - vss) <= cfg.drop_4_to_3_max_decel_kmh
            )
            if (
                self._last_gear == 4
                and gear == 3
                and self._stable_4th_count >= 3
                and vss is not None
                and vss >= cfg.drop_4_to_3_min_vss_kmh
                and tps is not None
                and cfg.drop_4_to_3_min_tps <= tps <= cfg.drop_4_to_3_max_tps
                and not_braking
                and ratio is not None
                and self._cooldown_ready("unexpected_drop_4_to_3", ts)
            ):
                self._mark_triggered("unexpected_drop_4_to_3", ts)
                tft_txt = f"{sample.tft_c:.1f}°C" if sample.tft_c is not None else "N/D"
                drop_trigger = LiveFaultTrigger(
                    fault_type="unexpected_drop_4_to_3",
                    label="Auto: Caída anómala 4.ª→3.ª en crucero",
                    notes=f"VSS={vss:.0f} km/h, TPS={tps:.0f}%, RPM/VSS={ratio:.1f}, TFT={tft_txt}",
                )
            self._last_gear_change_mono = ts
            self._stable_4th_count = 0
            self._slip3_count = 0
            self._loss4_count = 0
            self._tcc_slip_count = 0

        if gear is not None:
            self._last_gear = gear
        if vss is not None:
            self._last_vss = vss

        if drop_trigger is not None:
            return drop_trigger

        in_shift_grace = (ts - self._last_gear_change_mono) < cfg.shift_grace_ms
        if in_shift_grace or gear is None or vss is None:
            return None

        nom3 = self._nom3
        nom4 = self._nom4

        # 2. 3rd-gear slip (RPM/VSS or mechanical TSS/OSS)
        mech3 = self._internal_ratio_exceeded(sample, 3) if gear == 3 else None
        slip3_hit = (
            gear == 3
            and vss >= cfg.min_vss_kmh_3rd
            and (tps is None or tps >= cfg.min_tps_for_slip_3rd)
            and ((ratio is not None and ratio >= nom3 * cfg.slip_3rd_ratio_factor) or mech3)
        )
        if slip3_hit:
            self._slip3_count += 1
            if self._slip3_count >= cfg.min_consecutive_samples and self._cooldown_ready(
                "slip_3rd", ts
            ):
                self._mark_triggered("slip_3rd", ts)
                detail = (
                    f"TSS/OSS={mech3:.2f}"
                    if mech3 is not None
                    else f"RPM/VSS={ratio:.1f} (nom {nom3:.1f})"
                )
                tft_txt = f"{sample.tft_c:.1f}°C" if sample.tft_c is not None else "N/D"
                return LiveFaultTrigger(
                    fault_type="slip_3rd",
                    label="Auto: Patinamiento en 3.ª detectado",
                    notes=f"{detail}, VSS={vss:.0f} km/h, TFT={tft_txt}",
                )
        else:
            self._slip3_count = 0

        # 3. 4th-gear loss / rejection
        if gear == 4 and vss >= cfg.min_vss_kmh_4th:
            mech4 = self._internal_ratio_exceeded(sample, 4)
            loss4_hit = (ratio is not None and ratio >= nom4 * cfg.loss_4th_ratio_factor) or bool(
                mech4
            )
            if loss4_hit:
                self._loss4_count += 1
                if self._loss4_count >= cfg.min_consecutive_samples and self._cooldown_ready(
                    "loss_4th", ts
                ):
                    self._mark_triggered("loss_4th", ts)
                    detail = (
                        f"TSS/OSS={mech4:.2f}"
                        if mech4 is not None
                        else f"RPM/VSS={ratio:.1f} (nom {nom4:.1f})"
                    )
                    tft_txt = f"{sample.tft_c:.1f}°C" if sample.tft_c is not None else "N/D"
                    return LiveFaultTrigger(
                        fault_type="loss_4th",
                        label="Auto: Pérdida/rechazo de 4.ª detectada",
                        notes=f"{detail}, VSS={vss:.0f} km/h, TFT={tft_txt}",
                    )
            else:
                self._loss4_count = 0
                self._stable_4th_count += 1
        else:
            self._loss4_count = 0

        # 4. Sustained torque converter clutch (TCC) slip at highway cruise
        tcs = self._extract_tcs(sample)
        tcc_hit = (
            gear in (3, 4)
            and vss >= cfg.drop_4_to_3_min_vss_kmh
            and tps is not None
            and cfg.drop_4_to_3_min_tps <= tps <= cfg.drop_4_to_3_max_tps
            and tcs is not None
            and tcs >= self.tcc_slip_rpm_threshold
        )
        if tcc_hit:
            self._tcc_slip_count += 1
            if self._tcc_slip_count >= self.tcc_min_consecutive_samples and self._cooldown_ready(
                "tcc_slip", ts
            ):
                self._mark_triggered("tcc_slip", ts)
                tft_txt = f"{sample.tft_c:.1f}°C" if sample.tft_c is not None else "N/D"
                return LiveFaultTrigger(
                    fault_type="tcc_slip",
                    label=f"Auto: Deslizamiento TCC elevado en {gear}.ª",
                    notes=f"TCS={tcs:.0f} RPM, VSS={vss:.0f} km/h, TPS={tps:.0f}%, TFT={tft_txt}",
                )
        else:
            self._tcc_slip_count = 0

        return None
