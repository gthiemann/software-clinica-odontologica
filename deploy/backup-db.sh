#!/bin/bash
# Backup do PostgreSQL da clínica (Bloco 1): dump local + cópia externa
# opcional + criptografia opcional + retenção configurável.
#
# Instalar no cron do usuário (todo dia 03:12 por padrão):
#   bash deploy/backup-db.sh --instalar
# Rodar agora:
#   bash deploy/backup-db.sh
# Testar a restauração (banco temporário, sem tocar na produção):
#   bash deploy/testar-restauracao.sh [arquivo]
#
# Configuração (variável de ambiente tem prioridade sobre o .env;
# nenhuma credencial fica neste script):
#   BACKUP_DIR            pasta local (padrão: dados/backups)
#   BACKUP_RETENTION_DAYS dias de retenção local e no destino externo
#                         local (padrão: 30)
#   BACKUP_EXTERNAL_DEST  destino externo: pasta local/montada
#                         (ex.: /mnt/backup-loddi) ou remoto
#                         usuario@servidor:/caminho (rsync/scp, usando
#                         a chave SSH já configurada no servidor).
#                         Vazio = só backup local.
#   BACKUP_EXTERNAL_METHOD auto|rsync|scp|cp (padrão: auto)
#   BACKUP_GPG_RECIPIENT  se definido, criptografa com a chave pública
#                         GPG desse destinatário -> .sql.gz.gpg
#   BACKUP_ENCRYPTION_PASSPHRASE_FILE
#                         arquivo (chmod 600, fora do repositório) com
#                         a frase-senha do openssl -> .sql.gz.enc
#   BACKUP_ENCRYPTION_PASSPHRASE
#                         alternativa: frase-senha direto na variável
#                         (prefira o arquivo ou o GPG)
#   BACKUP_CRON_SCHEDULE  agenda do --instalar (padrão: "12 3 * * *")
#
# Com criptografia ligada, só o arquivo cifrado fica em disco (o dump
# em claro é apagado). Guarde a frase-senha/chave privada FORA do
# servidor: sem ela o backup cifrado não abre.
set -euo pipefail
cd "$(dirname "$0")/.."

cfg() { # cfg NOME PADRAO — ambiente > .env > padrão
    local nome=$1 padrao=${2:-} valor=""
    if [ -n "${!nome:-}" ]; then
        printf '%s' "${!nome}"
        return
    fi
    if [ -f .env ]; then
        valor=$(grep -E "^${nome}=" .env | tail -1 | cut -d= -f2- || true)
    fi
    printf '%s' "${valor:-$padrao}"
}

if [ "${1:-}" = "--instalar" ]; then
    DESTINO=$(cfg BACKUP_DIR dados/backups)
    AGENDA=$(cfg BACKUP_CRON_SCHEDULE "12 3 * * *")
    mkdir -p "$DESTINO"
    LINHA="$AGENDA bash $PWD/deploy/backup-db.sh >> $PWD/$DESTINO/backup.log 2>&1"
    ( crontab -l 2>/dev/null | grep -vF "$PWD/deploy/backup-db.sh" || true
      echo "$LINHA" ) | crontab -
    echo "Cron instalado: $LINHA"
    echo "Confira com: crontab -l"
    exit 0
fi

POSTGRES_USER=$(cfg POSTGRES_USER clinica)
POSTGRES_DB=$(cfg POSTGRES_DB clinica)
DESTINO=$(cfg BACKUP_DIR dados/backups)
RETENCAO=$(cfg BACKUP_RETENTION_DAYS 30)
EXTERNO=$(cfg BACKUP_EXTERNAL_DEST "")
METODO=$(cfg BACKUP_EXTERNAL_METHOD auto)
GPG_RECIPIENT=$(cfg BACKUP_GPG_RECIPIENT "")
PASS_FILE=$(cfg BACKUP_ENCRYPTION_PASSPHRASE_FILE "")
PASS_ENV=$(cfg BACKUP_ENCRYPTION_PASSPHRASE "")

case "$RETENCAO" in
    ''|*[!0-9]*) echo "ERRO: BACKUP_RETENTION_DAYS inválido: $RETENCAO" >&2; exit 1 ;;
esac

umask 077
mkdir -p "$DESTINO"
chmod 700 "$DESTINO" 2>/dev/null || true

# Um backup por vez (cron + execução manual não se atropelam).
if command -v flock >/dev/null 2>&1; then
    exec 9>"$DESTINO/.backup.lock"
    if ! flock -n 9; then
        echo "$(date '+%F %T') outro backup já está rodando; saindo."
        exit 0
    fi
fi

BASE="clinica-$(date +%F)"
ARQ_GZ="$DESTINO/$BASE.sql.gz"
FINAL="$ARQ_GZ"
NOVOS=("$ARQ_GZ.novo")
cleanup() { rm -f "${NOVOS[@]}"; }
trap cleanup EXIT

docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
    --no-owner | gzip > "$ARQ_GZ.novo"
