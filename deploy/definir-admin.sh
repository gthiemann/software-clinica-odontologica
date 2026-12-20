#!/bin/bash
# Cria ou atualiza o usuário "admin" (perfil Administrador) da clínica com a senha que você digitar.
# A senha não aparece na tela e chega ao app pela entrada padrão (nunca em linha de comando, env ou log).
#   bash ~/clinica_odontologica/deploy/definir-admin.sh
# Também é chamado pelo ~/definir_admin.sh do servidor (mesma senha em todos os serviços); nesse caso
# a senha vem pela entrada padrão, sem perguntar.
# Depois de trocar, tira do .env a ADMIN_PASSWORD gerada na implantação e recria o contêiner do app.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -t 0 ]; then
    echo "Usuário admin da clínica — mínimo 12 caracteres, sem espaços e sem aspas simples (')."
    while true; do
        read -rsp "Senha do admin: " SENHA; echo
        read -rsp "Repita a senha: " SENHA2; echo
        if [ "$SENHA" != "$SENHA2" ]; then echo "As senhas não conferem. Tente de novo."; continue; fi
        if [ ${#SENHA} -lt 12 ]; then echo "Muito curta (mínimo 12 caracteres)."; continue; fi
        case "$SENHA" in *\'*|*" "*|*$'\t'*) echo "Não use espaços nem aspas simples."; continue;; esac
        break
    done
    unset SENHA2
else
    IFS= read -r SENHA || true
    [ ${#SENHA} -ge 12 ] || { echo "senha ausente ou curta (mínimo 12)" >&2; exit 1; }
fi

read -r -d '' PY <<'PY' || true
import sys
from datetime import datetime, timezone
from sqlalchemy import func, select
from werkzeug.security import generate_password_hash
from app import AuditLog, User, app

db = app.extensions["db"]
senha = sys.stdin.read()
u = db.scalar(select(User).where(func.lower(User.username) == "admin"))
novo = u is None
if novo:
    u = User(username="admin", name="Administrador", role="admin")
    db.add(u)
u.role = "admin"
u.active = True
u.password_hash = generate_password_hash(senha)
db.flush()
db.add(AuditLog(user_id=None, action="senha do admin definida no servidor",
                entity="user", entity_id=u.id))
db.commit()
print("criado" if novo else "senha atualizada")
PY

r=$(printf '%s' "$SENHA" | docker compose exec -T app python -c "$PY" 2>&1 | tail -1)  || true
unset SENHA
if [ "$r" != "criado" ] && [ "$r" != "senha atualizada" ]; then
    echo "Falhou: $r" >&2
    exit 1
fi
echo "Clínica: admin $r."

# A senha gerada na implantação deixa de valer: tira do .env e do ambiente do contêiner.
if grep -q '^ADMIN_PASSWORD=' .env 2>/dev/null; then
    BAK=".env.bak-$(date +%Y%m%d-%H%M%S)"; cp -p .env "$BAK"; chmod 600 "$BAK"
    sed -i -e '/^# Senha do primeiro login/d' -e '/^# e rode "docker compose up -d" de novo/d' -e '/^ADMIN_PASSWORD=/d' .env
    docker compose up -d app >/dev/null 2>&1
    echo "ADMIN_PASSWORD removida do .env (cópia anterior em .env.bak-*) e app recriado."
fi
