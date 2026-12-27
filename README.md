# FocusScan — Diagnóstico y Telemetría 4F27E (Ford Focus Mk2.5 2010)

Aplicación de escritorio open source y 100% offline para Linux (**Ubuntu** y **SteamOS / Steam Deck `1280x800`**) orientada al diagnóstico en tiempo real y análisis post-recorrido de la transmisión automática **4F27E** mediante adaptadores OBD2 Bluetooth (ELM327 v1.5 / STN / Vgate vLinker).

## Características implementadas (Hitos 1–4 completos)

- **Entorno en espacio de usuario (`uv`):** sin `sudo` ni modificaciones al sistema raíz inmutable de SteamOS.
- **Transporte Bluetooth desacoplado (`src/transport`):** BLE (`bleak`), Bluetooth Clásico SPP/RFCOMM (`socket.AF_BLUETOOTH` y `/dev/rfcomm*`) y simulador determinista `MockElm327Transport` con escenario de patinamiento en 3.ª y pérdida de 4.ª (`P0733`/`P0734`/`P0750`).
- **Motor OBD2 / UDS Ford HS-CAN (`src/obd`):** `ATSP6`, ensamblador ISO-TP multi-frame, autodetección TCM (`7E1`) vs PCM (`7E0` con fallback automático funcional `7DF`), optimización de Hz con sufijo de 1 trama esperada (`010C1`/`2211B31`), fallback automático TFT (`221674 -> 221E1C`), perfil de carretera verificado en vehículo real (`5M5P-14C337-EA`: `TSS`, `OSS`, `TCS`, `TFTV`, `PRNDL`, `EPC`, `VPWR` y metadatos ocultos TCM) e interrupción atómica de DTCs (Modo `03`, `07`, `0A`, UDS `19 02 FF/8F` y Ford KWP `18 00 FF 00`).
- **Persistencia segura ante cortes de energía (`src/storage`):** SQLite en modo **WAL** (`journal_mode=WAL`, `synchronous=NORMAL`) con batching en hilo dedicado, flush inmediato en eventos/DTCs y exportación a **Apache Parquet** (`pyarrow`). **Sin CSV.**
- **Interfaz PySide6 + `pyqtgraph` (`src/ui`):** modo oscuro de alto contraste optimizado para pantalla táctil `1280x800` y escritorio, botón gigante **"MARCAR FALLA + SNAPSHOT DTC"** (táctil, `Espacio` y gamepad Linux `/dev/input/js*`), KPIs grandes y gráficas en tiempo real no bloqueantes.
- **Análisis post-recorrido (`src/analysis` + `AnalysisView`):** carga sesiones desde SQLite WAL o Apache Parquet, dibuja bandas nominales `RPM/VSS` de la 4F27E, detecta automáticamente patinamiento en 3.ª y pérdida/rechazo de 4.ª correlacionados con TFT y DTCs, centra las gráficas en ±15 s al hacer clic y exporta reportes JSON/Markdown + ventanas de falla en Parquet.

## Instalación y ejecución (Ubuntu / Steam Deck)

Requiere Python 3.11+ y [`uv`](https://docs.astral.sh/uv/) en espacio de usuario:

```bash
git clone https://github.com/stingerx666/focusscan.git
cd focusscan
uv sync --all-extras
```

### Lanzar la aplicación
```bash
# Modo normal (GUI — recuerda el último adaptador Bluetooth y perfil usados)
uv run focusscan

# Conectar automáticamente por Bluetooth Clásico RFCOMM (MAC) o BLE
uv run focusscan --rfcomm 13:E0:2F:8D:47:B8
uv run focusscan --ble D2:E0:2F:8D:47:B8

# Modo simulación 4F27E en Steam Deck (1280x800) sin adaptador físico
uv run focusscan --mock --scenario slip_3_loss_4 --steamdeck
```

### Pruebas automatizadas y calidad
```bash
QT_QPA_PLATFORM=offscreen uv run pytest -v
uv run ruff check src tests
uv run ruff format --check src tests
```

## Documentación (`doc/`)

Toda la documentación detallada del proyecto vive en [`doc/`](doc/README.md):
- [Guía de usuario y pruebas en ruta (Ubuntu / Steam Deck)](doc/GUIA_USUARIO.md)
- [Arquitectura y almacenamiento SQLite WAL / Parquet](doc/ARQUITECTURA.md)
- [Protocolo Ford HS-CAN, DTCs y diagnóstico 4F27E](doc/PROTOCOLO_FORD_4F27E.md)
- [Desarrollo, simulador Mock y pruebas](doc/DESARROLLO_Y_PRUEBAS.md)
- [Roadmap de hitos](doc/ROADMAP.md) y [convenciones del proyecto](AGENTS.md)