if [ ! -s "$ARQ_GZ.novo" ] || ! gzip -t "$ARQ_GZ.novo" 2>/dev/null; then
    echo "$(date '+%F %T') ERRO: dump vazio ou gzip inválido" >&2
    exit 1
fi
mv "$ARQ_GZ.novo" "$ARQ_GZ"
chmod 600 "$ARQ_GZ"

# ---- criptografia opcional ----
if [ -n "$GPG_RECIPIENT" ]; then
    FINAL="$ARQ_GZ.gpg"
    NOVOS+=("$FINAL.novo")
    gpg --batch --yes --trust-model always --encrypt \
        --recipient "$GPG_RECIPIENT" --output "$FINAL.novo" "$ARQ_GZ"
    mv "$FINAL.novo" "$FINAL"
    rm -f "$ARQ_GZ"
    echo "$(date '+%F %T') criptografado com GPG para $GPG_RECIPIENT"
elif [ -n "$PASS_FILE" ] || [ -n "$PASS_ENV" ]; then
    FINAL="$ARQ_GZ.enc"
    NOVOS+=("$FINAL.novo")
    if [ -n "$PASS_FILE" ]; then
        if [ ! -r "$PASS_FILE" ]; then
            echo "ERRO: BACKUP_ENCRYPTION_PASSPHRASE_FILE não legível: $PASS_FILE" >&2
            exit 1
        fi
        PERM=$(stat -c %a "$PASS_FILE" 2>/dev/null || stat -f %Lp "$PASS_FILE" 2>/dev/null || echo "?")
        if [ "$PERM" != "600" ] && [ "$PERM" != "?" ]; then
            echo "AVISO: $PASS_FILE está com permissão $PERM; use chmod 600." >&2
        fi
        openssl enc -aes-256-cbc -pbkdf2 -salt -pass "file:$PASS_FILE" \
            -in "$ARQ_GZ" -out "$FINAL.novo"
    else
        BACKUP_ENCRYPTION_PASSPHRASE="$PASS_ENV" \
        openssl enc -aes-256-cbc -pbkdf2 -salt \
            -pass env:BACKUP_ENCRYPTION_PASSPHRASE \
            -in "$ARQ_GZ" -out "$FINAL.novo"
    fi
    mv "$FINAL.novo" "$FINAL"
    rm -f "$ARQ_GZ"
    echo "$(date '+%F %T') criptografado com openssl (AES-256)"
fi
chmod 600 "$FINAL"

# ---- checksum ao lado do arquivo ----
if command -v sha256sum >/dev/null 2>&1; then
    ( cd "$DESTINO" && sha256sum "$(basename "$FINAL")" > "$(basename "$FINAL").sha256" )
else
    ( cd "$DESTINO" && shasum -a 256 "$(basename "$FINAL")" > "$(basename "$FINAL").sha256" )
fi
chmod 600 "$FINAL.sha256"
echo "$(date '+%F %T') ok $FINAL ($(du -h "$FINAL" | cut -f1))"

# ---- cópia externa opcional ----
if [ -n "$EXTERNO" ]; then
    REMOTO=0
    case "$EXTERNO" in
        /*|./*|../*|~*) REMOTO=0 ;;
        *:*) REMOTO=1 ;;
    esac
    if [ "$METODO" = "cp" ]; then REMOTO=0; fi
    if [ "$METODO" = "rsync" ] || [ "$METODO" = "scp" ]; then REMOTO=1; fi

    if [ "$REMOTO" = "1" ]; then
        DEST_REMOTO="${EXTERNO%/}/"
        if [ "$METODO" = "scp" ] || ! command -v rsync >/dev/null 2>&1; then
            scp -q "$FINAL" "$FINAL.sha256" "$DEST_REMOTO"
        else
            rsync -a --chmod=F600 "$FINAL" "$FINAL.sha256" "$DEST_REMOTO"
        fi
        echo "$(date '+%F %T') cópia externa enviada para $EXTERNO"
        echo "Nota: retenção no destino remoto não é apagada por este script."
    else
        mkdir -p "$EXTERNO"
        cp "$FINAL" "$FINAL.sha256" "$EXTERNO/"
        chmod 600 "$EXTERNO/$(basename "$FINAL")" \
                  "$EXTERNO/$(basename "$FINAL").sha256"
        find "$EXTERNO" -maxdepth 1 -name 'clinica-*.sql.gz*' \
            -mtime +"$RETENCAO" -delete
        echo "$(date '+%F %T') cópia externa em $EXTERNO"
    fi
else
    echo "AVISO: BACKUP_EXTERNAL_DEST vazio — backup só local neste servidor." >&2
fi

# ---- retenção local ----
find "$DESTINO" -maxdepth 1 -name 'clinica-*.sql.gz*' \
    ! -name '*.novo' -mtime +"$RETENCAO" -delete
trap - EXIT
cleanup
echo "$(date '+%F %T') backup concluído (retenção: $RETENCAO dias)"
