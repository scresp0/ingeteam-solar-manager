"""
scheduler.py — cron interno con APScheduler.

Ejecuta el ciclo completo cada noche a tariff.schedule_at (por defecto 23:55)
y, opcionalmente, una re-evaluación por cada hora de tariff.schedule_recheck_at
(p.ej. "19:00, 03:00") que recalcula la decisión y reconfigura el inversor si difiere.

También ejecuta un ciclo inmediatamente al arrancar si RUN_ON_START=true,
útil para pruebas sin esperar a la hora programada.
"""

import logging
import os
import signal
import sys

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import AppConfig

logger = logging.getLogger(__name__)


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    """Parsea 'HH:MM' → (hour, minute). None si el formato es inválido."""
    try:
        h_str, m_str = value.split(":")
        h, m = int(h_str), int(m_str)
    except (ValueError, AttributeError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def _notify_config_error(cfg: AppConfig, message: str) -> None:
    """
    Loguea un error de configuración y avisa por email — mismo mecanismo y
    destinatario que el email del ciclo nocturno (`CycleEmailNotifier`). Un
    horario mal formado en config.yaml no debe pasar desapercibido en un
    contenedor que sigue "up" pero con ese job sin programar.
    """
    from app.notifier import CycleEmailNotifier
    notifier = CycleEmailNotifier(cfg.system.email)
    notifier.attach()
    logger.error(message)
    notifier.send(success=False)


# Scheduler vivo y zona horaria con la que se construyó. Los guarda `start_scheduler`
# para que `reschedule` pueda volver a programar los jobs cuando la configuración se
# recarga en caliente (POST /api/config) sin reiniciar el contenedor.
_SCHEDULER: BlockingScheduler | None = None
_TIMEZONE: str | None = None


def _register_jobs(scheduler: BlockingScheduler, cfg: AppConfig, timezone: str) -> None:
    """Registra todos los jobs a partir de `cfg`.

    Se llama al arrancar y de nuevo en cada recarga en caliente, así que no debe
    tener efectos secundarios más allá de programar (nada de RUN_ON_START ni de
    señales, que son cosa del arranque).
    """
    # Ciclo nocturno. Un schedule_at inválido no aborta el arranque (a
    # diferencia de schedule_recheck_at, que ya lo valida Pydantic al cargar
    # la config): se avisa por log+email y se sigue sin programar este job,
    # dejando el resto (recheck/backfill/corriente/backup) operativo.
    schedule_at = cfg.tariff.schedule_at   # "HH:MM"
    parsed_schedule_at = _parse_hhmm(schedule_at)
    if parsed_schedule_at is None:
        _notify_config_error(
            cfg,
            f"tariff.schedule_at={schedule_at!r} no es un horario HH:MM válido — "
            "el ciclo nocturno de carga NO se ha programado. Corrígelo desde la "
            "pestaña Configuración (se reprograma solo) o en config.yaml + make restart."
        )
    else:
        hour, minute = parsed_schedule_at
        scheduler.add_job(
            func=_run_job,
            trigger=CronTrigger(hour=hour, minute=minute, timezone=timezone),
            args=[cfg],
            id="charge_schedule",
            name=f"Programación de carga nocturna ({schedule_at})",
            misfire_grace_time=300,   # tolera hasta 5 min de retraso
            replace_existing=True,
        )
        logger.info(
            f"Scheduler iniciado — próxima ejecución programada a las {schedule_at} "
            f"({timezone})"
        )

    # Re-evaluaciones: una por cada hora de tariff.schedule_recheck_at. El formato
    # ya lo validó TariffConfig al cargar la config, así que aquí no puede fallar.
    for i, recheck_at in enumerate(cfg.tariff.schedule_recheck_at, start=1):
        rh, rm = recheck_at.split(":")
        scheduler.add_job(
            func=_run_recheck_job,
            trigger=CronTrigger(hour=int(rh), minute=int(rm), timezone=timezone),
            args=[cfg],
            id=f"charge_recheck_{i}",
            name=f"Re-evaluación de la decisión ({recheck_at})",
            misfire_grace_time=300,
            replace_existing=True,
        )
    if cfg.tariff.schedule_recheck_at:
        logger.info(
            f"Re-evaluación de la decisión programada a las "
            f"{', '.join(cfg.tariff.schedule_recheck_at)} ({timezone}) — "
            f"reconfigura el inversor solo si la decisión cambia"
        )

    # Re-evaluaciones solo en días valle (v2.0): el job corre todos los días y
    # sale sin hacer nada si hoy no es valle — así un festivo añadido en
    # caliente cuenta sin reprogramar nada.
    for i, recheck_at in enumerate(cfg.tariff.schedule_recheck_valley_at, start=1):
        rh, rm = recheck_at.split(":")
        scheduler.add_job(
            func=_run_recheck_valley_job,
            trigger=CronTrigger(hour=int(rh), minute=int(rm), timezone=timezone),
            args=[cfg],
            id=f"charge_recheck_valley_{i}",
            name=f"Re-evaluación de la decisión en días valle ({recheck_at})",
            misfire_grace_time=300,
            replace_existing=True,
        )
    if cfg.tariff.schedule_recheck_valley_at:
        logger.info(
            f"Re-evaluación en días valle programada a las "
            f"{', '.join(cfg.tariff.schedule_recheck_valley_at)} ({timezone})"
        )

    # Backfill diario de producción histórica: a las 00:30 rellena el día que
    # acaba de terminar, de modo que "ayer" esté disponible en el gráfico durante
    # todo el día sin esperar al ciclo de las 23:45.
    scheduler.add_job(
        func=_run_backfill_job,
        trigger=CronTrigger(hour=0, minute=30, timezone=timezone),
        args=[cfg],
        id="solar_backfill",
        name="Backfill de producción histórica (00:30)",
        misfire_grace_time=3600,
        replace_existing=True,
    )
    logger.info(f"Backfill de producción histórica programado a las 00:30 ({timezone})")

    # Vigilancia del backup a la NAS (servicio `backup` del compose, otro
    # contenedor): registra en el log cada resultado y avisa por email si falla o
    # si deja de hacerse. Primera comprobación ~30 s tras el arranque, para que el
    # log diga enseguida cómo está el backup.
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from apscheduler.triggers.interval import IntervalTrigger
    from app.backup_watch import CHECK_INTERVAL_MIN
    scheduler.add_job(
        func=_run_backup_watch_job,
        trigger=IntervalTrigger(minutes=CHECK_INTERVAL_MIN, timezone=timezone),
        args=[cfg],
        id="backup_watch",
        name=f"Vigilancia del backup a la NAS (cada {CHECK_INTERVAL_MIN} min)",
        misfire_grace_time=120,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
        next_run_time=datetime.now(ZoneInfo(timezone)) + timedelta(seconds=30),
    )

    # v2.09 — Liberación de la carga de reserva de día valle: cada 5 min lee por
    # MODBUS si 6.3.1 tiene la carga de reserva activa y la desactiva al llegar al
    # objetivo. Sin carga de reserva activa no hace nada más que esa lectura.
    scheduler.add_job(
        func=_run_reserve_release_job,
        trigger=IntervalTrigger(minutes=RESERVE_RELEASE_INTERVAL_MIN, timezone=timezone),
        args=[cfg],
        id="reserve_release",
        name=f"Liberación de la carga de reserva (cada {RESERVE_RELEASE_INTERVAL_MIN} min)",
        misfire_grace_time=120,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )

    # Control de corriente máxima de carga: ajusta los amperios al mínimo necesario
    # (menos calor) garantizando llegar al tope a tiempo (valle de red / ventana solar).
    if cfg.charge_current.enabled:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from apscheduler.triggers.interval import IntervalTrigger
        interval = cfg.charge_current.interval_min
        # IntervalTrigger no dispara al arrancar (la 1ª ejecución es un intervalo
        # después del start). Forzamos un primer tick ~20s tras el arranque para
        # que un restart no deje el inversor con el tope anterior hasta ≤interval min.
        first_run = datetime.now(ZoneInfo(timezone)) + timedelta(seconds=20)
        scheduler.add_job(
            func=_run_charge_current_job,
            trigger=IntervalTrigger(minutes=interval, timezone=timezone),
            args=[cfg],
            id="charge_current",
            name=f"Control corriente de carga (cada {interval} min)",
            misfire_grace_time=120,
            max_instances=1,
            coalesce=True,
            replace_existing=True,
            next_run_time=first_run,
        )
        logger.info(
            f"Control de corriente de carga programado cada {interval} min "
            f"({timezone}); primer tick a las {first_run:%H:%M:%S}"
        )

    # Copia de seguridad externa por SCP: empaqueta DB + logs + config y la sube
    # a un servidor remoto, rotando los backups antiguos.
    if cfg.backup.enabled:
        parsed_backup_at = _parse_hhmm(cfg.backup.schedule_at)
        if parsed_backup_at is None:
            _notify_config_error(
                cfg,
                f"backup.schedule_at={cfg.backup.schedule_at!r} no es un horario "
                "HH:MM válido — el backup externo NO se ha programado."
            )
        else:
            bh, bm = parsed_backup_at
            scheduler.add_job(
                func=_run_backup_job,
                trigger=CronTrigger(hour=bh, minute=bm, timezone=timezone),
                args=[cfg],
                id="external_backup",
                name=f"Backup externo por SCP ({cfg.backup.schedule_at})",
                misfire_grace_time=3600,
                replace_existing=True,
            )
            logger.info(
                f"Backup externo programado a las {cfg.backup.schedule_at} ({timezone}) "
                f"→ {cfg.backup.user}@{cfg.backup.host}:{cfg.backup.remote_dir}"
            )


def start_scheduler(cfg: AppConfig) -> None:
    """
    Arranca el scheduler bloqueante.
    El proceso vive indefinidamente hasta recibir SIGTERM o SIGINT.
    """
    global _SCHEDULER, _TIMEZONE
    timezone = cfg.system.timezone
    scheduler = BlockingScheduler(timezone=timezone)
    _SCHEDULER, _TIMEZONE = scheduler, timezone

    _register_jobs(scheduler, cfg, timezone)

    # Ejecutar inmediatamente si se pide (útil para pruebas)
    if os.environ.get("RUN_ON_START", "").lower() in ("true", "1", "yes"):
        logger.info("RUN_ON_START activo — ejecutando ciclo ahora")
        _run_job(cfg)

    # Manejar señales de parada limpia
    def _shutdown(signum, frame):
        logger.info("Señal de parada recibida, cerrando scheduler...")
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler detenido")


def reschedule(cfg: AppConfig) -> bool:
    """Vuelve a programar todos los jobs con la configuración ya recargada.

    Borra los jobs existentes y los registra de nuevo: así desaparecen los que
    dejan de aplicar (una hora de recheck que se quita, el backup que se
    deshabilita) además de actualizarse los horarios de los que siguen.

    Devuelve False si no hay scheduler vivo en este proceso (uvicorn arrancado
    suelto en desarrollo, tests): no es un error, solo significa que no hay nada
    que reprogramar.
    """
    if _SCHEDULER is None:
        return False
    _SCHEDULER.remove_all_jobs()
    _register_jobs(_SCHEDULER, cfg, _TIMEZONE or cfg.system.timezone)
    logger.info("Jobs reprogramados tras recargar la configuración")
    return True


def _run_job(cfg: AppConfig) -> None:
    """Ejecuta un ciclo completo — llamado por el scheduler."""
    from app.main import run
    logger.info("Scheduler: iniciando ciclo programado")
    try:
        success = run(cfg)
        if not success:
            logger.error("Scheduler: el ciclo terminó con errores")
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado en el ciclo: {e}")


def _run_recheck_job(cfg: AppConfig) -> None:
    """Re-evaluación de la decisión — llamado por el scheduler a cada schedule_recheck_at."""
    from app.main import run_recheck
    logger.info("Scheduler: iniciando re-evaluación de la decisión")
    try:
        success = run_recheck(cfg)
        if not success:
            logger.error("Scheduler: la re-evaluación terminó con errores")
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado en la re-evaluación: {e}")


def _run_recheck_valley_job(cfg: AppConfig) -> None:
    """Re-evaluación de schedule_recheck_valley_at: solo si hoy es día valle."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(cfg.system.timezone)).date()
    if not cfg.tariff.is_valley_day(today):
        logger.info("Scheduler: hoy no es día valle — se omite la re-evaluación de días valle")
        return
    _run_recheck_job(cfg)


def _run_backfill_job(cfg: AppConfig) -> None:
    """Backfill de huecos de producción histórica — llamado por el scheduler a las 00:30."""
    from app.main import backfill_solar_history
    logger.info("Scheduler: iniciando backfill de producción histórica")
    try:
        backfill_solar_history(cfg)
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado en el backfill: {e}")


def _run_charge_current_job(cfg: AppConfig) -> None:
    """Control de corriente máxima de carga — llamado periódicamente por el scheduler."""
    from app.main import run_charge_current_controller
    try:
        run_charge_current_controller(cfg)
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado en el control de corriente de carga: {e}")


RESERVE_RELEASE_INTERVAL_MIN = 5


def _run_reserve_release_job(cfg: AppConfig) -> None:
    """Liberación de la carga de reserva (v2.09) — llamado cada pocos minutos."""
    from app.main import run_reserve_release
    try:
        run_reserve_release(cfg)
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado liberando la carga de reserva: {e}")


def _run_backup_watch_job(cfg: AppConfig) -> None:
    """Vigilancia del backup a la NAS — llamado por el scheduler cada pocos minutos."""
    from app.backup_watch import check_backup
    try:
        check_backup(cfg)
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado vigilando el backup: {e}")


def _run_backup_job(cfg: AppConfig) -> None:
    """Copia de seguridad externa por SCP — llamado por el scheduler a backup.schedule_at."""
    from app.backup import run_backup
    logger.info("Scheduler: iniciando copia de seguridad externa")
    try:
        run_backup(cfg)
    except Exception as e:
        logger.exception(f"Scheduler: error inesperado en la copia de seguridad externa: {e}")
