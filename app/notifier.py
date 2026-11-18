"""
notifier.py — envío de email con el resumen de cada ciclo de ejecución.

Implementado como un handler de logging en memoria que acumula todos los
mensajes del ciclo y los envía en un único email al finalizar.

El email incluye cuerpo HTML enriquecido (con fallback en texto plano):
  - Cabecera con color semántico según resultado (OK / carga activada / error)
  - Barra de SOC con color por nivel
  - Tabla de datos clave extraídos del log (SOC, forecast, modo inversor…)
  - Bloque de log completo con coloreado por nivel

Configuración en config.yaml bajo system.email:
  enabled:       true/false
  smtp_host:     smtp.gmail.com
  smtp_port:     587
  smtp_user:     tu@email.com
  smtp_password: tu-contraseña
  mail_from:     solar-manager@tudominio.com
  mail_to:       destinatario@email.com
  use_tls:       true   (STARTTLS, puerto 587)
  use_ssl:       false  (SSL directo, puerto 465)
"""

import logging
import logging.handlers
import re
import smtplib
import ssl
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import StringIO

from app.version import VERSION
from app.config import EmailConfig, get_host_hostname

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Paleta de colores (compatible con la mayoría de clientes de email)
# ─────────────────────────────────────────────────────────────────────────────
_C = {
    "ok":      "#27ae60",
    "warn":    "#e67e22",
    "err":     "#c0392b",
    "bg":      "#f0f4f8",
    "card":    "#ffffff",
    "text":    "#1a2332",
    "muted":   "#6b7a8d",
    "border":  "#dce4ed",
    "mono_bg": "#1e2a3a",
}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers HTML (inline styles — sin CSS externo para compatibilidad email)
# ─────────────────────────────────────────────────────────────────────────────


def _parse_decision(log: str) -> tuple:
    """
    Extrae del log: soc, forecast, charge, night_kwh, night_dynamic, rf_value, rf_dynamic,
    bias_value, bias_dynamic, dawn_soc (SOC esperado al alba del one-liner [CARGA]; None en
    días valle, cuyo one-liner no lo trae). Compatible con el formato one-liner [CARGA]/[DESCARGA].
    """
    soc = charge = forecast = night_kwh = rf_value = bias_value = dawn_soc = None
    night_dynamic = rf_dynamic = bias_dynamic = False
    for line in log.splitlines():
        # SOC desde la línea del inversor (primer match)
        if soc is None:
            m = re.search(r'SOC[^\d]*([\d.]+)\s*%', line, re.I)
            if m:
                soc = float(m.group(1))
        # Solar efectiva (valor ponderado p10/p50 que usa el algoritmo)
        m = re.search(r'solar efectiva (?:día \S+ \d{2}/\d{2} )?[\d.]+% \(([\d.]+) kWh\)', line)
        if m:
            forecast = float(m.group(1))
        # Fallback: p50 de Solcast (días valle, donde el one-liner no incluye solar efectiva)
        if forecast is None:
            m = re.search(r'Previsión Solcast día 1.*p50=([\d.]+)', line)
            if m:
                forecast = float(m.group(1))
        # Consumo nocturno dinámico o de config
        m = re.search(r'Consumo nocturno(?:\s+dinámico)?: ([\d.]+) kWh', line)
        if m:
            night_kwh = float(m.group(1))
            night_dynamic = 'dinámico' in line
        # Risk factor dinámico o de config
        m = re.search(r'Risk factor(?:\s+dinámico)?: ([\d.]+)', line)
        if m:
            rf_value = float(m.group(1))
            rf_dynamic = 'dinámico' in line
        # Factor de calibración solar dinámico o de config
        m = re.search(r'Factor de calibración solar(?:\s+dinámico)?: ([\d.]+)', line)
        if m:
            bias_value = float(m.group(1))
            bias_dynamic = 'dinámico' in line
        # Decisión de carga — formato one-liner [CARGA]
        body_m = re.search(r' — (.+)$', line)
        body = body_m.group(1).strip() if body_m else line.strip()
        if body.startswith('[CARGA] SÍ'):
            charge = True
        elif body.startswith('[CARGA] NO'):
            charge = False
        if body.startswith('[CARGA]'):
            m = re.search(r'→ alba (\d+)%', body)
            if m:
                dawn_soc = int(m.group(1))
        # Compatibilidad con formato anterior
        if charge is None:
            if re.search(r'charge_needed\s*=\s*True', line):
                charge = True
            elif re.search(r'charge_needed\s*=\s*False', line):
                charge = False
    return (soc, forecast, charge, night_kwh, night_dynamic,
            rf_value, rf_dynamic, bias_value, bias_dynamic, dawn_soc)


_DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def _parse_forecast_context(log: str) -> tuple:
    """
    Extrae del log (tramo, día_siguiente, p50_día_siguiente) para el resumen del email.

    - tramo: «valle dom 08/11» / «noche lun 09/11» del one-liner [CARGA]. Es el día al que
      se refiere la «solar efectiva» (v2.0): no siempre es mañana — en un día valle es el
      resto de hoy, y de noche vale 0.
    - día siguiente: «Previsión Solcast día 2 (YYYY-MM-DD)» de `solcast.get_solar_days`,
      que arranca en el día del tramo, así que el día 2 es siempre el siguiente al tramo.
      Se devuelve como «lun 09/11» junto con su p50 crudo de Solcast.
    Cualquier dato ausente → None.
    """
    tramo = next_label = next_p50 = None
    for line in log.splitlines():
        if '[CARGA]' in line:
            m = re.search(r'· ((?:valle|noche) \S+ \d{2}/\d{2}) ·', line)
            if m:
                tramo = m.group(1)
        m = re.search(r'Previsión Solcast día 2 \((\d{4}-\d{2}-\d{2})\):.*p50=([\d.]+)', line)
        if m:
            d = datetime.strptime(m.group(1), "%Y-%m-%d")
            next_label = f"{_DIAS[d.weekday()]} {d.strftime('%d/%m')}"
            next_p50 = float(m.group(2))
    return tramo, next_label, next_p50


_DECISION_STYLES = {
    'charge':    ('#2980b9', '#ebf5fb', 'CARGA'),
    'no-charge': ('#27ae60', '#f0fff4', 'NO CARGA'),
    'blocked':   ('#e67e22', '#fef9f0', 'DESCARGA: BLOQUEADA'),
    'free':      ('#27ae60', '#f0fff4', 'DESCARGA: PERMITIDA'),
}


def _extract_decision_lines(log: str) -> list[tuple]:
    """
    Busca las líneas [CARGA]/[DESCARGA] del log y devuelve
    lista de (tag, color, bg, badge_text, body).
    """
    rows = []
    for raw in log.splitlines():
        m = re.search(r' — (.+)$', raw)
        body = m.group(1).strip() if m else raw.strip()

        if body.startswith('[CARGA] SÍ'):
            tag, color, bg, badge = 'charge', *_DECISION_STYLES['charge']
            text = re.sub(r'^\[CARGA\] SÍ ?·? ?', '', body).strip()
        elif body.startswith('[CARGA] NO'):
            tag, color, bg, badge = 'no-charge', *_DECISION_STYLES['no-charge']
            text = re.sub(r'^\[CARGA\] NO ?·? ?', '', body).strip()
        elif body.startswith('[DESCARGA] BLOQUEADA'):
            tag, color, bg, badge = 'blocked', *_DECISION_STYLES['blocked']
            text = re.sub(r'^\[DESCARGA\] BLOQUEADA ?·? ?', '', body).strip()
        elif body.startswith('[DESCARGA] LIBRE'):
            tag, color, bg, badge = 'free', *_DECISION_STYLES['free']
            text = re.sub(r'^\[DESCARGA\] LIBRE ?·? ?', '', body).strip()
        else:
            continue
        rows.append((tag, color, bg, badge, text))
    return rows


