"""
solcast.py — cliente para la API de Solcast.

Obtiene la previsión de producción solar para los próximos 2 días
y devuelve los valores p10, p50 y p90 agregados en kWh por día.

Endpoint usado:
  GET https://api.solcast.com.au/rooftop_sites/{resource_id}/forecasts?format=json
"""

import json
import logging
import time
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from app.config import SolcastConfig
from app.decision import DaySolar, SolarForecast, reference_date

logger = logging.getLogger(__name__)

CACHE_PATH = Path("/app/logs/solcast_cache.json")

# Tras un fallo de la API, si hay caché caducada que servir, no se reintenta durante
# este tiempo: el controlador de corriente pide el forecast en cada tick (1 min en
# producción) y con la cuota agotada (429) martillearía la API sin conseguir nada.
_RETRY_AFTER_FAILURE_S = 15 * 60
_last_failure: float | None = None   # time.monotonic() del último fallo de la API


class SolcastError(Exception):
    """Error al obtener o procesar la previsión de Solcast."""


def _load_cache(ttl_hours: int) -> dict | None:
    """Carga la caché si existe y tiene menos de ttl_hours horas."""
    try:
        if not CACHE_PATH.exists():
            return None
        data = json.loads(CACHE_PATH.read_text())
        cached_at = datetime.fromisoformat(data["cached_at"])
        age_hours = (datetime.now() - cached_at).total_seconds() / 3600
        if age_hours > ttl_hours:
            logger.debug(f"Caché Solcast expirada ({age_hours:.1f}h > {ttl_hours}h)")
            return None
        logger.debug(f"Usando caché Solcast ({age_hours:.1f}h de antigüedad, TTL={ttl_hours}h)")
        return data
    except Exception as e:
        logger.debug(f"No se pudo leer caché Solcast: {e}")
        return None


def _save_cache(raw: dict) -> None:
    """Guarda la respuesta de Solcast en caché con timestamp."""
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = {"cached_at": datetime.now().isoformat(), "raw": raw}
        CACHE_PATH.write_text(json.dumps(data))
        logger.debug(f"Caché Solcast guardada en {CACHE_PATH}")
    except Exception as e:
        logger.warning(f"No se pudo guardar caché Solcast: {e}")


def _cache_age_hours(data: dict) -> float:
    return (datetime.now() - datetime.fromisoformat(data["cached_at"])).total_seconds() / 3600


def _get_raw(cfg: SolcastConfig) -> dict:
    """Respuesta de Solcast: caché vigente → API → caché caducada.

    Si la API falla, se sirve la caché caducada antes que propagar el error: el
    llamante caería a una previsión de 0 kWh, y en el ciclo nocturno eso significa
    cargar hasta max_soc desde la red. Una previsión de hace unas horas es mucho
    mejor que cero. Solo se acepta mientras siga cubriendo el día 1 entero: hasta
    `forecast_hours − 24` h de antigüedad (24 h con el horizonte de 48 h).
    """
    global _last_failure
    cached = _load_cache(cfg.cache_ttl_hours)
    if cached:
        return cached["raw"]

    stale_max_h = max(0, cfg.forecast_hours - 24)
    stale = _load_cache(stale_max_h) if stale_max_h > cfg.cache_ttl_hours else None

    if (stale and _last_failure is not None
            and time.monotonic() - _last_failure < _RETRY_AFTER_FAILURE_S):
        logger.info(
            f"Solcast falló hace menos de {_RETRY_AFTER_FAILURE_S // 60} min — usando "
            f"caché caducada ({_cache_age_hours(stale):.1f}h de antigüedad)"
        )
        return stale["raw"]

    try:
        raw = _fetch_forecasts(cfg)
    except SolcastError as e:
        _last_failure = time.monotonic()
        if not stale:
            raise
        logger.warning(
            f"Solcast no disponible ({e}) — usando caché caducada "
            f"({_cache_age_hours(stale):.1f}h de antigüedad, máx {stale_max_h}h)"
        )
        return stale["raw"]

    _last_failure = None
    _save_cache(raw)
    return raw


