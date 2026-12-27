# Documentación de FocusScan

Índice central de la documentación técnica y de usuario de **FocusScan** (diagnóstico y telemetría en tiempo real para la transmisión automática **4F27E** de **Ford Focus Europa Mk2.5 2010** en Linux Ubuntu y SteamOS / Steam Deck).

| Documento | Contenido |
| :--- | :--- |
| [GUIA_USUARIO.md](GUIA_USUARIO.md) | Instalación con `uv` (Ubuntu y Steam Deck), emparejamiento Bluetooth BLE/RFCOMM sin `sudo`, uso en ruta, lectura de DTCs 4F27E y análisis post-recorrido. |
| [ARQUITECTURA.md](ARQUITECTURA.md) | Diseño modular (`transport`, `obd`, `storage`, `analysis`, `ui`), modelo de concurrencia no bloqueante, esquema SQLite WAL y exportación Apache Parquet. |
| [PROTOCOLO_FORD_4F27E.md](PROTOCOLO_FORD_4F27E.md) | Detalles HS-CAN (`ATSP6`), autodetección PCM/TCM, catálogo de PIDs/DIDs, fallback TFT `221674 → 221E1C`, lectura multi-protocolo de DTCs y diagnóstico 3.ª/4.ª. |
| [DESARROLLO_Y_PRUEBAS.md](DESARROLLO_Y_PRUEBAS.md) | Flujo de desarrollo con `uv`, ejecución de pruebas `pytest`/`pytest-qt`, `ruff`, simulador Mock 4F27E y personalización de `pids_focus_4f27e.toml`. |
| [ROADMAP.md](ROADMAP.md) | Seguimiento verificable por hitos (Hitos 1–5 completados, incluida validación en vehículo real `5M5P-14C337-EA`). |

> Nota: `README.md` y `AGENTS.md` permanecen en la raíz del repositorio por convención estándar de GitHub y carga automática de contexto de agente.
