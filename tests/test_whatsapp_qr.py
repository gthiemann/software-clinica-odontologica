"""Testes do modo QR: gateway Baileys (dispositivo vinculado, como o bot da
manutenção). O gateway é substituído por um falso; nada sai para o WhatsApp.
Rodar: python -m pytest tests/ -q
"""
import os
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"
# Não definir aqui variáveis WHATSAPP_GATEWAY_*: os outros módulos de teste
# criam o app no mesmo processo e esperam o modo simulado.

from app import Appointment, WaConversation, WaMessage, create_app  # noqa: E402
from whatsapp import GatewaySender, WhatsAppSender, sender_from_env  # noqa: E402

TOKEN = "token-gateway-teste"
PATIENT_PHONE = "5541999990000"


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.st = {"status": "aguardando leitura do QR Code",
                   "qr": "data:image/png;base64,iVBORw0KGgo=", "me": None,
                   "erro": None}

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == "/status":
            return self.st
        if path == "/send":
            return {"id": f"msg-{len(self.calls)}"}
        if path == "/pair":
            return {"code": "ABCD1234"}
        if path == "/logout":
            return {"ok": True}
        raise AssertionError(path)

    @property
    def sent(self):
        return [p for _m, path, p in self.calls if path == "/send"]


def make(tmp_path, only_patients=True):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config.update(TESTING=True, WHATSAPP_GATEWAY_TOKEN=TOKEN,
                      WHATSAPP_QR_ONLY_PATIENTS=only_patients)
    fake = FakeGateway()
    app.extensions["whatsapp_sender"] = GatewaySender(
        "http://wa-gateway:3000", TOKEN, transport=fake)
    return app, app.test_client(), fake


def token(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={"csrf": token(client, "/login"),
                       "username": username, "password": password})


def post_qr(client, text, phone=PATIENT_PHONE, msg_id="m1", tok=TOKEN):
    return client.post("/webhooks/whatsapp-qr", json={
        "id": msg_id, "from": phone, "name": "Maria", "text": text,
        "kind": "text"}, headers={"X-Gateway-Token": tok})


def setup_patient_and_appointment(client):
    login(client)
    client.post("/usuarios", data={"csrf": token(client, "/usuarios"),
                "name": "Dra. Ana", "username": "ana", "role": "dentista",
                "password": "senha-da-ana"})
    r = client.post("/pacientes/novo", data={
        "csrf": token(client, "/pacientes/novo"), "name": "Maria Silva",
        "phone": "(41) 99999-0000", "consent_contact": "1"},
        follow_redirects=True)
    pid = int(re.search(r"/pacientes/(\d+)/editar",
                        r.get_data(as_text=True)).group(1))
    agenda = client.get("/agenda").get_data(as_text=True)
    dentist_id = re.search(r'name="dentist_id".*?<option value="(\d+)">Dra\. Ana',
                           agenda, re.S).group(1)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    client.post("/agenda/novo", data={
        "csrf": token(client, "/agenda"), "patient_id": pid,
        "dentist_id": dentist_id, "starts_at": f"{tomorrow}T09:00",
        "duration_min": 30, "procedure": "Avaliação"})
    agenda = client.get(f"/agenda?dia={tomorrow}").get_data(as_text=True)
    aid = int(re.search(r"/agenda/(\d+)/status", agenda).group(1))
    return pid, aid, tomorrow


def test_modo_escolhido_pelo_env(monkeypatch):
    for k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
              "WHATSAPP_GATEWAY_URL", "WHATSAPP_GATEWAY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert sender_from_env().mode == "simulado"
    monkeypatch.setenv("WHATSAPP_GATEWAY_URL", "http://wa-gateway:3000")
    monkeypatch.setenv("WHATSAPP_GATEWAY_TOKEN", TOKEN)
    assert isinstance(sender_from_env(), GatewaySender)
    # credenciais da Meta têm prioridade sobre o QR
    monkeypatch.setenv("WHATSAPP_TOKEN", "t")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1")
    s = sender_from_env()
    assert isinstance(s, WhatsAppSender) and s.mode == "cloud"


def test_botoes_viram_texto_no_qr():
    fake = FakeGateway()
    s = GatewaySender("http://wa-gateway:3000", TOKEN, transport=fake)
    r = s.send_buttons("(41) 99999-0000", "Você confirma presença?", [
        ("confirmar:1", "Confirmar"), ("remarcar:1", "Remarcar"),
        ("cancelar:1", "Cancelar")])
    assert r["status"] == "enviada"
    assert fake.sent == [{"to": PATIENT_PHONE, "text":
                          "Você confirma presença?\n\n"
                          "Responda CONFIRMAR, REMARCAR ou CANCELAR."}]


