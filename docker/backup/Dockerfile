# Imagen del servicio `backup` (scripts/backup_influxdb.sh): influxdb:2.7 trae
# `influx` (backup por HTTP) e `influxd` (export-lp); se añade el cliente NFS para
# que el propio script monte la NAS solo durante cada backup (ver ARCHITECTURE §9.6).
FROM influxdb:2.7

RUN apt-get update \
    && apt-get install -y --no-install-recommends nfs-common \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /nas
