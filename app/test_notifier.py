"""
test_notifier.py — tests del email de ciclo, sin SMTP.

Ejecutar con:
  docker compose run --rm solar-manager python -m app.test_notifier
  o con toda la batería:  make test

Por qué existe
--------------
`notifier.py` no tenía ningún test hasta v1.86 y es el módulo con el
acoplamiento más frágil del proyecto: el email HTML se construye **parseando el
texto del log** con expresiones regulares. Las tarjetas de decisión salen de las
líneas `[CARGA]`/`[DESCARGA]` que emite `decision.py`, la tabla ANTES/DESPUÉS de
las líneas que emite `main.py`, y los badges dinámico/config de las líneas de
parámetros. Nada de eso es una interfaz declarada: si alguien cambia un prefijo,
una preposición o un separador, el email pierde la tarjeta sin que falle nada.

Por eso el log de prueba NO se escribe a mano: se genera llamando a
`decision.charge_oneliner` / `discharge_oneliner` y reproduciendo los f-strings
de `main.py`. Si el formato cambia, estos tests fallan — que es justo el aviso
que hoy no existe.
"""
import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.decision import (
    DaySolar, DecisionInput, charge_oneliner, decide, discharge_oneliner,
    operating_day,
)
from app.version import VERSION
from app.notifier import (
    _build_html, _build_plain, _extract_config_change, _extract_decision_lines, _label_detail,
    _parse_decision, _parse_forecast_context, _render_config_change, _render_decision_cards,
)

passed = failed = 0


def check(desc, cond, extra=None):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓  {desc}")
    else:
        failed += 1
        print(f"  ✗  {desc}" + (f"  → {extra!r}" if extra is not None else ""))


# ── Construcción del log tal como lo emiten decision.py y main.py ──────────
BASE = dict(
    battery_capacity_kwh=22.55, daily_consumption_kwh=16.0,
    night_consumption_kwh=4.8, risk_factor=0.7, min_soc_pct=35.0,
    max_soc_pct=100.0, safety_margin_kwh=1.0, weekend_days=[5, 6], holidays=[],
)


def _inp(soc, p10, p50, ref, **kw):
    """Ciclo de las 23:55 del día `ref`, con la misma previsión todo el horizonte."""
    now = datetime.combine(ref, time(23, 55))
    day0 = operating_day(now, BASE["weekend_days"], BASE["holidays"])
    days = [DaySolar.from_totals(day0 + timedelta(days=k), p10, p50, p50 + 4) for k in range(4)]
    return DecisionInput(forecast_day1=days[0].totals(), forecast_day2=days[1].totals(),
                         soc_actual_pct=soc, now=now, solar_days=days, **{**BASE, **kw})


def _linea(msg, nivel="INFO", logger="app.main"):
    """Formato del handler del notifier: fecha LEVEL logger — mensaje."""
    return f"2026-08-21 23:55:01,123 {nivel:<8} {logger} — {msg}"


def log_de_ciclo(soc=40.0, p10=6.0, p50=10.0, ref=date(2026, 8, 20),
                 dinamicos=True, dry_run=False, antes=("DESACTIVADA", "LIBRE")):
    """Reproduce el log de un ciclo real usando los generadores de verdad."""
    inp = _inp(soc, p10, p50, ref)
    carga, descarga = decide(inp)

    lineas = [_linea(f"SOC actual: {soc}% ({soc / 100 * 22.55:.2f} kWh)",
                     logger="app.inverter")]
    if dinamicos:
        lineas += [
            _linea("Consumo nocturno dinámico: 4.81 kWh (media 30d · fallback config: 3.5 kWh)"),
            _linea("Risk factor dinámico: 0.62 (media 30d · fallback config: 0.7)"),
            _linea("Factor de calibración solar dinámico: 0.81 (media 30d · fallback config: 1.0)"),
        ]
    else:
        lineas += [
            _linea("Consumo nocturno: 3.5 kWh (config — menos de 14 días en InfluxDB)"),
            _linea("Risk factor: 0.7 (config — menos de 14 días en InfluxDB)"),
            _linea("Factor de calibración solar: 1.0 (config — menos de 14 días en InfluxDB)"),
        ]
    # Mismo formato que solcast.get_solar_days: el día 1 es el del tramo.
    for k, ds in enumerate(inp.solar_days[:2], start=1):
        t = ds.totals()
        lineas.append(_linea(f"Previsión Solcast día {k} ({ds.day}): "
                             f"p10={t.p10} p50={t.p50} p90={t.p90} kWh ({len(ds.slots)} intervalos)",
                             logger="app.solcast"))
    lineas += [
        _linea(f"[ANTES] Carga (6.3.1): {antes[0]} | Descarga (6.3.2): {antes[1]}"),
        _linea(charge_oneliner(inp, carga)),
        _linea(discharge_oneliner(inp, descarga)),
    ]
    despues_carga = (f"ACTIVA (SOC {int(carga.target_soc_pct)}%)"
                     if carga.charge_needed else "DESACTIVADA")
    despues_desc = "BLOQUEADA" if descarga.discharge_blocked else "LIBRE"
    prefijo = "[DRY RUN] " if dry_run else ""
    lineas.append(_linea(f"[DESPUÉS] {prefijo}Carga (6.3.1): {despues_carga} | "
                         f"Descarga (6.3.2): {despues_desc}"))
    return "\n".join(lineas), carga, descarga


