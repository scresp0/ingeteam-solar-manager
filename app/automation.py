"""
automation.py — automatización Playwright para configurar y leer la programación
horaria de carga/descarga de baterías en la interfaz web del inversor Ingeteam.

Ruta de navegación:
  Login → Configuración → Ajustes avanzados →
  6.3.1- Programación Horaria: Carga de Batería desde Red → Leer/Escribir
  6.3.2- Programación Horaria: Descarga de Batería → Leer/Escribir

Campos en la tabla — 6.3.1 (textos exactos de las etiquetas):
  "Programación Horaria 1: Modo"  → select   (antes "...: Carga de baterías desde la Red")
  "SOC Grid 1: Carga máxima para mantener las baterías desde la Red" → input
  "Hora On"    (aparece 2 veces, una por cada programación) → input
  "Minuto On"  (ídem) → input
  "Hora Off"   (ídem) → input
  "Minuto Off" (ídem) → input
  "Programación Horaria 2: Modo"  → select
  "SOC Grid 2: Carga máxima para mantener las baterías desde la Red" → input

Campos en la tabla — 6.3.2 (textos exactos de las etiquetas):
  "Programación Horaria 1: Modo"  → select   (antes "...: Descarga de baterías")
  "Hora On"    (aparece 2 veces, una por cada programación) → input
  "Minuto On"  (ídem) → input
  "Hora Off"   (ídem) → input
  "Minuto Off" (ídem) → input
  "Programación Horaria 2: Modo"  → select

Opciones del desplegable de tipo:
  0 = Desactivado
  1 = Toda la semana
  2 = Entre semana (L-V)
  3 = Fin de semana (S-D)

Diseño de bloqueo de descarga (6.3.2) — la franja Hora On→Off es cuando la
descarga está PERMITIDA, no bloqueada (ver constantes DISC_*):
  discharge_blocked=False → Prog 1 = Desactivado, Prog 2 = Desactivado (libre)
  discharge_blocked=True  → Prog 1 = Entre semana (L-V), 08:00–23:59 (bloquea valle)
                            Prog 2 = Fin de semana (S-D), 00:00–00:01 (bloquea 24h)

Corriente máxima de carga (sección 1.2 Parámetros Batería con BMS):
  campo "Corriente Máxima de Carga (A)" — input directo de amperios (1–66).
  Solo escritura por aquí; la lectura/verificación se hace por MODBUS (holding 40087).
"""

import functools
import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright, Page, TimeoutError as PlaywrightTimeout

from app.config import InverterConfig
from app.decision import soc_setpoint

logger = logging.getLogger(__name__)

# El inversor admite UNA sola sesión web a la vez (igual que su MODBUS). Este lock
# serializa todas las operaciones Playwright para que el controlador de corriente
# (cada 15 min) y el ciclo nocturno no abran sesiones simultáneas y colisionen.
_WEB_LOCK = threading.Lock()


