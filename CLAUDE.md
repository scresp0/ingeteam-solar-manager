# solar-manager — contexto para Claude Code

Reglas generales:
- piensa antes de codificar
- expón tus suposiciones. pregunta cuando no estés seguro. nunca adivines.

- simplicidad primero
escribe el código mínimo que resuelva el problema.
sin abstracciones que nadie pidió.

- cambios quirúrgicos
no toques código no relacionado con la solicitud.
cada línea cambiada debe rastrearse hasta lo que se pidió.

- ejecución orientada a metas
convierte instrucciones vagas en criterios de éxito verificables
antes de escribir una sola línea.

## Documento de diseño de referencia
`ARCHITECTURE.md` (raíz del repo) es el documento de diseño de referencia del proyecto: módulos, decisiones del sistema con sus fórmulas, referencia de `config.yaml`, integración con el inversor, gotchas e infraestructura. Debe actualizarse tras cualquier cambio estructural (nuevo módulo o job, cambio de algoritmo o de fórmulas, nuevos parámetros de config, cambios en la integración MODBUS/Playwright). No dupliques aquí su contenido: este fichero es el contexto operativo, aquel es la descripción de la arquitectura.

## Objetivo del proyecto
Sistema automatizado de gestión de carga de baterías fotovoltaicas domésticas.
En cada tramo valle (00:00–08:00 de un laborable, o el día entero si es valle) decide si
usar la batería, bloquear su descarga o cargarla desde la red, según el SOC actual y la
previsión solar de varios días (v2.00).

**Objetivos por orden de prioridad:**
1. Minimizar consumo de energía de red
2. Minimizar ciclos de carga/descarga de la batería

## Hardware
- **Inversor:** Ingeteam INGECON SUN STORAGE 1PLAY TL-M
- **IP inversor:** `10.172.24.42` (MODBUS TCP puerto 502)
- **Servidor producción:** Mac Studio (`macstudio.metafrase.net`), macOS, Apple Silicon (arm64), Docker. El repo de trabajo **es** el de producción (`~/contenedores/solar-manager`): no hay `git pull` que hacer, se despliega con `make build && make up` (reinicia el servicio — evitar hacerlo cerca de las 23:55 o de las horas de `schedule_recheck_at`).
- **El Intel N150 (Manjaro) ya no es producción** (nov 2026). Lo que en este fichero hable de rutas Linux del host (`/home/scresp0/...`) se refiere a esa máquina antigua.

## Stack
- Python + FastAPI + APScheduler
- pymodbus (lectura MODBUS TCP)
- Playwright/Chromium (lectura y escritura en la web Vue.js del inversor)
- Solcast API (previsión solar)
- InfluxDB 2.7 (series temporales)
- SMTP (notificaciones email HTML)
- Docker Compose

## Estructura de módulos
```
app/
├── version.py       # fuente de verdad del número de versión — editar solo aquí (formato MAYOR.MM: v2.02, no v2.2)
├── main.py          # orquestación del ciclo nocturno (run + run_recheck)
├── scheduler.py     # APScheduler — lanza run a las 23:55 y run_recheck en cada schedule_recheck_at (02:30) y schedule_recheck_valley_at (16:00, solo días valle); backup_watch cada hora; reschedule() reprograma tras recargar config
├── decision.py      # algoritmo decide (v2.00): tramo valle, horizonte de varios días
├── solcast.py       # cliente Solcast API
├── inverter.py      # lector MODBUS TCP
├── automation.py    # Playwright — lee y configura web del inversor (6.3.1/6.3.2)
├── logger_reader.py # lee datalogger HTTP del inversor
├── storage.py       # escribe en InfluxDB
├── notifier.py      # email HTML con resultado del ciclo
├── backup_watch.py  # vigila el backup a la NAS (servicio `backup`): log [BACKUP] + email si falla o se para
└── web/             # frontend multi-tab (SSE, dark mode)
```

La versión se muestra en el log de arranque, en el header de la web (`/`) y en `/api/version`.

## Configuración
- `config.yaml` — parámetros no sensibles (gitignored el real, hay `config.example.yaml`)
- `.env` — credenciales (gitignored, hay `.env.example`)
- Parámetros clave: `min_soc_pct=35`, `max_soc_pct=100`, `risk_factor=0.7`, `safety_margin_kwh=1.0`

## Gotchas críticos — leer antes de tocar estos módulos

### MODBUS (inverter.py)
- Direccionamiento **base-0**: registro `30016` → dirección `15`
- Potencia batería: **positivo = descargando**, negativo = cargando
- **El mapa de registros vigente lo publica el propio inversor**: `GET http://<inversor>/inverter/map/1` (con las credenciales web) lista todos los registros del firmware en curso con su nombre, y su `loggermap` dice de qué dirección MODBUS sale cada campo del datalogger (`Pdc1`→30034, `Pdc2`→30037, `Pac`→30038, `PacGrid`→30052, `PacMeter`→30072). Consultarlo antes que el PDF de `docs/`, que es una revisión antigua con otro offset.
- **Antes de actualizar el firmware:** `python3 scripts/inverter_map.py save` guarda ese mapa en `docs/inverter-maps/`; después, `python3 scripts/inverter_map.py diff <antes.json>` lo compara con el inversor en vivo y marca (exit 1) cualquier cambio en los registros, campos SDO o etiquetas web que usa la app. Al añadir un registro MODBUS nuevo, añadirlo a `MODBUS_REGISTERS` del script.
- El `min_soc_pct` real se lee del inversor; el de `config.yaml` es fallback
- **La capacidad de la batería también la manda el inversor** (v1.94): holding **40132** «Capacidad Nominal (kWh)», escala ×10, sección web 1.2. `installation.battery_capacity_kwh` (y `BATTERY_CAPACITY_KWH`) es solo fallback si la lectura falla. Es un **parámetro que se configura**, no una medida del BMS: al cambiar módulos del stack hay que actualizarlo en el inversor (el 2026-10 se quitó un módulo de 3,5 kWh: 22,55 → 19,0; después se repuso, y el 2026-11-14 el inversor tenía **21,8 kWh**, que es el valor bueno). Helper `main._battery_capacity_kwh`, usado por la decisión y el controlador de corriente.
- **La programación horaria (6.3.1/6.3.2) se LEE por MODBUS pero NO se puede ESCRIBIR por MODBUS** — la escritura sigue siendo por Playwright. Desde v1.96 el ciclo lee el estado ANTES con `inverter.read_schedule_state` (bloque 40059–40134 en una sola lectura, ~0,3 s frente a ~25 s por web; `decode_schedule` aplica las mismas reglas que la lectura web; fallo → `None` → reescritura forzada). Está **empaquetada por bits** — no en los documentados del PDF, pero sí en `GET /inverter/map/1`: 40101 lleva los modos de Prog 1 de 6.3.1 (bits 5–6) y de 6.3.2 (bits 10–11, Prog 2 en 12–13) junto con otros campos ajenos; 40134 el de Prog 2 de 6.3.1 (bits 1–2); SOC Grid 1/2 de 6.3.1 en 40120/40064 (⚠️ 40125 es el «SOC Grid 1» de **6.2 UPS**, mismo texto); horas On/Off empaquetadas hora·256+minuto (6.3.1: 40118/40119 y 40062/40063; 6.3.2: 40121/40122 y 40065/40066). Comprobado escribiendo SOC 75 % por web y leyéndolo en 40120/40064. Hasta v1.95 se creía que no estaba en MODBUS: no figura en el PDF. `diag_automation` compara la lectura web con la MODBUS: tras un cambio de firmware, una discrepancia significa que el empaquetado ha cambiado. Battery Status (30022) indica el estado operativo actual, no la configuración.

### Playwright (automation.py)
- Vue.js reactivity: usar `type()` + `dispatch_event("input")` + `dispatch_event("change")`
- Hacer clic en **"Leer"** (btn-success) antes de modificar — habilita "Escribir" (btn-warning)
- Clic en "Escribir" vía JavaScript para superar estado `disabled`
- Secuencia de navegación exacta: Configuración → JS click `.inv-sett-top-cont` botón "Ajustes" → sección 6.3.1
- Flags obligatorios en Linux sin entorno gráfico: `--no-sandbox --disable-dev-shm-usage --disable-gpu --single-process`
- **Lectura de configuración por web** (desde v1.96 solo la usa `diag_automation`, para contrastarla con la de MODBUS): `read_inverter_schedule(cfg, profile=None)` navega a 6.3.1 y 6.3.2 en una sola sesión Playwright (un solo login), pulsa "Leer" en cada sección y extrae los valores de los selects/inputs via `input_value()`. Devuelve `ScheduleState(charge_active, charge_soc_pct, discharge_blocked, discharge_recognized)` o `None` si falla. Llama a `_read_current_values` al entrar en 6.3.2 para loguear todos los pares etiqueta=valor reales (útil para verificar que las etiquetas del perfil coinciden con el DOM del inversor).
- **Etiquetas por versión de firmware (`LabelProfile` / `FIRMWARE_PROFILES`):** la única etiqueta que cambia entre firmwares es la fila del SELECT "Programación Horaria N" de 6.3.1/6.3.2. `LabelProfile` modela esas 4 etiquetas; hay dos perfiles: `modo` (ABH1007AD, ABH1007AE y ABH1007AG → "Programación Horaria N: Modo", verificado en vivo; AE comprobado el 2026-10-03 y AG el 2026-10-21 con escrituras reales y restauración en 1.2, 6.3.1 y 6.3.2) y `legacy` (firmwares antiguos → "...: Carga de baterías desde la Red" / "...: Descarga de baterías", histórico sin verificar). `read_firmware_version(cfg)` lee el firmware del **menú Actualización, fila "Firmware"** (NO está en MODBUS — comprobado por escaneo ASCII de registros 0..2000). Al arrancar, `main._configure_firmware_profile` (hilo daemon) lee el firmware y llama a `configure_active_profile()`, que fija `_ACTIVE_PROFILE` vía `resolve_label_profile()` (firmware desconocido → perfil más reciente + WARNING para revisar y añadirlo a `FIRMWARE_PROFILES`). Las funciones web (`read_inverter_schedule`/`set_charge_schedule`/`set_discharge_schedule`) aceptan `profile=None` → usan el activo. Para soportar un firmware nuevo que renombre etiquetas: añadir un `LabelProfile` y su entrada en `FIRMWARE_PROFILES`.
- **Escritura verificada (v2.12) — `write_verified(cfg, SectionWrite)`:** UNA función para las cuatro escrituras (6.3.1, 6.3.2, 1.2 corriente, 6.3 SOC Min). Cada escritura es un dato: sección + campos `WebField` (etiqueta, nº de aparición, valor, desplegable o casilla) y **en cada campo el registro MODBUS (`Reg`: dirección 4xxxx y bits si va empaquetado) donde lo guarda el inversor**. Rellena la web, pulsa Escribir, lee por MODBUS y compara campo a campo; si algo no cuadra, WARNING con lo enviado (`_capture_holding_writes`) y reintento con sesión nueva; si sigue, `AutomationError`. Motivo: el 2026-11-16 la web contestó `success` a una escritura de 6.3.1 que dejó SOC Grid 1 en 71 (solo cambió SOC Grid 2); la respuesta confirma lo enviado, no lo pretendido. Las `*_write` (`charge_schedule_write`…) construyen la descripción y las `set_*` son envoltorios. **Para añadir una escritura: una función `*_write` con su `Reg` por campo y su caso en `test_inverter_writes`**, que fija campo → registro sección a sección y lo contrasta con los lectores MODBUS. Si la web ya tiene los valores no pulsa Escribir. **v2.14:** antes de pulsar espera a que Escribir esté habilitado (Vue lo habilita al cambiar un campo; si no, la web no registró lo rellenado → `AutomationError`), y un error de la web en el 1.er intento (timeout incluido) se verifica por MODBUS y se reintenta igual que un campo que no cuadra (timeout del 2026-11-19 en 6.3.2). `write_verified` y `set_*` NO llevan `@_serialize_web` (solo `_web_write`): el lock no es reentrante. `decode_schedule` lee también SOC Grid 2 (`charge_soc_2_pct`) y `_needs_update` reescribe si difiere.
- **Fallo de lectura = excepción, nunca valor por defecto:** `_get_select_value_by_label` lanza `AutomationError` si la etiqueta no se encuentra o el valor está vacío. NO asume `SCHEDULE_DISABLED` ("0"): devolver "Desactivado" ante un fallo daba un estado falso pero plausible que el flujo de escritura condicionada interpretaba como "ya correcto" y omitía la reconfiguración (bug real tras el cambio de etiquetas del firmware: el select "...: Carga de baterías desde la Red" pasó a "...: Modo" → `input_value()` daba Timeout → el except lo tragaba → estado falso). `read_inverter_schedule` convierte la excepción en `None` → `main._needs_update` fuerza la reescritura (fail-safe). Etiquetas actuales de 6.3.1 **y** 6.3.2: `Programación Horaria N: Modo` (verificado por dump del DOM el 2026-07-11); el texto largo sobrevive solo en las filas `SOC Grid N`.
- **Flujo de escritura condicionada:** `main.py` llama a `inverter.read_schedule_state` (MODBUS, v1.96; antes `read_inverter_schedule` por web) antes de escribir. Solo lanza `set_charge_schedule` / `set_discharge_schedule` si el estado leído difiere de la decisión del algoritmo (o si es dry_run). El caché JSON (`/app/logs/inverter_schedule_state.json`) ya no condiciona ninguna escritura — solo se mantiene para diagnóstico.