# ── Tests ──────────────────────────────────────────────────────────────────
def test_parse_decision():
    print("=== _parse_decision sobre un log generado por decision.py ===")
    # SOC bajo y forecast pobre → el algoritmo decide cargar.
    log, carga, _ = log_de_ciclo(soc=30.0, p10=2.0, p50=4.0)
    (soc, forecast, charge, night, night_din,
     rf, rf_din, bias, bias_din, dawn) = _parse_decision(log)

    check("lee el SOC del log", soc == 30.0, soc)
    check("la decisión coincide con decide()",
          charge is carga.charge_needed and charge is True, (charge, carga.charge_needed))
    check("lee la solar efectiva del one-liner",
          forecast == carga.solar_effective_kwh, (forecast, carga.solar_effective_kwh))
    check("consumo nocturno dinámico", night == 4.81 and night_din is True, (night, night_din))
    check("risk factor dinámico", rf == 0.62 and rf_din is True, (rf, rf_din))
    check("sesgo solar dinámico", bias == 0.81 and bias_din is True, (bias, bias_din))
    alba = round(carga.energy_at_dawn_kwh / 22.55 * 100)
    check("SOC esperado al alba del one-liner [CARGA]", dawn == alba, (dawn, alba))

    # Con sol de sobra el algoritmo decide NO cargar; el parseo debe seguirlo.
    log, carga, _ = log_de_ciclo(soc=90.0, p10=18.0, p50=25.0)
    _, _, charge, *_, dawn = _parse_decision(log)
    check("NO cargar se parsea como False",
          charge is False and carga.charge_needed is False, (charge, carga.charge_needed))
    alba = round(carga.energy_at_dawn_kwh / 22.55 * 100)
    check("SOC al alba también cuando no se carga", dawn == alba, (dawn, alba))

    # Mañana día valle (sábado 22/08): el one-liner no trae el alba → sin fila.
    log, carga, _ = log_de_ciclo(ref=date(2026, 8, 21))
    *_, dawn = _parse_decision(log)
    check("día valle → sin SOC al alba", carga.valley_day_skip and dawn is None, dawn)

    # Sin días suficientes en InfluxDB, los badges van a "config".
    log, _, _ = log_de_ciclo(dinamicos=False)
    _, _, _, night, night_din, rf, rf_din, bias, bias_din, _ = _parse_decision(log)
    check("valores de config sin badge dinámico",
          (night, night_din, rf, rf_din, bias, bias_din) == (3.5, False, 0.7, False, 1.0, False),
          (night, night_din, rf, rf_din, bias, bias_din))

    # Un log vacío no debe reventar el email: todo None y el HTML se genera igual.
    vacio = _parse_decision("")
    check("log vacío → todo None sin excepción",
          vacio == (None, None, None, None, False, None, False, None, False, None), vacio)


