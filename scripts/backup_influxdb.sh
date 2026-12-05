#!/usr/bin/env bash
# ============================================================
# solar-manager - Backup diario de InfluxDB a la NAS, con rotación GFS
# Backup binario (influx backup) + export line protocol (gzip)
#
# Corre DENTRO del servicio `backup` de docker-compose.yml (imagen propia sobre
# influxdb:2.7, que trae `influx` e `influxd`, más el cliente NFS). El host no
# interviene: ni programador del sistema (launchd/systemd), ni montajes, ni sudo.
#
#   bash /scripts/backup_influxdb.sh schedule  → proceso principal del contenedor:
#                                cada minuto comprueba si toca backup (`last_slot_epoch`)
#   bash /scripts/backup_influxdb.sh run    → un backup ahora mismo (`make backup`)
#   bash /scripts/backup_influxdb.sh check  → healthcheck: falla si el último backup
#                                correcto es viejo
#
# La NAS se monta SOLO durante cada backup y se desmonta al acabar (v2.03). Hasta
# entonces era un volumen NFS de Docker montado de forma permanente con `hard`: el
# 2026-11-09 la copia se quedó bloqueada en el kernel (sin error, ~1 fichero cada
# 1 h 45 min), el bucle no recuperó el control en 36 h y desmontarla bloqueó el
# daemon de Docker. Ahora la montura es `soft`, cada operación sobre la NAS lleva
# un `timeout -k 10` y un cuelgue acaba en ERROR con su motivo. La montura vive
# en el espacio de red del contenedor: si se atasca, basta con reiniciarlo.
#
# Montajes (docker-compose.yml):
#   /var/lib/influxdb2  ← ./influxdb/data en SOLO LECTURA (para export-lp)
#   /logs               ← ./logs, compartido con la app: aquí se deja el resultado
#                         de cada backup para que la app lo vigile (app/backup_watch.py)
#   /nas                ← la NAS, montada por este script (cap SYS_ADMIN)
# ============================================================
set -euo pipefail

INFLUX_HOST="${INFLUX_HOST:-http://influxdb:8086}"
INFLUX_ORG="${INFLUX_ORG:-solar}"
INFLUX_BUCKET="${INFLUX_BUCKET:-solar-manager}"
ENGINE_PATH="/var/lib/influxdb2/engine"
BACKUP_AT="${BACKUP_AT:-23:57}"         # hora local (TZ del contenedor)

# NAS (Synology). El export solo admite la IP del host (Mac).
NAS_HOST="${NAS_HOST:-numancia.metafrase.net}"
NAS_EXPORT="${NAS_EXPORT:-/volume4/APP-BACKUPS}"
# `soft`: una operación sin respuesta devuelve error en vez de esperar para
# siempre (timeo en décimas de segundo, reintentos con espera creciente: ~1 min).
NAS_MOUNT_OPTS="${NAS_MOUNT_OPTS:-vers=4.0,soft,timeo=100,retrans=3}"
NAS_MOUNT="/nas"
NAS_BASE="${NAS_MOUNT}/solar-manager-backup"

# Plazos máximos (s). Pasado el plazo, `timeout -k 10` manda SIGTERM y, si en 10 s
# no ha muerto, SIGKILL (un proceso bloqueado en NFS solo atiende a señales
# mortales), y el backup termina en ERROR. No `-s KILL` a secas: bash anota
# «Killed» y esa línea acabaría en el motivo del email.
T_MOUNT=60        # montar la NAS
T_NAS_OP=120      # mkdir, find, mv, rm sobre la NAS
T_COPY=900        # copiar un fichero a la NAS
T_INFLUX=1800     # influx backup / export-lp (locales)

RETRY_AFTER_FAILURE_S=1800              # tras un fallo, no reintentar en 30 min
HEALTH_MAX_AGE_H=26                     # healthcheck: margen sobre las 24 h

# El share de la NAS tiene WriteOnce (Synology): cada fichero queda inmutable
# desde 2 h después de su última escritura y durante 30 días → no se puede borrar
# hasta ~30 d 2 h después de crearlo. La rotación no intenta borrar una copia más
# reciente que LOCK_S (por la fecha de su nombre): la conserva y la borra en una
# rotación posterior. Hasta v2.16 lo garantizaba solo la regla de abajo, que da por
# hecho un backup por día; el 2026-12-03 había 32 diarios en 29 noches (pruebas y
# `make backup`), la rotación tocó uno bloqueado y el backup falló cada 30 min,
# dejando en cada intento otra copia imborrable. Regla al cambiar el bloqueo en el
# DSM: actualizar LOCK_S, RETENTION_DAILY ≥ días_bloqueo + 1 y 7·RETENTION_WEEKLY >
# días_bloqueo (mensual y anual nunca chocan).
LOCK_S=$(( 30 * 86400 + 3 * 3600 ))   # 30 d de bloqueo + 2 h de margen + 1 h de holgura
RETENTION_DAILY=31    # ≥ 30 + 1
RETENTION_WEEKLY=5    # 5·7 = 35 > 30
RETENTION_MONTHLY=11
RETENTION_YEARLY=1

