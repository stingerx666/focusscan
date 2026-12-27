"""TOML-driven OBD2 PID & Ford Mode 22 DID decoder, TFT calibration, and derived RPM/VSS."""

from __future__ import annotations

from config import FocusScanConfig, SignalDefinition
from obd.elm327 import Elm327Client, ObdProtocolError


class SignalDecoder:
    """Decode raw CAN/ISO-TP payloads according to config/pids_focus_4f27e.toml."""

    def __init__(self, config: FocusScanConfig) -> None:
        self.config = config

    def get_signal(self, signal_key: str) -> SignalDefinition:
        if signal_key not in self.config.signals:
            raise KeyError(f"Señal desconocida en configuración TOML: '{signal_key}'")
        return self.config.signals[signal_key]

    def decode_payload(self, signal_key: str, payload: bytes) -> float:
        """Validate response prefix, decode engineering value, and apply TFT calibration."""
        sig = self.get_signal(signal_key)
        expected_prefix = bytes.fromhex(sig.response_prefix)
        if not payload.startswith(expected_prefix):
            raise ObdProtocolError(
                f"Prefijo inesperado para '{signal_key}': "
                f"esperaba {sig.response_prefix}, recibí {payload.hex().upper()}"
            )

        data = payload[len(expected_prefix) :]
        value = sig.decode_bytes(data)

        # Apply configurable TFT °F/°C conversion and fine calibration
        if signal_key in (
            self.config.tft_calibration.primary_signal,
            self.config.tft_calibration.fallback_signal,
        ):
            raw_unit = sig.raw_unit or sig.unit or "C"
            return self.config.tft_calibration.to_celsius(value, raw_unit=raw_unit)

        return value

    def decode_gear(self, value: float) -> int:
        """Normalize Ford 2211B3 decoded gear value to integer (0=P/N, 1..6=forward gears)."""
        gear = int(round(value))
        if gear < 0 or gear > 8:
            raise ValueError(f"Marcha comandada fuera de rango plausible: {value:.2f}")
        return gear

    def decode_solenoids(self, bitmask: int, signal_key: str = "solenoids") -> dict[str, bool]:
        """Expand solenoid bitmask into named SSA-SSE/TCC flags from TOML bit_labels."""
        sig = self.config.signals.get(signal_key)
        labels = sig.bit_labels if sig and sig.bit_labels else ["SSA", "SSB", "SSC", "SSD", "SSE"]
        return {label: bool(bitmask & (1 << idx)) for idx, label in enumerate(labels)}

    def compute_rpm_vss_ratio(
        self,
        rpm: float | None,
        vss_kmh: float | None,
    ) -> float | None:
        """Compute derived RPM/VSS ratio when vehicle speed exceeds minimum threshold."""
        if rpm is None or vss_kmh is None:
            return None
        if vss_kmh < self.config.vehicle.min_vss_for_ratio_kmh:
            return None
        return rpm / vss_kmh

    async def read_signal(
        self,
        client: Elm327Client,
        signal_key: str,
        tx_header: str,
        timeout: float = 1.0,
    ) -> float:
        """Query an OBD2 PID or Ford DID and decode it to engineering units."""
        sig = self.get_signal(signal_key)
        prefix_bytes = len(bytes.fromhex(sig.response_prefix))
        expected_frames = 1 if (prefix_bytes + sig.data_bytes) <= 7 else None
        payload = await client.request_bytes(
            sig.command,
            tx_header=tx_header,
            timeout=timeout,
            expected_frames=expected_frames,
        )
        return self.decode_payload(signal_key, payload)
