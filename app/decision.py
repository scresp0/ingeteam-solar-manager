"""
decision.py — lógica de decisión de carga y descarga de baterías (v2.0).

Una sola decisión por TRAMO VALLE: el tramo en curso o el siguiente cuando se
ejecuta (noche 00:00–08:00 de un laborable, o el día entero si es valle).

  decide(inp) → (ChargeDecision, DischargeDecision)

  1. CARGA (6.3.1), solo en la noche de un laborable: si ni bloqueando la
     descarga llega a las 08:00 la energía que piden las horas caras de ese día
     (más el margen), se carga de red hasta ella. Basta con mirar ese día: la
     noche siguiente vuelve a haber ventana de carga a precio valle.
  2. DESCARGA (6.3.2), todo o nada — el inversor no deja reservar una parte
     (probado el 2026-11-08: con 6.3.1 activa la batería no descarga nada):
       - se bloquea si usándola no llegaría a cubrir las horas caras de mañana;
       - si no, se simulan franja a franja los dos escenarios (libre o
         bloqueada en el tramo) hasta el final del horizonte y gana el que
         gasta menos red. La energía que falte después en horas caras se repone
         de red con pérdidas (÷ battery_roundtrip_efficiency), y la que sobre al
         final vale lo que costaría reponerla. En la práctica: usar la batería
         en el valle compensa si el sol la va a reponer (se desperdiciaría con
         la batería llena); si habría que reponerla de red, mejor tirar de red
         ahora y ahorrarse las pérdidas y el ciclo.
     La previsión se hace más pesimista con la distancia:
     rf del día k = risk_factor + k · risk_factor_step_per_day (tope 1 = p10).
     Día claro: (p10·rf + p50·(1−rf)) · solar_bias_factor, con el factor medido
     solo en días claros. Día nublado (p50 del día / clear_sky_kwh <
     cloudy_clarity_threshold, v2.07): p10 sin corregir (v2.16; hasta v2.15,
     p10 · solar_bias_factor).

is_valley_day(d, weekend_days, holidays) → bool
operating_day(now, weekend_days, holidays) → date   (día del tramo a decidir)
reference_date(night_cutoff_hour) → date            (solo lo usa solcast.py)
"""

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

NIGHT_END_H = 8.0          # fin del valle nocturno de los laborables
CHARGE_WINDOW_END_H = 8.0  # 6.3.1 carga de red 00:01–07:59
SLOT_H = 0.5               # franjas de Solcast


# ---------------------------------------------------------------------------
# Estructuras de datos
# ---------------------------------------------------------------------------

@dataclass
class SolarForecast:
    """Previsión de producción solar para un día (kWh)."""
    p10: float
    p50: float
    p90: float


@dataclass
class DaySolar:
    """Previsión de un día por franjas de 30 min.

    slots: [(hora_fin_local, p10_kwh, p50_kwh, p90_kwh)] con hora_fin en
    (0, 24] — la franja 23:30–24:00 tiene hora_fin 24.0 y pertenece a este día.
    """
    day: date
    slots: list = field(default_factory=list)

    def totals(self) -> SolarForecast:
        return SolarForecast(
            p10=round(sum(s[1] for s in self.slots), 2),
            p50=round(sum(s[2] for s in self.slots), 2),
            p90=round(sum(s[3] for s in self.slots), 2),
        )

    @classmethod
    def from_totals(cls, day: date, p10: float, p50: float, p90: float = 0.0,
                    start_h: float = 8.0, end_h: float = 18.0) -> "DaySolar":
        """Reparte unos totales en franjas iguales entre start_h y end_h
        (tests y dry_run, donde no hay franjas reales)."""
        n = int((end_h - start_h) / SLOT_H)
        return cls(day, [(start_h + SLOT_H * (i + 1), p10 / n, p50 / n, p90 / n)
                         for i in range(n)])


