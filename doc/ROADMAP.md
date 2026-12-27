# ROADMAP.md — FocusScan (Ford Focus Mk2.5 2010 · Transmisión 4F27E)

Seguimiento por hitos verificables del proyecto **FocusScan**. Cada hito solo se marca como completado tras implementar sus pruebas unitarias y de integración y verificar que `uv run pytest` pasa en su totalidad.

---

## Fase 0: Planificación y documentación base
- [x] Definir arquitectura modular (`src/transport`, `src/obd`, `src/storage`, `src/analysis`, `src/ui`, `tests`)
- [x] Crear `AGENTS.md` con convenciones, restricciones negativas y comandos `uv`
- [x] Crear `ROADMAP.md` con hitos y criterios de verificación

---

## Hito 1: Core + Simulador Mock 4F27E + Almacenamiento SQLite WAL / Parquet

**Objetivo:** Establecer la base ejecutable con `uv`, la configuración externa de PIDs/DIDs, la capa de transporte desacoplada (incluyendo el simulador completo ELM327/4F27E) y el motor de grabación no bloqueante en SQLite WAL con exportación a Parquet.

### Entregables
- [x] Inicializar `pyproject.toml` para Python 3.11+ gestionado con `uv` (dependencias open source offline: `PySide6`, `pyqtgraph`, `numpy`, `bleak`, `pyserial`, `pyarrow`, dev: `pytest`, `pytest-asyncio`, `pytest-qt`, `ruff`).
- [x] Crear `config/pids_focus_4f27e.toml` con definiciones de PIDs estándar (`010C`, `010D`, `0111`, `0104`, `0105`), DIDs Ford (`2211B3`, `221674`, fallback `221E1C` con escala °C/°F calibrable) y DIDs extendidos configurables (`TSS`, `OSS`, `EPC`, `SSA`–`SSE`).
- [x] Implementar `src/models.py` y `src/config.py` (estructuras de datos con timestamps `ts_mono_ms` + `ts_utc_ms`, perfiles de sondeo y rutas XDG sin `sudo`).
- [x] Implementar capa `src/transport/`:
  - [x] `base.py`: interfaz abstracta `BaseTransport`, estados de conexión, métricas de latencia y manejo de timeouts.
  - [x] `mock_elm327.py`: simulador ELM327 v1.5 / STN + física 4F27E con soporte de comandos `AT*`, `ATSH 7E0`/`7E1`, respuestas CAN multi-frame ISO-TP y escenario reproducible de **patinamiento en 3.ª + pérdida de 4.ª + generación de DTC pendiente/UDS** (`P0733`/`P0734`/`P0750`).
  - [x] `ble.py`: esqueleto funcional y descubrimiento/conexión GATT con `bleak` (BlueZ).
  - [x] `rfcomm.py`: transporte Bluetooth Clásico SPP con `socket.AF_BLUETOOTH` (`BTPROTO_RFCOMM`) y fallback serial `/dev/rfcomm*` vía `pyserial`.
- [x] Implementar capa `src/storage/`:
  - [x] `schema.py`: esquema SQLite normalizado (`sessions`, `samples`, `events`, `dtc_snapshots`) con `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL`.
  - [x] `writer.py`: worker dedicado con cola y batching por tamaño/tiempo + `flush()` inmediato en eventos/DTCs (cero bloqueo al hilo consumidor).
  - [x] `reader.py`: consultas eficientes por sesión, rango temporal, eventos y DTCs.
  - [x] `parquet_export.py`: compactación y exportación de sesiones completas a Apache Parquet (`pyarrow`) sin usar CSV.

### Criterio de validación (Hito 1)
- [x] Pruebas unitarias de `config`, `mock_elm327`, `storage` (WAL activo, batching, recuperación de integridad, exportación Parquet y verificación de tipos/esquema).
- [x] Prueba de integración: simulación de episodio 3.ª/4.ª grabado en SQLite WAL en worker separado y exportado a Parquet con datos consistentes.
- [x] `uv run pytest` y `uv run ruff check src tests` en verde.

