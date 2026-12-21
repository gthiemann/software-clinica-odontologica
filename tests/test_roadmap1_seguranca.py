"""Bloco 1 do roadmap: backup externo/restauração, 2FA TOTP, auditoria
ampliada e exportação completa.

Rodar:  python -m pytest tests/test_roadmap1_seguranca.py -q
"""
import base64
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

from app import (AuditLog, WaConversation, WaMessage, create_app,  # noqa: E402
                 hash_recovery_code, totp_code, verify_totp)
from sqlalchemy import select  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..")


def csrf(client):
    html = client.get("/login").get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def token(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def make_app(tmp_path):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    return app


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={
        "csrf": csrf(client), "username": username, "password": password})


def create_user(client, username, role, password):
    r = client.post("/usuarios", data={
        "csrf": token(client, "/usuarios"), "username": username,
        "name": username.title(), "role": role, "password": password})
    assert r.status_code == 302


def ativar_2fa(client, password):
    """Fluxo completo de ativação; devolve (segredo, códigos recuperação)."""
    r = client.post("/minha-conta/2fa/iniciar", data={
        "csrf": token(client, "/minha-conta"), "password": password})
    assert r.status_code == 302
    html = client.get("/minha-conta/2fa/configurar").get_data(as_text=True)
    assert "<svg" in html  # QR do otpauth://
    secret = re.search(r"<code[^>]*>([A-Z2-7]{16,})</code>", html).group(1)
    r = client.post("/minha-conta/2fa/configurar", data={
        "csrf": token(client, "/minha-conta/2fa/configurar"),
        "code": totp_code(secret)})
    html = r.get_data(as_text=True)
    assert "2FA ativado" in html
    codes = re.findall(r"\b[A-Z0-9]{5}-[A-Z0-9]{5}\b", html)
    assert len(codes) == 8
    # segredo não volta a ser mostrado depois de ativado
    assert secret not in client.get("/minha-conta").get_data(as_text=True)
    return secret, codes


def logout(client):
    return client.post("/logout", data={"csrf": token(client, "/")})


def login_com_2fa(client, username, password, code):
    r = login(client, username, password)
    assert r.status_code == 302
    assert "/login/2fa" in r.headers["Location"]
    # senha sozinha não abre sessão
    assert client.get("/").status_code == 302
    return client.post("/login/2fa", data={
        "csrf": token(client, "/login/2fa"), "code": code})


# ---------------- TOTP (unidade) ----------------
def test_totp_vetor_rfc6238_e_antirreplay():
    # Segredo ASCII da RFC 6238 em base32; t=59 -> 94287082 (8 dígitos)
    secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert totp_code(secret, timestamp=59) == "287082"
    counter = verify_totp(secret, "287082", timestamp=59)
    assert counter == 1
    # mesmo código de novo (replay) é recusado
    assert verify_totp(secret, "287082", timestamp=59,
                       last_counter=counter) is None
    # código errado / formato inválido
    assert verify_totp(secret, "000000", timestamp=59) is None
    assert verify_totp(secret, "abc", timestamp=59) is None
    # hash de recuperação ignora hífen/caixa
    assert hash_recovery_code("abcde-fghij") == \
        hash_recovery_code("ABCDEFGHIJ")


