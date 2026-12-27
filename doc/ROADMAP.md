# ROADMAP.md — FocusScan (Ford Focus Mk2.5 2010 · 4F27E Transmission)

Verifiable milestone tracker for **FocusScan**. Each milestone is marked complete only after unit and integration tests are implemented and `uv run pytest` passes in full.

---

## Phase 0: Planning & Core Documentation
- [x] Define modular architecture (`src/transport`, `src/obd`, `src/storage`, `src/analysis`, `src/ui`, `tests`)
- [x] Create `AGENTS.md` with project conventions, negative constraints, and `uv` commands
- [x] Create `ROADMAP.md` with verifiable milestones and acceptance criteria

---

## Milestone 1: Core + Mock 4F27E Simulator + SQLite WAL / Parquet Storage

**Goal:** Establish the `uv`-managed runnable core, external PID/DID configuration, decoupled transport layer (including a complete ELM327/4F27E simulator), and non-blocking SQLite WAL recorder with Apache Parquet export.

### Deliverables
- [x] Initialize `pyproject.toml` for Python 3.11+ managed with `uv` (offline open-source stack: `PySide6`, `pyqtgraph`, `numpy`, `bleak`, `pyserial`, `pyarrow`; dev: `pytest`, `pytest-asyncio`, `pytest-qt`, `ruff`).
- [x] Create `config/pids_focus_4f27e.toml` defining standard PIDs (`010C`, `010D`, `0111`, `0104`, `0105`), Ford DIDs (`2211B3`, `221674`, fallback `221E1C` with calibratable °C/°F scaling), and configurable extended DIDs (`TSS`, `OSS`, `EPC`, `SSA`–`SSE`).
- [x] Implement `src/models.py` and `src/config.py` (dual-timestamp models `ts_mono_ms` + `ts_utc_ms`, polling profiles, and rootless XDG paths).
- [x] Implement `src/transport/`:
  - [x] `base.py`: abstract `BaseTransport` interface, connection states, latency metrics, and timeout handling.
  - [x] `mock_elm327.py`: ELM327 v1.5 / STN + 4F27E physics simulator supporting `AT*` commands, `ATSH 7E0`/`7E1`, ISO-TP multi-frame CAN responses, and a reproducible **3rd-gear slip + 4th-gear loss + pending/UDS DTC** scenario (`P0733`/`P0734`/`P0750`).
  - [x] `ble.py`: GATT discovery and BLE transport using `bleak` (BlueZ).
  - [x] `rfcomm.py`: Classic Bluetooth SPP transport via `socket.AF_BLUETOOTH` (`BTPROTO_RFCOMM`) and `/dev/rfcomm*` serial fallback via `pyserial`.
- [x] Implement `src/storage/`:
  - [x] `schema.py`: normalized SQLite schema (`sessions`, `samples`, `events`, `dtc_snapshots`) with `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL`.
  - [x] `writer.py`: dedicated background worker with size/time batching and immediate `flush()` on fault events/DTCs (zero consumer blocking).
  - [x] `reader.py`: efficient concurrent WAL queries by session, time range, events, and DTCs.
  - [x] `parquet_export.py`: atomic compaction and export to Apache Parquet (`pyarrow`) with zero CSV usage.

### Acceptance Criteria (Milestone 1)
- [x] Unit tests for `config`, `mock_elm327`, and `storage` (WAL active, batching, integrity recovery, Parquet export, and schema/type validation).
- [x] Integration test: simulated 3rd/4th-gear fault recorded to SQLite WAL on a background thread and exported consistently to Parquet.
- [x] `uv run pytest` and `uv run ruff check src tests` passing.

---

## Milestone 2: Ford HS-CAN OBD2 / UDS Engine & Priority Polling Scheduler

**Goal:** Build the full protocol stack over the decoupled transport to maximize real Hz on 11-bit 500 kbps HS-CAN, autodetect PCM/TCM, and capture DTC snapshots atomically without disrupting live sessions.

### Deliverables
- [x] Implement `src/obd/elm327.py`:
  - [x] Robust HS-CAN initialization (`ATZ`/`ATWS`, `ATE0`, `ATL0`, `ATS1`, `ATH0`, `ATSP6`, adaptive timing, and ELM327 v1.5/v2.3 & STN/vLinker compatibility).
  - [x] Single-frame CAN parser and **ISO-TP multi-frame** reassembler (`10 xx`, `21..2F`) + cleanup of `SEARCHING...`, `NO DATA`, `STOPPED`, `BUS INIT`.
