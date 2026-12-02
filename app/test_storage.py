"""
test_storage.py — tests de storage.py sin InfluxDB.

Ejecutar con:
  docker compose run --rm solar-manager python -m app.test_storage
  o con toda la batería:  make test

Por qué existe
--------------
`storage.py` no tenía ningún test hasta v1.86, y es de donde salen los cuatro
parámetros dinámicos que alimentan `decide_charge` (risk factor, sesgo solar,
consumo nocturno y diario) más el perfil de consumo por franja que gobierna la
corriente de carga. Un error aquí no rompe nada de forma visible: devuelve un
número plausible y la decisión nocturna se desvía en silencio.

Cómo se prueba sin base de datos
--------------------------------
Todas las lecturas pasan por `storage._query` y todas las escrituras por
`storage._write_points`. Se sustituyen por dobles que devuelven tablas
sintéticas y capturan los puntos escritos, así que estos tests corren sin
InfluxDB, sin red y sin depender de qué haya guardado la instalación.

El doble imita la interfaz que consume el código: `table.records`, y de cada
registro `get_value()`, `get_time()` y `values` (el dict que deja `pivot`).
"""
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import app.storage as storage
from app.config import InfluxDBConfig

passed = failed = 0


def check(desc, got, exp, tol=1e-6):
    global passed, failed
    if isinstance(exp, float) and isinstance(got, (int, float)) and got is not None:
        ok = abs(got - exp) <= tol
    else:
        ok = got == exp
    if ok:
        passed += 1
        print(f"  ✓  {desc} → {got}")
    else:
        failed += 1
        print(f"  ✗  {desc} → {got}  (esperado {exp})")


# ── Dobles de InfluxDB ─────────────────────────────────────────────────────
class _Rec:
    def __init__(self, value=None, time=None, values=None):
        self._value, self._time, self.values = value, time, values or {}

    def get_value(self):
        return self._value

    def get_time(self):
        return self._time


class _Table:
    def __init__(self, records):
        self.records = records


def tabla(records):
    return [_Table(records)]


CFG = InfluxDBConfig(enabled=True, url="http://x", org="o", bucket="b", token="t")
CFG_OFF = InfluxDBConfig(enabled=False)


def con_query(fn):
    """Sustituye storage._query por `fn` mientras dure el bloque."""
    class _Ctx:
        def __enter__(self):
            self.real = storage._query
            storage._query = lambda cfg, flux, **_kw: fn(cfg, flux)   # ignora cache=
        def __exit__(self, *a):
            storage._query = self.real
    return _Ctx()