# Resultado para la app (app/backup_watch.py) y estado del propio programador:
# `backup_last_ok` decide si toca backup y alimenta el healthcheck, así que ni el
# bucle ni el healthcheck necesitan la NAS montada.
STATUS_DIR="/logs"
STATUS_FILE="${STATUS_DIR}/backup_status.json"   # último intento: ok | error
LAST_OK_FILE="${STATUS_DIR}/backup_last_ok"      # hora del último backup correcto
RC_BUSY=75                                       # otro backup en curso: no es un fallo

LOG_PREFIX="[solar-manager-backup]"
log() { echo "${LOG_PREFIX} $(date '+%Y-%m-%d %H:%M:%S') - $*"; }
err() { echo "${LOG_PREFIX} $(date '+%Y-%m-%d %H:%M:%S') - ERROR: $*" >&2; }

json_escape() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\t'/ }"
    s="${s//$'\n'/\\n}"
    printf '%s' "${s}"
}

# Deja el resultado para la app. Escritura atómica (tmp + mv): la app nunca lee un
# fichero a medias. Un fallo aquí se avisa pero no cambia el resultado del backup.
#   $1 = ok | error   $2 = nombre del backup   $3 = mensaje (error)
write_status() {
    [[ -d "${STATUS_DIR}" ]] || return 0
    local now
    now="$(date -Iseconds)"
    if printf '{"status": "%s", "at": "%s", "backup": "%s", "message": "%s"}\n' \
            "$1" "${now}" "$2" "$(json_escape "$3")" > "${STATUS_FILE}.tmp" \
        && mv "${STATUS_FILE}.tmp" "${STATUS_FILE}"; then
        if [[ "$1" == "ok" ]]; then
            echo "${now}" > "${LAST_OK_FILE}.tmp" && mv "${LAST_OK_FILE}.tmp" "${LAST_OK_FILE}" \
                || err "No se pudo escribir ${LAST_OK_FILE}"
        fi
    else
        err "No se pudo escribir ${STATUS_FILE}"
    fi
}

# Epoch del último backup correcto (0 si no consta ninguno).
last_ok_epoch() {
    local at
    at="$(cat "${LAST_OK_FILE}" 2>/dev/null || true)"
    if [[ -z "${at}" ]]; then
        echo 0
        return
    fi
    date -d "${at}" +%s 2>/dev/null || echo 0
}

# Epoch de la franja programada más reciente que ya ha pasado: hoy a BACKUP_AT si
# ya es esa hora, si no ayer a BACKUP_AT. Toca backup cuando el último correcto es
# anterior a esa franja. Esta única regla cubre el horario normal y la recuperación
# de una noche perdida (equipo apagado o dormido a esa hora, contenedor parado,
# NAS caída): en cuanto vuelve a ser posible, ve la franja sin backup y lo hace.
last_slot_epoch() {
    local now today_slot
    now="$(date +%s)"
    today_slot="$(date -d "today ${BACKUP_AT}" +%s)"
    if (( now >= today_slot )); then
        echo "${today_slot}"
    else
        date -d "yesterday ${BACKUP_AT}" +%s
    fi
}

# --- NAS -------------------------------------------------------------------

# Ejecuta una operación con plazo máximo: nas <segundos> <comando…>
nas() {
    local t="$1" rc
    shift
    timeout -k 10 "${t}" "$@" && return 0
    rc=$?
    if (( rc == 124 || rc == 137 )); then
        err "Sin respuesta en ${t} s: $*"
    fi
    return "${rc}"
}

# /proc/mounts y no `mountpoint`: este hace stat() sobre la montura, y una montura
# colgada lo dejaría bloqueado.
nas_mounted() { grep -qs " ${NAS_MOUNT} nfs" /proc/mounts; }

mount_nas() {
    umount_nas      # resto de un backup interrumpido (contenedor matado a mitad)
    nas "${T_MOUNT}" mount -t nfs4 -o "${NAS_MOUNT_OPTS}" \
        "${NAS_HOST}:${NAS_EXPORT}" "${NAS_MOUNT}"
}