@dataclass
class DecisionInput:
    """Todos los datos necesarios para tomar la decisión."""
    forecast_day1: SolarForecast       # totales del día del tramo (persistencia y log)
    forecast_day2: SolarForecast

    soc_actual_pct: float
    battery_capacity_kwh: float
    min_soc_pct: float
    max_soc_pct: float

    daily_consumption_kwh: float
    night_consumption_kwh: float
    safety_margin_kwh: float

    risk_factor: float
    # Multiplicador aplicado a la solar efectiva para corregir el sesgo
    # sistemático del forecast Solcast (real/p50 medio histórico).
    solar_bias_factor: float = 1.0

    weekend_days: list = field(default_factory=lambda: [5, 6])
    holidays: list = field(default_factory=list)

    # v2.0
    now: Optional[datetime] = None     # hora local (naive) de la ejecución
    solar_days: list = field(default_factory=list)   # [DaySolar], el 1º = día del tramo
    risk_factor_step_per_day: float = 0.15
    battery_roundtrip_efficiency: float = 0.9   # red → batería → casa
    # v2.07 — día nublado: si p50 del día / clear_sky_kwh < umbral, rf = 1 (p10).
    # Umbral 0 o referencia None = regla desactivada.
    clear_sky_kwh: Optional[float] = None
    cloudy_clarity_threshold: float = 0.0

    @property
    def forecast(self) -> SolarForecast:
        return self.forecast_day1


@dataclass
class ChargeDecision:
    """Resultado de la decisión de carga (6.3.1)."""
    charge_needed: bool
    target_soc_pct: float
    target_kwh: float
    to_charge_kwh: float
    solar_effective_kwh: float      # solar efectiva del día del tramo, día completo
    energy_stored_kwh: float
    energy_at_dawn_kwh: float       # energía prevista al final del tramo con la acción elegida
    deficit_kwh: float              # energía que falta para la reserva ni bloqueando
    clamped: bool
    valley_day_skip: bool = False   # el día del tramo es valle (nombre histórico, InfluxDB)
    dry_run: bool = False
    # v2.09 — carga de reserva: día valle con SOC bajo el mínimo → cargar de red
    # hasta el mínimo (Prog 2 de 6.3.1 hasta las 23:59; se libera al llegar).
    valley_reserve: bool = False


@dataclass
class DischargeDecision:
    """Resultado de la decisión de descarga (6.3.2)."""
    discharge_blocked: bool
    reason: str = ""
    energy_end_day1_kwh: float = 0.0   # energía prevista al final del tramo con la acción elegida
    deficit_day2_kwh: float = 0.0      # (histórico) = deficit_kwh de la carga
    reserve_kwh: float = 0.0           # energía necesaria a las 08:00 (horas caras de mañana)
    energy_end_free_kwh: float = 0.0   # energía al final del tramo usando la batería libre
    grid_saving_kwh: float = 0.0       # red que ahorra bloquear frente a dejarla libre (<0: cuesta)


@dataclass
class _Plan:
    """Cálculo intermedio de decide(); lo usan los one-liners y el resumen."""
    day: date
    valley: bool
    start_h: float
    end_h: float
    energy: float
    e_min: float
    e_max: float
    reserve: float         # energía necesaria a las 08:00 para las horas caras de mañana
    end_free: float
    end_block: float
    action: str            # "free" | "block" | "block_need" | "charge"
    target_kwh: float
    reserve_charge: bool   # v2.09: día valle con SOC bajo el mínimo → cargar hasta e_min
    days: list             # [(fecha, valle, rf, solar_efectiva_kwh)]
    clamped: bool
    saving: float          # coste_libre − coste_bloqueada (kWh de red)


# ---------------------------------------------------------------------------
# Funciones auxiliares
# ---------------------------------------------------------------------------

def is_valley_day(d: date, weekend_days: list, holidays: list) -> bool:
    """Devuelve True si el día d tiene tarifa valle todo el día."""
    if d.weekday() in weekend_days:
        return True
    return d.isoformat() in holidays


def reference_date(night_cutoff_hour: int = 8) -> date:
    """
    Fecha de referencia nocturna (la usa solcast.get_day1_intervals): antes de
    night_cutoff_hour se considera que es la noche del día anterior.
    """
    now = datetime.now()
    if now.hour < night_cutoff_hour:
        return now.date() - timedelta(days=1)
    return now.date()


def soc_setpoint(pct: float) -> int:
    """SOC objetivo que se escribe en el inversor, que solo admite enteros: el
    entero más cercano, con los .5 hacia arriba (91,2 → 91; 91,5 → 92). `round()`
    de Python lleva los .5 al par (92,5 → 92), y el objetivo sale con un decimal."""
    return int(math.floor(pct + 0.5))


