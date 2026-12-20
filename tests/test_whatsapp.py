"""Testes do incremento 2 — WhatsApp oficial (Cloud API), triagem e
interação natural. Rodar: python -m pytest tests/ -q
"""
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"
os.environ["WHATSAPP_VERIFY_TOKEN"] = "token-verificacao-teste"
os.environ["WHATSAPP_APP_SECRET"] = "app-secret-teste"
os.environ.pop("WHATSAPP_TOKEN", None)
os.environ.pop("WHATSAPP_PHONE_NUMBER_ID", None)

from app import create_app  # noqa: E402
from whatsapp import classify_intent, normalize_phone_br  # noqa: E402

PHONE = "5541999990000"


def csrf(client):
    html = client.get("/login").get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def token(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def make_client(tmp_path):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    return app, app.test_client()


def login(client):
    return client.post("/login", data={
        "csrf": csrf(client), "username": "admin",
        "password": "senha-admin-teste"})


def webhook_payload(text, wamid, phone=PHONE, button_id=None, name="Maria"):
    if button_id:
        msg = {"from": phone, "id": wamid, "type": "interactive",
               "interactive": {"type": "button_reply",
                               "button_reply": {"id": button_id,
                                                "title": text}}}
    else:
        msg = {"from": phone, "id": wamid, "type": "text",
               "text": {"body": text}}
    return {"object": "whatsapp_business_account", "entry": [{
        "id": "123", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "contacts": [{"wa_id": phone, "profile": {"name": name}}],
            "messages": [msg]}}]}]}


def post_webhook(client, payload, sign=True):
    raw = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if sign:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(
            b"app-secret-teste", raw, hashlib.sha256).hexdigest()
    return client.post("/webhooks/whatsapp", data=raw, headers=headers)


def setup_patient_and_appointment(client):
    """Dentista + paciente com consentimento + consulta amanhã 9h."""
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


def test_unidades_telefone_e_intencoes():
    assert normalize_phone_br("(41) 99999-0000") == PHONE
    assert normalize_phone_br("41999990000") == PHONE
    assert classify_intent("estou com muita dor no dente")[0] == "urgencia"
    assert classify_intent("quanto custa um implante?")[0] == "preco"
    assert classify_intent("parar")[0] == "opt_out"
    assert classify_intent("cancelar minha consulta")[0] == "cancelar"
    assert classify_intent("", "confirmar:42") == ("confirmar", 42)


def test_webhook_verificacao_e_assinatura(tmp_path):
    _app, c = make_client(tmp_path)
    r = c.get("/webhooks/whatsapp?hub.mode=subscribe"
              "&hub.verify_token=token-verificacao-teste&hub.challenge=abc123")
    assert r.status_code == 200 and r.get_data(as_text=True) == "abc123"
    r = c.get("/webhooks/whatsapp?hub.mode=subscribe"
              "&hub.verify_token=errado&hub.challenge=abc123")
    assert r.status_code == 403
    # POST sem assinatura válida é rejeitado
    assert post_webhook(c, webhook_payload("oi", "w1"),
                        sign=False).status_code == 403


def test_mensagem_cria_conversa_demanda_e_oportunidade(tmp_path):
    _app, c = make_client(tmp_path)
    login(c)
    r = post_webhook(c, webhook_payload(
        "Oi, quanto custa um implante?", "wamid-1"))
    assert r.status_code == 200
    inbox = c.get("/whatsapp").get_data(as_text=True)
    assert "Maria" in inbox and "Orçamento" in inbox
    cid = int(re.search(r"/whatsapp/(\d+)", inbox).group(1))
    detail = c.get(f"/whatsapp/{cid}").get_data(as_text=True)
    # resposta automática sem preço fechado + oportunidade registrada
    assert "avaliação" in detail
    assert "Oportunidades de orçamento" in detail
    assert "aguardando avaliacao" in detail
    assert "simulada" in detail  # envio simulado sem credenciais
    # idempotência: mesmo wamid não duplica (contagem não muda)
    before = detail.count("quanto custa um implante")
    post_webhook(c, webhook_payload("Oi, quanto custa um implante?",
                                    "wamid-1"))
    detail = c.get(f"/whatsapp/{cid}").get_data(as_text=True)
    assert detail.count("quanto custa um implante") == before


def test_confirmacao_atualiza_agenda(tmp_path):
    _app, c = make_client(tmp_path)
    _pid, aid, tomorrow = setup_patient_and_appointment(c)
    # botão de confirmação na agenda envia (simulado) e marca envio
    r = c.post(f"/agenda/{aid}/confirmacao-whatsapp",
               data={"csrf": token(c, f"/agenda?dia={tomorrow}")},
               follow_redirects=True)
    assert "Confirmação enviada" in r.get_data(as_text=True)
    # paciente toca em Confirmar
    post_webhook(c, webhook_payload("Confirmar", "wamid-conf",
                                    button_id=f"confirmar:{aid}"))
    agenda = c.get(f"/agenda?dia={tomorrow}").get_data(as_text=True)
    assert "confirmado" in agenda


