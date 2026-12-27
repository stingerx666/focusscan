# Arquitectura de FocusScan

**FocusScan** está diseñado con separación estricta de responsabilidades para garantizar:
- **Máxima frecuencia real (Hz)** en el bus Ford HS-CAN (`ATSP6`, 11-bit 500 kbps).
- **Cero bloqueos del hilo principal de Qt (`PySide6`)** ante latencias Bluetooth, lectura de DTCs, escritura en disco o exportación Parquet.
- **Integridad de datos ante cortes de energía** usando SQLite en modo **WAL** y exportación analítica a **Apache Parquet** (**prohibido CSV**).
- **Ejecución 100% en espacio de usuario** (sin `sudo` ni cambios al sistema raíz inmutable de SteamOS).

---

## 1. Diagrama de componentes y concurrencia

```mermaid
flowchart LR
    subgraph UI["Hilo Principal Qt (src/ui)"]
        MW["MainWindow (1280x800 / Desktop)"]
        TV["TelemetryView (DualAxisRpmVssPlot + KPIs + DTCs)"]
        CTL["ControlsBar + Botón Falla / Espacio"]
        AV["AnalysisView (Zoom ±15s + Bandas 4F27E)"]
    end

    subgraph GP["Hilo Gamepad (QThread)"]
        JS["GamepadListener (/dev/input/js*)"]
    end

    subgraph ACQ["Hilo de Adquisición (AcquisitionWorker + asyncio)"]
        SCH["PollingScheduler (Alta/Baja freq + Interrupción DTC)"]
        OBD["Elm327Client + ECU Autodetect + IsoTp + DtcScanner"]
        TR["BaseTransport (BLE / RFCOMM / Mock 4F27E)"]
    end

    subgraph STO["Hilo Dedicado SQLite (StorageWriter)"]
        SQL["SQLite WAL (batching + flush inmediato)"]
    end

    subgraph BG["Hilos Daemon (QObject + threading.Thread)"]
        PQ["ParquetExportWorker (pyarrow atomic write)"]
        ANL["SessionLoadWorker / ReportExportWorker"]
    end

    CTL -->|"comandos no bloqueantes"| ACQ
    JS -->|"fault_button_pressed"| MW
    SCH --> OBD --> TR
    SCH -->|"muestras throttled ~25 FPS"| TV
    SCH -->|"cola samples / events / dtcs"| SQL
    SQL -->|"lectura concurrente WAL"| PQ
    SQL --> ANL --> AV
    PQ --> ANL
```

---

## 2. Estructura de directorios

```text
focusscan/
├── AGENTS.md                          # Contexto permanente y restricciones estrictas
├── README.md                          # Guía rápida del repositorio
├── pyproject.toml                     # Dependencias y configuración uv / pytest / ruff
├── uv.lock                            # Lockfile reproducible en espacio de usuario
├── config/
│   └── pids_focus_4f27e.toml          # Catálogo editable de PIDs OBD2 y DIDs Ford 4F27E
├── doc/                               # Documentación completa del proyecto
│   ├── README.md
│   ├── ARQUITECTURA.md
│   ├── PROTOCOLO_FORD_4F27E.md
│   ├── GUIA_USUARIO.md
│   ├── DESARROLLO_Y_PRUEBAS.md
│   └── ROADMAP.md
├── src/
│   ├── main.py                        # Punto de entrada CLI/GUI + faulthandler crash.log
│   ├── config.py                      # Cargador TOML, calibración TFT y rutas XDG
│   ├── models.py                      # Dataclasses con timestamps duales (mono + UTC ms)
│   ├── transport/
│   │   ├── base.py                    # Contrato asíncrono BaseTransport y métricas
│   │   ├── ble.py                     # Bluetooth BLE sobre BlueZ (bleak)
│   │   ├── rfcomm.py                  # Bluetooth Clásico SPP (AF_BLUETOOTH y /dev/rfcomm*)
│   │   └── mock_elm327.py             # Simulador determinista ELM327 + física 4F27E
│   ├── obd/
│   │   ├── elm327.py                  # Init HS-CAN, caché ATSH y ensamblador ISO-TP
│   │   ├── ecus.py                    # Autodetección TCM (7E1) vs PCM (7E0) y fallback TFT
│   │   ├── pids.py                    # Decodificador TOML, solenoides y relación RPM/VSS
│   │   ├── dtc.py                     # Lectura 03/07/0A, UDS 19 02 FF/8F, Ford KWP 18 00
│   │   └── scheduler.py               # Polling por prioridad e interrupción atómica DTC
│   ├── storage/
│   │   ├── schema.py                  # Esquema SQLite WAL normalizado
│   │   ├── writer.py                  # Worker dedicado con batching y flush inmediato
│   │   ├── reader.py                  # Consultas concurrentes WAL
│   │   └── parquet_export.py          # Escritura atómica y carga Apache Parquet (pyarrow)
│   ├── analysis/
│   │   ├── ratios.py                  # Bandas 4F27E y detector patinamiento 3.ª / pérdida 4.ª
│   │   └── report.py                  # Reportes JSON/Markdown + ventanas de falla Parquet
│   └── ui/
│       ├── theme.py                   # Tema oscuro alto contraste (táctil 1280x800)
│       ├── plot_helpers.py            # DualAxisRpmVssPlot (RPM izq. + VSS km/h der.)
│       ├── gamepad.py                 # Lectura /dev/input/js* sin root con debounce
│       ├── workers.py                 # AcquisitionWorker y ParquetExportWorker
│       ├── controls.py                # Barra de transporte, perfil y botón gigante de falla
│       ├── telemetry_view.py          # KPIs, 3 gráficas sincronizadas, DTCs y calibración TFT
│       ├── analysis_view.py           # Vista post-recorrido SQLite/Parquet con zoom ±15 s
│       └── main_window.py             # Ventana principal responsive y atajo Espacio
└── tests/
    ├── unit/                          # Pruebas unitarias por módulo
    └── integration/                   # Pruebas E2E con Mock 4F27E, WAL, Parquet y pytest-qt
```

