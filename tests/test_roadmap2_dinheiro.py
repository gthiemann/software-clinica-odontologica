"""Bloco 2 do roadmap: Pix (manual BR Code + provedor/webhook),
conciliação OFX/CSV, NFS-e (fila/manual/provedor) e assinatura
eletrônica (aceite interno + provedor externo).

Nenhum teste chama rede: o cliente HTTP genérico
(app.provider_http_json) é substituído por monkeypatch.

Rodar:  python -m pytest tests/test_roadmap2_dinheiro.py -q
"""
import hashlib
import hmac
import io
import json
import os
import re
import sys
import zipfile
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

import app as app_module  # noqa: E402
from app import (AuditLog, BankStatementEntry, Budget, BudgetItem,  # noqa: E402
                 NfseInvoice, Patient, Payment, PixCharge,
                 SignableDocument, User, create_app, crc16_ccitt,
                 fmt_money,
                 parse_csv_statement, parse_ofx, pix_brcode_payload,
                 valid_cpf)
from sqlalchemy import func, select  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

CPF_VALIDO = "529.982.247-25"


def make_app(tmp_path, **config):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    # Determinístico: ignora env de integração que possa existir.
    for key in ("PIX_KEY", "PIX_PROVIDER", "PIX_API_URL", "PIX_API_TOKEN",
                "PIX_WEBHOOK_SECRET", "NFSE_PROVIDER", "NFSE_API_URL",
                "NFSE_API_TOKEN", "SIGNATURE_PROVIDER",
                "SIGNATURE_API_URL", "SIGNATURE_API_TOKEN"):
        app.config[key] = ""
    app.config.update(config)
    return app


def csrf(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={
        "csrf": csrf(client, "/login"), "username": username,
        "password": password})


def seed(app, patient_name="Maria Silva", budget_cents=25000):
    """Paciente + orçamento; devolve (patient_id, budget_id)."""
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name=patient_name, cpf=CPF_VALIDO,
                          email="maria@exemplo.com")
        db.add(patient)
        db.flush()
        budget = Budget(patient_id=patient.id, status="aprovado", items=[
            BudgetItem(description="Restauração", tooth="16", qty=1,
                       unit_cents=budget_cents)])
        db.add(budget)
        db.commit()
        ids = (patient.id, budget.id)
        db.remove()
    return ids


def query(app, stmt):
    with app.app_context():
        db = app.extensions["db"]
        result = db.scalars(stmt).all()
        db.remove()
        return result


def count(app, model):
    with app.app_context():
        db = app.extensions["db"]
        total = db.scalar(select(func.count(model.id))) or 0
        db.remove()
        return total


def criar_cobranca_manual(client, patient_id, budget_id, amount="250,00"):
    r = client.post("/pix/nova", data={
        "csrf": csrf(client, "/pix"), "patient_id": patient_id,
        "budget_id": budget_id, "amount": amount,
        "due_date": (date.today() + timedelta(days=7)).isoformat(),
        "description": "Restauração dente 16"})
    assert r.status_code == 302
    return int(re.search(r"/pix/(\d+)", r.headers["Location"]).group(1))


# ---------------- BR Code / CRC ----------------
def test_brcode_crc_vetor_conhecido_e_estrutura():
    # Vetor de conferência do CRC-16/CCITT-FALSE.
    assert crc16_ccitt("123456789") == "29B1"
    payload = pix_brcode_payload(
        "clinica@exemplo.com", "Loddi Odontologia", "Paranaguá",
        25000, "LODDI123ABC", "Restauração")
    # CRC final confere com o restante do payload.
    assert payload[-4:] == crc16_ccitt(payload[:-4])
    assert payload.startswith("000201010212")
    assert "0014br.gov.bcb.pix" in payload
    assert "clinica@exemplo.com" in payload
    assert "5303986" in payload          # BRL
    assert "5406250.00" in payload       # valor
    assert "5802BR" in payload
    assert "5917LODDI ODONTOLOGIA" in payload  # sem acento, <=25
    assert "6009PARANAGUA" in payload          # sem acento, <=15
    assert "LODDI123ABC" in payload            # txid
    assert payload[-8:-4] == "6304"
    with pytest.raises(ValueError):
        pix_brcode_payload("", "X", "Y", 100, "T1")


