# Guía de Desarrollo, Simulador y Pruebas — FocusScan

Guía técnica para desarrollar, depurar, personalizar PIDs/DIDs y validar cambios en **FocusScan**.

---

## 1. Entorno de desarrollo (`uv`)

Todo el proyecto utiliza Python 3.11+ y dependencias open source 100% offline gestionadas con `uv`:

```bash
# Instalar o actualizar dependencias (incluyendo pytest, pytest-qt, pytest-asyncio, ruff)
uv sync --all-extras
```

### Comandos de validación obligatorios
```bash
# Suite completa (unitarias + integración + GUI pytest-qt en modo headless)
QT_QPA_PLATFORM=offscreen uv run pytest -v

# Linting y verificación de formato (longitud de línea 100)
uv run ruff check src tests
uv run ruff format --check src tests
```

---

## 2. Uso del simulador `MockElm327Transport`

`src/transport/mock_elm327.py` emula un adaptador ELM327 v1.5 / STN y la dinámica física de una transmisión Ford **4F27E** sin hardware físico.

### Opciones configurables (`MockScenarioConfig`)
- `scenario`:
  - `"slip_3_loss_4"`: recorrido 1.ª → 2.ª → 3.ª normal → patinamiento en 3.ª (`t=20–28s`, `P0733` pendiente) → pérdida de 4.ª (`t>=28s`, `P0733`/`P0734`/`P0750` en `03`/`07`/`0A`/`1902FF`). En modo interactivo (`manual_clock=False`) cicla cada 48 s con deceleración realista.
  - `"normal"`: conducción sana 1.ª → 2.ª → 3.ª → 4.ª sin anomalías ni DTCs (usado para validar cero falsos positivos).
- `trans_ecu`: `"7E1"` (TCM dedicado) o `"7E0"` (control de transmisión integrado en PCM).
- `tft_mode`: `"primary"` (`221674` activo) o `"fallback_only"` (`221674` responde `7F 22 31` y `221E1C` responde normalmente).
- `dtc_protocol`: `"uds"` (`19 02 FF`), `"uds_8f_only"` (`19 02 FF` responde NRC `12`, cae a `19 02 8F`) o `"kwp_1800_only"` (rechaza UDS `19` con NRC `11`, cae a Ford KWP `18 00 FF 00`).
- `pcm_functional_only`: `True` reproduce el comportamiento real del Ford Focus Mk2.5 (2010) donde el PCM físico `7E0` rechaza Modo `01`/`03`/`07` con `7F xx 11` y responde únicamente por direccionamiento funcional `7DF`. El simulador también acepta sufijos de 1 trama esperada (`010C1`, `2211B31`).
- `manual_clock`: `True` en pruebas automatizadas deterministas (`set_time()` / `advance_time()`).

---

## 3. Personalización de PIDs/DIDs (`config/pids_focus_4f27e.toml`)

El archivo `config/pids_focus_4f27e.toml` controla todos los comandos OBD2/Ford y la geometría del vehículo. Para personalizarlo sin modificar el repositorio, cópialo a:

```bash
mkdir -p ~/.config/focusscan
cp config/pids_focus_4f27e.toml ~/.config/focusscan/pids_focus_4f27e.toml
```

FocusScan prioriza automáticamente `~/.config/focusscan/pids_focus_4f27e.toml` sobre el archivo por defecto del repositorio.

### Ajustes comunes por vehículo
- **Relación final y circunferencia de neumático (`[vehicle]`):** actualiza `tire_circumference_m` y `final_drive_ratio` para afinar las bandas nominales `RPM/VSS` del detector 3.ª/4.ª.
- **Codificación de marcha `2211B3` (`[signals.gear_cmd]`):** cambia `scale = 0.5` a `scale = 1.0` si tu estrategia PCM/TCM reporta `1..4` directo en vez de `2, 4, 6, 8`.
- **Escala de TFT (`[calibration.tft]`):** ajusta `output_unit` (`"C"` o `"F"`), `scale` y `offset_c`.

---

## 4. Convenciones y restricciones estrictas

Consulta [AGENTS.md](../AGENTS.md) para el listado completo. En resumen:
1. **Nunca usar CSV** (solo SQLite WAL en vivo y Apache Parquet para exportación).
2. **Nunca bloquear el hilo principal de Qt** con Bluetooth, OBD2, SQLite o PyArrow.
3. **Nunca requerir `sudo` ni hardcodear puertos `COM*`** de Windows.
4. **Conectar botones Qt de forma segura:** usar señal-a-señal (`btn.clicked.connect(self.my_signal)`) o slots que ignoren el parámetro `bool` de `clicked`, nunca `btn.clicked.connect(self.my_zero_arg_signal.emit)`.
5. **Toda modificación debe pasar `QT_QPA_PLATFORM=offscreen uv run pytest` y `uv run ruff check src tests`.**
