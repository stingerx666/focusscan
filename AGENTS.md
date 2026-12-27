# AGENTS.md — FocusScan (4F27E Diagnostics & Telemetry)

This file defines the permanent context, architectural conventions, strict constraints, and execution/validation commands for all development sessions on **FocusScan** (Ford Focus Europe Mk2.5 2010 — **4F27E** automatic transmission on Ubuntu Linux and SteamOS / Steam Deck).

---

## 1. Project Goal

An open-source, 100% offline Linux desktop application designed to:
- Capture OBD2/UDS telemetry (Ford HS-CAN 11-bit 500 kbps) at the highest real sampling rate supported by the Bluetooth adapter (ELM327 v1.5/v2.3 / STN / Vgate vLinker).
- Investigate intermittent **4F27E** transmission faults (harsh shifts, 3rd-gear slip/anomaly, 4th-gear loss that resets after an ignition cycle).
- Mark faults instantaneously (touch button, `Space` key, or gamepad) and capture **DTC snapshots** (Mode `03`, `07`, `0A`, UDS `19 02 FF/8F`, and Ford KWP `18 00 FF 00` on PCM `7E0` and TCM `7E1`) **before turning the ignition off**.
- Persist sessions safely against power loss in **SQLite (WAL mode)** and compact/export to **Apache Parquet**.
- Analyze post-drive recordings to correlate `RPM/VSS`, commanded gear (`2211B3`), `TSS`/`OSS`/`TCS`, TFT, and DTCs.

---

## 2. Tech Stack & Environment

- **Target OS:** Linux (Ubuntu Desktop and SteamOS / Steam Deck `1280x800` with an immutable root filesystem).
- **Python:** 3.11+ managed exclusively with **`uv`** in user space (no `sudo`, no root system packages).
- **GUI:** `PySide6` (Qt 6) + `pyqtgraph` (high-contrast dark mode, large touch-friendly controls).
- **Bluetooth (BlueZ):**
  - BLE via `bleak`.
  - Classic Bluetooth SPP/RFCOMM via `socket.AF_BLUETOOTH` (`BTPROTO_RFCOMM`) and `/dev/rfcomm*` fallback via `pyserial`.
  - Deterministic `MockElm327Transport` simulator for development and automated tests without physical hardware.
- **Storage:** `sqlite3` (standard library, `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL`) + `pyarrow` for Apache Parquet export.
- **PID/DID Configuration:** `config/pids_focus_4f27e.toml` loaded via `tomllib` (stdlib).
- **Quality & Testing:** `pytest`, `pytest-asyncio`, `pytest-qt`, `ruff` (PEP 8 compliant).

---

## 3. Directory Structure

```text
.
├── AGENTS.md
├── README.md
├── pyproject.toml
├── uv.lock
├── config/
│   └── pids_focus_4f27e.toml          # Configurable OBD2 PIDs & Ford 4F27E DIDs
├── doc/                               # Technical docs, user guide, and doc/ROADMAP.md
├── src/
│   ├── main.py                        # CLI / GUI entry point
│   ├── config.py                      # TOML loader, XDG paths, UI state, and profiles
│   ├── models.py                      # Shared dataclasses (Sample, Event, DtcRecord, SessionMeta)
│   ├── transport/                     # Decoupled Bluetooth layer (BLE, RFCOMM, Mock 4F27E)
│   ├── obd/                           # ELM327/STN, HS-CAN, ISO-TP, PCM/TCM autodetect, scheduler, DTCs
│   ├── storage/                       # SQLite WAL with background batch writer + Parquet exporter
│   ├── analysis/                      # Post-drive analysis engine (3rd-gear slip / 4th-gear loss)
│   └── ui/                            # PySide6 + pyqtgraph GUI (Ubuntu + Steam Deck 1280x800)
└── tests/
    ├── unit/                          # Per-module unit tests
    └── integration/                   # End-to-end tests with MockElm327Transport and SQLite/Parquet
```

---

## 4. Negative Constraints (STRICT — Never Violate)