---

## Hito 2: Motor OBD2 / UDS Ford HS-CAN y Planificador de Sondeo por Prioridad

**Objetivo:** Construir el protocolo completo sobre el transporte desacoplado para maximizar los Hz reales en HS-CAN 11-bit 500 kbps, autodetectar PCM/TCM y capturar DTCs al instante sin interrumpir ni corromper la sesión.

### Entregables
- [x] Implementar `src/obd/elm327.py`:
  - [x] Inicialización robusta HS-CAN (`ATZ`/`ATWS`, `ATE0`, `ATL0`, `ATS1`, `ATH0`, `ATSP6`, ajuste adaptativo de timeout y tolerancia a clones ELM327 v1.5 y STN/vLinker).
  - [x] Parser de tramas CAN single-frame y ensamblador **ISO-TP multi-frame** (`10 xx`, `21..2F`) + limpieza de respuestas `SEARCHING...`, `NO DATA`, `STOPPED`, `BUS INIT`.
- [x] Implementar `src/obd/ecus.py`:
  - [x] Autodetección de módulo de transmisión probando TCM (`7E1`/`7E9`) y PCM (`7E0`/`7E8`) para `2211B3` y TFT (`221674` con fallback automático a `221E1C`).
  - [x] Cambio optimizado de cabeceras (`ATSH`) minimizando comandos redundantes para no penalizar Hz.
- [x] Implementar `src/obd/pids.py`:
  - [x] Motor de decodificación guiado por `pids_focus_4f27e.toml` (fórmulas lineales, signos, máscaras de bits, escala TFT °C/°F calibrable y cálculo derivado `RPM / VSS`).
- [x] Implementar `src/obd/dtc.py`:
  - [x] Lectura y decodificación de DTCs: Modo `03` (almacenados), Modo `07` (pendientes) y UDS `19 02 FF` (incluyendo byte de estado y subcódigo) tanto en PCM (`7E0`) como en TCM (`7E1`).
  - [x] Diccionario offline de códigos relevantes Ford / 4F27E (`P0700`–`P0799`, `P0800`–`P0899`, `U0100`/`U0101`, etc.).
- [x] Implementar `src/obd/scheduler.py`:
  - [x] Planificador de sondeo por prioridad:
    - **Alta frecuencia:** RPM (`010C`), VSS (`010D`), TPS (`0111`), Carga (`0104`), Marcha (`2211B3`), relación `RPM/VSS` y DIDs extendidos habilitados.
    - **Baja frecuencia (cada 2–5 s):** TFT (`221674`/`221E1C`) y ECT (`0105`).
  - [x] Interrupción prioritaria atómica para **snapshot de falla + DTCs** (pausa polling, captura `03`/`07`/`19 02 FF` en `7E0` y `7E1`, guarda en SQLite con flush inmediato y reanuda).
  - [x] Captura automática de DTCs al iniciar y cerrar sesión, más cálculo de Hz reales y latencia por ciclo.

### Criterio de validación (Hito 2)
- [x] Pruebas unitarias de parser ISO-TP multi-frame, decodificación de PIDs/DIDs Ford, fallback de TFT `221674 -> 221E1C`, decodificador de DTCs (`03`, `07`, `19 02 FF`) y autodetección TCM vs PCM.
- [x] Pruebas de integración con `MockElm327Transport`: flujo completo de sesión (start DTCs -> alta frecuencia + baja frecuencia -> inyección de fallo 3.ª/4.ª -> disparo de snapshot DTC prioritario -> stop DTCs -> SQLite WAL + Parquet).
- [x] `uv run pytest` y `uv run ruff check src tests` en verde.

---

## Hito 3: GUI PySide6 + pyqtgraph (Ubuntu y Steam Deck `1280x800`)