def _serialize_web(fn):
    """Serializa el acceso a la web del inversor (una sesión Playwright a la vez)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _WEB_LOCK:
            return fn(*args, **kwargs)
    return wrapper

# ---------------------------------------------------------------------------
# Estado persistente de la programación aplicada al inversor
# ---------------------------------------------------------------------------

_STATE_FILE = "/app/logs/inverter_schedule_state.json"


@dataclass
class _ScheduleState:
    charge_needed: bool = False
    target_soc_pct: int = 0
    discharge_blocked: bool = False


@dataclass
class ScheduleState:
    """Estado de programación leído directamente del inversor vía web."""
    charge_active: bool
    charge_soc_pct: int      # SOC objetivo configurado (0 si desactivado)
    discharge_blocked: bool
    # False si la config de 6.3.2 no es ninguna de las dos canónicas (libre /
    # bloqueo canónico) — p.ej. el horario invertido de versiones <=1.50. Fuerza
    # la reescritura aunque discharge_blocked coincida con la decisión.
    discharge_recognized: bool = True
    # v2.09 — carga de reserva de día valle: Prog 2 (S-D) de 6.3.1 hasta las 23:59
    # en vez de 07:59. Solo lo decodifica la lectura MODBUS; fuera de la comparación
    # para que diag_automation (web vs MODBUS) no lo marque como discrepancia.
    charge_all_day: bool = field(default=False, compare=False)
    # SOC Grid 2 (Prog 2, S-D) de 6.3.1. Solo lo lee MODBUS (None por web). Hasta
    # v2.11 no se leía: si se quedaba distinto de SOC Grid 1 no se detectaba.
    charge_soc_2_pct: Optional[int] = field(default=None, compare=False)

    def charge_str(self) -> str:
        if not self.charge_active:
            return "DESACTIVADA"
        soc = f"SOC {self.charge_soc_pct}%"
        if self.charge_soc_2_pct is not None and self.charge_soc_2_pct != self.charge_soc_pct:
            soc += f" · S-D {self.charge_soc_2_pct}%"
        return f"ACTIVA ({soc}" + (", hasta 23:59)" if self.charge_all_day else ")")

    def discharge_str(self) -> str:
        return "BLOQUEADA" if self.discharge_blocked else "LIBRE"


def _load_schedule_state(path: str = _STATE_FILE) -> Optional[_ScheduleState]:
    """Lee el último estado de programación aplicado desde disco."""
    try:
        data = json.loads(Path(path).read_text())
        return _ScheduleState(
            charge_needed=bool(data.get("charge_needed", False)),
            target_soc_pct=int(data.get("target_soc_pct", 0)),
            discharge_blocked=bool(data.get("discharge_blocked", False)),
        )
    except Exception:
        return None


def _save_schedule_state(state: _ScheduleState, path: str = _STATE_FILE) -> None:
    """Persiste el estado de programación aplicado al inversor."""
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "charge_needed": state.charge_needed,
            "target_soc_pct": state.target_soc_pct,
            "discharge_blocked": state.discharge_blocked,
        }, indent=2))
    except Exception as e:
        logger.warning(f"No se pudo guardar estado de programación: {e}")

# Horario valle a programar (6.3.1 carga)
VALLEY_HOUR_ON  = 0
VALLEY_MIN_ON   = 1
VALLEY_HOUR_OFF = 7
VALLEY_MIN_OFF  = 59
# v2.09 — carga de reserva en día valle: Prog 2 (S-D) cubre el día entero
ALL_DAY_HOUR_OFF = 23
ALL_DAY_MIN_OFF  = 59

# Valores del desplegable
SCHEDULE_DISABLED = "0"  # Desactivado
SCHEDULE_ALLWEEK  = "1"  # Toda la semana
SCHEDULE_WEEKDAY  = "2"  # Entre semana (L-V)
SCHEDULE_WEEKEND  = "3"  # Fin de semana (S-D)

# Etiquetas ESTABLES entre firmwares (no dependen del perfil):
#   - SOC Grid conserva el texto largo en todas las versiones conocidas.
#   - Hora On/Off y Minuto On/Off aparecen dos veces — se localizan por índice.
LABEL_SOC_1  = "SOC Grid 1: Carga máxima para mantener las baterías desde la Red"
LABEL_SOC_2  = "SOC Grid 2: Carga máxima para mantener las baterías desde la Red"


# ---------------------------------------------------------------------------
# Perfiles de etiquetas por versión de firmware (6.3.1 / 6.3.2)
# ---------------------------------------------------------------------------
# La única etiqueta que ha cambiado entre firmwares es la fila del SELECT de
# "Programación Horaria N": antes decía "...: Carga de baterías desde la Red" (6.3.1)
# y "...: Descarga de baterías" (6.3.2); desde ABH1007AD dice "...: Modo" en ambas
# secciones (verificado por dump del DOM el 2026-07-11). El resto de campos (SOC Grid,
# Hora/Minuto On/Off) son estables. Por eso el perfil solo modela esas 4 etiquetas.
#
# Solo el perfil "Modo" (ABH1007AD, ABH1007AE y ABH1007AG) está verificado en vivo; el perfil "legacy"
# documenta las etiquetas anteriores (histórico, sin inversor viejo para verificar).
# Firmware desconocido → se usa DEFAULT (el más reciente) con un WARNING para revisar.

@dataclass(frozen=True)
class LabelProfile:
    """Etiquetas de los selects de Programación Horaria que varían por firmware."""
    name: str
    charge_prog_1: str   # 6.3.1 Programación 1
    charge_prog_2: str   # 6.3.1 Programación 2
    disc_prog_1: str     # 6.3.2 Programación 1
    disc_prog_2: str     # 6.3.2 Programación 2


_PROFILE_MODO = LabelProfile(
    name="modo",
    charge_prog_1="Programación Horaria 1: Modo",
    charge_prog_2="Programación Horaria 2: Modo",
    disc_prog_1="Programación Horaria 1: Modo",
    disc_prog_2="Programación Horaria 2: Modo",
)
_PROFILE_LEGACY = LabelProfile(
    name="legacy",
    charge_prog_1="Programación Horaria 1: Carga de baterías desde la Red",
    charge_prog_2="Programación Horaria 2: Carga de baterías desde la Red",
    disc_prog_1="Programación Horaria 1: Descarga de baterías",
    disc_prog_2="Programación Horaria 2: Descarga de baterías",
)

# Mapa firmware exacto → perfil. Añadir aquí cada versión conocida.
FIRMWARE_PROFILES: dict[str, LabelProfile] = {
    "ABH1007AD": _PROFILE_MODO,
    "ABH1007AE": _PROFILE_MODO,   # mismas etiquetas; lectura y escritura verificadas en vivo el 2026-10-03
    "ABH1007AG": _PROFILE_MODO,   # ídem el 2026-10-21 (DSP ABH1006AD); mapa sin cambios en lo que usa la app
}
# Perfil por defecto para firmware desconocido/no leído: el más reciente verificado.
DEFAULT_PROFILE = _PROFILE_MODO

# Perfil activo del proceso, configurable al arrancar con configure_active_profile().
# Las funciones web usan este perfil salvo que se les pase uno explícito.
_ACTIVE_PROFILE = DEFAULT_PROFILE


def resolve_label_profile(firmware: Optional[str]) -> LabelProfile:
    """Devuelve el LabelProfile para una versión de firmware.

    Firmware conocido → su perfil. Desconocido → DEFAULT (más reciente) con WARNING.
    firmware=None (no se pudo leer) → DEFAULT sin warning ruidoso (solo debug)."""
    if firmware is None:
        logger.debug("Firmware no leído — usando perfil de etiquetas por defecto "
                     f"'{DEFAULT_PROFILE.name}'")
        return DEFAULT_PROFILE
    profile = FIRMWARE_PROFILES.get(firmware)
    if profile is None:
        logger.warning(
            f"Firmware '{firmware}' no reconocido — usando perfil de etiquetas más "
            f"reciente '{DEFAULT_PROFILE.name}'. Verifica las etiquetas de 6.3.1/6.3.2 "
            "si la web ha cambiado y añade el firmware a FIRMWARE_PROFILES."
        )
        return DEFAULT_PROFILE
    return profile


def configure_active_profile(firmware: Optional[str]) -> LabelProfile:
    """Fija el perfil de etiquetas activo del proceso a partir del firmware leído.
    Se llama una vez al arrancar (tras read_firmware_version). Devuelve el perfil."""
    global _ACTIVE_PROFILE
    _ACTIVE_PROFILE = resolve_label_profile(firmware)
    logger.info(f"Perfil de etiquetas activo: '{_ACTIVE_PROFILE.name}' "
                f"(firmware={firmware or 'desconocido'})")
    return _ACTIVE_PROFILE


def _profile(profile: Optional[LabelProfile]) -> LabelProfile:
    """Resuelve el perfil a usar: el explícito si se pasa, si no el activo del proceso."""
    return profile if profile is not None else _ACTIVE_PROFILE


class AutomationError(Exception):
    """Error durante la automatización de la interfaz web."""


@contextmanager
def _browser_page(cfg: InverterConfig):
    """
    Abre navegador/contexto/página de Playwright con la configuración estándar
    (flags headless para Linux sin entorno gráfico, locale/timezone españoles,
    timeout de `cfg.browser_timeout_seconds`) y cierra context/browser al salir,
    incluso si el bloque `with` lanza una excepción.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-first-run",
                "--no-zygote",
                "--single-process",
            ],
        )
        context = browser.new_context(
            ignore_https_errors=True,
            locale="es-ES",
            timezone_id="Europe/Madrid",
        )
        page = context.new_page()
        page.set_default_timeout(cfg.browser_timeout_seconds * 1000)
        try:
            yield page
        finally:
            context.close()
            browser.close()


