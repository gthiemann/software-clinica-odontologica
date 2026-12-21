"""Bloco 4 do roadmap: CRM.

Funil de orçamentos (etapas/motivo de perda/tarefas/conversão),
recall/resgate consentido (segmentos, opt-out, campanha simulada,
métricas) e lista de espera da agenda (oferta por cancelamento,
aceite cria agendamento, expiração). Nenhum teste chama rede:
WhatsApp simulado ou gateway QR falso injetado.

Rodar:  python -m pytest tests/test_roadmap4_crm.py -q
"""
import io
import os
import re
import sys
import zipfile
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

import app as app_module  # noqa: E402
from app import (Appointment, AuditLog, Budget, BudgetItem,  # noqa: E402
                 BudgetStageEvent, CrmTask, Patient, RecallCampaign,
                 RecallRecipient, User, WaConversation, WaMessage,
                 WaitlistEntry, WaitlistOffer, create_app)
from sqlalchemy import select  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402
from whatsapp import GatewaySender, WhatsAppSender  # noqa: E402

GW_TOKEN = "token-gateway-teste"


def make_app(tmp_path, **config):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    app.config.update(config)
    return app


def make_qr_app(tmp_path, **config):
    app = make_app(tmp_path, WHATSAPP_GATEWAY_TOKEN=GW_TOKEN, **config)
    sent = []

    def transport(method, path, payload=None):
        if path == "/send":
            sent.append(payload)
            return {"id": f"msg-{len(sent)}"}
        return {"status": "conectado", "qr": None, "me": None}

    app.extensions["whatsapp_sender"] = GatewaySender(
        "http://wa-gateway:3000", GW_TOKEN, transport=transport)
    return app, sent


def csrf(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={
        "csrf": csrf(client, "/login"), "username": username,
        "password": password})


def seed_user(app, username, role, name=None):
    with app.app_context():
        db = app.extensions["db"]
        user = User(username=username, name=name or username.title(),
                    role=role,
                    password_hash=generate_password_hash("senha-teste-123"))
        db.add(user)
        db.commit()
        uid = user.id
        db.remove()
    return uid


def seed_patient(app, name="Maria Silva", phone="41999990000",
                 consent=True, **kw):
    with app.app_context():
        db = app.extensions["db"]
        p = Patient(name=name, phone=phone, consent_contact=consent, **kw)
        db.add(p)
        db.commit()
        pid = p.id
        db.remove()
    return pid


def seed_budget(app, patient_id, cents=100000, stage="novo", **kw):
    status = {"novo": "rascunho", "contatado": "apresentado",
              "negociacao": "apresentado", "aprovado": "aprovado",
              "perdido": "recusado", "concluido": "aprovado"}[stage]
    with app.app_context():
        db = app.extensions["db"]
        b = Budget(patient_id=patient_id, status=status,
                   funnel_stage=stage,
                   stage_changed_at=kw.pop("stage_changed_at", None)
                   or app_module._now(),
                   items=[BudgetItem(description="Tratamento", qty=1,
                                     unit_cents=cents)], **kw)
        db.add(b)
        db.commit()
        bid = b.id
        db.remove()
    return bid


def seed_appt(app, patient_id, dentist_id, starts, status="agendado",
              procedure="Limpeza"):
    with app.app_context():
        db = app.extensions["db"]
        a = Appointment(patient_id=patient_id, dentist_id=dentist_id,
                        starts_at=starts, duration_min=30,
                        procedure=procedure, status=status)
        db.add(a)
        db.commit()
        aid = a.id
        db.remove()
    return aid


def query(app, model, **filters):
    with app.app_context():
        db = app.extensions["db"]
        rows = db.scalars(select(model).filter_by(**filters)
                          .order_by(model.id)).all()
        for r in rows:
            db.expunge(r)
        db.remove()
    return rows


def get_one(app, model, oid):
    with app.app_context():
        db = app.extensions["db"]
        obj = db.get(model, oid)
        if obj:
            db.expunge(obj)
        db.remove()
    return obj