def test_cancelamento_gera_demanda(tmp_path):
    _app, c = make_client(tmp_path)
    _pid, aid, tomorrow = setup_patient_and_appointment(c)
    post_webhook(c, webhook_payload("Cancelar", "wamid-canc",
                                    button_id=f"cancelar:{aid}"))
    agenda = c.get(f"/agenda?dia={tomorrow}").get_data(as_text=True)
    assert "cancelado" in agenda
    inbox = c.get("/whatsapp").get_data(as_text=True)
    assert "Agendamento" in inbox and "alta" in inbox


def test_urgencia_prioriza_humano_e_opt_out(tmp_path):
    _app, c = make_client(tmp_path)
    login(c)
    post_webhook(c, webhook_payload(
        "estou com muita dor e o rosto inchado", "wamid-dor",
        phone="5541988887777", name="João"))
    inbox = c.get("/whatsapp").get_data(as_text=True)
    assert "Urgência/dor" in inbox and "urgente" in inbox
    cid = int(re.search(r"/whatsapp/(\d+)", inbox).group(1))
    detail = c.get(f"/whatsapp/{cid}").get_data(as_text=True)
    assert "humano no comando" in detail
    assert "SAMU 192" in detail  # guardrail de emergência, sem diagnóstico
    # opt-out encerra automação
    post_webhook(c, webhook_payload("parar", "wamid-stop",
                                    phone="5541988887777", name="João"))
    detail = c.get(f"/whatsapp/{cid}").get_data(as_text=True)
    assert "opt-out" in detail
    r = c.post(f"/whatsapp/{cid}/responder", data={
        "csrf": token(c, f"/whatsapp/{cid}"), "body": "oi"},
        follow_redirects=True)
    assert "opt-out" in r.get_data(as_text=True)


def test_conversao_oportunidade_e_agendamento(tmp_path):
    _app, c = make_client(tmp_path)
    login(c)
    c.post("/usuarios", data={"csrf": token(c, "/usuarios"),
           "name": "Dra. Ana", "username": "ana", "role": "dentista",
           "password": "senha-da-ana"})
    post_webhook(c, webhook_payload("quero agendar uma avaliação",
                                    "wamid-ag", phone="5541977776666",
                                    name="Carlos"))
    inbox = c.get("/whatsapp").get_data(as_text=True)
    cid = int(re.search(r"/whatsapp/(\d+)", inbox).group(1))
    # oportunidade manual a partir da conversa
    r = c.post(f"/whatsapp/{cid}/oportunidade", data={
        "csrf": token(c, f"/whatsapp/{cid}"), "interest": "Avaliação",
        "estimated": "150,00"}, follow_redirects=True)
    assert "Oportunidade de orçamento registrada" in r.get_data(as_text=True)
    # cria paciente a partir da conversa e agenda
    r = c.post(f"/whatsapp/{cid}/paciente", data={
        "csrf": token(c, f"/whatsapp/{cid}"), "name": "Carlos Souza"},
        follow_redirects=True)
    assert "Paciente criado e vinculado" in r.get_data(as_text=True)
    detail = c.get(f"/whatsapp/{cid}").get_data(as_text=True)
    dentist_id = re.search(r'name="dentist_id".*?<option value="(\d+)">Dra\. Ana',
                           detail, re.S).group(1)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    r = c.post(f"/whatsapp/{cid}/agendar", data={
        "csrf": token(c, f"/whatsapp/{cid}"), "dentist_id": dentist_id,
        "starts_at": f"{tomorrow}T10:00", "duration_min": 30,
        "procedure": "Avaliação"}, follow_redirects=True)
    assert "Carlos Souza" in r.get_data(as_text=True)


def test_webhook_sem_app_secret_recusa_tudo(tmp_path, monkeypatch):
    # Sem App Secret não dá para saber se veio da Meta: nada é processado.
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    app, c = make_client(tmp_path)
    r = post_webhook(c, webhook_payload("oi", "wamid-sem-secret"), sign=False)
    assert r.status_code == 503
    from app import WaConversation
    db = app.extensions["db"]
    assert db.query(WaConversation).count() == 0
    db.remove()


def test_botao_de_outro_telefone_nao_cancela(tmp_path):
    # O id no botão (cancelar:<id>) não basta: tem de vir do telefone do paciente.
    app, c = make_client(tmp_path)
    _pid, aid, _tomorrow = setup_patient_and_appointment(c)
    post_webhook(c, webhook_payload("Cancelar", "wamid-estranho",
                                    phone="5511988887777",
                                    button_id=f"cancelar:{aid}"))
    from app import Appointment
    db = app.extensions["db"]
    assert db.get(Appointment, aid).status == "agendado"
    db.remove()
