# FocusScan Documentation

Central index of the technical and user documentation for **FocusScan** (real-time diagnostics and telemetry for the **4F27E** automatic transmission on **Ford Focus Europe Mk2.5 2010** running Ubuntu Linux and SteamOS / Steam Deck).

| Document | Contents |
| :--- | :--- |
| [USER_GUIDE.md](USER_GUIDE.md) | User-space installation with `uv` (Ubuntu & Steam Deck), rootless Bluetooth BLE/RFCOMM pairing, road-test workflow, 4F27E DTC scanning, and post-drive analysis. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Modular design (`transport`, `obd`, `storage`, `analysis`, `ui`), non-blocking concurrency model, SQLite WAL schema, and Apache Parquet export. |
| [FORD_4F27E_PROTOCOL.md](FORD_4F27E_PROTOCOL.md) | HS-CAN (`ATSP6`) details, PCM/TCM autodetection (`7E0`/`7DF`/`7E1`), verified `5M5P-14C337-EA` PID/DID catalog, TFT fallback `221674 → 221E1C`, multi-protocol DTC scanning, and 3rd/4th-gear diagnostics. |
| [DEVELOPMENT_AND_TESTING.md](DEVELOPMENT_AND_TESTING.md) | Development workflow with `uv`, running `pytest`/`pytest-qt`, PEP 8 validation with `ruff`, the Mock 4F27E simulator, and customizing `pids_focus_4f27e.toml`. |
| [ROADMAP.md](ROADMAP.md) | Verifiable milestone tracker (Milestones 1–5 completed, including real-vehicle `5M5P-14C337-EA` validation). |

> Note: `README.md` and `AGENTS.md` remain at the repository root following standard GitHub and agent-context conventions.
