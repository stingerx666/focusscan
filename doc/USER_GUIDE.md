# User Guide & Road Testing — FocusScan

Practical guide to installing FocusScan, pairing your Bluetooth OBD2 adapter, and running **4F27E** transmission diagnostics on **Ubuntu Desktop** or **SteamOS / Steam Deck (`1280x800`)** without requiring `sudo`.

---

## 1. User-Space Installation (Ubuntu & Steam Deck)

### Prerequisites
- Linux with BlueZ active (included by default on Ubuntu and SteamOS).
- [`uv`](https://docs.astral.sh/uv/) installed in user space (does not touch SteamOS's immutable rootfs):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### Clone & Install Dependencies
```bash
git clone https://github.com/stingerx666/focusscan.git
cd focusscan
uv sync --all-extras
```

---

## 2. Launching the Application

```bash
# Normal mode with a physical Bluetooth adapter (remembers last transport, MAC, and profile)
uv run focusscan

# Auto-connect via Classic Bluetooth RFCOMM (MAC) or BLE
uv run focusscan --rfcomm 13:E0:2F:8D:47:B8
uv run focusscan --ble D2:E0:2F:8D:47:B8

# Touch-optimized layout for Steam Deck (1280x800)
uv run focusscan --steamdeck

# Demo mode with the built-in Mock 4F27E simulator (no physical adapter)
uv run focusscan --mock --scenario slip_3_loss_4 --steamdeck

# Use a custom PID/DID TOML configuration file
uv run focusscan --config ~/.config/focusscan/pids_focus_4f27e.toml
```

---

## 3. Bluetooth Connection on Linux (No `sudo`)

FocusScan supports three physical transport modes plus the built-in simulator:

### Option A — Bluetooth BLE (`vLinker FD+`, `vLinker MC+`, `IOS-Vlink`, `ELM327 BLE`)
1. Enable Bluetooth in Ubuntu or SteamOS (serial pairing is not required).
2. In FocusScan select **Bluetooth BLE (BlueZ)** and click **Escanear BLE** (or launch with `--ble <ADDR>`).
3. Pick your adapter from the list and click **Conectar**.

### Option B — Direct Classic Bluetooth SPP/RFCOMM by MAC (`Android-Vlink`, no `rfcomm bind`)
1. Pair the ELM327 / Vgate adapter once from Ubuntu/SteamOS Bluetooth settings (or via `bluetoothctl pair <MAC>` and `bluetoothctl trust <MAC>`).
2. Select **RFCOMM Clásico (MAC)**, enter the MAC address (e.g., `13:E0:2F:8D:47:B8`), and click **Conectar** (or run `uv run focusscan --rfcomm <MAC>`).
   - FocusScan opens a user-space `AF_BLUETOOTH` (`BTPROTO_RFCOMM`, channel 1) socket directly and persists your last MAC, transport, and polling profile in `~/.config/focusscan/ui_state.json`.

> **Ubuntu / BlueZ Note ("Disconnected" in system settings):** It is completely normal for a Classic Bluetooth SPP adapter such as `Android-Vlink` to show as *Disconnected* in Ubuntu's Bluetooth settings panel after pairing. BlueZ does not keep SPP serial profiles open in the background; the status switches to **Connected** automatically as soon as you click **Conectar** inside FocusScan. Dual-mode Vgate adapters also advertise a BLE interface (`IOS-Vlink`) that can be used with Option A.

### Option C — Linux Serial Device (`/dev/rfcomm0`)
If you already bound `/dev/rfcomm0` at the system level, select **Serial /dev/rfcomm\***, click **Refrescar**, and then **Conectar**.

---

## 4. Recommended Road-Test Procedure (3rd / 4th Gear Faults)

> **Important:** When investigating a 4th-gear loss that temporarily recovers after cycling the key, you must capture DTCs **before turning the ignition OFF**.

1. **With the engine idling (parked):**
   - Connect the adapter and click **Leer DTCs 4F27E** in the right panel to check for any stored or pending codes before driving.
2. **When starting the road test:**
   - Select **`Carretera 4F27E Total (TSS/OSS/TCS/Ocultos)`** (`road_5m5p_complete`) to record turbine speed (`TSS`), output shaft speed (`OSS`), torque converter slip (`TCS`), `TFTV` sensor voltage, real `PRNDL` selector state, TCM `VPWR`, and `EPC` line pressure; or choose **`Diagnóstico 3.ª/4.ª (Máx. Hz)`** (`diag_3_4_max_hz`) if you want maximum Hz on the core signals only.
   - Click **Grabar**. FocusScan initializes `ATSP6`, autodetects whether the PCM answers on `7E0` or functional `7DF` and whether the transmission lives on **TCM (`7E1`)** or **PCM (`7E0`)**, picks `221674` or fallback `221E1C` for TFT, captures hidden TCM metadata, and reads initial DTCs.
3. **While driving (100% hands-free — keep eyes on the road and hands on the wheel):**
   - **Do not touch the screen while driving.** FocusScan continuously evaluates `RPM/VSS`, internal mechanical `TSS/OSS`, `TCS` converter slip, and periodic `0101` MIL/DTC status in real time (`LiveFaultDetector`).
   - The exact millisecond a 3rd-gear slip, 4th-gear loss, unexpected 4→3 cruise drop, excessive TCC slip, or new DTC occurs, FocusScan **automatically records an `AUTO-FALLA` marker**, captures a full multi-protocol DTC snapshot (`03`/`07`/`0A`/`19 02`/`18 00` on `7E1` & `7E0`), and flushes immediately to SQLite WAL.
   - A small optional **`Marca (Copiloto)`** button is available exclusively for a passenger or bench testing.
4. **Before shutting off the engine:**
   - Click **Detener**. FocusScan automatically takes a final closing DTC snapshot and checkpoints the WAL.
   - To back up the session in analytical format, click **Parquet** (generates `*_samples.parquet`, `*_events.parquet`, and `*_dtcs.parquet` in `~/.local/share/focusscan/exports/`).

---

## 5. Post-Drive Analysis

1. Open the **Análisis Post-Recorrido** tab.
2. Select your recording from the top dropdown and click **Analizar SQLite** (or click **Abrir Parquet...** to load an exported bundle).
3. Inspect & play back the synchronized plots (`RPM/VSS/Gear`, `RPM/VSS + TPS%`, `TFT/ECT`, and `TCM TSS/OSS/TCS`):
   - Use **`▶ Reproducir` / `⏸ Pausar`**, **`⏮ -1` / `+1 ⏭`**, speed (`0.5×`–`8×`), the timeline slider, or drag the white vertical cursor on any plot to watch live PRNDL, `TSS`, `OSS`, `TCS`, `TFTV`, `EPC`, `VPWR`, and all hidden TCM channels update frame by frame.
4. Click any row in **Hallazgos y DTCs (clic ±15 s)** to center all 3 plots on the exact event window and inspect the diagnostic summary.
5. Click **Exportar Reporte** to generate:
   - `session_<id>_report.md` (human-readable Markdown summary)
   - `session_<id>_report.json` (structured diagnostic data)
   - `session_<id>_fault_windows.parquet` (±15 s sample slice around each fault)

---

## 6. Quick TFT Calibration & Troubleshooting

- **TFT unit & offset:** In the *Telemetría en Vivo* tab you can switch between `°C` and `°F` or apply a live offset. For permanent overrides, copy `config/pids_focus_4f27e.toml` to `~/.config/focusscan/pids_focus_4f27e.toml` and edit `[calibration.tft]` or `[vehicle]`.
- **Crash diagnostics:** If the application terminates unexpectedly, check the stack trace saved automatically to `~/.local/share/focusscan/crash.log`.
- **Steam Deck / Wayland / headless:** When running without a graphical session (CI or SSH), set `QT_QPA_PLATFORM=offscreen`.