def test_tarjetas_decision():
    print("\n=== _extract_decision_lines: una tarjeta por decisión ===")
    # Día laborable con déficit: carga sí, descarga libre.
    log, carga, descarga = log_de_ciclo(soc=30.0, p10=2.0, p50=4.0, ref=date(2026, 8, 20))
    filas = _extract_decision_lines(log)
    tags = [f[0] for f in filas]
    check("dos tarjetas (carga + descarga)", len(filas) == 2, filas)
    check("carga → tarjeta 'charge'", tags[0] == "charge", tags)
    check("descarga libre → tarjeta 'free'", tags[1] == "free", tags)
    check("el badge se corresponde", filas[0][3] == "CARGA", filas[0][3])
    check("el prefijo [CARGA] SÍ se retira del cuerpo",
          "[CARGA]" not in filas[0][4], filas[0][4])
    check("el cuerpo conserva el motivo",
          "déficit" in filas[0][4] or "SOC" in filas[0][4], filas[0][4])

    # Viernes con domingo valle por delante y batería justa → descarga bloqueada.
    log, _, descarga = log_de_ciclo(soc=45.0, p10=1.0, p50=2.0, ref=date(2026, 8, 22))
    filas = _extract_decision_lines(log)
    tags = [f[0] for f in filas]
    check("sábado → no cargar (día valle)", "no-charge" in tags, tags)
    if descarga.discharge_blocked:
        check("descarga bloqueada → tarjeta 'blocked'", "blocked" in tags, tags)
    else:
        check("descarga libre → tarjeta 'free'", "free" in tags, tags)

    check("una línea que no es decisión se ignora",
          _extract_decision_lines(_linea("Backfill completado")) == [])

    print("\n=== _render_decision_cards: datos como «Etiqueta: valor» ===")
    escenarios = {
        "carga":         dict(soc=30.0, p10=2.0, p50=4.0, ref=date(2026, 8, 20)),
        "sin carga":     dict(soc=90.0, p10=18.0, p50=25.0, ref=date(2026, 8, 20)),
        "día valle":     dict(soc=90.0, p10=4.0, p50=6.0, ref=date(2026, 8, 21)),
        "valle + bajo":  dict(soc=45.0, p10=1.0, p50=2.0, ref=date(2026, 8, 21)),
    }
    for nombre, kw in escenarios.items():
        html = _render_decision_cards(log_de_ciclo(**kw)[0], True)
        check(f"{nombre}: «SOC: »", "SOC: " in html, html)
        check(f"{nombre}: «Solar Efectiva (día …): »",
              re.search(r"Solar Efectiva \(día \S+ \d{2}/\d{2}\): ", html), html)
        check(f"{nombre}: no queda ninguna etiqueta sin «: »",
              not re.search(r"▸</span>(SOC|solar efectiva|déficit|energía fin) ", html.replace("&#9656;", "▸")),
              html)
    check("alba", _label_detail("SOC 88% (19.2 kWh) → alba 75% (16.35 kWh)")
          == "SOC: 88% (19.2 kWh) → Alba: 75% (16.35 kWh)")
    check("objetivo de carga", _label_detail("→ SOC 85%") == "→ SOC: 85%")
    check("déficit", _label_detail("déficit 0% (0 kWh)") == "Déficit: 0% (0 kWh)")
    check("déficit día2", _label_detail("déficit día2 1.2 kWh") == "Déficit Día2: 1.2 kWh")
    check("energía fin día1", _label_detail("energía fin día1 15.73 kWh") == "Energía Fin Día1: 15.73 kWh")
    check("lo que no es etiqueta conocida no se toca",
          _label_detail("+3.1 kWh desde red") == "+3.1 kWh desde red")


def test_tabla_configuracion():
    print("\n=== _extract_config_change: tabla ANTES/DESPUÉS ===")
    log, carga, descarga = log_de_ciclo(soc=30.0, p10=2.0, p50=4.0,
                                        antes=("DESACTIVADA", "LIBRE"))
    cambio = _extract_config_change(log)
    check("se encuentra el par ANTES/DESPUÉS", cambio is not None, cambio)
    ac, ad, dc, dd = cambio
    check("antes carga", ac == "DESACTIVADA", ac)
    check("antes descarga", ad == "LIBRE", ad)
    check("después carga refleja el SOC objetivo",
          dc.startswith("ACTIVA (SOC ") and str(int(carga.target_soc_pct)) in dc, dc)
    check("después descarga", dd == ("BLOQUEADA" if descarga.discharge_blocked else "LIBRE"), dd)

    # El prefijo [DRY RUN] va entre "[DESPUÉS]" y "Carga": la regex debe saltarlo.
    log, _, _ = log_de_ciclo(soc=30.0, p10=2.0, p50=4.0, dry_run=True)
    cambio = _extract_config_change(log)
    check("con [DRY RUN] sigue parseando", cambio is not None, cambio)
    check("no se cuela el prefijo en el valor",
          cambio and "DRY RUN" not in cambio[2], cambio[2] if cambio else None)

    # Cuando no se pudo leer el inversor, main emite un WARNING sin el formato:
    # debe salir "No disponible" en el ANTES, no perderse la tabla entera.
    log, _, _ = log_de_ciclo()
    log = "\n".join(l for l in log.splitlines() if "[ANTES]" not in l)
    cambio = _extract_config_change(log)
    check("sin línea [ANTES] → 'No disponible' pero tabla presente",
          cambio is not None and cambio[0] == "No disponible", cambio)

    # Sin [DESPUÉS] no hay nada que enseñar.
    log, _, _ = log_de_ciclo()
    log = "\n".join(l for l in log.splitlines() if "[DESPUÉS]" not in l)
    check("sin línea [DESPUÉS] → None", _extract_config_change(log) is None)

    # v2.08: la línea [SOC MÍN] de main añade una fila a la tabla.
    log, _, _ = log_de_ciclo()
    html = _render_config_change(log)
    check("sin [SOC MÍN] no hay fila de SOC mínimo", "SOC mínimo" not in html)
    for linea, antes, despues in (
        ("[SOC MÍN] 30% → 45% · día nublado (claridad 0.28 < 0.5) · SOC Recovery 33% → 48% (verificado por MODBUS)", "30%", "45%"),
        ("[SOC MÍN] 45% → 45% (sin cambios) · día nublado (claridad 0.14 < 0.5)", "45%", "45%"),
        ("[SOC MÍN] [DRY RUN] 30% → 45% · día nublado (claridad 0.28) (no escrito)", "30%", "45%"),
    ):
        html = _render_config_change(log + "\n2026-11-14 23:55:01,000 INFO app.main — " + linea)
        check(f"fila SOC mínimo {antes} → {despues}",
              "SOC mínimo (6.3)" in html and f">{antes}</td>" in html and f">{despues}</td>" in html, linea)