# Nunca falla: se llama desde el trap de salida.
umount_nas() {
    nas_mounted || return 0
    timeout -k 10 60 umount "${NAS_MOUNT}" 2>/dev/null \
        || umount -f -l "${NAS_MOUNT}" 2>/dev/null \
        || err "No se pudo desmontar ${NAS_MOUNT}"
    return 0
}

# Restos de copias interrumpidas (`.tmp-*`). Mientras dura el margen de escritura
# del WriteOnce se pueden borrar; después quedan hasta que venza el bloqueo, y se
# reintenta en cada backup. No cuentan como backup ni para la rotación.
clean_partials() {
    local cat_dir="$1" p
    while read -r p; do
        [[ -n "${p}" ]] || continue
        if nas "${T_NAS_OP}" rm -rf "${p}" 2>/dev/null; then
            log "Eliminada copia incompleta ${p#"${NAS_MOUNT}/"}"
        else
            log "AVISO: no se puede eliminar aún la copia incompleta ${p#"${NAS_MOUNT}/"} (bloqueo WriteOnce)"
        fi
    done < <(nas "${T_NAS_OP}" find "${cat_dir}" -mindepth 1 -maxdepth 1 -name '.tmp-*' || true)
}

# Backups de una categoría, del más antiguo al más reciente. Conviven dos formatos:
# `AAAA-MM-DD-hhmm.tar.gz` (desde v2.03) y directorios `AAAAMMDD_hhmmss` (hasta
# v2.02). Se ordena por la fecha que codifica el nombre, no por el nombre: en orden
# alfabético `2026-…` va antes que `20261…` y la rotación borraría los nuevos.
# Cada línea: `AAAAMMDDhhmmss <ruta>`.
list_backups() {
    local p k
    nas "${T_NAS_OP}" find "$1" -mindepth 1 -maxdepth 1 \
        \( -type f -name '[0-9]*.tar.gz' -o -type d -name '[0-9]*_[0-9]*' \) \
    | while read -r p; do
        k="$(basename "${p}" | tr -cd '0-9')000000"
        echo "${k:0:14} ${p}"
    done | sort
}

# Copia como `<categoría>/.tmp-<nombre>` y renombra a `<categoría>/<nombre>` solo
# cuando ha llegado entero: un fichero con nombre de backup siempre está completo.
copy_and_rotate() {
    local archive="$1" category="$2" retention="$3"
    local cat_dir="${NAS_BASE}/${category}" name
    name="$(basename "${archive}")"
    local tmp_file="${cat_dir}/.tmp-${name}" dest_file="${cat_dir}/${name}"

    clean_partials "${cat_dir}"

    log "Copiando backup a categoría '${category}' (${dest_file#"${NAS_MOUNT}/"})"
    nas "${T_COPY}" cp "${archive}" "${tmp_file}"
    nas "${T_NAS_OP}" mv "${tmp_file}" "${dest_file}"

    # Rotación. Con la copia ya en la NAS, un fallo al borrar una antigua es un
    # AVISO y no invalida el backup: si no, se reintentaría cada 30 min y cada
    # intento dejaría otra copia que el WriteOnce no deja borrar (2026-12-03).
    local backups count key old cutoff locked=0
    backups="$(list_backups "${cat_dir}")"
    count="$(grep -c . <<<"${backups}" || true)"
    cutoff="$(date -d "@$(( $(date +%s) - LOCK_S ))" +%Y%m%d%H%M%S)"
    if (( count > retention )); then
        log "Rotando '${category}': ${count} backups presentes, reteniendo ${retention}, eliminando $((count - retention))"
        while read -r key old; do
            if (( key >= cutoff )); then
                locked=$((locked + 1))
                continue
            fi
            log "Eliminando backup antiguo: ${old#"${NAS_MOUNT}/"}"
            if ! nas "${T_NAS_OP}" rm -rf "${old}"; then
                log "AVISO: no se pudo eliminar ${old#"${NAS_MOUNT}/"}; se reintentará en la próxima rotación"
            fi
        done < <(head -n "$((count - retention))" <<<"${backups}")
        if (( locked > 0 )); then
            log "AVISO: se conservan ${locked} backups de '${category}' hasta que venza su bloqueo WriteOnce"
        fi
    fi
}

# --- Backup ----------------------------------------------------------------