def utc(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


# ── Media de un campo de stats_diarias (consumo nocturno y diario) ─────────
def test_avg_field():
    print("=== get_avg_night_consumption / get_avg_daily_consumption ===")

    def q(cfg, flux):
        # El filtro `_value > 0.5` lo aplica Flux en producción; aquí se simula
        # devolviendo ya solo los valores que pasarían el filtro.
        assert "stats_diarias" in flux and "night_consumption_kwh" in flux, flux
        return tabla([_Rec(value=v) for v in [4.0, 5.0, 6.0] * 5])   # 15 días

    with con_query(q):
        check("media de 15 días", storage.get_avg_night_consumption(CFG, 30, 14), 5.0)
        check("con mínimo 16 → fallback (None)",
              storage.get_avg_night_consumption(CFG, 30, 16), None)
    check("InfluxDB deshabilitado → None",
          storage.get_avg_night_consumption(CFG_OFF, 30, 1), None)

    def q_diario(cfg, flux):
        assert "consumption_kwh" in flux and "night_consumption_kwh" not in flux, flux
        return tabla([_Rec(value=v) for v in [16.0, 20.0]])

    with con_query(q_diario):
        check("consumo diario consulta su propio campo",
              storage.get_avg_daily_consumption(CFG, 30, 2), 18.0)

    # Justo en el mínimo se acepta: el criterio es "menos de min_days → fallback".
    def q_exacto(cfg, flux):
        return tabla([_Rec(value=3.0) for _ in range(14)])

    with con_query(q_exacto):
        check("exactamente el mínimo se acepta",
              storage.get_avg_night_consumption(CFG, 30, 14), 3.0)
        check("uno menos del mínimo → None",
              storage.get_avg_night_consumption(CFG, 30, 15), None)

    def q_rota(cfg, flux):
        raise RuntimeError("InfluxDB caído")

    with con_query(q_rota):
        check("consulta fallida → None (no rompe el ciclo)",
              storage.get_avg_night_consumption(CFG, 30, 1), None)

    # Consumo 08–24 h: media de (diario − nocturno) DÍA A DÍA (v2.11, lo usa la
    # decisión). Un día sin uno de los dos campos no cuenta.
    def q_post(cfg, flux):
        assert "consumption_kwh" in flux and "night_consumption_kwh" in flux, flux
        return tabla([
            _Rec(values={"consumption_kwh": 10.0, "night_consumption_kwh": 3.0}),
            _Rec(values={"consumption_kwh": 14.0, "night_consumption_kwh": 5.0}),
            _Rec(values={"consumption_kwh": 12.0}),
        ])

    with con_query(q_post):
        check("08–24 h = media de (diario − nocturno) por día",
              storage.get_avg_post_valley_consumption(CFG, 7, 2), 8.0)
        check("día sin nocturno no cuenta → bajo el mínimo → None",
              storage.get_avg_post_valley_consumption(CFG, 7, 3), None)


# ── El JOIN ciclo_carga ↔ stats_diarias ────────────────────────────────────
def _pairs_query(ciclo, stats):
    """Doble que responde a las dos consultas de _forecast_real_pairs.

    `ciclo`: [(datetime_utc, p10, p50)] — el pivot deja los campos en rec.values
    `stats`: [(datetime_utc, solar_kwh)]
    """
    def q(cfg, flux):
        if "ciclo_carga" in flux:
            return tabla([_Rec(time=t, values={"forecast_p10_kwh": p10,
                                               "forecast_p50_kwh": p50})
                          for t, p10, p50 in ciclo])
        return tabla([_Rec(time=t, value=v) for t, v in stats])
    return q


def test_join_forecast_real():
    print("\n=== _forecast_real_pairs: solo el ciclo nocturno, uno por día (v2.15) ===")

    # Ciclo de las 23:55 locales = 21:55 UTC en verano → el forecast es para el
    # día siguiente, cuyo stats_diarias lleva timestamp de medianoche UTC.
    ciclo = [(utc(2026, 8, 20, 21, 55), 10.0, 20.0)]
    stats = [(utc(2026, 8, 21), 18.0)]
    with con_query(_pairs_query(ciclo, stats)):
        check("ciclo de la noche cruza con el día siguiente",
              storage._forecast_real_pairs(CFG, 30), [(10.0, 20.0, 18.0)])

    # Invierno: 23:55 locales = 22:55 UTC.
    ciclo = [(utc(2026, 11, 22, 22, 55), 18.27, 24.51)]
    stats = [(utc(2026, 11, 23), 19.67)]
    with con_query(_pairs_query(ciclo, stats)):
        check("23:55 de invierno cruza con el día siguiente",
              storage._forecast_real_pairs(CFG, 30), [(18.27, 24.51, 19.67)])

    # Ciclo retrasado de madrugada (00:15 locales del 20, 23:15 UTC del 19): el
    # tramo es el del propio día 20 en hora local.
    ciclo = [(utc(2026, 11, 19, 23, 15), 3.54, 8.97)]
    stats = [(utc(2026, 11, 20), 8.06)]
    with con_query(_pairs_query(ciclo, stats)):
        check("ciclo de madrugada cruza con el día local",
              storage._forecast_real_pairs(CFG, 30), [(3.54, 8.97, 8.06)])

    # El caso real: ciclo manual el sábado 21/11 a las 19:50 locales. Guardó la
    # previsión del resto del sábado (p50 0,77) y antes se cruzaba con el 22.
    ciclo = [(utc(2026, 11, 21, 18, 50), 0.37, 0.77),
             (utc(2026, 11, 21, 22, 55), 17.16, 22.8)]
    stats = [(utc(2026, 11, 22), 23.21)]
    with con_query(_pairs_query(ciclo, stats)):
        check("ciclo manual de día → descartado, cuenta el de las 23:55",
              storage._forecast_real_pairs(CFG, 30), [(17.16, 22.8, 23.21)])

    # Dos ciclos la misma noche (manual a las 23:50 y el programado): un solo par.
    ciclo = [(utc(2026, 11, 25, 22, 50), 15.0, 23.0),
             (utc(2026, 11, 25, 22, 55), 15.13, 23.76)]
    stats = [(utc(2026, 11, 26), 20.0)]
    with con_query(_pairs_query(ciclo, stats)):
        check("dos ciclos la misma noche → uno solo, el primero",
              storage._forecast_real_pairs(CFG, 30), [(15.0, 23.0, 20.0)])

    # Ejecución manual a mediodía: no es el ciclo nocturno.
    ciclo = [(utc(2026, 8, 21, 12, 0), 10.0, 20.0)]
    stats = [(utc(2026, 8, 21), 18.0), (utc(2026, 8, 22), 18.0)]
    with con_query(_pairs_query(ciclo, stats)):
        check("ciclo de mediodía → descartado",
              storage._forecast_real_pairs(CFG, 30), [])

    # Día sin producción real almacenada: no hay par que formar.
    ciclo = [(utc(2026, 8, 20, 21, 55), 10.0, 20.0),
             (utc(2026, 8, 21, 21, 55), 11.0, 21.0)]
    stats = [(utc(2026, 8, 21), 18.0)]
    with con_query(_pairs_query(ciclo, stats)):
        check("solo se emparejan los días con ambos datos",
              storage._forecast_real_pairs(CFG, 30), [(10.0, 20.0, 18.0)])

    # Un ciclo al que le falta un campo del pivot no debe colarse a medias.
    def q_incompleto(cfg, flux):
        if "ciclo_carga" in flux:
            return tabla([_Rec(time=utc(2026, 8, 20, 21, 55),
                               values={"forecast_p50_kwh": 20.0})])
        return tabla([_Rec(time=utc(2026, 8, 21), value=18.0)])

    with con_query(q_incompleto):
        check("ciclo sin p10 → descartado", storage._forecast_real_pairs(CFG, 30), [])


def test_risk_factor():
    print("\n=== get_dynamic_risk_factor: rf = (real − p50) / (p10 − p50) ===")

    def dias(n, p10, p50, real, base=date(2026, 8, 1)):
        ciclo, stats = [], []
        for i in range(n):
            d = base + timedelta(days=i)
            ciclo.append((datetime(d.year, d.month, d.day, 21, 55, tzinfo=timezone.utc),
                          p10, p50))
            nxt = d + timedelta(days=1)
            stats.append((datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc), real))
        return _pairs_query(ciclo, stats)

    # real == p50 → rf 0 (el forecast central acertó, no hace falta pesimismo)
    with con_query(dias(14, 10.0, 20.0, 20.0)):
        check("real = p50 → rf 0", storage.get_dynamic_risk_factor(CFG, 30, 14), 0.0)
    # real == p10 → rf 1 (el día salió tan malo como el escenario pesimista)
    with con_query(dias(14, 10.0, 20.0, 10.0)):
        check("real = p10 → rf 1", storage.get_dynamic_risk_factor(CFG, 30, 14), 1.0)
    # a mitad de camino → 0.5
    with con_query(dias(14, 10.0, 20.0, 15.0)):
        check("real a medio camino → rf 0.5", storage.get_dynamic_risk_factor(CFG, 30, 14), 0.5)
    # Producción por encima del p50: el clamp impide un rf negativo.
    with con_query(dias(14, 10.0, 20.0, 25.0)):
        check("real > p50 → clamp a 0", storage.get_dynamic_risk_factor(CFG, 30, 14), 0.0)
    # Peor que el p10: clamp a 1.
    with con_query(dias(14, 10.0, 20.0, 2.0)):
        check("real < p10 → clamp a 1", storage.get_dynamic_risk_factor(CFG, 30, 14), 1.0)
    # Pocos días → fallback
    with con_query(dias(13, 10.0, 20.0, 15.0)):
        check("13 días con mínimo 14 → None",
              storage.get_dynamic_risk_factor(CFG, 30, 14), None)
    # p10 >= p50 sería una división por cero o un signo invertido: se descarta.
    with con_query(dias(14, 20.0, 20.0, 15.0)):
        check("p10 == p50 → días descartados → None",
              storage.get_dynamic_risk_factor(CFG, 30, 14), None)
    check("InfluxDB deshabilitado → None",
          storage.get_dynamic_risk_factor(CFG_OFF, 30, 1), None)