- [x] Implement `src/obd/ecus.py`:
  - [x] Transmission ECU autodetection probing TCM (`7E1`/`7E9`) and PCM (`7E0`/`7E8`) for `2211B3` and TFT (`221674` with automatic fallback to `221E1C`).
  - [x] Optimized `ATSH` header caching to eliminate redundant header switches.
- [x] Implement `src/obd/pids.py`:
  - [x] TOML-driven decoding engine (linear scaling, signedness, bitmasks, calibratable °C/°F TFT, and derived `RPM / VSS`).
- [x] Implement `src/obd/dtc.py`:
  - [x] Multi-protocol DTC scanning: Mode `03` (stored), Mode `07` (pending), Mode `0A` (permanent), UDS `19 02 FF/8F` (with status byte and FTB), and Ford KWP `18 00 FF 00` on PCM (`7E0`) and TCM (`7E1`).
  - [x] Offline Ford / 4F27E DTC dictionary (`P0700`–`P0799`, `P0800`–`P0899`, `U0100`/`U0101`, etc.).
- [x] Implement `src/obd/scheduler.py`:
  - [x] Priority polling scheduler:
    - **High priority:** RPM (`010C`), VSS (`010D`), TPS (`0111`), Load (`0104`), Gear (`2211B3`), derived `RPM/VSS`, and enabled extended DIDs.
    - **Low priority (every 2–5 s):** TFT (`221674`/`221E1C`) and ECT (`0105`).
  - [x] Atomic priority interrupt for **fault marker + DTC snapshot** (pauses polling, scans `03`/`07`/`0A`/`19 02`/`18 00` on `7E0` & `7E1`, flushes immediately to SQLite, and resumes).
  - [x] Automatic start/end session DTC capture plus real Hz and per-cycle latency tracking.

### Acceptance Criteria (Milestone 2)
- [x] Unit tests for ISO-TP multi-frame parsing, Ford PID/DID decoding, TFT fallback `221674 -> 221E1C`, DTC decoders, and TCM vs PCM autodetection.
- [x] Integration tests with `MockElm327Transport`: full session flow (start DTCs → high/low polling → 3rd/4th fault injection → priority DTC snapshot → stop DTCs → SQLite WAL + Parquet).
- [x] `uv run pytest` and `uv run ruff check src tests` passing.

---

## Milestone 3: PySide6 + pyqtgraph GUI (Ubuntu & Steam Deck `1280x800`)

**Goal:** Deliver a high-contrast, touch-friendly, 100% non-blocking desktop interface suited for in-cabin use (Steam Deck or Ubuntu laptop) during real road tests.

### Deliverables
- [x] Implement `src/ui/theme.py`: high-contrast dark Qt stylesheet, readable typography in motion, and ≥ 56 px touch targets tailored for `1280x800` and desktop displays.
- [x] Implement `src/ui/workers.py`: concurrency bridge (`QThread` asyncio loop + `StorageWriter`) with 20–30 FPS UI throttling while persisting every sample at full adapter Hz.
- [x] Implement `src/ui/controls.py` and `src/ui/gamepad.py`:
  - [x] Transport selector (BLE scan, RFCOMM MAC / `/dev/rfcomm*`, Mock simulator scenarios).
  - [x] Large buttons for Connect/Disconnect, Start/Stop Recording, Polling Profile selector, and Parquet Export.
  - [x] Prominent **"MARCAR FALLA + SNAPSHOT DTC"** button triggered by touch/click, `Space` key, or rootless Linux gamepad (`/dev/input/js*`).
- [x] Implement `src/ui/telemetry_view.py`:
  - [x] Large KPI cards: Commanded Gear, RPM, VSS, `RPM/VSS`, TFT, TPS, Load, real Hz, and active ECU (`PCM`/`TCM`).
  - [x] Real-time `pyqtgraph` plots backed by `numpy` ring buffers (dual-axis RPM/VSS/Gear, `RPM/VSS` with nominal 4F27E bands + TPS, thermal TFT/ECT trend) and live vertical fault markers.
  - [x] Session DTC table and live TFT °C/°F unit & offset calibration.
- [x] Implement `src/main.py`: unified CLI/GUI launcher with `--mock`, `--scenario`, `--steamdeck`, and `uv run focusscan` packaging.

