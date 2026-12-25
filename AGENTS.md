# AGENTS.md — FocusScan (Diagnóstico y Telemetría 4F27E)

Este archivo define el contexto permanente, convenciones de arquitectura, restricciones estrictas y comandos de ejecución/validación para todas las sesiones de desarrollo de **FocusScan** (Ford Focus Europa Mk2.5 2010 — transmisión automática **4F27E** en Linux Ubuntu y SteamOS / Steam Deck).

---

## 1. Objetivo del proyecto

Aplicación de escritorio Linux offline y open source para:
- Capturar telemetría OBD2/UDS (Ford HS-CAN 11-bit 500 kbps) a la máxima frecuencia real que soporte el adaptador Bluetooth (ELM327 v1.5 / STN / Vgate vLinker).
- Investigar fallas intermitentes de la transmisión **4F27E** (golpes al cambiar, patinamiento/anomalía en 3.ª, pérdida de 4.ª que se recupera tras ciclo de encendido).
- Marcar fallas al instante (botón táctil, tecla `Espacio` o gamepad) y capturar **snapshots de DTCs** (Modo `03`, Modo `07` y UDS `19 02 FF` en PCM `7E0` y TCM `7E1`) **antes de apagar el motor**.
- Persistir sesiones de forma segura ante cortes de energía en **SQLite (modo WAL)** y compactar/exportar a **Apache Parquet**.
- Analizar recorridos post-sesión para correlacionar `RPM/VSS`, marcha comandada (`2211B3`), TFT y DTCs.

---

## 2. Stack técnico y entorno

- **SO objetivo:** Linux (Ubuntu Desktop y SteamOS / Steam Deck `1280x800` con sistema de archivos raíz inmutable).
- **Python:** 3.11+ gestionado exclusivamente con **`uv`** en espacio de usuario (sin `sudo`, sin instalar paquetes del sistema raíz).
- **GUI:** `PySide6` (Qt 6) + `pyqtgraph` (modo oscuro de alto contraste, controles táctiles grandes).
- **Bluetooth (BlueZ):**
  - BLE mediante `bleak`.
  - Bluetooth Clásico SPP/RFCOMM mediante `socket.AF_BLUETOOTH` (`BTPROTO_RFCOMM`) y soporte para `/dev/rfcomm*` vía `pyserial`.
  - Simulador determinista `MockElm327Transport` para desarrollo y pruebas automatizadas sin hardware.
- **Almacenamiento:** `sqlite3` (biblioteca estándar, `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL`) + `pyarrow` para exportación a Apache Parquet.
- **Configuración de PIDs/DIDs:** `config/pids_focus_4f27e.toml` leído con `tomllib` (stdlib).
- **Calidad y pruebas:** `pytest`, `pytest-asyncio`, `pytest-qt`, `ruff`.

---

## 3. Estructura de directorios

```text
.
├── AGENTS.md
├── README.md
├── pyproject.toml
├── uv.lock
├── config/
│   └── pids_focus_4f27e.toml          # PIDs OBD2 y DIDs Ford 4F27E configurables
├── doc/                               # Documentación técnica, guía de usuario y doc/ROADMAP.md
├── src/
│   ├── main.py                        # Punto de entrada CLI / GUI
│   ├── config.py                      # Carga de TOML, rutas XDG y perfiles
│   ├── models.py                      # Dataclasses compartidas (Sample, Event, DtcRecord, SessionMeta)
│   ├── transport/                     # Capa Bluetooth desacoplada (BLE, RFCOMM, Mock 4F27E)
│   ├── obd/                           # ELM327/STN, HS-CAN, ISO-TP, autodetección PCM/TCM, scheduler, DTCs
│   ├── storage/                       # SQLite WAL con writer batch en worker + exportador Parquet
│   ├── analysis/                      # Motor de análisis post-recorrido (patinamiento 3.ª / pérdida 4.ª)
│   └── ui/                            # GUI PySide6 + pyqtgraph (Ubuntu + Steam Deck 1280x800)
└── tests/
    ├── unit/                          # Pruebas unitarias por módulo
    └── integration/                   # Pruebas end-to-end con MockElm327Transport y SQLite/Parquet
```

---

## 4. Restricciones negativas (ESTRICTAS — nunca violar)