# ---------------------------------------------------------------------------
# Escritura verificada (v2.12): UNA función para todas las secciones
# ---------------------------------------------------------------------------
# Cada escritura se describe como datos (`SectionWrite`): la sección de la web, los
# campos a rellenar y, en CADA campo, el holding register (y los bits) donde el
# inversor lo guarda. `write_verified` rellena la web, pulsa Escribir y comprueba
# por MODBUS que todos los campos quedaron con su valor; si no, reintenta una vez
# y, si sigue sin cuadrar, lanza AutomationError. Como el registro va en el propio
# campo, una escritura nueva no puede quedarse sin verificar.
#
# Por qué por MODBUS y no fiándose de la respuesta de la web: el 2026-11-16 la web
# contestó «success» a una escritura de 6.3.1 que dejó SOC Grid 1 en 71 y solo
# cambió SOC Grid 2. La web solo envía los campos que cree cambiados, y la
# respuesta confirma lo enviado, no lo que se pretendía. Hasta v2.11 cada sección
# verificaba a su manera (6.3.2 releyendo la web, 1.2 y 6.3 por MODBUS desde
# main.py) y 6.3.1 no verificaba nada.
#
# Mapa de registros: `GET /inverter/map/1` (firmware ABH1007AG), comprobado en vivo
# el 2026-11-16. Las horas van empaquetadas como hora·256 + minuto.

@dataclass(frozen=True)
class Reg:
    """Holding register 4xxxx. `start`/`length` acotan los bits cuando el registro
    está empaquetado (modos de 6.3.1/6.3.2, que comparten 40101 con otros campos;
    horas = hora·256 + minuto)."""
    addr: int
    start: int = 0
    length: int = 16

    def get(self, raw: int) -> int:
        return (raw >> self.start) & ((1 << self.length) - 1)


def _hour(addr: int) -> Reg:
    return Reg(addr, 8, 8)


def _minute(addr: int) -> Reg:
    return Reg(addr, 0, 8)


@dataclass(frozen=True)
class WebField:
    label: str            # texto de la fila en la tabla de la web
    value: int
    reg: Reg              # dónde lo guarda el inversor (verificación por MODBUS)
    index: int = 0        # n-ésima fila con esa etiqueta ("Hora On" sale dos veces)
    select: bool = False  # desplegable (modo) en vez de casilla


@dataclass(frozen=True)
class SectionWrite:
    what: str                     # nombre para el log ("6.3.1", "SOC Min"…)
    section: str                  # texto del enlace de la sección en Ajustes avanzados
    fields: tuple[WebField, ...]


def _schedule_fields(mode_label: str, mode: str, mode_reg: Reg, index: int,
                     on: tuple[int, int, int], off: tuple[int, int, int]) -> list[WebField]:
    """Modo + Hora/Minuto On/Off de una programación horaria. `on`/`off` =
    (hora, minuto, registro)."""
    (h_on, m_on, r_on), (h_off, m_off, r_off) = on, off
    return [
        WebField(mode_label, int(mode), mode_reg, select=True),
        WebField("Hora On",    h_on,  _hour(r_on),    index),
        WebField("Minuto On",  m_on,  _minute(r_on),  index),
        WebField("Hora Off",   h_off, _hour(r_off),   index),
        WebField("Minuto Off", m_off, _minute(r_off), index),
    ]


def charge_schedule_write(charge_needed: bool, soc: int, profile: LabelProfile,
                          weekend_all_day: bool = False) -> SectionWrite:
    """6.3.1. Prog 1 L-V y Prog 2 S-D, 00:01–07:59 (Prog 2 hasta 23:59 con
    weekend_all_day: carga de reserva de día valle, v2.09). Desactivar = solo los
    modos."""
    mode_1, mode_2 = Reg(40101, 5, 2), Reg(40134, 1, 2)
    if not charge_needed:
        return SectionWrite("6.3.1", "6.3.1", (
            WebField(profile.charge_prog_1, int(SCHEDULE_DISABLED), mode_1, select=True),
            WebField(profile.charge_prog_2, int(SCHEDULE_DISABLED), mode_2, select=True),
        ))
    off_2 = (ALL_DAY_HOUR_OFF, ALL_DAY_MIN_OFF) if weekend_all_day else (VALLEY_HOUR_OFF, VALLEY_MIN_OFF)
    return SectionWrite("6.3.1", "6.3.1", tuple(
        _schedule_fields(profile.charge_prog_1, SCHEDULE_WEEKDAY, mode_1, 0,
                         (VALLEY_HOUR_ON, VALLEY_MIN_ON, 40118),
                         (VALLEY_HOUR_OFF, VALLEY_MIN_OFF, 40119))
        + [WebField(LABEL_SOC_1, soc, Reg(40120))]
        + _schedule_fields(profile.charge_prog_2, SCHEDULE_WEEKEND, mode_2, 1,
                           (VALLEY_HOUR_ON, VALLEY_MIN_ON, 40062), (*off_2, 40063))
        + [WebField(LABEL_SOC_2, soc, Reg(40064))]
    ))


