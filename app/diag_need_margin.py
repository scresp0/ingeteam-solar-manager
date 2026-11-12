"""
diag_need_margin.py — ¿basta `safety_margin_kwh`? (v2.05)

Ejecutar dentro del contenedor (para resolver `influxdb:8086`):
  docker compose run --rm solar-manager python -m app.diag_need_margin
o desde la web (Tests → «Margen de seguridad (histórico)»).

Mide sobre el histórico de `solar_media_hora` (previsión de las 23:55 y real por
franja de 30 min) y `stats_diarias`:

  1. real/p50 por franja: el sesgo de Solcast a cada hora (mañanas, mediodía, tarde).
  2. Energía que la batería tuvo que aportar cada día desde las 08:00 por encima
     del mínimo (misma recursión que `decision._need_for_day`) frente a la que
     preveía el modelo:
       A = el de `decision.py` (consumo diurno plano, factor solar global);
       B = alternativa con perfil de consumo y factor por franja.
  3. Error del consumo nocturno frente a la media de 7 días.
  4. Si el margen configurado cubre la suma de los dos errores.

Solo informa: no afirma nada ni toca el inversor. Los factores se calculan sobre
los mismos días que se evalúan (optimista para el modelo B). Repetirlo en pleno
invierno, cuando el sol arranca más tarde y la mañana pesa más.
"""
import sys
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from statistics import mean, median

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.config import load_config
from app import storage

WINDOW_DAYS = 32
FIELDS = ("real_kwh", "forecast_p50_kwh", "forecast_p10_kwh", "house_kwh")
DAY = range(16, 48)          # franjas de 08:00 a 24:00


def _need(cons, pv, cap):
    """Energía sobre el mínimo necesaria a las 08:00 (recursión de _need_for_day, sin margen)."""
    n = 0.0
    for s in reversed(DAY):
        n = min(cap, max(0.0, n + cons[s] - pv[s]))
    return n


def _stats(label, err):
    e = sorted(err)
    return (f"{label}: media {mean(e):+.2f}  mediana {median(e):+.2f}  "
            f"p90 {e[int(.9 * len(e))]:+.2f}  máx {e[-1]:+.2f} kWh")


def main() -> None:
    cfg = load_config("config.yaml")
    if not cfg.influxdb.enabled:
        print("InfluxDB deshabilitado en config — nada que hacer.")
        return
    ic = cfg.influxdb
    margin = cfg.charging.safety_margin_kwh
    rf = storage.get_dynamic_risk_factor(
        ic, window_days=cfg.charging.risk_factor_window_days,
        min_days=cfg.charging.risk_factor_min_days_in_window)
    rf = cfg.charging.risk_factor if rf is None else rf
    cap = (cfg.charging.max_soc_pct - cfg.charging.min_soc_pct) / 100 \
        * cfg.installation.battery_capacity_kwh

    q = f"""
from(bucket: "{ic.bucket}")
  |> range(start: -{WINDOW_DAYS}d)
  |> filter(fn: (r) => r._measurement == "solar_media_hora")
  |> filter(fn: (r) => {" or ".join(f'r._field == "{f}"' for f in FIELDS)})
"""
    d = defaultdict(lambda: defaultdict(dict))
    for t in storage._query(ic, q):
        for r in t.records:
            ts = r.get_time()
            d[ts.date()][ts.hour * 2 + ts.minute // 30][r.get_field()] = r.get_value()
    days = [k for k in sorted(d)
            if all(all(f in d[k].get(s, {}) for f in FIELDS) for s in DAY)]
    if len(days) < 7:
        print(f"Solo {len(days)} días completos en {WINDOW_DAYS} d — insuficiente.")
        return

    def eff(k, s):
        return d[k][s]["forecast_p10_kwh"] * rf + d[k][s]["forecast_p50_kwh"] * (1 - rf)

    real_tot = sum(d[k][s]["real_kwh"] for k in days for s in DAY)
    bias = real_tot / sum(d[k][s]["forecast_p50_kwh"] for k in days for s in DAY)
    flat = mean(sum(d[k][s]["house_kwh"] for s in DAY) for k in days) / len(DAY)
    slot_bias = {s: sum(d[k][s]["real_kwh"] for k in days)
                 / max(1e-9, sum(eff(k, s) for k in days)) for s in DAY}
    house_prof = {s: median(d[k][s]["house_kwh"] for k in days) for s in DAY}

    print(f"\n{len(days)} días ({days[0]} → {days[-1]}) · rf {rf:.2f} · "
          f"factor global real/p50 {bias:.3f} · consumo diurno medio {flat * 2:.2f} kW · "
          f"margen {margin} kWh")

    print("\n=== 1. real/p50 por franja ===")
    for s in DAY:
        p50 = sum(d[k][s]["forecast_p50_kwh"] for k in days)
        real = sum(d[k][s]["real_kwh"] for k in days)
        if p50 > 0.05 * len(days) or real > 0.05 * len(days):
            print(f"  {s // 2:02d}:{30 * (s % 2):02d}  {real / p50 if p50 else float('nan'):5.2f}"
                  f"  ({real / len(days):.2f} / {p50 / len(days):.2f} kWh)")

    print("\n=== 2. Energía necesaria a las 08:00 sobre el mínimo (kWh) ===")
    print("  fecha        real  modelo A  modelo B")
    err_a, err_b = [], []
    for k in days:
        r = _need({s: d[k][s]["house_kwh"] for s in DAY},
                  {s: d[k][s]["real_kwh"] for s in DAY}, cap)
        a = _need({s: flat for s in DAY}, {s: eff(k, s) * bias for s in DAY}, cap)
        b = _need(house_prof, {s: eff(k, s) * slot_bias[s] for s in DAY}, cap)
        err_a.append(r - a)
        err_b.append(r - b)
        print(f"  {k}  {r:5.2f}   {a:5.2f}     {b:5.2f}")
    print("  " + _stats("error real−A (actual)  ", err_a))
    print("  " + _stats("error real−B (por franja)", err_b))

    print("\n=== 3. Consumo nocturno real − media de 7 días ===")
    qn = f"""
from(bucket: "{ic.bucket}")
  |> range(start: -{WINDOW_DAYS + 7}d)
  |> filter(fn: (r) => r._measurement == "stats_diarias" and r._field == "night_consumption_kwh")
  |> filter(fn: (r) => r._value > 0.5)
"""
    night = sorted((r.get_time().date(), r.get_value())
                   for t in storage._query(ic, qn) for r in t.records)
    err_n = [night[i][1] - mean(v for _, v in night[i - 7:i]) for i in range(7, len(night))]
    if err_n:
        print("  " + _stats("error nocturno", err_n))

    print("\n=== 4. ¿Cubre el margen? ===")
    worst = max(err_a) + (max(err_n) if err_n else 0.0)
    p90 = sorted(err_a)[int(.9 * len(err_a))] + (sorted(err_n)[int(.9 * len(err_n))] if err_n else 0.0)
    print(f"  días en que el error de la mañana supera el margen: {sum(e > margin for e in err_a)}")
    print(f"  mañana + noche, p90: {p90:+.2f} kWh · peores coincidiendo: {worst:+.2f} kWh "
          f"· margen {margin} kWh")
    print("  (el error nocturno solo cuenta si la batería se usa de noche)")


if __name__ == "__main__":
    main()