def test_webhook_qr_exige_token(tmp_path):
    app, c, _fake = make(tmp_path)
    assert post_qr(c, "oi", tok="errado").status_code == 403
    app.config["WHATSAPP_GATEWAY_TOKEN"] = ""
    assert post_qr(c, "oi").status_code == 503


def test_webhook_qr_ignora_quem_nao_e_paciente(tmp_path):
    app, c, fake = make(tmp_path)
    r = post_qr(c, "oi, aqui é da manutenção", phone="5541988887777")
    assert r.get_json()["status"] == "ignorada"
    db = app.extensions["db"]
    assert db.query(WaConversation).count() == 0  # nem grava
    db.remove()
    assert fake.sent == []


def test_webhook_qr_aceita_qualquer_um_se_desligar_filtro(tmp_path):
    app, c, fake = make(tmp_path, only_patients=False)
    assert post_qr(c, "oi", phone="5541988887777").get_json()["status"] == "ok"
    db = app.extensions["db"]
    assert db.query(WaConversation).count() == 1
    db.remove()
    assert len(fake.sent) == 1  # resposta automática


def test_paciente_conversa_e_confirma_pelo_qr(tmp_path):
    app, c, fake = make(tmp_path)
    _pid, aid, tomorrow = setup_patient_and_appointment(c)

    # paciente manda "oi": conversa criada e resposta automática enviada
    assert post_qr(c, "oi").get_json()["status"] == "ok"
    assert len(fake.sent) == 1 and fake.sent[0]["to"] == PATIENT_PHONE
    db = app.extensions["db"]
    out = db.query(WaMessage).filter_by(direction="out").all()
    assert out and out[-1].status == "enviada"
    db.remove()

    # confirmação pela agenda vai como texto, sem regra de janela/template
    r = c.post(f"/agenda/{aid}/confirmacao-whatsapp",
               data={"csrf": token(c, f"/agenda?dia={tomorrow}")},
               follow_redirects=True)
    assert "Confirmação enviada" in r.get_data(as_text=True)
    assert "Responda CONFIRMAR, REMARCAR ou CANCELAR." in fake.sent[-1]["text"]

    # paciente responde digitando: agenda muda para confirmado
    post_qr(c, "Confirmar", msg_id="m2")
    assert db.get(Appointment, aid).status == "confirmado"
    db.remove()

    # mensagem repetida (mesmo id) não é processada duas vezes
    n = len(fake.sent)
    post_qr(c, "Confirmar", msg_id="m2")
    assert len(fake.sent) == n


def test_resposta_manual_sem_janela_no_qr(tmp_path):
    app, c, fake = make(tmp_path)
    setup_patient_and_appointment(c)
    post_qr(c, "oi")
    db = app.extensions["db"]
    cid = db.query(WaConversation).one().id
    db.remove()
    r = c.post(f"/whatsapp/{cid}/responder", data={
        "csrf": token(c, f"/whatsapp/{cid}"), "body": "Olá, Maria!"},
        follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "Fora da janela de 24h" not in html and "Mensagem registrada" in html
    assert fake.sent[-1] == {"to": PATIENT_PHONE, "text": "Olá, Maria!"}


def test_pagina_de_conexao(tmp_path):
    app, c, fake = make(tmp_path)
    login(c)
    html = c.get("/whatsapp/conexao").get_data(as_text=True)
    assert 'src="data:image/png;base64,' in html and "Dispositivos conectados" in html

    r = c.post("/whatsapp/conexao/codigo", data={
        "csrf": token(c, "/whatsapp/conexao"), "phone": "(41) 3333-4444"},
        follow_redirects=True)
    assert "ABCD1234" in r.get_data(as_text=True)
    assert ("POST", "/pair", {"phone": "554133334444"}) in fake.calls

    fake.st = {"status": "conectado", "qr": None, "me": "554133334444",
               "erro": None}
    html = c.get("/whatsapp/conexao").get_data(as_text=True)
    assert "+554133334444" in html and "Desconectar" in html
    c.post("/whatsapp/conexao/sair", data={"csrf": token(c, "/whatsapp/conexao")})
    assert ("POST", "/logout", {}) in fake.calls

    # QR que não seja imagem PNG em data URL não é exibido
    fake.st = {"status": "aguardando leitura do QR Code",
               "qr": "javascript:alert(1)", "me": None, "erro": None}
    assert "javascript:" not in c.get("/whatsapp/conexao").get_data(as_text=True)


def test_conexao_so_admin(tmp_path):
    _app, c, _fake = make(tmp_path)
    login(c)
    c.post("/usuarios", data={"csrf": token(c, "/usuarios"), "name": "Recepção",
           "username": "recepcao", "role": "recepcao",
           "password": "senha-recepcao"})
    c.post("/logout", data={"csrf": token(c)})
    login(c, "recepcao", "senha-recepcao")
    assert c.get("/whatsapp/conexao").status_code == 403
    assert c.get("/whatsapp").status_code == 200