### Solcast (solcast.py)
- `api_key` va como **parámetro de URL** (`?api_key=...`), no como Bearer token
- **Fallback a caché caducada (v1.100):** todo acceso pasa por `_get_raw` (caché vigente → API → caché caducada). Si la API falla se sirve la caché caducada con WARNING mientras tenga ≤ `forecast_hours − 24` h (cubre aún el día 1); si no, `SolcastError` → previsión 0 kWh como antes. Tras un fallo, 15 min sin reintentar si hay caducada que servir (el controlador pide el forecast cada tick).
- Todo error de `requests` sale como `SolcastError` — hasta v1.99 un `ReadTimeout` daba `UnboundLocalError` y abortaba el ciclo nocturno.

### ⚠️ El datalogger cambió de endpoint con el firmware del DSP ABH1006AC (logger_reader.py, v1.90)

El 2026-10-03 a las 21:40 el DSP se actualizó de ABH1006AB a ABH1006AC (junto con ABH1007AE) y el datalogger antiguo, `/inverter/log/{serial}/{fecha}`, **dejó de grabar**: los días nuevos responden 200 con `{"code": "error"}`. No estaba roto ni parado — el inversor graba ahora en el datalogger "SDO", `GET /inverter/sdodatalogger/read/{modbus_slave}/{YYYYMMDD}/0/-1`, que es el que usa su propia web (menú Logger). Reiniciar la tarjeta de comunicaciones no cambia nada (probado).

**Versión actual del DSP: ABH1006AD** (desde el 2026-10-21, junto con ABH1007AG). El DSP no se actualiza por separado: llega siempre con el firmware principal ABH1007xx. La app no lo usa; se ve en el campo `firmware` de cualquier respuesta de `POST /inverter/holding/read/1`, y el de menú Actualización → «Firmware» es el ABH1007. El paso a AD no cambió nada de lo que usa la app (`scripts/inverter_map.py diff`).

- **Síntoma:** dashboard con Producción / Consumo / Red a 0 W y 0 kWh, WARNING `Logger devolvió error: {'code': 'error'}` cada tick del controlador de corriente (que caía al fallback de consumo), y MODBUS perfectamente sano. `/api/today_solar` no miraba el `code` y devolvía `ok: true` con ceros.
- **`_fetch_records` consulta los dos endpoints y los une por hora** (`_merge_loggers`): los días anteriores siguen en el antiguo (ventana de 59 días), el 2026-10-03 está partido (antiguo hasta 21:40, SDO desde 21:45) y los nuevos solo en el SDO. El que no tiene el día contesta en unos bytes.
- **Otras claves:** el SDO usa ids de texto del mapa (`L-165` = FV 1, `L-660` = vatímetro externo…). `_SDO_FIELDS` los traduce a los nombres antiguos (`Pdc1`, `PacMeter`, `Sbatt`…). Una clave ausente lanza `LoggerReaderError` — nunca 0. La temperatura de la batería (`L-152` → `Tbatt`, v1.92) solo existe en el SDO: los días del datalogger antiguo no la tienen.
- **Agrupar por la hora del registro, nunca por su posición (v1.102):** `_merge_loggers` añade a cada registro su minuto del día (`MINUTE_KEY`, de la hora `HH:MM:SS`), y la noche, las franjas de 30 min, la ventana de `get_recent_house_power` y las barras de `/api/today_solar` lo usan. Antes, cualquier hueco desplazaba todo lo posterior. `_calculate_stats` lanza `LoggerReaderError` si un registro no trae la hora. Los tests construyen días con `[_rec()] * n`, que es el mismo dict repetido: usar el helper `_timed()`, que copia cada uno. Medido sobre 59 días: huecos de 1–8 min en 8 días y efecto despreciable; es protección para huecos largos. El cambio de hora de otoño no graba la hora repetida (1442 registros el 2026-10-25).
- **No trae `Pac` ni `EPvToGrid`.** El consumo de casa viene ya calculado (`Pload` = «Cargas Totales», el mismo valor que el registro 30079 y que la web del inversor) y `house_power_w` lo usa directamente; comparado en vivo con `Pac + PacMeter` coincide en pocos vatios, pero **solo se ha comprobado sin flujo de red**. `grid_exported_kwh` diario pasa a integrarse de `PacMeter`, como ya hacía el perfil de media hora.
- **Para investigar cualquier cambio futuro de la web del inversor:** su bundle `inverter.main.<versión>.js` contiene todas las rutas de la API, y `GET /inverter/map/1` el mapa de registros y de campos del logger. Mirar ahí antes de suponer que algo se ha roto.

### ⚠️ El consumo de la vivienda NO es `PacGrid + PacMeter` (logger_reader.py)

**Corregido en v1.80 (2026-08-22).** La fórmula `casa = PacGrid + PacMeter`, que se dio por verificada el 2026-08-17, resultó estar mal fundamentada: `PacGrid` y `PacMeter` son dos medidas redundantes del **mismo** flujo de red (una interna del inversor, otra del contador) con signos opuestos, así que `PacGrid + PacMeter ≈ 0` casi siempre — sea cual sea el consumo real de la casa. La fórmula solo "funcionaba" en el ejemplo original porque en aquel caso concreto `PacGrid` coincidía por casualidad con `Pac`; no se sostuvo al comprobarlo de nuevo con datos frescos.

La fórmula correcta usa `Pac` (salida AC real del inversor hacia la vivienda/red):

```
casa = Pac + PacMeter          (PacMeter: + importando, − exportando)
```

Verificado el 2026-08-22 contra el datalogger real en tres regímenes distintos:
- Sin flujo de red (justo entonces): `Pac` 332.9 W, `PacMeter` 1.2 W → casa **334 W** (≈ 337 W del monitor del inversor). Con la fórmula vieja salía **0 W** — así se detectó el fallo.
- Mediodía exportando (21-ago 13:01): `Pac` 4011.7 W, `PacMeter` −3744.9 W → casa **267 W**.
- Madrugada, batería cubriendo la casa (21-ago 00:00): `Pac` 347.4 W, `PacMeter` −0.5 W → casa **347 W** (≈ los 366.8 W que entregaba la batería esa hora).

Usar siempre el helper `logger_reader.house_power_w(record)`, que aplica la fórmula con suelo en 0 (cubre desincronizaciones puntuales entre las dos medidas).

- **Impacto:** el bug afectaba a `consumption_kwh`, `night_consumption_kwh` (`stats_diarias`) y `house_kwh` (`solar_media_hora`) desde que existen esos campos (v1.25/v1.73), además del tile "Consumo casa" del dashboard y `current_house_w`/`current_grid_w` en `/api/today_solar` — cualquier momento sin flujo de red significativo (la mayoría de las noches con batería sana, y buena parte del día) se contabilizaba como consumo **≈0**, sesgando a la baja `get_avg_night_consumption`/`get_avg_daily_consumption` y por tanto `decide_charge`.
- **Histórico recalculado el 2026-08-22**: se relanzó el backfill contra los ~59 días disponibles en el datalogger para sobrescribir `stats_diarias` y `solar_media_hora` con la fórmula corregida (reescribir un día ya presente es idempotente — mismo measurement + timestamp). Ver `scripts/recompute_daily_stats.py`.
- ⚠️ **Sigue pendiente**: `grid_exported_kwh` diario se calcula del contador `EPvToGrid`, que no cuadra con ∫`PacMeter` — probablemente mide "PV entregado a AC", no lo vertido a red. Los campos de media hora `grid_export_kwh` usan ∫`PacMeter`, que sí cuadra con el balance. Sin relación con el bug de arriba.

### InfluxDB (storage.py / logger_reader.py)
- **Caché de consultas de calibración (v1.100):** `_query(cfg, flux, cache=True)` reutiliza el resultado 1 h; lo usan los dinámicos, el perfil de consumo y la ventana productiva (el controlador las pedía cada minuto). `_write_points` vacía la caché. **No** usar `cache=True` en consultas que dependan del día en curso. Los dobles de `test_storage` aceptan y descartan el kwarg.
- Nunca leer el día actual del datalogger **para stats diarias** (datos incompletos) — siempre ayer o antes
- Leer el día actual del datalogger **sí está permitido** para visualización en tiempo real (`/api/today_solar`)
- Backfill incremental: consultar último timestamp almacenado antes de pedir más datos
- Timestamps: hora local española almacenada con designación UTC (decisión consciente por simplicidad)
- `ciclo_carga`: sin tags; timestamp = hora de ejecución UTC (~22-23h UTC)
- `stats_diarias`: tag `device_id`; timestamp = medianoche UTC del día de datos
- JOIN ciclo↔stats: solo el ciclo nocturno (23:45–07:45 locales), día = `hora local + 15 min` (v2.15, ver «Risk factor dinámico») — no requiere columna extra
- **`solar_media_hora` guarda el perfil real del día en franjas de 30 min** (48 puntos, `write_half_hour_stats`): `real_kwh` (producción), y desde **v1.73** `house_kwh` (consumo de la vivienda), `grid_import_kwh` y `grid_export_kwh`, y desde **v1.92** `battery_charge_kwh`, `battery_discharge_kwh` y `battery_temp_c`. La batería por franja existe para medir las pérdidas de cada camino por separado —red→batería en las franjas de carga de valle (`battery_charge / (grid_import − house)`), batería→casa de noche (`house / battery_discharge`)—, que el total diario de `stats_diarias` mezcla; la temperatura, para ver si en invierno la eficiencia cae con la batería fría. `battery_temp_c` se omite (no se escribe 0) en las franjas sin dato, es decir, en todos los días anteriores al datalogger SDO (2026-10-03). Comparten measurement con el forecast (`forecast_p50/p10/p90_kwh`) a propósito: mismo timestamp de franja, así que el cruce más útil —el excedente disponible para la batería, `real_kwh − house_kwh`— sale de una sola consulta sin JOIN en Python. El precio asumido es que el nombre `solar_media_hora` se queda corto. Añadir campos no rompe `_solar_history`: pivota y lee por nombre con `.get()`.
- **⚠️ El datalogger es una ventana RODANTE de ~59 días** (verificado por búsqueda binaria el 2026-08-17). Lo que no se copie a InfluxDB antes de que un día salga de esa ventana **se pierde para siempre** — por eso conviene capturar campos nuevos cuanto antes y por eso `MAX_BACKFILL_DAYS = 59` (coste medido del backfill completo: ~17 s y 54 MB por LAN, 2832 puntos).
- **Backfill automático de producción histórica** (`main.backfill_solar_history`): rellena los días incompletos en `solar_media_hora` desde el datalogger. Se ejecuta al arrancar (hilo daemon) y con job APScheduler a las 00:30. No toca `ciclo_carga` ni el día en curso.
  - **Detección del hueco:** `get_last_real_solar_date(cfg, field=...)` se consulta para **cada** campo y se arranca desde el más atrasado. Los campos se han ido añadiendo en momentos distintos, así que mirando solo `real_kwh` los días antiguos se darían por completos y los campos nuevos **no se rellenarían nunca** — hueco silencioso. Si algún campo no existe en ningún día, el backfill retrocede hasta `MAX_BACKFILL_DAYS`.
  - Reescribir un día ya presente es idempotente (mismo measurement + mismo timestamp → InfluxDB sobrescribe), así que ampliar campos o corregir el cálculo solo requiere volver a pasar el backfill.
  - ⚠️ La detección del hueco solo mira campos de `solar_media_hora`. Un campo nuevo en **`stats_diarias`** (p. ej. `battery_discharged_kwh`, v1.91) **no** dispara el backfill de los días ya presentes: hay que lanzar una vez `scripts/recompute_daily_stats.py`. `scripts/` no está en la imagen → montarlo: `docker compose run --rm --no-deps -v "$PWD/scripts:/app/scripts" solar-manager python -m scripts.recompute_daily_stats`.
- **Almacenamiento en bind mount**: en producción InfluxDB usa `./influxdb/data` y `./influxdb/config` (bind mounts, gitignoreados). El contenedor corre como uid 1000 — no hacer `chown` a otro usuario o arrancará con error de permisos. Para migrar entre máquinas: `tar czf influxdb-prod.tgz influxdb/` + `scp` + `tar xzf`.

