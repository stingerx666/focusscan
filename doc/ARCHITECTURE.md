# FocusScan Architecture

**FocusScan** is built with strict separation of concerns to guarantee:
- **Maximum real sampling rate (Hz)** on the Ford HS-CAN bus (`ATSP6`, 11-bit 500 kbps).
- **Zero blocking on the Qt (`PySide6`) main thread** despite Bluetooth latency, DTC scans, disk writes, or Parquet exports.
- **Power-loss data integrity** via SQLite in **WAL** mode and analytical export to **Apache Parquet** (**CSV is strictly forbidden**).
- **100% user-space execution** (no `sudo` and no changes to SteamOS's immutable root filesystem).

---

## 1. Component & Concurrency Diagram

```mermaid
flowchart LR
    subgraph UI["Qt Main Thread (src/ui)"]
        MW["MainWindow (1280x800 / Desktop)"]
        TV["TelemetryView (DualAxisRpmVssPlot + KPIs + DTCs)"]
        CTL["ControlsBar + Fault Button / Spacebar"]
        AV["AnalysisView (Zoom ±15s + 4F27E Bands)"]
    end

    subgraph GP["Gamepad Thread (QThread)"]
        JS["GamepadListener (/dev/input/js*)"]
    end

    subgraph ACQ["Acquisition Thread (AcquisitionWorker + asyncio)"]
        SCH["PollingScheduler (High/Low Priority + DTC Interrupt)"]
        OBD["Elm327Client + ECU Autodetect + IsoTp + DtcScanner"]
        TR["BaseTransport (BLE / RFCOMM / Mock 4F27E)"]
    end

    subgraph STO["Dedicated SQLite Thread (StorageWriter)"]
        SQL["SQLite WAL (batching + immediate flush)"]
    end

    subgraph BG["Daemon Worker Threads (QObject + threading.Thread)"]
        PQ["ParquetExportWorker (pyarrow atomic write)"]
        ANL["SessionLoadWorker / ReportExportWorker"]
    end

    CTL -->|"non-blocking commands"| ACQ
    JS -->|"fault_button_pressed"| MW
    SCH --> OBD --> TR
    SCH -->|"throttled batches ~25 FPS"| TV
    SCH -->|"samples / events / dtcs queue"| SQL
    SQL -->|"concurrent WAL read"| PQ
    SQL --> ANL --> AV
    PQ --> ANL
```

---

## 2. Directory Layout

```text
focusscan/
├── AGENTS.md                          # Permanent project context & strict constraints
├── README.md                          # Repository overview & quickstart
├── pyproject.toml                     # uv / pytest / ruff (PEP 8) configuration
├── uv.lock                            # Reproducible user-space lockfile
├── config/
│   └── pids_focus_4f27e.toml          # Editable catalog of OBD2 PIDs & Ford 4F27E DIDs
├── doc/                               # Full technical & user documentation
│   ├── README.md
│   ├── ARCHITECTURE.md
│   ├── FORD_4F27E_PROTOCOL.md
│   ├── USER_GUIDE.md
│   ├── DEVELOPMENT_AND_TESTING.md
│   └── ROADMAP.md
├── src/
│   ├── main.py                        # CLI/GUI entry point + faulthandler crash.log
│   ├── config.py                      # TOML loader, TFT calibration, XDG paths & ui_state
│   ├── models.py                      # Dataclasses with dual timestamps (mono + UTC ms)
│   ├── transport/
│   │   ├── base.py                    # Async BaseTransport contract & link metrics
│   │   ├── ble.py                     # Bluetooth BLE over BlueZ (bleak)
│   │   ├── rfcomm.py                  # Classic Bluetooth SPP (AF_BLUETOOTH & /dev/rfcomm*)
│   │   └── mock_elm327.py             # Deterministic ELM327 + 4F27E physics simulator
│   ├── obd/
│   │   ├── elm327.py                  # HS-CAN init, ATSH cache, 1-frame hint & ISO-TP
│   │   ├── ecus.py                    # PCM (7E0/7DF) & TCM (7E1) autodetect, TFT fallback, hidden meta
│   │   ├── pids.py                    # TOML decoder, solenoids & RPM/VSS ratio
│   │   ├── dtc.py                     # Mode 03/07/0A (7DF fallback), UDS 19 02, Ford KWP 18 00
│   │   └── scheduler.py               # Priority polling, signal backoff & atomic DTC interrupt
│   ├── storage/
│   │   ├── schema.py                  # Normalized SQLite WAL schema
│   │   ├── writer.py                  # Dedicated batch writer with immediate flush
│   │   ├── reader.py                  # Concurrent read-only WAL queries
│   │   └── parquet_export.py          # Atomic Apache Parquet writer & loader (pyarrow)
│   ├── analysis/
│   │   ├── ratios.py                  # 4F27E gear bands & 3rd-gear slip / 4th-gear loss detector
│   │   └── report.py                  # JSON/Markdown reports + Parquet fault windows
│   └── ui/
│       ├── theme.py                   # High-contrast dark theme (touch 1280x800)
│       ├── plot_helpers.py            # DualAxisRpmVssPlot (RPM left + VSS km/h right)
│       ├── gamepad.py                 # Rootless /dev/input/js* listener with debounce
│       ├── workers.py                 # AcquisitionWorker & ParquetExportWorker
│       ├── controls.py                # Transport bar, profile selector & giant fault button
│       ├── telemetry_view.py          # KPIs, 3 synced live plots, DTCs & TFT calibration
│       ├── analysis_view.py           # Post-drive SQLite/Parquet viewer with ±15 s zoom
│       └── main_window.py             # Responsive main window & Spacebar shortcut
└── tests/
    ├── unit/                          # Per-module unit tests
    └── integration/                   # E2E tests with Mock 4F27E, WAL, Parquet & pytest-qt
```

---

## 3. High-Frequency Storage (SQLite WAL + Apache Parquet)

> **Strict constraint:** FocusScan **never uses CSV** in any layer (not for live capture, analytical export, or reports).

### User-Space Paths (XDG)
- **Session database:** `$XDG_DATA_HOME/focusscan/sessions/focusscan.sqlite` (defaults to `~/.local/share/focusscan/sessions/focusscan.sqlite`).
- **Parquet exports & reports:** `$XDG_DATA_HOME/focusscan/exports/`.
- **Optional PID override:** `$XDG_CONFIG_HOME/focusscan/pids_focus_4f27e.toml`.
- **Persisted UI preferences (last adapter/MAC/profile):** `$XDG_CONFIG_HOME/focusscan/ui_state.json`.
- **Native crash diagnostics:** `~/.local/share/focusscan/crash.log`.

### SQLite WAL Schema (`src/storage/schema.py`)
The database always opens with:
```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA temp_store=MEMORY;
PRAGMA busy_timeout=5000;
```

Normalized tables:
1. **`sessions`**: metadata (`session_id`, `started_at_utc_ms`, `started_at_mono_ms`, `ended_at_utc_ms`, `vehicle_profile`, `adapter_info` including voltage/PCM/calibration ID, `transport_type`, `ecu_trans_address`, `polling_profile`, `notes` containing the JSON snapshot of hidden TCM metadata).
2. **`samples`**: compact numeric telemetry with dual timestamps (`ts_mono_ms`, `ts_utc_ms`, `rpm`, `vss_kmh`, `tps_pct`, `load_pct`, `gear_cmd`, `rpm_vss_ratio`, `tft_c`, `ect_c`, `tss_rpm`, `oss_rpm`, `epc_kpa`, `solenoids_mask`, `extra_json` storing extended/hidden channels such as `tcs`, `tss_oss_ratio`, `conv_ratio`, `tft_v`, `tr_mask`, `tcm_tr_aux`, `tcm_aux_11c0`, `tcm_vpwr`, and `baro_kpa`).
3. **`events`**: manual fault markers (`manual_fault`), session start/end markers (including `tcm_meta` and `dtc_protocols_ok` in `notes`), and trigger source (`touch`, `keyboard_space`, `gamepad`, `system`).
4. **`dtc_snapshots`**: captured fault codes optionally linked to `event_id` (`trigger`, `ecu_address`, `service`, `code`, `status_byte`, `raw_hex`, `description`).

### Power-Loss Durability
- `StorageWriter` runs on a dedicated thread (`focusscan-sqlite-writer`), batching samples by size (`batch_size`) or interval (250 ms).
- On any **fault marker** (`enqueue_event`) or **DTC snapshot** (`enqueue_dtcs`), the worker immediately drains the sample buffer and issues `COMMIT`.
- **Apache Parquet** exports write atomically (`.tmp` → `replace`) with `zstd` compression (falling back automatically to `snappy`/`none`) and embed `SessionMeta` inside the Arrow schema metadata (`focusscan_session_meta`).

---

## 4. Qt Concurrency Design (PySide6)

- **`AcquisitionWorker(QThread)`** owns a dedicated `asyncio` event loop for Bluetooth and `PollingScheduler`; it emits UI batches every ~40 ms (~25 FPS) while every sample is persisted to SQLite WAL at the adapter's true Hz.
- **`ParquetExportWorker`**, **`_SessionLoadWorker`**, **`_SessionListWorker`**, and **`_ReportExportWorker`** use `QObject` + `threading.Thread(daemon=True)` to run `pyarrow` and SQLite work off the Qt thread without `QThread` teardown races or C++ threadpool conflicts.
- File dialogs use `QFileDialog.Option.DontUseNativeDialog` to preserve the dark theme and avoid XDG/Wayland portal issues on Ubuntu and SteamOS.