def get_two_day_forecast(
    cfg: SolcastConfig, timezone: str = "Europe/Madrid", night_cutoff_hour: int = 8
) -> tuple[SolarForecast, SolarForecast]:
    """
    Obtiene la previsión solar para los próximos 2 días.
    Usa la caché local (solcast.cache_ttl_hours) para no consumir llamadas de la API.

    Los días se calculan desde reference_date(night_cutoff_hour), no desde
    datetime.now().date(), para que el recheck de madrugada (03:00, hora <
    night_cutoff_hour) mire el MISMO par de días que el ciclo de las 23:55
    y que decide_charge/decide_discharge. Sin esto, a las 03:00 día1/día2 se
    desplazan un día (el día 2 cae fuera del horizonte de Solcast → 0.0 kWh).

    Returns:
        (forecast_day1, forecast_day2) — día 1 = mañana, día 2 = pasado mañana
    """
    raw = _get_raw(cfg)
    forecasts = raw.get("forecasts", [])
    if not forecasts:
        raise SolcastError("La API de Solcast devolvió una lista de previsiones vacía")

    ref = reference_date(night_cutoff_hour)
    day1 = ref + timedelta(days=1)
    day2 = ref + timedelta(days=2)

    intervals_day1 = _filter_by_date(forecasts, day1, timezone)
    intervals_day2 = _filter_by_date(forecasts, day2, timezone)

    if not intervals_day1:
        raise SolcastError(
            f"No hay previsiones para mañana ({day1}) en la respuesta de Solcast."
        )

    forecast_day1 = _aggregate_kwh(intervals_day1)
    forecast_day2 = _aggregate_kwh(intervals_day2) if intervals_day2 else SolarForecast(0.0, 0.0, 0.0)

    logger.info(
        f"Previsión Solcast día 1 ({day1}): "
        f"p10={forecast_day1.p10} p50={forecast_day1.p50} p90={forecast_day1.p90} kWh "
        f"({len(intervals_day1)} intervalos)"
    )
    logger.info(
        f"Previsión Solcast día 2 ({day2}): "
        f"p10={forecast_day2.p10} p50={forecast_day2.p50} p90={forecast_day2.p90} kWh "
        f"({len(intervals_day2)} intervalos)"
    )
    return forecast_day1, forecast_day2


def get_solar_days(
    cfg: SolcastConfig, start_day: date, n_days: int, timezone: str = "Europe/Madrid",
) -> list[DaySolar]:
    """Previsión por franjas de 30 min de `n_days` días desde `start_day` (v2.0).

    Corta en el primer día que la caché no cubre hasta las 24:00 (horizonte de
    Solcast insuficiente o caché caducada servida como fallback): el algoritmo
    trabaja entonces con menos días. Lanza SolcastError si no cubre ni el primero.
    Las franjas que acaban en el pasado no vienen en la respuesta: el primer día
    puede llegar incompleto por delante, que es lo que interesa.
    """
    tz = ZoneInfo(timezone)
    days: dict[date, list] = {}
    for item in _get_raw(cfg).get("forecasts", []):
        try:
            end_str = item["period_end"].rstrip("Z").split(".")[0] + "+00:00"
            end_local = datetime.fromisoformat(end_str).astimezone(tz)
        except (KeyError, ValueError):
            continue
        d = (end_local - timedelta(minutes=1)).date()
        end_h = 24.0 if end_local.date() != d else end_local.hour + end_local.minute / 60
        h = 0.5   # kWh = kW medios × 0,5 h
        days.setdefault(d, []).append((
            end_h,
            item.get("pv_estimate10", 0.0) * h,
            item.get("pv_estimate", 0.0) * h,
            item.get("pv_estimate90", 0.0) * h,
        ))

    out: list[DaySolar] = []
    for k in range(n_days):
        d = start_day + timedelta(days=k)
        slots = sorted(days.get(d, []))
        if not slots or slots[-1][0] < 24.0:
            break
        out.append(DaySolar(d, slots))
    if not out:
        raise SolcastError(f"La previsión de Solcast no cubre el {start_day}")
    if len(out) < n_days:
        logger.warning(
            f"Previsión de Solcast solo hasta el {out[-1].day}: horizonte de "
            f"{len(out)} días en vez de {n_days} (sube solcast.forecast_hours)"
        )
    for k, ds in enumerate(out, start=1):
        t = ds.totals()
        logger.info(
            f"Previsión Solcast día {k} ({ds.day}): "
            f"p10={t.p10} p50={t.p50} p90={t.p90} kWh ({len(ds.slots)} intervalos)"
        )
    return out


def get_tomorrow_forecast(cfg: SolcastConfig, timezone: str = "Europe/Madrid") -> SolarForecast:
    """Compatibilidad — devuelve solo el día 1."""
    day1, _ = get_two_day_forecast(cfg, timezone)
    return day1