def test_html_completo():
    print("\n=== _build_html: el email que se envía ===")
    log, carga, descarga = log_de_ciclo(soc=30.0, p10=2.0, p50=4.0)
    html = _build_html(True, log, 42, datetime(2026, 8, 21, 23, 55), False, "n40")

    check("es HTML", html.lstrip().startswith("<!DOCTYPE") or "<html" in html)
    check("incluye el hostname en la cabecera", "n40" in html)
    check("pie con versión y host", f"solar-manager v{VERSION} @ n40" in html)
    check("incluye la tarjeta de carga", "CARGA" in html)
    check("incluye la tabla de configuración", "6.3.1" in html or "ACTIVA" in html)
    check("incluye el badge dinámico", "dinámico" in html.lower())
    # El SOC del log llega al indicador del email.
    check("muestra el SOC", "30" in html)
    check("etiqueta y % de la barra separados por «: »", "Estado batería:&nbsp;</span>" in html)
    alba = round(carga.energy_at_dawn_kwh / 22.55 * 100)
    check("fila SOC esperado al alba con su valor",
          "SOC esperado al alba" in html and f"{alba}%<span" in html, alba)
    check("la fila del alba va justo tras el consumo nocturno",
          html.index("Consumo nocturno") < html.index("SOC esperado al alba") < html.index("Risk factor"))
    # La solar efectiva es la del día del tramo (v2.00), no necesariamente «mañana».
    check("fila de solar efectiva con el día del tramo", "Solar efectiva (día vie 21/08)" in html)
    check("la solar efectiva no dice «noche»", "Solar efectiva (noche" not in html)
    check("ya no dice «mañana» en la solar efectiva", "Solar efectiva mañana" not in html)
    check("fila con la previsión del día siguiente al tramo",
          "Previsión Solcast sáb 22/08 (p50)" in html)

    # Sábado 23:55 → el tramo es el domingo entero (día valle) y el día
    # siguiente, el lunes.
    log_dom, _, _ = log_de_ciclo(ref=date(2026, 8, 22))
    tramo, sig, p50 = _parse_forecast_context(log_dom)
    check("día valle: tramo = el domingo", tramo == "valle dom 23/08", tramo)
    check("día valle: día siguiente = lunes", (sig, p50) == ("lun 24/08", 10.0), (sig, p50))
    check("log vacío → contexto vacío", _parse_forecast_context("") == (None, None, None))

    # El HTML es un RESUMEN por diseño: el log íntegro solo viaja en la parte de
    # texto plano del multipart, no en el cuerpo HTML.
    check("el HTML no arrastra el log crudo", "23:55:01,123" not in html)

    # Un ciclo fallido cambia la cabecera pero sigue enviando el log.
    html_err = _build_html(False, log, 42, datetime(2026, 8, 21, 23, 55), False, "n40")
    check("ciclo con error → cabecera de error",
          "Error" in html_err or "error" in html_err)
    check("dry run → cabecera de simulación",
          "imulaci" in _build_html(True, log, 42, datetime(2026, 8, 21, 23, 55), True, "n40"))

    # Robustez: sin nada que parsear no debe lanzar.
    try:
        vacio = _build_html(True, "", 0, datetime(2026, 8, 21, 23, 55), False, "")
        check("log vacío no rompe la construcción del HTML", len(vacio) > 100)
    except Exception as e:
        check("log vacío no rompe la construcción del HTML", False, str(e))

    plano = _build_plain(True, log, 42, datetime(2026, 8, 21, 23, 55), "n40")
    check("versión en texto plano no vacía", len(plano) > 50)
    check("el texto plano no lleva etiquetas HTML", "<td" not in plano)
    check("el texto plano SÍ lleva el log completo", "[DESPUÉS]" in plano)
    check("el texto plano incluye el hostname", "n40" in plano)

    # Ciclo fallido sin ninguna decisión (p. ej. Solcast caído antes de decidir):
    # el HTML cae a mostrar las últimas líneas del log en rojo, que es lo único
    # que le queda al lector para saber qué pasó.
    log_roto = "\n".join([
        _linea("Iniciando ciclo"),
        _linea("Error al obtener forecast de Solcast: timeout", nivel="ERROR"),
    ])
    html_roto = _build_html(False, log_roto, 5, datetime(2026, 8, 21, 23, 55), False, "n40")
    check("error sin decisiones → vuelca las últimas líneas",
          "timeout" in html_roto, html_roto[-400:])
    check("sin decisiones y con éxito → aviso explícito",
          "Sin decisiones" in _build_html(True, log_roto, 5,
                                          datetime(2026, 8, 21, 23, 55), False, "n40"))