def operating_day(now: datetime, weekend_days: list, holidays: list) -> date:
    """Día del tramo valle que se decide.

    Se adelanta 10 min para que el ciclo de las 23:55 decida el día siguiente.
    - antes de las 08:00, o en un día valle → ese mismo día (tramo en curso);
    - un laborable a partir de las 08:00 → el día siguiente (su noche valle).
    """
    t = now + timedelta(minutes=10)
    d = t.date()
    if t.hour + t.minute / 60 < NIGHT_END_H or is_valley_day(d, weekend_days, holidays):
        return d
    return d + timedelta(days=1)


def _clarity(inp: DecisionInput, k: int) -> Optional[float]:
    """Claridad prevista del día k: p50 del día / referencia de cielo despejado.
    None si la regla del día nublado no aplica (sin referencia o sin ese día)."""
    if not inp.clear_sky_kwh or inp.clear_sky_kwh <= 0 or k >= len(inp.solar_days):
        return None
    return sum(s[2] for s in inp.solar_days[k].slots) / inp.clear_sky_kwh


def _is_cloudy(inp: DecisionInput, k: int) -> bool:
    c = _clarity(inp, k)
    return c is not None and c < inp.cloudy_clarity_threshold


def backup_min_soc(inp: DecisionInput, base_pct: float, cloudy_pct: float) -> Optional[float]:
    """SOC mínimo que conviene para el tramo (v2.08): `cloudy_pct` si el día del
    tramo es nublado (misma regla que _is_cloudy), `base_pct` si no.

    Sube la reserva para cortes cuando el sol no la repondría. None si no se
    puede clasificar el día (sin referencia de cielo despejado o sin previsión,
    p. ej. Solcast caído): entonces no se toca el inversor."""
    if not inp.solar_days or not inp.solar_days[0].slots or _clarity(inp, 0) is None:
        return None
    return cloudy_pct if _is_cloudy(inp, 0) else base_pct


def day_rf(risk_factor: float, step_per_day: float, k: int,
           clarity: Optional[float], cloudy_threshold: float) -> float:
    """rf del día k. En un día nublado la realidad cae cerca de p10 y la media
    dinámica (dominada por días de sol) se queda corta: se usa p10 (v2.07).
    Pública para que el dashboard pinte la misma solar que usa la decisión."""
    if clarity is not None and clarity < cloudy_threshold:
        return 1.0
    return min(1.0, risk_factor + step_per_day * k)


def day_bias(bias: float, clarity: Optional[float], cloudy_threshold: float) -> float:
    """Factor de calibración del día. En un día nublado la realidad cae cerca de
    p10 tal cual (Σreal/Σp10 = 1,17 en oct–nov de 2026): recortarlo con el factor
    de los días de sol lo dejaba en la mitad (v2.16). Pública por el dashboard."""
    if clarity is not None and clarity < cloudy_threshold:
        return 1.0
    return bias


def effective_kwh(p10: float, p50: float, rf: float, bias: float) -> float:
    """Solar efectiva de una franja: mezcla p10/p50 según rf, calibrada con bias."""
    return (p10 * rf + p50 * (1.0 - rf)) * bias


def _rf(inp: DecisionInput, k: int) -> float:
    return day_rf(inp.risk_factor, inp.risk_factor_step_per_day, k,
                  _clarity(inp, k), inp.cloudy_clarity_threshold)


def _bias(inp: DecisionInput, k: int) -> float:
    return day_bias(inp.solar_bias_factor, _clarity(inp, k), inp.cloudy_clarity_threshold)


def _cons_rate(inp: DecisionInput, end_h: float) -> float:
    """kWh/h de la casa en la franja que acaba a end_h: noche (00–08) o día (08–24)."""
    if end_h <= NIGHT_END_H:
        return inp.night_consumption_kwh / NIGHT_END_H
    return max(0.0, inp.daily_consumption_kwh - inp.night_consumption_kwh) / (24.0 - NIGHT_END_H)


def _timeline(inp: DecisionInput, day0: date, start_h: float, horizon: int) -> list:
    """Franjas de 30 min desde start_h del día 0 hasta el final del horizonte:
    [(k, hora_fin, solar_efectiva_kwh, consumo_kwh, es_valle)]."""
    out = []
    for k in range(horizon):
        valley_day = is_valley_day(day0 + timedelta(days=k), inp.weekend_days, inp.holidays)
        rf, bias = _rf(inp, k), _bias(inp, k)
        pv = {}
        if k < len(inp.solar_days):
            for end_h, p10, p50, _p90 in inp.solar_days[k].slots:
                pv[end_h] = effective_kwh(p10, p50, rf, bias)
        h = SLOT_H
        while h <= 24.0 + 1e-9:
            if k > 0 or h > start_h + 1e-9:
                out.append((k, h, pv.get(h, 0.0), _cons_rate(inp, h) * SLOT_H,
                            valley_day or h <= NIGHT_END_H))
            h += SLOT_H
    return out