---

## 3. Almacenamiento de alta frecuencia (SQLite WAL + Apache Parquet)

> **Restricción estricta:** FocusScan **no utiliza CSV** en ninguna capa (ni para grabación en vivo, ni para exportación analítica, ni para reportes).

### Rutas en espacio de usuario (XDG)
- **Base de datos de sesiones:** `$XDG_DATA_HOME/focusscan/sessions/focusscan.sqlite` (por defecto `~/.local/share/focusscan/sessions/focusscan.sqlite`).
- **Exportaciones Parquet y reportes:** `$XDG_DATA_HOME/focusscan/exports/`.
- **Sobrescritura opcional de PIDs:** `$XDG_CONFIG_HOME/focusscan/pids_focus_4f27e.toml`.
- **Preferencias persistentes de UI (último adaptador/MAC/perfil):** `$XDG_CONFIG_HOME/focusscan/ui_state.json`.
- **Log de diagnóstico ante fallos nativos:** `~/.local/share/focusscan/crash.log`.

### Esquema SQLite WAL (`src/storage/schema.py`)
La base de datos se abre siempre con:
```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA temp_store=MEMORY;
PRAGMA busy_timeout=5000;
```

Tablas normalizadas:
1. **`sessions`**: metadatos (`session_id`, `started_at_utc_ms`, `started_at_mono_ms`, `ended_at_utc_ms`, `vehicle_profile`, `adapter_info` con voltaje/PCM/calibración, `transport_type`, `ecu_trans_address`, `polling_profile`, `notes` con snapshot JSON de metadatos ocultos TCM).
2. **`samples`**: telemetría numérica compacta con timestamps duales (`ts_mono_ms`, `ts_utc_ms`, `rpm`, `vss_kmh`, `tps_pct`, `load_pct`, `gear_cmd`, `rpm_vss_ratio`, `tft_c`, `ect_c`, `tss_rpm`, `oss_rpm`, `epc_kpa`, `solenoids_mask`, `extra_json` con canales extendidos/ocultos como `tcs`, `tss_oss_ratio`, `conv_ratio`, `tft_v`, `tr_mask`, `tcm_tr_aux`, `tcm_aux_11c0`, `tcm_vpwr` y `baro_kpa`).
3. **`events`**: marcadores manuales (`manual_fault`), inicio/fin de sesión (incluyendo `tcm_meta` y `dtc_protocols_ok` en `notes`) y origen (`touch`, `keyboard_space`, `gamepad`, `system`).
4. **`dtc_snapshots`**: códigos capturados enlazados opcionalmente a `event_id` (`trigger`, `ecu_address`, `service`, `code`, `status_byte`, `raw_hex`, `description`).

### Durabilidad ante cortes de energía
- `StorageWriter` corre en un hilo dedicado (`focusscan-sqlite-writer`) agrupando muestras en lotes (`batch_size` o cada 250 ms).
- Ante cualquier **marcador de falla** (`enqueue_event`) o **snapshot DTC** (`enqueue_dtcs`), el worker vacía inmediatamente el buffer de muestras y ejecuta `COMMIT` al instante.
- La exportación a **Apache Parquet** escribe de forma atómica (`.tmp` → `replace`) con compresión `zstd` (con fallback automático a `snappy`/`none`) e incrusta `SessionMeta` en los metadatos del esquema Arrow (`focusscan_session_meta`).

---

## 4. Decisiones de concurrencia en Qt (PySide6)

- **`AcquisitionWorker(QThread)`** ejecuta un bucle `asyncio` dedicado para Bluetooth y `PollingScheduler`; envía lotes a la GUI cada ~40 ms (~25 FPS) mientras todas las muestras se guardan en SQLite WAL a la frecuencia real del adaptador.
- **`ParquetExportWorker`**, **`_SessionLoadWorker`** y **`_ReportExportWorker`** utilizan `QObject` + `threading.Thread(daemon=True)` para ejecutar operaciones de `pyarrow` y SQLite fuera del hilo Qt sin riesgo de aborto por destrucción de `QThread` ni conflictos de threadpools C++.
- Los diálogos de selección de archivo usan `QFileDialog.Option.DontUseNativeDialog` para mantener el tema oscuro y evitar fallos de portales XDG/Wayland en Ubuntu y SteamOS.