# ---------------- Pix manual ----------------
def test_pix_manual_cobranca_baixa_manual_idempotente(tmp_path):
    app = make_app(tmp_path, PIX_KEY="clinica@exemplo.com",
                   PIX_MERCHANT_NAME="Loddi Odontologia",
                   PIX_MERCHANT_CITY="Paranaguá")
    patient_id, budget_id = seed(app)
    c = app.test_client()
    assert login(c).status_code == 302
    charge_id = criar_cobranca_manual(c, patient_id, budget_id)

    html = c.get(f"/pix/{charge_id}").get_data(as_text=True)
    assert "<svg" in html                      # QR
    assert "br.gov.bcb.pix" in html            # copia e cola
    assert "R$ 250,00" in html
    charge = query(app, select(PixCharge))[0]
    assert charge.status == "pendente" and charge.provider == "manual"

    # Página compartilhável pública (sem login) mostra QR/valor.
    public = app.test_client().get(f"/cobranca/{charge.txid}")
    assert public.status_code == 200
    assert "R$ 250,00" in public.get_data(as_text=True)

    # Baixa manual cria 1 pagamento; repetir não duplica.
    for _ in range(2):
        r = c.post(f"/pix/{charge_id}/confirmar",
                   data={"csrf": csrf(c, f"/pix/{charge_id}")})
        assert r.status_code == 302
    assert count(app, Payment) == 1
    charge = query(app, select(PixCharge))[0]
    assert charge.status == "paga" and charge.payment_id
    payments = query(app, select(Payment))
    assert payments[0].amount_cents == 25000
    assert payments[0].budget_id == budget_id
    actions = [a.action for a in query(app, select(AuditLog))]
    assert "criar cobrança pix" in actions
    assert actions.count("baixar cobrança pix") == 1


def test_pix_sem_configuracao_nao_cria_cobranca(tmp_path):
    app = make_app(tmp_path)
    patient_id, budget_id = seed(app)
    c = app.test_client()
    login(c)
    r = c.post("/pix/nova", data={
        "csrf": csrf(c, "/pix"), "patient_id": patient_id,
        "budget_id": budget_id, "amount": "10,00"})
    assert r.status_code == 302
    assert count(app, PixCharge) == 0
    assert "Pix não configurado" in c.get("/pix").get_data(as_text=True)


# ---------------- Pix webhook ----------------
def test_pix_webhook_fail_closed_segredo_e_idempotencia(tmp_path):
    app = make_app(tmp_path, PIX_KEY="clinica@exemplo.com")
    patient_id, budget_id = seed(app)
    c = app.test_client()
    login(c)
    charge_id = criar_cobranca_manual(c, patient_id, budget_id)
    charge = query(app, select(PixCharge))[0]
    body = json.dumps({"txid": charge.txid, "status": "paid",
                       "amount_cents": 25000,
                       "endToEndId": "E123456789"}).encode()

    # Sem segredo configurado: desligado (503), nada baixa.
    r = c.post("/webhooks/pix", data=body,
               content_type="application/json")
    assert r.status_code == 503
    assert count(app, Payment) == 0

    app.config["PIX_WEBHOOK_SECRET"] = "segredo-webhook-teste"
    # Segredo errado: 403.
    r = c.post("/webhooks/pix", data=body,
               content_type="application/json",
               headers={"X-Webhook-Secret": "errado"})
    assert r.status_code == 403
    assert count(app, Payment) == 0

    # Segredo certo: baixa uma vez; replay é idempotente.
    for _ in range(2):
        r = c.post("/webhooks/pix", data=body,
                   content_type="application/json",
                   headers={"X-Webhook-Secret": "segredo-webhook-teste"})
        assert r.status_code == 200
    assert r.get_json()["ja_estava_paga"] is True
    assert count(app, Payment) == 1
    charge = query(app, select(PixCharge))[0]
    assert charge.status == "paga"
    assert charge.end_to_end_id == "E123456789"

    # Valor divergente em outra cobrança: 409 e não baixa.
    charge2_id = criar_cobranca_manual(c, patient_id, budget_id, "100,00")
    charge2 = query(app, select(PixCharge).where(
        PixCharge.id == charge2_id))[0]
    body2 = json.dumps({"txid": charge2.txid, "status": "paid",
                        "amount_cents": 9999}).encode()
    signature = "sha256=" + hmac.new(
        b"segredo-webhook-teste", body2, hashlib.sha256).hexdigest()
    r = c.post("/webhooks/pix", data=body2,
               content_type="application/json",
               headers={"X-Signature": signature})
    assert r.status_code == 409
    assert count(app, Payment) == 1
    # Assinatura HMAC correta com valor certo baixa.
    body3 = json.dumps({"txid": charge2.txid, "status": "CONCLUIDA",
                        "amount": 100.00}).encode()
    signature = "sha256=" + hmac.new(
        b"segredo-webhook-teste", body3, hashlib.sha256).hexdigest()
    r = c.post("/webhooks/pix", data=body3,
               content_type="application/json",
               headers={"X-Signature": signature})
    assert r.status_code == 200 and r.get_json()["baixada"] is True
    assert count(app, Payment) == 2