def test_solar_bias():
    print("\n=== get_dynamic_solar_bias: factor = Σreal / Σp50, clamp [0.5, 1.5] ===")

    def dias(n, p50, real, base=date(2026, 8, 1)):
        ciclo, stats = [], []
        for i in range(n):
            d = base + timedelta(days=i)
            ciclo.append((datetime(d.year, d.month, d.day, 21, 55, tzinfo=timezone.utc),
                          p50 / 2, p50))
            nxt = d + timedelta(days=1)
            stats.append((datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc), real))
        return _pairs_query(ciclo, stats)

    with con_query(dias(14, 20.0, 20.0)):
        check("forecast clavado → 1.0", storage.get_dynamic_solar_bias(CFG, 30, 14), 1.0)
    # El caso medido en esta instalación: Solcast sobreestima ~19%.
    with con_query(dias(14, 20.0, 16.2)):
        check("Solcast sobreestima → 0.81", storage.get_dynamic_solar_bias(CFG, 30, 14), 0.81)
    # Clamp defensivo ante muestras absurdas.
    with con_query(dias(14, 20.0, 2.0)):
        check("ratio 0.1 → clamp inferior 0.5",
              storage.get_dynamic_solar_bias(CFG, 30, 14), 0.5)
    with con_query(dias(14, 20.0, 60.0)):
        check("ratio 3.0 → clamp superior 1.5",
              storage.get_dynamic_solar_bias(CFG, 30, 14), 1.5)
    with con_query(dias(10, 20.0, 18.0)):
        check("10 días con mínimo 14 → None",
              storage.get_dynamic_solar_bias(CFG, 30, 14), None)

    # Cociente de sumas, no media de cocientes (v2.15): 10 días de sol (p50 25,
    # real 23,75 → 0,95) y 10 nublados (p50 2, real 0,8 → 0,40). La media de
    # cocientes daría 0,675; la de sumas pesa por energía: 245,5 / 270 = 0,909.
    def mezcla():
        ciclo, stats = [], []
        for i in range(20):
            d = date(2026, 11, 1) + timedelta(days=i)
            p50, real = (25.0, 23.75) if i % 2 else (2.0, 0.8)
            ciclo.append((datetime(d.year, d.month, d.day, 22, 55, tzinfo=timezone.utc),
                          p50 / 2, p50))
            nxt = d + timedelta(days=1)
            stats.append((datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc), real))
        return _pairs_query(ciclo, stats)
    with con_query(mezcla()):
        check("días nublados pesan por su energía → 0.909",
              storage.get_dynamic_solar_bias(CFG, 30, 14), 0.909)

    # Solo días claros (v2.16): 10 claros (p50 25, real 22 → 0,88) y 10 nublados
    # (p50 5, real 1). Cielo despejado = p90 27 cada noche → claridad 0,93 / 0,19.
    def claros_y_nublados():
        ciclo, stats, p90 = [], [], []
        for i in range(20):
            d = date(2026, 11, 1) + timedelta(days=i)
            p50, real = (25.0, 22.0) if i % 2 else (5.0, 1.0)
            t = datetime(d.year, d.month, d.day, 22, 55, tzinfo=timezone.utc)
            ciclo.append((t, p50 / 2, p50))
            p90.append(_Rec(time=t, value=27.0))
            nxt = d + timedelta(days=1)
            stats.append((datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc), real))
        pares = _pairs_query(ciclo, stats)
        return lambda cfg, flux: tabla(p90) if "forecast_p90_kwh" in flux else pares(cfg, flux)
    with con_query(claros_y_nublados()):
        check("umbral 0 → todos los días: 230 / 300 = 0.767",
              storage.get_dynamic_solar_bias(CFG, 30, 10), 0.767)
        check("umbral 0.5 → solo los claros: 0.88",
              storage.get_dynamic_solar_bias(CFG, 30, 10, clarity_threshold=0.5), 0.88)
        check("el mínimo cuenta solo días claros (10 < 11) → None",
              storage.get_dynamic_solar_bias(CFG, 30, 11, clarity_threshold=0.5), None)
    # Sin p90 previo no hay referencia: el día no se clasifica y no cuenta.
    with con_query(lambda cfg, flux: tabla([]) if "forecast_p90_kwh" in flux
                   else claros_y_nublados()(cfg, flux)):
        check("sin referencia de cielo despejado → ningún día claro → None",
              storage.get_dynamic_solar_bias(CFG, 30, 1, clarity_threshold=0.5), None)


