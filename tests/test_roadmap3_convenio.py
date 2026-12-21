"""Bloco 3 do roadmap: convênio sem glosa evitável.

Operadoras/tabelas TUSS, elegibilidade e autorização (manual e API
mockada), guia GTO/TISS + XML, validação pré-envio, lote, retorno,
glosa/recurso com prazos e baixa do recebimento no financeiro.

Nenhum teste chama rede: app.provider_http_json é monkeypatch.

Rodar:  python -m pytest tests/test_roadmap3_convenio.py -q
"""
import io
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

import app as app_module  # noqa: E402
from app import (AuditLog, AuthorizationRequest, Budget, BudgetItem,  # noqa: E402
                 EligibilityCheck, InsuranceAppeal, InsuranceBatch,
                 InsuranceGlosa, InsuranceGuide, InsuranceOperator,
                 InsuranceProcedure, Patient, Payment, User,
                 build_tiss_xml, create_app, parse_insurance_return,
                 validate_insurance_guide)
from sqlalchemy import func, select  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

TUSS = "81000030"


def make_app(tmp_path, **config):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    for key in ("INSURANCE_API_URL", "INSURANCE_API_TOKEN",
                "CLINIC_CNPJ", "CLINIC_CNES",
                "INSURANCE_PROVIDER_NAME", "INSURANCE_PROVIDER_CRO",
                "INSURANCE_PROVIDER_CRO_UF",
                "INSURANCE_PROVIDER_CBOS"):
        app.config[key] = ""
    app.config.update(
        CLINIC_CNES="1234567", INSURANCE_PROVIDER_CRO="12345",
        INSURANCE_PROVIDER_CRO_UF="PR",
        INSURANCE_PROVIDER_NAME="Dra. Teste", CLINIC_CNPJ="11222333000181")
    app.config.update(config)
    return app


def csrf(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={
        "csrf": csrf(client, "/login"), "username": username,
        "password": password})


def seed_operator(app, requires_auth=True, submission_days=30,
                  appeal_days=30, value_cents=8000):
    with app.app_context():
        db = app.extensions["db"]
        op = InsuranceOperator(
            name="OdontoTeste", ans_registry="123456",
            provider_code="PREST-01",
            requires_prior_auth=requires_auth,
            auth_deadline_days=30,
            submission_deadline_days=submission_days,
            appeal_deadline_days=appeal_days,
            waiting_period_notes="prótese 180 dias",
            required_documents="radiografia inicial")
        db.add(op)
        db.flush()
        db.add(InsuranceProcedure(
            operator_id=op.id, tuss_code=TUSS,
            description="Consulta odontológica",
            value_cents=value_cents))
        db.commit()
        oid = op.id
        db.remove()
    return oid


def seed_patient(app, operator_id=None, card="987654321",
                 card_expiry=None):
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(
            name="Maria Silva", cpf="52998224725",
            payer_type="convenio", insurer="OdontoTeste",
            insurer_card=card, insurer_operator_id=operator_id,
            insurer_card_expiry=card_expiry
            or date.today() + timedelta(days=365),
            insurer_plan="Essencial")
        db.add(patient)
        db.flush()
        budget = Budget(
            patient_id=patient.id, status="aprovado",
            insurer_operator_id=operator_id,
            items=[BudgetItem(description="Consulta odontológica",
                              tuss_code=TUSS, tooth="", qty=1,
                              unit_cents=8000)])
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


def criar_autorizacao(client, operator_id, patient_id, budget_id=None,
                      status="autorizada", guide_number="GUIA-OP-1",
                      valid_until=None, use_api=False):
    data = {"csrf": csrf(client, "/convenios/autorizacoes"),
            "operator_id": operator_id, "patient_id": patient_id,
            "tuss_code": TUSS, "description": "Consulta",
            "qty": 1, "status": status,
            "guide_number": guide_number,
            "valid_until": (valid_until
                            or date.today() + timedelta(days=30)
                            ).isoformat()}
    if budget_id:
        data["budget_id"] = budget_id
    if use_api:
        data["use_api"] = "1"
    r = client.post("/convenios/autorizacoes/nova", data=data)
    assert r.status_code == 302
    return r