### Acceptance Criteria (Milestone 3)
- [x] Automated `pytest-qt` tests (`QT_QPA_PLATFORM=offscreen`): `1280x800` layout, Mock connection, recording lifecycle, fault snapshot via button and `Space` key, non-blocking Qt thread, and SQLite/Parquet persistence.
- [x] `QT_QPA_PLATFORM=offscreen uv run pytest` and `uv run ruff check src tests` passing.

---

## Milestone 4: Post-Drive Analysis View (3rd-Gear Slip / 4th-Gear Loss Detection)

**Goal:** Enable interactive review of recorded sessions (SQLite or Parquet) inside the app to quantify 3rd-gear slip, 4th-gear loss, thermal correlation, and DTC timing.

### Deliverables
- [x] Implement `src/analysis/ratios.py`:
  - [x] Nominal **4F27E** `RPM/VSS` gear-ratio model (1st `2.816`, 2nd `1.498`, 3rd `1.000`, 4th `0.726` with configurable final drive and tire size).
  - [x] Anomaly detector:
    - **3rd-gear slip:** `gear_cmd == 3`, vehicle moving under throttle, sustained positive `RPM/VSS` deviation above the nominal band.
    - **4th-gear loss / rejection:** `gear_cmd == 4` with `RPM/VSS` stuck in 3rd-gear band (or higher), or unexpected 4→3 downshift at steady cruise.
    - **Diagnostic correlation:** links each episode to peak TFT, throttle/load, manual fault markers, and nearby DTC snapshots.
- [x] Implement `src/analysis/report.py`: structured JSON/Markdown report generator and Parquet fault-window exporter (no CSV).
- [x] Implement `src/ui/analysis_view.py`:
  - [x] Session selector (SQLite or Parquet) showing metadata (date, duration, average Hz, max TFT, event count, DTC count).
  - [x] Synchronized navigable `pyqtgraph` plots (linked X-axis zoom/pan) with nominal gear bands, manual markers, DTC markers, and detected anomalies.
  - [x] Clickable findings/DTC list centering all plots on ±15 s for fine-grained inspection.

### Acceptance Criteria (Milestone 4)
- [x] Unit tests for 3rd-gear slip and 4th-gear loss detection (positive fault scenarios and zero false positives on normal driving and shifts).
- [x] Integration + `pytest-qt` tests loading SQLite and Parquet sessions, detecting 3rd/4th anomalies, correlating TFT/DTCs, and rendering `AnalysisView` at `1280x800`.
- [x] `QT_QPA_PLATFORM=offscreen uv run pytest` and `uv run ruff check src tests` passing.

---

## Milestone 5: Real-Vehicle Validation & Optimization (Ford Focus Mk2.5 2010 · TCM `5M5P-14C337-EA`)

**Goal:** Validate live capture on real Bluetooth OBD2 hardware (Vgate `ELM327 v2.3` RFCOMM/BLE) connected to a running 2010 Ford Focus Mk2.5 with a **4F27E** transmission, resolve real-world HS-CAN quirks, and record all internal TCM channels for road testing.

### Deliverables
- [x] Automatic PCM addressing fallback `7E0 → 7DF` for Mode `01` and Mode `03`/`07`/`0A` (with `ATCRA 7E8`) plus clean `ATCRA` + `ATAR` CAN filter reset.
- [x] ELM327/Vgate Hz optimization via single-frame count hints (`010C1`, `2211B31`) with automatic clone fallback and per-signal backoff for unsupported PIDs.
- [x] Live-verified **`road_5m5p_complete`** profile (`5M5P-14C337-EA`): `TSS (2211B4)`, `OSS (2211B5)`, `TCS (2211B8)`, `conv_ratio (2211BA)`, `TFTV (2211BD)`, exact `PRNDL` selector (`2211B6`/`2211B7`), commanded `EPC` line pressure (`2211C0`), `VPWR (0142)`, `BARO (0133)`, derived internal ratio `tss_oss_ratio`, and session-start hidden TCM metadata snapshot (`0904`, `1A80`, OBD2 counters).
- [x] False-negative guards in `ratios.py` (incomplete sessions without RPM/VSS or stationary tests) and persisted Bluetooth preferences (`~/.config/focusscan/ui_state.json` + `--rfcomm` / `--ble` CLI flags).

### Acceptance Criteria (Milestone 5)
- [x] Live vehicle recording verified with 100% PCM + TCM coverage, 0 signal errors, 6/6 active DTC services (`7E0` & `7E1`), and full capture of hidden TCM registers.
- [x] Regression unit tests (`54 passed`), strict PEP 8 `ruff check`, and `ruff format --check` passing.
