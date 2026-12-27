# Protocolo Ford HS-CAN y Diagnóstico de la Transmisión 4F27E

Referencia técnica del protocolo OBD2/UDS/KWP implementado en `src/obd/` y del modelo diagnóstico en `src/analysis/` para **Ford Focus Europa Mk2.5 (2010)** equipado con transmisión automática **4F27E (FN4A-EL)**.

---

## 1. Inicialización HS-CAN (`src/obd/elm327.py`)

El bus de diagnóstico principal de tren motriz del Focus Mk2.5 opera en **ISO 15765-4 CAN 11-bit a 500 kbps**. Al iniciar sesión, `Elm327Client.initialize()` ejecuta:

1. `ATZ` (o `ATWS` en reinicio suave), consulta `ATI` si el banner viene vacío y sondea `STI` para identificar chips STN/vLinker que reportan `ELM327 v2.3`.
2. Secuencia base obligatoria: `ATE0` (eco apagado), `ATL0` (sin saltos extra), `ATS1` (espacios activos), `ATH0` (cabeceras ocultas para menor tráfico), `ATSP6` (CAN 11-bit 500 kbps).
3. Ajuste de rendimiento tolerado de forma segura por clones ELM327 v1.5/v2.3 y chips STN/vLinker: `ATAT1` (temporización adaptativa) y `ATST 19` (~100 ms de timeout CAN).
4. **Sufijo de 1 trama esperada (`expected_frames=1`):** en lecturas de trama simple (`≤ 7` bytes totales, ej. `010C1`, `010D1`, `2211B31`, `2216741`), `Elm327Client` añade el dígito `1` para que el adaptador responda inmediatamente al recibir la primera trama CAN en lugar de esperar todo el timeout `ATST` (mejora medida en vivo en Vgate `ELM327 v2.3`: de `~130 ms` a `~31–56 ms` por comando). Si un clon rechaza el sufijo con `?` o error en la primera sonda, se desactiva automáticamente y reintenta sin sufijo.
5. **Limpieza robusta de filtros CAN:** al liberar filtros `ATCRA <hhh>`, se envía `ATCRA` (sin argumentos) seguido de `ATAR` para asegurar compatibilidad con firmwares ELM327 v1.4b+/v2.3, Vgate y STN.
6. Verificación de protocolo (`ATDP`) y voltaje de batería (`ATRV`).

### Ensamblador ISO-TP Multi-Frame (`parse_obd_response`)
Soporta indistintamente:
- Tramas simples `ATH0` (con o sin espacios).
- Tramas multi-frame `ATH0` indexadas (`00F` seguido de `0: ...`, `1: ...`, `2: ...`).
- Tramas `ATH1` con cabecera CAN de 11 bits explícita (`7E8`/`7E9`, PCI `0x0N` simple y `0x1X YY` + `0x2S` multi-frame).
- Limpieza automática de `SEARCHING...`, `BUS INIT: OK` y respuestas intermedias UDS `7F xx 78` (*responsePending*).

---

## 2. Autodetección PCM vs TCM y optimización de Hz (`src/obd/ecus.py`)

En el Ford Focus Mk2.5 (2010), según motorización y estrategia electrónica, el control de la 4F27E reside en un **TCM dedicado (`7E1`/`7E9`)** o integrado dentro del **PCM (`7E0`/`7E8`)**.