def _extract_config_change(log: str) -> tuple[str, str, str, str] | None:
    """
    Extrae del log las líneas [ANTES] y [DESPUÉS] de configuración.
    Devuelve (charge_before, discharge_before, charge_after, discharge_after) o None.
    """
    antes_charge = antes_discharge = despues_charge = despues_discharge = None
    for line in log.splitlines():
        m = re.search(
            r'\[ANTES\] Carga \(6\.3\.1\): ([^|]+?) \| Descarga \(6\.3\.2\): (.+)', line
        )
        if m:
            antes_charge = m.group(1).strip()
            antes_discharge = m.group(2).strip()
        m = re.search(
            r'\[DESPUÉS\].*?Carga \(6\.3\.1\): ([^|]+?) \| Descarga \(6\.3\.2\): (.+)', line
        )
        if m:
            despues_charge = m.group(1).strip()
            despues_discharge = m.group(2).strip()
    if despues_charge is not None:
        return (
            antes_charge or "No disponible",
            antes_discharge or "No disponible",
            despues_charge,
            despues_discharge or "?",
        )
    return None


def _extract_soc_min_change(log: str) -> tuple[str, str] | None:
    """(antes, después) de la línea `[SOC MÍN] 30% → 45% · …` de main.py (v2.08)."""
    found = None
    for line in log.splitlines():
        m = re.search(r'\[SOC MÍN\] (?:\[DRY RUN\] )?(\d+)% → (\d+)%', line)
        if m:
            found = (f"{m.group(1)}%", f"{m.group(2)}%")
    return found


def _config_val_color(val: str) -> str:
    v = val.upper()
    if "ACTIVA" in v or "BLOQUEADA" in v:
        return "#e67e22"
    if "DESACTIVADA" in v or "LIBRE" in v:
        return "#27ae60"
    return "#6b7a8d"


def _render_config_change(log: str) -> str:
    """Renderiza la tabla ANTES/DESPUÉS de configuración del inversor."""
    result = _extract_config_change(log)
    if result is None:
        return ""
    antes_charge, antes_discharge, despues_charge, despues_discharge = result
    soc_min = _extract_soc_min_change(log)

    def val_cell(v: str, border: bool = True) -> str:
        color = _config_val_color(v)
        border_style = f"border-bottom:1px solid {_C['border']};" if border else ""
        return (
            f'<td style="padding:8px 14px;font-size:12px;font-weight:700;'
            f'color:{color};text-align:center;{border_style}">{v}</td>'
        )

    def arrow_cell(border: bool = True) -> str:
        border_style = f"border-bottom:1px solid {_C['border']};" if border else ""
        return (
            f'<td style="padding:8px 0;font-size:12px;font-weight:700;'
            f'font-family:monospace;color:{_C["muted"]};text-align:center;'
            f'white-space:nowrap;{border_style}">--&gt;</td>'
        )

    label_style = (
        f"padding:8px 14px;font-size:12.5px;color:{_C['text']};"
        f"border-bottom:1px solid {_C['border']};"
    )
    th_style = (
        f"padding:7px 14px;font-size:10.5px;font-weight:700;color:{_C['muted']};"
        f"text-transform:uppercase;letter-spacing:.4px;text-align:center;"
        f"background:#f6f8fa;border-bottom:1px solid {_C['border']};"
    )
    th_label_style = th_style + "text-align:left;"

    return (
        f'<div style="font-size:11px;font-weight:700;color:{_C["muted"]};'
        f'letter-spacing:1.5px;text-transform:uppercase;margin-bottom:10px;">'
        f'Configuración aplicada</div>'
        f'<table width="100%" style="border-collapse:collapse;'
        f'border:1px solid {_C["border"]};border-radius:6px;overflow:hidden;">'
        f'<tr>'
        f'<th style="{th_label_style}">Parámetro</th>'
        f'<th style="{th_style}">Antes</th>'
        f'<th style="{th_style}"></th>'
        f'<th style="{th_style}">Después</th>'
        f'</tr>'
        f'<tr>'
        f'<td style="{label_style}">Carga (6.3.1)</td>'
        f'{val_cell(antes_charge)}{arrow_cell()}{val_cell(despues_charge)}'
        f'</tr>'
        f'<tr>'
        f'<td style="padding:8px 14px;font-size:12.5px;color:{_C["text"]};'
        f'{"border-bottom:1px solid " + _C["border"] + ";" if soc_min else ""}">'
        f'Descarga (6.3.2)</td>'
        f'{val_cell(antes_discharge, border=bool(soc_min))}{arrow_cell(border=bool(soc_min))}'
        f'{val_cell(despues_discharge, border=bool(soc_min))}'
        f'</tr>'
        + (
            f'<tr>'
            f'<td style="padding:8px 14px;font-size:12.5px;color:{_C["text"]};">'
            f'SOC mínimo (6.3)</td>'
            f'{val_cell(soc_min[0], border=False)}{arrow_cell(border=False)}'
            f'{val_cell(soc_min[1], border=False)}'
            f'</tr>'
            if soc_min else ''
        )
        + '</table>'
    )


