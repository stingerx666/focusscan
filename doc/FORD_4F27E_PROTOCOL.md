# Ford HS-CAN Protocol & 4F27E Transmission Diagnostics

Technical reference for the OBD2/UDS/KWP protocol implemented in `src/obd/` and the diagnostic model in `src/analysis/` for the **Ford Focus Europe Mk2.5 (2010)** equipped with the **4F27E (FN4A-EL)** automatic transmission.

---

## 1. HS-CAN Initialization (`src/obd/elm327.py`)

The primary powertrain diagnostic bus on the Focus Mk2.5 runs on **ISO 15765-4 CAN 11-bit at 500 kbps**. At session start, `Elm327Client.initialize()` executes:

1. `ATZ` (or `ATWS` on warm start), queries `ATI` if the reset banner is empty, and probes `STI` to identify STN/vLinker chips that report `ELM327 v2.3`.
2. Mandatory base sequence: `ATE0` (echo off), `ATL0` (linefeeds off), `ATS1` (spaces on), `ATH0` (headers hidden to cut traffic), `ATSP6` (CAN 11-bit 500 kbps).
3. Performance tuning safely tolerated by ELM327 v1.5/v2.3 clones and STN/vLinker chips: `ATAT1` (adaptive timing) and `ATST 19` (~100 ms CAN timeout).
4. **Single-frame expected-response hint (`expected_frames=1`):** For single-frame queries (`≤ 7` total payload bytes, e.g., `010C1`, `010D1`, `2211B31`, `2216741`), `Elm327Client` appends the digit `1` so the adapter returns immediately upon receiving the first CAN frame instead of waiting out `ATST` (live measurement on Vgate `ELM327 v2.3`: reduced from `~130 ms` to `~31–56 ms` per command). If a clone rejects the suffix with `?` or an error on the initial probe, the hint is disabled automatically and retried cleanly without the suffix.
5. **Clean CAN receive filter reset:** When clearing `ATCRA <hhh>`, FocusScan sends `ATCRA` (no arguments) followed by `ATAR` for reliable behavior across ELM327 v1.4b+/v2.3, Vgate, and STN firmwares.
6. Protocol verification (`ATDP`) and battery voltage readout (`ATRV`).

### ISO-TP Multi-Frame Reassembler (`parse_obd_response`)
Handles all common ELM327/STN formats transparently:
- Single-frame `ATH0` replies (with or without spaces).
- Indexed multi-frame `ATH0` replies (`00F` followed by `0: ...`, `1: ...`, `2: ...`).
- Explicit 11-bit CAN ID `ATH1` frames (`7E8`/`7E9`, single-frame PCI `0x0N` and multi-frame `0x1X YY` + `0x2S`).
- Automatic stripping of `SEARCHING...`, `BUS INIT: OK`, echoed commands, and intermediate UDS `7F xx 78` (*responsePending*) frames.

---

## 2. PCM vs TCM Autodetection & Hz Optimization (`src/obd/ecus.py`)

Depending on engine and calibration strategy on the Ford Focus Mk2.5 (2010), 4F27E control resides either in a dedicated **TCM (`7E1`/`7E9`)** or integrated inside the **PCM (`7E0`/`7E8`)**.

At the start of every recording:
1. **PCM Mode 01 addressing detection (`7E0` vs functional `7DF`):** Some real Ford Focus Europe Mk2.5 (2010) calibrations reject SAE J1979 Mode `01` on physical `7E0` with Negative Response `7F 01 11` (*serviceNotSupported*) while answering normally on functional broadcast **`7DF`**. `_probe_pcm_obd_header()` tests `7E0` (`010C`/`0100`) first and falls back automatically to `7DF` (`TCM (7E1) · PCM 7DF`). If neither answers, the UI displays a warning immediately.
2. `autodetect_transmission_ecu()` probes **TCM (`7E1`)** first, then **PCM (`7E0`)** for `2211B3` (commanded gear) and TFT temperature.
3. **Automatic TFT fallback:** Probes `221674` (typically signed `1/8 °F`) and checks thermal plausibility (`-40 °C` to `160 °C`). On `NO DATA`, `7F 22 31`, or out-of-range values, it falls back automatically to `221E1C` (signed `1/16 °C`).
4. **One-time hidden TCM metadata snapshot (`read_tcm_hidden_metadata`):** Runs once at session start (zero Hz overhead, strictly read-only) to capture the Ford Calibration ID (`0904`, e.g., `5M5P-14C337-EA`), KWP identification (`1A80`, `22E21A`, `22E200`, `22E217`), and hidden TCM OBD2 counters (`011F` runtime, `0121` MIL distance, `0130` warm-ups since DTC clear, `0131` distance since clear, `0133` BARO, `0142` `VPWR`), stored in `sessions.notes` and the `session_start` event.
5. **Header grouping (`group_signals_by_header`), `ATSH` caching, and signal backoff:** Signals are grouped by TX header to minimize `ATSH` switches, and persistently unsupported signals automatically back off (1 retry every 20 cycles after 5 consecutive failures) so they never throttle overall Hz.

---

