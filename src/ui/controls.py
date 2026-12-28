"""Touch-friendly connection controls, profile selector, and giant fault-snapshot trigger."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from config import FocusScanConfig, load_ui_state, save_ui_state
from models import TransportType
from transport.base import DiscoveredDevice
from transport.rfcomm import list_rfcomm_serial_devices
from ui.theme import COLORS
from ui.workers import TransportRequest


class ControlsBar(QFrame):
    """Top control strip and prominent MARCAR FALLA + SNAPSHOT DTC action button."""

    connect_requested = Signal(object)  # TransportRequest
    disconnect_requested = Signal()
    start_recording_requested = Signal(str)  # profile_key
    stop_recording_requested = Signal()
    fault_snapshot_requested = Signal()
    export_parquet_requested = Signal()
    profile_changed = Signal(str)
    ble_scan_requested = Signal()
    mock_inject_fault_requested = Signal(str)

    def __init__(
        self,
        config: FocusScanConfig,
        default_mock: bool = False,
        default_scenario: str = "slip_3_loss_4",
        mock_latency_ms: float = 12.0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.config = config
        self._mock_latency_ms = mock_latency_ms
        self._connected = False
        self._recording = False

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        # Row 1: Transport selection + address/scenario + profile + action buttons
        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        self.transport_combo = QComboBox()
        self.transport_combo.addItem("Simulador Mock 4F27E", TransportType.MOCK)
        self.transport_combo.addItem("Bluetooth BLE (BlueZ)", TransportType.BLE)
        self.transport_combo.addItem("RFCOMM Clásico (MAC)", TransportType.RFCOMM_SOCKET)
        self.transport_combo.addItem("Serial /dev/rfcomm*", TransportType.RFCOMM_SERIAL)
        self.transport_combo.setMinimumWidth(195)
        self.transport_combo.currentIndexChanged.connect(self._on_transport_kind_changed)
        top_row.addWidget(self.transport_combo)

        # Dynamic target widgets
        self.scenario_combo = QComboBox()
        self.scenario_combo.addItem("Patinamiento 3.ª + Pérdida 4.ª", "slip_3_loss_4")
        self.scenario_combo.addItem("Conducción normal 1→4", "normal")
        self.scenario_combo.setMinimumWidth(215)
        idx = self.scenario_combo.findData(default_scenario)
        if idx >= 0:
            self.scenario_combo.setCurrentIndex(idx)
        top_row.addWidget(self.scenario_combo)

        self.address_combo = QComboBox()
        self.address_combo.setEditable(True)
        self.address_combo.setMinimumWidth(185)
        self.address_combo.setVisible(False)
        top_row.addWidget(self.address_combo)

        self.mac_input = QLineEdit()
        self.mac_input.setPlaceholderText("MAC BT (ej. 00:1D:A5:68:98:8A)")
        self.mac_input.setMinimumWidth(185)
        self.mac_input.setVisible(False)
        top_row.addWidget(self.mac_input)

        self.scan_button = QPushButton("Escanear")
        self.scan_button.setObjectName("CompactButton")
        self.scan_button.setVisible(False)
        self.scan_button.clicked.connect(self._on_scan_clicked)
        top_row.addWidget(self.scan_button)

        self.profile_combo = QComboBox()
        self.profile_combo.setMinimumWidth(210)
        for key, prof in config.polling_profiles.items():
            self.profile_combo.addItem(prof.label, key)
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        top_row.addWidget(self.profile_combo)

        self.connect_button = QPushButton("Conectar")
        self.connect_button.setObjectName("PrimaryButton")
        self.connect_button.setMinimumWidth(130)
        self.connect_button.clicked.connect(self._on_connect_clicked)
        top_row.addWidget(self.connect_button)

        self.record_button = QPushButton("Grabar")
        self.record_button.setMinimumWidth(135)
        self.record_button.setEnabled(False)
        self.record_button.clicked.connect(self._on_record_clicked)
        top_row.addWidget(self.record_button)

        self.export_button = QPushButton("Parquet")
        self.export_button.setMinimumWidth(115)
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self.export_parquet_requested)
        top_row.addWidget(self.export_button)

        root.addLayout(top_row)

        # Row 2: Hands-free automatic fault-detection status banner + unobtrusive co-pilot marker
        action_row = QHBoxLayout()
        action_row.setSpacing(10)

        self.auto_status_badge = QLabel(
            "MODO MANOS LIBRES · Detección automática 4F27E lista (no tocar conduciendo)"
        )
        self.auto_status_badge.setObjectName("AutoStatusBadge")
        self.auto_status_badge.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        action_row.addWidget(self.auto_status_badge, stretch=5)

        # Small optional co-pilot / bench manual marker (not intended for solo driver)
        self.fault_button = QPushButton("Marca (Copiloto)")
        self.fault_button.setObjectName("CompactButton")
        self.fault_button.setToolTip(
            "Uso exclusivo de copiloto o banco de pruebas: "
            "marca manual + snapshot DTC (en conducción real la detección es 100% automática)"
        )
        self.fault_button.setEnabled(False)
        self.fault_button.clicked.connect(self.fault_snapshot_requested)
        action_row.addWidget(self.fault_button)

        # Interactive Mock shortcut to jump straight to 4th-gear loss while testing UI
        self.mock_fault_button = QPushButton("Simular 3.ª/4.ª")
        self.mock_fault_button.setObjectName("CompactButton")
        self.mock_fault_button.setToolTip(
            "Salta el simulador 4F27E al episodio de patinamiento en 3.ª / pérdida de 4.ª"
        )
        self.mock_fault_button.setVisible(False)
        self.mock_fault_button.clicked.connect(
            lambda: self.mock_inject_fault_requested.emit("loss_4")
        )
        action_row.addWidget(self.mock_fault_button)

        # Compact high-contrast status badges
        badges_col = QVBoxLayout()
        badges_col.setSpacing(4)
        self.conn_badge = QLabel("DESCONECTADO")
        self.conn_badge.setObjectName("StatusBadge")
        self.ecu_badge = QLabel("ECU: --  |  0.0 Hz")
        self.ecu_badge.setObjectName("StatusBadge")
        badges_col.addWidget(self.conn_badge)
        badges_col.addWidget(self.ecu_badge)
        action_row.addLayout(badges_col, stretch=2)

        root.addLayout(action_row)

        if default_mock:
            self.transport_combo.setCurrentIndex(0)
        else:
            self._restore_ui_state()
        self._on_transport_kind_changed()

    def _restore_ui_state(self) -> None:
        state = load_ui_state()
        saved_mac = str(state.get("rfcomm_mac", "")).strip()
        if saved_mac:
            self.mac_input.setText(saved_mac)
        saved_ble = str(state.get("ble_address", "")).strip()
        if saved_ble:
            self.address_combo.setEditText(saved_ble)
        saved_transport = str(state.get("transport_type", "")).strip()
        if saved_transport:
            for idx in range(self.transport_combo.count()):
                if str(self.transport_combo.itemData(idx)) == saved_transport:
                    self.transport_combo.setCurrentIndex(idx)
                    break
        saved_profile = str(state.get("profile_key", "")).strip()
        if saved_profile:
            p_idx = self.profile_combo.findData(saved_profile)
            if p_idx >= 0:
                self.profile_combo.setCurrentIndex(p_idx)

    def _persist_ui_state(self, req: TransportRequest) -> None:
        state = load_ui_state()
        state["transport_type"] = str(req.transport_type)
        state["profile_key"] = self.current_profile_key()
        if req.transport_type == TransportType.RFCOMM_SOCKET and req.address.strip():
            state["rfcomm_mac"] = req.address.strip().upper()
        elif req.transport_type == TransportType.BLE and req.address.strip():
            state["ble_address"] = req.address.strip()
        save_ui_state(state)

    def current_transport_type(self) -> TransportType:
        return TransportType(self.transport_combo.currentData())

    def current_profile_key(self) -> str:
        return str(self.profile_combo.currentData())

    def build_transport_request(self) -> TransportRequest:
        kind = self.current_transport_type()
        if kind == TransportType.MOCK:
            return TransportRequest(
                transport_type=TransportType.MOCK,
                mock_scenario=str(self.scenario_combo.currentData()),
                mock_latency_ms=self._mock_latency_ms,
            )
        if kind == TransportType.BLE:
            addr = str(self.address_combo.currentData() or self.address_combo.currentText()).strip()
            return TransportRequest(transport_type=TransportType.BLE, address=addr)
        if kind == TransportType.RFCOMM_SOCKET:
            return TransportRequest(
                transport_type=TransportType.RFCOMM_SOCKET,
                address=self.mac_input.text().strip(),
            )
        dev = str(self.address_combo.currentData() or self.address_combo.currentText()).strip()
        return TransportRequest(transport_type=TransportType.RFCOMM_SERIAL, address=dev)

    def _on_transport_kind_changed(self) -> None:
        kind = self.current_transport_type()
        self.scenario_combo.setVisible(kind == TransportType.MOCK)
        self.mac_input.setVisible(kind == TransportType.RFCOMM_SOCKET)
        self.address_combo.setVisible(kind in (TransportType.BLE, TransportType.RFCOMM_SERIAL))
        self.scan_button.setVisible(kind in (TransportType.BLE, TransportType.RFCOMM_SERIAL))
        if kind == TransportType.RFCOMM_SERIAL:
            self._refresh_rfcomm_devices()
        elif kind == TransportType.BLE:
            self.scan_button.setText("Escanear BLE")
            if self.address_combo.count() == 0 and not self.address_combo.currentText().strip():
                self.address_combo.setEditText("")
        self.mock_fault_button.setVisible(self._connected and kind == TransportType.MOCK)

    def _refresh_rfcomm_devices(self) -> None:
        self.scan_button.setText("Refrescar")
        self.address_combo.clear()
        devices = list_rfcomm_serial_devices()
        for dev in devices:
            self.address_combo.addItem(dev.name, dev.address)
        if not devices:
            self.address_combo.setEditText("/dev/rfcomm0")

    def _on_scan_clicked(self) -> None:
        kind = self.current_transport_type()
        if kind == TransportType.BLE:
            self.scan_button.setEnabled(False)
            self.scan_button.setText("Buscando...")
            self.ble_scan_requested.emit()
        elif kind == TransportType.RFCOMM_SERIAL:
            self._refresh_rfcomm_devices()

    def populate_ble_devices(self, devices: list[DiscoveredDevice]) -> None:
        self.scan_button.setEnabled(True)
        self.scan_button.setText("Escanear BLE")
        self.address_combo.clear()
        for dev in devices:
            rssi_txt = f" ({dev.rssi} dBm)" if dev.rssi is not None else ""
            self.address_combo.addItem(f"{dev.name} [{dev.address}]{rssi_txt}", dev.address)

    def on_ble_scan_failed(self, _error: str = "") -> None:
        """Restore BLE scan button if BlueZ discovery fails."""
        self.scan_button.setEnabled(True)
        if self.current_transport_type() == TransportType.BLE:
            self.scan_button.setText("Escanear BLE")

    def _on_connect_clicked(self) -> None:
        self.connect_button.setEnabled(False)
        if self._connected:
            self.disconnect_requested.emit()
        else:
            req = self.build_transport_request()
            if req.transport_type != TransportType.MOCK:
                self._persist_ui_state(req)
            self.connect_requested.emit(req)

    def _on_record_clicked(self) -> None:
        self.record_button.setEnabled(False)
        if self._recording:
            self.stop_recording_requested.emit()
        else:
            self.start_recording_requested.emit(self.current_profile_key())

    def _on_profile_changed(self) -> None:
        self.profile_changed.emit(self.current_profile_key())

    def set_connected_state(self, connected: bool, status_text: str, device_info: str = "") -> None:
        self._connected = connected
        self.connect_button.setEnabled(True)
        self.connect_button.setText("Desconectar" if connected else "Conectar")
        self.transport_combo.setEnabled(not connected)
        self.scenario_combo.setEnabled(not connected)
        self.record_button.setEnabled(connected)
        self.mock_fault_button.setVisible(
            connected and self.current_transport_type() == TransportType.MOCK
        )

        color = COLORS["green"] if connected else COLORS["text_muted"]
        label = f"{status_text.upper()}: {device_info}" if device_info else status_text.upper()
        self.conn_badge.setText(label)
        self.conn_badge.setStyleSheet(
            f"background-color: {COLORS['surface_alt']}; border: 1px solid {color}; "
            f"border-radius: 8px; padding: 6px 10px; font-weight: 700; color: {color};"
        )
        if not connected:
            self.set_recording_state(False)

    def set_recording_state(self, recording: bool) -> None:
        self._recording = recording
        self.record_button.setEnabled(self._connected)
        self.record_button.setText("Detener" if recording else "Grabar")
        self.record_button.setObjectName("RecordActiveButton" if recording else "")
        # Refresh QSS for dynamic objectName change
        self.record_button.style().unpolish(self.record_button)
        self.record_button.style().polish(self.record_button)
        self.fault_button.setEnabled(recording)
        self.mock_fault_button.setVisible(
            self._connected and self.current_transport_type() == TransportType.MOCK
        )
        self.update_auto_monitor_status(recording=recording, auto_faults=0)

    def update_auto_monitor_status(
        self,
        recording: bool,
        auto_faults: int = 0,
        last_label: str = "",
    ) -> None:
        """Update passive hands-free automatic detection banner (no driver interaction needed)."""
        if not recording:
            color = COLORS["text_muted"]
            border = COLORS["border"]
            text = "MODO MANOS LIBRES · Detección automática 4F27E lista (no tocar conduciendo)"
        elif auto_faults > 0:
            color = COLORS["amber"]
            border = COLORS["amber"]
            suffix = f" · Última: {last_label}" if last_label else ""
            text = f"AUTO-DETECCIÓN 4F27E · {auto_faults} evento(s) + Snapshot DTC guardado{suffix}"
        else:
            color = COLORS["green"]
            border = COLORS["green"]
            text = "MANOS LIBRES ACTIVO · Vigilando 3.ª/4.ª, TSS/OSS, TCC y DTCs automáticamente"
        self.auto_status_badge.setText(text)
        self.auto_status_badge.setStyleSheet(
            f"background-color: {COLORS['surface_alt']}; border: 2px solid {border}; "
            f"border-radius: 8px; padding: 8px 12px; font-size: 13px; "
            f"font-weight: 800; color: {color};"
        )

    def set_export_enabled(self, enabled: bool) -> None:
        self.export_button.setEnabled(enabled)

    def update_ecu_and_hz(self, ecu_label: str, hz: float, tft_did: str | None = None) -> None:
        tft_txt = f"  |  TFT {tft_did}" if tft_did else ""
        self.ecu_badge.setText(f"{ecu_label}{tft_txt}  |  {hz:.1f} Hz")