def _simulate(inp, timeline, energy, e_min, e_max, end_h, block: bool) -> tuple:
    """Simula la batería franja a franja. En el tramo (día 0 hasta end_h) la
    descarga está libre o bloqueada según `block`; después, los tramos valle se
    suponen bloqueados (la casa tira de red, la batería solo gana el excedente) y
    en los no valle la batería cubre la casa. Devuelve (red_en_tramo,
    red_en_horas_caras, energía_final, vertido_solar). La red de los tramos
    valle futuros es la misma en los dos escenarios y no se cuenta."""
    level = max(e_min, energy)
    grid_tramo = grid_paid = spill = 0.0
    for k, h, eff, cons, valle in timeline:
        in_tramo = k == 0 and h <= end_h + 1e-9
        net = eff - cons
        if (in_tramo and block) or (not in_tramo and valle):
            if in_tramo:
                grid_tramo += max(0.0, -net)
            level += max(0.0, net)
        else:
            level += net
            if level < e_min:
                if in_tramo:
                    grid_tramo += e_min - level
                else:
                    grid_paid += e_min - level
                level = e_min
        if level > e_max:
            spill += level - e_max
            level = e_max
    return grid_tramo, grid_paid, level, spill


def _need_for_day(inp, timeline, e_min, e_max) -> float:
    """Energía mínima a las 08:00 del día 0 para cubrir sus horas caras
    (08–24) sin bajar del mínimo, más el margen de seguridad.

    El margen es el suelo de todo el recorrido, no solo el punto de partida a
    las 24:00: si fuera solo eso, el excedente de mediodía lo anularía y la
    mañana, antes de que el sol cubra la casa, quedaría sin margen (v2.05,
    noche del 2026-11-12)."""
    floor = min(e_max, e_min + inp.safety_margin_kwh)
    need = floor
    for k, h, eff, cons, _ in reversed(timeline):
        if k == 0 and h > NIGHT_END_H:
            need = min(e_max, max(floor, need + cons - eff))
    return need


def _plan(inp: DecisionInput) -> _Plan:
    now = inp.now or datetime.now()
    cap = inp.battery_capacity_kwh
    e_min = inp.min_soc_pct / 100.0 * cap
    e_max = inp.max_soc_pct / 100.0 * cap
    energy = inp.soc_actual_pct / 100.0 * cap
    eta = inp.battery_roundtrip_efficiency

    day0 = operating_day(now, inp.weekend_days, inp.holidays)
    if inp.solar_days and inp.solar_days[0].day != day0:
        raise ValueError(f"solar_days empieza en {inp.solar_days[0].day}, se esperaba {day0}")
    horizon = max(1, len(inp.solar_days))
    valley0 = is_valley_day(day0, inp.weekend_days, inp.holidays)

    start_h = now.hour + now.minute / 60 if now.date() == day0 else 0.0
    end_h = 24.0 if valley0 else NIGHT_END_H
    tl = _timeline(inp, day0, start_h, horizon)

    def cost(block: bool) -> tuple[float, float]:
        g_tramo, g_paid, final, _ = _simulate(inp, tl, energy, e_min, e_max, end_h, block)
        # Lo que falte en horas caras se carga antes de red, con pérdidas; la
        # energía que queda al final vale lo que costaría reponerla.
        return g_tramo + (g_paid - final) / eta, final

    cost_free, _ = cost(False)
    cost_block, _ = cost(True)
    end_free = _simulate(inp, [s for s in tl if s[0] == 0 and s[1] <= end_h + 1e-9],
                         energy, e_min, e_max, end_h, False)[2]
    end_block = _simulate(inp, [s for s in tl if s[0] == 0 and s[1] <= end_h + 1e-9],
                          energy, e_min, e_max, end_h, True)[2]

    # La carga de red solo hace falta para las horas caras de mañana: la noche
    # siguiente vuelve a haber ventana de carga. Un día valle no las tiene.
    need = e_min if valley0 else _need_for_day(inp, tl, e_min, e_max)
    clamped = need >= e_max - 1e-9

    target = 0.0
    if not valley0 and end_block < need - 1e-9 and start_h < CHARGE_WINDOW_END_H:
        action = "charge"
        target = need
    elif end_free < need - 1e-9:
        action = "block_need"
    elif cost_block < cost_free - 1e-9:
        action = "block"
    else:
        action = "free"

    # v2.09 — Un día valle nunca carga para mañana, pero si el SOC está por debajo
    # del mínimo (p. ej. tras subirlo como reserva para cortes) se carga de red
    # hasta él. Va aparte de `action`: la descarga sigue su propio cálculo.
    # Tolerancia de 1 punto de SOC: con SOC Min reteniendo la batería, el SOC puede
    # quedarse en mínimo − 1 por redondeo y no merece una carga de red.
    reserve_charge = valley0 and energy < e_min - 0.01 * cap - 1e-9
    if reserve_charge:
        target = e_min

    days = []
    for k in range(horizon):
        d = day0 + timedelta(days=k)
        solar = _day_solar(inp, k)
        days.append((d, is_valley_day(d, inp.weekend_days, inp.holidays),
                     round(_rf(inp, k), 2), round(solar, 2)))

    return _Plan(day0, valley0, start_h, end_h, energy, e_min, e_max, need,
                 end_free, end_block, action, target, reserve_charge, days, clamped,
                 round(cost_free - cost_block, 2))