def get_day1_intervals(
    cfg: SolcastConfig, timezone: str = "Europe/Madrid", night_cutoff_hour: int = 8
) -> list[dict]:
    """
    Devuelve los intervalos de 30 min de Solcast para mañana (día 1).
    Reutiliza la caché guardada por get_two_day_forecast — no hace llamada extra a la API.

    Usa reference_date(night_cutoff_hour) por la misma razón que get_two_day_forecast:
    a las 03:00 el día 1 debe ser el mismo que ve decide_charge, no el siguiente.
    """
    raw = _get_raw(cfg)

    day1 = reference_date(night_cutoff_hour) + timedelta(days=1)
    return _filter_by_date(raw.get("forecasts", []), day1, timezone)


def get_today_intervals(cfg: SolcastConfig, timezone: str = "Europe/Madrid") -> list[dict]:
    """
    Devuelve los intervalos de 30 min de Solcast para HOY (los que aún quedan,
    ya que el forecast solo cubre de ahora en adelante). Reutiliza la caché.
    """
    raw = _get_raw(cfg)

    tz = ZoneInfo(timezone)
    today = datetime.now(tz).date()
    return _filter_by_date(raw.get("forecasts", []), today, timezone)


def _fetch_forecasts(cfg: SolcastConfig) -> dict:
    """Llama a la API de Solcast y devuelve el JSON completo."""
    url = (
        f"{cfg.base_url}/rooftop_sites/{cfg.resource_id}/forecasts"
        f"?format=json&hours={cfg.forecast_hours}"
    )
    logger.debug(f"Llamando a Solcast: {url}")
    try:
        response = requests.get(
            url,
            params={"api_key": cfg.api_key},
            timeout=30,
        )
        response.raise_for_status()
        raw = response.json()
        # INFO a propósito: es la única forma de contar en el log las llamadas que
        # gastan cuota (el plan gratuito permite 10/día, reinicio a las 00:00 UTC).
        logger.info("Solcast: previsión descargada de la API")
        return raw
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 0
        if status == 401:
            raise SolcastError("API key de Solcast inválida o sin permisos (401)") from e
        if status == 404:
            raise SolcastError(f"Resource ID no encontrado en Solcast (404): {cfg.resource_id}") from e
        if status == 429:
            # El cuerpo distingue «límite diario superado» de «servidor ocupado».
            body = (e.response.text or "").strip().replace("\n", " ")[:200]
            raise SolcastError(
                f"Límite de llamadas a la API de Solcast alcanzado (429): {body or 'sin cuerpo'}"
            ) from e
        raise SolcastError(f"Error HTTP {status} al llamar a Solcast: {e}") from e
    except requests.exceptions.ConnectionError as e:
        raise SolcastError(f"No se pudo conectar con la API de Solcast: {e}") from e
    except requests.exceptions.Timeout as e:
        raise SolcastError("Timeout al llamar a la API de Solcast (>30s)") from e
    except requests.exceptions.RequestException as e:   # incluye respuesta no-JSON
        raise SolcastError(f"Error al llamar a Solcast: {e}") from e


def _get_tomorrow(timezone: str) -> date:
    """Devuelve la fecha de mañana en la zona horaria indicada."""
    tz = ZoneInfo(timezone)
    return (datetime.now(tz) + timedelta(days=1)).date()


def _filter_by_date(forecasts: list[dict], target_date: date, timezone: str) -> list[dict]:
    """Filtra los intervalos de previsión que corresponden a target_date."""
    tz = ZoneInfo(timezone)
    result = []
    for item in forecasts:
        try:
            period_end_str = item["period_end"]
            period_end_str = period_end_str.rstrip("Z").split(".")[0] + "+00:00"
            period_end_utc = datetime.fromisoformat(period_end_str)
            period_end_local = period_end_utc.astimezone(tz)
            if period_end_local.date() == target_date:
                result.append(item)
        except (KeyError, ValueError) as e:
            logger.warning(f"Intervalo de Solcast con formato inesperado, ignorado: {e}")
    return result


def _aggregate_kwh(intervals: list[dict]) -> SolarForecast:
    """Suma la energía de todos los intervalos (intervalos de 30 min → × 0.5h)."""
    INTERVAL_HOURS = 0.5
    p10 = sum(i.get("pv_estimate10", 0.0) * INTERVAL_HOURS for i in intervals)
    p50 = sum(i.get("pv_estimate",   0.0) * INTERVAL_HOURS for i in intervals)
    p90 = sum(i.get("pv_estimate90", 0.0) * INTERVAL_HOURS for i in intervals)
    return SolarForecast(p10=round(p10, 2), p50=round(p50, 2), p90=round(p90, 2))