# ── Perfil de consumo por franja ───────────────────────────────────────────
def test_house_profile():
    print("\n=== get_house_power_profile: mediana por franja de 30 min ===")

    def perfil(dias_por_franja, valores_por_franja=None):
        """Genera `dias_por_franja` días con dos franjas: 08:00 y 08:30."""
        recs = []
        for i in range(dias_por_franja):
            d = utc(2026, 8, 1) + timedelta(days=i)
            v8, v830 = (valores_por_franja or (0.3, 0.6))
            recs.append(_Rec(time=d.replace(hour=8, minute=0), value=v8))
            recs.append(_Rec(time=d.replace(hour=8, minute=30), value=v830))
        return lambda cfg, flux: tabla(recs)

    with con_query(perfil(14)):
        p = storage.get_house_power_profile(CFG, 30, 14)
        check("dos franjas", sorted(p or {}), ["08:00", "08:30"])
        check("mediana de la franja 08:00", (p or {}).get("08:00"), 0.3)
        check("clave = hora de inicio de la franja", "08:30" in (p or {}), True)

    with con_query(perfil(13)):
        check("franja peor cubierta por debajo del mínimo → None",
              storage.get_house_power_profile(CFG, 30, 14), None)

    # Una sola franja infra-muestreada invalida el perfil entero (criterio
    # conservador, igual que el resto de dinámicos).
    def q_desigual(cfg, flux):
        recs = []
        for i in range(20):
            d = utc(2026, 8, 1) + timedelta(days=i)
            recs.append(_Rec(time=d.replace(hour=8, minute=0), value=0.3))
        for i in range(3):
            d = utc(2026, 8, 1) + timedelta(days=i)
            recs.append(_Rec(time=d.replace(hour=14, minute=0), value=1.2))
        return tabla(recs)

    with con_query(q_desigual):
        check("una franja con 3 días invalida el perfil completo",
              storage.get_house_power_profile(CFG, 30, 14), None)

    # La mediana, no la media: un horno de 20 min no debe mover el perfil.
    def q_atipico(cfg, flux):
        recs = []
        for i, v in enumerate([0.3] * 14 + [9.0]):
            d = utc(2026, 8, 1) + timedelta(days=i)
            recs.append(_Rec(time=d.replace(hour=8, minute=0), value=v))
        return tabla(recs)

    with con_query(q_atipico):
        p = storage.get_house_power_profile(CFG, 30, 14)
        check("un valor atípico no arrastra la mediana", (p or {}).get("08:00"), 0.3)

    with con_query(lambda cfg, flux: tabla([])):
        check("sin datos → None", storage.get_house_power_profile(CFG, 30, 14), None)


