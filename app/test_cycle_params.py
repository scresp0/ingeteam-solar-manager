"""
test_cycle_params.py — pruebas deterministas de los parámetros que el ciclo de las
23:55 fija para las re-evaluaciones del mismo tramo (v2.13).

A las 00:30 el backfill guarda el día anterior y las medias de InfluxDB cambian;
hasta v2.12 la re-evaluación de las 02:30 recalculaba con ellas y movía el
objetivo de carga sin que la noche tuviera nada que ver (17-nov: 86 % → 89 %).
Ahora reutiliza los del ciclo; lo nuevo es solo el SOC real y la previsión.

Ejecutar:
  PYTHONPATH=. python app/test_cycle_params.py
  o en el contenedor:  docker exec -i solar-manager python -m app.test_cycle_params
"""
import logging
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

import app.main as m
from app.config import load_config
from app.decision import DaySolar, operating_day
from app.inverter import InverterError

passed = failed = 0


def check(desc, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"  ✓  {desc}")
    else:
        failed += 1
        print(f"  ✗  {desc}  {detail}")


YAML = """
solcast:
  api_key: "k"
  resource_id: "r"

inverter:
  web_url: "http://10.0.0.9/"
  username: "u"
  password: "p"

installation:
  battery_capacity_kwh: 21.8
  average_daily_consumption_kwh: 16.0

tariff:
  schedule_at: "23:55"
  periods:
    valley:
      intervals:
        - { start: "00:00", end: "08:00" }
    flat:
      intervals: []
    peak:
      intervals: []

charging:
  min_soc_pct: 35
  max_soc_pct: 100

system:
  timezone: "Europe/Madrid"
  dry_run: false
  email:
    enabled: false
"""

LOG = logging.getLogger("test_cycle_params")


def cfg_en(tmp: Path):
    p = tmp / "config.yaml"
    p.write_text(YAML, encoding="utf-8")
    cfg = load_config(p)
    cfg.system.log_file = str(tmp / "solar-manager.log")
    return cfg


class _Calibracion:
    """Doble de las consultas a InfluxDB: devuelve `valores` y cuenta llamadas."""

    def __init__(self, valores):
        self.valores = valores
        self.llamadas = 0

    def instala(self):
        def f(clave):
            def g(*a, **k):
                self.llamadas += 1
                return self.valores[clave]
            return g
        m.get_avg_night_consumption = f("night")
        m.get_avg_daily_consumption = f("daily")
        m.get_avg_post_valley_consumption = f("post")
        m.get_dynamic_risk_factor = f("rf")
        m.get_dynamic_solar_bias = f("bias")
        m.get_clear_sky_reference = f("clear")


def _sin_hardware():
    def solar(cfg, day0, horizon, tz):
        return [DaySolar.from_totals(day0, 2.0, 4.0, 6.0)]

    def inversor(cfg):
        raise InverterError("sin inversor en el test")

    m.get_solar_days = solar
    m.get_day1_intervals = lambda *a, **k: []
    m.read_inverter_state = inversor


ANOCHE = dict(night=4.1, daily=10.8, post=8.7, rf=0.40, bias=0.78, clear=27.4)
HOY = dict(night=4.8, daily=11.4, post=9.2, rf=0.41, bias=0.75, clear=27.4)


def test_ciclo_y_recheck():
    print("=== El recheck reutiliza los parámetros del ciclo del mismo tramo ===")
    _sin_hardware()
    with tempfile.TemporaryDirectory() as d:
        cfg = cfg_en(Path(d))

        cal = _Calibracion(ANOCHE)
        cal.instala()
        inp_ciclo, _, _ = m._collect_decision_inputs(cfg, LOG)
        m._save_cycle_params(cfg, LOG, inp_ciclo)
        check("el ciclo consulta InfluxDB", cal.llamadas > 0, cal.llamadas)
        check("consumo diario = nocturno + 08–24 h",
              inp_ciclo.daily_consumption_kwh == round(4.1 + 8.7, 3), inp_ciclo.daily_consumption_kwh)

        # A las 00:30 el backfill cambia las medias.
        cal = _Calibracion(HOY)
        cal.instala()
        inp_re, _, _ = m._collect_decision_inputs(cfg, LOG, reuse_cycle_params=True)
        check("el recheck no consulta InfluxDB", cal.llamadas == 0, cal.llamadas)
        for k in m._CYCLE_PARAM_KEYS:
            check(f"recheck: {k} del ciclo",
                  getattr(inp_re, k) == getattr(inp_ciclo, k),
                  (getattr(inp_re, k), getattr(inp_ciclo, k)))

        # Sin reuse (el ciclo de las 23:55) siempre recalcula.
        inp_nuevo, _, _ = m._collect_decision_inputs(cfg, LOG)
        check("el ciclo recalcula aunque haya parámetros guardados",
              inp_nuevo.solar_bias_factor == 0.75, inp_nuevo.solar_bias_factor)


def test_otro_tramo_o_sin_fichero():
    print("=== Parámetros de otro tramo, ausentes o corruptos → se recalculan ===")
    with tempfile.TemporaryDirectory() as d:
        cfg = cfg_en(Path(d))
        hoy = date(2026, 11, 18)
        check("sin fichero → None", m._load_cycle_params(cfg, LOG, hoy) is None)

        m._cycle_params_path(cfg).write_text(
            '{"day": "2026-11-17", "daily_consumption_kwh": 1, "night_consumption_kwh": 1,'
            ' "risk_factor": 1, "solar_bias_factor": 1, "clear_sky_kwh": 1}')
        check("tramo de ayer → None", m._load_cycle_params(cfg, LOG, hoy) is None)
        check("mismo tramo → valores",
              m._load_cycle_params(cfg, LOG, date(2026, 11, 17))["risk_factor"] == 1)

        m._cycle_params_path(cfg).write_text('{"day": "2026-11-18"}')
        check("faltan claves → None", m._load_cycle_params(cfg, LOG, hoy) is None)
        m._cycle_params_path(cfg).write_text("no es json")
        check("JSON roto → None", m._load_cycle_params(cfg, LOG, hoy) is None)


def test_tramo_de_las_2355():
    print("=== El ciclo de las 23:55 guarda el tramo de la noche siguiente ===")
    # 23:55 del lunes y 02:30 del martes deciden el mismo tramo.
    wd, hol = [5, 6], []
    check("23:55 lun y 02:30 mar → mismo tramo",
          operating_day(datetime(2026, 11, 16, 23, 55), wd, hol)
          == operating_day(datetime(2026, 11, 17, 2, 30), wd, hol) == date(2026, 11, 17))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    test_ciclo_y_recheck()
    test_otro_tramo_o_sin_fichero()
    test_tramo_de_las_2355()
    print()
    if failed:
        print(f"✗ {failed} fallidos, {passed} correctos")
        sys.exit(1)
    print(f"✓ Todos los tests de parámetros del ciclo pasaron ({passed})")