def _day_solar(inp: DecisionInput, k: int) -> float:
    """Solar efectiva del día k completo (también las franjas ya pasadas)."""
    if k >= len(inp.solar_days):
        return 0.0
    rf, bias = _rf(inp, k), _bias(inp, k)
    return sum(effective_kwh(p10, p50, rf, bias)
               for _, p10, p50, _ in inp.solar_days[k].slots)


# ---------------------------------------------------------------------------
# Decisión
# ---------------------------------------------------------------------------

def decide(inp: DecisionInput, dry_run: bool = False) -> tuple[ChargeDecision, DischargeDecision]:
    """Decide carga (6.3.1) y descarga (6.3.2) para el tramo valle en curso o siguiente."""
    p = _plan(inp)
    cap = inp.battery_capacity_kwh
    charge = p.action == "charge" or p.reserve_charge
    if p.action == "charge":
        end = p.target_kwh
    elif p.action == "free":
        end = p.end_free
    else:
        end = p.end_block

    reasons = {
        "free": "usar la batería ahora no cuesta red: el sol la repone",
        "block": "lo que se gaste ahora habría que reponerlo de red con pérdidas",
        "block_need": "usándola no llegaría a cubrir las horas caras de mañana",
        "charge": "ni bloqueándola cubre las horas caras de mañana — cargar de red",
    }
    cd = ChargeDecision(
        charge_needed=charge,
        target_soc_pct=round(p.target_kwh / cap * 100.0, 1) if charge else 0.0,
        target_kwh=round(p.target_kwh, 2) if charge else 0.0,
        to_charge_kwh=round(max(0.0, p.target_kwh - p.energy), 2) if charge else 0.0,
        solar_effective_kwh=p.days[0][3],
        energy_stored_kwh=round(p.energy, 2),
        energy_at_dawn_kwh=round(end, 2),
        deficit_kwh=round(max(0.0, p.reserve - p.end_block), 2),
        clamped=p.clamped,
        valley_day_skip=p.valley,
        dry_run=dry_run,
        valley_reserve=p.reserve_charge,
    )
    dd = DischargeDecision(
        # Cargando, la ventana de 6.3.1 ya impide descargar en el valle.
        discharge_blocked=p.action in ("block", "block_need"),
        reason=reasons[p.action],
        energy_end_day1_kwh=round(end, 2),
        deficit_day2_kwh=cd.deficit_kwh,
        reserve_kwh=round(p.reserve, 2),
        energy_end_free_kwh=round(p.end_free, 2),
        grid_saving_kwh=p.saving,
    )
    return cd, dd


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------

_DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def _pct_kwh(kwh: float, capacity_kwh: float) -> str:
    """Energía como «% de batería (kWh)», p.ej. «66% (14.8 kWh)»."""
    return f"{round(kwh / capacity_kwh * 100)}% ({round(kwh, 2)} kWh)"


def _dia(p: _Plan) -> str:
    return f"{_DIAS[p.day.weekday()]} {p.day.strftime('%d/%m')}"


def _tramo(p: _Plan) -> str:
    return f"valle {_dia(p)}" if p.valley else f"noche {_dia(p)}"


