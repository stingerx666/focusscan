# FocusScan — Diagnóstico y Telemetría 4F27E (Ford Focus Mk2.5 2010)

Aplicación de escritorio open source y offline para Linux (**Ubuntu** y **SteamOS / Steam Deck `1280x800`**) orientada al diagnóstico en tiempo real de la transmisión automática **4F27E** mediante adaptadores OBD2 Bluetooth (ELM327 v1.5 / STN / Vgate vLinker).

## Características principales (en desarrollo por hitos)

- **Entorno en espacio de usuario (`uv`):** sin `sudo` ni modificaciones al sistema raíz inmutable de SteamOS.
- **Transporte Bluetooth desacoplado (`src/transport`):** BLE (`bleak`), Bluetooth Clásico SPP/RFCOMM (`socket.AF_BLUETOOTH` y `/dev/rfcomm*`) y simulador determinista `MockElm327Transport` con escenario de patinamiento en 3.ª y pérdida de 4.ª (`P0733`/`P0734`/`P0750`).
- **Catálogo configurable (`config/pids_focus_4f27e.toml`):** PIDs estándar (`010C`, `010D`, `0111`, `0104`, `0105`), DIDs Ford (`2211B3`, `221674` con fallback `221E1C`) y DIDs extendidos (`TSS`, `OSS`, `EPC`, `SSA`–`SSE`).
- **Persistencia segura ante cortes de energía (`src/storage`):** SQLite en modo **WAL** (`journal_mode=WAL`, `synchronous=NORMAL`) con batching en hilo dedicado, flush inmediato en eventos/DTCs y exportación a **Apache Parquet** (`pyarrow`). **Sin CSV.**

## Instalación y pruebas locales (Ubuntu / Steam Deck)

Requiere Python 3.11+ y [`uv`](https://docs.astral.sh/uv/) instalados en espacio de usuario:

```bash
git clone https://github.com/stingerx666/focusscan.git
cd focusscan
uv sync --all-extras
uv run pytest -v
```

### Linting y CLI de prueba
```bash
uv run ruff check src tests
uv run focusscan --mock --scenario slip_3_loss_4
```

## Seguimiento del proyecto

Consulta [ROADMAP.md](ROADMAP.md) para el estado por hitos y [AGENTS.md](AGENTS.md) para convenciones y restricciones técnicas.