def criar_guia(client, operator_id, patient_id, budget_id=None,
               authorization_id=None, items=None,
               service_date=None):
    data = {"csrf": csrf(client, "/convenios/guias"),
            "operator_id": operator_id, "patient_id": patient_id,
            "service_date": (service_date or date.today()).isoformat()}
    if budget_id:
        data["budget_id"] = budget_id
    if authorization_id:
        data["authorization_id"] = authorization_id
    if items:
        data["item_tuss"] = [i[0] for i in items]
        data["item_description"] = [i[1] for i in items]
        data["item_tooth"] = [i[2] for i in items]
        data["item_face"] = [""] * len(items)
        data["item_qty"] = [str(i[3]) for i in items]
        data["item_value"] = [i[4] for i in items]
    r = client.post("/convenios/guias/nova", data=data)
    assert r.status_code == 302
    return int(re.search(r"/convenios/guias/(\d+)",
                         r.headers["Location"]).group(1))


# ---------------- operadoras / tabela ----------------
def test_crud_operadora_tabela_e_importacao_csv(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    assert login(c).status_code == 302
    r = c.post("/convenios", data={
        "csrf": csrf(c, "/convenios"), "name": "OdontoTeste",
        "ans_registry": "123.456", "provider_code": "PREST-01",
        "requires_prior_auth": "1", "auth_deadline_days": "30",
        "submission_deadline_days": "45", "appeal_deadline_days": "30",
        "waiting_period_notes": "prótese 180 dias",
        "required_documents": "radiografia", "active": "1"})
    assert r.status_code == 302
    oid = int(re.search(r"/convenios/(\d+)",
                        r.headers["Location"]).group(1))
    op = query(app, select(InsuranceOperator))[0]
    assert op.ans_registry == "123456"
    assert op.submission_deadline_days == 45
    # Tabela: criar, duplicado recusado, editar valor.
    c.post(f"/convenios/{oid}/procedimentos", data={
        "csrf": csrf(c, f"/convenios/{oid}"), "tuss_code": TUSS,
        "description": "Consulta odontológica", "value": "80,00"})
    c.post(f"/convenios/{oid}/procedimentos", data={
        "csrf": csrf(c, f"/convenios/{oid}"), "tuss_code": TUSS,
        "description": "duplicado", "value": "10,00"})
    assert count(app, InsuranceProcedure) == 1
    item = query(app, select(InsuranceProcedure))[0]
    assert item.value_cents == 8000
    c.post(f"/convenios/procedimentos/{item.id}/editar", data={
        "csrf": csrf(c, f"/convenios/{oid}"),
        "description": "Consulta odontológica inicial",
        "value": "85,00", "active": "1"})
    item = query(app, select(InsuranceProcedure))[0]
    assert item.value_cents == 8500
    # Importação CSV atualiza existente e cria novo.
    csv_bytes = ("codigo_tuss;descricao;valor\n"
                 f"{TUSS};Consulta odontológica;90,00\n"
                 "85100196;Restauração em resina;150,00\n"
                 ";sem codigo;10,00\n").encode()
    r = c.post(f"/convenios/{oid}/procedimentos/importar", data={
        "csrf": csrf(c, f"/convenios/{oid}"),
        "file": (io.BytesIO(csv_bytes), "tabela.csv")},
        content_type="multipart/form-data")
    assert r.status_code == 302
    items = {i.tuss_code: i for i in
             query(app, select(InsuranceProcedure))}
    assert items[TUSS].value_cents == 9000
    assert items["85100196"].value_cents == 15000
    # Editar operadora (regras/prazos).
    c.post(f"/convenios/{oid}/editar", data={
        "csrf": csrf(c, f"/convenios/{oid}"), "name": "OdontoTeste",
        "ans_registry": "123456", "provider_code": "PREST-02",
        "auth_deadline_days": "60", "submission_deadline_days": "30",
        "appeal_deadline_days": "15", "active": "1"})
    op = query(app, select(InsuranceOperator))[0]
    assert op.provider_code == "PREST-02"
    assert op.requires_prior_auth is False  # checkbox desmarcado
    assert op.appeal_deadline_days == 15
    actions = [a.action for a in query(app, select(AuditLog))]
    assert "criar operadora" in actions
    assert "importar tabela convênio" in actions


def test_paciente_e_orcamento_vinculados_a_operadora(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    c = app.test_client()
    login(c)
    r = c.post("/pacientes/novo", data={
        "csrf": csrf(c, "/pacientes/novo"), "name": "João Souza",
        "payer_type": "convenio", "insurer_operator_id": oid,
        "insurer_card": "111222",
        "insurer_card_expiry": "2027-12-31",
        "insurer_plan": "Premium"})
    assert r.status_code == 302
    patient = query(app, select(Patient))[0]
    assert patient.insurer_operator_id == oid
    assert patient.insurer == "OdontoTeste"  # texto legado sincronizado
    assert patient.insurer_card_expiry == date(2027, 12, 31)
    assert patient.insurer_plan == "Premium"
    # Orçamento com operadora + TUSS no item.
    r = c.post("/orcamentos/novo", data={
        "csrf": csrf(c, "/orcamentos"), "patient_id": patient.id,
        "insurer_operator_id": oid,
        "description": ["Consulta odontológica"],
        "tuss_code": [TUSS], "tooth": [""], "qty": ["1"],
        "unit_value": ["80,00"]})
    assert r.status_code == 302
    budget = query(app, select(Budget))[0]
    assert budget.insurer_operator_id == oid
    assert budget.items[0].tuss_code == TUSS


# ---------------- elegibilidade / autorização ----------------
def test_elegibilidade_e_autorizacao_manuais(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    # Sem API: mesmo pedindo API, fica manual registrado.
    r = c.post("/convenios/elegibilidade", data={
        "csrf": csrf(c, "/convenios/autorizacoes"),
        "operator_id": oid, "patient_id": pid,
        "result": "elegivel", "protocol": "PROT-1",
        "details": "plano ativo", "use_api": "1"})
    assert r.status_code == 302
    check = query(app, select(EligibilityCheck))[0]
    assert check.result == "elegivel"
    assert check.source == "manual"
    assert check.protocol == "PROT-1"
    criar_autorizacao(c, oid, pid, bid)
    auth = query(app, select(AuthorizationRequest))[0]
    assert auth.display_status == "autorizada"
    assert auth.guide_number == "GUIA-OP-1"
    assert auth.source == "manual"
    # Atualização manual do retorno + alerta de vencimento.
    c.post(f"/convenios/autorizacoes/{auth.id}/atualizar", data={
        "csrf": csrf(c, "/convenios/autorizacoes"),
        "status": "autorizada", "guide_number": "GUIA-OP-2",
        "valid_until": (date.today() + timedelta(days=3)).isoformat()})
    auth = query(app, select(AuthorizationRequest))[0]
    assert auth.guide_number == "GUIA-OP-2"
    assert auth.expiring_in(7)
    html = c.get("/convenios/autorizacoes").get_data(as_text=True)
    assert "vencendo/vencidas" in html
    assert "GUIA-OP-2" in html


def test_elegibilidade_e_autorizacao_via_api_mock(tmp_path,
                                                  monkeypatch):
    app = make_app(tmp_path,
                   INSURANCE_API_URL="https://api.exemplo.com/v1",
                   INSURANCE_API_TOKEN="token-de-teste")
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    calls = []

    def fake_http(method, url, token, payload=None, timeout=15):
        calls.append((method, url, token, payload))
        assert token == "token-de-teste"
        if url.endswith("/eligibility"):
            return 200, {"eligible": True, "protocol": "API-EL-1",
                         "details": "ativo"}
        if url.endswith("/authorizations"):
            return 200, {"id": "auth-9", "status": "authorized",
                         "guide_number": "GUIA-API-9",
                         "protocol": "API-AU-1",
                         "valid_until": (date.today()
                                         + timedelta(days=20)
                                         ).isoformat()}
        if url.endswith("/authorizations/auth-9"):
            return 200, {"status": "denied", "protocol": "API-AU-2"}
        return 404, {"erro": "não encontrado"}

    monkeypatch.setattr(app_module, "provider_http_json", fake_http)
    c = app.test_client()
    login(c)
    c.post("/convenios/elegibilidade", data={
        "csrf": csrf(c, "/convenios/autorizacoes"),
        "operator_id": oid, "patient_id": pid, "use_api": "1"})
    check = query(app, select(EligibilityCheck))[0]
    assert (check.result, check.source, check.protocol) == (
        "elegivel", "api", "API-EL-1")
    criar_autorizacao(c, oid, pid, bid, status="solicitada",
                      guide_number="", use_api=True)
    auth = query(app, select(AuthorizationRequest))[0]
    assert auth.status == "autorizada"
    assert auth.guide_number == "GUIA-API-9"
    assert auth.provider_id == "auth-9"
    assert auth.source == "api"
    # Consulta de status pela API.
    c.post(f"/convenios/autorizacoes/{auth.id}/consultar", data={
        "csrf": csrf(c, "/convenios/autorizacoes")})
    auth = query(app, select(AuthorizationRequest))[0]
    assert auth.status == "negada"
    assert calls[0][3]["card_number"] == "987654321"
    # Erro da API fica registrado, sem inventar autorização.
    def fake_erro(method, url, token, payload=None, timeout=15):
        return 500, {"erro": "indisponível"}

    monkeypatch.setattr(app_module, "provider_http_json", fake_erro)
    criar_autorizacao(c, oid, pid, status="solicitada",
                      guide_number="", use_api=True)
    auths = query(app, select(AuthorizationRequest).order_by(
        AuthorizationRequest.id))
    assert auths[-1].status == "erro"
    assert "indisponível" in auths[-1].error_message


# ---------------- guia + XML + validação ----------------
def test_guia_do_orcamento_xml_bem_formado(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    criar_autorizacao(c, oid, pid, bid)
    auth = query(app, select(AuthorizationRequest))[0]
    gid = criar_guia(c, oid, pid, budget_id=bid,
                     authorization_id=auth.id)
    guide = query(app, select(InsuranceGuide))[0]
    assert guide.guide_number == f"GTO-{gid:06d}"
    assert guide.total_cents == 8000
    assert guide.items[0].tuss_code == TUSS
    # Validação ok -> pronta.
    c.post(f"/convenios/guias/{gid}/validar", data={
        "csrf": csrf(c, f"/convenios/guias/{gid}")})
    guide = query(app, select(InsuranceGuide))[0]
    assert guide.status == "pronta"
    # Download XML: bem-formado e com campos obrigatórios.
    r = c.get(f"/convenios/guias/{gid}/xml")
    assert r.status_code == 200
    assert "application/xml" in r.content_type
    root = ET.fromstring(r.data)
    ns = {"ans": "http://www.ans.gov.br/padroes/tiss/schemas"}

    def texto(path):
        node = root.find(path, ns)
        return node.text if node is not None else None

    assert texto(".//ans:tipoTransacao") == "ENVIO_LOTE_GUIAS"
    assert texto(".//ans:registroANS") == "123456"
    assert texto(".//ans:numeroGuiaPrestador") == guide.guide_number
    assert texto(".//ans:numeroGuiaOperadora") == "GUIA-OP-1"
    assert texto(".//ans:numeroCarteira") == "987654321"
    assert texto(".//ans:nomeBeneficiario") == "Maria Silva"
    assert texto(".//ans:codigoPrestadorNaOperadora") == "PREST-01"
    assert texto(".//ans:CNES") == "1234567"
    assert texto(".//ans:numeroConselhoProfissional") == "12345"
    assert texto(".//ans:codigoProcedimento") == TUSS
    assert texto(".//ans:valorTotalGeral") == "80.00"
    assert root.find(".//ans:loteGuias", ns) is not None
    assert root.find(".//ans:guiaOdontologia", ns) is not None
    assert texto(".//ans:epilogo/ans:hash")


def test_validacao_pre_envio_pega_cada_erro(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app, submission_days=30)
    pid, bid = seed_patient(app, oid, card="",
                            card_expiry=date.today()
                            - timedelta(days=1))
    c = app.test_client()
    login(c)
    # Sem autorização, carteirinha ausente+vencida, código fora da
    # tabela, valor divergente e prazo de envio vencido.
    gid = criar_guia(
        c, oid, pid, budget_id=bid,
        items=[("99999999", "Procedimento inventado", "36", 1,
                "10,00"),
               (TUSS, "Consulta", "", 1, "70,00")],
        service_date=date.today() - timedelta(days=60))
    guide = query(app, select(InsuranceGuide))[0]
    with app.app_context():
        db = app.extensions["db"]
        g = db.get(InsuranceGuide, gid)
        table = {TUSS: db.scalars(select(InsuranceProcedure)).first()}
        errors = validate_insurance_guide(
            g, table, provider={"cnes": "1", "cro": "2"})
        db.remove()
    joined = " | ".join(errors)
    assert "Sem autorização prévia" in joined
    assert "Carteirinha ausente" in joined
    assert "Carteirinha vencida" in joined
    assert "fora da tabela" in joined
    assert "Valor divergente" in joined
    assert "Prazo de envio vencido" in joined
    # Tela mostra os erros e validar não marca pronta.
    html = c.get(f"/convenios/guias/{gid}").get_data(as_text=True)
    assert "Validação pré-envio" in html
    c.post(f"/convenios/guias/{gid}/validar", data={
        "csrf": csrf(c, f"/convenios/guias/{gid}")})
    guide = query(app, select(InsuranceGuide))[0]
    assert guide.status == "rascunho"
    # Autorização vencida também barra.
    criar_autorizacao(c, oid, pid, valid_until=date.today()
                      - timedelta(days=1))
    auth = query(app, select(AuthorizationRequest))[0]
    assert auth.display_status == "vencida"
    gid2 = criar_guia(c, oid, pid, authorization_id=auth.id,
                      items=[(TUSS, "Consulta", "", 1, "80,00")])
    html = c.get(f"/convenios/guias/{gid2}").get_data(as_text=True)
    assert "vencida" in html
    # Sem CNES/CRO configurados o XML é barrado na validação.
    (tmp_path / "b").mkdir()
    app2 = make_app(tmp_path / "b", CLINIC_CNES="",
                    INSURANCE_PROVIDER_CRO="")
    oid2 = seed_operator(app2)
    pid2, _bid2 = seed_patient(app2, oid2)
    c2 = app2.test_client()
    login(c2)
    criar_autorizacao(c2, oid2, pid2)
    auth2 = query(app2, select(AuthorizationRequest))[0]
    gid3 = criar_guia(c2, oid2, pid2, authorization_id=auth2.id,
                      items=[(TUSS, "Consulta", "", 1, "80,00")])
    html = c2.get(f"/convenios/guias/{gid3}").get_data(as_text=True)
    assert "CLINIC_CNES" in html
    assert "INSURANCE_PROVIDER_CRO" in html


# ---------------- lote / envio / retorno / baixa ----------------
def _guia_pronta(app, client, oid, pid, bid):
    criar_autorizacao(client, oid, pid, bid)
    auth = query(app, select(AuthorizationRequest)
                 .order_by(AuthorizationRequest.id.desc()))[0]
    gid = criar_guia(client, oid, pid, budget_id=bid,
                     authorization_id=auth.id)
    client.post(f"/convenios/guias/{gid}/validar", data={
        "csrf": csrf(client, f"/convenios/guias/{gid}")})
    return gid


def test_lote_fechamento_envio_retorno_e_baixa(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    gid = _guia_pronta(app, c, oid, pid, bid)
    # Lote com a guia; fechar, XML do lote, enviar com protocolo.
    r = c.post("/convenios/lotes/novo", data={
        "csrf": csrf(c, "/convenios/lotes"), "operator_id": oid,
        "guide_ids": [str(gid)]})
    assert r.status_code == 302
    batch_id = int(re.search(r"/convenios/lotes/(\d+)",
                             r.headers["Location"]).group(1))
    batch = query(app, select(InsuranceBatch))[0]
    assert batch.number.startswith("LOTE-")
    assert batch.total_cents == 8000
    # Enviar antes de fechar é barrado.
    c.post(f"/convenios/lotes/{batch_id}/enviar", data={
        "csrf": csrf(c, f"/convenios/lotes/{batch_id}"),
        "protocol": "X"})
    assert query(app, select(InsuranceBatch))[0].status == "aberto"
    c.post(f"/convenios/lotes/{batch_id}/fechar", data={
        "csrf": csrf(c, f"/convenios/lotes/{batch_id}")})
    assert query(app, select(InsuranceBatch))[0].status == "fechado"
    r = c.get(f"/convenios/lotes/{batch_id}/xml")
    root = ET.fromstring(r.data)
    ns = {"ans": "http://www.ans.gov.br/padroes/tiss/schemas"}
    assert root.find(".//ans:numeroLote", ns).text == batch.number
    c.post(f"/convenios/lotes/{batch_id}/enviar", data={
        "csrf": csrf(c, f"/convenios/lotes/{batch_id}"),
        "protocol": "PROT-ENVIO-1",
        "submitted_at": date.today().isoformat()})
    batch = query(app, select(InsuranceBatch))[0]
    guide = query(app, select(InsuranceGuide))[0]
    assert batch.status == "enviado"
    assert guide.status == "enviada"
    assert guide.protocol == "PROT-ENVIO-1"
    # Retorno CSV: pagamento parcial + glosa do restante.
    retorno = ("guia;status;valor_pago;protocolo;"
               "motivo_glosa_codigo;motivo_glosa;valor_glosa\n"
               f"{guide.guide_number};parcial;60,00;DEM-1;1207;"
               "valor divergente;20,00\n"
               "GTO-999999;paga;10,00;;;;\n").encode()
    r = c.post("/convenios/retorno/importar", data={
        "csrf": csrf(c, f"/convenios/lotes/{batch_id}"),
        "batch_id": batch_id,
        "back": f"/convenios/lotes/{batch_id}",
        "file": (io.BytesIO(retorno), "retorno.csv")},
        content_type="multipart/form-data")
    assert r.status_code == 302
    guide = query(app, select(InsuranceGuide))[0]
    assert guide.received_cents == 6000
    assert guide.status == "glosada"
    payments = query(app, select(Payment))
    assert len(payments) == 1
    assert payments[0].method == "Convênio"
    assert payments[0].amount_cents == 6000
    assert payments[0].budget_id == bid
    glosa = query(app, select(InsuranceGlosa))[0]
    assert glosa.amount_cents == 2000
    assert glosa.reason_code == "1207"
    assert glosa.appeal_deadline == date.today() + timedelta(days=30)
    assert query(app, select(InsuranceBatch))[0].status == "retornado"
    # Reimportar o mesmo retorno não duplica baixa nem glosa.
    c.post("/convenios/retorno/importar", data={
        "csrf": csrf(c, f"/convenios/lotes/{batch_id}"),
        "batch_id": batch_id, "back": "/convenios/glosas",
        "file": (io.BytesIO(retorno), "retorno.csv")},
        content_type="multipart/form-data")
    assert count(app, Payment) == 1
    assert count(app, InsuranceGlosa) == 1
    # Parse do retorno XML simplificado (unidade).
    rows = parse_insurance_return(
        b'<retorno><guia numero="GTO-1" status="paga" '
        b'valorPago="80.00" protocolo="P1">'
        b'<glosa codigo="1" valor="0" motivo=""/></guia></retorno>')
    assert rows[0]["guia"] == "GTO-1"
    assert rows[0]["valor_pago"] == "80.00"


def test_lote_com_guia_invalida_nao_fecha(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    gid = criar_guia(c, oid, pid, budget_id=bid)  # sem autorização
    r = c.post("/convenios/lotes/novo", data={
        "csrf": csrf(c, "/convenios/lotes"), "operator_id": oid,
        "guide_ids": [str(gid)]})
    batch_id = int(re.search(r"/convenios/lotes/(\d+)",
                             r.headers["Location"]).group(1))
    c.post(f"/convenios/lotes/{batch_id}/fechar", data={
        "csrf": csrf(c, f"/convenios/lotes/{batch_id}")})
    assert query(app, select(InsuranceBatch))[0].status == "aberto"
    html = c.get(f"/convenios/lotes/{batch_id}").get_data(as_text=True)
    assert "Sem autorização prévia" in html


def test_recebimento_manual_baixa_e_teto(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    gid = _guia_pronta(app, c, oid, pid, bid)
    # Acima do total: recusado sem baixar.
    c.post(f"/convenios/guias/{gid}/recebimento", data={
        "csrf": csrf(c, f"/convenios/guias/{gid}"),
        "amount": "100,00", "protocol": "DEM-9"})
    assert count(app, Payment) == 0
    c.post(f"/convenios/guias/{gid}/recebimento", data={
        "csrf": csrf(c, f"/convenios/guias/{gid}"),
        "amount": "80,00", "protocol": "DEM-9",
        "paid_at": date.today().isoformat()})
    guide = query(app, select(InsuranceGuide))[0]
    payment = query(app, select(Payment))[0]
    assert guide.status == "paga"
    assert guide.received_cents == 8000
    assert payment.method == "Convênio"
    assert payment.budget_id == bid
    assert "DEM-9" in payment.notes


# ---------------- glosa / recurso ----------------
def test_glosa_recurso_prazo_alerta_e_recuperacao(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app, appeal_days=10)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    gid = _guia_pronta(app, c, oid, pid, bid)
    notified = date.today() - timedelta(days=8)
    c.post("/convenios/glosas/nova", data={
        "csrf": csrf(c, "/convenios/glosas"), "guide_id": gid,
        "amount": "80,00", "reason_code": "1207",
        "reason_description": "autorização não localizada",
        "notified_at": notified.isoformat()})
    glosa = query(app, select(InsuranceGlosa))[0]
    assert glosa.appeal_deadline == notified + timedelta(days=10)
    assert glosa.appeal_due_in(7)
    assert query(app, select(InsuranceGuide))[0].status == "glosada"
    html = c.get("/convenios/glosas").get_data(as_text=True)
    assert "Prazos de recurso" in html
    # Recurso enviado -> em_recurso; deferido com recuperação baixa.
    c.post(f"/convenios/glosas/{glosa.id}/recurso", data={
        "csrf": csrf(c, "/convenios/glosas"),
        "text": "Autorização GUIA-OP-1 anexada; reenvio da guia.",
        "status": "enviado", "protocol": "REC-1",
        "sent_at": date.today().isoformat()})
    glosa = query(app, select(InsuranceGlosa))[0]
    appeal = query(app, select(InsuranceAppeal))[0]
    assert glosa.status == "em_recurso"
    assert appeal.status == "enviado"
    c.post(f"/convenios/recursos/{appeal.id}/atualizar", data={
        "csrf": csrf(c, "/convenios/glosas"), "status": "deferido",
        "protocol": "REC-1", "result": "glosa revertida",
        "recovered": "80,00"})
    glosa = query(app, select(InsuranceGlosa))[0]
    appeal = query(app, select(InsuranceAppeal))[0]
    guide = query(app, select(InsuranceGuide))[0]
    assert glosa.status == "deferida"
    assert appeal.recovered_cents == 8000
    assert guide.status == "paga"
    assert guide.received_cents == 8000
    payment = query(app, select(Payment))[0]
    assert payment.method == "Convênio"
    assert payment.budget_id == bid
    actions = [a.action for a in query(app, select(AuditLog))]
    for expected in ("registrar glosa convênio", "criar recurso glosa",
                     "atualizar recurso glosa",
                     "recebimento convênio"):
        assert expected in actions


# ---------------- perfis / exportação / XML unidade ----------------
def _make_user(app, username, role):
    with app.app_context():
        db = app.extensions["db"]
        db.add(User(username=username, name=username.title(),
                    role=role,
                    password_hash=generate_password_hash("senha-123")))
        db.commit()
        db.remove()


def test_perfis_403_e_acessos(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    _make_user(app, "recepcao1", "recepcao")
    _make_user(app, "dentista1", "dentista")
    _make_user(app, "financeiro1", "financeiro")

    recepcao = app.test_client()
    login(recepcao, "recepcao1", "senha-123")
    assert recepcao.get("/convenios").status_code == 200
    assert recepcao.get("/convenios/autorizacoes").status_code == 200
    assert recepcao.get("/convenios/guias").status_code == 200
    # Recepção não cadastra operadora/tabela nem baixa recebimento.
    assert recepcao.post("/convenios", data={
        "csrf": csrf(recepcao, "/convenios"),
        "name": "Outra"}).status_code == 403
    assert recepcao.post(f"/convenios/{oid}/procedimentos", data={
        "csrf": csrf(recepcao, "/convenios"),
        "tuss_code": "1", "value": "1,00"}).status_code == 403
    assert recepcao.post("/convenios/glosas/nova", data={
        "csrf": csrf(recepcao, "/convenios/glosas"),
        "guide_id": 1, "amount": "1,00"}).status_code == 403
    assert recepcao.post("/convenios/retorno/importar", data={
        "csrf": csrf(recepcao, "/convenios/glosas")}).status_code == 403

    dentista = app.test_client()
    login(dentista, "dentista1", "senha-123")
    for path in ("/convenios", "/convenios/autorizacoes",
                 "/convenios/guias", "/convenios/lotes",
                 "/convenios/glosas"):
        assert dentista.get(path).status_code == 403, path
    # Prontuário continua restrito (dentista sim, recepção não).
    assert dentista.get(f"/pacientes/{pid}/prontuario"
                        ).status_code == 200
    assert recepcao.get(f"/pacientes/{pid}/prontuario"
                        ).status_code == 403

    financeiro = app.test_client()
    login(financeiro, "financeiro1", "senha-123")
    assert financeiro.get("/convenios").status_code == 200
    assert financeiro.get("/convenios/glosas").status_code == 200
    assert financeiro.get(f"/pacientes/{pid}/prontuario"
                          ).status_code == 403


def test_exportacao_inclui_convenio(tmp_path):
    app = make_app(tmp_path)
    oid = seed_operator(app)
    pid, bid = seed_patient(app, oid)
    c = app.test_client()
    login(c)
    gid = _guia_pronta(app, c, oid, pid, bid)
    r = c.get("/exportar")
    assert r.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    names = set(zf.namelist())
    for expected in ("convenio_operadoras.csv",
                     "convenio_tabela_procedimentos.csv",
                     "convenio_elegibilidade.csv",
                     "convenio_autorizacoes.csv",
                     "convenio_guias.csv",
                     "convenio_guia_itens.csv",
                     "convenio_lotes.csv", "convenio_glosas.csv",
                     "convenio_recursos_glosa.csv"):
        assert expected in names
    guias_csv = zf.read("convenio_guias.csv").decode("utf-8-sig")
    assert "GTO-" in guias_csv
    assert "OdontoTeste" in guias_csv
    pacientes_csv = zf.read("pacientes.csv").decode("utf-8-sig")
    assert "carteirinha_validade" in pacientes_csv


def test_build_tiss_xml_limite_lote_e_escape():
    class FakeItem:
        tuss_code = TUSS
        description = "Consulta & avaliação <inicial>"
        tooth = "36"
        face = "MOD"
        qty = 2
        unit_cents = 8000
        total_cents = 16000

    class FakePatient:
        name = "Maria & Silva"
        insurer_card = "123"
        insurer_card_expiry = None

    class FakeOperator:
        name = "Op"
        ans_registry = "123456"
        provider_code = "P1"

    class FakeGuide:
        operator = FakeOperator()
        patient = FakePatient()
        authorization = None
        guide_number = "GTO-1"
        service_date = date.today()
        items = [FakeItem()]
        total_cents = 16000

    xml = build_tiss_xml([FakeGuide()], "LOTE-1",
                         {"name": "Clínica", "cnes": "1",
                          "cro": "2", "cro_uf": "PR",
                          "tiss_version": "4.03.00"})
    root = ET.fromstring(xml)
    assert root is not None
    assert "Maria &amp; Silva" in xml
    try:
        build_tiss_xml([FakeGuide()] * 101, "LOTE-2", {})
        raise AssertionError("lote >100 deveria falhar")
    except ValueError:
        pass