def discharge_schedule_write(discharge_blocked: bool, profile: LabelProfile) -> SectionWrite:
    """6.3.2. Libre = ambos modos Desactivado. Bloqueo = franjas en que SÍ se permite
    descargar (ver DISC_*): L-V 08:00–23:59, S-D 00:00–00:01."""
    mode_1, mode_2 = Reg(40101, 10, 2), Reg(40101, 12, 2)
    if not discharge_blocked:
        return SectionWrite("6.3.2", "6.3.2", (
            WebField(profile.disc_prog_1, int(SCHEDULE_DISABLED), mode_1, select=True),
            WebField(profile.disc_prog_2, int(SCHEDULE_DISABLED), mode_2, select=True),
        ))
    return SectionWrite("6.3.2", "6.3.2", tuple(
        _schedule_fields(profile.disc_prog_1, SCHEDULE_WEEKDAY, mode_1, 0,
                         (DISC_WEEKDAY_ON_H, DISC_WEEKDAY_ON_M, 40121),
                         (DISC_WEEKDAY_OFF_H, DISC_WEEKDAY_OFF_M, 40122))
        + _schedule_fields(profile.disc_prog_2, SCHEDULE_WEEKEND, mode_2, 1,
                           (DISC_WEEKEND_ON_H, DISC_WEEKEND_ON_M, 40065),
                           (DISC_WEEKEND_OFF_H, DISC_WEEKEND_OFF_M, 40066))
    ))


def charge_current_write(amps: int) -> SectionWrite:
    """1.2 Parámetros Batería con BMS: corriente máxima de carga (A)."""
    return SectionWrite("corriente de carga", LABEL_SECTION_BATTERY_PARAMS, (
        WebField(LABEL_CHARGE_CURRENT_MAX, amps, Reg(40087)),
    ))


def min_soc_write(min_pct: int, recovery_pct: int) -> SectionWrite:
    """6.3 Parámetros Autoconsumo: SOC Min y SOC Recovery, en una sola escritura."""
    return SectionWrite("SOC Min", LABEL_SECTION_SELF_CONSUMPTION, (
        WebField(LABEL_SOC_MIN, min_pct, Reg(40126)),
        WebField(LABEL_SOC_RECOVERY, recovery_pct, Reg(40131)),
    ))


def _navigate_to_section(page: Page, section: str) -> None:
    """Configuración → Ajustes avanzados → `section`, y pulsa Leer (carga los valores
    del inversor y habilita Escribir). Leer = btn-success, por clase: independiente
    del idioma."""
    _open_ajustes_avanzados(page)
    page.locator(f"text={section}").first.click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(1000)
    page.locator("button.btn-success").click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(2000)
    logger.debug(f"En la sección {section}")


def _field_element(page: Page, f: WebField):
    rows = page.locator("table tr").filter(has_text=f.label).all()
    if len(rows) <= f.index:
        raise AutomationError(
            f"No se encuentra la fila '{f.label}' [{f.index}] ({len(rows)} con esa etiqueta)")
    return rows[f.index].locator("select" if f.select else "input").first


def _same_value(current: str, value: int) -> bool:
    try:
        return int(float(current)) == value
    except (TypeError, ValueError):
        return False


def _fill_field(page: Page, f: WebField) -> bool:
    """Pone el valor en la web (Vue: type + eventos input/change). Devuelve False si
    ya lo tenía."""
    el = _field_element(page, f)
    if _same_value(el.input_value(), f.value):
        return False
    if f.select:
        el.select_option(value=str(f.value))
        el.dispatch_event("change")
    else:
        el.click(click_count=3)
        el.press("Control+a")
        el.press("Backspace")
        el.type(str(f.value))
        el.dispatch_event("input")
        el.dispatch_event("change")
    logger.debug(f"  '{f.label[:40]}' [{f.index}] → {f.value}")
    return True


@_serialize_web
def _web_write(cfg: InverterConfig, w: SectionWrite, dry_run: bool) -> list[str]:
    """Una sesión web: rellena la sección y pulsa Escribir. Devuelve lo que se envió
    al inversor (para el log si la verificación falla). No escribe si la web ya tenía
    todos los valores."""
    with _browser_page(cfg) as page:
        try:
            writes = _capture_holding_writes(page)
            _login(page, cfg)
            _navigate_to_section(page, w.section)
            _read_current_values(page)
            changed = [f for f in w.fields if _fill_field(page, f)]
            if dry_run:
                logger.info(f"[DRY RUN] {w.what}: valores rellenados — NO se pulsa Escribir")
            elif not changed:
                logger.info(f"{w.what}: la web ya tiene esos valores — no se pulsa Escribir")
            else:
                _click_write_confirmed(page, w.what)
            return writes
        except PlaywrightTimeout as e:
            raise AutomationError(f"Timeout en la interfaz web ({w.what}): {e}") from e
        except AutomationError:
            raise
        except Exception as e:
            raise AutomationError(f"Error inesperado escribiendo {w.what}: {e}") from e


def _mismatches(w: SectionWrite, raw: dict[int, int]) -> list[str]:
    return [f"{f.label[:30]}[{f.index}] {f.value}≠{f.reg.get(raw[f.reg.addr])} ({f.reg.addr})"
            for f in w.fields if f.reg.get(raw[f.reg.addr]) != f.value]


