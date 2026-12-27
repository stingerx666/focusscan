# Development, Simulator & Testing Guide — FocusScan

Technical guide for developing, debugging, customizing PIDs/DIDs, enforcing PEP 8, and validating changes in **FocusScan**.

---

## 1. Development Environment (`uv`)

The entire project uses Python 3.11+ and 100% offline open-source dependencies managed with `uv`:

```bash
# Install or sync all dependencies (including pytest, pytest-qt, pytest-asyncio, ruff)
uv sync --all-extras
```

### Mandatory Validation Commands
```bash
# Full test suite (unit + integration + headless pytest-qt GUI tests)
QT_QPA_PLATFORM=offscreen uv run pytest -v

# PEP 8 linting & format verification (line length 100)
uv run ruff check src tests
uv run ruff format --check src tests
```

---

## 2. Using the `MockElm327Transport` Simulator

`src/transport/mock_elm327.py` emulates an ELM327 v1.5 / STN adapter and the physical dynamics of a Ford **4F27E** transmission without physical hardware.

### Configurable Options (`MockScenarioConfig`)
- `scenario`:
  - `"slip_3_loss_4"`: 1st → 2nd → normal 3rd → 3rd-gear slip (`t=20–28s`, pending `P0733`) → 4th-gear loss (`t>=28s`, `P0733`/`P0734`/`P0750` across `03`/`07`/`0A`/`1902FF`). In interactive mode (`manual_clock=False`), loops every 48 s with realistic deceleration.
  - `"normal"`: healthy 1st → 2nd → 3rd → 4th drive with zero anomalies or DTCs (used to validate zero false positives).
- `trans_ecu`: `"7E1"` (dedicated TCM) or `"7E0"` (transmission control integrated in PCM).
- `tft_mode`: `"primary"` (`221674` active) or `"fallback_only"` (`221674` returns `7F 22 31`, falling back to `221E1C`).
- `dtc_protocol`: `"uds"` (`19 02 FF`), `"uds_8f_only"` (`19 02 FF` returns NRC `12`, falling back to `19 02 8F`), or `"kwp_1800_only"` (rejects UDS `19` with NRC `11`, falling back to Ford KWP `18 00 FF 00`).
- `pcm_functional_only`: `True` reproduces the real Ford Focus Mk2.5 (2010) behavior where physical `7E0` rejects Mode `01`/`03`/`07` with `7F xx 11` and responds only via functional `7DF`. The simulator also supports single-frame count hints (`010C1`, `2211B31`).
- `manual_clock`: `True` in deterministic automated tests (`set_time()` / `advance_time()`).

---

## 3. Customizing PIDs/DIDs (`config/pids_focus_4f27e.toml`)

`config/pids_focus_4f27e.toml` defines all OBD2/Ford commands, polling profiles, and vehicle geometry. To customize it without modifying the repository, copy it to:

```bash
mkdir -p ~/.config/focusscan
cp config/pids_focus_4f27e.toml ~/.config/focusscan/pids_focus_4f27e.toml
```

FocusScan automatically prioritizes `~/.config/focusscan/pids_focus_4f27e.toml` over the repository default.

### Common Per-Vehicle Adjustments
- **Final drive & tire circumference (`[vehicle]`):** Update `tire_circumference_m` and `final_drive_ratio` to fine-tune the nominal `RPM/VSS` bands for 3rd/4th-gear detection.
- **`2211B3` gear encoding (`[signals.gear_cmd]`):** Change `scale = 0.5` to `scale = 1.0` if your PCM/TCM strategy reports `1..4` directly instead of `2, 4, 6, 8`.
- **TFT calibration (`[calibration.tft]`):** Adjust `output_unit` (`"C"` or `"F"`), `scale`, and `offset_c`.

---

## 4. Strict Conventions & Constraints

See [AGENTS.md](../AGENTS.md) for the complete specification. In summary:
1. **Never use CSV** (SQLite WAL for live storage and Apache Parquet for export only).
2. **Never block the Qt main thread** with Bluetooth, OBD2, SQLite, or PyArrow I/O.
3. **Never require `sudo` or hardcode Windows `COM*` ports.**
4. **Connect Qt buttons safely:** Use signal-to-signal (`btn.clicked.connect(self.my_signal)`) or slots that accept/ignore `clicked(bool)`, never `btn.clicked.connect(self.my_zero_arg_signal.emit)`.
5. **Follow PEP 8 strictly:** Every change must pass `QT_QPA_PLATFORM=offscreen uv run pytest`, `uv run ruff check src tests`, and `uv run ruff format --check src tests`.
