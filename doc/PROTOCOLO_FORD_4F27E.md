# Protocolo Ford HS-CAN y Diagnóstico de la Transmisión 4F27E

Referencia técnica del protocolo OBD2/UDS/KWP implementado en `src/obd/` y del modelo diagnóstico en `src/analysis/` para **Ford Focus Europa Mk2.5 (2010)** equipado con transmisión automática **4F27E (FN4A-EL)**.

---

## 1. Inicialización HS-CAN (`src/obd/elm327.py`)

El bus de diagnóstico principal de tren motriz del Focus Mk2.5 opera en **ISO 15765-4 CAN 11-bit a 500 kbps**. Al iniciar sesión, `Elm327Client.initialize()` ejecuta:

1. `ATZ` (o `ATWS` en reinicio suave) y consulta `ATI` si el banner viene vacío.
2. Secuencia base obligatoria: `ATE0` (eco apagado), `ATL0` (sin saltos extra), `ATS1` (espacios activos), `ATH0` (cabeceras ocultas para menor tráfico), `ATSP6` (CAN 11-bit 500 kbps).
3. Ajuste de rendimiento tolerado de forma segura por clones ELM327 v1.5 y chips STN/vLinker: `ATAT1` (temporización adaptativa) y `ATST 19` (~100 ms de timeout CAN).
4. Verificación de protocolo (`ATDP`) y voltaje de batería (`ATRV`).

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
1. `autodetect_transmission_ecu()` sondea primero **TCM (`7E1`)** y luego **PCM (`7E0`)** probando `2211B3` (marcha comandada) y temperatura TFT.
2. **Fallback automático de TFT:** prueba `221674` (escala típica `1/8 °F` con signo) y valida plausibilidad térmica (`-40 °C` a `160 °C`). Si el módulo responde `NO DATA`, respuesta negativa `7F 22 31` o lectura fuera de rango, cambia automáticamente a `221E1C` (`1/16 °C` con signo).
3. **Agrupación por cabecera (`group_signals_by_header`) y caché `ATSH`:** el planificador agrupa las señales de la misma ECU para evitar comandos `ATSH` repetidos. Si la 4F27E está integrada en el PCM (`7E0`), el ciclo rápido realiza **0 cambios `ATSH` por ciclo**, maximizando los Hz reales.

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

### Perfiles de sondeo disponibles
- **`diag_3_4_max_hz`** *(recomendado en ruta)*: solo las 5 señales rápidas (`rpm`, `vss`, `tps`, `load`, `gear_cmd`) + `tft`/`ect` cada 3 s.
- **`full_4f27e`**: añade `tss`, `oss`, `epc` y `solenoids` al ciclo rápido.
- **`basic_obd2`**: respaldo universal usando solo PIDs estándar SAE J1979.

---

## 4. Lectura de DTCs de transmisión (`src/obd/dtc.py`)

Para capturar códigos volátiles **antes de apagar el encendido** (cuando un fallo intermitente en 4F27E puede resetear su estado de protección tras ciclar la llave), `read_transmission_dtcs()` interroga **TCM (`7E1`/`7E9`)** y **PCM (`7E0`/`7E8`)** con filtro de recepción `ATCRA` y restauración automática `ATAR`:

1. **OBD2 Modo `03`** (`43`): códigos almacenados / confirmados.
2. **OBD2 Modo `07`** (`47`): códigos pendientes (clave para fallos intermitentes que aún no encienden testigo MIL).
3. **OBD2 Modo `0A`** (`4A`): códigos permanentes.
4. **UDS `19 02 FF`** (`59 02 ...`) con **fallback automático a `19 02 8F`**: incluye byte de estado ISO 14229-1 (`testFailed`, `pendingDTC`, `confirmedDTC`, `testFailedSinceLastClear`, `warningIndicatorRequested`) y subcódigo FTB si existe.
5. **Ford KWP2000-over-CAN `18 00 FF 00`** (`58 ...`): fallback automático cuando un módulo Ford Focus Mk2/Mk2.5 rechaza el servicio UDS `19`.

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