# ── Último día con dato (detección del hueco del backfill) ─────────────────
def test_last_real_solar_date():
    print("\n=== get_last_real_solar_date: por campo, no global ===")
    pedidos = []

    def q(cfg, flux):
        pedidos.append(flux)
        # `real_kwh` existe desde antiguo; `house_kwh` se añadió en v1.73, así que
        # mirando solo el primero los días viejos parecerían completos y el campo
        # nuevo no se rellenaría nunca.
        if "house_kwh" in flux:
            return tabla([_Rec(time=utc(2026, 8, 10), value=1.0)])
        return tabla([_Rec(time=utc(2026, 8, 25), value=1.0)])

    with con_query(q):
        check("real_kwh", storage.get_last_real_solar_date(CFG, "real_kwh"), date(2026, 8, 25))
        check("house_kwh va más atrasado",
              storage.get_last_real_solar_date(CFG, "house_kwh"), date(2026, 8, 10))
    check("el campo pedido llega a la consulta", "house_kwh" in pedidos[-1], True)

    with con_query(lambda cfg, flux: tabla([])):
        check("sin datos → None", storage.get_last_real_solar_date(CFG, "real_kwh"), None)


# ── Escrituras: el punto que se manda a InfluxDB ───────────────────────────
def con_write(captura):
    class _Ctx:
        def __enter__(self):
            self.real = storage._write_points
            storage._write_points = lambda cfg, points: captura.extend(points)
        def __exit__(self, *a):
            storage._write_points = self.real
    return _Ctx()