## 3. PID & DID Catalog (`config/pids_focus_4f27e.toml`)

All commands, scale factors, signedness, and polling profiles are editable without recompiling:

| Signal | Command | Response | ECU | Priority | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `rpm` | `010C` | `410C` | PCM | High | `((A*256)+B)/4` (RPM) |
| `vss` | `010D` | `410D` | PCM | High | `A` (km/h) |
| `tps` | `0111` | `4111` | PCM | High | `A * 100 / 255` (%) |
| `load` | `0104` | `4104` | PCM | High | `A * 100 / 255` (%) |
| `gear_cmd` | `2211B3` | `6211B3` | Trans | High | Default `A * 0.5` (`2=1st, 4=2nd, 6=3rd, 8=4th`); editable to `1.0` |
| `rpm_vss_ratio` | *(derived)* | — | — | High | `RPM / VSS` when `VSS >= 5 km/h` |
| `tft_primary` | `221674` | `621674` | Trans | Low (2–5 s) | `signed(A,B)/8` in °F → calibratable °C |
| `tft_fallback` | `221E1C` | `621E1C` | Trans | Low (2–5 s) | `signed(A,B)/16` in °C → calibratable °C |
| `ect` | `0105` | `4105` | PCM | Low (2–5 s) | `A - 40` (°C) |
| `tss` *(opt.)* | `2211BD` | `6211BD` | Trans | High (`full_4f27e`) | Generic legacy TSS mapping |
| `oss` *(opt.)* | `2211B5` | `6211B5` | Trans | High (`full_4f27e`) | Output shaft speed (RPM) |
| `epc` *(opt.)* | `2211B4` | `6211B4` | Trans | High (`full_4f27e`) | Generic legacy EPC mapping |
| `solenoids` *(opt.)* | `2211B2` | `6211B2` | Trans | High (`full_4f27e`) | Bitmask `SSA`, `SSB`, `SSC`, `SSD`, `SSE`, `TCC` |

### Live-Verified Signals on Ford Focus Mk2.5 2010 TCM (`5M5P-14C337-EA`)
Directly verified on a running vehicle (TCM `7E1`/`7E9`, strategy `5M5P-14C337-EA`):

| Signal | Command | ECU | Priority | Verified Scale / Real-Vehicle Meaning |
| :--- | :--- | :--- | :--- | :--- |
| `tss_5m5p` | `2211B4` | `7E1` | High | **TSS / ISS (Turbine Speed):** `raw × 0.25` RPM (`~700 RPM` free in P/N; `0 RPM` stalled in D/R at rest) |
| `oss` | `2211B5` | `7E1` | High | **OSS (Output Shaft Speed):** `raw × 0.25` RPM (`tss_oss_ratio = TSS / OSS` derived in `extra_json` when `OSS ≥ 100`) |
| `tcs` | `2211B8` | `7E1` | High | **TCS (Torque Converter Slip `RPM − TSS`):** `signed(A,B) × 0.25` RPM |
| `conv_ratio` | `2211BA` | `7E1` | Low | **Converter Speed Ratio (`TSS/RPM`):** `raw / 16384` (`~0.93` in P/N) |
| `tft_v` | `2211BD` | `7E1` | Low | **TFTV (Raw NTC Thermistor Voltage):** `raw × 5 / 65536` V (`2.65 V @ 31.8 °C → 1.92 V @ 46.9 °C`) |
| `tcm_tr_aux` | `2211B6` | `7E1` | Low | **Exact PRNDL Selector Position:** `0x8C`=**P**, `0x78`=**R**, `0x64`=**N**, `0x58`=**D**, `0x14`=**M/1/L** |
| `tr_mask` | `2211B7` | `7E1` | Low | **Digital Range Mask (`TR_D`):** `0x4000`=P/N, `0xA989`=R, `0xB43E`=D, `0xB439`=M/1/L |
| `tcm_aux_11c0` | `2211C0` | `7E1` | Low | **Commanded Line Pressure / EPC:** `0x76` (`118`) in P/N/D → **`0xB1` (`177`, +50%)** in Reverse |
| `tcm_vpwr` | `0142` | `7DF` | Low | **Internal TCM Supply Voltage (`VPWR`):** `raw × 0.001` V (`13.15–13.53 V`) |
| `baro_kpa` | `0133` | `7DF` | Low | Barometric pressure (`kPa`) |
| `tcm_flags` / `tcm_aux_*` | `221100`, `2211B0`, `2211C1`, `22163B`, `22090B`, `220920`, `22094A` | `7E1` | Low | Internal TCM digital flags & extended registers persisted in `extra_json` |

> **Note on `2211B3` while parked:** On strategy `5M5P-14C337-EA`, `2211B3` reports `0x06` (`3`) in **Park, Neutral, and Reverse** (while `2211B6` unambiguously separates `P`/`R`/`N`/`D`/`M`). The analyzer automatically ignores `gear_cmd == 3` below `35 km/h`.