# Etiquetas de los datos de cada tarjeta, como se muestran en el email: «Etiqueta: valor».
# El one-liner del log conserva su formato («SOC 88%», «solar efectiva 78%»…) porque lo
# parsean _parse_decision y la web; aquí solo se cambia lo que se pinta.
_DETAIL_LABELS = [
    (re.compile(r'^(→ )?SOC (?=[\d.])'),         r'\1SOC: '),
    (re.compile(r'→ alba (?=[\d.])'),            '→ Alba: '),
    (re.compile(r'→ fin valle (?=[\d.])'),       '→ Fin Valle: '),
    (re.compile(r'^solar efectiva día (\S+ \d{2}/\d{2}) '), r'Solar Efectiva (día \1): '),
    (re.compile(r'^solar efectiva (?=[\d.])'),   'Solar Efectiva: '),
    (re.compile(r'^déficit día2 (?=[-\d.])'),    'Déficit Día2: '),
    (re.compile(r'^déficit (?=[-\d.])'),         'Déficit: '),
    (re.compile(r'^energía fin día1 (?=[-\d.])'), 'Energía Fin Día1: '),
]


def _label_detail(detail: str) -> str:
    for pattern, label in _DETAIL_LABELS:
        detail = pattern.sub(label, detail, count=1)
    return detail


def _render_decision_cards(log: str, success: bool) -> str:
    """
    Renderiza las líneas de decisión como tarjetas HTML con badge de color.
    Si el ciclo falló y no hay decisiones, muestra las últimas líneas del log.
    """
    rows = _extract_decision_lines(log)

    if not rows:
        if not success:
            # Mostrar las últimas líneas en caso de error sin decisiones
            last = log.strip().splitlines()[-8:]
            lines_html = ''.join(
                f'<div style="font-size:11.5px;color:#ff6b6b;padding:1px 0;white-space:pre-wrap;">'
                f'{l.replace("&","&amp;").replace("<","&lt;")}</div>'
                for l in last
            )
            return (
                f'<div style="background:#2a1a1a;border-radius:6px;padding:12px 16px;">'
                f'{lines_html}</div>'
            )
        return '<p style="color:#6b7a8d;font-size:13px;">Sin decisiones en el log.</p>'

    def esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;")

    html = ''
    for _, color, bg, badge, text in rows:
        # El one-liner separa sus datos con « · »: el primero es el motivo y va
        # junto al badge; el resto, uno por línea debajo para leer el porqué.
        head, *details = [p.strip() for p in text.split(' · ') if p.strip()] or ['']
        details_html = ''.join(
            f'<div style="font-size:12.5px;color:#4a5a6d;padding:2px 0 2px 2px;">'
            f'<span style="color:{color};margin-right:6px;">&#9656;</span>{esc(_label_detail(d))}</div>'
            for d in details
        )
        html += (
            f'<div style="border-left:3px solid {color};background:{bg};'
            f'border-radius:0 6px 6px 0;padding:10px 14px;margin:5px 0;">'
            f'<div style="margin-bottom:{6 if details else 0}px;">'
            f'<span style="background:{color};color:#fff;font-size:10px;font-weight:700;'
            f'padding:2px 8px;border-radius:3px;letter-spacing:.5px;text-transform:uppercase;'
            f'margin-right:10px;font-family:monospace;">{badge}</span>'
            f'<span style="font-size:13px;font-weight:600;color:#2c3e50;">{esc(_label_detail(head))}</span>'
            f'</div>'
            f'{details_html}'
            f'</div>\n'
        )
    return html