# ---------------- Pix provedor (mock) ----------------
def test_pix_provedor_mock_criar_consultar_e_retry(tmp_path, monkeypatch):
    app = make_app(tmp_path, PIX_PROVIDER="provedor-teste",
                   PIX_API_URL="https://pix.exemplo.com/v1",
                   PIX_API_TOKEN="token-teste")
    patient_id, budget_id = seed(app)
    calls = []

    def fake_http(method, url, token, payload=None, timeout=15):
        calls.append((method, url, token, payload))
        if method == "POST" and url.endswith("/charges"):
            if payload["amount_cents"] == 99900:
                return 500, {"erro": "indisponível"}
            return 201, {"id": "ch_123", "status": "pending",
                         "payload": "000201pix-provedor"}
        if method == "GET":
            return 200, {"id": "ch_123", "status": "paid",
                         "endToEndId": "E999"}
        raise AssertionError(url)

    monkeypatch.setattr(app_module, "provider_http_json", fake_http)
    c = app.test_client()
    login(c)
    charge_id = criar_cobranca_manual(c, patient_id, budget_id)
    charge = query(app, select(PixCharge))[0]
    assert charge.provider == "provedor-teste"
    assert charge.provider_charge_id == "ch_123"
    assert charge.payload == "000201pix-provedor"
    assert calls[0][2] == "token-teste"
    assert calls[0][3]["webhook_url"].endswith("/webhooks/pix")

    # Consulta ao provedor confirma e baixa (idempotente no replay).
    for _ in range(2):
        r = c.post(f"/pix/{charge_id}/consultar",
                   data={"csrf": csrf(c, f"/pix/{charge_id}")})
        assert r.status_code == 302
    assert count(app, Payment) == 1

    # Falha do provedor: cobrança fica em erro e o retry regenera.
    bad_id = criar_cobranca_manual(c, patient_id, budget_id, "999,00")
    bad = query(app, select(PixCharge).where(PixCharge.id == bad_id))[0]
    assert bad.status == "erro" and "500" in bad.provider_error
    monkeypatch.setattr(
        app_module, "provider_http_json",
        lambda *a, **k: (201, {"id": "ch_999", "status": "pending",
                               "payload": "000201retry"}))
    r = c.post(f"/pix/{bad_id}/reenviar",
               data={"csrf": csrf(c, f"/pix/{bad_id}")})
    assert r.status_code == 302
    bad = query(app, select(PixCharge).where(PixCharge.id == bad_id))[0]
    assert bad.status == "pendente" and bad.payload == "000201retry"


