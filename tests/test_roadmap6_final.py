"""Bloco 6 (final) do roadmap: preços, POPs, BI e IA assistiva.

Pesquisa de preços ligada ao estoque QR (histórico, última compra,
oportunidades, CSV, cotação de representante, fonte com coleta
desligada por padrão e mock sem rede), POPs/checklists embutidos das
13 áreas (minuta aguardando RT), BI/alertas por perfil e IA assistiva
com revisão humana obrigatória (desligada = template local; ligada =
mock do cliente HTTP, sem rede e sem gravar chave).

Rodar:  python -m pytest tests/test_roadmap6_final.py -q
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
for _var in ("AI_PROVIDER", "AI_API_URL", "AI_API_KEY", "AI_MODEL",
             "POPS_DIR"):
    os.environ.pop(_var, None)

import app as app_module  # noqa: E402
from app import (AiDraft, Appointment, AuditLog, Budget, BudgetItem,  # noqa: E402
                 Evolution, InsuranceGlosa, InsuranceGuide,
                 InsuranceOperator, Patient, Payment, PopChecklistRun,
                 PriceObservation, PriceSource, Product, StockLot, User,
                 WaConversation, WaDemand, WaMessage, create_app,
                 extract_price_cents, load_pop_library, md_to_html,
                 parse_pop_markdown)
from sqlalchemy import select  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402


def make_app(tmp_path, **config):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    app.config.update(config)
    return app


def csrf(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, username="admin", password="senha-admin-teste"):
    return client.post("/login", data={
        "csrf": csrf(client, "/login"), "username": username,
        "password": password})


def seed_user(app, username, role):
    with app.app_context():
        db = app.extensions["db"]
        user = User(username=username, name=username.title(), role=role,
                    password_hash=generate_password_hash("senha-teste-123"))
        db.add(user)
        db.commit()
        uid = user.id
        db.remove()
    return uid


def seed_product_with_lot(app, name="Resina composta A2", cost=10000,
                          balance=2, min_stock=5):
    with app.app_context():
        db = app.extensions["db"]
        product = Product(name=name, unit="seringa", min_stock=min_stock)
        db.add(product)
        db.flush()
        lot = StockLot(product_id=product.id, code=f"LOTE-{product.id:06d}-AB12",
                       supplier="Dental Antiga", unit_cost_cents=cost,
                       qty_in=10, qty_balance=balance,
                       received_at=date.today() - timedelta(days=30),
                       expiry=date.today() + timedelta(days=10))
        db.add(lot)
        db.commit()
        pid = product.id
        db.remove()
    return pid


def rows(app, model):
    with app.app_context():
        db = app.extensions["db"]
        result = db.scalars(select(model).order_by(model.id)).all()
        db.expunge_all()
        db.remove()
    return result


# ---------------- 1) preços ----------------

def test_preco_manual_representante_e_oportunidade(tmp_path):
    app = make_app(tmp_path)
    product_id = seed_product_with_lot(app)  # última compra R$ 100,00
    client = app.test_client()
    login(client)
    # Cotação de representante 20% abaixo -> oportunidade (limiar 10%).
    resp = client.post("/precos/observacao", data={
        "csrf": csrf(client, "/precos"), "product_id": product_id,
        "kind": "representante", "supplier_name": "Rep. João",
        "price": "80,00", "freight": "0,00",
        "observed_at": date.today().isoformat()})
    assert resp.status_code == 302
    html = client.get("/precos").get_data(as_text=True)
    assert "Oportunidades de compra (1)" in html
    assert "-20.0%" in html and "Rep. João" in html
    assert "R$ 100,00" in html  # última compra do lote
    assert "abaixo do mínimo" in html
    obs = rows(app, PriceObservation)[0]
    assert obs.kind == "representante" and obs.total_cents == 8000
    # Aproveitar tira do painel; ignorar/reabrir pelo status.
    client.post(f"/precos/observacao/{obs.id}/status", data={
        "csrf": csrf(client, "/precos"), "status": "aproveitada"})
    assert "Oportunidades de compra (0)" in \
        client.get("/precos").get_data(as_text=True)
    assert rows(app, PriceObservation)[0].status == "aproveitada"
    # Estoque mostra melhor preço conhecido no alerta de mínimo
    # (observação nova de novo).
    client.post(f"/precos/observacao/{obs.id}/status", data={
        "csrf": csrf(client, "/precos"), "status": "nova"})
    stock_html = client.get("/estoque").get_data(as_text=True)
    assert "melhor preço conhecido" in stock_html
    assert "R$ 80,00" in stock_html
    actions = [a.action for a in rows(app, AuditLog)]
    assert "registrar preço" in actions and "preço aproveitada" in actions


def test_preco_abaixo_do_limiar_nao_e_oportunidade(tmp_path):
    app = make_app(tmp_path, PRICE_OPPORTUNITY_THRESHOLD_PERCENT="10")
    product_id = seed_product_with_lot(app)
    client = app.test_client()
    login(client)
    client.post("/precos/observacao", data={
        "csrf": csrf(client, "/precos"), "product_id": product_id,
        "kind": "manual", "supplier_name": "Dental X", "price": "95,00"})
    assert "Oportunidades de compra (0)" in \
        client.get("/precos").get_data(as_text=True)


def test_importacao_csv_precos_com_erros(tmp_path):
    app = make_app(tmp_path)
    seed_product_with_lot(app)
    client = app.test_client()
    login(client)
    csv_text = ("produto;preco;fornecedor;data;url;frete;validade\n"
                f"Resina composta A2;70,00;Dental Y;"
                f"{date.today().isoformat()};;5,00;\n"
                "Produto Inexistente;10,00;Z;;;\n")
    resp = client.post("/precos/importar-csv", data={
        "csrf": csrf(client, "/precos"), "csv_text": csv_text})
    assert resp.status_code == 302
    obs = rows(app, PriceObservation)
    assert len(obs) == 1 and obs[0].kind == "csv"
    assert obs[0].total_cents == 7500
    html = client.get("/precos").get_data(as_text=True)
    assert "Oportunidades de compra (1)" in html  # 75 vs 100 = -25%


def test_fonte_coleta_desligada_e_mock_sem_rede(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    product_id = seed_product_with_lot(app)
    client = app.test_client()
    login(client)
    client.post("/precos/fonte", data={
        "csrf": csrf(client, "/precos"), "product_id": product_id,
        "name": "Dental Exemplo", "kind": "site",
        "url": "https://dental-exemplo.invalid/resina",
        "price_regex": r"preco[^0-9]*([0-9.,]+)"})
    source = rows(app, PriceSource)[0]
    assert source.active is False and source.terms_confirmed is False
    # Coletar desligada: recusado, nenhuma observação, sem rede.
    def boom(*args, **kwargs):
        raise AssertionError("não deveria chamar rede")
    monkeypatch.setattr(app_module, "fetch_price_url", boom)
    client.post(f"/precos/fonte/{source.id}/coletar",
                data={"csrf": csrf(client, "/precos")})
    assert rows(app, PriceObservation) == []
    # Ativar sem confirmar termos: recusado.
    client.post(f"/precos/fonte/{source.id}/ativacao", data={
        "csrf": csrf(client, "/precos"), "active": "1"})
    assert rows(app, PriceSource)[0].active is False
    # Ativar com termos + coleta mockada grava observação.
    client.post(f"/precos/fonte/{source.id}/ativacao", data={
        "csrf": csrf(client, "/precos"), "active": "1",
        "terms_confirmed": "1"})
    assert rows(app, PriceSource)[0].collect_enabled
    monkeypatch.setattr(
        app_module, "fetch_price_url",
        lambda url, timeout=10: "<p>preco: 65,50</p>")
    client.post(f"/precos/fonte/{source.id}/coletar",
                data={"csrf": csrf(client, "/precos")})
    obs = rows(app, PriceObservation)
    assert len(obs) == 1 and obs[0].kind == "url"
    assert obs[0].price_cents == 6550
    # Falha de coleta registra erro na fonte, sem observação nova.
    def fail(url, timeout=10):
        raise RuntimeError("falha ao coletar fonte: timeout")
    monkeypatch.setattr(app_module, "fetch_price_url", fail)
    client.post(f"/precos/fonte/{source.id}/coletar",
                data={"csrf": csrf(client, "/precos")})
    assert len(rows(app, PriceObservation)) == 1
    assert "timeout" in rows(app, PriceSource)[0].last_error


def test_extract_price_e_ssrf():
    assert extract_price_cents("<b>R$ 1.234,56</b>") == 123456
    assert extract_price_cents("sem preco") is None
    assert extract_price_cents("valor=42,90", r"valor=([0-9.,]+)") == 4290
    for bad in ("file:///etc/passwd", "http://localhost/x",
                "http://127.0.0.1/x", "http://192.168.0.1/x"):
        try:
            app_module.fetch_price_url(bad, timeout=1)
            raise AssertionError(bad)
        except ValueError:
            pass


# ---------------- 2) POPs ----------------

def test_biblioteca_pop_13_areas_indexada():
    areas = load_pop_library()
    assert len(areas) == 13
    for area in areas:
        assert area["available"], area["slug"]
        assert area["checklists"], area["slug"]
        assert area["models"] or area["models_word"], area["slug"]
        assert area["decisions_rt"] > 0, area["slug"]
    total_items = sum(len(c["itens"]) for a in areas
                      for c in a["checklists"])
    assert total_items >= 300
    parsed = parse_pop_markdown(
        "# T\n## 9. Checklists\n### 9.1 A\n- [ ] um\n- ☐ dois\n"
        "## 10. Modelos\n### 10.1 Ficha\n")
    assert parsed["checklists"][0]["itens"] == ["um", "dois"]
    assert parsed["models"] == ["10.1 Ficha"]
    assert "<script>" not in md_to_html("<script>alert(1)</script>")
    assert "&lt;script&gt;" in md_to_html("<script>alert(1)</script>")


def test_pop_leitura_busca_e_minuta_visivel(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    login(client)
    html = client.get("/pops").get_data(as_text=True)
    assert "13 áreas" in html and "Minuta aguardando" in html
    assert "Implantodontia" in html and "Biossegurança" in html
    html = client.get("/pops?q=esterilização").get_data(as_text=True)
    assert "Resultados para" in html
    html = client.get("/pops/implantodontia").get_data(as_text=True)
    assert "Checklists executáveis" in html
    assert "Modelos / formulários" in html
    assert "DECISÃO RT" in html
    assert client.get("/pops/area-inexistente").status_code == 404


def test_checklist_executavel_vinculado_ao_prontuario(tmp_path):
    app = make_app(tmp_path)
    dentist_id = seed_user(app, "dra", "dentista")
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name="Maria Silva", phone="41999990000")
        db.add(patient)
        db.commit()
        patient_id = patient.id
        db.remove()
    client = app.test_client()
    login(client, "dra", "senha-teste-123")
    resp = client.post("/pops/implantodontia/checklist", data={
        "csrf": csrf(client, "/pops/implantodontia"),
        "checklist_index": "0", "patient_id": patient_id})
    assert resp.status_code == 302
    run = rows(app, PopChecklistRun)[0]
    assert run.patient_id == patient_id and run.items
    # Concluir com pendência sem justificativa: recusado.
    client.post(f"/pops/checklist/{run.id}/concluir",
                data={"csrf": csrf(client, f"/pops/checklist/{run.id}")})
    assert rows(app, PopChecklistRun)[0].status == "aberta"
    # Marcar todos e concluir -> evolução no prontuário + auditoria.
    item_ids = [str(i.id) for i in run.items]
    client.post(f"/pops/checklist/{run.id}/salvar", data={
        "csrf": csrf(client, f"/pops/checklist/{run.id}"),
        "done": item_ids, "responsible_id": dentist_id})
    client.post(f"/pops/checklist/{run.id}/concluir",
                data={"csrf": csrf(client, f"/pops/checklist/{run.id}")})
    run = rows(app, PopChecklistRun)[0]
    assert run.status == "concluida" and run.evolution_id
    evolutions = rows(app, Evolution)
    assert len(evolutions) == 1
    assert "Checklist POP" in evolutions[0].notes
    assert "Minuta aguardando" in evolutions[0].notes
    record = client.get(
        f"/pacientes/{patient_id}/prontuario").get_data(as_text=True)
    assert "Checklists POP deste paciente" in record
    actions = [a.action for a in rows(app, AuditLog)]
    assert "concluir checklist pop" in actions


def test_checklist_paciente_recepcao_nao_conclui(tmp_path):
    app = make_app(tmp_path)
    seed_user(app, "recep", "recepcao")
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name="João", phone="41999990001")
        db.add(patient)
        db.commit()
        patient_id = patient.id
        db.remove()
    client = app.test_client()
    login(client, "recep", "senha-teste-123")
    # Recepção lê POP e inicia checklist...
    assert client.get("/pops/endodontia").status_code == 200
    client.post("/pops/endodontia/checklist", data={
        "csrf": csrf(client, "/pops/endodontia"),
        "checklist_index": "0", "patient_id": patient_id})
    run = rows(app, PopChecklistRun)[0]
    # ...mas não conclui vinculado a paciente (prontuário).
    client.post(f"/pops/checklist/{run.id}/concluir", data={
        "csrf": csrf(client, f"/pops/checklist/{run.id}"),
        "justification": "teste"})
    assert rows(app, PopChecklistRun)[0].status == "aberta"
    assert rows(app, Evolution) == []


# ---------------- 3) BI ----------------

def seed_bi(app):
    dentist_id = seed_user(app, "drbi", "dentista")
    other_id = seed_user(app, "droutro", "dentista")
    today = date.today()
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name="Paciente BI", phone="41999990002")
        db.add(patient)
        db.flush()
        db.add(Appointment(
            patient_id=patient.id, dentist_id=dentist_id,
            starts_at=datetime.combine(today - timedelta(days=2),
                                       datetime.min.time()),
            procedure="Limpeza", status="faltou"))
        db.add(Appointment(
            patient_id=patient.id, dentist_id=other_id,
            starts_at=datetime.combine(today - timedelta(days=1),
                                       datetime.min.time()),
            procedure="Outro", status="faltou"))
        db.add(Appointment(
            patient_id=patient.id, dentist_id=dentist_id,
            starts_at=datetime.combine(today + timedelta(days=1),
                                       datetime.min.time()),
            duration_min=60, procedure="Retorno", status="agendado"))
        stale = Budget(patient_id=patient.id, dentist_id=dentist_id,
                       status="apresentado", funnel_stage="contatado",
                       stage_changed_at=datetime.now()
                       - timedelta(days=20))
        db.add(stale)
        db.flush()
        db.add(BudgetItem(budget_id=stale.id, description="Implante",
                          qty=1, unit_cents=500000))
        approved = Budget(patient_id=patient.id, status="aprovado",
                          funnel_stage="aprovado")
        db.add(approved)
        db.flush()
        db.add(BudgetItem(budget_id=approved.id, description="Coroa",
                          qty=1, unit_cents=200000))
        db.add(Payment(patient_id=patient.id, budget_id=approved.id,
                       amount_cents=50000, method="Pix",
                       paid_at=today - timedelta(days=5)))
        operator = InsuranceOperator(name="Convênio BI")
        db.add(operator)
        db.flush()
        guide = InsuranceGuide(operator_id=operator.id,
                               patient_id=patient.id,
                               guide_number="GUIA-BI-1", status="enviada",
                               received_cents=10000)
        db.add(guide)
        db.flush()
        from app import InsuranceGuideItem
        db.add(InsuranceGuideItem(guide_id=guide.id, tuss_code="81000030",
                                  qty=1, unit_cents=80000))
        db.add(InsuranceGlosa(
            guide_id=guide.id, amount_cents=30000,
            notified_at=today - timedelta(days=20),
            appeal_deadline=today + timedelta(days=2), status="aberta"))
        db.commit()
        db.remove()
    seed_product_with_lot(app)
    return dentist_id


def test_bi_admin_alertas_e_fluxo(tmp_path):
    app = make_app(tmp_path)
    seed_bi(app)
    client = app.test_client()
    login(client)
    html = client.get("/bi").get_data(as_text=True)
    assert "Faltas / no-show" in html and "2</strong> falta" in html
    assert "Orçamentos parados" in html and "Paciente BI" in html
    assert "Glosas a vencer" in html and "GUIA-BI-1" in html
    assert "Fluxo de caixa 30/60/90" in html
    assert "R$ 500,00" in html        # recebido 30d
    assert "R$ 1.500,00" in html      # a receber aprovado - pago
    assert "R$ 700,00" in html        # convênio pendente 800-100
    assert "Estoque mínimo" in html and "Resina composta A2" in html
    assert "Lotes vencendo" in html
    assert "Conversão do funil" in html
    assert "Ocupação da agenda" in html
    assert "Recall devido" in html


def test_bi_dentista_so_o_seu_e_recepcao_403(tmp_path):
    app = make_app(tmp_path)
    seed_bi(app)
    seed_user(app, "recepbi", "recepcao")
    client = app.test_client()
    login(client, "drbi", "senha-teste-123")
    html = client.get("/bi").get_data(as_text=True)
    assert "1</strong> falta" in html          # só a falta dele
    assert "Fluxo de caixa" not in html        # sem financeiro
    assert "Glosas" not in html                # sem convênio
    assert "Estoque mínimo" not in html
    client2 = app.test_client()
    login(client2, "recepbi", "senha-teste-123")
    assert client2.get("/bi").status_code == 403
    assert client2.get("/precos").status_code == 403
    assert client2.get("/pops").status_code == 200


# ---------------- 4) IA assistiva ----------------

def test_ia_desligada_template_e_aprovacao_obrigatoria(tmp_path):
    app = make_app(tmp_path)  # sem AI_* -> desligada
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name="Ana", phone="41999990003")
        db.add(patient)
        db.commit()
        patient_id = patient.id
        db.remove()
    client = app.test_client()
    login(client)
    html = client.get("/ia").get_data(as_text=True)
    assert "IA desligada" in html and "modelo local" in html
    client.post("/ia/evolucao", data={
        "csrf": csrf(client, "/ia"), "patient_id": patient_id,
        "notes": "restauração resina 36 oclusal, retorno 6 meses"})
    draft = rows(app, AiDraft)[0]
    assert draft.used_fallback and draft.status == "rascunho"
    assert "restauração resina 36" in draft.draft_text
    # Nada no prontuário antes da aprovação humana.
    assert rows(app, Evolution) == []
    # Aprovar sem marcar revisão: recusado.
    client.post(f"/ia/{draft.id}/aprovar", data={
        "csrf": csrf(client, f"/ia/{draft.id}"),
        "edited_text": "Evolução revisada pelo dentista."})
    assert rows(app, Evolution) == []
    assert rows(app, AiDraft)[0].status == "rascunho"
    # Com revisão marcada: vira evolução com o texto editado.
    client.post(f"/ia/{draft.id}/aprovar", data={
        "csrf": csrf(client, f"/ia/{draft.id}"),
        "edited_text": "Evolução revisada pelo dentista.",
        "confirm_review": "1"})
    draft = rows(app, AiDraft)[0]
    assert draft.status == "aprovado" and draft.applied_entity == "evolution"
    evolutions = rows(app, Evolution)
    assert len(evolutions) == 1
    assert evolutions[0].notes == "Evolução revisada pelo dentista."
    actions = [a.action for a in rows(app, AuditLog)]
    assert "gerar rascunho ia" in actions
    assert "aprovar rascunho ia" in actions


def test_ia_ligada_mock_sem_rede_e_sem_gravar_chave(tmp_path, monkeypatch):
    app = make_app(tmp_path, AI_PROVIDER="provedor-teste",
                   AI_API_URL="https://ia-exemplo.invalid/v1",
                   AI_API_KEY="chave-secreta-de-teste",
                   AI_MODEL="modelo-teste")
    captured = {}

    def fake_http(method, url, token, payload=None, timeout=15):
        captured.update(method=method, url=url, token=token,
                        payload=payload)
        return 200, {"choices": [{"message": {
            "content": "Rascunho do provedor mock."}}]}
    monkeypatch.setattr(app_module, "provider_http_json", fake_http)
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name="Beto", phone="41999990004")
        db.add(patient)
        db.commit()
        patient_id = patient.id
        db.remove()
    client = app.test_client()
    login(client)
    client.post("/ia/evolucao", data={
        "csrf": csrf(client, "/ia"), "patient_id": patient_id,
        "notes": "limpeza e flúor"})
    draft = rows(app, AiDraft)[0]
    assert draft.draft_text == "Rascunho do provedor mock."
    assert draft.provider == "provedor-teste"
    assert draft.model == "modelo-teste" and not draft.used_fallback
    assert captured["url"].endswith("/chat/completions")
    assert captured["payload"]["model"] == "modelo-teste"
    # A chave não aparece no banco, na auditoria nem na tela.
    assert "chave-secreta-de-teste" not in draft.draft_text
    for log in rows(app, AuditLog):
        assert "chave-secreta-de-teste" not in (log.details or "")
    html = client.get(f"/ia/{draft.id}").get_data(as_text=True)
    assert "chave-secreta-de-teste" not in html
    assert "revisão humana" in html


def test_ia_whatsapp_resumo_triagem_e_rejeicao(tmp_path):
    app = make_app(tmp_path)
    with app.app_context():
        db = app.extensions["db"]
        conv = WaConversation(phone="5541999990005",
                              contact_name="Carlos")
        db.add(conv)
        db.flush()
        db.add(WaMessage(conversation_id=conv.id, direction="in",
                         body="estou com muita dor no dente, preciso "
                              "de urgência"))
        db.commit()
        conv_id = conv.id
        db.remove()
    client = app.test_client()
    login(client)
    # Resumo: rascunho; aprovar não envia nada nem cria demanda.
    client.post(f"/ia/whatsapp/{conv_id}/resumo",
                data={"csrf": csrf(client, f"/whatsapp/{conv_id}")})
    draft = rows(app, AiDraft)[-1]
    assert draft.kind == "resumo_whatsapp" and draft.used_fallback
    client.post(f"/ia/{draft.id}/aprovar", data={
        "csrf": csrf(client, f"/ia/{draft.id}"),
        "edited_text": draft.draft_text, "confirm_review": "1"})
    assert rows(app, WaDemand) == []
    assert len(rows(app, WaMessage)) == 1  # nenhuma mensagem enviada
    # Triagem sugerida: só vira demanda após aprovação.
    client.post(f"/ia/whatsapp/{conv_id}/triagem",
                data={"csrf": csrf(client, f"/whatsapp/{conv_id}")})
    draft = rows(app, AiDraft)[-1]
    assert draft.kind == "triagem"
    assert "Categoria: urgencia" in draft.draft_text
    assert rows(app, WaDemand) == []
    client.post(f"/ia/{draft.id}/aprovar", data={
        "csrf": csrf(client, f"/ia/{draft.id}"),
        "edited_text": "Categoria: urgencia\nPrioridade: urgente\n"
                       "Resumo: dor forte, encaixe hoje",
        "confirm_review": "1"})
    demands = rows(app, WaDemand)
    assert len(demands) == 1 and demands[0].category == "urgencia"
    assert demands[0].priority == "urgente"
    # Rejeitar não aplica nada.
    client.post(f"/ia/whatsapp/{conv_id}/resumo",
                data={"csrf": csrf(client, f"/whatsapp/{conv_id}")})
    draft = rows(app, AiDraft)[-1]
    client.post(f"/ia/{draft.id}/rejeitar",
                data={"csrf": csrf(client, f"/ia/{draft.id}")})
    assert rows(app, AiDraft)[-1].status == "rejeitado"


def test_ia_perfis_financeiro_403_e_rascunho_alheio(tmp_path):
    app = make_app(tmp_path)
    seed_user(app, "fin", "financeiro")
    seed_user(app, "recepia", "recepcao")
    client = app.test_client()
    login(client, "fin", "senha-teste-123")
    assert client.get("/ia").status_code == 403
    assert client.get("/precos").status_code == 200
    assert client.get("/bi").status_code == 200
    # Rascunho de outro usuário não abre p/ não-admin.
    admin = app.test_client()
    login(admin)
    with app.app_context():
        db = app.extensions["db"]
        patient = Patient(name="Duda", phone="41999990006")
        db.add(patient)
        db.commit()
        patient_id = patient.id
        db.remove()
    admin.post("/ia/evolucao", data={
        "csrf": csrf(admin, "/ia"), "patient_id": patient_id,
        "notes": "avaliação inicial"})
    draft = rows(app, AiDraft)[0]
    recep = app.test_client()
    login(recep, "recepia", "senha-teste-123")
    assert recep.get(f"/ia/{draft.id}").status_code == 403


# ---------------- exportação ----------------

def test_exportacao_inclui_bloco6_sem_chave(tmp_path):
    app = make_app(tmp_path, AI_API_KEY="nao-pode-vazar",
                   AI_API_URL="https://ia.invalid", AI_MODEL="m")
    product_id = seed_product_with_lot(app)
    client = app.test_client()
    login(client)
    client.post("/precos/observacao", data={
        "csrf": csrf(client, "/precos"), "product_id": product_id,
        "kind": "manual", "price": "80,00"})
    client.post("/pops/urgencias/checklist", data={
        "csrf": csrf(client, "/pops/urgencias"), "checklist_index": "0"})
    resp = client.get("/exportar")
    assert resp.status_code == 200
    assert b"nao-pode-vazar" not in resp.data
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
        for expected in ("precos_fontes.csv", "precos_observacoes.csv",
                         "pop_checklists.csv", "pop_checklist_itens.csv",
                         "ia_rascunhos.csv"):
            assert expected in names
        precos = zf.read("precos_observacoes.csv").decode("utf-8-sig")
        assert "8000" in precos