def test_write_daily_stats():
    print("\n=== write_daily_stats: el timestamp que hace posible el JOIN ===")
    from app.logger_reader import DailyStats
    stats = DailyStats(
        date=date(2026, 8, 21), device_id="ABC123", solar_kwh=30.0,
        grid_consumed_kwh=4.0, grid_exported_kwh=10.0, consumption_kwh=19.0,
        night_consumption_kwh=4.8, soc_start_pct=40.0, soc_end_pct=90.0,
        peak_soc_pct=95.0, battery_charged_kwh=16.0,
        battery_discharged_kwh=14.5, records=1440,
        half_hour_solar_kwh=[0.0] * 48, half_hour_house_kwh=[0.0] * 48,
        half_hour_grid_import_kwh=[0.0] * 48, half_hour_grid_export_kwh=[0.0] * 48,
        half_hour_battery_charge_kwh=[0.0] * 48,
        half_hour_battery_discharge_kwh=[0.25] * 48,
        half_hour_battery_temp_c=[None] * 47 + [21.5],
    )
    puntos = []
    with con_write(puntos):
        storage.write_daily_stats(CFG, stats)
    check("un punto", len(puntos), 1)
    p = puntos[0]
    check("measurement", p["measurement"], "stats_diarias")
    check("tag device_id", p["tags"]["device_id"], "ABC123")
    # Medianoche UTC del día de los datos: es lo que permite que el JOIN con
    # ciclo_carga (forecast_date = ciclo_UTC.date()+1) encuentre el día correcto.
    check("timestamp = medianoche UTC del día", p["time"], "2026-08-21T00:00:00+00:00")
    check("night_consumption_kwh", p["fields"]["night_consumption_kwh"], 4.8)
    check("peak_soc_pct (v1.78)", p["fields"]["peak_soc_pct"], 95.0)
    check("battery_charged_kwh (v1.78)", p["fields"]["battery_charged_kwh"], 16.0)
    check("battery_discharged_kwh (v1.91)", p["fields"]["battery_discharged_kwh"], 14.5)
    check("records va como float", isinstance(p["fields"]["records"], float), True)

    puntos.clear()
    with con_write(puntos):
        storage.write_daily_stats(CFG_OFF, stats)
    check("InfluxDB deshabilitado → no escribe", puntos, [])

    print("\n=== write_half_hour_stats: batería y temperatura por franja (v1.92) ===")
    puntos.clear()
    with con_write(puntos):
        storage.write_half_hour_stats(CFG, stats)
    check("48 puntos", len(puntos), 48)
    check("battery_discharge_kwh", puntos[0]["fields"]["battery_discharge_kwh"], 0.25)
    check("battery_charge_kwh", puntos[0]["fields"]["battery_charge_kwh"], 0.0)
    # Sin temperatura no se escribe el campo: un 0 sería un dato falso pero plausible.
    check("sin temperatura → campo ausente", "battery_temp_c" in puntos[0]["fields"], False)
    check("con temperatura → se escribe", puntos[47]["fields"].get("battery_temp_c"), 21.5)