# Un backup completo. Se ejecuta SIEMPRE en un subshell `( do_backup … )`: aísla
# el `set -e` y el trap de limpieza, de modo que un fallo termina este backup sin
# tumbar el bucle de `schedule`.
#
# $1 = epoch de la franja a la que corresponde: decide las categorías GFS. En una
# recuperación (p. ej. el lunes a las 08:00 por la franja del domingo perdida) las
# categorías son las del DOMINGO, no las del momento de ejecución.
do_backup() {
    local slot="$1" ts="$2"
    local work bucket_id

    exec 9>/tmp/backup.lock
    if ! flock -n 9; then
        err "Ya hay un backup en curso"
        return "${RC_BUSY}"
    fi

    work="$(mktemp -d /tmp/backup-XXXXXX)"
    trap 'rc=$?; umount_nas; rm -rf "'"${work}"'"; if (( rc != 0 )); then err "El backup terminó con errores (exit code ${rc})"; fi' EXIT

    if [[ -z "${INFLUXDB_TOKEN:-}" ]]; then
        err "Falta INFLUXDB_TOKEN en el entorno del contenedor"
        return 1
    fi

    # Todo se genera primero en local (/tmp del contenedor); la NAS solo se monta
    # al final, para copiar dos ficheros.

    # El ID del bucket (lo exige export-lp) se resuelve por nombre en cada backup.
    bucket_id="$(timeout -k 10 120 influx bucket list --host "${INFLUX_HOST}" \
                    --org "${INFLUX_ORG}" --token "${INFLUXDB_TOKEN}" \
                    --name "${INFLUX_BUCKET}" --hide-headers \
                 | awk '{print $1}')"
    if [[ -z "${bucket_id}" ]]; then
        err "No se encontró el bucket '${INFLUX_BUCKET}' en ${INFLUX_HOST}"
        return 1
    fi

    # 1. Backup binario, online por HTTP (incluye los metadatos .bolt/.sqlite)
    log "Generando backup binario (${INFLUX_BUCKET} vía ${INFLUX_HOST})"
    # Su log (una línea INFO por shard, por stderr) solo se muestra si falla.
    if ! timeout -k 10 "${T_INFLUX}" influx backup --host "${INFLUX_HOST}" \
            --org "${INFLUX_ORG}" --bucket "${INFLUX_BUCKET}" --token "${INFLUXDB_TOKEN}" \
            "${work}/binary" >"${work}/backup.log" 2>&1; then
        cat "${work}/backup.log" >&2
        return 1
    fi

    # 2. Export line protocol. `influxd inspect export-lp` es del daemon, no del CLI
    # (no sale en `influx --help`), exige --bucket-id y lee el engine directamente,
    # de ahí el montaje de ./influxdb/data en solo lectura. --compress escribe gzip
    # pero no añade `.gz`: se le da el nombre final desde el principio.
    log "Generando export line protocol (bucket ${bucket_id})"
    # Igual que arriba: su log (JSON por stderr) solo se muestra si falla.
    if ! timeout -k 10 "${T_INFLUX}" influxd inspect export-lp --bucket-id "${bucket_id}" \
            --engine-path "${ENGINE_PATH}" --output-path "${work}/export.lp.gz" \
            --compress 2>"${work}/export-lp.log"; then
        cat "${work}/export-lp.log" >&2
        return 1
    fi

    # Un solo fichero por backup (antes, un directorio con un fichero por shard):
    # a la NAS llega una copia y un renombrado, nada más.
    local archive="${work}/out/${ts}.tar.gz"
    mkdir "${work}/out"
    tar -C "${work}" -czf "${archive}" binary export.lp.gz

    # 3. Categorías GFS de la franja
    local day dow apply_weekly=0 apply_monthly=0 apply_yearly=0
    day="$(date -d "@${slot}" +%F)"
    dow="$(date -d "${day}" +%u)"   # 1=lunes … 7=domingo
    if (( dow == 7 )); then apply_weekly=1; fi
    if [[ "$(date -d "${day} + 1 day" +%d)" == "01" ]]; then
        apply_monthly=1
        if [[ "$(date -d "${day}" +%m)" == "12" ]]; then apply_yearly=1; fi
    fi
    log "Franja ${day} -> diario:1 semanal:${apply_weekly} mensual:${apply_monthly} anual:${apply_yearly}"

    # 4. Copia a la NAS y rotación (el trap desmonta pase lo que pase)
    log "Montando ${NAS_HOST}:${NAS_EXPORT}"
    mount_nas
    nas "${T_NAS_OP}" mkdir -p "${NAS_BASE}"/{daily,weekly,monthly,yearly}
    copy_and_rotate "${archive}" daily "${RETENTION_DAILY}"
    if (( apply_weekly ));  then copy_and_rotate "${archive}" weekly  "${RETENTION_WEEKLY}";  fi
    if (( apply_monthly )); then copy_and_rotate "${archive}" monthly "${RETENTION_MONTHLY}"; fi
    if (( apply_yearly ));  then copy_and_rotate "${archive}" yearly  "${RETENTION_YEARLY}";  fi

    log "Backup completado correctamente (${ts})"
}