**Objetivo:** Entregar una interfaz de escritorio táctil de alto contraste, fluida y 100% no bloqueante para operar en cabina (Steam Deck o portátil Ubuntu) durante pruebas de ruta reales.

### Entregables
- [x] Implementar `src/ui/theme.py`: hoja de estilos Qt modo oscuro de alto contraste, tipografía legible en movimiento y tamaños táctiles mínimos (>= 56 px) adaptados a `1280x800` y pantallas grandes.
- [x] Implementar `src/ui/workers.py`: puente de concurrencia (`QThread` / loop de adquisición + `StorageWriter`) con throttling de refresco visual (20–30 FPS) para mantener la GUI fluida sin perder muestras de alta frecuencia.
- [x] Implementar `src/ui/controls.py` y `src/ui/gamepad.py`:
  - [x] Selector de transporte (BLE scan, RFCOMM MAC/`/dev/rfcomm*`, Simulador Mock con escenarios).
  - [x] Botones grandes: Conectar/Desconectar, Iniciar/Detener Grabación, Selector de perfil de sondeo y Exportar sesión a Parquet.
  - [x] Botón prominente **"MARCAR FALLA + SNAPSHOT DTC"** activable por toque/clic, tecla `Espacio` y botón de gamepad Linux (`/dev/input/js*` o mapeo Steam Input sin `root`).
- [x] Implementar `src/ui/telemetry_view.py`:
  - [x] Tarjetas KPI grandes: Marcha comandada, RPM, VSS, `RPM/VSS`, TFT, TPS, Carga, Hz efectivos y módulo activo (`PCM`/`TCM`).
  - [x] Gráficas `pyqtgraph` en tiempo real con buffers circulares `numpy` (RPM/VSS/Marcha, `RPM/VSS` con bandas nominales 4F27E + TPS, tendencia térmica TFT/ECT) y líneas verticales en vivo al marcar fallas.
  - [x] Panel de DTCs capturados en la sesión (código, módulo, servicio `03`/`07`/`UDS`, estado y descripción) y calibración rápida de escala TFT (°C/°F).
- [x] Implementar `src/main.py`: arranque unificado con flags `--mock`, `--scenario`, `--steamdeck` y empaquetado listo para `uv run focusscan`.

### Criterio de validación (Hito 3)
- [x] Pruebas automatizadas con `pytest-qt` (`QT_QPA_PLATFORM=offscreen`): carga en `1280x800`, conexión al simulador Mock, inicio/fin de grabación, disparo de **"MARCAR FALLA + SNAPSHOT DTC"** por botón y por tecla `Espacio`, verificación de que el hilo Qt no se bloquea y que los registros llegan a SQLite/Parquet.
- [x] `QT_QPA_PLATFORM=offscreen uv run pytest` y `uv run ruff check src tests` en verde.

---

## Hito 4: Vista de Análisis Post-Recorrido (Detección de Patinamiento 3.ª / Pérdida de 4.ª)

**Objetivo:** Permitir revisar recorridos grabados (SQLite o Parquet) directamente en la aplicación para diagnosticar con evidencia cuantitativa el patinamiento en 3.ª, la pérdida de 4.ª y su correlación térmica y de DTCs.

### Entregables
- [x] Implementar `src/analysis/ratios.py`:
  - [x] Modelo de relaciones esperadas `RPM/VSS` por marcha de la **4F27E** (1.ª `2.816`, 2.ª `1.498`, 3.ª `1.000`, 4.ª `0.726` con calibración configurable por relación final/neumático del Focus Mk2.5).
  - [x] Algoritmo de detección de anomalías:
    - **Patinamiento en 3.ª:** `gear_cmd == 3`, vehículo en movimiento bajo aceleración, desviación positiva sostenida de `RPM/VSS` sobre banda nominal o aumento de RPM sin aumento proporcional de VSS.
    - **Pérdida / rechazo de 4.ª:** `gear_cmd == 4` con `RPM/VSS` retenido en banda de 3.ª (o superior), o caída anómala 4→3 en crucero estable.
    - **Correlación diagnóstica:** asociar cada anomalía con temperatura TFT, carga/TPS, eventos manuales del conductor y snapshots DTC cercanos en el tiempo.