# ---------------- 2FA (fluxo) ----------------
def test_2fa_ativar_e_login_exige_segundo_fator(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    assert login(c).status_code == 302
    secret, _codes = ativar_2fa(c, "senha-admin-teste")
    logout(c)

    # código errado não entra
    r = login_com_2fa(c, "admin", "senha-admin-teste", "000000")
    assert "Código inválido" in r.get_data(as_text=True)
    assert c.get("/").status_code == 302

    # código do período seguinte (janela ±1) entra; o da ativação já
    # foi consumido e não pode ser reutilizado
    code = totp_code(secret, timestamp=time.time() + 30)
    r = login_com_2fa(c, "admin", "senha-admin-teste", code)
    assert r.status_code == 302
    assert c.get("/").status_code == 200
    logout(c)

    # replay do mesmo código é recusado
    r = login_com_2fa(c, "admin", "senha-admin-teste", code)
    assert "Código inválido" in r.get_data(as_text=True)

    # auditoria registrou ativação, login com 2FA e a falha
    with app.app_context():
        db = app.extensions["db"]
        actions = [a.action for a in db.scalars(select(AuditLog))]
        db.remove()
    assert "ativar 2FA" in actions
    assert "login com 2FA" in actions
    assert "falha no 2FA" in actions


def test_2fa_codigo_de_recuperacao_uso_unico(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    login(c)
    _secret, codes = ativar_2fa(c, "senha-admin-teste")
    logout(c)

    r = login_com_2fa(c, "admin", "senha-admin-teste", codes[0])
    assert r.status_code == 302
    assert c.get("/").status_code == 200
    html = c.get("/minha-conta").get_data(as_text=True)
    assert "restantes: <strong>7</strong>" in html
    logout(c)

    # o mesmo código de recuperação não vale segunda vez
    r = login_com_2fa(c, "admin", "senha-admin-teste", codes[0])
    assert "Código inválido" in r.get_data(as_text=True)
    # outro código ainda vale (sem hífen também)
    r = login_com_2fa(c, "admin", "senha-admin-teste",
                      codes[1].replace("-", "").lower())
    assert r.status_code == 302


def test_2fa_reset_pelo_admin(tmp_path):
    app = make_app(tmp_path)
    admin = app.test_client()
    login(admin)
    create_user(admin, "ana", "dentista", "senha-da-ana-1")
    create_user(admin, "recep", "recepcao", "senha-da-recep")

    ana = app.test_client()
    login(ana, "ana", "senha-da-ana-1")
    ativar_2fa(ana, "senha-da-ana-1")
    logout(ana)

    # não-admin não reseta ninguém
    recep = app.test_client()
    login(recep, "recep", "senha-da-recep")
    users_html = admin.get("/usuarios").get_data(as_text=True)
    ana_id = int(re.search(r"/usuarios/(\d+)/resetar-2fa",
                           users_html).group(1))
    r = recep.post(f"/usuarios/{ana_id}/resetar-2fa",
                   data={"csrf": token(recep, "/")})
    assert r.status_code == 403

    # admin reseta: login volta a ser só com senha, com auditoria
    r = admin.post(f"/usuarios/{ana_id}/resetar-2fa",
                   data={"csrf": token(admin, "/usuarios")},
                   follow_redirects=True)
    assert "2FA de Ana resetado" in r.get_data(as_text=True)
    r = login(ana, "ana", "senha-da-ana-1")
    assert r.status_code == 302
    assert "/login/2fa" not in r.headers["Location"]
    assert ana.get("/").status_code == 200
    with app.app_context():
        db = app.extensions["db"]
        resets = [a for a in db.scalars(select(AuditLog))
                  if a.action == "resetar 2FA de usuário"]
        db.remove()
    assert len(resets) == 1 and resets[0].entity_id == ana_id


def test_2fa_desativar_exige_senha_e_codigo(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    login(c)
    secret, _codes = ativar_2fa(c, "senha-admin-teste")

    # código errado não desativa
    r = c.post("/minha-conta/2fa/desativar", data={
        "csrf": token(c, "/minha-conta"), "password": "senha-admin-teste",
        "code": "000000"}, follow_redirects=True)
    assert "inválido" in r.get_data(as_text=True)
    assert "ativo" in c.get("/minha-conta").get_data(as_text=True)

    r = c.post("/minha-conta/2fa/desativar", data={
        "csrf": token(c, "/minha-conta"), "password": "senha-admin-teste",
        "code": totp_code(secret, timestamp=time.time() + 30)},
        follow_redirects=True)
    assert "2FA desativado" in r.get_data(as_text=True)
    logout(c)
    r = login(c)  # sem segundo fator de novo
    assert "/login/2fa" not in r.headers["Location"]


# ---------------- auditoria ----------------
def test_auditoria_registra_filtra_e_bloqueia_nao_admin(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    login(c)
    create_user(c, "recep", "recepcao", "senha-da-recep")
    r = c.post("/pacientes/novo", data={
        "csrf": token(c, "/pacientes/novo"), "name": "Maria Silva",
        "phone": "41999990000", "consent_contact": "1"})
    pid = int(re.search(r"/pacientes/(\d+)", r.headers["Location"]).group(1))
    c.get(f"/pacientes/{pid}/prontuario")  # visualizar prontuário
    c.get("/financeiro")                   # visualizar financeiro

    html = c.get("/auditoria").get_data(as_text=True)
    for expected in ("criar paciente", "visualizar prontuário",
                     "visualizar financeiro", "criar usuário", "login"):
        assert expected in html, expected

    # filtros: ação, entidade, usuário e período
    html = c.get("/auditoria?acao=prontuário").get_data(as_text=True)
    assert "visualizar prontuário" in html
    assert "criar paciente" not in html
    html = c.get("/auditoria?entidade=patient").get_data(as_text=True)
    assert "criar paciente" in html
    assert "visualizar financeiro" not in html
    html = c.get("/auditoria?de=2999-01-01").get_data(as_text=True)
    assert "Nenhum registro" in html
    admin_id = re.search(r'<option value="(\d+)"[^>]*>Administrador',
                         c.get("/auditoria").get_data(as_text=True)).group(1)
    html = c.get(f"/auditoria?usuario={admin_id}").get_data(as_text=True)
    assert "criar paciente" in html

    # paginação: força mais de uma página de registros
    with app.app_context():
        db = app.extensions["db"]
        for i in range(60):
            db.add(AuditLog(user_id=int(admin_id),
                            action=f"evento teste {i}", entity="teste"))
        db.commit()
        db.remove()
    html = c.get("/auditoria?entidade=teste").get_data(as_text=True)
    assert "Página 1 de 2" in html
    html = c.get("/auditoria?entidade=teste&pagina=2").get_data(as_text=True)
    assert "Página 2 de 2" in html and "evento teste" in html

    # recepção não vê auditoria nem exporta
    recep = app.test_client()
    login(recep, "recep", "senha-da-recep")
    assert recep.get("/auditoria").status_code == 403
    assert recep.get("/exportar").status_code == 403


# ---------------- exportação ----------------
def test_exportacao_zip_completo_so_admin(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    login(c)
    secret, _codes = ativar_2fa(c, "senha-admin-teste")

    r = c.post("/pacientes/novo", data={
        "csrf": token(c, "/pacientes/novo"), "name": "=Maria Silva",
        "cpf": "12345678900", "phone": "41999990000",
        "consent_contact": "1"})
    pid = int(re.search(r"/pacientes/(\d+)", r.headers["Location"]).group(1))
    c.post(f"/pacientes/{pid}/anamnese", data={
        "csrf": token(c, f"/pacientes/{pid}"), "anamnesis": "Hipertensa."})
    c.post(f"/pacientes/{pid}/evolucao", data={
        "csrf": token(c, f"/pacientes/{pid}"), "tooth": "36",
        "procedure": "Restauração", "notes": "Ok."})
    r = c.post("/orcamentos/novo", data={
        "csrf": token(c, "/orcamentos"), "patient_id": pid,
        "description": ["Restauração"], "tooth": ["36"], "qty": ["1"],
        "unit_value": ["250,00"]})
    bid = int(re.search(r"/orcamentos/(\d+)", r.headers["Location"]).group(1))
    c.post("/financeiro/novo", data={
        "csrf": token(c, "/financeiro"), "patient_id": pid,
        "budget_id": bid, "amount": "250,00", "method": "Pix",
        "paid_at": "2026-12-20"})
    c.post("/estoque/produto", data={
        "csrf": token(c, "/estoque"), "name": "Resina A2",
        "unit": "seringa", "min_stock": 1})
    html = c.get("/estoque").get_data(as_text=True)
    product_id = re.search(r'name="product_id".*?<option value="(\d+)">Resina',
                           html, re.S).group(1)
    c.post("/estoque/entrada", data={
        "csrf": token(c, "/estoque"), "product_id": product_id, "qty": 3,
        "unit_cost": "89,90"})
    with app.app_context():
        db = app.extensions["db"]
        conv = WaConversation(phone="5541999990000",
                              contact_name="Maria", patient_id=pid)
        db.add(conv)
        db.flush()
        db.add(WaMessage(conversation_id=conv.id, direction="in",
                         body="oi, quero agendar"))
        db.add(WaMessage(conversation_id=conv.id, direction="out",
                         body="claro!"))
        db.commit()
        db.remove()

    r = c.get("/exportar")
    assert r.status_code == 200
    assert r.mimetype == "application/zip"
    assert "loddi-exportacao-" in r.headers["Content-Disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    assert zf.testzip() is None
    names = set(zf.namelist())
    expected = {"pacientes.csv", "anamnese.csv", "agenda.csv",
                "evolucoes.csv", "orcamentos.csv", "orcamento_itens.csv",
                "pagamentos.csv", "produtos.csv", "estoque_lotes.csv",
                "estoque_movimentos.csv", "whatsapp_conversas.csv",
                "usuarios.csv", "metadados.json"}
    assert expected <= names

    def rows(name):
        text = zf.read(name).decode("utf-8-sig")
        return list(csv.DictReader(io.StringIO(text), delimiter=";"))

    pacientes = rows("pacientes.csv")
    assert len(pacientes) == 1
    # proteção contra fórmula de planilha
    assert pacientes[0]["nome"] == "'=Maria Silva"
    assert len(rows("evolucoes.csv")) == 1
    assert len(rows("anamnese.csv")) == 1
    assert rows("orcamentos.csv")[0]["total_centavos"] == "25000"
    assert rows("pagamentos.csv")[0]["valor_centavos"] == "25000"
    assert rows("produtos.csv")[0]["saldo_total"] == "3"
    assert len(rows("estoque_lotes.csv")) == 1
    assert len(rows("estoque_movimentos.csv")) == 1
    conversas = rows("whatsapp_conversas.csv")
    assert conversas[0]["mensagens_recebidas"] == "1"
    assert conversas[0]["mensagens_enviadas"] == "1"

    metadata = json.loads(zf.read("metadados.json"))
    assert metadata["arquivos"]["pacientes.csv"] == 1
    assert metadata["total_registros"] == sum(
        metadata["arquivos"].values())
    assert metadata["gerado_por"] == "admin"

    # nenhum segredo vaza na exportação
    blob = b"".join(zf.read(n) for n in names)
    assert secret.encode() not in blob
    assert b"scrypt:" not in blob
    assert "oi, quero agendar".encode() not in blob  # só resumo

    # exportação registrada em auditoria
    html = c.get("/auditoria?acao=exportar").get_data(as_text=True)
    assert "exportar dados" in html


# ---------------- backup / restauração (scripts) ----------------
DOCKER_STUB = """#!/bin/bash
# Stub do docker para testar os scripts sem PostgreSQL de verdade.
echo "$@" >> "$STUB_LOG"
if [[ "$*" == *"pg_dump"* ]]; then
  echo "-- dump fake da clinica"
  echo "CREATE TABLE patients (id int);"
  exit 0
fi
if [[ "$*" == *"psql"* ]]; then
  if [[ "$*" == *"CREATE DATABASE"* || "$*" == *"DROP DATABASE"* ]]; then
    echo ok; exit 0
  fi
  if [[ "$*" == *"count(*)"* ]]; then
    case "$*" in
      *patients*) echo 3 ;;
      *users*) echo 2 ;;
      *) echo 1 ;;
    esac
    exit 0
  fi
  cat > "$STUB_CAPTURE"   # restauração: guarda o SQL recebido
  echo RESTAURADO
  exit 0
fi
exit 0
"""


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("openssl"),
                    reason="precisa de bash e openssl")
def test_backup_externo_criptografado_e_teste_de_restauracao(tmp_path):
    proj = tmp_path / "proj"
    (proj / "deploy").mkdir(parents=True)
    for script in ("backup-db.sh", "testar-restauracao.sh"):
        shutil.copy(os.path.join(REPO, "deploy", script),
                    proj / "deploy" / script)
    (proj / ".env").write_text(
        "POSTGRES_USER=clinica\nPOSTGRES_DB=clinica\n")
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "docker"
    stub.write_text(DOCKER_STUB)
    stub.chmod(0o755)
    externo = tmp_path / "externo"
    passphrase = tmp_path / "backup.pass"
    passphrase.write_text("frase-de-teste-do-backup\n")
    passphrase.chmod(0o600)
    env = {**os.environ,
           "PATH": f"{stub_dir}:{os.environ['PATH']}",
           "STUB_LOG": str(tmp_path / "docker.log"),
           "STUB_CAPTURE": str(tmp_path / "restaurado.sql"),
           "BACKUP_EXTERNAL_DEST": str(externo),
           "BACKUP_RETENTION_DAYS": "30",
           "BACKUP_ENCRYPTION_PASSPHRASE_FILE": str(passphrase)}

    # arquivo velho deve sair pela retenção
    backups = proj / "dados" / "backups"
    backups.mkdir(parents=True)
    old = backups / "clinica-2000-01-01.sql.gz"
    old.write_bytes(b"velho")
    old_time = time.time() - 90 * 86400
    os.utime(old, (old_time, old_time))

    r = subprocess.run(["bash", "deploy/backup-db.sh"], cwd=proj, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    encrypted = list(backups.glob("clinica-*.sql.gz.enc"))
    assert len(encrypted) == 1
    assert not list(backups.glob("clinica-*.sql.gz"))  # só o cifrado fica
    assert not old.exists()                              # retenção
    # cópia externa + checksum
    assert (externo / encrypted[0].name).exists()
    assert (externo / (encrypted[0].name + ".sha256")).exists()

    # o cifrado abre com a frase e contém o dump
    r = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2",
         "-pass", f"file:{passphrase}", "-in", str(encrypted[0])],
        capture_output=True, timeout=60)
    assert r.returncode == 0
    import gzip
    assert b"dump fake" in gzip.decompress(r.stdout)

    # teste de restauração em banco temporário (nunca o de produção)
    r = subprocess.run(
        ["bash", "deploy/testar-restauracao.sh", str(encrypted[0])],
        cwd=proj, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "patients: 3" in r.stdout
    assert "users: 2" in r.stdout
    captured = (tmp_path / "restaurado.sql").read_text()
    assert "dump fake" in captured
    log = (tmp_path / "docker.log").read_text()
    assert "CREATE DATABASE clinica_restore_test" in log
    assert "DROP DATABASE" in log


def test_migracao_leve_em_banco_antigo_sem_colunas_novas(tmp_path):
    """Banco pré-Bloco 1 (sem colunas de 2FA/auditoria) sobe sem perder
    dados: create_all + _ensure_columns idempotente, duas subidas."""
    import sqlite3

    from werkzeug.security import generate_password_hash
    db_path = tmp_path / "antigo.db"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(60),
            name VARCHAR(120), role VARCHAR(20), password_hash VARCHAR(255),
            active BOOLEAN, session_version INTEGER, created_at DATETIME);
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY, user_id INTEGER,
            action VARCHAR(80), entity VARCHAR(80), entity_id INTEGER,
            created_at DATETIME);
    """)
    conn.execute(
        "INSERT INTO users VALUES (1,'admin','Administrador','admin',?,1,0,"
        "'2026-01-01 00:00:00')",
        (generate_password_hash("senha-admin-teste"),))
    conn.execute(
        "INSERT INTO audit_log VALUES (1,1,'criar paciente','patient',1,"
        "'2026-01-01 00:00:00')")
    conn.commit()
    conn.close()

    for _ in range(2):  # segunda subida: migração idempotente
        app = create_app(f"sqlite:///{db_path}")
        app.config["TESTING"] = True
        c = app.test_client()
        assert login(c).status_code == 302
        assert c.get("/minha-conta").status_code == 200
        html = c.get("/auditoria").get_data(as_text=True)
        assert "criar paciente" in html  # auditoria antiga preservada