def write_verified(cfg: InverterConfig, w: SectionWrite, dry_run: bool = False,
                   *, web_write=None, read_regs=None) -> None:
    """Escribe `w` por la web y verifica cada campo por MODBUS. Si algún campo no
    quedó como se pretendía, reintenta una vez (sesión nueva) y, si sigue igual,
    lanza AutomationError con lo que se envió al inversor. Con dry_run solo rellena.

    Un error de la web en el primer intento (p. ej. el timeout del 2026-11-19 en 6.3.2)
    cuenta igual: se comprueba por MODBUS y, si no quedó, se reintenta.

    `web_write`/`read_regs` se inyectan en los tests; por defecto, Playwright y
    `inverter.read_holding`."""
    web_write = web_write or _web_write
    if read_regs is None:
        from app.inverter import read_holding as read_regs   # diferido: inverter importa de aquí
    msg = ""
    for attempt in (1, 2):
        try:
            sent = web_write(cfg, w, dry_run)
        except AutomationError as e:
            # Un fallo de la web (timeout, Escribir que no se habilita…) no dice si la
            # escritura llegó: se mira en MODBUS y, si no cuadra, se reintenta.
            if dry_run or attempt == 2:
                raise
            logger.warning(f"{w.what}: {e} — compruebo por MODBUS")
            sent = [f"error en la web: {e}"]
        if dry_run:
            return
        try:
            raw = read_regs(cfg, sorted({f.reg.addr for f in w.fields}))
        except Exception as e:
            raise AutomationError(f"{w.what}: no se pudo verificar por MODBUS: {e}") from e
        bad = _mismatches(w, raw)
        if not bad:
            logger.info(f"{w.what} verificada por MODBUS ({len(w.fields)} campos)")
            return
        msg = (f"{w.what}: el inversor no quedó como se pretendía: {', '.join(bad)} — "
               f"enviado: {_describe_writes(sent)}")
        if attempt == 1:
            logger.warning(msg + " — reintentando")
    raise AutomationError(msg + " (también tras reintentar)")


def set_charge_schedule(
    cfg: InverterConfig,
    charge_needed: bool,
    target_soc_pct: float = 0.0,
    dry_run: bool = False,
    profile: Optional[LabelProfile] = None,
    weekend_all_day: bool = False,
) -> None:
    """Configura 6.3.1 (ver `charge_schedule_write`) y la verifica por MODBUS.
    Lanza AutomationError si no se puede o no queda como se pretendía."""
    soc = soc_setpoint(target_soc_pct) if charge_needed else 0
    action = f"SOC objetivo = {soc}%" if charge_needed else "DESACTIVAR carga de red"
    logger.info(f"{'[DRY RUN] ' if dry_run else ''}Configurando carga horaria: {action}")
    write_verified(cfg, charge_schedule_write(charge_needed, soc, _profile(profile),
                                              weekend_all_day), dry_run)
    if not dry_run:
        state = _load_schedule_state() or _ScheduleState()
        state.charge_needed = charge_needed
        state.target_soc_pct = soc
        _save_schedule_state(state)
        logger.info(f"Programación horaria guardada (SOC={soc}%)")


# ---------------------------------------------------------------------------
# Pasos de navegación
# ---------------------------------------------------------------------------

def _login(page: Page, cfg: InverterConfig) -> None:
    """Fuerza el login navegando directamente a la URL de login."""
    login_url = cfg.web_url.rstrip("/") + "/#/login"
    logger.debug(f"Abriendo login: {login_url}")
    page.goto(login_url)
    page.wait_for_load_state("networkidle")

    # Esperar a que Vue renderice el formulario
    try:
        page.wait_for_selector("input[placeholder='user']", timeout=15000)
    except Exception:
        page.screenshot(path="/app/logs/screenshot_login_error.png")
        raise AutomationError(
            "No apareció el formulario de login. "
            "Captura guardada en /app/logs/screenshot_login_error.png"
        )

    logger.debug("Rellenando credenciales")
    page.locator("input[placeholder='user']").fill(cfg.username)
    page.locator("input[placeholder='password']").fill(cfg.password)
    page.locator("button.btn-info.ml-auto").click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(1000)
    logger.debug("Login completado")


def _open_ajustes_avanzados(page: Page) -> None:
    """
    Clic en "Configuración" (menú lateral) y luego en "Ajustes avanzados" (vía
    JavaScript, independiente del idioma). Punto de entrada común a toda
    navegación 6.3.1/6.3.2/1.2 — cada caller hace su propio clic final de sección.
    """
    # Navegación por clics secuenciales — Vue necesita los clics para montar componentes
    logger.debug("Clic en Configuración (menú lateral)")
    page.wait_for_selector("text=Configuración", timeout=15000)
    page.locator("text=Configuración").first.click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(3000)

    # Clic en "Ajustes avanzados" via JavaScript — independiente del idioma
    page.evaluate("""
        () => {
            const btns = Array.from(document.querySelectorAll('.inv-sett-top-cont button'));
            const btn = btns.find(b => b.innerText.includes('Ajustes') || b.innerText.includes('Advanced'));
            if (btn) btn.click();
            else throw new Error('Botón Ajustes avanzados no encontrado');
        }
    """)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(3000)


def _read_current_values(page: Page) -> None:
    """Lee y registra en el log los valores actuales antes de modificar."""
    rows = page.locator("table tr").all()
    current = []
    for row in rows:
        el = row.locator("input, select")
        if el.count() > 0:
            label = row.locator("td").first.inner_text().strip()[:40]
            try:
                value = el.first.input_value()
            except Exception:
                value = "?"
            current.append(f"{label}={value}")
    logger.info("Valores actuales antes de modificar: " + " | ".join(current))


