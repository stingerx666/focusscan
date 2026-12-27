# Guía de Usuario y Pruebas en Ruta — FocusScan

Guía práctica para instalar, emparejar tu adaptador Bluetooth OBD2 y ejecutar diagnósticos de la transmisión **4F27E** en **Ubuntu Desktop** o **SteamOS / Steam Deck (`1280x800`)** sin requerir `sudo`.

---

## 1. Instalación en espacio de usuario (Ubuntu y Steam Deck)

### Requisitos previos
- Linux con BlueZ activo (incluido por defecto en Ubuntu y SteamOS).
- [`uv`](https://docs.astral.sh/uv/) instalado en espacio de usuario (no modifica el rootfs inmutable de SteamOS):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### Clonar e instalar dependencias
```bash
git clone https://github.com/stingerx666/focusscan.git
cd focusscan
uv sync --all-extras
```

---

## 2. Cómo ejecutar la aplicación

```bash
# Modo normal con adaptador Bluetooth real (recuerda el último transporte, MAC y perfil)
uv run focusscan

# Conectar automáticamente por Bluetooth Clásico RFCOMM (MAC) o BLE
uv run focusscan --rfcomm 13:E0:2F:8D:47:B8
uv run focusscan --ble D2:E0:2F:8D:47:B8

# Modo optimizado táctil para Steam Deck (1280x800)
uv run focusscan --steamdeck

# Modo demo con simulador Mock 4F27E (sin adaptador físico)
uv run focusscan --mock --scenario slip_3_loss_4 --steamdeck

# Usar un archivo TOML personalizado de PIDs/DIDs
uv run focusscan --config ~/.config/focusscan/pids_focus_4f27e.toml
```

---

## 3. Conexión Bluetooth en Linux (sin `sudo`)

FocusScan soporta tres modos de transporte físicos y el simulador integrado:

### Opción A — Bluetooth BLE (`vLinker FD+`, `vLinker MC+`, `IOS-Vlink`, `ELM327 BLE`)
1. Activa Bluetooth en Ubuntu o SteamOS (no hace falta emparejar por serial).
2. En FocusScan selecciona **Bluetooth BLE (BlueZ)** y pulsa **Escanear BLE** (o inicia con `--ble <DIR>`).
3. Elige tu adaptador en la lista y pulsa **Conectar**.

### Opción B — Bluetooth Clásico SPP/RFCOMM directo por MAC (`Android-Vlink`, sin `rfcomm bind`)
1. Empareja el adaptador ELM327 / Vgate una sola vez desde la configuración Bluetooth de Ubuntu/SteamOS (o con `bluetoothctl pair <MAC>` y `bluetoothctl trust <MAC>`).
2. Selecciona **RFCOMM Clásico (MAC)**, escribe la dirección MAC (ej. `13:E0:2F:8D:47:B8`) y pulsa **Conectar** (o usa `uv run focusscan --rfcomm <MAC>`).
   - FocusScan abre un socket `AF_BLUETOOTH` (`BTPROTO_RFCOMM`, canal 1) directamente en espacio de usuario y guarda automáticamente tu última MAC, transporte y perfil en `~/.config/focusscan/ui_state.json`.

> **Nota sobre Ubuntu / BlueZ ("Desconectado" en ajustes del sistema):** es completamente normal que un adaptador Bluetooth Clásico SPP como `Android-Vlink` aparezca como *Desconectado* en el panel Bluetooth de Ubuntu después de emparejarlo. BlueZ no mantiene puertos seriales SPP abiertos en segundo plano; el estado pasará a **Conectado** en cuanto pulses **Conectar** dentro de FocusScan. Los adaptadores dual-mode Vgate también exponen una interfaz BLE (`IOS-Vlink`) utilizable con la Opción A.

### Opción C — Dispositivo serial Linux (`/dev/rfcomm0`)
Si ya tienes enlazado `/dev/rfcomm0` en el sistema, selecciona **Serial /dev/rfcomm\***, pulsa **Refrescar** y luego **Conectar**.

---

## 4. Procedimiento recomendado para prueba en ruta (falla 3.ª / 4.ª)

> **Importante:** Para investigar una pérdida de 4.ª que se recupera al apagar y encender el auto, es fundamental capturar los DTCs **antes de girar la llave a OFF**.

1. **Con el motor encendido (estacionado):**
   - Conecta el adaptador y pulsa **Leer DTCs 4F27E** en el panel derecho para registrar si ya existe algún código pendiente/almacenado antes de salir.
2. **Al iniciar la prueba de manejo:**
   - Selecciona **`Carretera 4F27E Total (TSS/OSS/TCS/Ocultos)`** para grabar además velocidad de turbina (`TSS`), salida (`OSS`), deslizamiento del convertidor (`TCS`), voltaje `TFTV`, selector real `PRNDL`, `VPWR` del TCM y presión `EPC`; o elige **`Diagnóstico 3.ª/4.ª (Máx. Hz)`** si prefieres la máxima frecuencia posible solo en las señales principales.
   - Pulsa **Grabar**. FocusScan inicializará `ATSP6`, autodetectará si el PCM responde en `7E0` o `7DF` y si la transmisión reside en **TCM (`7E1`)** o **PCM (`7E0`)**, seleccionará `221674` o fallback `221E1C` para TFT, capturará los metadatos ocultos del TCM y leerá DTCs iniciales.
3. **En el instante exacto de un golpe, patinamiento en 3.ª o pérdida de 4.ª:**
   - Toca el botón rojo gigante **MARCAR FALLA + SNAPSHOT DTC**, presiona la tecla **`Espacio`** o pulsa un botón frontal/gatillo del **gamepad / Steam Deck** (`A`, `X`, `LB`, `RB`).
   - La app inserta un marcador vertical rojo en las 3 gráficas, pausa brevemente el sondeo, lee Modo `03`, `07`, `0A`, UDS `19 02 FF`/`8F` y Ford KWP `18 00 FF 00` en `7E1` y `7E0`, guarda todo de inmediato en SQLite WAL y reanuda la telemetría.
4. **Antes de apagar el motor:**
   - Pulsa **Detener**. FocusScan captura automáticamente un último snapshot de DTCs de cierre y hace checkpoint del WAL.
   - Si deseas respaldar la sesión en formato analítico, pulsa **Parquet** (genera archivos `*_samples.parquet`, `*_events.parquet` y `*_dtcs.parquet` en `~/.local/share/focusscan/exports/`).

---

## 5. Análisis Post-Recorrido

1. Abre la pestaña **Análisis Post-Recorrido**.
2. Elige tu grabación en el selector superior y pulsa **Analizar SQLite** (o pulsa **Abrir Parquet...** para cargar una sesión exportada).
3. Observa las 3 gráficas sincronizadas:
   - **Panel superior:** RPM reales (eje izquierdo, cian), VSS en km/h (eje derecho, verde) y marcas de cambio de marcha (`1.ª`–`4.ª`).
   - **Panel medio:** Relación `RPM/VSS`, bandas sombreadas nominales por marcha de la 4F27E y posición de mariposa `TPS (%)`.
   - **Panel inferior:** Evolución térmica `TFT` y `ECT`.
4. Haz clic en cualquier fila de **Hallazgos y DTCs (clic ±15 s)** para centrar automáticamente las 3 gráficas en la ventana exacta del evento y leer el detalle diagnóstico.
5. Pulsa **Exportar Reporte** para generar:
   - `session_<id>_report.md` (resumen legible en Markdown)
   - `session_<id>_report.json` (datos estructurados)
   - `session_<id>_fault_windows.parquet` (recorte de muestras ±15 s alrededor de cada falla)

---

## 6. Calibración rápida de TFT y solución de problemas

- **Unidad y offset de TFT:** en la pestaña *Telemetría en Vivo* puedes alternar entre `°C` y `°F` o ajustar un offset fino al instante. Para guardar cambios permanentes, copia `config/pids_focus_4f27e.toml` a `~/.config/focusscan/pids_focus_4f27e.toml` y edita `[calibration.tft]` o `[vehicle]`.
- **Registros ante fallos:** si la aplicación llegara a cerrarse inesperadamente, consulta la traza guardada automáticamente en `~/.local/share/focusscan/crash.log`.
- **Steam Deck / Wayland:** si ejecutas desde consola sin sesión gráfica (CI o SSH), usa `QT_QPA_PLATFORM=offscreen`.