def future(days=2, hour=10):
    return (datetime.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0)


def past(days=2, hour=10):
    return (datetime.now() - timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0)


def post_qr(client, text, phone, msg_id):
    return client.post("/webhooks/whatsapp-qr", json={
        "id": msg_id, "from": phone, "name": "Paciente", "text": text,
        "kind": "text"}, headers={"X-Gateway-Token": GW_TOKEN})


# ---------------- funil ----------------

def test_funil_mover_etapa_motivo_perda_e_status_legado(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    pid = seed_patient(app)
    bid = seed_budget(app, pid, cents=150000)
    page = client.get("/crm/funil").get_data(as_text=True)
    assert "Novo" in page and "R$ 1.500,00" in page  # total da etapa

    # Perdido sem motivo: barrado, etapa não muda.
    client.post(f"/crm/orcamentos/{bid}/etapa", data={
        "csrf": csrf(client, "/crm/funil"), "stage": "perdido"})
    assert get_one(app, Budget, bid).funnel_stage == "novo"

    client.post(f"/crm/orcamentos/{bid}/etapa", data={
        "csrf": csrf(client, "/crm/funil"), "stage": "negociacao"})
    b = get_one(app, Budget, bid)
    assert (b.funnel_stage, b.status) == ("negociacao", "apresentado")

    client.post(f"/crm/orcamentos/{bid}/etapa", data={
        "csrf": csrf(client, "/crm/funil"), "stage": "perdido",
        "lost_reason": "preco", "lost_reason_text": "achou caro"})
    b = get_one(app, Budget, bid)
    assert (b.funnel_stage, b.status, b.lost_reason) == (
        "perdido", "recusado", "preco")
    assert b.lost_reason_text == "achou caro"
    events = query(app, BudgetStageEvent, budget_id=bid)
    assert [e.to_stage for e in events] == ["negociacao", "perdido"]

    # Status legado (tela do orçamento) sincroniza a etapa.
    client.post(f"/orcamentos/{bid}/status", data={
        "csrf": csrf(client, f"/orcamentos/{bid}"), "status": "aprovado"})
    b = get_one(app, Budget, bid)
    assert (b.status, b.funnel_stage, b.lost_reason) == (
        "aprovado", "aprovado", "")


def test_funil_orcamento_legado_ganha_etapa_na_subida(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    bid = seed_budget(app, pid, stage="perdido")
    with app.app_context():
        db = app.extensions["db"]
        b = db.get(Budget, bid)
        b.funnel_stage = ""          # como era antes do Bloco 4
        b.stage_changed_at = None
        db.commit()
        db.remove()
    app2 = create_app(f"sqlite:///{tmp_path}/teste.db")  # nova subida
    assert get_one(app2, Budget, bid).funnel_stage == "perdido"


def test_tarefa_followup_atrasada_e_concluir(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    recepcao = seed_user(app, "recep", "recepcao", "Recepção Teste")
    pid = seed_patient(app)
    bid = seed_budget(app, pid)
    client.post("/crm/tarefas", data={
        "csrf": csrf(client, "/crm/funil"), "title": "Ligar p/ decidir",
        "budget_id": str(bid), "assigned_to": str(recepcao),
        "due_date": (date.today() - timedelta(days=1)).isoformat()})
    task = query(app, CrmTask)[0]
    assert task.patient_id == pid and task.overdue
    page = client.get("/crm/funil").get_data(as_text=True)
    assert "atrasada" in page and "Ligar p/ decidir" in page
    assert "CRM (1)" in page  # alerta no menu
    client.post(f"/crm/tarefas/{task.id}/concluir",
                data={"csrf": csrf(client, "/crm/funil")})
    task = get_one(app, CrmTask, task.id)
    assert task.status == "concluida" and task.completed_at


def test_conversao_por_periodo_dentista_e_origem(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista", "Dra. Ana")
    bob = seed_user(app, "bob", "dentista", "Dr. Bob")
    pid = seed_patient(app)
    # Ana: 2 orçamentos whatsapp, 1 aprovado -> 50%. Bob: 1 balcão perdido.
    seed_budget(app, pid, stage="aprovado", dentist_id=ana,
                origin="whatsapp")
    seed_budget(app, pid, stage="negociacao", dentist_id=ana,
                origin="whatsapp")
    seed_budget(app, pid, stage="perdido", dentist_id=bob, origin="balcao",
                lost_reason="preco")
    # Fora do período filtrado: não entra na conta.
    old = seed_budget(app, pid, stage="aprovado", dentist_id=ana,
                      origin="whatsapp")
    with app.app_context():
        db = app.extensions["db"]
        db.get(Budget, old).created_at = app_module._now() - timedelta(
            days=200)
        db.commit()
        db.remove()
    page = client.get("/crm/funil").get_data(as_text=True)  # padrão 90 dias
    assert "1 de 3" in page and "33%" in page
    assert "Dra. Ana" in page and "1/2" in page and "50%" in page
    assert "WhatsApp" in page and "Balcão/presencial" in page


def test_alerta_orcamento_parado(tmp_path):
    app = make_app(tmp_path, CRM_STALE_BUDGET_DAYS="7")
    client = app.test_client()
    login(client)
    pid = seed_patient(app)
    seed_budget(app, pid, stage="contatado",
                stage_changed_at=app_module._now() - timedelta(days=10))
    seed_budget(app, pid, stage="contatado")  # recente: sem alerta
    page = client.get("/crm/funil").get_data(as_text=True)
    assert "1 orçamento(s) parado(s)" in page
    assert "10 dia(s) na etapa" in page
    crm = client.get("/crm").get_data(as_text=True)
    assert "parado(s) há mais de 7" in crm


# ---------------- recall / segmentos ----------------

def test_segmentos_calculados(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    # última visita há 8 meses, sem futura -> entra
    p1 = seed_patient(app, "Antiga Visita", "41999990001")
    seed_appt(app, p1, ana, past(days=240), status="atendido")
    # visita recente -> fora
    p2 = seed_patient(app, "Visita Recente", "41999990002")
    seed_appt(app, p2, ana, past(days=20), status="atendido")
    # antiga mas com consulta futura -> fora do recall
    p3 = seed_patient(app, "Ja Agendou", "41999990003")
    seed_appt(app, p3, ana, past(days=240), status="atendido")
    seed_appt(app, p3, ana, future(days=3))
    # orçamento aprovado sem agendar
    p4 = seed_patient(app, "Aprovado Sem Agenda", "41999990004")
    seed_budget(app, p4, stage="aprovado")
    # orçamento parado
    p5 = seed_patient(app, "Orcamento Parado", "41999990005")
    seed_budget(app, p5, stage="negociacao",
                stage_changed_at=app_module._now() - timedelta(days=15))
    # faltou recente sem remarcar
    p6 = seed_patient(app, "Faltou Recente", "41999990006")
    seed_appt(app, p6, ana, past(days=3), status="faltou")
    # faltou mas voltou depois -> fora
    p7 = seed_patient(app, "Faltou E Voltou", "41999990007")
    seed_appt(app, p7, ana, past(days=5), status="faltou")
    seed_appt(app, p7, ana, past(days=1), status="atendido")
    # aniversário amanhã
    tomorrow = date.today() + timedelta(days=1)
    seed_patient(app, "Aniversariante", "41999990008",
                 birth_date=date(1990, tomorrow.month, tomorrow.day))
    page = client.get("/crm").get_data(as_text=True)
    for name in ("Antiga Visita", "Aprovado Sem Agenda", "Orcamento Parado",
                 "Faltou Recente", "Aniversariante"):
        assert name in page, name
    for name in ("Visita Recente", "Ja Agendou", "Faltou E Voltou"):
        assert name not in page, name


def _campaign(client, segment="ultima_visita", limit="50", message=None):
    return client.post("/crm/campanhas", data={
        "csrf": csrf(client, "/crm"), "segment": segment,
        "name": "Recall teste", "send_limit": limit,
        "message_template": message or "Olá, {nome}! Aqui é da {clinica}. "
        "Quer agendar uma revisão? Responda PARAR para sair."})


def test_campanha_simulada_bloqueia_sem_consentimento_e_optout(tmp_path):
    app = make_app(tmp_path)  # sem credencial: simulado
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    ok = seed_patient(app, "Pode Receber", "41999990001", consent=True)
    sem = seed_patient(app, "Sem Consentimento", "41999990002",
                       consent=False)
    opt = seed_patient(app, "Pediu Optout", "41999990003", consent=True)
    for pid in (ok, sem, opt):
        seed_appt(app, pid, ana, past(days=240), status="atendido")
    with app.app_context():
        db = app.extensions["db"]
        db.add(WaConversation(phone="5541999990003", patient_id=opt,
                              opt_out=True))
        db.commit()
        db.remove()
    _campaign(client)
    recs = {r.patient_id: r for r in query(app, RecallRecipient)}
    assert recs[ok].status == "simulado" and recs[ok].sent_at
    assert recs[sem].status == "bloqueado"
    assert "consentimento" in recs[sem].blocked_reason
    assert recs[opt].status == "bloqueado"
    assert "opt-out" in recs[opt].blocked_reason
    # Só uma mensagem registrada (a simulada); nada p/ bloqueados.
    msgs = query(app, WaMessage)
    assert len(msgs) == 1 and msgs[0].status == "simulada"
    assert "Pode" in msgs[0].body  # {nome} substituído
    page = client.get("/crm").get_data(as_text=True)
    assert "Bloqueadas" in page


def test_campanha_limite_e_guardrail_preco(tmp_path):
    app = make_app(tmp_path, CRM_CAMPAIGN_MAX="2")
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    for i in range(3):
        pid = seed_patient(app, f"Paciente {i}", f"4199999000{i}")
        seed_appt(app, pid, ana, past(days=240), status="atendido")
    # Preço fechado na mensagem: campanha não sai.
    _campaign(client, message="Olá {nome}, limpeza por R$ 99!")
    assert query(app, RecallCampaign) == []
    _campaign(client, limit="50")  # teto do env manda: 2
    assert len(query(app, RecallRecipient)) == 2


def test_campanha_cloud_fora_da_janela_exige_template(tmp_path):
    app = make_app(tmp_path)
    calls = []

    def transport(url, headers, payload):
        calls.append(payload)
        return {"messages": [{"id": "wamid.1"}]}

    app.extensions["whatsapp_sender"] = WhatsAppSender(
        token="token-teste", phone_number_id="123", transport=transport)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    pid = seed_patient(app, "Fora Janela", "41999990001")
    seed_appt(app, pid, ana, past(days=240), status="atendido")
    _campaign(client)
    rec = query(app, RecallRecipient)[0]
    assert rec.status == "bloqueado" and "janela de 24h" in rec.blocked_reason
    assert calls == []  # nada saiu para a Meta
    # Com template aprovado configurado, sai como template.
    app.config["WHATSAPP_TEMPLATE_RECALL"] = "recall_revisao"
    _campaign(client)
    rec2 = query(app, RecallRecipient)[1]
    assert rec2.status == "enviado"
    assert calls[0]["type"] == "template"
    assert calls[0]["template"]["name"] == "recall_revisao"


def test_campanha_respondeu_agendou_converteu(tmp_path):
    app, sent = make_qr_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista", "Dra. Ana")
    pid = seed_patient(app, "Maria Silva", "41999990000")
    seed_appt(app, pid, ana, past(days=240), status="atendido")
    _campaign(client)
    rec = query(app, RecallRecipient)[0]
    assert rec.status == "enviado" and len(sent) == 1
    # Paciente responde no WhatsApp.
    post_qr(client, "Oi, quero agendar uma revisão", "5541999990000", "r1")
    assert get_one(app, RecallRecipient, rec.id).status == "respondeu"
    # Recepção agenda -> agendou.
    client.post("/agenda/novo", data={
        "csrf": csrf(client, "/agenda"), "patient_id": str(pid),
        "dentist_id": str(ana),
        "starts_at": future(days=2).strftime("%Y-%m-%dT%H:%M"),
        "duration_min": "30", "procedure": "Revisão"})
    rec = get_one(app, RecallRecipient, rec.id)
    assert rec.status == "agendou" and rec.appointment_id
    # Orçamento aprovado -> converteu.
    bid = seed_budget(app, pid, stage="negociacao")
    client.post(f"/crm/orcamentos/{bid}/etapa", data={
        "csrf": csrf(client, "/crm/funil"), "stage": "aprovado"})
    rec = get_one(app, RecallRecipient, rec.id)
    assert rec.status == "converteu" and rec.converted_budget_id == bid
    page = client.get(f"/crm/campanhas/{rec.campaign_id}").get_data(
        as_text=True)
    assert "100%" in page  # resposta e agendamento


# ---------------- lista de espera ----------------

def _waitlist(client, patient_id, **extra):
    data = {"csrf": csrf(client, "/crm/lista-espera"),
            "patient_id": str(patient_id), "procedure": "Limpeza",
            "priority": "normal", "preferred_period": "qualquer",
            "consent_confirmed": "1"}
    data.update(extra)
    return client.post("/crm/lista-espera/nova", data=data)


def test_lista_espera_oferta_por_cancelamento_e_aceite_whatsapp(tmp_path):
    app, sent = make_qr_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista", "Dra. Ana")
    cancela = seed_patient(app, "Quem Cancela", "41999990001")
    espera = seed_patient(app, "Quem Espera", "41999990002")
    appt_id = seed_appt(app, cancela, ana, future(days=2, hour=10))
    _waitlist(client, espera, dentist_id=str(ana))
    # Cancela na agenda: oferece encaixe a quem espera.
    client.post(f"/agenda/{appt_id}/status", data={
        "csrf": csrf(client, "/agenda"), "status": "cancelado"})
    offer = query(app, WaitlistOffer)[0]
    assert offer.status == "pendente" and offer.send_status == "enviada"
    assert offer.source_appointment_id == appt_id
    assert any("ACEITAR ENCAIXE" in p["text"] for p in sent)
    # Paciente aceita pelo WhatsApp: cria agendamento e sai da lista.
    post_qr(client, "ACEITAR ENCAIXE", "5541999990002", "e1")
    offer = get_one(app, WaitlistOffer, offer.id)
    assert offer.status == "aceita" and offer.created_appointment_id
    new_appt = get_one(app, Appointment, offer.created_appointment_id)
    assert new_appt.patient_id == espera and new_appt.status == "confirmado"
    assert new_appt.starts_at == future(days=2, hour=10)
    entry = query(app, WaitlistEntry)[0]
    assert entry.status == "agendado"


def test_lista_espera_cancelamento_via_whatsapp_oferece(tmp_path):
    app, sent = make_qr_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista", "Dra. Ana")
    cancela = seed_patient(app, "Quem Cancela", "41999990001")
    espera = seed_patient(app, "Quem Espera", "41999990002")
    seed_appt(app, cancela, ana, future(days=1, hour=9))
    _waitlist(client, espera)
    post_qr(client, "Preciso cancelar minha consulta", "5541999990001", "c1")
    offers = query(app, WaitlistOffer)
    assert len(offers) == 1 and offers[0].status == "pendente"
    assert any(p["to"] == "5541999990002" for p in sent)


def test_lista_espera_compatibilidade_e_prioridade(tmp_path):
    app = make_app(tmp_path, CRM_WAITLIST_OFFER_LIMIT="1")
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    bob = seed_user(app, "bob", "dentista")
    cancela = seed_patient(app, "Quem Cancela", "41999990001")
    errado = seed_patient(app, "Dentista Errado", "41999990002")
    certo = seed_patient(app, "Compativel", "41999990003")
    appt_id = seed_appt(app, cancela, ana, future(days=2, hour=10))
    # Prioridade urgente, mas quer outro dentista e só à tarde: fora.
    _waitlist(client, errado, dentist_id=str(bob), priority="urgente",
              preferred_period="tarde")
    _waitlist(client, certo, dentist_id=str(ana), priority="baixa")
    client.post(f"/agenda/{appt_id}/status", data={
        "csrf": csrf(client, "/agenda"), "status": "cancelado"})
    offers = query(app, WaitlistOffer)
    assert len(offers) == 1
    assert get_one(app, WaitlistEntry, offers[0].entry_id).patient_id == certo


def test_lista_espera_expiracao_e_aceite_manual_e_recusa(tmp_path):
    app = make_app(tmp_path)  # simulado
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    p1 = seed_patient(app, "Espera Um", "41999990001")
    p2 = seed_patient(app, "Espera Dois", "41999990002")
    _waitlist(client, p1, dentist_id=str(ana))
    _waitlist(client, p2, dentist_id=str(ana))
    entries = query(app, WaitlistEntry)
    # Oferta manual p/ o primeiro, depois força o vencimento.
    client.post(f"/crm/lista-espera/{entries[0].id}/ofertar", data={
        "csrf": csrf(client, "/crm/lista-espera"),
        "starts_at": future(days=1).strftime("%Y-%m-%dT%H:%M"),
        "dentist_id": str(ana), "duration_min": "30"})
    offer = query(app, WaitlistOffer)[0]
    assert offer.send_status == "simulada"
    with app.app_context():
        db = app.extensions["db"]
        db.get(WaitlistOffer, offer.id).expires_at = (
            app_module._now() - timedelta(hours=1))
        db.commit()
        db.remove()
    client.get("/crm/lista-espera")  # expira ao abrir
    assert get_one(app, WaitlistOffer, offer.id).status == "expirada"
    assert get_one(app, WaitlistEntry, entries[0].id).status == "aguardando"
    # Aceitar oferta expirada não cria agendamento.
    client.post(f"/crm/ofertas/{offer.id}/aceitar",
                data={"csrf": csrf(client, "/crm/lista-espera")})
    assert query(app, Appointment) == []
    # Segundo: recusa manual volta p/ aguardando; nova oferta + aceite
    # manual da recepção cria o agendamento.
    client.post(f"/crm/lista-espera/{entries[1].id}/ofertar", data={
        "csrf": csrf(client, "/crm/lista-espera"),
        "starts_at": future(days=1).strftime("%Y-%m-%dT%H:%M"),
        "dentist_id": str(ana), "duration_min": "30"})
    offer2 = query(app, WaitlistOffer)[1]
    client.post(f"/crm/ofertas/{offer2.id}/recusar",
                data={"csrf": csrf(client, "/crm/lista-espera")})
    assert get_one(app, WaitlistEntry, entries[1].id).status == "aguardando"
    client.post(f"/crm/lista-espera/{entries[1].id}/ofertar", data={
        "csrf": csrf(client, "/crm/lista-espera"),
        "starts_at": future(days=1).strftime("%Y-%m-%dT%H:%M"),
        "dentist_id": str(ana), "duration_min": "30"})
    offer3 = query(app, WaitlistOffer)[2]
    client.post(f"/crm/ofertas/{offer3.id}/aceitar",
                data={"csrf": csrf(client, "/crm/lista-espera")})
    assert get_one(app, WaitlistOffer, offer3.id).status == "aceita"
    assert len(query(app, Appointment)) == 1
    assert get_one(app, WaitlistEntry, entries[1].id).status == "agendado"


def test_lista_espera_sem_consentimento_bloqueia_envio(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    cancela = seed_patient(app, "Quem Cancela", "41999990001")
    espera = seed_patient(app, "Sem Consentimento Encaixe", "41999990002")
    appt_id = seed_appt(app, cancela, ana, future(days=2))
    _waitlist(client, espera, consent_confirmed="")  # não confirmou
    client.post(f"/agenda/{appt_id}/status", data={
        "csrf": csrf(client, "/agenda"), "status": "cancelado"})
    offer = query(app, WaitlistOffer)[0]
    assert offer.send_status == "bloqueada"
    assert "consentimento" in offer.send_detail or \
        "confirmação" in offer.send_detail
    assert query(app, WaMessage) == []  # nada foi enviado


# ---------------- perfis / auditoria / exportação ----------------

def test_perfis_crm(tmp_path):
    app = make_app(tmp_path)
    ana = seed_user(app, "ana", "dentista", "Dra. Ana")
    bob = seed_user(app, "bob", "dentista", "Dr. Bob")
    seed_user(app, "recep", "recepcao")
    seed_user(app, "fin", "financeiro")
    pid = seed_patient(app)
    meu = seed_budget(app, pid, dentist_id=ana)
    seed_budget(app, pid, dentist_id=bob)
    seed_budget(app, pid)  # sem dentista: dentista não vê

    client = app.test_client()
    login(client, "ana", "senha-teste-123")
    page = client.get("/crm/funil").get_data(as_text=True)
    assert f"#{meu}" in page and page.count("Maria Silva") == 1
    assert client.get("/crm").status_code == 403
    assert client.get("/crm/lista-espera").status_code == 403
    r = client.post(f"/crm/orcamentos/{meu}/etapa", data={
        "csrf": csrf(client, "/crm/funil"), "stage": "aprovado"})
    assert r.status_code == 403

    client2 = app.test_client()
    login(client2, "fin", "senha-teste-123")
    assert client2.get("/crm").status_code == 403
    assert client2.get("/crm/funil").status_code == 403
    assert client2.get("/crm/lista-espera").status_code == 403

    client3 = app.test_client()
    login(client3, "recep", "senha-teste-123")
    assert client3.get("/crm").status_code == 200
    assert client3.get("/crm/funil").status_code == 200
    assert client3.get("/crm/lista-espera").status_code == 200


def test_auditoria_e_exportacao_crm(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    ana = seed_user(app, "ana", "dentista")
    pid = seed_patient(app)
    seed_appt(app, pid, ana, past(days=240), status="atendido")
    bid = seed_budget(app, pid)
    client.post(f"/crm/orcamentos/{bid}/etapa", data={
        "csrf": csrf(client, "/crm/funil"), "stage": "contatado"})
    _campaign(client)
    _waitlist(client, pid)
    actions = [a.action for a in query(app, AuditLog)]
    assert "funil orçamento contatado" in actions
    assert "enviar campanha recall" in actions
    assert "entrar lista de espera" in actions
    r = client.get("/exportar")
    assert r.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    names = zf.namelist()
    for name in ("crm_orcamento_etapas.csv", "crm_tarefas.csv",
                 "crm_campanhas_recall.csv",
                 "crm_campanha_destinatarios.csv", "crm_lista_espera.csv",
                 "crm_ofertas_encaixe.csv"):
        assert name in names, name
    budgets_csv = zf.read("orcamentos.csv").decode("utf-8-sig")
    assert "etapa_funil" in budgets_csv and "contatado" in budgets_csv


def test_oportunidade_whatsapp_aparece_no_funil(tmp_path):
    from app import WaOpportunity
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    pid = seed_patient(app)
    with app.app_context():
        db = app.extensions["db"]
        conv = WaConversation(phone="5541999990000", patient_id=pid)
        db.add(conv)
        db.flush()
        db.add(WaOpportunity(
            conversation_id=conv.id, patient_id=pid,
            interest="implante molar", status="aguardando_avaliacao",
            follow_up_date=date.today() - timedelta(days=1)))
        db.commit()
        db.remove()
    page = client.get("/crm/funil").get_data(as_text=True)
    assert "Oportunidades do WhatsApp" in page
    assert "implante molar" in page