### Available Polling Profiles
- **`road_5m5p_complete`** *(recommended for complete road tests on `5M5P-14C337-EA`)*: high-priority `rpm`, `vss`, `tps`, `load`, `gear_cmd`, `tss_5m5p`, `oss`, and `tcs` (~2.2 Hz fast cycles) + `tft`, `tft_v`, `conv_ratio`, `tr_mask`, `2211B6`, `2211C0`, `vpwr`, `ect`, `baro`, and hidden registers every 3 s (~1.7–2.0 Hz average).
- **`diag_3_4_max_hz`** *(maximum Hz)*: 5 core fast signals (`rpm`, `vss`, `tps`, `load`, `gear_cmd`, ~3.2–4.3 Hz real on Vgate `ELM327 v2.3`) + `tft`/`ect` every 3 s.
- **`full_4f27e`**: generic extended 4F27E profile (`tss`, `oss`, `epc`, `solenoids`).
- **`basic_obd2`**: universal SAE J1979 fallback.

---

## 4. Transmission DTC Scanning (`src/obd/dtc.py`)

To capture volatile fault codes **before turning the key OFF** (when intermittent 4F27E limp/protection states may reset), `read_transmission_dtcs()` scans **TCM (`7E1`/`7E9`)** and **PCM (`7E0`/`7E8`)** with `ATCRA` receive filtering and clean `ATCRA` + `ATAR` restoration:

1. **OBD2 Mode `03`** (`43`), **Mode `07`** (`47`), and **Mode `0A`** (`4A`): stored, pending, and permanent codes. If physical PCM (`7E0`) rejects `03`/`07`/`0A` with `7F xx 11`, FocusScan **automatically retries via functional `7DF` while keeping `ATCRA 7E8`** (recorded as `7E0:03(7DF)`, `7E0:07(7DF)`).
2. **UDS `19 02 FF`** (`59 02 ...`) with **automatic fallback to `19 02 8F`**: decodes ISO 14229-1 status mask flags (`testFailed`, `pendingDTC`, `confirmedDTC`, `testFailedSinceLastClear`, `warningIndicatorRequested`) and FTB subcodes when present.
3. **Ford KWP2000-over-CAN `18 00 FF 00`** (`58 ...`): automatic fallback when a Focus Mk2/Mk2.5 module rejects UDS service `19` (verified active on both `7E0` and `7E1` in strategy `5M5P-14C337-EA`).

### Key 4F27E Diagnostic Codes (Offline Catalog Included)
- **`P0733`**: Incorrect 3rd-gear ratio (classic 3-4 circuit / end cover seal ring leak or direct clutch wear).
- **`P0734`**: Incorrect 4th-gear ratio (overdrive loss/rejection, OD band, or shared 3-4 hydraulic circuit).
- **`P0750`–`P0773`**: Shift solenoid electrical/performance faults (`SSA`–`SSE`).
- **`P0741` / `P1744`**: Excessive torque converter clutch (`TCC`) slip.
- **`P0715`/`P0717` & `P0720`/`P0722`**: Turbine (`TSS`) and output shaft (`OSS`) speed sensor faults.
- **`U0100`/`U0101`**: Lost CAN communication with PCM/TCM.

---

## 5. 3rd / 4th Gear Physics Detection Model (`src/analysis/ratios.py`)

Nominal **4F27E** internal gear ratios (configurable in `pids_focus_4f27e.toml`):

| Gear | 4F27E Ratio | Approx. Nominal `RPM / VSS` (205/55R16 tire, 4.06 final drive) |
| :--- | ---: | ---: |
| **1st** | `2.816 : 1` | ~`96.0` RPM/(km/h) |
| **2nd** | `1.498 : 1` | ~`51.1` RPM/(km/h) |
| **3rd** | `1.000 : 1` | ~`34.1` RPM/(km/h) |
| **4th (OD)** | `0.726 : 1` | ~`24.8` RPM/(km/h) |

### Detection Rules with False-Positive Guards
- **Shift grace window (`shift_grace_ms = 800 ms`):** Ignores normal hydraulic transients immediately following a commanded shift (`1→2`, `2→3`, `3→4`).
- **3rd-gear slip (`slip_3rd`):** `gear_cmd == 3`, `VSS >= 35 km/h`, `TPS >= 15%`, and `RPM/VSS >= nominal_3 * 1.22` sustained for ≥ 2 consecutive samples.
- **4th-gear loss / rejection (`loss_4th`):** `gear_cmd == 4`, `VSS >= 55 km/h`, and `RPM/VSS >= nominal_4 * 1.22` sustained (since `nominal_3 / nominal_4 ≈ 1.38`, slipping back to 3rd easily crosses the threshold).
- **Unexpected 4th→3rd cruise drop (`unexpected_drop_4_to_3`):** Downshift from stable 4th to 3rd at steady cruise (`VSS >= 65 km/h`) under light throttle (`TPS <= 35%`, excluding intentional kickdowns and braking).
- Each episode is correlated automatically with peak **TFT**, manual driver markers, and **DTCs** within ±15 s.
- **False-negative protection:** If a session contains zero valid `RPM` or `VSS` readings (incomplete PCM telemetry) or never exceeds `5 km/h` (stationary test), the report emits an explicit warning instead of claiming no road anomalies were found.