### SMTP (notifier.py)
- Usar **hostname** (no IP) para que TLS funcione
- `verify_ssl: false` para relay interno
- El hostname del servidor se incluye en el asunto (`[solar-manager@host]`), en la cabecera HTML y en el pie (`solar-manager v<versión> @ host`, v1.105). Se obtiene con `_get_hostname()`: `HOST_HOSTNAME` env var (inyectada por Docker/Makefile) o `socket.gethostname()` como fallback.

### Docker
- `shm_size: '256mb'` en el servicio `solar-manager` — necesario para Chromium
- La imagen incluye la CLI `influx` (descargada en el Dockerfile según arquitectura: amd64/arm64) para el endpoint `GET /api/db/export`. El backup es **online** (no para el contenedor `influxdb`, no necesita el socket de Docker ni montar el data dir): el contenedor `solar-manager` habla con `influxdb:8086` por HTTP igual que el resto del código.
- Servicio `influxdb` con healthcheck; `solar-manager` depende de él
- Servicio `backup` (contenedor `solar-manager-backup`): backup diario de InfluxDB a la NAS. Ver "Backup diario a NAS por NFS"
- **Arranque recomendado: `make up`** (no `docker compose up -d` directamente)
  - El `Makefile` inyecta `HOST_HOSTNAME=$(hostname)` antes de llamar a Docker
  - `$HOSTNAME` no está exportada en macOS; `$(hostname)` funciona en ambos sistemas
  - `docker-compose.yml` espera la variable `${HOST_HOSTNAME}`, que el Makefile provee
  - Otros targets: `make down`, `make restart`, `make build`, `make logs`, `make shell`, `make migrate-config`, `make backup`, `make logs-backup`

## Copia de seguridad externa por SCP (v1.70, `app/backup.py`) — ⚠️ INACTIVO en producción

> **Estado verificado (ago 2026):** `config.yaml` de producción **no tiene sección `backup:`** (confirmado con `grep -n "backup" config.yaml` → salida vacía). El mecanismo está implementado y programado en el código, pero nunca se ha configurado/activado. El backup real en producción es el **servicio `backup` (NFS)** documentado más abajo en "Backup diario a NAS por NFS". No asumir que este mecanismo SCP está corriendo sin verificar antes `backup.enabled` en `config.yaml`.

Empaqueta en un `.tar.gz` el **backup online de InfluxDB** (mismo `influx backup` que `GET /api/db/export`), el **directorio de logs** y **`config.yaml`**, y lo sube por **SCP** a un servidor remoto. Todo se configura en la sección `backup` de `config.yaml` (no hay secretos: la autenticación es por **clave SSH** montada como fichero, no por contraseña).

- **Job diario** (`scheduler._run_backup_job` → `backup.run_backup`) a `backup.schedule_at` (CronTrigger; solo si `backup.enabled`). Patrón idéntico al backfill de las 00:30.
- **Disparo manual**: `POST /api/backup/run` (protegido con `web_api_key`) + botón "Lanzar backup ahora" dentro del grupo «Backup externo por SCP» de la pestaña Configuración (`runBackup()` en `index.html`). Usa la config ya guardada en disco, no lo que haya sin guardar en el formulario.
- **Rotación remota**: tras subir, `_rotate_remote` borra por SSH los backups que excedan `backup.retention` (`ls -1t <dir>/solar-backup-*.tar.gz | tail -n +N+1 | xargs -r rm -f`). Un fallo de rotación **no** invalida un backup ya subido (WARNING y sigue).
- **Autenticación SSH**: `scp -i <ssh_key_path> -o BatchMode=yes` (nunca prompt interactivo). `scp` usa `-P` para el puerto; `ssh` usa `-p`. `strict_host_key_checking: true` (default) exige el host en `known_hosts` (`known_hosts_path`); `false` lo desactiva (inseguro, solo para primer arranque). Validación cruzada en `BackupConfig`: con `enabled: true`, `host`/`user`/`remote_dir` son obligatorios.
- **Requisitos de entorno**: el Dockerfile instala `openssh-client` (scp/ssh). Hay que **montar la clave SSH** en el contenedor — volumen comentado en `docker-compose.yml` (`./ssh:/root/.ssh:ro`); la ruta interna debe coincidir con `backup.ssh_key_path`. La clave pública debe estar en el `authorized_keys` del destino.
- **Fail-safe**: si InfluxDB está deshabilitado, el archivo se genera igualmente con logs+config (WARNING). Errores de creación/subida lanzan `BackupError` → el job los loguea; el endpoint devuelve 500.
- **Editable desde la web desde v1.83**: la sección entera está en la lista blanca de `POST /api/config` y en el `CONFIG_SCHEMA` del form (no contiene secretos: la autenticación es por clave SSH montada). Hasta v1.82 solo se editaba a mano en `config.yaml`, aunque el botón de disparo manual ya vivía en esa misma pestaña.

## Backup diario a NAS por NFS (activo en producción — verificado 2026-11-05)

Servicio **`backup`** de `docker-compose.yml` (contenedor `solar-manager-backup`), independiente de la app (no usa la API ni `config.yaml`). Es el backup que realmente corre. **Todo vive en Docker:** el host no programa nada (no hay launchd ni systemd), no monta la NAS y no necesita `sudo`. Detalle, historia y verificación en ARCHITECTURE §9.6.

- **⚠️ La NAS se monta solo durante cada backup (v2.03)**, desde el propio script (`mount -t nfs4`, `cap_add: SYS_ADMIN`, imagen `docker/backup/Dockerfile` = `influxdb:2.7` + `nfs-common`), con `soft` y un `timeout -k 10` en cada operación; el trap desmonta siempre. Hasta v2.02 era un volumen NFS de Docker permanente con `hard`: tras autoactualizarse Docker Desktop a 4.99 (2026-11-09) la copia se quedó bloqueada en el kernel 36 h sin dar error, y reiniciar el contenedor bloqueó el daemon de Docker. **No volver a un volumen NFS de Docker ni a `hard`.** Tras editar el Dockerfile: `docker compose build backup`.

- **Script:** `scripts/backup_influxdb.sh`; se monta la **carpeta** `./scripts` en `/scripts`, nunca el fichero suelto: un bind mount de fichero queda atado a su inode y git (checkout, merge) lo reescribe con otro, así que el contenedor se queda con el borrado (`No such file or directory`, healthcheck *unhealthy* y `make backup` roto; pasó el 2026-11-05). El bucle en marcha no lo nota, porque bash ya cargó las funciones. Imagen `influxdb:2.7` (la misma que la BD, trae `influx` e `influxd`). Modos: `schedule` (proceso principal del contenedor), `run` (backup inmediato → **`make backup`**), `check` (healthcheck). Log: **`make logs-backup`**.
- **Qué hace:** backup binario por HTTP contra `influxdb:8086` (`influx backup`, incluye los metadatos `.bolt`/`.sqlite`) + export line protocol (`influxd inspect export-lp --compress`), que lee el engine de `./influxdb/data` montado **en solo lectura**. El ID del bucket se resuelve por nombre en cada backup. Ambos en `/tmp` del contenedor, empaquetados en **un solo `AAAA-MM-DD-hhmm.tar.gz`** (`binary/` + `export.lp.gz`; restaurar = `tar xzf` y `influx restore binary/`). Luego monta la NAS, copia como `.tmp-<nombre>`, renombra al acabar (un nombre de backup siempre está completo), rota y desmonta.
- **Programación (bucle, no cron):** cada minuto compara el último backup correcto (`logs/backup_last_ok`, no la NAS: desde v2.03 el bucle y el healthcheck no la tocan) con la última franja de las 23:57 (`BACKUP_AT`) ya pasada; si falta, lo hace. La misma regla **recupera las noches perdidas** (Mac apagado o dormido, contenedor parado): al volver, hace el backup pendiente con las categorías GFS **de esa noche**, no de la hora real. Tras un fallo, 30 min sin reintentar. Se sondea cada minuto por reloj de pared y no con un `sleep` largo, que se alargaría si el equipo se suspende. Se valoró Ofelia (cron en Docker) y se descartó: no recupera noches perdidas y exige montar el socket de Docker.
- **⚠️ `set -e` y subshells:** cada backup corre en un subshell para que un fallo no tumbe el bucle. **No** usar `if ! ( … )` ni `( … ) || …`: bash desactiva `set -e` dentro del subshell en esos contextos, y el `set +e` necesario para leer el código también se hereda. Por eso se ejecuta `( set -e; do_backup … )`. Sin eso, un fallo a mitad acababa en «completado correctamente» sin copiar nada (visto en las pruebas).
- **La app vigila el backup** (`app/backup_watch.py`, job `backup_watch` cada hora desde v1.106 — cada 5 min hasta entonces —, v1.101). El contenedor deja en `./logs` (montado en `/logs`, compartido con la app) `backup_status.json` (último intento: `ok`/`error`, hora, nombre, motivo con las últimas líneas de stderr) y `backup_last_ok`; la app registra en **su** log cada resultado nuevo con prefijo `[BACKUP]` (INFO si va bien, ERROR con el motivo si falla) y avisa por **email** (mismo mecanismo que `scheduler._notify_config_error`, así que el asunto dice «Ciclo ERROR»): (1) al **pasar** a error — los reintentos cada 30 min van al log sin repetir email —, y (2) si el último correcto tiene **> 26 h** o no hay ninguno, como mucho una vez cada 24 h mientras dure. El punto (2) es el que cubre lo que el contenedor no puede contar: que no arranque (NAS caída al levantar Docker), que se cuelgue en el montaje NFS (`hard`: espera sin error) o que esté parado. «Ya hay un backup en curso» (código 75, `make backup` mientras corre el programado) **no** cuenta como fallo. Si no existe `backup_last_ok`, el contenedor hace un backup enseguida, que lo crea. ⚠️ `run_one` devuelve siempre 0 y deja el código en `RUN_RC`: reactiva `set -e`, que es global, y un `return` distinto de 0 mataría el bucle.
- **Healthcheck de Docker:** el contenedor pasa a *unhealthy* si el último backup correcto (`backup_last_ok`) tiene más de 26 h o no consta ninguno. Complementa la vigilancia de la app.
- **Destino:** `NAS_HOST:NAS_EXPORT` (compose) = `numancia.metafrase.net:/volume4/APP-BACKUPS` (Synology, `172.24.2.20`), NFSv4.0 (4.1 no está habilitado en el DSM) → `solar-manager-backup/{daily,weekly,monthly,yearly}/AAAA-MM-DD-hhmm.tar.gz`. Hasta v2.02 cada backup era un directorio `<YYYYMMDD_HHMMSS>/{binary/, export.lp.gz}`; conviven, y la rotación ordena por la fecha del nombre (no alfabéticamente: `2026-…` va antes que `20261…`). El export solo admite la IP del Mac (`172.24.3.34`): **otro host exige añadir su IP en los permisos NFS del DSM**. Squash a admin (uid 1024).
- **⚠️ WriteOnce en el share:** cada fichero queda inmutable desde **2 h** tras su última escritura y durante **30 días**. Un backup no se puede borrar pasado ese margen. Las retenciones cumplen `RETENTION_DAILY ≥ días_bloqueo + 1` y `7·RETENTION_WEEKLY > días_bloqueo`, pero eso supone un backup por día: desde v2.17 la rotación **se salta las copias más recientes que `LOCK_S`** (30 d + 3 h, por la fecha del nombre) y **un fallo al borrar es AVISO, no invalida el backup** (ya copiado). Hasta entonces, el 2026-12-03 un diario de pruebas aún bloqueado hizo fallar el backup cada 30 min, y cada reintento dejaba otra copia imborrable (69). **Si cambia el bloqueo en el DSM, revisar `LOCK_S` y las retenciones.** `make backup` deja una copia real que tampoco se podrá borrar.
- **Rotación GFS** (ordena por la fecha que codifica el nombre; los `.tmp-*` de copias interrumpidas no cuentan y se intentan borrar en cada backup):

  | Categoría | Disparador | Retención |
  |---|---|---|
  | `daily` | cada backup | 31 |
  | `weekly` | franja de domingo | 5 |
  | `monthly` | franja del último día del mes | 11 |
  | `yearly` | franja del 31 de diciembre | 1 (solo año en curso) |