def _soc_bar(soc: float | None) -> str:
    if soc is None:
        return ""
    pct   = int(max(0, min(100, soc)))
    color = _C["ok"] if pct >= 60 else (_C["warn"] if pct >= 35 else _C["err"])
    return f"""
      <div style="margin:0 0 20px;">
        <div style="display:flex;justify-content:space-between;margin-bottom:5px;">
          <span style="font-size:12px;color:{_C['muted']};font-weight:600;
                       text-transform:uppercase;letter-spacing:.5px;">Estado batería:&nbsp;</span>
          <span style="font-size:12px;font-weight:700;color:{color};">{pct}%</span>
        </div>
        <div style="background:{_C['border']};border-radius:99px;height:10px;overflow:hidden;">
          <div style="width:{pct}%;background:{color};height:10px;border-radius:99px;"></div>
        </div>
      </div>"""


def _kv_row(label: str, value: str, value_color: str | None = None) -> str:
    vc = value_color or _C["text"]
    return f"""
      <tr>
        <td style="padding:9px 0;border-bottom:1px solid {_C['border']};
                   font-size:13px;color:{_C['muted']};">{label}</td>
        <td style="padding:9px 0;border-bottom:1px solid {_C['border']};
                   font-size:13px;font-weight:600;color:{vc};
                   text-align:right;">{value}</td>
      </tr>"""


def _build_html(
    success: bool,
    log_content: str,
    duration_s: int,
    start_time: datetime,
    dry_run: bool,
    hostname: str = "",
) -> str:
    (soc, forecast, charge, night_kwh, night_dynamic,
     rf_value, rf_dynamic, bias_value, bias_dynamic, dawn_soc) = _parse_decision(log_content)

    # Cabecera semántica
    if not success:
        accent = _C["err"];  badge = "✗ Error";          title = "Ciclo finalizado con errores"
    elif dry_run:
        accent = _C["warn"]; badge = "Dry run";           title = "Ciclo completado (simulación)"
    elif charge is True:
        accent = _C["warn"]; badge = "🔌 Carga activada"; title = "Carga desde la red programada"
    elif charge is False:
        accent = _C["ok"];   badge = "☀️ Sin carga";      title = "No se requiere carga desde la red"
    else:
        accent = _C["ok"];   badge = "✓ Completado";      title = "Ciclo completado correctamente"

    date_str = start_time.strftime("%d/%m/%Y")
    time_str = start_time.strftime("%H:%M")

    # Filas tabla de resumen
    rows = ""
    if soc is not None:
        bar_color = _C["ok"] if soc >= 60 else (_C["warn"] if soc >= 35 else _C["err"])
        rows += _kv_row("SOC batería", f"{soc:.0f}%", bar_color)
    tramo, next_label, next_p50 = _parse_forecast_context(log_content)
    if forecast is not None:
        # Sol del DÍA del tramo, no de la noche: «noche mar 17/11» → «día mar 17/11».
        label = f"Solar efectiva (día {tramo.split(' ', 1)[1]})" if tramo else "Solar efectiva"
        rows += _kv_row(label, f"{forecast:.1f} kWh")
    if next_p50 is not None:
        rows += _kv_row(f"Previsión Solcast {next_label} (p50)", f"{next_p50:.1f} kWh")
    if night_kwh is not None:
        source_badge = (
            f'<span style="background:#e8f4fd;color:#2980b9;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">dinámico</span>'
            if night_dynamic else
            f'<span style="background:#f5f5f5;color:#888;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">config</span>'
        )
        rows += _kv_row("Consumo nocturno", f"{night_kwh:.2f} kWh{source_badge}")
    if dawn_soc is not None:
        calc_badge = (
            f'<span style="background:#f5f5f5;color:#888;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">calculado</span>'
        )
        rows += _kv_row("SOC esperado al alba", f"{dawn_soc}%{calc_badge}")
    if rf_value is not None:
        rf_badge = (
            f'<span style="background:#e8f4fd;color:#2980b9;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">dinámico</span>'
            if rf_dynamic else
            f'<span style="background:#f5f5f5;color:#888;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">config</span>'
        )
        rows += _kv_row("Risk factor", f"{rf_value:.3f}{rf_badge}")
    if bias_value is not None:
        bias_badge = (
            f'<span style="background:#e8f4fd;color:#2980b9;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">dinámico</span>'
            if bias_dynamic else
            f'<span style="background:#f5f5f5;color:#888;font-size:10px;'
            f'font-weight:700;padding:1px 6px;border-radius:3px;'
            f'letter-spacing:.3px;margin-left:6px;">config</span>'
        )
        pct = (bias_value - 1.0) * 100
        sign = "+" if pct >= 0 else ""
        rows += _kv_row("Calib. forecast", f"{bias_value:.3f} ({sign}{pct:.1f}%){bias_badge}")
    rows += _kv_row("Duración del ciclo", f"{duration_s}s")
    rows += _kv_row("Timestamp", f"{date_str} {time_str}")

    decision_cards_html = _render_decision_cards(log_content, success)
    config_change_html  = _render_config_change(log_content)

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Solar Manager — {date_str}</title>
</head>
<body style="margin:0;padding:0;background:{_C['bg']};
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">

