#!/bin/bash
# Dump diário do PostgreSQL da clínica em <pasta>/dados/backups (a /home já entra no backup geral do servidor, 03:20).
# Instalar no cron do usuário:  bash ~/clinica_odontologica/deploy/backup-db.sh --instalar
# Restaurar (teste antes num ambiente separado):
#   gunzip -c dados/backups/clinica-AAAA-MM-DD.sql.gz | docker compose exec -T db psql -U clinica -d clinica
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${1:-}" = "--instalar" ]; then
    mkdir -p dados/backups
    LINHA="12 3 * * * bash $PWD/deploy/backup-db.sh >> $PWD/dados/backups/backup.log 2>&1"
    ( crontab -l 2>/dev/null | grep -vF "$PWD/deploy/backup-db.sh" ; echo "$LINHA" ) | crontab -
    echo "Cron instalado: $LINHA"
    exit 0
fi

ler() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- ; }
POSTGRES_USER=$(ler POSTGRES_USER); POSTGRES_DB=$(ler POSTGRES_DB)
POSTGRES_USER=${POSTGRES_USER:-clinica}; POSTGRES_DB=${POSTGRES_DB:-clinica}
DESTINO=dados/backups
ARQ="$DESTINO/clinica-$(date +%F).sql.gz"
mkdir -p "$DESTINO"
chmod 700 dados "$DESTINO"
umask 077
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner | gzip > "$ARQ.novo"
if [ -s "$ARQ.novo" ]; then
    mv "$ARQ.novo" "$ARQ"
    echo "$(date '+%F %T') ok $ARQ ($(du -h "$ARQ" | cut -f1))"
else
    rm -f "$ARQ.novo"
    echo "$(date '+%F %T') ERRO: dump vazio" >&2
    exit 1
fi
find "$DESTINO" -name 'clinica-*.sql.gz' -mtime +30 -delete