def test_render_no_pierde_decisiones():
    print("\n=== El render no descarta tarjetas ===")
    for soc, p10, p50, ref in [(30.0, 2.0, 4.0, date(2026, 8, 20)),
                               (90.0, 18.0, 25.0, date(2026, 8, 20)),
                               (45.0, 1.0, 2.0, date(2026, 8, 22)),
                               (60.0, 8.0, 12.0, date(2026, 8, 21))]:
        log, _, _ = log_de_ciclo(soc=soc, p10=p10, p50=p50, ref=ref)
        filas = _extract_decision_lines(log)
        cards = _render_decision_cards(log, True)
        check(f"SOC {soc} ref {ref}: {len(filas)} tarjetas y todas renderizadas",
              len(filas) == 2 and all(f[3] in cards for f in filas),
              [f[3] for f in filas])
        check(f"SOC {soc} ref {ref}: un dato por línea (sin « · » en el HTML)",
              " · " not in cards and all(
                  _label_detail(seg.strip()).replace("&", "&amp;").replace("<", "&lt;") in cards
                  for f in filas for seg in f[4].split(" · ")),
              cards[:200])
        tabla = _render_config_change(log)
        check(f"SOC {soc} ref {ref}: tabla de configuración renderizada",
              "6.3.1" in tabla or "ACTIVA" in tabla or "DESACTIVADA" in tabla, tabla[:80])


def test_deteccion_de_cambio_de_formato():
    """Si decision.py cambia el prefijo, el notifier se queda sin tarjeta.

    Este es el fallo silencioso que justifica el fichero: se simula el cambio
    sobre el log y se comprueba que efectivamente la tarjeta desaparece. Sirve
    de recordatorio ejecutable del acoplamiento.
    """
    print("\n=== El acoplamiento es real (demostración) ===")
    log, _, _ = log_de_ciclo(soc=30.0, p10=2.0, p50=4.0)
    check("con el formato actual hay 2 tarjetas", len(_extract_decision_lines(log)) == 2)
    mutado = log.replace("[CARGA]", "[CHARGE]").replace("[DESCARGA]", "[DISCHARGE]")
    check("renombrar los prefijos deja el email sin tarjetas",
          _extract_decision_lines(mutado) == [], _extract_decision_lines(mutado))
    mutado = log.replace("Carga (6.3.1):", "Carga 6.3.1:")
    check("cambiar el separador rompe la tabla ANTES/DESPUÉS",
          _extract_config_change(mutado) is None)


def main():
    test_parse_decision()
    test_tarjetas_decision()
    test_tabla_configuracion()
    test_html_completo()
    test_render_no_pierde_decisiones()
    test_deteccion_de_cambio_de_formato()

    print()
    if failed:
        print(f"✗ {failed} test(s) fallaron, {passed} OK")
        return 1
    print(f"✓ Todos los tests de notifier.py pasaron ({passed})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