# Ejecuta un backup y deja el resultado para la app. Su código de salida queda en
# RUN_RC y la función devuelve SIEMPRE 0: como reactiva `set -e` (que es global),
# un `return` distinto de 0 haría saltar `set -e` en el llamante y mataría el bucle.
# $1 = epoch de la franja
RUN_RC=0
run_one() {
    local slot="$1" ts errfile rc
    ts="$(date +%Y-%m-%d-%H%M)"     # nombre del fichero en la NAS: AAAA-MM-DD-hhmm.tar.gz
    errfile="$(mktemp /tmp/backup-stderr-XXXXXX)"

    # Ojo con `set -e`: ni `if ! ( do_backup … )` ni `( … ) || …` sirven, porque
    # bash lo desactiva DENTRO del subshell cuando es la condición de un `if` o un
    # operando de `||`; y el `set +e` necesario para recoger el código también lo
    # hereda el subshell. Por eso se reactiva dentro. Sin esto, un paso fallido no
    # paraba el backup y acababa en «completado correctamente» sin haber copiado
    # nada (probado). stderr se guarda aparte para enviar el motivo a la app.
    set +e
    ( set -e; do_backup "${slot}" "${ts}" ) 2>"${errfile}"
    rc=$?
    set -e
    cat "${errfile}" >&2

    if (( rc == 0 )); then
        write_status ok "${ts}" ""
    elif (( rc != RC_BUSY )); then
        # Las últimas líneas de stderr: el mensaje de la herramienta que falló y el
        # ERROR del trap con el código de salida.
        write_status error "${ts}" "$(grep -v '^[[:space:]]*$' "${errfile}" | tail -n 4 \
            | sed 's/^\[solar-manager-backup\] [0-9-]* [0-9:]* - //')"
    fi
    rm -f "${errfile}"
    RUN_RC="${rc}"
}

schedule() {
    log "Programador activo: backup diario a las ${BACKUP_AT} (${TZ:-UTC}) en ${NAS_HOST}:${NAS_EXPORT}"

    # Sin /logs no hay `backup_last_ok`, y sin él se haría un backup cada minuto.
    if [[ ! -d "${STATUS_DIR}" ]]; then
        err "Falta ${STATUS_DIR} (montaje de ./logs): no se puede saber cuándo fue el último backup"
        exit 1
    fi

    # Sin `backup_last_ok` (primer arranque) se hace un backup enseguida, que lo crea.
    umount_nas      # resto de un backup interrumpido por un reinicio del contenedor
    local last_failure=0 now slot
    while true; do
        now="$(date +%s)"
        slot="$(last_slot_epoch)"
        if (( $(last_ok_epoch) < slot && now - last_failure >= RETRY_AFTER_FAILURE_S )); then
            log "Backup pendiente de la franja $(date -d "@${slot}" '+%Y-%m-%d %H:%M')"
            run_one "${slot}"
            if (( RUN_RC != 0 && RUN_RC != RC_BUSY )); then
                last_failure="${now}"
                err "Se reintentará en $((RETRY_AFTER_FAILURE_S / 60)) min"
            fi
        fi
        # Sondeo por reloj de pared en vez de un único `sleep` largo: si el equipo
        # se suspende, un sleep largo se alarga con él y el backup llegaría tarde.
        sleep 60
    done
}

# No toca la NAS: hasta v2.02 listaba sus diarios, y con la montura colgada cada
# healthcheck dejaba otro `find` bloqueado.
check() {
    local last age_h
    last="$(last_ok_epoch)"
    if (( last == 0 )); then
        echo "No consta ningún backup correcto (${LAST_OK_FILE})"
        exit 1
    fi
    age_h=$(( ($(date +%s) - last) / 3600 ))
    if (( age_h > HEALTH_MAX_AGE_H )); then
        echo "Último backup correcto hace ${age_h} h (máx ${HEALTH_MAX_AGE_H} h)"
        exit 1
    fi
    echo "Último backup correcto hace ${age_h} h"
}

case "${1:-}" in
    schedule) schedule ;;
    run)      run_one "$(date +%s)"; exit "${RUN_RC}" ;;
    check)    check ;;
    *)
        echo "Uso: $0 {schedule|run|check}" >&2
        exit 2
        ;;
esac
