"""
test_decision.py — tests unitarios de la decisión de carga/descarga (v2.0).

Ejecutar con:
  docker compose run --rm solar-manager python -m app.test_decision
"""
from datetime import date, datetime, timedelta
from unittest.mock import patch

from app.decision import (
    DaySolar, DecisionInput, decide, decision_summary,
    charge_oneliner, discharge_oneliner,
    is_valley_day, operating_day, reference_date, _day_solar, _plan, backup_min_soc,
    soc_setpoint,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

WEEKEND_DAYS = [5, 6]
HOLIDAYS = []
CAP = 21.8

# Valores de producción del 2026-11-08 (dinámicos del log de ese día).
BASE = dict(
    battery_capacity_kwh=CAP,
    daily_consumption_kwh=10.724,
    night_consumption_kwh=2.607,
    risk_factor=0.315,
    solar_bias_factor=0.888,
    min_soc_pct=30.0,
    max_soc_pct=100.0,
    safety_margin_kwh=1.0,
    weekend_days=WEEKEND_DAYS,
    holidays=HOLIDAYS,
)

SUNNY  = (25.0, 32.0, 36.0)   # verano
GOOD   = (8.0, 12.0, 15.0)
POOR   = (1.12, 1.96, 3.3)    # martes 10/11
MEDIUM = (3.18, 4.84, 7.0)    # lunes 09/11


def make_inp(now, soc, days, **kwargs):
    """`days`: totales (p10, p50, p90) de cada día del horizonte desde el del tramo."""
    holidays = kwargs.get("holidays", HOLIDAYS)
    d0 = operating_day(now, WEEKEND_DAYS, holidays)
    solar = [DaySolar.from_totals(d0 + timedelta(days=k), *t) for k, t in enumerate(days)]
    return DecisionInput(
        forecast_day1=solar[0].totals(),
        forecast_day2=solar[1].totals() if len(solar) > 1 else solar[0].totals(),
        soc_actual_pct=soc, now=now, solar_days=solar,
        **{**BASE, **kwargs},
    )


def ok(msg):
    print(f"  ✓  {msg}")


def fail(msg):
    print(f"  ✗  {msg}")
    raise AssertionError(msg)


def check(desc, cond, extra=""):
    if cond:
        ok(desc)
    else:
        fail(f"{desc} {extra}")


SAT_2355 = datetime(2026, 11, 7, 23, 55)    # sábado → decide el domingo 08/11
SUN_1600 = datetime(2026, 11, 8, 16, 0)     # domingo, valle en curso
SUN_2355 = datetime(2026, 11, 8, 23, 55)    # domingo → decide la noche del lunes 09/11
MON_0230 = datetime(2026, 11, 9, 2, 30)     # lunes de madrugada, tramo en curso


# ---------------------------------------------------------------------------
# Tests de is_valley_day
# ---------------------------------------------------------------------------

print("\n=== is_valley_day ===")

lunes = date(2026, 4, 13)
assert lunes.weekday() == 0
assert not is_valley_day(lunes, WEEKEND_DAYS, [])
ok("lunes no es valle")

sabado = date(2026, 4, 11)
assert sabado.weekday() == 5
assert is_valley_day(sabado, WEEKEND_DAYS, [])
ok("sábado es valle")

domingo = date(2026, 4, 12)
assert is_valley_day(domingo, WEEKEND_DAYS, [])
ok("domingo es valle")

festivo = date(2026, 12, 25)
assert is_valley_day(festivo, WEEKEND_DAYS, ["2026-12-25"])
ok("festivo explícito es valle")

martes_festivo = date(2026, 12, 8)
assert not is_valley_day(martes_festivo, WEEKEND_DAYS, [])
assert is_valley_day(martes_festivo, WEEKEND_DAYS, ["2026-12-08"])
ok("festivo en martes solo es valle si está en la lista")


# ---------------------------------------------------------------------------
# Tests de reference_date
# ---------------------------------------------------------------------------

print("\n=== reference_date ===")

def mock_now(dt: datetime):
    """Parchea datetime.now() dentro de app.decision."""
    class _MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt
    return patch("app.decision.datetime", _MockDatetime)

with mock_now(datetime(2026, 4, 16, 23, 55)):
    assert reference_date(8) == date(2026, 4, 16)
    ok("23:55 del jueves → referencia = jueves")

with mock_now(datetime(2026, 4, 17, 0, 30)):
    assert reference_date(8) == date(2026, 4, 16)
    ok("00:30 del viernes → referencia = jueves (día anterior)")

with mock_now(datetime(2026, 4, 17, 7, 59)):
    assert reference_date(8) == date(2026, 4, 16)
    ok("07:59 → todavía madrugada, referencia = día anterior")

with mock_now(datetime(2026, 4, 17, 8, 0)):
    assert reference_date(8) == date(2026, 4, 17)
    ok("08:00 → ya es día actual, referencia = hoy")

with mock_now(datetime(2026, 4, 17, 5, 0)):
    assert reference_date(6) == date(2026, 4, 16)
    ok("05:00 con cutoff=6 → referencia = día anterior")

with mock_now(datetime(2026, 4, 17, 6, 0)):
    assert reference_date(6) == date(2026, 4, 17)
    ok("06:00 con cutoff=6 → referencia = hoy")




# ---------------------------------------------------------------------------
# operating_day: qué tramo valle se decide según la hora
# ---------------------------------------------------------------------------

print("\n=== operating_day ===")
cases = [
    (datetime(2026, 11, 6, 23, 55), date(2026, 11, 7), "viernes 23:55 → sábado (valle)"),
    (SAT_2355, date(2026, 11, 8), "sábado 23:55 → domingo"),
    (SUN_1600, date(2026, 11, 8), "domingo 16:00 → el resto del domingo"),
    (SUN_2355, date(2026, 11, 9), "domingo 23:55 → noche del lunes"),
    (MON_0230, date(2026, 11, 9), "lunes 02:30 → tramo en curso"),
    (datetime(2026, 11, 9, 16, 0), date(2026, 11, 10), "lunes 16:00 → noche del martes"),
]
for now, esperado, desc in cases:
    check(desc, operating_day(now, WEEKEND_DAYS, []) == esperado, operating_day(now, WEEKEND_DAYS, []))
check("martes festivo 16:00 → el resto del festivo",
      operating_day(datetime(2026, 12, 8, 16, 0), WEEKEND_DAYS, ["2026-12-08"]) == date(2026, 12, 8))


# ---------------------------------------------------------------------------
# El caso que motivó v2.0: fin de semana antes de un lunes y un martes malos
# ---------------------------------------------------------------------------

print("\n=== fin de semana con lunes y martes de poco sol ===")
inp = make_inp(SAT_2355, 89, [(3.93, 6.69, 9.0), MEDIUM, POOR, MEDIUM])
c, d = decide(inp)
check("sábado 23:55: bloquea el domingo", d.discharge_blocked, d)
check("sábado 23:55: un día valle nunca carga de red", not c.charge_needed, c)
check("sábado 23:55: bloquear ahorra red", d.grid_saving_kwh > 0, d.grid_saving_kwh)

inp = make_inp(SUN_1600, 100, [(0, 0, 0), MEDIUM, POOR, MEDIUM])
c, d = decide(inp)
check("domingo 16:00 (el error de v1.x): sigue bloqueada", d.discharge_blocked, d)
check("domingo 16:00: el tramo empieza a las 16:00", _plan(inp).start_h == 16.0)

inp = make_inp(SUN_2355, 98, [MEDIUM, POOR, MEDIUM, MEDIUM])
c, d = decide(inp)
check("domingo 23:55, SOC 98%: no hace falta cargar", not c.charge_needed, c)
check("domingo 23:55: la noche del lunes tira de red", d.discharge_blocked, d)


# ---------------------------------------------------------------------------
# Sol de sobra: usar la batería en el valle no cuesta red
# ---------------------------------------------------------------------------

print("\n=== verano ===")
inp = make_inp(datetime(2026, 7, 4, 23, 55), 95, [SUNNY] * 4)
c, d = decide(inp)
check("fin de semana soleado: descarga libre", not d.discharge_blocked, d)
check("usarla ahorra red (el sol la repone)", d.grid_saving_kwh < 0, d.grid_saving_kwh)

inp = make_inp(datetime(2026, 7, 6, 23, 55), 60, [SUNNY] * 4)
c, d = decide(inp)
check("noche laborable soleada, SOC 60%: ni carga ni bloqueo",
      not c.charge_needed and not d.discharge_blocked, (c, d))


# ---------------------------------------------------------------------------
# Carga de red: solo para las horas caras de mañana
# ---------------------------------------------------------------------------

print("\n=== carga de red ===")
lun = datetime(2026, 11, 9, 23, 55)   # → noche del martes 10/11
inp = make_inp(lun, 40, [POOR, MEDIUM, MEDIUM, MEDIUM])
c, d = decide(inp)
check("SOC 40% y martes malo: carga", c.charge_needed, c)
check("objetivo por encima del SOC actual", c.target_soc_pct > 40, c.target_soc_pct)
check("cargando, 6.3.2 no se toca (6.3.1 ya retiene la batería)", not d.discharge_blocked, d)
check("+kWh = objetivo − actual",
      abs(c.to_charge_kwh - (c.target_kwh - 0.40 * CAP)) < 0.02, c)
check("al alba llega con el objetivo", abs(c.energy_at_dawn_kwh - c.target_kwh) < 0.01, c)

# El objetivo cubre el consumo diurno menos el sol, más el margen, sobre el mínimo.
day_cons = 10.724 - 2.607
solar = _day_solar(inp, 0)
esperado = 0.30 * CAP + 1.0 + day_cons - solar
check("objetivo = mínimo + margen + consumo diurno − sol (día sin excedente)",
      abs(c.target_kwh - esperado) < 0.05, (c.target_kwh, esperado))

c0, _ = decide(make_inp(lun, 40, [POOR, MEDIUM, MEDIUM, MEDIUM], safety_margin_kwh=0.0))
check("el margen se suma una vez al objetivo",
      abs((c.target_kwh - c0.target_kwh) - 1.0) < 0.01, (c.target_kwh, c0.target_kwh))

# Mañana malo pero el resto del horizonte da igual: solo se carga para mañana.
c1, _ = decide(make_inp(lun, 40, [POOR, (0, 0, 0), (0, 0, 0), (0, 0, 0)]))
check("el horizonte no infla la carga (la noche siguiente se vuelve a cargar)",
      abs(c1.target_kwh - c.target_kwh) < 0.01, (c1.target_kwh, c.target_kwh))

# Noche del jueves 12/11 (re-evaluación de las 02:30, datos del log): SOC 34 %,
# mínimo 30 %, día con excedente a mediodía. Hasta v2.04 el excedente anulaba
# el margen y no cargaba con solo un 4 % útil para la mañana.
jue = dict(daily_consumption_kwh=10.013, night_consumption_kwh=2.809,
           risk_factor=0.352, solar_bias_factor=0.872, safety_margin_kwh=1.5)
inp = make_inp(datetime(2026, 11, 12, 2, 30), 34,
               [(4.81, 14.89, 24.69), (3.03, 9.99, 21.46),
                (0.79, 5.97, 17.9), (0.51, 6.02, 20.78)], **jue)
p = _plan(inp)
check("día con excedente: el margen se conserva a las 08:00",
      p.reserve >= 0.30 * CAP + 1.5 - 1e-9, p.reserve)
c, _ = decide(inp)
check("noche del 12/11 con SOC 34 % y mínimo 30 %: carga", c.charge_needed, c)

inp = make_inp(datetime(2026, 11, 13, 23, 55), 30, [(0, 0, 0)] * 4)   # viernes → sábado
c, d = decide(inp)
check("día valle con la batería en el mínimo: no carga", not c.charge_needed, c)

# Con la batería suficiente para mañana solo si no se usa de noche → bloquear.
need = _plan(make_inp(lun, 50, [POOR, MEDIUM, MEDIUM, MEDIUM])).reserve
soc = (need + 1.0) / CAP * 100      # cubre mañana, pero no tras gastar 2,6 kWh de noche
inp = make_inp(lun, soc, [POOR, MEDIUM, MEDIUM, MEDIUM])
c, d = decide(inp)
check("cubre mañana solo si no la usa de noche: bloquea sin cargar",
      d.discharge_blocked and not c.charge_needed, (c, d))
check("motivo: horas caras de mañana", "horas caras" in d.reason, d.reason)

inp = make_inp(datetime(2026, 11, 10, 2, 30), 40, [POOR, MEDIUM, MEDIUM, MEDIUM])
c, _ = decide(inp)
check("02:30 del martes: el mismo tramo, todavía con ventana de carga", c.charge_needed, c)


# ---------------------------------------------------------------------------
# Rendimiento, pesimismo y horizonte
# ---------------------------------------------------------------------------

print("\n=== parámetros ===")
# Sin sol que reponga nada y sin pérdidas, usar o no la batería sale igual → libre.
args = (SUN_2355, 98, [MEDIUM, POOR, MEDIUM, MEDIUM])
_, d1 = decide(make_inp(*args, battery_roundtrip_efficiency=1.0))
_, d9 = decide(make_inp(*args, battery_roundtrip_efficiency=0.9))
check("rendimiento 1.0: empate → libre", not d1.discharge_blocked, d1)
check("rendimiento 0.9: las pérdidas inclinan a bloquear", d9.discharge_blocked, d9)

inp = make_inp(SAT_2355, 89, [MEDIUM] * 4, risk_factor_step_per_day=0.15)
sol = [_day_solar(inp, k) for k in range(4)]
check("misma previsión → menos solar efectiva cuanto más lejos",
      sol[0] > sol[1] > sol[2] > sol[3], sol)
inp = make_inp(SAT_2355, 89, [MEDIUM] * 4, risk_factor=0.9, risk_factor_step_per_day=0.5)
check("el factor de riesgo no pasa de 1 (p10 puro)",
      abs(_day_solar(inp, 3) - 3.18 * 0.888) < 0.01, _day_solar(inp, 3))

inp = make_inp(SUN_2355, 98, [MEDIUM])
c, d = decide(inp)
check("horizonte de un día (Solcast corto o caído): decide igual", isinstance(d.discharge_blocked, bool))

try:
    bad = make_inp(SUN_2355, 98, [MEDIUM, POOR])
    bad.solar_days = bad.solar_days[1:]
    decide(bad)
    fail("previsión desalineada con el tramo debería fallar")
except ValueError:
    ok("previsión que no empieza en el día del tramo → ValueError")


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------
# Día nublado (v2.07): claridad = p50 / cielo despejado < umbral → p10 sin
# corregir (v2.16; hasta v2.15, p10 · calibración)
# ---------------------------------------------------------------------------

print("\n=== día nublado ===")
CLOUDY = dict(clear_sky_kwh=27.4, cloudy_clarity_threshold=0.5)
# 13/11: p10 3.42 / p50 10.55 → claridad 0.38 → nublado
NOV13 = (3.42, 10.55, 21.19)
inp = make_inp(SUN_2355, 40, [NOV13, MEDIUM], **CLOUDY)
check("día nublado → solar efectiva = p10 sin la calibración de los días claros",
      abs(_day_solar(inp, 0) - 3.42) < 0.01, _day_solar(inp, 0))
base = make_inp(SUN_2355, 40, [NOV13, MEDIUM])
check("sin referencia → como antes (mezcla con risk_factor)",
      abs(_day_solar(base, 0) - (3.42 * 0.315 + 10.55 * 0.685) * 0.888) < 0.01, _day_solar(base, 0))
off = make_inp(SUN_2355, 40, [NOV13, MEDIUM], clear_sky_kwh=27.4, cloudy_clarity_threshold=0.0)
check("umbral 0 → regla desactivada", abs(_day_solar(off, 0) - _day_solar(base, 0)) < 1e-9)
c_on, _ = decide(inp)
c_off, _ = decide(base)
check("nublado → objetivo de carga más alto",
      c_on.charge_needed and c_on.target_soc_pct > c_off.target_soc_pct,
      (c_on.target_soc_pct, c_off.target_soc_pct))

sunny = make_inp(SUN_2355, 40, [(25.0, 27.0, 27.4)], **CLOUDY)
check("día claro (claridad 0.99) → mezcla con risk_factor",
      abs(_day_solar(sunny, 0) - (25.0 * 0.315 + 27.0 * 0.685) * 0.888) < 0.01, _day_solar(sunny, 0))

CLEAR = (20.0, 26.0, 27.0)
far = make_inp(SUN_2355, 40, [CLEAR, CLEAR, NOV13], **CLOUDY)
check("la regla se aplica también a un día lejano del horizonte",
      abs(_day_solar(far, 2) - 3.42) < 0.01, _day_solar(far, 2))
check("y no a los días claros de ese horizonte",
      abs(_day_solar(far, 0) - (20.0 * 0.315 + 26.0 * 0.685) * 0.888) < 0.01, _day_solar(far, 0))
s_ = decision_summary(inp, *decide(inp))
check("el resumen marca el día nublado", "claridad 0.39 (nublado → p10)" in s_, s_)

print("\n=== carga de reserva en día valle (v2.09) ===")
SAT_1330 = datetime(2026, 11, 14, 13, 30)   # sábado, valle en curso
res = make_inp(SAT_1330, 40, [NOV13, MEDIUM], min_soc_pct=45.0)
c, d = decide(res)
check("día valle con SOC bajo el mínimo → carga hasta el mínimo",
      c.charge_needed and c.valley_reserve and c.target_soc_pct == 45.0, c)
check("la descarga sigue su propio cálculo (no se fuerza a LIBRE)",
      d.discharge_blocked == decide(make_inp(SAT_1330, 45, [NOV13, MEDIUM], min_soc_pct=45.0))[1].discharge_blocked, d)
check("el one-liner lo marca como reserva", "reserva hasta SOC mín" in charge_oneliner(res, c),
      charge_oneliner(res, c))
c, _ = decide(make_inp(SAT_1330, 44.5, [NOV13, MEDIUM], min_soc_pct=45.0))
check("1 punto por debajo (redondeo con SOC Min reteniendo) → no carga", not c.charge_needed, c)
c, _ = decide(make_inp(SAT_1330, 50, [NOV13, MEDIUM], min_soc_pct=45.0))
check("día valle con SOC sobre el mínimo → no carga", not c.charge_needed and not c.valley_reserve, c)
c, _ = decide(make_inp(SUN_2355, 40, [NOV13, MEDIUM], min_soc_pct=45.0))
check("noche laborable con SOC bajo el mínimo → carga normal, no de reserva",
      c.charge_needed and not c.valley_reserve and c.target_soc_pct > 45.0, c)

print("\n=== SOC mínimo dinámico (v2.08) ===")
check("día del tramo nublado → mínimo alto", backup_min_soc(inp, 30, 45) == 45)
check("día del tramo claro → mínimo normal", backup_min_soc(sunny, 30, 45) == 30)
check("solo cuenta el día del tramo (lejanos nublados no suben)",
      backup_min_soc(far, 30, 45) == 30)
check("sin referencia de cielo despejado → None (no se toca)",
      backup_min_soc(base, 30, 45) is None)
caido = make_inp(SUN_2355, 40, [NOV13], **CLOUDY)
caido.solar_days = [DaySolar(caido.solar_days[0].day, [])]
check("Solcast caído (sin franjas) → None, no se confunde con nublado",
      backup_min_soc(caido, 30, 45) is None)

# ---------------------------------------------------------------------------

print("\n=== one-liners y resumen ===")
inp = make_inp(lun, 40, [POOR, MEDIUM, MEDIUM, MEDIUM])
c, d = decide(inp)
l = charge_oneliner(inp, c)
check("[CARGA] SÍ con alba (noche laborable)", l.startswith("[CARGA] SÍ → SOC") and "→ alba " in l, l)
check("[DESCARGA] LIBRE", discharge_oneliner(inp, d).startswith("[DESCARGA] LIBRE ·"))

inp = make_inp(SAT_2355, 89, [(3.93, 6.69, 9.0), MEDIUM, POOR, MEDIUM])
c, d = decide(inp)
l = charge_oneliner(inp, c)
check("[CARGA] NO en día valle, sin «alba» (el email no pinta la fila)",
      l.startswith("[CARGA] NO · día valle") and "→ alba " not in l and "fin valle" in l, l)
l = discharge_oneliner(inp, d)
check("[DESCARGA] BLOQUEADA con ahorro y horizonte",
      l.startswith("[DESCARGA] BLOQUEADA ·") and "ahorra" in l and "horizonte 4 días (dom–mié)" in l, l)
s = decision_summary(inp, c, d)
check("el resumen lista los cuatro días", all(x in s for x in ("dom 08/11", "lun 09/11", "mar 10/11", "mié 11/11")), s)

d0 = DaySolar.from_totals(date(2026, 11, 8), 3.0, 6.0, 9.0)
check("DaySolar.from_totals conserva los totales",
      (d0.totals().p10, d0.totals().p50, d0.totals().p90) == (3.0, 6.0, 9.0), d0.totals())


# SOC objetivo que se escribe en el inversor: entero más cercano, .5 hacia arriba
for calc, esperado in [(91.2, 91), (91.5, 92), (92.5, 93), (90.5, 91), (88.6, 89),
                       (91.49, 91), (100.0, 100)]:
    check(f"soc_setpoint({calc}) = {esperado}", soc_setpoint(calc) == esperado, soc_setpoint(calc))


# ---------------------------------------------------------------------------
# Resumen
# ---------------------------------------------------------------------------

print("\n✓ Todos los tests de decision.py pasaron correctamente\n")