Al comenzar cada grabación:
1. **Autodetección PCM (`7E0` vs funcional `7DF`):** algunas calibraciones reales de Ford Focus Europa Mk2.5 (2010) rechazan OBD2 Modo `01` en direccionamiento físico `7E0` con respuesta negativa `7F 01 11` (*serviceNotSupported*), pero responden normalmente en broadcast funcional **`7DF`**. `_probe_pcm_obd_header()` prueba primero `7E0` (`010C`/`0100`) y, si falla, cambia automáticamente a `7DF` (`TCM (7E1) · PCM 7DF`). Si ninguno responde, notifica una advertencia inmediata en la UI.
2. `autodetect_transmission_ecu()` sondea primero **TCM (`7E1`)** y luego **PCM (`7E0`)** probando `2211B3` (marcha comandada) y temperatura TFT.
3. **Fallback automático de TFT:** prueba `221674` (escala típica `1/8 °F` con signo) y valida plausibilidad térmica (`-40 °C` a `160 °C`). Si el módulo responde `NO DATA`, respuesta negativa `7F 22 31` o lectura fuera de rango, cambia automáticamente a `221E1C` (`1/16 °C` con signo).
4. **Snapshot inicial de metadatos ocultos del TCM (`read_tcm_hidden_metadata`):** una sola vez al iniciar la sesión (0 costo en Hz), lee en modo solo lectura la calibración Ford (`0904`, ej. `5M5P-14C337-EA`), identificación KWP (`1A80`, `22E21A`, `22E200`, `22E217`) y contadores OBD2 del TCM (`011F` runtime, `0121` km con MIL, `0130` ciclos de calentamiento, `0131` km desde borrado de DTCs, `0133` BARO, `0142` `VPWR`), guardándolos en `sessions.notes` y en el evento `session_start`.
5. **Agrupación por cabecera (`group_signals_by_header`), caché `ATSH` y backoff:** el planificador agrupa señales por ECU para minimizar cambios `ATSH`, y aplica *backoff* automático (1 reintento cada 20 ciclos tras 5 fallos seguidos) a señales no soportadas para no degradar los Hz reales.

---

## 3. Catálogo de PIDs y DIDs (`config/pids_focus_4f27e.toml`)

Todos los comandos, factores de escala, signo y perfiles son editables sin tocar código:

| Señal | Comando | Respuesta | ECU | Prioridad | Notas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `rpm` | `010C` | `410C` | PCM | Alta | `((A*256)+B)/4` (RPM) |
| `vss` | `010D` | `410D` | PCM | Alta | `A` (km/h) |
| `tps` | `0111` | `4111` | PCM | Alta | `A * 100 / 255` (%) |
| `load` | `0104` | `4104` | PCM | Alta | `A * 100 / 255` (%) |
| `gear_cmd` | `2211B3` | `6211B3` | Trans | Alta | Por defecto `A * 0.5` (`2=1.ª, 4=2.ª, 6=3.ª, 8=4.ª`); editable a `1.0` |
| `rpm_vss_ratio` | *(derivada)* | — | — | Alta | `RPM / VSS` cuando `VSS >= 5 km/h` |
| `tft_primary` | `221674` | `621674` | Trans | Baja (2–5 s) | `signed(A,B)/8` en °F → °C calibrable |
| `tft_fallback` | `221E1C` | `621E1C` | Trans | Baja (2–5 s) | `signed(A,B)/16` en °C calibrable |
| `ect` | `0105` | `4105` | PCM | Baja (2–5 s) | `A - 40` (°C) |
| `tss` *(opc.)* | `2211BD` | `6211BD` | Trans | Alta (`full_4f27e`) | Velocidad eje de turbina (RPM) |
| `oss` *(opc.)* | `2211B5` | `6211B5` | Trans | Alta (`full_4f27e`) | Velocidad eje de salida (RPM) |
| `epc` *(opc.)* | `2211B4` | `6211B4` | Trans | Alta (`full_4f27e`) | Presión solenoide de línea EPC (kPa) |
| `solenoids` *(opc.)* | `2211B2` | `6211B2` | Trans | Alta (`full_4f27e`) | Máscara de bits `SSA`, `SSB`, `SSC`, `SSD`, `SSE`, `TCC` |

### Señales verificadas en vivo en TCM Ford Focus Mk2.5 2010 (`5M5P-14C337-EA`)
Validación directa sobre vehículo real (TCM `7E1`/`7E9`, estrategia `5M5P-14C337-EA`):

