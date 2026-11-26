"""
test_inverter_writes.py — escrituras en el inversor (v2.12): qué se cambia en la web
y qué se comprueba por MODBUS en cada sección, y el mecanismo de verificación.

Ejecutar con:
  docker compose run --rm solar-manager python -m app.test_inverter_writes
  o con toda la batería:  make test

Determinista: ni Playwright ni MODBUS. `write_verified` recibe una web y un inversor
simulados.

Por qué existe: el 2026-11-16 una escritura de 6.3.1 dejó SOC Grid 1 en 71 % y la web
contestó «success». Cada escritura se describe ahora como datos (`SectionWrite`) y cada
campo lleva el registro donde el inversor lo guarda. Aquí se fija, sección a sección,
ese mapa campo → registro, y se contrasta con los lectores MODBUS que ya usa la app
(`decode_schedule`, `read_soc_min_levels`, `read_inverter_state`): si uno de los dos
lados cambia, falla.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from app.automation import (
    AutomationError, SectionWrite, WebField, Reg, DEFAULT_PROFILE,
    LABEL_SOC_1, LABEL_SOC_2, LABEL_SOC_MIN, LABEL_SOC_RECOVERY, LABEL_CHARGE_CURRENT_MAX,
    charge_schedule_write, discharge_schedule_write, charge_current_write, min_soc_write,
    write_verified,
)
from app.inverter import decode_schedule

passed = failed = 0
P = DEFAULT_PROFILE


def check(desc, got, expected):
    global passed, failed
    if got == expected:
        passed += 1
        print(f"  ✓  {desc}")
    else:
        failed += 1
        print(f"  ✗  {desc}\n       esperado: {expected!r}\n       obtenido: {got!r}")


def table(w: SectionWrite) -> list[tuple]:
    """(etiqueta, índice, valor, registro, bit inicial, nº de bits) de cada campo."""
    return [(f.label, f.index, f.value, f.reg.addr, f.reg.start, f.reg.length) for f in w.fields]


# Registros del bloque 40059–40134 con valores ajenos a la app en los bits que no son
# suyos: 40101 lleva también tipo de red, potencia contratada y 6.3.3 (bits 0, 9, 14, 15).
OTHER_BITS_40101 = 0b1100_0010_0000_0001


def encode(w: SectionWrite, regs: dict[int, int]) -> dict[int, int]:
    """Lo que quedaría en el inversor si la escritura se aplica entera."""
    regs = dict(regs)
    for f in w.fields:
        mask = ((1 << f.reg.length) - 1) << f.reg.start
        regs[f.reg.addr] = (regs.get(f.reg.addr, 0) & ~mask) | (f.value << f.reg.start)
    return regs


def schedule_block(over: dict[int, int] | None = None) -> dict[int, int]:
    regs = {a: 0 for a in range(40059, 40135)}
    regs[40101] = OTHER_BITS_40101
    regs.update(over or {})
    return regs


def as_base0(regs: dict[int, int]) -> dict[int, int]:
    """decode_schedule trabaja con direcciones base 0 (40101 → 100)."""
    return {a - 40001: v for a, v in regs.items()}


def hhmm(h, m):
    return h * 256 + m


# ── 6.3.1 Carga desde red ───────────────────────────────────────────────────
def test_charge_schedule():
    print("=== 6.3.1 Carga de batería desde red ===")
    w = charge_schedule_write(True, 80, P)
    check("6.3.1 cargar: campos de la web y registro de cada uno", table(w), [
        (P.charge_prog_1, 0, 2, 40101, 5, 2),
        ("Hora On",    0, 0,  40118, 8, 8),
        ("Minuto On",  0, 1,  40118, 0, 8),
        ("Hora Off",   0, 7,  40119, 8, 8),
        ("Minuto Off", 0, 59, 40119, 0, 8),
        (LABEL_SOC_1,  0, 80, 40120, 0, 16),
        (P.charge_prog_2, 0, 3, 40134, 1, 2),
        ("Hora On",    1, 0,  40062, 8, 8),
        ("Minuto On",  1, 1,  40062, 0, 8),
        ("Hora Off",   1, 7,  40063, 8, 8),
        ("Minuto Off", 1, 59, 40063, 0, 8),
        (LABEL_SOC_2,  0, 80, 40064, 0, 16),
    ])
    regs = encode(w, schedule_block())
    check("6.3.1 cargar: registros de las horas (00:01 / 07:59)",
          [regs[a] for a in (40118, 40119, 40062, 40063)],
          [hhmm(0, 1), hhmm(7, 59), hhmm(0, 1), hhmm(7, 59)])
    s = decode_schedule(as_base0(regs))
    check("6.3.1 cargar: el lector MODBUS lo entiende como ACTIVA 80 % en ambas",
          (s.charge_active, s.charge_soc_pct, s.charge_soc_2_pct, s.charge_all_day),
          (True, 80, 80, False))
    check("6.3.1 cargar: no toca los bits ajenos de 40101",
          regs[40101] & OTHER_BITS_40101, OTHER_BITS_40101)

    w = charge_schedule_write(True, 45, P, weekend_all_day=True)
    regs = encode(w, schedule_block())
    check("6.3.1 reserva de día valle: Prog 2 hasta 23:59",
          regs[40063], hhmm(23, 59))
    check("6.3.1 reserva de día valle: Prog 1 sigue hasta 07:59",
          regs[40119], hhmm(7, 59))
    check("6.3.1 reserva de día valle: el lector la reconoce",
          decode_schedule(as_base0(regs)).charge_all_day, True)

    active = encode(charge_schedule_write(True, 80, P), schedule_block())
    w = charge_schedule_write(False, 0, P)
    check("6.3.1 desactivar: solo los dos modos", table(w), [
        (P.charge_prog_1, 0, 0, 40101, 5, 2),
        (P.charge_prog_2, 0, 0, 40134, 1, 2),
    ])
    check("6.3.1 desactivar: el lector la ve DESACTIVADA",
          decode_schedule(as_base0(encode(w, active))).charge_active, False)


# ── 6.3.2 Descarga ──────────────────────────────────────────────────────────
def test_discharge_schedule():
    print("\n=== 6.3.2 Descarga de batería ===")
    w = discharge_schedule_write(True, P)
    check("6.3.2 bloquear: campos de la web y registro de cada uno", table(w), [
        (P.disc_prog_1, 0, 2, 40101, 10, 2),
        ("Hora On",    0, 8,  40121, 8, 8),
        ("Minuto On",  0, 0,  40121, 0, 8),
        ("Hora Off",   0, 23, 40122, 8, 8),
        ("Minuto Off", 0, 59, 40122, 0, 8),
        (P.disc_prog_2, 0, 3, 40101, 12, 2),
        ("Hora On",    1, 0,  40065, 8, 8),
        ("Minuto On",  1, 0,  40065, 0, 8),
        ("Hora Off",   1, 0,  40066, 8, 8),
        ("Minuto Off", 1, 1,  40066, 0, 8),
    ])
    regs = encode(w, schedule_block())
    s = decode_schedule(as_base0(regs))
    check("6.3.2 bloquear: el lector la ve BLOQUEADA y canónica",
          (s.discharge_blocked, s.discharge_recognized), (True, True))
    check("6.3.2 bloquear: no toca los bits ajenos de 40101",
          regs[40101] & OTHER_BITS_40101, OTHER_BITS_40101)

    w = discharge_schedule_write(False, P)
    check("6.3.2 liberar: solo los dos modos", table(w), [
        (P.disc_prog_1, 0, 0, 40101, 10, 2),
        (P.disc_prog_2, 0, 0, 40101, 12, 2),
    ])
    s = decode_schedule(as_base0(encode(w, regs)))
    check("6.3.2 liberar: el lector la ve LIBRE",
          (s.discharge_blocked, s.discharge_recognized), (False, True))


# ── 6.3 SOC Min / SOC Recovery y 1.2 corriente de carga ─────────────────────
def test_other_sections():
    print("\n=== 6.3 SOC Min / SOC Recovery · 1.2 corriente de carga ===")
    w = min_soc_write(45, 48)
    check("6.3 SOC Min: campos de la web y registro de cada uno", table(w), [
        (LABEL_SOC_MIN, 0, 45, 40126, 0, 16),
        (LABEL_SOC_RECOVERY, 0, 48, 40131, 0, 16),
    ])
    # read_soc_min_levels lee address 125 (40126) con count 6 y toma [0] y [5].
    check("6.3 SOC Min: mismos registros que read_soc_min_levels",
          [f.reg.addr for f in w.fields], [40001 + 125, 40001 + 125 + 5])
    check("6.3 SOC Min: sección de la web", w.section, "6.3- Parámetros Autoconsumo")

    w = charge_current_write(24)
    check("1.2 corriente de carga: campo y registro", table(w), [
        (LABEL_CHARGE_CURRENT_MAX, 0, 24, 40087, 0, 16),
    ])
    # read_inverter_state lee la corriente máxima en address 86 → 40087.
    check("1.2 corriente de carga: mismo registro que read_inverter_state",
          w.fields[0].reg.addr, 40001 + 86)
    check("1.2 corriente de carga: sección de la web", w.section, "Parámetros Batería con BMS")


def test_every_field_is_checked():
    print("\n=== Ninguna escritura sin verificar ===")
    writes = [charge_schedule_write(True, 80, P), charge_schedule_write(True, 45, P, True),
              charge_schedule_write(False, 0, P), discharge_schedule_write(True, P),
              discharge_schedule_write(False, P), min_soc_write(30, 33), charge_current_write(66)]
    for w in writes:
        regs_ok = all(isinstance(f.reg, Reg) and 40001 <= f.reg.addr <= 49999 for f in w.fields)
        check(f"{w.what}: todos los campos llevan registro 4xxxx", regs_ok, True)
        # Dos campos no pueden pisar los mismos bits (p. ej. un copia-pega de registro).
        bits = [(f.reg.addr, b) for f in w.fields for b in range(f.reg.start, f.reg.start + f.reg.length)]
        check(f"{w.what}: ningún campo pisa los bits de otro", len(bits), len(set(bits)))


# ── write_verified: escribir, comprobar por MODBUS, reintentar ──────────────
class FakeInverter:
    """Web + MODBUS simulados. `lose` = campos que el inversor NO guarda en cada
    intento (lista por intento), como SOC Grid 1 el 2026-11-16."""

    def __init__(self, regs, lose=(), web_errors=0, applied_despite_error=False):
        self.regs, self.lose, self.web_calls, self.reads = dict(regs), list(lose), [], 0
        self.web_errors, self.applied_despite_error = web_errors, applied_despite_error

    def web_write(self, cfg, w, dry_run):
        self.web_calls.append(dry_run)
        if dry_run:
            return []
        if self.web_errors:
            self.web_errors -= 1
            if self.applied_despite_error:
                self.regs = encode(w, self.regs)
            raise AutomationError("Timeout en la interfaz web: waiting for event \"response\"")
        lost = self.lose.pop(0) if self.lose else set()
        kept = SectionWrite(w.what, w.section, tuple(f for f in w.fields if f.label not in lost))
        self.regs = encode(kept, self.regs)
        return [f"HTTP 200 {[f.label[:12] for f in kept.fields]} → success"]

    def read_regs(self, cfg, addrs):
        self.reads += 1
        return {a: self.regs[a] for a in addrs}


def test_write_verified():
    print("\n=== write_verified ===")
    before = encode(charge_schedule_write(True, 71, P), schedule_block())
    w = charge_schedule_write(True, 80, P)

    inv = FakeInverter(before)
    write_verified(None, w, web_write=inv.web_write, read_regs=inv.read_regs)
    check("escritura correcta: una sesión web y una lectura MODBUS",
          (len(inv.web_calls), inv.reads), (1, 1))

    # El caso del 2026-11-16: SOC Grid 1 no se guarda la primera vez.
    inv = FakeInverter(before, lose=[{LABEL_SOC_1}])
    write_verified(None, w, web_write=inv.web_write, read_regs=inv.read_regs)
    check("SOC Grid 1 perdido la 1.ª vez: se detecta y se reintenta",
          (len(inv.web_calls), inv.reads), (2, 2))
    check("SOC Grid 1 perdido la 1.ª vez: queda en 80 tras el reintento",
          inv.regs[40120], 80)

    inv = FakeInverter(before, lose=[{LABEL_SOC_1}, {LABEL_SOC_1}])
    try:
        write_verified(None, w, web_write=inv.web_write, read_regs=inv.read_regs)
        check("SOC Grid 1 perdido dos veces → AutomationError", "sin error", "AutomationError")
    except AutomationError as e:
        msg = str(e)
        check("SOC Grid 1 perdido dos veces → AutomationError", True, True)
        check("el error dice qué campo, qué valor y qué registro",
              all(t in msg for t in ("SOC Grid 1", "80≠71", "40120")), True)
        check("el error incluye lo que se envió al inversor", "HTTP 200" in msg, True)
    check("no reintenta más de una vez", len(inv.web_calls), 2)

    inv = FakeInverter(before)
    write_verified(None, w, dry_run=True, web_write=inv.web_write, read_regs=inv.read_regs)
    check("dry_run: rellena la web y no lee MODBUS", (inv.web_calls, inv.reads), ([True], 0))

    def broken_read(cfg, addrs):
        raise OSError("MODBUS caído")
    inv = FakeInverter(before)
    try:
        write_verified(None, w, web_write=inv.web_write, read_regs=broken_read)
        check("MODBUS caído al verificar → AutomationError", "sin error", "AutomationError")
    except AutomationError as e:
        check("MODBUS caído al verificar → AutomationError", "no se pudo verificar" in str(e), True)

    # El caso del 2026-11-19: la web da timeout y no escribe nada la 1.ª vez.
    inv = FakeInverter(before, web_errors=1)
    write_verified(None, w, web_write=inv.web_write, read_regs=inv.read_regs)
    check("error de la web la 1.ª vez: se comprueba por MODBUS y se reintenta",
          (len(inv.web_calls), inv.reads), (2, 2))
    check("error de la web la 1.ª vez: queda en 80 tras el reintento", inv.regs[40120], 80)

    inv = FakeInverter(before, web_errors=1, applied_despite_error=True)
    write_verified(None, w, web_write=inv.web_write, read_regs=inv.read_regs)
    check("error de la web pero la escritura llegó: no reintenta",
          (len(inv.web_calls), inv.reads), (1, 1))

    inv = FakeInverter(before, web_errors=2)
    try:
        write_verified(None, w, web_write=inv.web_write, read_regs=inv.read_regs)
        check("error de la web dos veces → AutomationError", "sin error", "AutomationError")
    except AutomationError as e:
        check("error de la web dos veces → AutomationError", "Timeout" in str(e), True)
    check("error de la web dos veces: solo dos sesiones", len(inv.web_calls), 2)

    inv = FakeInverter(before, web_errors=1)
    try:
        write_verified(None, w, dry_run=True, web_write=lambda c, x, d: (_ for _ in ()).throw(
            AutomationError("fallo")), read_regs=inv.read_regs)
        check("dry_run con error de la web → AutomationError sin reintento", "sin error", "error")
    except AutomationError:
        check("dry_run con error de la web → AutomationError sin reintento", inv.reads, 0)

    # Otros bits de 40101 cambian por su cuenta (tipo de red, 6.3.3…): no son error.
    inv = FakeInverter(before)
    inv.regs[40101] ^= 0b1
    write_verified(None, discharge_schedule_write(False, P),
                   web_write=inv.web_write, read_regs=inv.read_regs)
    check("bits ajenos de 40101 distintos: no se toman por fallo", inv.reads, 1)

    for name, wr, lost in [("6.3.2", discharge_schedule_write(True, P), P.disc_prog_2),
                           ("SOC Min", min_soc_write(45, 48), LABEL_SOC_RECOVERY),
                           ("corriente", charge_current_write(30), LABEL_CHARGE_CURRENT_MAX)]:
        inv = FakeInverter(schedule_block({40087: 66, 40126: 30, 40131: 33}), lose=[{lost}])
        write_verified(None, wr, web_write=inv.web_write, read_regs=inv.read_regs)
        check(f"{name}: un campo perdido se detecta y se reintenta", len(inv.web_calls), 2)


def test_needs_update_reads_both_socs():
    print("\n=== El ciclo detecta SOC Grid 1 y SOC Grid 2 distintos ===")
    from app.decision import ChargeDecision, DischargeDecision
    from app.main import _needs_update
    charge = ChargeDecision(True, 80.0, 0, 0, 0, 0, 0, 0, False)
    discharge = DischargeDecision(False)
    # Lo que quedó el 2026-11-16 tras la primera escritura, y su caso simétrico.
    for soc1, soc2 in ((71, 80), (80, 71)):
        regs = encode(charge_schedule_write(True, 80, P), schedule_block())
        regs[40120], regs[40064] = soc1, soc2
        before = decode_schedule(as_base0(regs))
        check(f"SOC Grid 1 = {soc1}, SOC Grid 2 = {soc2}: hay que reescribir 6.3.1",
              _needs_update(before, charge, discharge)[0], True)
        check(f"SOC Grid 1 = {soc1}, SOC Grid 2 = {soc2}: el log [ANTES] lo muestra",
              before.charge_str(), f"ACTIVA (SOC {soc1}% · S-D {soc2}%)")
    before = decode_schedule(as_base0(encode(charge_schedule_write(True, 80, P), schedule_block())))
    check("ambos en 80: 6.3.1 no se reescribe", _needs_update(before, charge, discharge)[0], False)
    check("ambos en 80: el log [ANTES] no cambia de formato", before.charge_str(), "ACTIVA (SOC 80%)")


if __name__ == "__main__":
    test_charge_schedule()
    test_discharge_schedule()
    test_other_sections()
    test_every_field_is_checked()
    test_write_verified()
    test_needs_update_reads_both_socs()
    print(f"\n{'✓' if not failed else '✗'} {passed} correctos, {failed} fallidos")
    sys.exit(1 if failed else 0)