1. **NO CSV:** Never use CSV for storage, logging, or primary session export. All live persistence uses **SQLite WAL**, and analytical export uses **Apache Parquet**.
2. **DO NOT block the Qt main thread:** No Bluetooth I/O, ELM327 initialization, OBD2 polling, SQLite writes, or Parquet exports may run on the PySide6 UI thread.
3. **DO NOT assume `root`/`sudo` or Windows paths:**
   - Never hardcode Windows `COM*` ports.
   - Never require `sudo`, write outside user space (`$HOME`, XDG), or depend on modifying SteamOS's immutable rootfs.
4. **NO private or proprietary dependencies:** The entire stack must be open source and run 100% offline on Linux.
5. **DO NOT lose data on power cut:** SQLite must always open with `journal_mode=WAL` and `synchronous=NORMAL`, writing in batched transactions on a dedicated worker thread with immediate flush on fault events and DTC snapshots.
6. **DO NOT advance milestones with failing tests:** Every milestone is verified by running `uv run pytest` (including integration tests using the Mock ELM327/4F27E simulator).

---

## 5. Code & Design Conventions

- **Static typing:** Use modern Python 3.11+ type annotations (`list[...]`, `X | None`, `Protocol`, `dataclass(slots=True)`).
- **Dual timestamps:** Every sample, event, and DTC snapshot simultaneously stores:
  - `ts_mono_ms: int` (monotonic clock in milliseconds, immune to NTP/system clock jumps).
  - `ts_utc_ms: int` (UTC epoch in milliseconds for external correlation).
- **Ford HS-CAN Protocol (`ATSP6`):**
  - Base sequence: `ATE0`, `ATL0`, `ATS1`, `ATH0`, `ATSP6`.
  - Automatic PCM Mode 01 addressing detection (`7E0` with functional `7DF` fallback) and TCM (`7E1`/`7E9`) vs PCM (`7E0`/`7E8`) autodetection for transmission DIDs.
  - TFT fallback: `221674` → `221E1C` with configurable °C/°F calibration in `pids_focus_4f27e.toml`.
  - DTC reading at session start, session end, and fault button press: Mode `03`, `07`, `0A`, UDS `19 02 FF/8F`, and Ford KWP `18 00 FF 00` across both modules (`7E0` and `7E1`).
- **User-space paths (XDG):**
  - Data/sessions: `$XDG_DATA_HOME/focusscan` (defaults to `~/.local/share/focusscan`).
  - User configuration: `$XDG_CONFIG_HOME/focusscan` (defaults to `~/.config/focusscan`).
- **Style:** PEP 8 enforced with `ruff` (line length 100 characters, `E`, `W`, `F`, `I`, `N`, `UP`, `B`, `SIM`). Code identifiers in English; clear high-contrast UI labels.

---

## 6. Run & Test Commands

### Installation & Environment (no `sudo`)
```bash
uv sync --all-extras
```

### Running the Application
```bash
# Normal mode (GUI)
uv run focusscan

# Auto-connect via Classic Bluetooth RFCOMM or BLE
uv run focusscan --rfcomm 13:E0:2F:8D:47:B8
uv run focusscan --ble D2:E0:2F:8D:47:B8

# Development mode with Mock 4F27E simulator (no physical Bluetooth adapter)
uv run focusscan --mock --scenario slip_3_loss_4

# Touch-optimized layout for Steam Deck (1280x800)
uv run focusscan --steamdeck
```

### Automated Testing
```bash
# Run full suite (unit + integration with Mock ELM327)
uv run pytest

# Verbose output
uv run pytest -v

# Headless GUI tests on Linux without a physical display (CI / SSH)
QT_QPA_PLATFORM=offscreen uv run pytest

# Run a specific module or integration suite
uv run pytest tests/unit/test_storage.py
uv run pytest tests/integration/
```

### Linting & Formatting (PEP 8)
```bash
uv run ruff check src tests
uv run ruff format --check src tests
```

---

## 7. Milestone Workflow

1. Check `doc/ROADMAP.md` before starting any task to confirm the active milestone and acceptance criteria.
2. Implement changes while preserving strict separation across `transport`, `obd`, `storage`, `analysis`, and `ui`.
3. Write unit and integration tests exercising key flows with `MockElm327Transport`.
4. Confirm `uv run pytest`, `uv run ruff check src tests`, and `uv run ruff format --check src tests` all pass.
5. Check off completed items in `doc/ROADMAP.md` only after verifying all tests pass.