- [x] Implementar `src/analysis/report.py`: generación de resumen diagnóstico estructurado (JSON/Markdown) y exportación de ventanas de falla en Parquet (prohibido CSV).
- [x] Implementar `src/ui/analysis_view.py`:
  - [x] Selector de sesiones grabadas (SQLite o Parquet) con metadatos (fecha, duración, Hz medios, TFT máx., # eventos, # DTCs).
  - [x] Gráficas `pyqtgraph` navegables (zoom/pan sincronizado en eje X) con:
    - Bandas sombreadas de relación esperada por marcha.
    - Marcadores interactivos de eventos manuales, snapshots DTC y anomalías detectadas automáticamente.
  - [x] Lista clicable de eventos/anomalías que centra las gráficas en el instante exacto (±15 s) para inspección fina del fallo 3.ª/4.ª.

### Criterio de validación (Hito 4)
- [x] Pruebas unitarias del detector de patinamiento en 3.ª y pérdida de 4.ª (casos positivos con el escenario simulado y casos negativos sin falsos positivos en conducción normal y cambios normales 1→2→3→4).
- [x] Pruebas de integración + `pytest-qt`: cargar sesión grabada por el simulador (SQLite y Parquet), detectar el episodio 3.ª/4.ª, verificar correlación con TFT y DTCs, y renderizar la vista de análisis en `1280x800`.
- [x] `QT_QPA_PLATFORM=offscreen uv run pytest` y `uv run ruff check src tests` en verde.

---

## Hito 5: Validación y Optimización en Vehículo Real (Ford Focus Mk2.5 2010 · TCM `5M5P-14C337-EA`)

**Objetivo:** Validar la captura sobre hardware OBD2 Bluetooth real (Vgate `ELM327 v2.3` RFCOMM/BLE) conectado a un Ford Focus Mk2.5 2010 con transmisión **4F27E**, corregir particularidades del bus HS-CAN real e incorporar todos los canales internos del TCM para pruebas en carretera.

### Entregables
- [x] Fallback automático de direccionamiento PCM `7E0 → 7DF` para Modo `01` y Modo `03`/`07`/`0A` (con `ATCRA 7E8`) y limpieza segura de filtros CAN (`ATCRA` + `ATAR`).
- [x] Optimización de Hz en ELM327/Vgate mediante sufijo de 1 trama esperada (`010C1`, `2211B31`) con fallback automático para clones y *backoff* por señal no soportada.
- [x] Escaneo y mapeo verificado en vehículo real (`5M5P-14C337-EA`) del perfil **`road_5m5p_complete`**: `TSS (2211B4)`, `OSS (2211B5)`, `TCS (2211B8)`, `conv_ratio (2211BA)`, `TFTV (2211BD)`, selector real `PRNDL (2211B6/2211B7)`, presión `EPC (2211C0)`, `VPWR (0142)`, `BARO (0133)`, relación interna derivada `tss_oss_ratio` y snapshot de metadatos ocultos TCM (`0904`, `1A80`, contadores OBD2).
- [x] Protección contra falsos negativos en `ratios.py` (sesiones sin RPM/VSS o estacionarias) y persistencia de último adaptador/perfil Bluetooth (`~/.config/focusscan/ui_state.json` + flags CLI `--rfcomm` / `--ble`).

### Criterio de validación (Hito 5)
- [x] Grabación real verificada con 100% de cobertura en PCM + TCM, 0 errores de señal, 6/6 servicios DTC activos (`7E0` y `7E1`) y captura completa de registros ocultos.
- [x] Nuevas pruebas unitarias de regresión (`54 passed`), `ruff check` y `ruff format --check` en verde.