- **Despliegue:** `make build` (o `docker compose build backup`) construye la imagen; `make up` lo levanta con el resto. Tras editar solo el script basta `docker compose restart backup` (bind mount); tras editar `docker/backup/Dockerfile` hay que reconstruir. `make up` sin `--build` no reconstruye una imagen ya existente.
- **Gotchas de InfluxDB:** `influxd inspect export-lp` es del **daemon**, no del CLI (no sale en `influx --help`) y exige `--bucket-id`. `--compress` escribe gzip pero no añade `.gz` (se da el nombre final desde el principio). El token se pasa solo como `INFLUXDB_TOKEN` (interpolado desde `.env`), no con `env_file: .env`, que inyectaría todos los secretos.
- **Pendiente:** la rotación no se ha visto aún sobre la NAS real con más copias que el límite (la primera diaria se borrará a los 31 días).

## Parámetros dinámicos (calibración automática desde InfluxDB)

Tres parámetros se calculan automáticamente a partir del histórico almacenado en InfluxDB, usando el valor de `config.yaml` como fallback mientras no haya suficientes días:

> **Invariante `window_days >= min_days_in_window` (v1.49, renombrado v1.50):** cada parámetro consulta solo los últimos `*_window_days` días (el periodo que se promedia), así que si la ventana es menor que `*_min_days_in_window` (días con dato que debe haber DENTRO de la ventana para fiarse) el contador **nunca** alcanza el mínimo y el valor dinámico queda clavado en el fallback de forma silenciosa (footgun real: `window_days: 10` con `min_days_in_window: 15` → siempre 9/15). Un `model_validator` en `ChargingConfig` (`windows_must_cover_min_days`) rechaza el arranque y el `POST /api/config` si algún par incumple la regla. El campo se llamaba `*_min_days` hasta v1.49; el modelo acepta ese nombre antiguo vía `AliasChoices` para no romper configs previas. El alias **no es silencioso**: `find_deprecated_config_keys()` detecta las claves obsoletas presentes en el YAML → `main.py` emite un `WARNING` por cada una al arrancar, y `GET /api/config` las devuelve en `legacy_keys` para que la pestaña Configuración muestre el valor en **rojo con un badge «O»**. Al guardar desde la web, `POST /api/config` escribe el nombre canónico y **elimina la clave obsoleta** (migración automática). Para migrar por CLI sin pasar por la web: `make migrate-config` (o `python scripts/migrate_config.py [ruta] [--dry-run]`) — renombra solo la clave conservando valor, comentario en línea y formato (regex anclada a inicio de línea, stdlib pura, hace `.bak`, idempotente).

### Consumo diario dinámico (`storage.get_avg_daily_consumption`, v1.75)
- Fuente: campo `consumption_kwh` de `stats_diarias` (24 h). Filtro `> 0.5`.
- Parámetros `daily_consumption_window_days` (30) / `daily_consumption_min_days_in_window` (14).
- Calibra `installation.average_daily_consumption_kwh`, que pasa a ser **solo el fallback**. Hasta v1.74 era el **único** parámetro de `decide_charge` sin ruta dinámica: se usaba el valor de config con cualquier cantidad de histórico, cosa que confundía porque los otros tres sí se calibran.
- **Por qué importaba:** `decide_charge` deriva el consumo diurno restando (`daily − night`). Con `daily` fijo y `night` dinámico, el diurno absorbía el error de ambos. Con 16.0 en config frente a 19.84 kWh/día medidos en verano, se subestimaba el déficit en ~3.8 kWh (17 puntos de SOC sobre 22.55 kWh).
- **No se pudo hacer antes de v1.73:** `consumption_kwh` venía de ∫`PacGrid` e inflaba el consumo un +39%; conectarlo habría propagado ese error a la única decisión que estaba a salvo de él.
- **Efecto medido** (SOC 40% al entrar al valle, night 4.81, bias 0.81, rf 0.7). El cambio muerde con forecast bajo o medio y desaparece con sol de sobra:

  | forecast p50 | target antes | target ahora | red antes | red ahora |
  |---|---|---|---|---|
  | 4–16 kWh | 54%→23% | 71%→40% | 7.9→0.9 kWh | 11.7→4.7 kWh |
  | 20 kWh | no cargar | 29% | 0.0 kWh | 2.4 kWh |
  | 28 kWh | no cargar | no cargar | 0.0 kWh | 0.0 kWh |

- ⚠️ **`to_charge_kwh` engaña cuando `target_soc < SOC actual`**: se calcula como `target_kwh − energy_stored` y no descuenta el consumo nocturno, así que marca 0 aunque sí entre energía de red. La decisión es correcta — el inversor mantiene el SOC en el objetivo durante el valle en vez de dejarlo caer — pero para medir el impacto real hay que mirar `target_soc_pct`, no `to_charge_kwh`.
- **Desde v2.11 la decisión no usa `diario − nocturno` de dos ventanas distintas**: el consumo 08–24 h es la media directa por día (`get_avg_post_valley_consumption`, ventana del nocturno, 7 d) y `daily_consumption_kwh` = nocturno + esa media. El diario queda de fallback. Motivo y backtest en ARCHITECTURE §4.
- Guardia de coherencia en `_collect_decision_inputs`: si el nocturno dinámico supera al diario (ventanas distintas, o un diario caído al fallback), `daytime` se iría a 0 y el déficit colapsaría en silencio → se emite WARNING y se recorta el nocturno al diario.

### Consumo nocturno dinámico (`storage.get_avg_night_consumption`)
- Fuente: campo `night_consumption_kwh` de `stats_diarias` (primeros 480 min del día = 00:00–07:59)
- Ventana deslizante configurable (`night_consumption_window_days`, default 30d)
- Mínimo de días válidos para activarse (`night_consumption_min_days`, default 14)
- Filtro: solo registros > 0.5 kWh (descarta días con datos erróneos)

### Risk factor dinámico (`storage.get_dynamic_risk_factor`) — fuera de la decisión desde v2.16
- **Desde v2.16 la decisión usa `charging.risk_factor` de config (0 en producción)**; el dinámico solo lo usa `diag_need_margin`, y la web muestra el de config. Motivo: se medía contra el p50 crudo, igual que el factor de calibración, y aplicar los dos contaba dos veces el mismo error (30-nov: efectiva 10,8 kWh, real 21,4). Backtest en ARCHITECTURE §3.1.
- Fórmula por día: `rf_óptimo = (solar_real - p50) / (p10 - p50)`, clamp [0,1]
- JOIN en Python (`_forecast_real_pairs`, v2.15): **solo el ciclo nocturno**, una fila por día — filas escritas entre las 23:45 y las 07:45 locales, día = `hora local + 15 min`, la primera de la noche. Los ciclos manuales de día se ignoran: el 2026-11-21 a las 19:50 uno guardó la previsión del resto del sábado (p50 0,77), el cruce antiguo (`UTC.date() + 1` para cualquier fila) la emparejó con el domingo (23,2 kWh) y el factor de calibración saltó a 1,88 (recortado a 1,5) del 23 al 26-nov.
- Mismos parámetros de ventana/mínimo que el consumo nocturno (`risk_factor_*_days`)

### Factor de calibración del forecast (`storage.get_dynamic_solar_bias`)
- Fórmula: `factor = Σ solar_real / Σ forecast_p50` sobre la ventana (v2.15; antes media de los cocientes diarios, en la que una racha nublada bajaba el factor de los días de sol y un cociente absurdo lo disparaba). Backtest y motivo en ARCHITECTURE §4.
- **Solo días claros (v2.16)**: cuentan los días con claridad ≥ `cloudy_clarity_threshold`, con la referencia de cielo despejado que tenía cada noche (`_clear_sky_by_day`), y `solar_bias_min_days_in_window` cuenta solo esos. Se calcula siempre por `main._dynamic_solar_bias(cfg)` (decisión, controlador de corriente y web). Medido: ≈ 0,88. En una racha nublada caben pocos días claros: ventana 30 d mejor que 20.
- Compensa el sesgo sistemático del forecast Solcast para una instalación concreta
  (orientación, sombras, suciedad, AC vs DC, paneles infraestimados en Solcast).
- Se aplica como multiplicador a `solar_effective` dentro de `_solar_effective(forecast, rf, bias)`.
  **NO** se aplica antes de almacenar `forecast_pXX_kwh` en InfluxDB — el dato persistido es
  siempre el forecast crudo de Solcast, para evitar bucles iterativos al recalcular el bias.
- Clamp defensivo [0.5, 1.5] sobre la media. Parámetros `solar_bias_*_days` (mismo patrón).
- En v1.42 se midió para esta instalación: factor ≈ 0.81 (Solcast sobreestima un 19%).