1. **PROHIBIDO CSV:** Nunca usar CSV como formato de almacenamiento, logging ni exportación principal de sesiones. Toda persistencia en vivo usa **SQLite WAL** y la exportación analítica usa **Apache Parquet**.
2. **NO bloquear el hilo principal de Qt:** Ninguna operación de I/O Bluetooth, inicialización ELM327, sondeo OBD2, escritura SQLite ni exportación Parquet puede ejecutarse en el hilo de UI de PySide6.
3. **NO asumir permisos `root`/`sudo` ni rutas Windows:**
   - Prohibido hardcodear puertos `COM*` de Windows.
   - Prohibido requerir `sudo`, escribir fuera del espacio de usuario (`$HOME`, XDG) o depender de modificaciones al rootfs inmutable de SteamOS.
4. **NO usar dependencias privadas o propietarias:** Todo el stack debe ser open source y funcionar 100% offline en Linux.
5. **NO perder datos ante cortes de energía:** SQLite debe abrirse siempre con `journal_mode=WAL` y `synchronous=NORMAL`, escribiendo en transacciones por lotes en un hilo/worker dedicado y ejecutando flush inmediato ante eventos de falla y snapshots DTC.
6. **NO avanzar de hito sin pruebas en verde:** Cada hito se valida ejecutando `uv run pytest` (incluyendo pruebas de integración con el simulador Mock ELM327/4F27E).

---

## 5. Convenciones de código y diseño

- **Tipado estático:** Usar anotaciones de tipo modernas de Python 3.11+ (`list[...]`, `X | None`, `Protocol`, `dataclass(slots=True)`).
- **Timestamps duales:** Toda muestra, evento y snapshot DTC guarda simultáneamente:
  - `ts_mono_ms: int` (reloj monotónico en milisegundos, inmune a saltos NTP/sistema).
  - `ts_utc_ms: int` (epoch UTC en milisegundos para correlación externa).
- **Protocolo Ford HS-CAN (`ATSP6`):**
  - Secuencia base: `ATE0`, `ATL0`, `ATS1`, `ATH0`, `ATSP6`.
  - Autodetección obligatoria entre TCM (`7E1`/`7E9`) y PCM (`7E0`/`7E8`) para DIDs de transmisión.
  - Fallback de TFT: `221674` → `221E1C` con calibración configurable °C/°F en `pids_focus_4f27e.toml`.
  - Lectura de DTCs en inicio de sesión, cierre de sesión y botón de falla: Modo `03`, Modo `07` y UDS `19 02 FF` en ambos módulos (`7E0` y `7E1`).
- **Rutas en espacio de usuario (XDG):**
  - Datos/sesiones: `$XDG_DATA_HOME/focusscan` (por defecto `~/.local/share/focusscan`).
  - Configuración de usuario: `$XDG_CONFIG_HOME/focusscan` (por defecto `~/.config/focusscan`).
- **Estilo:** Formateo y linting con `ruff` (longitud de línea 100 caracteres). Mensajes de UI en español claro y alto contraste; identificadores de código en inglés.

---

## 6. Comandos de ejecución y pruebas

> Nota: Los comandos `uv run ...` estarán activos a partir del inicio del **Hito 1** cuando se inicialice `pyproject.toml`.

### Instalación y entorno (sin `sudo`)
```bash
uv sync --all-extras
```

### Ejecución de la aplicación
```bash
# Modo normal (GUI)
uv run focusscan

# Modo desarrollo con simulador Mock 4F27E (sin adaptador Bluetooth)
uv run focusscan --mock --scenario slip_3_loss_4

# Modo pantalla optimizada para Steam Deck (1280x800)
uv run focusscan --steamdeck
```

### Pruebas automatizadas
```bash
# Ejecutar toda la suite (unitarias + integración con Mock ELM327)
uv run pytest

# Ejecutar con salida detallada
uv run pytest -v

# Pruebas GUI en entornos Linux sin monitor físico (CI / headless)
QT_QPA_PLATFORM=offscreen uv run pytest

# Solo pruebas de un hito o módulo
uv run pytest tests/unit/test_storage.py
uv run pytest tests/integration/
```

### Linting y formato
```bash
uv run ruff check src tests
uv run ruff format --check src tests
```

---

## 7. Flujo de seguimiento por hitos

1. Consultar `doc/ROADMAP.md` antes de iniciar cualquier tarea para confirmar el hito activo y los criterios de aceptación.
2. Implementar los módulos del hito respetando la separación estricta entre `transport`, `obd`, `storage`, `analysis` y `ui`.
3. Escribir pruebas unitarias y de integración que ejerciten los flujos clave con `MockElm327Transport`.
4. Verificar `uv run pytest` y `uv run ruff check src tests` en verde.
5. Marcar los checkboxes correspondientes en `doc/ROADMAP.md` únicamente después de verificar que las pruebas pasan.