def _click_write(page: Page) -> None:
    """Pulsa el botón Escribir vía JavaScript (evita comprobación de disabled)."""
    logger.debug("Pulsando Escribir")
    # btn-warning = botón Escribir, pulsado por JS. Vue lo tiene disabled hasta que
    # cambia algún campo; `_click_write_confirmed` espera antes a que se habilite.
    page.evaluate("""
        () => {
            const btn = document.querySelector('button.btn-warning');
            if (btn) btn.click();
            else throw new Error('Botón Escribir (btn-warning) no encontrado');
        }
    """)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(2000)
    page.screenshot(path="/app/logs/screenshot_after_write.png")
    logger.debug("Captura post-escritura guardada en /app/logs/screenshot_after_write.png")
    logger.debug("Escribir completado")


_WRITE_ENABLE_TIMEOUT_MS = 10000


def _click_write_confirmed(page: Page, what: str) -> None:
    """Pulsa Escribir y espera la respuesta de `POST /inverter/holding/write/`
    antes de devolver (y de que el caller cierre el navegador). Lanza
    AutomationError si el inversor no confirma todos los registros.

    Sin esta espera, en las pruebas en vivo del 2026-11-14 2 de 3 escrituras de
    SOC Min no llegaron al inversor y no dieron ningún error: `_click_write` solo
    espera a networkidle + 2 s.

    Antes espera a que Escribir esté habilitado: Vue lo habilita en cuanto cambia un
    campo (comprobado el 2026-11-20). Si no se habilita, la web no registró lo
    rellenado y el clic no envía nada (2026-11-19: timeout de 15 s esperando la
    respuesta, con los valores antiguos en pantalla)."""
    try:
        page.wait_for_function(
            "() => { const b = document.querySelector('button.btn-warning');"
            " return !!b && !b.disabled; }", timeout=_WRITE_ENABLE_TIMEOUT_MS)
    except PlaywrightTimeout:
        raise AutomationError(
            f"{what}: el botón Escribir sigue deshabilitado tras rellenar los campos "
            f"(la web no registró el cambio); no se envía nada") from None
    with page.expect_response(lambda r: "/inverter/holding/write/" in r.url,
                              timeout=15000) as resp_info:
        _click_write(page)
    resp = resp_info.value
    try:
        results = resp.json().get("result", [])
    except Exception:
        results = []
    if resp.status != 200 or not results or not all(r.get("success") for r in results):
        raise AutomationError(
            f"El inversor rechazó la escritura de {what}: HTTP {resp.status} {resp.text()[:300]}")


# ---------------------------------------------------------------------------
# 6.3.2 — Programación Horaria Descarga de Batería
# ---------------------------------------------------------------------------

# Las etiquetas de los selects de 6.3.2 (Programación Horaria N) dependen del
# firmware y viven en LabelProfile.disc_prog_1/2 (ver sección de perfiles arriba).

# Bloqueo de descarga. MODELO REAL DEL INVERSOR (verificado con el usuario el
# 2026-06-14): la franja "Hora On → Hora Off" es el periodo en que la descarga
# está PERMITIDA; FUERA de ella la batería NO descarga. "Desactivado" = sin
# restricción = descarga libre. Por tanto, para bloquear el valle hay que permitir
# la descarga SOLO fuera del valle (hasta v1.50 se hacía al revés: la franja se
# ponía DENTRO del valle, que es justo lo único que dejaba descargar — bug).
#
# Prog 1 — Entre semana (L-V): permitir 08:00–23:59 → bloquea el valle 00:00–08:00.
DISC_WEEKDAY_ON_H,  DISC_WEEKDAY_ON_M  = 8, 0
DISC_WEEKDAY_OFF_H, DISC_WEEKDAY_OFF_M = 23, 59
# Prog 2 — Fin de semana (S-D): franja nula 00:00–00:01 → bloquea todo el día (valle 24h).
DISC_WEEKEND_ON_H,  DISC_WEEKEND_ON_M  = 0, 0
DISC_WEEKEND_OFF_H, DISC_WEEKEND_OFF_M = 0, 1


def set_discharge_schedule(
    cfg: InverterConfig,
    discharge_blocked: bool,
    dry_run: bool = False,
    profile: Optional[LabelProfile] = None,
) -> None:
    """Configura 6.3.2 (ver `discharge_schedule_write`) y la verifica por MODBUS.
    Lanza AutomationError si no se puede o no queda como se pretendía."""
    action = "BLOQUEAR descarga en el valle" if discharge_blocked else "Descarga libre"
    logger.info(f"{'[DRY RUN] ' if dry_run else ''}Configurando descarga horaria: {action}")
    write_verified(cfg, discharge_schedule_write(discharge_blocked, _profile(profile)), dry_run)
    if not dry_run:
        state = _load_schedule_state() or _ScheduleState()
        state.discharge_blocked = discharge_blocked
        _save_schedule_state(state)
        logger.info(f"Programación descarga guardada (blocked={discharge_blocked})")


def _capture_holding_writes(page: Page) -> list[str]:
    """
    Apunta cada respuesta a `POST /inverter/holding/write/...` (lo que manda el botón
    Escribir: solo los campos que cambian) con su cuerpo de petición y de respuesta.
    Devuelve la lista, que se va llenando mientras la página vive.
    """
    writes: list[str] = []

    def on_response(resp) -> None:
        if "/holding/write" not in resp.url:
            return
        try:
            body = resp.text()[:500]
        except Exception as e:
            body = f"<sin cuerpo: {e}>"
        writes.append(f"HTTP {resp.status} {(resp.request.post_data or '')[:500]} → {body}")

    page.on("response", on_response)
    return writes


def _describe_writes(writes: list[str]) -> str:
    return " | ".join(writes) if writes else "ninguna petición de escritura enviada"


# ---------------------------------------------------------------------------
# Helpers de lectura de valores del formulario
# ---------------------------------------------------------------------------