def test_write_charge_current():
    print("\n=== write_charge_current: registro de cambios de corriente ===")
    from types import SimpleNamespace as NS
    estado = NS(soc_pct=55.0, battery_temp_c=34.0, battery_voltage_v=51.2)
    modo = "SOLAR (limitada por sol — más A no captan más)"
    puntos = []
    with con_write(puntos):
        storage.write_charge_current(
            CFG, current_a=22, previous_a=66, mode=modo, state=estado,
            now=datetime(2026, 8, 21, 14, 3, 7), calculated_a=16,
        )
    check("un punto", len(puntos), 1)
    p = puntos[0]
    check("measurement", p["measurement"], "corriente_carga")
    # El tag es el primer token para poder agrupar por modo en los informes; el
    # texto completo va al campo `detail`.
    check("tag mode = primer token", p["tags"]["mode"], "SOLAR")
    check("detail = modo completo", p["fields"]["detail"], modo)
    check("current_a = el acotado que se escribió", p["fields"]["current_a"], 22.0)
    check("calculated_a = el crudo del algoritmo (v1.67)", p["fields"]["calculated_a"], 16.0)
    check("delta_a = actual − previo", p["fields"]["delta_a"], -44.0)
    check("soc del momento", p["fields"]["soc_pct"], 55.0)
    check("verified por defecto", p["fields"]["verified"], True)
    check("dry_run por defecto", p["fields"]["dry_run"], False)
    # Hora local etiquetada como UTC: los componentes se conservan tal cual, que
    # es lo que espera /api/charge_current_today al pintar la hora.
    check("timestamp conserva la hora local", p["fields"] and p["time"],
          "2026-08-21T14:03:07+00:00")

    # Sin calculated_a explícito se guarda el mismo valor que current_a (los
    # registros anteriores a v1.67 no lo tenían).
    puntos.clear()
    with con_write(puntos):
        storage.write_charge_current(
            CFG, current_a=30, previous_a=30, mode="VALLE", state=estado,
            now=datetime(2026, 8, 21, 3, 0, 0), dry_run=True, verified=False,
        )
    check("calculated_a por defecto = current_a", puntos[0]["fields"]["calculated_a"], 30.0)
    check("dry_run se registra", puntos[0]["fields"]["dry_run"], True)
    check("verified=False se registra", puntos[0]["fields"]["verified"], False)


def test_clear_sky_reference():
    print("\n=== get_clear_sky_reference: p90 diario más alto (v2.07) ===")
    pedidos = []

    def q(cfg, flux):
        pedidos.append(flux)
        return tabla([_Rec(value=24.7), _Rec(value=27.4), _Rec(value=None)])

    with con_query(q):
        check("máximo de los p90", storage.get_clear_sky_reference(CFG, 20), 27.4)
    check("consulta ciclo_carga.forecast_p90_kwh en la ventana",
          "forecast_p90_kwh" in pedidos[-1] and "-20d" in pedidos[-1], True)
    with con_query(lambda cfg, flux: tabla([])):
        check("sin datos → None", storage.get_clear_sky_reference(CFG, 20), None)
    with con_query(lambda cfg, flux: tabla([_Rec(value=0.0)])):
        check("solo ceros (Solcast caído) → None", storage.get_clear_sky_reference(CFG, 20), None)

    def boom(cfg, flux):
        raise RuntimeError("influx caído")
    with con_query(boom):
        check("fallo de consulta → None", storage.get_clear_sky_reference(CFG, 20), None)
    check("InfluxDB deshabilitado → None", storage.get_clear_sky_reference(CFG_OFF, 20), None)


def main():
    test_avg_field()
    test_join_forecast_real()
    test_risk_factor()
    test_solar_bias()
    test_house_profile()
    test_last_real_solar_date()
    test_clear_sky_reference()
    test_write_daily_stats()
    test_write_charge_current()

    print()
    if failed:
        print(f"✗ {failed} test(s) fallaron, {passed} OK")
        return 1
    print(f"✓ Todos los tests de storage.py pasaron ({passed})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