def _horizonte(p: _Plan) -> str:
    a, b = p.days[0][0], p.days[-1][0]
    return f"horizonte {len(p.days)} días ({_DIAS[a.weekday()]}–{_DIAS[b.weekday()]})"


def decision_summary(inp: DecisionInput, charge: ChargeDecision,
                     discharge: DischargeDecision) -> str:
    """Resumen detallado para el log (INFO)."""
    p = _plan(inp)
    cap = inp.battery_capacity_kwh
    lines = [
        "=== Decisión de carga/descarga ===",
        f"  Tramo                          : {_tramo(p)} {p.start_h:05.2f}h → {p.end_h:05.2f}h",
        f"  Energía actual                 : {_pct_kwh(p.energy, cap)}",
        f"  Consumo noche / día            : {inp.night_consumption_kwh} / "
        f"{round(inp.daily_consumption_kwh - inp.night_consumption_kwh, 2)} kWh",
    ]
    for k, (d, v, rf, solar) in enumerate(p.days):
        c = _clarity(inp, k)
        tag = ""
        if c is not None:
            tag = f" · claridad {c:.2f}" + (" (nublado → p10)" if _is_cloudy(inp, k) else "")
        lines.append(f"  {_DIAS[d.weekday()]} {d.strftime('%d/%m')} {'valle  ' if v else 'laboral'}"
                     f"         : rf {rf} · solar efectiva {solar} kWh{tag}")
    lines += [
        f"  Necesario a las 08:00          : {_pct_kwh(p.reserve, cap)}"
        + (" (tope)" if p.clamped else ""),
        f"  Fin del tramo libre / bloqueada: {_pct_kwh(p.end_free, cap)} / {_pct_kwh(p.end_block, cap)}",
        f"  Red que ahorra bloquear        : {p.saving} kWh (rendimiento {inp.battery_roundtrip_efficiency})",
        f"  → {discharge.reason}",
    ]
    if charge.charge_needed:
        lines.append(f"  → CARGAR de red hasta SOC {charge.target_soc_pct}% (+{charge.to_charge_kwh} kWh)")
    if charge.dry_run:
        lines.append("  [DRY RUN — no se modificará el inversor]")
    return "\n".join(lines)


def charge_oneliner(inp: DecisionInput, result: ChargeDecision) -> str:
    p = _plan(inp)
    cap = inp.battery_capacity_kwh
    soc = f"SOC {inp.soc_actual_pct:g}% ({round(inp.soc_actual_pct * cap / 100, 1)} kWh)"
    fin = "fin valle" if p.valley else "alba"
    # «día»: es el sol del día del tramo (08–24 h o resto del día valle), no el de la
    # noche, que va justo antes en la línea y confundía (2026-11-17).
    solar = f"solar efectiva día {_dia(p)} {_pct_kwh(result.solar_effective_kwh, cap)}"

    if result.charge_needed:
        reserva = "reserva hasta SOC mín (se libera al llegar) · " if result.valley_reserve else ""
        return (
            f"[CARGA] SÍ → SOC {result.target_soc_pct}% · "
            f"+{result.to_charge_kwh} kWh desde red · {reserva}{_tramo(p)} · "
            f"{soc} → {fin} {_pct_kwh(result.energy_at_dawn_kwh, cap)} · "
            f"{solar} · déficit {_pct_kwh(result.deficit_kwh, cap)}"
        )
    motivo = "día valle" if p.valley else "batería suficiente"
    return (
        f"[CARGA] NO · {motivo} · {_tramo(p)} · "
        f"{soc} → {fin} {_pct_kwh(result.energy_at_dawn_kwh, cap)} · {solar}"
    )


def discharge_oneliner(inp: DecisionInput, result: DischargeDecision) -> str:
    p = _plan(inp)
    estado = "BLOQUEADA" if result.discharge_blocked else "LIBRE"
    if p.action == "block_need":
        detalle = "usándola no cubriría las horas caras de mañana"
    elif p.action == "charge":
        detalle = "la carga de 6.3.1 ya la retiene en el valle"
    elif result.discharge_blocked:
        detalle = f"bloquear ahorra {result.grid_saving_kwh} kWh de red"
    else:
        detalle = f"usarla ahorra {round(-result.grid_saving_kwh, 2)} kWh de red"
    return f"[DESCARGA] {estado} · {_tramo(p)} · {detalle} · {_horizonte(p)}"
