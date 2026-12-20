"""Testes de fluxo do MVP (Flask test client + SQLite temporário).

Rodar:  pip install pytest && python -m pytest tests/ -q
"""
import os
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

from app import create_app  # noqa: E402


def csrf(client):
    html = client.get("/login").get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def make_client(tmp_path):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    return app.test_client()


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={
        "csrf": csrf(client), "username": username, "password": password})


def token(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_fluxo_completo(tmp_path):
    c = make_client(tmp_path)

    # sem login redireciona; login errado falha; login certo entra
    assert c.get("/").status_code == 302
    assert "inválidos" in login(c, password="errada").get_data(as_text=True)
    assert login(c).status_code == 302
    assert "consultas hoje" in c.get("/").get_data(as_text=True)

    # cria dentista (perfil) e paciente de convênio com consentimento
    r = c.post("/usuarios", data={"csrf": token(c, "/usuarios"),
               "name": "Dra. Ana", "username": "ana", "role": "dentista",
               "password": "senha-da-ana"}, follow_redirects=True)
    assert "Usuário criado" in r.get_data(as_text=True)

    r = c.post("/pacientes/novo", data={
        "csrf": token(c, "/pacientes/novo"), "name": "Maria Silva",
        "cpf": "123.456.789-00", "phone": "(41) 99999-0000",
        "payer_type": "convenio", "insurer": "OdontoPrev",
        "insurer_card": "12345", "alerts": "Alergia a penicilina",
        "consent_contact": "1"}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "Maria Silva" in html and "Alergia a penicilina" in html
    pid = int(re.search(r"/pacientes/(\d+)/editar", html).group(1))

    # busca encontra; CPF duplicado é barrado
    assert "Maria Silva" in c.get("/pacientes?q=Maria").get_data(as_text=True)
    r = c.post("/pacientes/novo", data={
        "csrf": token(c, "/pacientes/novo"), "name": "Outra Maria",
        "cpf": "12345678900"}, follow_redirects=True)
    assert "Já existe paciente com esse CPF" in r.get_data(as_text=True)

    # agenda hoje com a dentista; conflito é barrado; encaixe força
    today = date.today().isoformat()
    dentists_html = c.get("/agenda").get_data(as_text=True)
    dentist_id = re.search(r'name="dentist_id".*?<option value="(\d+)">Dra\. Ana',
                           dentists_html, re.S).group(1)
    data = {"csrf": token(c, "/agenda"), "patient_id": pid,
            "dentist_id": dentist_id, "starts_at": f"{today}T09:00",
            "duration_min": 30, "procedure": "Avaliação"}
    r = c.post("/agenda/novo", data=data, follow_redirects=True)
    assert "Agendamento criado" in r.get_data(as_text=True)
    data["csrf"] = token(c, "/agenda")
    r = c.post("/agenda/novo", data=data, follow_redirects=True)
    assert "Conflito" in r.get_data(as_text=True)

    # confirma presença (status) e aparece no dashboard
    agenda_html = c.get("/agenda").get_data(as_text=True)
    aid = re.search(r"/agenda/(\d+)/status", agenda_html).group(1)
    c.post(f"/agenda/{aid}/status",
           data={"csrf": token(c, "/agenda"), "status": "confirmado"})
    assert "confirmado" in c.get("/").get_data(as_text=True)

    # anamnese + evolução
    c.post(f"/pacientes/{pid}/anamnese", data={
        "csrf": token(c, f"/pacientes/{pid}"), "anamnesis": "Hipertensa, usa losartana."})
    r = c.post(f"/pacientes/{pid}/evolucao", data={
        "csrf": token(c, f"/pacientes/{pid}"), "tooth": "36 oclusal",
        "procedure": "Restauração resina", "notes": "Sem intercorrências."},
        follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "losartana" in html and "Restauração resina" in html

    # orçamento com 2 itens e total correto
    r = c.post("/orcamentos/novo", data={
        "csrf": token(c, "/orcamentos"), "patient_id": pid,
        "description": ["Restauração resina", "Limpeza"],
        "tooth": ["36", ""], "qty": ["2", "1"],
        "unit_value": ["250,00", "180,50"]}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "R$ 680,50" in html
    bid = int(re.search(r"Orçamento #(\d+)", html).group(1))
    c.post(f"/orcamentos/{bid}/status",
           data={"csrf": token(c, f"/orcamentos/{bid}"), "status": "aprovado"})

    # recebimento ligado ao orçamento
    r = c.post("/financeiro/novo", data={
        "csrf": token(c, "/financeiro"), "patient_id": pid, "budget_id": bid,
        "amount": "340,25", "method": "Pix",
        "paid_at": today}, follow_redirects=True)
    assert "R$ 340,25" in r.get_data(as_text=True)
    html = c.get(f"/orcamentos/{bid}").get_data(as_text=True)
    assert "Saldo" in html and "R$ 340,25" in html

    # estoque: produto, entrada gera etiqueta QR, baixa por código
    c.post("/estoque/produto", data={
        "csrf": token(c, "/estoque"), "name": "Resina composta A2",
        "category": "Restaurador", "unit": "seringa", "min_stock": 2,
        "location": "Almoxarifado"})
    stock_html = c.get("/estoque").get_data(as_text=True)
    product_id = re.search(r'name="product_id".*?<option value="(\d+)">Resina',
                           stock_html, re.S).group(1)
    expiry = (date.today() + timedelta(days=20)).isoformat()
    r = c.post("/estoque/entrada", data={
        "csrf": token(c, "/estoque"), "product_id": product_id, "qty": 5,
        "batch": "L123", "expiry": expiry, "supplier": "Dental Sul",
        "unit_cost": "89,90"}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "<svg" in html  # QR renderizado
    code = re.search(r"(LOTE-\d{6}-[0-9A-F]{4})", html).group(1)

    # baixa digitando a URL completa do QR também funciona
    r = c.post("/estoque/baixa", data={
        "csrf": token(c, "/estoque"),
        "code": f"https://clinica.exemplo/estoque?codigo={code}",
        "qty": 2, "reason": "uso em procedimento"}, follow_redirects=True)
    assert "Saldo do lote: 3" in r.get_data(as_text=True)

    # baixa maior que o saldo é barrada; código inexistente avisa
    r = c.post("/estoque/baixa", data={
        "csrf": token(c, "/estoque"), "code": code, "qty": 99,
        "reason": "uso em procedimento"}, follow_redirects=True)
    assert "Saldo insuficiente" in r.get_data(as_text=True)
    r = c.post("/estoque/baixa", data={
        "csrf": token(c, "/estoque"), "code": "LOTE-999999-FFFF", "qty": 1,
        "reason": "uso em procedimento"}, follow_redirects=True)
    assert "não encontrado" in r.get_data(as_text=True)

    # dashboard mostra alerta de validade próxima
    assert "vence em" in c.get("/").get_data(as_text=True)


def test_permissoes_e_csrf(tmp_path):
    c = make_client(tmp_path)
    login(c)
    c.post("/usuarios", data={"csrf": token(c, "/usuarios"), "name": "Recepção",
           "username": "recepcao", "role": "recepcao",
           "password": "senha-recepcao"})
    c.post("/logout", data={"csrf": token(c)})
    login(c, "recepcao", "senha-recepcao")
    # recepção não acessa financeiro nem usuários
    assert c.get("/financeiro").status_code == 403
    assert c.get("/usuarios").status_code == 403
    # POST sem CSRF é rejeitado
    assert c.post("/pacientes/novo", data={"name": "Sem Token"}).status_code == 400


def test_redirecionamento_so_interno(tmp_path):
    c = make_client(tmp_path)
    # o "next" do login não pode levar para outro site
    for externo in ("//exemplo.com", "/\\exemplo.com", "https://exemplo.com"):
        r = c.post(f"/login?next={externo}", data={
            "csrf": csrf(c), "username": "admin",
            "password": "senha-admin-teste"})
        assert r.status_code == 302
        assert "exemplo.com" not in r.headers["Location"]
        c.post("/logout", data={"csrf": token(c)})
    r = c.post("/login?next=/pacientes", data={
        "csrf": csrf(c), "username": "admin", "password": "senha-admin-teste"})
    assert r.headers["Location"].endswith("/pacientes")
