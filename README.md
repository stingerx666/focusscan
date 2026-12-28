# FocusScan — 4F27E Diagnostics & Telemetry (Ford Focus Mk2.5 2010)

An open-source, 100% offline Linux desktop application (**Ubuntu** and **SteamOS / Steam Deck `1280x800`**) for real-time diagnostics and post-drive analysis of the **4F27E** automatic transmission using Bluetooth OBD2 adapters (ELM327 v1.5/v2.3 / STN / Vgate vLinker).

## Implemented Features (Milestones 1–5 Complete)

- **User-space environment (`uv`):** No `sudo` required and no changes to SteamOS's immutable root filesystem.
- **Decoupled Bluetooth transport (`src/transport`):** BLE (`bleak`), Classic Bluetooth SPP/RFCOMM (`socket.AF_BLUETOOTH` and `/dev/rfcomm*`), and a deterministic `MockElm327Transport` simulator featuring a 3rd-gear slip and 4th-gear loss fault scenario (`P0733`/`P0734`/`P0750`).
- **Ford HS-CAN OBD2 / UDS engine (`src/obd`):** `ATSP6`, ISO-TP multi-frame reassembly, TCM (`7E1`) vs PCM (`7E0` with automatic functional `7DF` fallback) autodetection, single-frame Hz optimization (`010C1`/`2211B31`), automatic TFT fallback (`221674 -> 221E1C`), real-vehicle verified road-test profile (`5M5P-14C337-EA`: `TSS`, `OSS`, `TCS`, `TFTV`, `PRNDL`, `EPC`, `VPWR`, and hidden TCM metadata), and atomic DTC snapshots (Mode `03`, `07`, `0A`, UDS `19 02 FF/8F`, and Ford KWP `18 00 FF 00`).
- **Power-loss resilient storage (`src/storage`):** SQLite in **WAL** mode (`journal_mode=WAL`, `synchronous=NORMAL`) with dedicated-thread batching, immediate flush on fault events/DTCs, and **Apache Parquet** (`pyarrow`) export. **No CSV.**
- **Hands-free road-safe PySide6 + `pyqtgraph` GUI (`src/ui`):** High-contrast dark theme tuned for `1280x800` and desktops, **100% hands-free real-time 4F27E fault detection + automatic DTC snapshots** (`LiveFaultDetector` + periodic `0101` MIL/DTC watch — no screen interaction required while driving), passive status strip, optional compact co-pilot marker, large KPI cards, and non-blocking live plots.
- **Post-drive analysis & interactive playback (`src/analysis` + `AnalysisView`):** Loads sessions from SQLite WAL or Apache Parquet, provides synchronized **Play/Pause, step, speed control, and draggable timeline cursor**, renders 4 synchronized plots (including TCM `TSS`/`OSS`/`TCS`), live PRNDL/EPC/VPWR/TFTV cursor inspector, hidden TCM channel table, automatic 3rd-gear slip and 4th-gear loss detection, and JSON/Markdown/Parquet export.

## Installation & Running (Ubuntu / Steam Deck)

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/) in user space:

```bash
git clone https://github.com/stingerx666/focusscan.git
cd focusscan
uv sync --all-extras
```

### Launch the Application
```bash
# Normal mode (GUI — remembers the last used Bluetooth adapter and polling profile)
uv run focusscan

# Auto-connect via Classic Bluetooth RFCOMM (MAC) or BLE
uv run focusscan --rfcomm 13:E0:2F:8D:47:B8
uv run focusscan --ble D2:E0:2F:8D:47:B8

# 4F27E simulation mode on Steam Deck (1280x800) without physical hardware
uv run focusscan --mock --scenario slip_3_loss_4 --steamdeck
```

### Automated Tests & Code Quality
```bash
QT_QPA_PLATFORM=offscreen uv run pytest -v
uv run ruff check src tests
uv run ruff format --check src tests
```

## Documentation (`doc/`)

Full technical and user documentation lives in [`doc/`](doc/README.md):
- [User Guide & Road Testing (Ubuntu / Steam Deck)](doc/USER_GUIDE.md)
- [Architecture & SQLite WAL / Parquet Storage](doc/ARCHITECTURE.md)
- [Ford HS-CAN Protocol, DTCs & 4F27E Diagnostics](doc/FORD_4F27E_PROTOCOL.md)
- [Development, Mock Simulator & Testing](doc/DEVELOPMENT_AND_TESTING.md)
- [Milestone Roadmap](doc/ROADMAP.md) and [Project Conventions](AGENTS.md)