Los cuatro parámetros se registran en el log (`INFO`); los tres primeros aparecen además en el email con badge **dinámico**/**config** (el consumo diario aún no tiene badge en el email).

## Lógica de decisión (v2.00 — detalle y fórmulas en ARCHITECTURE §3.1)

Una sola función, `decision.decide(inp) → (ChargeDecision, DischargeDecision)`, que decide el **tramo valle** en curso o siguiente (`operating_day`: se adelanta 10 min; antes de las 08:00 o en día valle → ese día; laborable desde las 08:00 → el siguiente). Tramo = hasta las 08:00 si el día es laborable, hasta las 24:00 si es valle. Sustituye a `decide_charge`/`decide_discharge` (v1.x), que solo miraban «mañana/pasado» y fallaron el 2026-11-08: a las 16:00 de un domingo «mañana» pasaba a ser el lunes y liberaron la batería sin mirar que lunes y martes venían malos.

```
need = mínimo + margen + horas caras de mañana − sol   (solo si el día del tramo es laborable;
       franja a franja hacia atrás con suelo mínimo + margen, v2.05; día valle → need = mínimo)
si laborable y bloqueada no llega a need y hay ventana (antes de 08:00) → CARGAR hasta need (6.3.1)
si usándola no llega a need                                             → BLOQUEAR (6.3.2)
si coste(bloqueada) < coste(libre)                                      → BLOQUEAR
si no                                                                   → LIBRE
coste = red_en_tramo + (red_en_horas_caras_futuras − energía_final) / battery_roundtrip_efficiency
```
- **El coste se simula franja a franja (30 min) en todo el horizonte** (`charging.horizon_days`, 4): tramos valle futuros bloqueados, horas caras con batería, sol que no cabe se pierde. En la práctica: usar la batería en el valle compensa si el sol la repone; si habría que reponerla de red, mejor tirar de red ahora (pérdidas y ciclos).
- **La carga solo mira el día siguiente**: cada noche laborable hay ventana de carga a precio valle. Un primer diseño con «reserva» para todas las horas caras del horizonte salía al 100 % en invierno y cargaba cada noche — descartado.
- **Pesimismo creciente** (punto 4 del usuario): `rf_k = min(1, risk_factor + k · risk_factor_step_per_day)` (0.15) para el día k.
- **Día nublado → p10** (v2.07): si `p50_k / cielo_despejado < cloudy_clarity_threshold` (0.5), `rf_k = 1` y **sin factor de calibración** (`decision.day_bias`, v2.16): la realidad queda en ≈ p10 crudo. Cielo despejado = p90 diario más alto de `ciclo_carga` en `clear_sky_window_days` (20) y del horizonte (`storage.get_clear_sky_reference`). Los dinámicos (rf, bias) son medias dominadas por días de sol y sobreestimaban 9 de 13 días nublados; con la regla, 1. Todo el año. Análisis en ARCHITECTURE §3.1.
- **Día valle → nunca carga** (la noche siguiente también tiene ventana).
- **SOC objetivo escrito = entero más cercano, .5 hacia arriba** (`decision.soc_setpoint`, v2.13): 91,2 → 91, 91,5 → 92. El inversor no admite decimales; `round()` de Python llevaba los .5 al par (92,5 → 92).
- **Todo o nada**: el inversor no deja «usar hasta X % y guardar el resto» — **con 6.3.1 activa la batería no descarga nada**, aunque esté por encima del SOC objetivo (probado el 2026-11-08: SOC 98 %, objetivo 96 % → 0 W y la casa a red al empezar la franja). Por eso, cargando, `discharge_blocked` va a `False`: la ventana de 6.3.1 ya la retiene 00:01–07:59.
- Solcast: `get_solar_days` (franjas por día) corta en el primer día no cubierto hasta las 24:00 → `solcast.forecast_hours ≥ 24·(horizon_days+1)` (producción: 120). Fallo de Solcast → 0 kWh y un solo día.
- Campos de salida con nombres de v1.x (InfluxDB, email, web): `energy_at_dawn_kwh` = energía al final del tramo (alba o medianoche), `valley_day_skip` = el día del tramo es valle. `DischargeDecision` añade `reserve_kwh` (= need), `energy_end_free_kwh`, `grid_saving_kwh`.
- `battery_roundtrip_efficiency` (0.9) es un supuesto: medirlo con `battery_charge_kwh`/`battery_discharge_kwh` de `solar_media_hora`.

### Reserva para cortes: SOC mínimo dinámico (v2.08, `outage_reserve` — detalle en ARCHITECTURE §3.7)
- En un corte la batería sigue hasta **SOC Descx** (40127, sección 6.1, 10 %), no hasta SOC Min (40126, 6.3): la banda entre ambos es la reserva. No subir SOC Descx.
- Con `outage_reserve.enabled`, el ciclo de las 23:55 (no los rechecks) fija SOC Min ANTES de decidir: `cloudy_min_soc_pct` (45) si el día del tramo es nublado (misma regla que §día nublado), `base_min_soc_pct` (30) si no. Sin previsión o sin referencia → no toca nada.
- Escribe **SOC Min y SOC Recovery** (40131, histéresis, = Min + `recovery_gap_pct`, 3–5) juntos por Playwright en «6.3- Parámetros Autoconsumo» (`automation.set_min_soc`, etiquetas verificadas en vivo el 2026-11-14) y verifica por MODBUS (40126/40131, `write_verified`). Fallo → ERROR y sigue con el mínimo releído. ⚠️ Espera la respuesta de `POST /inverter/holding/write/1` antes de cerrar el navegador: sin ello, 2 de 3 escrituras de prueba se perdieron en silencio.
- **La app manda sobre SOC Min**: un cambio manual en el inversor se sobrescribe a las 23:55.
- Log `[SOC MÍN] 30% → 45% · …` → fila «SOC mínimo (6.3)» en la tabla ANTES/DESPUÉS del email (`notifier._extract_soc_min_change`).
- **Carga de reserva en día valle (v2.09):** SOC Min no carga de red. Si el tramo es día valle y el SOC está > 1 punto bajo el mínimo, la decisión carga hasta él (`ChargeDecision.valley_reserve`, aparte de la descarga) con Prog 2 (S-D) de 6.3.1 **hasta las 23:59**. El job `reserve_release` (cada 5 min, solo MODBUS) desactiva 6.3.1 al llegar: con ella activa la batería no descarga nada; sin ella SOC Min la retiene y la casa tira de red. Marca en el inversor: 40063 = 23:59 con Prog 2 en S-D (`ScheduleState.charge_all_day`). Las noches laborables no se liberan (retienen la carga para las horas caras). Todas las escrituras web esperan la respuesta de `POST /inverter/holding/write/1` (`_click_write_confirmed`) y se verifican por MODBUS (v2.12).

### Re-evaluación de la decisión (`run_recheck`)
Un job por hora de `tariff.schedule_recheck_at` (producción: `"02:30"`) y otro por hora de `tariff.schedule_recheck_valley_at` (producción: `"16:00"`, v2.00), que **solo se ejecuta si hoy es día valle** (`scheduler._run_recheck_valley_job` comprueba el día al dispararse). Ambos campos aceptan string con comas, lista YAML o una hora; vacío = desactivado; formato inválido **rechaza el arranque**.
- 02:30: capta el consumo nocturno real (vía el SOC); el tramo es el mismo que el de las 23:55, todavía con ventana de carga.
- 16:00 en día valle: revisa el resto del día con el SOC tras el sol y la previsión actualizada. En un laborable no aporta (decidiría la noche siguiente sin descontar la tarde) y no se ejecuta.
- **Reutiliza los parámetros calibrados del ciclo de las 23:55 (v2.13)** si son del mismo tramo (`logs/decision_params.json`: consumos, rf, calibración solar, cielo despejado); lo nuevo es solo el SOC real y la previsión. Motivo: a las 00:30 el backfill cambia las medias y el objetivo subía sin relación con la noche (17-nov 86 → 89 %). Otro tramo, ausente o corrupto → recalcula.
- Solo reconfigura si `charge_active`, `charge_soc_pct` o `discharge_blocked` difieren; email solo si hubo cambios (`notifier.discard()` si no).
- **NO escribe en InfluxDB** (ni `ciclo_carga` ni stats): un segundo `ciclo_carga` en madrugada UTC rompería el JOIN con `stats_diarias`.
- ⚠️ El bloqueo de 6.3.2 aplica en cuanto se escribe (Prog 2 S-D 00:00–00:01): en fin de semana bloquea ya. Un festivo entre semana lo trata el inversor como laborable → el bloqueo solo cubre 00:00–08:00 de ese día.

### Descarga (6.3.2)
**Semántica REAL de 6.3.2 (verificada con el usuario el 2026-06-14, corregido en v1.51):**
La franja `Hora On → Hora Off` de cada programación es el periodo en que la descarga
está **PERMITIDA**; **fuera** de ella la batería NO descarga. `Desactivado` = sin
restricción = **descarga libre**. Es el mismo modelo que 6.3.1 (la franja = cuándo se
hace la acción), no lo contrario. ⚠️ Hasta v1.50 el código asumía justo lo opuesto
(la franja como "horas bloqueadas") y ponía la franja DENTRO del valle — que es lo
único que dejaba descargar: el bloqueo no funcionaba (bug detectado el 2026-06-14).

**Diseño del horario de bloqueo en 6.3.2 (v1.51):**
- `discharge_blocked=False` → Prog 1 = Desactivado, Prog 2 = Desactivado (descarga siempre libre)
- `discharge_blocked=True` (se permite descargar SOLO fuera del valle):
  - Prog 1 **Entre semana (L-V): 08:00–23:59** — permite descargar de día; bloquea el valle 00:00–08:00.
  - Prog 2 **Fin de semana (S-D): 00:00–00:01** — franja nula (solo 1 min permitido) → bloquea todo el día, porque el fin de semana la tarifa es valle las 24h.
- Los festivos en día laborable (ej. martes festivo) los cubre Prog 1 (L-V) — el inversor los trata como laborable en su calendario; el bloqueo aplica al valle 00:00–08:00 de ese día (tarifa festivo = tarifa fin de semana en la práctica, pero el inversor no lo distingue).
- **Verificación (v2.12):** como toda escritura, por MODBUS desde `write_verified` (ver «Escritura verificada» en Playwright). Hasta v2.11 se releía la web (`_verify_discharge_written`, v1.51).
- **Detección de config no canónica (v1.51):** `_read_discharge_state` devuelve `(discharge_blocked, recognized)`. `recognized=False` si la config activa de 6.3.2 no es ninguna de las dos canónicas (p.ej. el horario invertido de versiones ≤1.50); `_needs_update` fuerza la reescritura en ese caso aunque `discharge_blocked` coincida con la decisión, para que al desplegar v1.51 la config antigua se corrija sola.

**⚠️ Caveat Peak-Shaving: `discharge_blocked=True` NO garantiza batería 100% preservada.**
El inversor tiene Peak-Shaving activado. Desde firmware ABH1007**AB** (funcionalidad
"Peak Shaving All Range", 01/12/2025) el Peak-Shaving usa la batería para aportar los
picos por encima de la potencia contratada **en todo el rango y fuera del horario de
descarga** — es decir, tiene prioridad sobre el bloqueo de 6.3.2. Firmware ABH1007**AD**
(15/06/2026, §29.3) extiende ese comportamiento a **dentro de la ventana de carga desde
red** (valle). Consecuencia para `decide`: en un tramo valle con descarga
bloqueada, si salta un pico la batería descargará igualmente esa energía extra, erosionando
la carga que el algoritmo asume retenida → posible pequeño import de red.
Está **acotado** (solo la energía por encima de la contratada, y solo cuando salta el pico,
que casi nunca) y el `safety_margin_kwh` absorbe el caso típico, por lo que **no se modela
en el algoritmo** (simplicidad > modelar un evento raro). Documentado como suposición
implícita, no como bug.

**Nota firmware — 6.3.3 (carga desde FV):** desde ABH1007**AC** (§28.3) la web separa la
programación horaria en tres secciones hermanas: **6.3.1** (Carga desde Red), **6.3.2**
(Descarga) y **6.3.3** (Carga desde FV, NUEVA). El proyecto solo usa 6.3.1 y 6.3.2; 6.3.3
no se toca (la carga solar es libre). La navegación Playwright es por etiqueta "6.3.x", no
por índice, así que la sección extra no descoloca `read_inverter_schedule`.

### Formato de log de decisiones y configuración
`decision.py` expone `charge_oneliner()` y `discharge_oneliner()` que emiten líneas con prefijo `[CARGA]`/`[DESCARGA]` al nivel INFO, seguidas del resumen detallado (`decision_summary`, también INFO desde v2.04: tramo, solar efectiva por día, energía necesaria a las 08:00, fin del tramo libre/bloqueada y red que ahorra bloquear). Estos prefijos los parsean tanto la web UI (badges de color, secciones colapsables) como `notifier.py` (tarjetas en el email HTML).

`main.py` emite además dos líneas de configuración del inversor al nivel INFO:
- `[ANTES] Carga (6.3.1): DESACTIVADA | Descarga (6.3.2): LIBRE` — estado real leído del inversor antes de cualquier escritura
- `[DESPUÉS] Carga (6.3.1): ACTIVA (SOC 85%) | Descarga (6.3.2): BLOQUEADA` — estado aplicado (con prefijo `[DRY RUN]` si aplica)

`notifier.py` parsea estas líneas para renderizar la tabla "Configuración aplicada" (ANTES/DESPUÉS) en el email HTML.

## Control dinámico de corriente de carga (v1.53)

Ajusta la "Corriente Máxima de Carga" de la batería al **mínimo necesario** para reducir el calor del inversor y las baterías (verano), garantizando llegar al tope de carga a tiempo. Para una misma energía, **calor ∝ corriente**, así que cargar despacio (cuando sobra tiempo) minimiza el calentamiento.

- **Job periódico** (`scheduler._run_charge_current_job` → `main.run_charge_current_controller`), cada `charge_current.interval_min` (default 15 min), 24h. **Corre además al arrancar** (v1.61): el job se registra con `next_run_time` ≈ 20s tras el `start()` porque `IntervalTrigger` no dispara en el arranque (su 1ª ejecución es un intervalo después) — así un `make restart` no deja el inversor con el tope anterior hasta ≤`interval_min` min.
- **Lectura por MODBUS** (`inverter.read_inverter_state`): SOC (30021), temp batería (30028), tensión (30018) y **el tope actual** (holding **40087**, address 86, amperios directos 1–66). Registro identificado por test diferencial (cambiar valor en web → reescanear). **MODBUS es solo lectura para este registro.**
- **Escritura por Playwright** (`automation.set_charge_current`, sección **1.2 Parámetros Batería con BMS**, campo "Corriente Máxima de Carga (A)"), **solo cuando el objetivo difiere** del tope leído. Verificada por MODBUS (40087) dentro de `write_verified` (v2.12); si falla, ERROR y no se registra el cambio.
- **Modos** (`main._compute_target_charge_current`):
  - **VALLE** (00:00–08:00 y `charge_needed` del `inverter_schedule_state.json`): mín. corriente para cargar de red hasta `target_soc` en lo que queda de valle. Sin puerta de temperatura.
  - **SOLAR** (08:00–fin de producción del forecast): **simulación franja a franja del excedente previsto** (v1.72). `_solar_surplus_window` construye el perfil `surplus[i]` = kWh que la batería podría absorber en cada franja de 30 min restante (producción p50·bias − consumo de la vivienda, suelo en 0); `_min_current_for_surplus` barre `I` de 1 a `max_a` y devuelve el primero cuyo `Σ min(I·V·0.5h, surplus[i])` alcanza `energía_pendiente · margin`. Acotada a `[floor_a, max_a]`. Batería llena → no toca.
    - **Por qué:** la batería carga a `min(I·V, excedente)` — la corriente es un **techo**, no un caudal garantizado. Repartir la energía linealmente sobre las horas restantes (`amps_for`, v1.53–v1.71) asume implícitamente que hay `I·V` disponibles durante todas ellas, y la producción es una **campana**: a las 9:00 y a las 18:00 no los hay aunque el total del día sobre. El plan se quedaba corto, el lazo lo corregía tarde y acababa subiendo a 66A al final de la tarde, cuando ya no hay sol que captar — lo contrario del objetivo `calor ∝ corriente`.
    - **Techo por pico de excedente:** si ni `max_a` alcanza el objetivo, se devuelve el **pico de excedente previsto** (`max(surplus)/0.5h/V`) en lugar de `max_a`: por encima de él más amperios no captan ni un vatio más. Es lo que impide que vuelva el acantilado a 66A por unas décimas de kWh. Ese pico puede quedar por encima de `max_a` (excedente concentrado al mediodía) — entonces el límite real es la corriente, y la etiqueta lo distingue (`máx — el excedente supera el tope` vs `limitada por sol`).
    - **Retrocompatible:** cuando el sol no limita, el resultado coincide con la fórmula plana `E·1000/(V·H)·margin` salvo el redondeo (aquí hacia arriba, por ser "el mínimo que cumple"). Sin forecast (`window is None`) se usa esa fórmula plana como fallback.
    - **Backtest sobre 14 días reales** (2026-08-17, producción y consumo del datalogger como previsión perfecta, para aislar el modelo de captura del error de forecast): SOC final medio **95.1% → 97.0%**, corriente acumulada **326 → 314 A·h (−2.2%)**, pico medio **43 → 39 A**. Llena más y con menos corriente a la vez: no es un trade-off, porque el reparto lineal llegaba tarde y tenía que compensar al final. En los días fáciles ambos métodos empatan en el `floor_a`.
    - **VALLE y BALANCE conservan el reparto lineal** a propósito: la red entrega potencia constante (el reparto lineal ahí *es* correcto) y BALANCE es el último 2% con su propio suelo.
    - **Sesgo p50, no p10 (v1.72):** el controlador ya no pondera con `risk_factor`. Ese pesimismo tiene sentido en `decide_charge`, que decide una vez a las 23:55 y no revisa hasta las 08:00; en un lazo que se recalcula cada `interval_min` no compra seguridad, solo cuesta calor — y apilado sobre la resta del consumo fue lo que disparó el acantilado de v1.68. El único margen deliberado vive en `charge_current.margin`.
    - **⚠️ Coste del consumo medido y caché (v1.76):** cada lectura descarga el **día completo** del datalogger (~1 MB y creciendo conforme avanza el día) porque el endpoint no admite rangos. Antes de v1.72 el tick no tocaba el datalogger. Con `interval_min: 3` en producción eso salían ~480 descargas y ~450 MB/día contra el inversor. `house_power_cache_min` (default **15**) reutiliza la última lectura ese tiempo: corta ~80% del tráfico sin perder reactividad, porque el SOC se sigue leyendo por MODBUS en cada tick. No subirlo a 60: sumado a `house_power_window_min`, el dato efectivo pasaría a representar hasta 2 h atrás (medido el 2026-08-17: el consumo pasó de 0.56 kW a las 13:28 a 1.51 kW a las 16:07). Un fallo de lectura **no** se cachea — se devuelve `None` y el siguiente tick reintenta.
    - **Consumo de la vivienda (v1.72):** `_house_power_estimate` usa un predictor de **persistencia** — la **mediana** de `house_power_w` de los últimos `house_power_window_min` minutos del datalogger de hoy. Para el AC, que domina la varianza en verano y tiene inercia de horas, esto bate a cualquier media histórica de 30 días, que no sabe si hoy hace 40º o está nublado. Mediana y no media para que un horno de 20 min no deje el excedente previsto en cero. Fallback si el datalogger no responde: `post_valley/16h` (el comportamiento hasta v1.71), que **sobreestima** el consumo — ver el gotcha de `PacGrid`.
    - **⚠️ Mezcla con perfil histórico por franja (v1.77):** la persistencia sola solo sabe lo que la casa ha consumido **hoy hasta ahora**, y `_solar_surplus_window` la aplicaba de forma PLANA a las ~26 franjas restantes del día — asumiendo implícitamente que el ritmo de la mañana se mantiene toda la jornada. Caso real que lo expuso: 2026-08-18, persistencia matutina 0,5-0,6 kW → controlador a `floor_a` (33A) toda la mañana pese a 21,5 kWh de excedente previsto → el AC dispara el consumo real de tarde a 1,1-2,3 kW → la batería se queda al 89%, sin llegar nunca al 100% (el sol se acaba antes de que el algoritmo reaccione). `_house_consumption_for_slot` mezcla ahora, franja a franja: peso 1 (pura persistencia) en la franja actual, decayendo lineal a peso 0 (puro histórico) a partir de `_HOUSE_PROFILE_BLEND_HOURS` (2h). El histórico es la **mediana** de `solar_media_hora.house_kwh` de esa franja de 30 min sobre los últimos `house_profile_window_days` días (`storage.get_house_power_profile`), con el mismo criterio conservador que el resto de dinámicos: si la franja peor cubierta tiene menos de `house_profile_min_days_in_window` días, `None` → fallback a pura persistencia (comportamiento idéntico a antes de v1.77). Restar el histórico como un TOTAL agregado del día (en vez de franja a franja) habría reintroducido el acantilado de v1.68/v1.69 — la producción es una campana, no una meseta, y el consumo tampoco es plano.
    - **`margin` subido de 1.2 a 1.33 (2026-08-18):** con el perfil histórico ya integrado, un backtest sobre el mismo día real (producción y consumo del datalogger como previsión perfecta, misma metodología que el backtest de v1.72) seguía sin llegar al 100% (99,4%). Se probaron dos alternativas: `margin=1.33` constante → **100% en el backtest**; margen decreciente (1.33 a las 08:00 → 1.0 al `solar_end` previsto) → solo 99,5%, descartado — decaía atado a `solar_end`, que la cola larga y fina del forecast de Solcast estira hasta ~21h aunque la producción real útil se acabe sobre las 19h, así que el margen ya se había consumido antes de que el riesgo real (el consumo de la tarde) hubiera pasado. El coste de `margin=1.33` en A·h totales del día es prácticamente neutro (incluso algo menor que con 1.2): al terminar de cargar antes, se ahorra el tramo final de BALANCE/rampa tardía que sí consume A·h en los demás escenarios.
    - **Instrumentación para un futuro `margin` dinámico (v1.78):** a diferencia de `risk_factor`/`solar_bias_factor`/`night_consumption_kwh`, no había ningún dato en InfluxDB que permitiera calibrar `margin` desde el histórico (esos tres ya tenían forecast-vs-real que comparar; para el margen no existía el "¿llegamos al objetivo, y por cuánto fallamos?"). `logger_reader._calculate_stats` añade dos campos a `stats_diarias`: `peak_soc_pct` (SOC máximo del día — de noche el SOC solo baja, así que el pico coincide con el momento justo tras la carga de valle+solar, sin necesidad de acotar una ventana horaria) y `battery_charged_kwh` (energía neta cargada, ∫`Pbatt`<0, valle+solar sin separar porque ambas cuentan para el mismo `max_soc_pct`). Comparar `battery_charged_kwh` contra el `Δ SOC × capacidad` del mismo día es, además, la forma de detectar el efecto de aceptación de carga que se vio en el backtest del 2026-08-18 (ratio ~1.09 en la franja 08:00-16:00, pero ~2.5 en 16:00-18:00 — posible caída de aceptación de carga cerca de SOC alto, no modelada ni aquí ni en el algoritmo). **Solo instrumentación — `charge_current.margin` sigue fijo en 1.33; no hay `get_dynamic_margin` todavía.** Con semanas de datos se podrá decidir si calibrarlo dinámicamente compensa frente a dejarlo fijo.
    - **Dos guards para no construir la ventana solar cuando el resultado se descarta (v1.79):** el tick llamaba a `_solar_surplus_window` (Solcast + `solar_bias` de InfluxDB + datalogger + perfil histórico de InfluxDB) en **cada** ejecución, 24h/día, aunque la decisión de esa hora nunca la usara — ~13h/día (valle + tarde-noche tras acabar la producción) de trabajo tirado. Verificado ejecutando `_compute_target_charge_current` con `window`/`solar_end` contradictorios en valle: mismo resultado exacto con `window=None` que con una ventana disparatada (la rama VALLE usa `_VALLE_END_HOUR` fijo; BALANCE-en-valle también, nunca el `solar_end` real). Dos guards, no uno, porque el criterio que sirve para cada caso es distinto:
      - **Valle** (`hour < _VALLE_END_HOUR`): guard por reloj en `run_charge_current_controller`, antes de llamar a `_solar_surplus_window` — cero riesgo. Ni siquiera se llama al fallback barato `_productive_window_end` (también InfluxDB): tan inútil en valle como la ventana completa.
      - **Tarde-noche**: el forecast NO sirve como criterio de "estamos en valle" — a las 02:00 el forecast de hoy todavía tiene sol por delante más tarde ese mismo día. Por eso este guard vive **dentro** de `_solar_surplus_window`: tras pedir `intervals` (ya el primer paso), si ninguna franja futura tiene `pv_estimate > 0` (exacto `0.0` en Solcast de noche, sin ambigüedad de `bias`), se corta ahí — antes de `get_dynamic_solar_bias`, `_house_power_estimate` (el datalogger, el caro) y `get_house_power_profile`.
      Probado con la función real monkeypatcheando las cuatro llamadas, confirmando 0 invocaciones con forecast a cero y 1 con forecast normal (`app/test_charge_current.py`).
    - **Puerta de temperatura (`temp_gate_enabled`, v1.55):** con `true` (default) si la batería está **fría** (`temp ≤ hot_threshold_c`) va a `max_a` (capta picos intermitentes). ⚠️ Es reactivo: una mañana fría con sol de sobra carga a 66A hasta que la batería cruza el umbral (caso real 2026-06-15). Con `false` la temperatura no influye: siempre rampa suave (comportamiento *preventivo*, alineado con `calor ∝ corriente`).
      - **DECISIÓN (2026-08-18): se mantiene `true`, no proponer desactivarlo.** El usuario prioriza **capturar el máximo de energía solar en invierno**, cuando la producción es inestable (claros intermitentes) y el forecast p50 no ve esos picos; perder energía pesa más que el calor, que en invierno es un problema menor. Se asume a cambio el falso positivo de verano: el 2026-08-18 a las 08:01, con 21.5 kWh de excedente previsto y el día entero por delante, la puerta mandó a 66 A por 0.2 ºC (temp 30.8 ≤ 31.0) y la simulación de v1.72 ni llegó a ejecutarse — el `temp_gate` tiene prioridad y la cortocircuita.
      - Si algún día se quisiera el mismo objetivo sin el falso positivo estival: la temperatura es un **proxy de la estación, no de la variabilidad solar**. La señal directa está en el propio forecast — un día inestable tiene el p10 muy por debajo del p50 (el 2026-08-17: p10 28.36 / p50 32.28 → estable), así que la puerta podría dispararse por *spread* del forecast en vez de por temperatura. No implementado; la decisión de arriba es la vigente.
  - **BALANCE** (`battery_balance`, v1.62): override de tramo final para balancear las celdas del stack. Cuando `balance_soc_pct ≤ SOC < max_soc_pct` (default 98%) y hay una ventana de carga activa (VALLE con `charge_needed` o SOLAR antes de `solar_end`), fuerza la corriente **mínima que dé tiempo a llegar a `max_soc`** con la misma fórmula que el resto, pero con suelo `balance_floor_a` (default 10A, más bajo que `floor_a`) e **ignorando la puerta de temperatura** (cerca del tope prima la carga suave, no la temperatura). Segunda etapa `BALANCE (fino)`: al llegar a `balance_soc_pct_2` (default 99%) el suelo se reduce a la mitad (`balance_floor_a // 2`, mín 1A) para el último tramo. Tercera etapa **opcional** `BALANCE (extrafino)` (v1.99): si `balance_soc_pct_3` está definido (default `null` = no se aplica) y el SOC lo alcanza, el suelo baja a un cuarto (`balance_floor_a // 4`, mín 1A); validador `balance_soc_pct_3 ≥ balance_soc_pct_2`. En la web es un `number` con `nullable: true` (tipo backend `float_nullable`: vacío → `null`). Se evalúa ANTES de VALLE/SOLAR. Si el mínimo calculado supera `max_a` (poco probable al 98%, energía ~2% de capacidad) se clampa a `max_a` → respeta el "siempre que dé tiempo". Solo fija el límite de corriente (40087); el tope real de carga lo marca 6.3.1, así que balancear desde red por la noche requiere que el ciclo nocturno esté cargando. Validador cruzado en `AppConfig`: con `battery_balance=true` exige `balance_soc_pct < max_soc_pct` (si no, el modo nunca se alcanza) — para balancear de verdad conviene `max_soc_pct = 100`.
  - **IDLE** (resto / valle sin carga / objetivo alcanzado): **no toca** la corriente (devuelve el valor actual) → evita churn y subidas a 66 innecesarias.
  - Fórmula del mínimo: `I = E_pendiente_kWh·1000 / (V_batería · horas) · margin`, acotada `[floor_a, max_a]`. **OJO: la corriente es del lado batería DC (~50V), NO de la red AC (230V).** Auto-corrección: al recalcular cada 15 min sobre el SOC real y las horas restantes, si va lento (nubes) sube los amperios.
  - `_remaining_solar_forecast` usa `solcast.get_today_intervals` (franjas de HOY que quedan, de la caché Solcast). Fin de producción = última franja con producción calibrada > 0.02 kWh; fallback `_productive_window_end` (histórico `solar_media_hora`) → `productive_window_end_hour`.
- **Puerta de ventana activa (v1.106):** `_charge_current_tick_needed` corta el tick ANTES de leer MODBUS fuera de (a) valle con `charge_needed` y (b) la ventana de hoy con `pv_estimate > 0` en Solcast (desde el inicio de la primera franja con sol hasta el fin de la última). Fuera de ahí el resultado era siempre IDLE. Fail-open si Solcast falla o viene vacío. Efecto secundario asumido: entre las 08:00 y el amanecer (invierno) ya no se fija la corriente; se fija en el primer tick con sol. La simulación la ignora.
- **Concurrencia**: todas las funciones Playwright (`set_charge_schedule/set_discharge_schedule/set_charge_current/read_inverter_schedule`) van serializadas por `automation._WEB_LOCK` (decorador `@_serialize_web`) — el inversor admite una sola sesión web a la vez, así el controlador (15 min) y el ciclo nocturno no colisionan.
- **Simulación**: `run_charge_current_controller(cfg, simulate=True)` (módulo `app.simulate_charge_current`, botón web "Simular control de corriente") lee y calcula sin tocar el inversor.
- **Persistencia de cambios (v1.57)**: cada cambio EFECTIVO de corriente (cuando `objetivo != actual`) se registra en InfluxDB measurement `corriente_carga` vía `storage.write_charge_current` — un punto con timestamp al segundo del cambio (hora local etiquetada como UTC, igual que el resto de datos de visualización), tag `mode` (VALLE/SOLAR/IDLE) y campos `current_a` (=Fijado, acotado a config)/`calculated_a` (=Calculado, corriente cruda del algoritmo antes de acotar; v1.67)/`previous_a`/`delta_a`/`soc_pct`/`battery_temp_c`/`battery_voltage_v`/`detail`/`verified`/`dry_run`. Pensado para informes posteriores. Un `StorageError` se loguea como WARNING pero no rompe el tick (helper `_record_charge_current_change`). En `dry_run` también se registra, con `dry_run=True` y `verified=False`. No se escribe en simulación ni cuando no hay cambio.
- Parámetros en `config.yaml` sección `charge_current` (ver `config.example.yaml`).

## Interfaz web (`app/web/`)

### Endpoints FastAPI (`server.py`)
| Endpoint | Descripción |
|---|---|
| `GET /` | Dashboard HTML (sustituye `{{VERSION}}` y `{{HOSTNAME}}`) |
| `GET /api/status` | Estado MODBUS del inversor (SOC, potencia, tensión, temp, estados) — refresco 30s |
| `GET /api/forecast` | Forecast Solcast de mañana agrupado por hora (desde caché JSON) |
| `GET /api/today_solar` | Producción solar, consumo casa y flujo de red de hoy: datalogger minuto a minuto, agrupado por hora. Requiere `INVERTER_DEVICE_ID`. Devuelve `current_solar_w`, `total_solar_kwh`, `hours`, `solar_kw`, `current_grid_w` (PacMeter: + importando, - exportando), `current_house_w` (PacGrid). Refresco 60s. |
| `GET /api/params` | Parámetros dinámicos activos: `night_consumption_kwh`, `risk_factor`, origen (dinámico/config) y `*_valid_days` (días válidos en InfluxDB dentro de la ventana). Refresco 10min. |
| `GET /api/solar_history` | Historial forecast vs real desde InfluxDB. Params: `date=YYYY-MM-DD`, `view=day\|week\|month`. Vista semana/mes devuelve medias por hora entre días (`total_p50_kwh` y `total_real_kwh` son "media/día"). Fallback a caché Solcast para el forecast si InfluxDB no tiene datos. |
| `GET /api/charge_current_today` | Cambios de la corriente máxima de carga registrados hoy (measurement `corriente_carga`). Devuelve `changes` (lista ordenada por hora con `hms`, `mode`, `previous_a`, `calculated_a`, `current_a`, `delta_a`, `soc_pct`, `battery_temp_c`, `detail`, `verified`, `dry_run`) y `count`. Refresco 60s. |
| `GET /api/logs` | Últimas N líneas del fichero de log |
| `GET /api/config` | Devuelve el contenido editable de `config.yaml` + lista `env_overrides` con (sección, key, env_var) para los campos sobreescritos por `.env`. No expone secretos. |
| `POST /api/cycle` | Lanza ciclo completo manual (dry_run o real) |
| `POST /api/config` | Aplica `{values: {<seccion>: {<key>: <valor>}}}` a `config.yaml` preservando comentarios (ruamel.yaml round-trip). Valida el YAML completo contra el modelo Pydantic `AppConfig` antes de escribir. Después lo **recarga en caliente** sobre la config viva y reprograma los jobs → `reloaded`/`rescheduled`/`restart_required`. Requiere `web_api_key`. |
| `GET /api/db/export` | Backup consistente de InfluxDB (`influx backup` online sobre el bucket configurado) empaquetado en `.tar.gz` descargable. Requiere `web_api_key`. El token se pasa por env var `INFLUX_TOKEN`, no en argv. |
| `POST /api/backup/run` | Lanza bajo demanda la copia de seguridad externa por SCP (DB + logs + config → servidor remoto, con rotación). Requiere `web_api_key`. Ver sección "Copia de seguridad externa". |
| `POST /api/run/{test}` | Lanza en background un test determinista (`app.test_*`) o un diagnóstico (`app.diag_*`) |
| `GET /api/stream/{job_id}` | SSE stream de logs de un job |

### Dashboard — panel de métricas
8 tiles: SOC batería · Potencia batería · **Producción solar** · **Consumo casa** · **Red** · Tensión · Temperatura · **Corr. carga máx.** (corriente máxima de carga leída de MODBUS 40087, `m-chgcur`).

**Desde v1.89 los tiles Producción solar, Consumo casa y Red se leen por MODBUS** (`/api/status`, refresco 30s), no del datalogger, para que un fallo de este no los deje a 0 W (pasó el 2026-10-04, ver el gotcha del datalogger SDO). Producción = 30034 + 30037; `Consumo casa` = 30079 «Cargas Totales» (v1.90); `Red` muestra `|PacMeter|` (30072) con label "Exportando a red" (verde, < -50) / "Importando de red" (amber, > 50) / "Sin flujo de red". Del datalogger solo salen el subtítulo "X kWh hoy" y las barras verdes del gráfico (`/api/today_solar`), que necesitan histórico; si no hay datos del día, el endpoint devuelve 502 y el subtítulo dice "sin datos del datalogger" en vez de pintar ceros.

### Dashboard — card "Variaciones corriente de carga · hoy" (v1.58, columnas Calculado/Fijado en v1.67)
Tabla bajo el panel de ejecución del dashboard. `loadChargeCurrentToday()` (init + refresco 60s) hace `GET /api/charge_current_today` y pinta una fila por cambio: hora (HH:MM:SS local), modo (VALLE azul / SOLAR ámbar / IDLE gris), **Antes** (`previous_a`), **Calculado** (`calculated_a` — corriente cruda que pidió la fórmula solar/valle antes de acotar), **Fijado** (`current_a` — la que realmente se escribió, acotada a `[floor_a, max_a]`; azul intenso `#4d9dff` para contraste sobre fondo oscuro), Δ (verde si baja, ámbar si sube), SOC, temperatura y motivo (`detail`). Cuando el mínimo/máximo de config recortó el cálculo, Fijado ≠ Calculado y se marca con `·lím`. Marca `(dry)` los cambios en dry_run y `⚠` los no verificados por MODBUS. Registros anteriores a v1.67 no tienen `calculated_a` → Calculado muestra «—». "Sin variaciones de corriente hoy" cuando no hay registros.

### Dashboard — card "Estado inversor"
Además del SOC ring y estados del inversor, muestra dos filas de parámetros del algoritmo:
- **Cons. nocturno**: valor activo (kWh) + badge `din` (dinámico desde InfluxDB) o `X/14d` (días acumulados vs mínimo requerido).
- **Risk factor**: ídem. Badge `din` cuando supera el umbral, `X/14d` mientras se acumula.
- Tooltip en cada badge explica el número de días válidos y la ventana configurada.

**Badges de decisión del ciclo** (bajo el separador, dentro de la card):
- Badge de **carga** (`id="decision-badge"`): "Cargar esta noche" (azul) / "No cargar esta noche" (verde) / "Calculando…" (amber).
- Badge de **descarga** (`id="discharge-badge"`): "Descarga: Bloqueada" (amber) / "Descarga: Permitida" (verde) / "Descarga: —" (amber inicial).
- Cada badge tiene una nota de texto con el motivo debajo.
- **Fuente de datos**: en carga de página se hace `fetch('/api/logs?lines=200')` silencioso para escanear las últimas líneas de log y pre-popular ambos badges con la última decisión del ciclo. Durante un ciclo SSE en curso, `appendLog()` llama a `_updateChargeCard(dec)` / `_updateDischargeCard(dec)` en tiempo real al encontrar líneas `[CARGA]` / `[DESCARGA]`.
- El badge de carga también se actualiza con `updateDecisionBadge()` al cargar el forecast (estimación local sin datos del ciclo real).

### Dashboard — gráfico de forecast
- Cada franja horaria dividida en **dos barras de mitad de ancho** (gap 1px):
  - **Izquierda (amber)**: en las vistas **Hoy** y **Mañana** (v2.10), la solar efectiva que usa la decisión, `(p10·rf + p50·(1−rf))·bias`, con contorno = p50 crudo de Solcast. La calcula `server._algorithm_solar` con las mismas funciones que `decision.py` (`day_rf`, `effective_kwh`): rf del día k desde `operating_day` (suelo 0: hoy es el día que decidió el ciclo de anoche), p10 si es nublado. Campos `alg_kw`, `total_alg_kwh`, `alg_rf`, `alg_k`, `alg_cloudy`, `alg_clarity`. En días pasados y Sem/Mes, p50 crudo con contorno p90: el rf de entonces no se guardó.
  - **Derecha (verde)**: producción real de ese día. Sin datos → placeholder de 2px invisible.
- Escala vertical = max(forecast, actual) para comparación justa.
- Etiqueta de la hora actual en azul/negrita en el eje X (oculta en modo histórico y en vista futura).
- Leyenda visible solo cuando hay datos; labels actualizan con el día seleccionado ("Forecast 3 may (p50)", "Real 3 may"). `↑ hora actual` oculto en días históricos y en la vista de mañana.
- **Tres estados del gráfico** (modelados con `_isFutureView()` / `_isTodayView()` en `index.html`):
  - **Hoy** (`_histMode=true`, `_histDate=hoy`): barras ámbar + verdes (producción real live desde `_todayByHour`), hora actual marcada.
  - **Días pasados** (`_histMode=true`, `_histDate<hoy`): barras ámbar + verdes (real desde InfluxDB via `_histRealByHour`), sin hora actual.
  - **Mañana** (`_histMode=false`): solo barras ámbar (forecast Solcast de mañana). Sin barras verdes, sin hora actual, pie "Real" en "— kWh". Carga vía `loadForecast()` → `/api/forecast`. **No superpone datos de hoy.**
- **Navegación temporal** (botones `‹`/`›` + pestañas Día/Sem/Mes): llama a `GET /api/solar_history`. En vista semana/mes los valores son medias por hora entre días → los totales son "media/día", no suma del período.
- **Footer** (siempre visible, separado por `border-top`): tres columnas lado a lado + Pico a la derecha:
  - "Est. Solcast" (amber 18px mono): forecast p50 crudo de Solcast.
  - "Est. calibrado" (blanco 18px mono): `forecast p50 × solar_bias_factor`. En Hoy/Mañana pasa a "Est. algoritmo" (`total_alg_kwh`, v2.10). El bias se aplica solo al mostrar; el dato persistido en InfluxDB es siempre el forecast crudo (ver `feedback_raw_data_persistence`). El backend devuelve `total_p50_calibrated_kwh` y `solar_bias_factor` en `/api/forecast` y `/api/solar_history`.
  - "Real" (verde 18px mono): producción real de InfluxDB, o live de `/api/today_solar` si es hoy. "— kWh" en gris si sin datos o vista de mañana.
  - En vistas Sem/Mes las tres etiquetas añaden "(media/día)".
  - `loadTodaySolar()` solo actualiza "Real" y re-renderiza cuando `_isTodayView()`, para no sobreescribir vistas históricas ni la vista de mañana.
  - `.f-totals` usa `flex-wrap: wrap` para que las tres columnas se envuelvan limpiamente en móvil.
- **Layout dinámico**: `.card` es flex-column; `.forecast-body` (clase del card-body del forecast) hace `flex: 1` para rellenar la altura disponible; `.forecast-bars` crece con `flex: 1` en lugar de altura fija. Alturas de barras calculadas desde `barsEl.clientHeight` en cada render.

### Pestaña Configuración (v1.47 · reescrita en v1.83)

**El invariante que hay que respetar al tocarla:** modelo Pydantic (`config.py`) ↔ lista blanca `_EDITABLE_FIELDS` (`web/server.py`) ↔ `CONFIG_SCHEMA` (`index.html`) describen el MISMO conjunto de campos. Nada las ataba y divergieron: en v1.82 el form no exponía ni un campo de `charge_current` (17, añadidos entre v1.53 y v1.79) ni de `backup` (11), ni `tariff.weekend_days`/`holidays` — 31 de 73 campos vivían solo en el YAML. `app/test_config_web.py` (botón "Test pestaña Configuración") fija esa correspondencia en las tres direcciones: **al añadir un parámetro a cualquier modelo el test falla** hasta exponerlo en la web o declararlo en `_EXCLUDED_FIELDS` con su motivo.

- **Form generado dinámicamente** desde `CONFIG_SCHEMA` en `index.html` (no hardcoded). Estructura: 6 **grupos colapsables** (decisión de carga · corriente de carga · planificación · integraciones · sistema · backup) → bloques (`section`, `title`, opcional `note`/`warn`) → `fields` con `key`, `label`, `type` (`number`/`text`/`bool`/`select`/`str_nullable`/`int_list`/`date_list`), atributos de validación HTML y `help` (texto de ayuda: la web sustituye al YAML como sitio de edición, y los comentarios del YAML no llegan al form).
- **Carga**: `loadConfigForm()` en init y en "Recargar desde disco". `GET /api/config` devuelve valores, `env_overrides`, `legacy_keys` y `default_keys`.
- **Valor efectivo, no `null`** (v1.83): para una clave ausente del YAML el backend resuelve el default del modelo (`_section_defaults`) y la marca en `default_keys` → badge gris `def`. Antes devolvía `null`: input vacío, guardado bloqueado con "valor numérico inválido", y parámetros que gobiernan el sistema (`temp_gate_enabled`, `house_profile_*`…) invisibles por no estar escritos en el fichero.
- **Guardado dirty-only** (v1.83): `_renderConfigForm` guarda un baseline y `_collectDirty()` envía SOLO los campos modificados. El botón muestra el número de cambios y cada grupo su contador. Antes se enviaban los 44 campos en cada guardado y, como `_cast_value` rechazaba `""` en los tipos `str`, un YAML con `mail_from: ""` (el caso recomendado: el valor vive en `.env`) hacía que cambiar `dry_run` devolviera `400 email.mail_from: valor vacío` **sin escribir nada**. Ahora `""` es válido en `str`; los campos donde vaciar rompería el arranque usan `str_required`.
- **Tipos nuevos** (v1.83): `time_hhmm` valida `HH:MM` antes de escribir (`tariff.schedule_at`, `backup.schedule_at`); `int_list` = `weekend_days` (chips L–D, se escribe en flow style para no ocupar tres líneas); `date_list` = `holidays` (chips con alta/baja; las fechas se escriben **entrecomilladas** o YAML las relee como `datetime.date`). `tariff.periods` sigue fuera: única estructura anidada, no cambia nunca.
- **Validación**: el backend serializa a JSON, normaliza `tariff.holidays` a strings y construye `AppConfig(**plain)`; si falla, 400 sin escribir. Es la autoritativa. `_validateConfig()` duplica en cliente las invariantes ya modeladas (`window_days ≥ min_days_in_window`, `floor_a ≤ max_a`, `balance_soc_pct < max_soc_pct`, obligatorios del backup, formato de horas) solo para señalar el campo concreto y abrir su grupo, en vez de soltar un `ValidationError` crudo al pie.
- **Persistencia**: `ruamel.yaml` round-trip → preserva comentarios, orden y formato; solo toca las claves recibidas. Requiere `./config.yaml:/app/config.yaml` SIN `:ro` en `docker-compose.yml` (v1.47).
- **Secretos**: api_keys, passwords, tokens y `INFLUXDB_TOKEN` NO están en `_EDITABLE_FIELDS` — solo en `.env`. Los campos de host (IP inversor, host SMTP) tampoco. `test_config_web` comprueba además que ninguna clave con `password`/`token`/`api_key`/`secret`/`username` se cuele en la lista blanca.
- **Aplicar cambios (v1.87: en caliente)**: `POST /api/config`, tras escribir el YAML, llama a `_hot_reload_config()` → `config.reload_config(cfg)` (relee el fichero con `load_config`, así los overrides de `.env` mandan igual que en el arranque, y lo vuelca sobre el `AppConfig` VIVO con `apply_in_place`) + `logging.getLogger().setLevel(...)` + `scheduler.reschedule(cfg)`. La respuesta trae `reloaded`, `rescheduled` y `restart_required`, y la web lo dice en el mensaje de guardado.
  - **Mutación in-place, no sustitución**: hay UN solo `AppConfig` repartido por referencia (closure de `create_app`, `args=[cfg]` de cada job, hilos de arranque, `CycleEmailNotifier.cfg` = el `EmailConfig`). Devolver un objeto nuevo dejaría a todos leyendo el viejo; `apply_in_place` recorre `model_fields` recursivamente y conserva la identidad de cada submodelo.
  - **Siguen exigiendo `make restart`** (`config.HOT_RELOAD_EXCLUDED`): `system.web_port`, `system.web_enabled`, `system.log_file`, `system.timezone` — el hilo de uvicorn, el `FileHandler` y el `BlockingScheduler` ya están construidos. Se copian igualmente al objeto (la config en memoria no debe diverger del fichero) y se devuelven en `restart_required`.
  - **`reschedule` borra y vuelve a registrar** todos los jobs (`scheduler._register_jobs`, extraído de `start_scheduler` en v1.87): así desaparecen los que dejan de aplicar (una hora de `schedule_recheck_at` que se quita, el backup deshabilitado). El job `charge_current` vuelve a entrar con su `next_run_time` ≈ 20s → un cambio de `floor_a`/`margin` se nota enseguida. La tz se conserva de la del arranque (`_TIMEZONE`).
  - **Fail-safe**: `reload_config` construye el `AppConfig` completo antes de tocar nada (YAML inválido → excepción, config viva intacta). El fichero ya está escrito cuando se llama, así que un fallo de recarga no invalida el guardado: se devuelve `warning` y queda el reinicio. `rescheduled: false` no es error — significa que ese proceso no tiene scheduler (uvicorn suelto en dev, tests).
  El YAML editado queda persistido en el host porque es bind mount.
- **Exportar BD (v1.48)**: botón "Exportar BD" → `exportDb()` hace `GET /api/db/export` con cabecera `X-API-Key`, recibe el `.tar.gz` como blob y dispara la descarga en el navegador (nombre `influxdb-<bucket>-<timestamp>.tar.gz`). Solo export; el import/restore se descartó por ser destructivo (reemplaza el bucket) — se hace a mano si hace falta.

### Diseño responsive
**Contenido centrado en pantallas anchas (v1.48):** las barras `.header` y `.nav` ocupan todo el ancho (chrome full-bleed: background + border de lado a lado), pero su contenido va en wrappers `.header-inner` / `.nav-inner` con `max-width: var(--maxw)` (1400px) + `margin: 0 auto`. `.main` usa el mismo `--maxw` + `margin: 0 auto`. Así el contenido de las tres bandas (logo/botones, pestañas, paneles) queda alineado y centrado en la ventana cuando sobra anchura, sin que el logo quede pegado a la izquierda. El padding lateral (y el scroll horizontal del nav en móvil) viven en los `-inner`, no en las barras.

Dos breakpoints en `index.html`:
- **≤ 800px** (tablet / landscape phone): `grid-7` → 4 cols; `grid-3` → 2 cols; padding reducido.
- **≤ 600px** (portrait phone): `grid-7` → 2 cols; `grid-2` → 1 col (cards apiladas); `grid-3` y `cfg-grid` → 1 col; header compacto (oculta hostname, estado central y reloj); nav con scroll horizontal silencioso (`.nav-inner`); run panel apilado; log 240px; tabla historial con scroll horizontal.

### Gotcha datalogger para visualización
`/api/today_solar` lee datos parciales del día actual — correcto para visualización. Solo se evita el día actual para stats diarias en InfluxDB (datos incompletos).

### Gotcha `night_consumption_kwh` en InfluxDB
El campo `night_consumption_kwh` en `stats_diarias` se añadió en v1.25. Registros anteriores no lo tienen → el contador de días válidos arranca desde cero aunque haya meses de `stats_diarias`. El risk factor usa `solar_kwh` (campo original) y acumula datos más rápido.

## Tests y diagnósticos (separados en v1.84)

Dos familias con propósitos distintos; el prefijo lo dice:

- **`test_*`** — deterministas: no tocan inversor, Solcast ni InfluxDB. **Un fallo es siempre una regresión del código.** Son `decision`, `charge_current`, `charge_current_scenarios`, `logger_reader`, `config`, `config_web`, `storage`, `notifier`, `scheduler`, `schedule_modbus` (decodificación de los bits de 6.3.1/6.3.2, v1.96), `inverter_writes` (qué se escribe y qué se verifica por MODBUS en cada sección, y el reintento; v2.12), `solcast` (errores de red y fallback a caché caducada, v1.100) y `backup_watch` (vigilancia del backup: un email por incidencia, aviso de backup parado, recuperación; v1.101) y `cycle_params` (las re-evaluaciones reutilizan los parámetros del ciclo de las 23:55; v2.13).
- **`diag_*`** — necesitan hardware o internet y solo imprimen lo que encuentran (`diag_inverter`, `diag_solcast`, `diag_automation`, más el ya existente `diag_forecast_bias` y `diag_need_margin`, v2.06: mide sobre el histórico si `safety_margin_kwh` cubre el error de la energía necesaria a las 08:00 y del consumo nocturno, y el sesgo de Solcast por franja; repetirlo en invierno). No afirman nada: un fallo suyo significa que el equipo no responde. **No los uses como red de seguridad.**
- **`run_cycle.py`** (antes `test_main.py`) — no es un test: `POST /api/cycle` lo lanza como subproceso, así que es camino de producción.

**`make test`** ejecuta la batería determinista en un solo contenedor y devuelve código de salida agregado. No hay CI: si tocas lógica, pásalo antes de commitear.

Las claves de `POST /api/run/{test}` se mantienen estables aunque el módulo se renombre (`inverter` → `app.diag_inverter`). La única que cambió es `main` → `cycle`.

**Huecos conocidos** (ver ARCHITECTURE §9.7): `backup.py` y los perfiles de etiquetas de `automation.py` no tienen ningún test (las descripciones de escritura sí, desde v2.12: `test_inverter_writes`). De `scheduler.py` quedan fuera `start_scheduler` (arranca un `BlockingScheduler` real) y los wrappers `_run_*_job`; el resto lo cubre `test_scheduler` desde v1.87 con un doble que solo apunta las llamadas a `add_job`.

**El email depende del FORMATO del log.** `notifier.py` monta las tarjetas parseando las líneas `[CARGA]`/`[DESCARGA]` de `decision.py` (y de `[CARGA]` saca también el `→ alba N%` de la fila «SOC esperado al alba», v1.104). Desde v1.105 las tarjetas muestran los datos como «Etiqueta: valor» (`_DETAIL_LABELS`, solo al pintar: el one-liner del log no cambia, porque lo parsean el notifier y la web) y la tabla ANTES/DESPUÉS de las de `main.py`, con expresiones regulares. No es una interfaz declarada: cambiar un prefijo, una tilde o un separador deja el email mudo sin que falle nada. `test_notifier` genera el log con los generadores reales para que ese cambio rompa el test — comprobado por mutación: `[CARGA] SÍ` → `[CARGA] SI` basta para perder la tarjeta.

**`storage.py` se prueba sin InfluxDB** interceptando `_query` (lecturas) y `_write_points` (escrituras), que son los dos únicos puntos de entrada. Si añades una consulta, hazla pasar por `_query` o quedará fuera de los tests — en v1.86 hubo que unificar `_forecast_real_pairs`, que abría su propio cliente, para poder cubrir el JOIN.

**Al tocar el controlador de corriente:** los escenarios de `test_charge_current_scenarios` pasan `window` (el `SolarWindow` con el excedente por franja). Si cambias la firma, actualízalos — en v1.72 se cambió y no se hizo, y hasta v1.85 los doce escenarios recorrieron el fallback lineal creyendo probar la simulación. El síntoma era invisible: el cuadro impreso seguía anunciando el excedente que ya no entraba en el cálculo.

## Repositorio y git
- **origin** (principal): `git@git.metafrase.net:scresp0/recarga-bateria-ingeteam.git` (Gitea autohospedado)
- **github** (espejo): `git@github.com:scresp0/ingeteam-solar-manager.git`

Flujo habitual: trabajar en rama feature → merge `--no-ff` a `main` → `git push origin main`.

## Convenciones
- `dry_run: true` en config → toda la lógica se ejecuta pero no se toca el inversor
- Los previews HTML del email NO se commitean — solo `notifier.py`
- Archivos sensibles gitignoreados: `config.yaml`, `.env`, `app/logs/`, `influxdb/`
