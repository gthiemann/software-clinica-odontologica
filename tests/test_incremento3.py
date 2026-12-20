"""Incremento 3: hora local na exibição, prontuário restrito (LGPD),
troca da própria senha e limite de login persistente no banco."""
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

from app import (AuditLog, Evolution, Patient, create_app,  # noqa: E402
                 fmt_localtime)
from sqlalchemy import select  # noqa: E402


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


def create_patient(client):
    r = client.post("/pacientes/novo", data={
        "csrf": token(client, "/pacientes/novo"), "name": "Maria Silva",
        "phone": "41999990000", "consent_contact": "1"})
    assert r.status_code == 302
    return int(re.search(r"/pacientes/(\d+)", r.headers["Location"]).group(1))


def test_horario_utc_exibido_em_sao_paulo(tmp_path):
    # 17:00 UTC = 14:00 em America/Sao_Paulo (UTC-3)
    assert fmt_localtime(datetime(2026, 12, 20, 17, 0)) == "20/12/2026 14:00"
    assert fmt_localtime(None) == ""

    app = make_app(tmp_path)
    c = app.test_client()
    login(c)
    pid = create_patient(c)
    c.post(f"/pacientes/{pid}/evolucao", data={
        "csrf": token(c, f"/pacientes/{pid}/prontuario"),
        "procedure": "Avaliação", "notes": "Sem queixas."})
    db = app.extensions["db"]
    ev = db.scalar(select(Evolution))
    ev.created_at = datetime(2026, 12, 20, 17, 0)  # gravado em UTC
    p = db.get(Patient, pid)
    p.consent_at = datetime(2026, 12, 20, 17, 0)
    db.commit()
    db.remove()

    html = c.get(f"/pacientes/{pid}/prontuario").get_data(as_text=True)
    assert "20/12/2026 14:00" in html
    assert "20/12/2026 17:00" not in html
    html = c.get(f"/pacientes/{pid}").get_data(as_text=True)
    assert "20/12/2026 14:00" in html  # consentimento também em hora local


def test_prontuario_so_dentista_e_admin(tmp_path):
    app = make_app(tmp_path)
    admin = app.test_client()
    login(admin)
    pid = create_patient(admin)
    admin.post(f"/pacientes/{pid}/anamnese", data={
        "csrf": token(admin, f"/pacientes/{pid}/prontuario"),
        "anamnesis": "Hipertensa, usa losartana."})
    for username, role in [("recepcao", "recepcao"),
                           ("financeiro", "financeiro"),
                           ("dentista", "dentista")]:
        create_user(admin, username, role, f"senha-{username}-1")

    for username in ("recepcao", "financeiro"):
        c = app.test_client()
        assert login(c, username, f"senha-{username}-1").status_code == 302
        assert c.get(f"/pacientes/{pid}/prontuario").status_code == 403
        r = c.post(f"/pacientes/{pid}/anamnese", data={
            "csrf": token(c, f"/pacientes/{pid}"), "anamnesis": "tentativa"})
        assert r.status_code == 403
        # cadastro continua acessível, sem vazar a anamnese
        html = c.get(f"/pacientes/{pid}").get_data(as_text=True)
        assert "Maria Silva" in html
        assert "losartana" not in html
        assert "Prontuário" not in html

    dentista = app.test_client()
    login(dentista, "dentista", "senha-dentista-1")
    html = dentista.get(f"/pacientes/{pid}/prontuario").get_data(as_text=True)
    assert "losartana" in html
    assert admin.get(f"/pacientes/{pid}/prontuario").status_code == 200
    # financeiro mantém o acesso ao financeiro
    fin = app.test_client()
    login(fin, "financeiro", "senha-financeiro-1")
    assert fin.get("/financeiro").status_code == 200


def test_troca_da_propria_senha(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    outra_sessao = app.test_client()
    login(c)
    login(outra_sessao)
    assert outra_sessao.get("/").status_code == 200

    def trocar(atual, nova, confirma):
        return c.post("/minha-senha", data={
            "csrf": token(c, "/minha-senha"), "current_password": atual,
            "new_password": nova, "confirm_password": confirma})

    assert "Senha atual incorreta" in trocar(
        "errada", "nova-senha-123", "nova-senha-123").get_data(as_text=True)
    assert "pelo menos 10" in trocar(
        "senha-admin-teste", "curta", "curta").get_data(as_text=True)
    assert "não confere" in trocar(
        "senha-admin-teste", "nova-senha-123",
        "outra-senha-123").get_data(as_text=True)

    r = trocar("senha-admin-teste", "nova-senha-123", "nova-senha-123")
    assert r.status_code == 302
    # sessão atual continua; a outra foi encerrada
    assert c.get("/").status_code == 200
    assert outra_sessao.get("/").status_code == 302

    novo = app.test_client()
    assert "inválidos" in login(
        novo, password="senha-admin-teste").get_data(as_text=True)
    assert login(novo, password="nova-senha-123").status_code == 302

    db = app.extensions["db"]
    acoes = [a.action for a in db.scalars(select(AuditLog)).all()]
    assert "trocar própria senha" in acoes
    db.remove()


def test_limite_de_login_persiste_entre_instancias(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    for _ in range(8):
        login(c, password="errada")
    # mesmo com a senha certa, bloqueado
    assert login(c).status_code == 429

    # nova instância do app (outro worker/restart) sobre o mesmo banco:
    # o bloqueio continua valendo
    app2 = make_app(tmp_path)
    c2 = app2.test_client()
    assert login(c2).status_code == 429