<table width="100%" cellpadding="0" cellspacing="0"
       style="background:{_C['bg']};padding:40px 16px;">
<tr><td align="center">
<table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;">

  <!-- CABECERA -->
  <tr>
    <td style="background:{accent};border-radius:14px 14px 0 0;
               padding:30px 36px 26px;text-align:left;">
      <div style="font-size:11px;font-weight:700;color:rgba(255,255,255,.6);
                  letter-spacing:2px;text-transform:uppercase;margin-bottom:10px;">
        ⚡ Solar Manager
      </div>
      <div style="display:inline-block;background:rgba(0,0,0,.18);border-radius:99px;
                  padding:4px 14px;font-size:12px;font-weight:700;color:#fff;
                  margin-bottom:14px;">
        {badge}
      </div>
      <h1 style="margin:0;font-size:21px;font-weight:700;color:#fff;line-height:1.3;">
        {title}
      </h1>
      <p style="margin:8px 0 0;font-size:13px;color:rgba(255,255,255,.7);">
        {date_str} · {time_str}{f" · {hostname}" if hostname else ""}
      </p>
    </td>
  </tr>

  <!-- CUERPO — resumen -->
  <tr>
    <td style="background:{_C['card']};border-radius:0 0 14px 14px;
               padding:28px 36px 32px;
               border:1px solid {_C['border']};border-top:none;">

      {_soc_bar(soc)}

      <table width="100%" cellpadding="0" cellspacing="0">
        {rows}
      </table>

    </td>
  </tr>

  <!-- DECISIONES DEL CICLO -->
  <tr>
    <td style="padding:20px 0 0;">
      <div style="font-size:11px;font-weight:700;color:{_C['muted']};
                  letter-spacing:1.5px;text-transform:uppercase;margin-bottom:10px;">
        Decisiones del ciclo
      </div>
      {decision_cards_html}
    </td>
  </tr>

  <!-- CONFIGURACIÓN APLICADA -->
  {'<tr><td style="padding:20px 0 0;">' + config_change_html + '</td></tr>' if config_change_html else ''}

</table><!-- fin tabla 560px -->

<!-- PIE -->
<table width="100%" cellpadding="0" cellspacing="0">
  <tr>
    <td style="padding:24px 0 4px;text-align:center;">
      <p style="margin:0;font-size:11px;color:{_C['muted']};">
        Ingeteam INGECON SUN STORAGE 1PLAY TL-M &nbsp;·&nbsp; solar-manager v{VERSION}{f" @ {hostname}" if hostname else ""}
      </p>
    </td>
  </tr>
</table>