def _get_select_value_by_label(page: Page, label: str) -> str:
    """
    Devuelve el valor actual de un select localizado por texto de etiqueta.

    Lanza AutomationError si la fila/select no se encuentra o el valor está vacío.
    NUNCA asume un valor por defecto: un fallo de lectura devolviendo "Desactivado"
    (SCHEDULE_DISABLED) daría un estado falso pero plausible que el flujo de escritura
    condicionada interpretaría como "ya correcto" y omitiría la reconfiguración. El
    caller (read_inverter_schedule) convierte esta excepción en None → main fuerza la
    reescritura de forma segura (fail-safe).
    """
    try:
        row = page.locator("table tr").filter(has_text=label).first
        value = row.locator("select").input_value()
    except Exception as e:
        raise AutomationError(f"No se pudo leer el select '{label[:50]}': {e}") from e
    if not value:
        raise AutomationError(f"Select '{label[:50]}' encontrado pero sin valor")
    return value


def _get_input_value_by_label(page: Page, label: str) -> str:
    """Devuelve el valor actual de un input localizado por texto de etiqueta."""
    row = page.locator("table tr").filter(has_text=label).first
    return row.locator("input").first.input_value()


def _get_input_value_by_label_index(page: Page, label: str, index: int) -> str:
    """Devuelve el valor de un input cuando la etiqueta aparece varias veces
    (index=0 → Programación 1, index=1 → Programación 2)."""
    rows = page.locator("table tr").filter(has_text=label).all()
    if len(rows) <= index:
        raise AutomationError(f"No se encontró la fila '{label}' [{index}]")
    return rows[index].locator("input").first.input_value()


def _discharge_config_is_blocked(page: Page, profile: LabelProfile) -> bool:
    """
    True solo si 6.3.2 coincide EXACTAMENTE con la configuración canónica de
    bloqueo: Prog1 = Entre semana (L-V) 08:00–23:59 y Prog2 = Fin de semana (S-D)
    00:00–00:01. Cualquier otra cosa (Desactivado o un horario distinto/antiguo)
    devuelve False.
    """
    if (_get_select_value_by_label(page, profile.disc_prog_1) != SCHEDULE_WEEKDAY
            or _get_select_value_by_label(page, profile.disc_prog_2) != SCHEDULE_WEEKEND):
        return False
    try:
        weekday = (
            _get_input_value_by_label_index(page, "Hora On",    0),
            _get_input_value_by_label_index(page, "Minuto On",  0),
            _get_input_value_by_label_index(page, "Hora Off",   0),
            _get_input_value_by_label_index(page, "Minuto Off", 0),
        )
        weekend = (
            _get_input_value_by_label_index(page, "Hora On",    1),
            _get_input_value_by_label_index(page, "Minuto On",  1),
            _get_input_value_by_label_index(page, "Hora Off",   1),
            _get_input_value_by_label_index(page, "Minuto Off", 1),
        )
        weekday_i = tuple(int(float(v)) for v in weekday)
        weekend_i = tuple(int(float(v)) for v in weekend)
    except (AutomationError, ValueError, TypeError) as e:
        logger.warning(f"No se pudieron leer las franjas de 6.3.2: {e}")
        return False
    return (
        weekday_i == (DISC_WEEKDAY_ON_H, DISC_WEEKDAY_ON_M, DISC_WEEKDAY_OFF_H, DISC_WEEKDAY_OFF_M)
        and weekend_i == (DISC_WEEKEND_ON_H, DISC_WEEKEND_ON_M, DISC_WEEKEND_OFF_H, DISC_WEEKEND_OFF_M)
    )


def _read_charge_state(page: Page, profile: LabelProfile) -> tuple[bool, int]:
    """Lee el estado actual de 6.3.1. Devuelve (charge_active, soc_pct)."""
    prog1 = _get_select_value_by_label(page, profile.charge_prog_1)
    prog2 = _get_select_value_by_label(page, profile.charge_prog_2)
    active = prog1 != SCHEDULE_DISABLED or prog2 != SCHEDULE_DISABLED
    soc = 0
    if active:
        try:
            soc = int(float(_get_input_value_by_label(page, LABEL_SOC_1)))
        except Exception:
            pass
    return active, soc


def _read_discharge_state(page: Page, profile: LabelProfile) -> tuple[bool, bool]:
    """
    Lee el estado actual de 6.3.2. Devuelve (discharge_blocked, recognized):
    - discharge_blocked: True solo si coincide con la config canónica de bloqueo.
    - recognized: True si la config es una de las dos canónicas (libre = ambas
      Desactivado, o bloqueo canónico). False para cualquier otra (p.ej. el horario
      invertido de versiones <=1.50) → el caller fuerza la reescritura.
    Loguea los valores brutos para diagnóstico.
    """
    prog1 = _get_select_value_by_label(page, profile.disc_prog_1)
    prog2 = _get_select_value_by_label(page, profile.disc_prog_2)
    logger.debug(f"  6.3.2 Prog1={prog1!r} Prog2={prog2!r}")
    if prog1 == SCHEDULE_DISABLED and prog2 == SCHEDULE_DISABLED:
        return False, True            # descarga libre (canónica)
    if _discharge_config_is_blocked(page, profile):
        return True, True             # bloqueo canónico
    logger.warning(
        "6.3.2 tiene una programación de descarga activa pero NO canónica "
        "(posible config antigua invertida <=1.50) — se reescribirá"
    )
    return False, False               # config rara → no bloqueada + forzar reescritura


# ---------------------------------------------------------------------------
# Corriente máxima de carga (sección 1.2 Parámetros Batería con BMS)
# ---------------------------------------------------------------------------

LABEL_CHARGE_CURRENT_MAX = "Corriente Máxima de Carga"
LABEL_SECTION_BATTERY_PARAMS = "Parámetros Batería con BMS"


def set_charge_current(cfg: InverterConfig, amps: int, dry_run: bool = False) -> None:
    """Escribe la corriente máxima de carga (1.2), acotada a [1, 66] A, y la verifica
    por MODBUS (40087). Lanza AutomationError si no queda como se pretendía."""
    amps = max(1, min(66, int(round(amps))))
    logger.info(f"{'[DRY RUN] ' if dry_run else ''}Configurando corriente máxima de carga: {amps} A")
    write_verified(cfg, charge_current_write(amps), dry_run)