# ---------------- conciliação ----------------
OFX = """OFXHEADER:100
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261220<TRNAMT>250.00<FITID>abc1
<NAME>PIX RECEBIDO MARIA SILVA<MEMO>Restauracao</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261220<TRNAMT>-80.50<FITID>abc2
<NAME>TARIFA</STMTTRN>
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""

CSV = ("data;descricao;valor;documento\n"
       "20/12/2026;PIX MARIA SILVA;250,00;doc1\n"
       "21/12/2026;Compra material;-120,00 D;doc2\n")


def test_parse_ofx_e_csv():
    entries = parse_ofx(OFX)
    assert len(entries) == 2
    assert entries[0]["amount_cents"] == 25000
    assert entries[0]["external_id"] == "abc1"
    assert entries[0]["posted_at"] == date(2026, 12, 20)
    assert entries[1]["amount_cents"] == -8050
    entries = parse_csv_statement(CSV)
    assert [e["amount_cents"] for e in entries] == [25000, -12000]
    assert entries[0]["external_id"] == "doc1"
    assert parse_csv_statement("lixo sem colunas") == []
    # Débito do extrato é exibido com sinal (fmt_money negativo).
    assert fmt_money(-8050) == "-R$ 80,50"
    assert fmt_money(25000) == "R$ 250,00"


def test_conciliacao_importar_sugerir_confirmar_e_ignorar(tmp_path):
    app = make_app(tmp_path, PIX_KEY="clinica@exemplo.com")
    patient_id, budget_id = seed(app)
    c = app.test_client()
    login(c)
    charge_id = criar_cobranca_manual(c, patient_id, budget_id)

    def upload(name, content):
        return c.post("/conciliacao/importar", data={
            "csrf": csrf(c, "/conciliacao"),
            "arquivo": (io.BytesIO(content.encode()), name)},
            content_type="multipart/form-data")

    assert upload("extrato.ofx", OFX).status_code == 302
    assert count(app, BankStatementEntry) == 2
    # Reimportar o mesmo arquivo não duplica.
    upload("extrato.ofx", OFX)
    assert count(app, BankStatementEntry) == 2

    html = c.get("/conciliacao").get_data(as_text=True)
    assert "Cobrança Pix" in html          # sugestão de casamento
    assert "nome do paciente" in html      # motivo da sugestão
    assert "2</span>pendentes" in html     # relatório

    entries = query(app, select(BankStatementEntry).order_by(
        BankStatementEntry.id))
    credit, debit = entries
    # Confirmar casamento com a cobrança baixa o pagamento.
    r = c.post(f"/conciliacao/{credit.id}/confirmar", data={
        "csrf": csrf(c, "/conciliacao"), "target": f"charge:{charge_id}"})
    assert r.status_code == 302
    assert count(app, Payment) == 1
    entry = query(app, select(BankStatementEntry).where(
        BankStatementEntry.id == credit.id))[0]
    assert entry.status == "conciliado" and entry.matched_payment_id
    charge = query(app, select(PixCharge))[0]
    assert charge.status == "paga"
    # Replay não duplica pagamento.
    c.post(f"/conciliacao/{credit.id}/confirmar", data={
        "csrf": csrf(c, "/conciliacao"), "target": f"charge:{charge_id}"})
    assert count(app, Payment) == 1

    # Débito: ignorar e reabrir.
    c.post(f"/conciliacao/{debit.id}/ignorar",
           data={"csrf": csrf(c, "/conciliacao")})
    entry = query(app, select(BankStatementEntry).where(
        BankStatementEntry.id == debit.id))[0]
    assert entry.status == "ignorado"
    c.post(f"/conciliacao/{debit.id}/reabrir",
           data={"csrf": csrf(c, "/conciliacao")})
    entry = query(app, select(BankStatementEntry).where(
        BankStatementEntry.id == debit.id))[0]
    assert entry.status == "pendente"

    # CSV também importa (e casa com recebimento já registrado).
    upload("extrato.csv", CSV)
    assert count(app, BankStatementEntry) == 4


def test_conciliacao_e_nfse_so_financeiro_admin(tmp_path):
    app = make_app(tmp_path)
    with app.app_context():
        db = app.extensions["db"]
        db.add(User(username="recep", name="Recepção", role="recepcao",
                    password_hash=generate_password_hash(
                        "senha-recep-teste")))
        db.commit()
        db.remove()
    c = app.test_client()
    assert login(c, "recep", "senha-recep-teste").status_code == 302
    assert c.get("/conciliacao").status_code == 403
    assert c.get("/nfse").status_code == 403
    assert c.get("/pix").status_code == 200  # recepção cobra via Pix


# ---------------- NFS-e ----------------
def test_nfse_fila_manual_numero_e_cancelamento(tmp_path):
    app = make_app(tmp_path, NFSE_ISS_PERCENT="2",
                   NFSE_SERVICE_CODE="04.12",
                   NFSE_MUNICIPALITY_CODE="4118204")
    patient_id, budget_id = seed(app)
    with app.app_context():
        db = app.extensions["db"]
        pay = Payment(patient_id=patient_id, budget_id=budget_id,
                      amount_cents=25000, method="Pix",
                      paid_at=date.today())
        db.add(pay)
        db.commit()
        payment_id = pay.id
        db.remove()
    c = app.test_client()
    login(c)
    r = c.post("/nfse/nova", data={
        "csrf": csrf(c, "/nfse"), "patient_id": patient_id,
        "payment_id": payment_id, "amount": "",
        "iss_percent": "2,5"})
    assert r.status_code == 302
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "pendente" and invoice.provider == "manual"
    assert invoice.amount_cents == 25000
    assert invoice.iss_rate_bps == 250 and invoice.iss_cents == 625
    assert invoice.taker_document == re.sub(r"\D", "", CPF_VALIDO)
    assert invoice.service_code == "04.12"

    # Sem provedor: enviar mantém na fila manual (não inventa envio).
    c.post(f"/nfse/{invoice.id}/enviar",
           data={"csrf": csrf(c, "/nfse")})
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "pendente" and invoice.attempts == 0

    # Registro manual autoriza; cancelar depois funciona.
    c.post(f"/nfse/{invoice.id}/manual", data={
        "csrf": csrf(c, "/nfse"), "number": "2026/123",
        "verification_code": "ABC123"})
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "autorizada" and invoice.number == "2026/123"
    c.post(f"/nfse/{invoice.id}/cancelar",
           data={"csrf": csrf(c, "/nfse")})
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "cancelada"


def test_nfse_provedor_mock_enviar_consultar_erro_retry_cancelar(
        tmp_path, monkeypatch):
    app = make_app(tmp_path, NFSE_PROVIDER="agregador-teste",
                   NFSE_API_URL="https://nfse.exemplo.com/v1",
                   NFSE_API_TOKEN="token-nfse", NFSE_ISS_PERCENT="2")
    patient_id, budget_id = seed(app)
    state = {"mode": "enviada"}
    calls = []

    def fake_http(method, url, token, payload=None, timeout=15):
        calls.append((method, url, payload))
        if url.endswith("/cancel"):
            return 200, {"status": "cancelada"}
        if method == "GET":
            return 200, {"id": "nf_1", "status": "autorizada",
                         "number": "987", "verification_code": "XYZ",
                         "pdf_url": "https://exemplo.com/nf.pdf"}
        if state["mode"] == "erro":
            return 422, {"erro": "tomador inválido"}
        return 201, {"id": "nf_1", "status": "enviada"}

    monkeypatch.setattr(app_module, "provider_http_json", fake_http)
    c = app.test_client()
    login(c)
    c.post("/nfse/nova", data={
        "csrf": csrf(c, "/nfse"), "patient_id": patient_id,
        "budget_id": budget_id, "amount": "250,00"})
    invoice = query(app, select(NfseInvoice))[0]

    c.post(f"/nfse/{invoice.id}/enviar", data={"csrf": csrf(c, "/nfse")})
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "enviada" and invoice.provider_id == "nf_1"
    assert invoice.attempts == 1
    sent_payload = calls[0][2]
    assert sent_payload["taker"]["document"] == \
        re.sub(r"\D", "", CPF_VALIDO)
    assert sent_payload["iss_cents"] == 500

    c.post(f"/nfse/{invoice.id}/consultar",
           data={"csrf": csrf(c, "/nfse")})
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "autorizada" and invoice.number == "987"

    c.post(f"/nfse/{invoice.id}/cancelar",
           data={"csrf": csrf(c, "/nfse")})
    invoice = query(app, select(NfseInvoice))[0]
    assert invoice.status == "cancelada"
    assert calls[-1][1].endswith("/invoices/nf_1/cancel")

    # Erro do provedor + retry com sucesso.
    state["mode"] = "erro"
    c.post("/nfse/nova", data={
        "csrf": csrf(c, "/nfse"), "patient_id": patient_id,
        "amount": "100,00"})
    invoice2 = query(app, select(NfseInvoice).order_by(
        NfseInvoice.id.desc()))[0]
    c.post(f"/nfse/{invoice2.id}/enviar", data={"csrf": csrf(c, "/nfse")})
    invoice2 = query(app, select(NfseInvoice).where(
        NfseInvoice.id == invoice2.id))[0]
    assert invoice2.status == "erro"
    assert "tomador inválido" in invoice2.error_message
    state["mode"] = "enviada"
    c.post(f"/nfse/{invoice2.id}/enviar", data={"csrf": csrf(c, "/nfse")})
    invoice2 = query(app, select(NfseInvoice).where(
        NfseInvoice.id == invoice2.id))[0]
    assert invoice2.status == "enviada" and invoice2.attempts == 2


# ---------------- assinatura ----------------
def criar_documento(client, patient_id, kind="termo", budget_id=""):
    r = client.post("/assinaturas/nova", data={
        "csrf": csrf(client, "/assinaturas"), "patient_id": patient_id,
        "kind": kind, "budget_id": budget_id})
    assert r.status_code == 302
    doc_id = int(re.search(r"/assinaturas/(\d+)",
                           r.headers["Location"]).group(1))
    html = client.get(f"/assinaturas/{doc_id}").get_data(as_text=True)
    link = re.search(r'value="([^"]+/assinar/[^"]+)"', html).group(1)
    return doc_id, link, html


def test_assinatura_aceite_hash_reuso_e_cpf(tmp_path):
    assert valid_cpf(CPF_VALIDO) and not valid_cpf("111.111.111-11")
    app = make_app(tmp_path)
    patient_id, budget_id = seed(app)
    c = app.test_client()
    login(c)
    doc_id, link, html = criar_documento(c, patient_id)
    assert "Não é assinatura qualificada ICP-Brasil" in html
    doc = query(app, select(SignableDocument))[0]
    assert doc.content_hash == hashlib.sha256(
        doc.content.encode()).hexdigest()
    # Token em claro não fica no banco (só o hash).
    assert link.rsplit("/", 1)[1] not in doc.token_hash

    public = app.test_client()
    path = "/" + link.split("/", 3)[3]
    page = public.get(path)
    assert page.status_code == 200
    assert doc.content_hash in page.get_data(as_text=True)
    assert "TERMO DE CONSENTIMENTO" in page.get_data(as_text=True)

    # CPF inválido não assina.
    r = public.post(path, data={
        "csrf": csrf(public, path), "signer_name": "Maria Silva",
        "signer_cpf": "111.111.111-11", "aceite": "1"})
    assert "CPF válido" in r.get_data(as_text=True)
    assert query(app, select(SignableDocument))[0].status == "pendente"

    # Aceite válido registra nome/CPF/IP/data.
    public_csrf = csrf(public, path)
    r = public.post(path, data={
        "csrf": public_csrf, "signer_name": "Maria Silva",
        "signer_cpf": CPF_VALIDO, "aceite": "1"},
        headers={"User-Agent": "NavegadorTeste/1.0"})
    assert "Aceite já registrado" in r.get_data(as_text=True)
    doc = query(app, select(SignableDocument))[0]
    assert doc.status == "assinado" and doc.signer_name == "Maria Silva"
    assert doc.signer_cpf == re.sub(r"\D", "", CPF_VALIDO)
    assert doc.signed_at and doc.signed_ip
    assert doc.signed_user_agent == "NavegadorTeste/1.0"

    # Reuso do link é negado (não troca o assinante).
    r = public.post(path, data={
        "csrf": public_csrf, "signer_name": "Outra Pessoa",
        "signer_cpf": CPF_VALIDO, "aceite": "1"})
    assert "uso único" in r.get_data(as_text=True)
    doc = query(app, select(SignableDocument))[0]
    assert doc.signer_name == "Maria Silva"
    actions = [a.action for a in query(app, select(AuditLog))]
    assert "aceite eletrônico registrado" in actions


def test_assinatura_expiracao_novo_link_e_orcamento(tmp_path):
    app = make_app(tmp_path)
    patient_id, budget_id = seed(app)
    c = app.test_client()
    login(c)
    doc_id, link, _ = criar_documento(
        c, patient_id, kind="orcamento", budget_id=budget_id)
    doc = query(app, select(SignableDocument))[0]
    assert "ORÇAMENTO" in doc.content and "R$ 250,00" in doc.content
    path = "/" + link.split("/", 3)[3]

    # Expira: página pública responde 410 e não aceita aceite.
    with app.app_context():
        db = app.extensions["db"]
        stored = db.get(SignableDocument, doc_id)
        from datetime import datetime, timezone
        stored.token_expires_at = datetime.now(
            timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        db.commit()
        db.remove()
    public = app.test_client()
    assert public.get(path).status_code == 410

    # Novo link invalida o antigo e volta a funcionar.
    c.post(f"/assinaturas/{doc_id}/novo-link",
           data={"csrf": csrf(c, f"/assinaturas/{doc_id}")})
    html = c.get(f"/assinaturas/{doc_id}").get_data(as_text=True)
    new_link = re.search(r'value="([^"]+/assinar/[^"]+)"', html).group(1)
    assert new_link != link
    assert public.get(path).status_code == 404
    new_path = "/" + new_link.split("/", 3)[3]
    assert public.get(new_path).status_code == 200


def test_assinatura_provedor_externo_mock_e_fallback(tmp_path,
                                                      monkeypatch):
    app = make_app(tmp_path, SIGNATURE_PROVIDER="assinador-teste",
                   SIGNATURE_API_URL="https://assina.exemplo.com/v1",
                   SIGNATURE_API_TOKEN="token-assina")
    patient_id, _ = seed(app)

    def fake_http(method, url, token, payload=None, timeout=15):
        assert url.endswith("/documents")
        assert payload["content_hash"]
        return 201, {"id": "doc_1",
                     "sign_url": "https://assina.exemplo.com/s/abc"}

    monkeypatch.setattr(app_module, "provider_http_json", fake_http)
    c = app.test_client()
    login(c)
    doc_id, link, html = criar_documento(c, patient_id)
    assert "https://assina.exemplo.com/s/abc" in html
    doc = query(app, select(SignableDocument))[0]
    assert doc.provider == "assinador-teste"
    assert doc.external_url.endswith("/s/abc")

    # Provedor fora do ar: aceite interno continua disponível.
    def failing_http(*args, **kwargs):
        raise RuntimeError("falha ao chamar provedor: timeout")

    monkeypatch.setattr(app_module, "provider_http_json", failing_http)
    doc2_id, link2, html2 = criar_documento(c, patient_id)
    assert "/assinar/" in link2
    doc2 = query(app, select(SignableDocument).where(
        SignableDocument.id == doc2_id))[0]
    assert doc2.status == "pendente" and "timeout" in doc2.provider_error


def test_exportacao_inclui_bloco2_sem_token(tmp_path):
    app = make_app(tmp_path, PIX_KEY="clinica@exemplo.com")
    patient_id, budget_id = seed(app)
    c = app.test_client()
    login(c)
    criar_cobranca_manual(c, patient_id, budget_id)
    doc_id, link, _ = criar_documento(c, patient_id)
    token = link.rsplit("/", 1)[1]
    r = c.get("/exportar")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.data)) as zf:
        names = set(zf.namelist())
        assert {"pix_cobrancas.csv", "conciliacao_extrato.csv",
                "nfse.csv", "assinaturas.csv"} <= names
        everything = b"".join(zf.read(n) for n in names).decode(
            "utf-8-sig")
    assert token not in everything