| Señal | Comando | ECU | Prioridad | Escala / interpretación verificada en vehículo real |
| :--- | :--- | :--- | :--- | :--- |
| `tss_5m5p` | `2211B4` | `7E1` | Alta | **TSS / ISS (turbina)**: `raw × 0.25` RPM (`~700 RPM` libre en P/N; `0 RPM` acoplado en D/R parado) |
| `oss` | `2211B5` | `7E1` | Alta | **OSS (eje de salida)**: `raw × 0.25` RPM (`tss_oss_ratio = TSS / OSS` calculado en `extra_json` si `OSS ≥ 100`) |
| `tcs` | `2211B8` | `7E1` | Alta | **TCS (deslizamiento real del convertidor `RPM − TSS`)**: `signed(A,B) × 0.25` RPM |
| `conv_ratio` | `2211BA` | `7E1` | Baja | **Relación de velocidad convertidor (`TSS/RPM`)**: `raw / 16384` (`~0.93` en P/N) |
| `tft_v` | `2211BD` | `7E1` | Baja | **TFTV (voltaje crudo termistor NTC)**: `raw × 5 / 65536` V (`2.65 V @ 31.8 °C → 1.92 V @ 46.9 °C`) |
| `tcm_tr_aux` | `2211B6` | `7E1` | Baja | **Posición real de palanca PRNDL**: `0x8C`=**P**, `0x78`=**R**, `0x64`=**N**, `0x58`=**D**, `0x14`=**M/1/L** |
| `tr_mask` | `2211B7` | `7E1` | Baja | **Máscara digital de rango (`TR_D`)**: `0x4000`=P/N, `0xA989`=R, `0xB43E`=D, `0xB439`=M/1/L |
| `tcm_aux_11c0` | `2211C0` | `7E1` | Baja | **Presión de línea / EPC comandada**: `0x76` (`118`) en P/N/D → **`0xB1` (`177`, +50%)** en Reversa |
| `tcm_vpwr` | `0142` | `7DF` | Baja | **Voltaje interno real del módulo TCM (`VPWR`)**: `raw × 0.001` V (`13.15–13.53 V`) |
| `baro_kpa` | `0133` | `7DF` | Baja | Presión barométrica (`kPa`) |
| `tcm_flags` / `tcm_aux_*` | `221100`, `2211B0`, `2211C1`, `22163B`, `22090B`, `220920`, `22094A` | `7E1` | Baja | Banderas digitales y registros internos del TCM guardados en `extra_json` |

> **Nota sobre `2211B3` en estacionado:** en la estrategia `5M5P-14C337-EA`, `2211B3` reporta `0x06` (`3`) en **Park, Neutral y Reversa** (mientras `2211B6` distingue `P`/`R`/`N`/`D`/`M`). El analizador ignora automáticamente `gear_cmd == 3` cuando `VSS < 35 km/h`.

### Perfiles de sondeo disponibles
- **`road_5m5p_complete`** *(recomendado para pruebas completas en carretera en `5M5P-14C337-EA`)*: alta frecuencia en `rpm`, `vss`, `tps`, `load`, `gear_cmd`, `tss_5m5p`, `oss` y `tcs` (~2.2 Hz rápidos) + `tft`, `tft_v`, `conv_ratio`, `tr_mask`, `2211B6`, `2211C0`, `vpwr`, `ect`, `baro` y registros ocultos cada 3 s (~1.7–2.0 Hz promedio).
- **`diag_3_4_max_hz`** *(máxima frecuencia)*: solo las 5 señales rápidas (`rpm`, `vss`, `tps`, `load`, `gear_cmd`, ~3.2–4.3 Hz reales en Vgate `ELM327 v2.3`) + `tft`/`ect` cada 3 s.
- **`full_4f27e`**: perfil genérico extendido (`tss`, `oss`, `epc`, `solenoids`).
- **`basic_obd2`**: respaldo universal usando solo PIDs estándar SAE J1979.

---

## 4. Lectura de DTCs de transmisión (`src/obd/dtc.py`)

Para capturar códigos volátiles **antes de apagar el encendido** (cuando un fallo intermitente en 4F27E puede resetear su estado de protección tras ciclar la llave), `read_transmission_dtcs()` interroga **TCM (`7E1`/`7E9`)** y **PCM (`7E0`/`7E8`)** con filtro de recepción `ATCRA` y restauración limpia con `ATCRA` + `ATAR`:

1. **OBD2 Modo `03`** (`43`), **Modo `07`** (`47`) y **Modo `0A`** (`4A`): códigos almacenados, pendientes y permanentes. Si el PCM físico (`7E0`) rechaza `03`/`07`/`0A` con `7F xx 11`, **reintenta automáticamente por broadcast funcional `7DF` manteniendo `ATCRA 7E8`** (registrado como `7E0:03(7DF)`, `7E0:07(7DF)`).
2. **UDS `19 02 FF`** (`59 02 ...`) con **fallback automático a `19 02 8F`**: incluye byte de estado ISO 14229-1 (`testFailed`, `pendingDTC`, `confirmedDTC`, `testFailedSinceLastClear`, `warningIndicatorRequested`) y subcódigo FTB si existe.
3. **Ford KWP2000-over-CAN `18 00 FF 00`** (`58 ...`): fallback automático cuando un módulo Ford Focus Mk2/Mk2.5 rechaza el servicio UDS `19` (verificado activo en `7E0` y `7E1` en estrategia `5M5P-14C337-EA`).

### Códigos clave en el diagnóstico 4F27E (catálogo offline incluido)
- **`P0733`**: relación incorrecta en 3.ª velocidad (típica de fuga en circuito 3-4 / anillos selladores del *end cover* o desgaste del embrague directo).
- **`P0734`**: relación incorrecta en 4.ª velocidad (pérdida/rechazo de sobremarcha OD, banda OD o circuito 3-4 compartido).
- **`P0750`–`P0773`**: fallas eléctricas o de rendimiento en solenoides de cambio `SSA`–`SSE`.
- **`P0741` / `P1744`**: deslizamiento excesivo del embrague del convertidor de par (`TCC`).
- **`P0715`/`P0717` y `P0720`/`P0722`**: sensores de velocidad de turbina (`TSS`) y eje de salida (`OSS`).
- **`U0100`/`U0101`**: pérdida de comunicación CAN con PCM/TCM.

---

## 5. Modelo físico de detección 3.ª / 4.ª (`src/analysis/ratios.py`)

Relaciones internas nominales de la transmisión **4F27E** (calibrables en `pids_focus_4f27e.toml`):

| Marcha | Relación 4F27E | `RPM / VSS` nominal aprox. (neumático 205/55R16, final 4.06) |
| :--- | ---: | ---: |
| **1.ª** | `2.816 : 1` | ~`96.0` RPM/(km/h) |
| **2.ª** | `1.498 : 1` | ~`51.1` RPM/(km/h) |
| **3.ª** | `1.000 : 1` | ~`34.1` RPM/(km/h) |
| **4.ª (OD)** | `0.726 : 1` | ~`24.8` RPM/(km/h) |

### Reglas de detección con guarda anti-falsos positivos
- **Guarda de cambio (`shift_grace_ms = 800 ms`):** ignora transitorios hidráulicos normales justo tras cambiar de marcha (`1→2`, `2→3`, `3→4`).
- **Patinamiento en 3.ª (`slip_3rd`):** `gear_cmd == 3`, `VSS >= 35 km/h`, `TPS >= 15%` y `RPM/VSS >= nominal_3 * 1.22` sostenido durante ≥ 2 muestras consecutivas.
- **Pérdida / rechazo de 4.ª (`loss_4th`):** `gear_cmd == 4`, `VSS >= 55 km/h` y `RPM/VSS >= nominal_4 * 1.22` sostenido (como `nominal_3 / nominal_4 ≈ 1.38`, un deslizamiento hacia relación de 3.ª supera ampliamente el umbral).
- **Caída anómala 4.ª→3.ª (`unexpected_drop_4_to_3`):** bajada de marcha desde 4.ª estable a 3.ª en crucero (`VSS >= 65 km/h`) con pedal suave (`TPS <= 35%`, descartando *kickdowns* voluntarios).
- Cada episodio se correlaciona automáticamente con la temperatura **TFT** en el pico, los marcadores manuales del conductor y los **DTCs** dentro de una ventana de ±15 s.
- **Protección contra falsos negativos:** si la sesión no contiene lecturas válidas de `RPM` o `VSS` (sesión incompleta) o si el vehículo permaneció por debajo de `5 km/h` (prueba estacionaria), el reporte emite una advertencia explícita en lugar de concluir que no hubo anomalías en ruta.