</td></tr>
</table><!-- fin wrapper exterior -->
</body>
</html>"""


def _build_plain(
    success: bool,
    log_content: str,
    duration_s: int,
    start_time: datetime,
    hostname: str = "",
) -> str:
    status = "✓ Completado correctamente" if success else "✗ Finalizado con errores"
    host_line = f"Host      : {hostname}\n" if hostname else ""
    return (
        f"solar-manager — resumen del ciclo\n"
        f"{'=' * 50}\n"
        f"Fecha     : {start_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"{host_line}"
        f"Duración  : {duration_s}s\n"
        f"Estado    : {status}\n"
        f"{'=' * 50}\n\n"
        f"LOG COMPLETO:\n\n"
        f"{log_content}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Clase pública — API idéntica a la versión anterior
# ─────────────────────────────────────────────────────────────────────────────

class CycleEmailNotifier:
    """
    Acumula los logs de un ciclo completo y los envía por email al finalizar.

    Uso:
        notifier = CycleEmailNotifier(cfg.email)
        notifier.attach()            # empieza a capturar logs
        ... ejecutar el ciclo ...
        notifier.send(success=True)  # envía el email y desconecta
    """

    def __init__(self, cfg: EmailConfig):
        self.cfg = cfg
        self._buffer = StringIO()
        self._handler: logging.Handler | None = None
        self._start_time = datetime.now()
        self._hostname = get_host_hostname()

    def attach(self) -> None:
        """Conecta el notifier al root logger para capturar todos los mensajes."""
        if not self.cfg.enabled:
            return

        self._buffer = StringIO()
        self._start_time = datetime.now()

        self._handler = logging.StreamHandler(self._buffer)
        self._handler.setLevel(logging.DEBUG)
        self._handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-8s %(name)s — %(message)s")
        )
        logging.getLogger().addHandler(self._handler)
        logger.debug("Email notifier activado")

    def discard(self) -> None:
        """Desconecta el handler sin enviar email. Útil cuando no procede notificar."""
        if self._handler:
            logging.getLogger().removeHandler(self._handler)
            self._handler = None

    def send(self, success: bool) -> None:
        """Envía el email con los logs acumulados y desconecta el handler."""
        if not self.cfg.enabled:
            return

        # Desconectar antes de enviar para no capturar el propio envío
        if self._handler:
            logging.getLogger().removeHandler(self._handler)
            self._handler = None

        if not self._validate_config():
            return

        duration    = datetime.now() - self._start_time
        log_content = self._buffer.getvalue()

        try:
            self._send_email(success, log_content, duration.seconds)
            logger.info(f"Email de notificación enviado a {self.cfg.mail_to}")
            print(f"[notifier] Email enviado correctamente a {self.cfg.mail_to}", flush=True)
        except Exception as e:
            logger.error(f"Error al enviar email de notificación: {e}")
            print(f"[notifier] ERROR al enviar email: {e}", flush=True)

    # ── privados ──────────────────────────────────────────────────────────────

    def _validate_config(self) -> bool:
        if not all([self.cfg.smtp_host, self.cfg.mail_from, self.cfg.mail_to]):
            logger.warning(
                "Email notifier activado pero faltan parámetros "
                "(smtp_host, mail_from, mail_to)"
            )
            return False
        return True

    def _send_email(self, success: bool, log_content: str, duration_s: int) -> None:
        dry_run = "[DRY RUN]" in log_content
        dry     = " [DRY RUN]" if dry_run else ""
        status  = "OK" if success else "ERROR"
        host_tag = f"@{self._hostname}" if self._hostname else ""
        subject = (
            f"[solar-manager{host_tag}] Ciclo {status}{dry} — "
            f"{self._start_time.strftime('%Y-%m-%d %H:%M')}"
        )

        html_body  = _build_html(success, log_content, duration_s, self._start_time, dry_run, self._hostname)
        plain_body = _build_plain(success, log_content, duration_s, self._start_time, self._hostname)

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = self.cfg.mail_from
        msg["To"]      = self.cfg.mail_to

        # Texto plano primero (fallback), HTML después (preferido por los clientes)
        msg.attach(MIMEText(plain_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body,  "html",  "utf-8"))

        self._smtp_send(msg)

    def _smtp_send(self, msg: MIMEMultipart) -> None:
        """Envía el mensaje vía SMTP con TLS o SSL según configuración."""
        host     = self.cfg.smtp_host
        port     = self.cfg.smtp_port
        user     = self.cfg.smtp_user
        password = self.cfg.smtp_password

        ctx = ssl.create_default_context()
        if not self.cfg.verify_ssl:
            ctx.check_hostname = False
            ctx.verify_mode    = ssl.CERT_NONE

        SMTP_TIMEOUT = 15

        if self.cfg.use_ssl:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=SMTP_TIMEOUT) as server:
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT) as server:
                if self.cfg.use_tls:
                    server.starttls(context=ctx)
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