# ---------------------------------------------------------------------------
# SOC Min / SOC Recovery (6.3 Parámetros Autoconsumo) — v2.08
# ---------------------------------------------------------------------------
# Verificado en vivo el 2026-11-14 (firmware ABH1007AG): la sección es
# «6.3- Parámetros Autoconsumo» y las filas, inputs con estas etiquetas.
LABEL_SECTION_SELF_CONSUMPTION = "6.3- Parámetros Autoconsumo"
LABEL_SOC_MIN = "SOC Min: Paro de la descarga de la batería en Autoconsumo"
LABEL_SOC_RECOVERY = "SOC Recovery: Reinicio de la descarga de la batería en Autoconsumo"


def set_min_soc(cfg: InverterConfig, min_pct: int, recovery_pct: int,
                dry_run: bool = False) -> None:
    """Escribe SOC Min y SOC Recovery (6.3) en una sola escritura y los verifica por
    MODBUS (40126 / 40131). Lanza AutomationError si no quedan como se pretendía."""
    if not 0 < min_pct < recovery_pct <= 100:
        raise AutomationError(
            f"Valores inválidos: SOC Min {min_pct}% / SOC Recovery {recovery_pct}%")
    logger.info(f"{'[DRY RUN] ' if dry_run else ''}Configurando SOC Min {min_pct}% "
                f"(SOC Recovery {recovery_pct}%)")
    write_verified(cfg, min_soc_write(min_pct, recovery_pct), dry_run)


# ---------------------------------------------------------------------------
# Lectura del estado real del inversor (sin escribir nada)
# ---------------------------------------------------------------------------

@_serialize_web
def read_inverter_schedule(
    cfg: InverterConfig, profile: Optional[LabelProfile] = None
) -> Optional[ScheduleState]:
    """
    Lee el estado actual de 6.3.1 (carga) y 6.3.2 (descarga) del inversor vía web.

    Navega en una sola sesión de Playwright a ambas secciones, pulsa Leer en cada
    una y extrae los valores configurados. No escribe nada.

    Args:
        profile: perfil de etiquetas; None → perfil activo del proceso.

    Returns:
        ScheduleState con la configuración actual, o None si no se puede leer.
    """
    prof = _profile(profile)
    logger.info("Leyendo programación del inversor vía web (6.3.1 y 6.3.2)...")
    with _browser_page(cfg) as page:
        try:
            _login(page, cfg)

            _navigate_to_section(page, "6.3.1")
            charge_active, charge_soc = _read_charge_state(page, prof)

            _navigate_to_section(page, "6.3.2")
            _read_current_values(page)   # loguea etiquetas y valores reales para diagnóstico
            discharge_blocked, discharge_recognized = _read_discharge_state(page, prof)

            state = ScheduleState(
                charge_active=charge_active,
                charge_soc_pct=charge_soc,
                discharge_blocked=discharge_blocked,
                discharge_recognized=discharge_recognized,
            )
            logger.info(
                f"Programación leída del inversor: "
                f"6.3.1 Carga={state.charge_str()} | "
                f"6.3.2 Descarga={state.discharge_str()}"
            )
            return state
        except Exception as e:
            logger.warning(f"No se pudo leer la programación del inversor: {e}")
            return None


# ---------------------------------------------------------------------------
# Versión de firmware (menú Actualización)
# ---------------------------------------------------------------------------
# El firmware NO se expone por MODBUS (comprobado por escaneo ASCII de los input y
# holding registers 0..2000). La única forma de leerlo es vía web, en el menú
# "Actualización", fila "Firmware" de la tabla (ej. "ABH1007AD"). "Web" es la versión
# del frontend (ej. "6.1.0"), que no nos interesa para las decisiones de etiquetas.
LABEL_MENU_UPDATE = "Actualización"
LABEL_ROW_FIRMWARE = "Firmware"


def _read_firmware_from_page(page: Page) -> Optional[str]:
    """Extrae el valor de la fila 'Firmware' de la tabla del menú Actualización.
    Devuelve la cadena (p.ej. 'ABH1007AD') o None si no se encuentra."""
    row = page.locator("tr", has_text=LABEL_ROW_FIRMWARE).first
    cells = [c.strip() for c in row.locator("td").all_inner_texts() if c.strip()]
    # Estructura: ['Firmware', 'ABH1007AD']. Descartamos la etiqueta y nos quedamos
    # con el primer valor distinto de la propia etiqueta.
    for c in cells:
        if c != LABEL_ROW_FIRMWARE:
            return c
    return None


@_serialize_web
def read_firmware_version(cfg: InverterConfig) -> Optional[str]:
    """
    Lee la versión de firmware del inversor desde el menú Actualización de la web.

    Devuelve la cadena de firmware (p.ej. "ABH1007AD") o None si no se pudo leer.
    Sesión Playwright propia (un solo login), serializada con el resto de operaciones
    web. NO escribe nada en el inversor.
    """
    logger.debug("Leyendo versión de firmware vía web (menú Actualización)...")
    with _browser_page(cfg) as page:
        try:
            _login(page, cfg)
            page.wait_for_selector(f"text={LABEL_MENU_UPDATE}", timeout=15000)
            page.locator(f"text={LABEL_MENU_UPDATE}").first.click()
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(3000)
            firmware = _read_firmware_from_page(page)
            if firmware:
                logger.info(f"Firmware del inversor: {firmware}")
            else:
                logger.warning("No se encontró la fila 'Firmware' en el menú Actualización")
            return firmware
        except Exception as e:
            logger.warning(f"No se pudo leer la versión de firmware: {e}")
            return None
