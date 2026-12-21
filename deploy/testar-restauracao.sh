#!/bin/bash
# Teste de restauração do backup (Bloco 1): restaura o dump num banco
# TEMPORÁRIO dentro do contêiner do PostgreSQL, confere as contagens
# das tabelas principais e apaga o banco temporário no fim.
# Nunca escreve no banco de produção.
#
# Uso:
#   bash deploy/testar-restauracao.sh [arquivo] [--manter]
# Sem arquivo, usa o backup mais recente de BACKUP_DIR (dados/backups).
# --manter não apaga o banco temporário (para inspeção manual).
#
# Aceita .sql.gz, .sql.gz.enc (openssl; mesma configuração do
# backup-db.sh) e .sql.gz.gpg (precisa da chave privada GPG nesta
# máquina). Se houver .sha256 ao lado, o checksum é conferido antes.
#
# Rode periodicamente (ex.: mensal) e sempre depois de mudar o backup:
# backup que nunca foi restaurado é só uma esperança.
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

ARQUIVO=""
MANTER=0
for arg in "$@"; do
    case "$arg" in
        --manter) MANTER=1 ;;
        *) ARQUIVO=$arg ;;
    esac
done

POSTGRES_USER=$(cfg POSTGRES_USER clinica)
POSTGRES_DB=$(cfg POSTGRES_DB clinica)
DESTINO=$(cfg BACKUP_DIR dados/backups)
PASS_FILE=$(cfg BACKUP_ENCRYPTION_PASSPHRASE_FILE "")
PASS_ENV=$(cfg BACKUP_ENCRYPTION_PASSPHRASE "")

if [ -z "$ARQUIVO" ]; then
    ARQUIVO=$(ls -t "$DESTINO"/clinica-*.sql.gz \
                     "$DESTINO"/clinica-*.sql.gz.enc \
                     "$DESTINO"/clinica-*.sql.gz.gpg 2>/dev/null | head -1 || true)
fi
if [ -z "$ARQUIVO" ] || [ ! -f "$ARQUIVO" ]; then
    echo "ERRO: arquivo de backup não encontrado: ${ARQUIVO:-<nenhum em $DESTINO>}" >&2
    exit 1
fi
echo "Testando restauração de: $ARQUIVO"

if [ -f "$ARQUIVO.sha256" ]; then
    if command -v sha256sum >/dev/null 2>&1; then
        ( cd "$(dirname "$ARQUIVO")" && sha256sum -c "$(basename "$ARQUIVO").sha256" )
    else
        ( cd "$(dirname "$ARQUIVO")" && shasum -a 256 -c "$(basename "$ARQUIVO").sha256" )
    fi
fi

TEMP_DB="clinica_restore_test_$(date +%Y%m%d%H%M%S)_$$"
case "$TEMP_DB" in
    *[!a-z0-9_]*) echo "ERRO: nome de banco temporário inválido" >&2; exit 1 ;;
esac
if [ "$TEMP_DB" = "$POSTGRES_DB" ]; then
    echo "ERRO: banco temporário igual ao de produção; abortando." >&2
    exit 1
fi

psql_temp() { docker compose exec -T db psql -U "$POSTGRES_USER" "$@"; }

cleanup() {
    if [ "$MANTER" = "1" ]; then
        echo "Banco temporário mantido para inspeção: $TEMP_DB"
        echo "Apague depois com: docker compose exec db psql -U $POSTGRES_USER -d postgres -c 'DROP DATABASE $TEMP_DB'"
    else
        psql_temp -d postgres -q -c "DROP DATABASE IF EXISTS $TEMP_DB" \
            >/dev/null 2>&1 || true
        echo "Banco temporário removido: $TEMP_DB"
    fi
}
trap cleanup EXIT

stream_sql() {
    case "$ARQUIVO" in
        *.sql.gz.enc)
            if [ -n "$PASS_FILE" ]; then
                openssl enc -d -aes-256-cbc -pbkdf2 \
                    -pass "file:$PASS_FILE" -in "$ARQUIVO" | gzip -dc
            elif [ -n "$PASS_ENV" ]; then
                BACKUP_ENCRYPTION_PASSPHRASE="$PASS_ENV" \
                openssl enc -d -aes-256-cbc -pbkdf2 \
                    -pass env:BACKUP_ENCRYPTION_PASSPHRASE \
                    -in "$ARQUIVO" | gzip -dc
            else
                echo "ERRO: backup .enc sem BACKUP_ENCRYPTION_PASSPHRASE_FILE configurado." >&2
                return 1
            fi
            ;;
        *.sql.gz.gpg)
            gpg --batch --decrypt "$ARQUIVO" | gzip -dc
            ;;
        *.sql.gz)
            gzip -dc "$ARQUIVO"
            ;;
        *.sql)
            cat "$ARQUIVO"
            ;;
        *)
            echo "ERRO: formato não reconhecido: $ARQUIVO" >&2
            return 1
            ;;
    esac
}

psql_temp -d postgres -v ON_ERROR_STOP=1 -q \
    -c "CREATE DATABASE $TEMP_DB"
echo "Banco temporário criado: $TEMP_DB (produção intacta: $POSTGRES_DB)"

stream_sql | psql_temp -d "$TEMP_DB" -v ON_ERROR_STOP=1 -q
echo "Dump restaurado. Contagens:"
for tabela in users patients appointments evolutions budgets payments \
              products stock_lots audit_log; do
    contagem=$(psql_temp -d "$TEMP_DB" -tA \
        -c "SELECT count(*) FROM $tabela;")
    echo "  $tabela: $contagem"
done
echo "Restauração OK: o backup abre e as tabelas principais respondem."
