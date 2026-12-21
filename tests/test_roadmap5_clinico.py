"""Bloco 5 do roadmap: clínico.

Odontograma visual (FDI permanente/decídua, faces, condição,
planejado x executado, histórico/estado derivado, anulação) e anexos
do prontuário (upload validado por extensão+magic bytes, hash,
download restrito, exclusão lógica). Acesso só dentista/admin.

Rodar:  python -m pytest tests/test_roadmap5_clinico.py -q
"""
import hashlib
import io
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["SECRET_KEY"] = "segredo-de-teste"

import app as app_module  # noqa: E402
from app import (AuditLog, Budget, BudgetItem, Evolution,  # noqa: E402
                 OdontogramEntry, Patient, PatientAttachment, User,
                 create_app, detect_attachment_type, odontogram_state,
                 tooth_face_layout)
from sqlalchemy import select  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"0" * 64
DICOM = b"\x00" * 128 + b"DICM" + b"\x00" * 64


def make_app(tmp_path, **config):
    app = create_app(f"sqlite:///{tmp_path}/teste.db")
    app.config["TESTING"] = True
    app.config["ATTACHMENTS_DIR"] = str(tmp_path / "anexos")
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


def seed_patient(app, name="Maria Silva"):
    with app.app_context():
        db = app.extensions["db"]
        p = Patient(name=name, phone="41999990000")
        db.add(p)
        db.commit()
        pid = p.id
        db.remove()
    return pid


def entries(app, patient_id):
    with app.app_context():
        db = app.extensions["db"]
        rows = db.scalars(select(OdontogramEntry).where(
            OdontogramEntry.patient_id == patient_id).order_by(
            OdontogramEntry.id)).all()
        db.expunge_all()
        db.remove()
    return rows


def attachments(app, patient_id):
    with app.app_context():
        db = app.extensions["db"]
        rows = db.scalars(select(PatientAttachment).where(
            PatientAttachment.patient_id == patient_id).order_by(
            PatientAttachment.id)).all()
        db.expunge_all()
        db.remove()
    return rows


def post_odonto(client, pid, **data):
    data.setdefault("tooth", "36")
    data.setdefault("condition", "carie")
    data.setdefault("stage", "atual")
    data["csrf"] = csrf(client, f"/pacientes/{pid}/odontograma")
    return client.post(f"/pacientes/{pid}/odontograma", data=data)


def upload(client, pid, filename="rx.png", data=PNG, **fields):
    fields.setdefault("category", "radiografia")
    fields["csrf"] = csrf(client, f"/pacientes/{pid}/prontuario")
    fields["arquivo"] = (io.BytesIO(data), filename)
    return client.post(f"/pacientes/{pid}/anexos", data=fields,
                       content_type="multipart/form-data")


# ---------------- odontograma: estado derivado ----------------

def test_estado_derivado_faces_e_dente_inteiro():
    base = datetime(2026, 12, 21, 10, 0)

    def entry(i, tooth, faces, condition, stage="atual", voided=False):
        return OdontogramEntry(
            id=i, patient_id=1, tooth=tooth, faces=faces,
            condition=condition, stage=stage,
            created_at=base + timedelta(minutes=i),
            voided_at=base if voided else None)

    state = odontogram_state([
        entry(1, "36", "O", "carie"),
        entry(2, "36", "O", "restauracao", stage="executado"),
        entry(3, "36", "", "coroa", stage="planejado"),
        entry(4, "46", "", "ausente"),
        entry(5, "46", "V", "carie", voided=True),
        entry(6, "11", "", "implante"),
        entry(7, "11", "V", "coroa", stage="executado"),
    ])
    # Face: o executado mais recente vence; planejado não muda estado.
    assert state["36"]["faces"]["O"].condition == "restauracao"
    assert [e.condition for e in state["36"]["planned"]] == ["coroa"]
    assert state["36"]["whole"] is None
    # Dente inteiro pinta todas as faces; anulado é ignorado.
    assert state["46"]["faces"]["V"].condition == "ausente"
    assert state["46"]["whole"].condition == "ausente"
    # Face posterior sobrescreve só ela; o inteiro continua registrado.
    assert state["11"]["faces"]["V"].condition == "coroa"
    assert state["11"]["faces"]["L"].condition == "implante"
    assert state["11"]["whole"].condition == "implante"


def test_layout_faces_por_quadrante():
    # 11: superior direito — vestibular em cima, mesial p/ linha média
    # (direita do desenho), incisal no centro.
    assert tooth_face_layout("11") == {
        "top": "V", "bottom": "L", "left": "D", "right": "M",
        "center": "I"}
    # 36: inferior esquerdo — vestibular embaixo, mesial à esquerda,
    # oclusal no centro.
    assert tooth_face_layout("36") == {
        "top": "L", "bottom": "V", "left": "M", "right": "D",
        "center": "O"}
    assert tooth_face_layout("75")["center"] == "O"
    assert tooth_face_layout("51")["center"] == "I"


def test_registrar_condicao_face_historico_e_cor(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    resp = post_odonto(client, pid, faces=["O", "V"])
    assert resp.status_code == 302
    rows = entries(app, pid)
    assert len(rows) == 1
    assert rows[0].tooth == "36" and rows[0].faces == "O,V"
    assert rows[0].condition == "carie" and rows[0].stage == "atual"
    html = client.get(f"/pacientes/{pid}/odontograma").get_data(as_text=True)
    # Desenho com os 32 dentes, cor da cárie, legenda e histórico.
    assert 'data-tooth="18"' in html and 'data-tooth="48"' in html
    assert app_module.TOOTH_CONDITIONS["carie"][1] in html
    assert "Cárie" in html and "Histórico" in html
    assert "Administrador" in html  # quem registrou
    # Auditoria do registro.
    with app.app_context():
        db = app.extensions["db"]
        actions = [a.action for a in db.scalars(select(AuditLog))]
        db.remove()
    assert "registrar odontograma" in actions


def test_decidua_e_dente_invalido(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    html = client.get(
        f"/pacientes/{pid}/odontograma?denticao=decidua").get_data(as_text=True)
    assert 'data-tooth="55"' in html and 'data-tooth="85"' in html
    assert 'data-tooth="18"' not in html
    resp = post_odonto(client, pid, tooth="75", condition="selante",
                       faces=["O"])
    assert resp.status_code == 302
    assert entries(app, pid)[0].tooth == "75"
    # FDI inexistente (19, 56, texto) não grava.
    for bad in ("19", "56", "abc", ""):
        post_odonto(client, pid, tooth=bad)
    assert len(entries(app, pid)) == 1


def test_planejado_vs_executado_e_vinculo_orcamento(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    other = seed_patient(app, "Outro Paciente")
    with app.app_context():
        db = app.extensions["db"]
        budget = Budget(patient_id=pid, status="aprovado",
                        items=[BudgetItem(description="Coroa", qty=1,
                                          unit_cents=100000)])
        foreign = Budget(patient_id=other, status="aprovado")
        db.add_all([budget, foreign])
        db.commit()
        bid, foreign_id = budget.id, foreign.id
        db.remove()
    client = app.test_client()
    login(client)
    # Planejado sem procedimento é recusado.
    post_odonto(client, pid, condition="coroa", stage="planejado")
    assert entries(app, pid) == []
    # Planejado vinculado ao orçamento do paciente.
    post_odonto(client, pid, condition="coroa", stage="planejado",
                procedure="Coroa metalocerâmica", budget_id=str(bid))
    # Orçamento de outro paciente é recusado.
    post_odonto(client, pid, condition="coroa", stage="executado",
                procedure="Coroa", budget_id=str(foreign_id))
    rows = entries(app, pid)
    assert len(rows) == 1 and rows[0].stage == "planejado"
    assert rows[0].budget_id == bid
    state = odontogram_state(rows)
    assert state["36"]["faces"] == {}  # planejado não vira estado
    assert len(state["36"]["planned"]) == 1
    # Executado passa a ser o estado atual.
    post_odonto(client, pid, condition="coroa", stage="executado",
                procedure="Coroa metalocerâmica", budget_id=str(bid))
    state = odontogram_state(entries(app, pid))
    assert state["36"]["whole"].condition == "coroa"
    html = client.get(f"/pacientes/{pid}/odontograma").get_data(as_text=True)
    assert "planejado" in html and f"orçamento #{bid}" in html


def test_anular_lancamento_reverte_estado(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    post_odonto(client, pid, condition="ausente")
    entry = entries(app, pid)[0]
    resp = client.post(
        f"/pacientes/{pid}/odontograma/{entry.id}/anular",
        data={"csrf": csrf(client, f"/pacientes/{pid}/odontograma"),
              "reason": "dente errado"})
    assert resp.status_code == 302
    rows = entries(app, pid)
    assert rows[0].voided_at is not None
    assert rows[0].void_reason == "dente errado"
    assert odontogram_state(rows) == {}
    html = client.get(f"/pacientes/{pid}/odontograma").get_data(as_text=True)
    assert "anulado" in html  # histórico mantido, riscado


# ---------------- anexos ----------------

def test_detect_attachment_type_magic_bytes():
    assert detect_attachment_type("a.jpg", JPEG) == (".jpg", "image/jpeg")
    assert detect_attachment_type("a.jpeg", JPEG) == (".jpg", "image/jpeg")
    assert detect_attachment_type("a.png", PNG) == (".png", "image/png")
    assert detect_attachment_type("a.pdf", PDF) == (".pdf",
                                                    "application/pdf")
    assert detect_attachment_type("a.dcm", DICOM) == (".dcm",
                                                      "application/dicom")
    webp = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 8
    assert detect_attachment_type("a.webp", webp) == (".webp", "image/webp")
    # Conteúdo não bate com a extensão / extensão fora da lista.
    assert detect_attachment_type("a.jpg", PNG) is None
    assert detect_attachment_type("a.png", b"MZ" + b"\x00" * 64) is None
    assert detect_attachment_type("a.exe", JPEG) is None
    assert detect_attachment_type("a.dcm", b"DICM" + b"\x00" * 64) is None
    assert detect_attachment_type("sem-extensao", PNG) is None


def test_upload_valido_hash_nome_aleatorio_e_download(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    resp = upload(client, pid, filename="periapical 36.png",
                  description="Periapical 36", tooth="36")
    assert resp.status_code == 302
    rows = attachments(app, pid)
    assert len(rows) == 1
    att = rows[0]
    assert att.sha256 == hashlib.sha256(PNG).hexdigest()
    assert att.size_bytes == len(PNG)
    assert att.original_name == "periapical 36.png"
    # Nome armazenado aleatório, fora de static, arquivo existe.
    assert att.stored_name != att.original_name
    assert re.fullmatch(r"[0-9a-f]{32}\.png", att.stored_name)
    assert os.path.isfile(os.path.join(str(tmp_path / "anexos"),
                                       att.stored_name))
    # Listagem no prontuário com miniatura (original via CSS, sem
    # Pillow) e abas do Bloco 5.
    html = client.get(f"/pacientes/{pid}/prontuario").get_data(as_text=True)
    assert "Periapical 36" in html and "Odontograma" in html
    assert "Anexos (1)" in html
    # Visualização inline + headers de segurança; download como anexo.
    resp = client.get(f"/pacientes/{pid}/anexos/{att.id}/arquivo")
    assert resp.status_code == 200 and resp.data == PNG
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert "no-store" in resp.headers["Cache-Control"]
    resp = client.get(f"/pacientes/{pid}/anexos/{att.id}/arquivo?download=1")
    assert "attachment" in resp.headers["Content-Disposition"]
    # Anexo de outro paciente na URL: 404 (sem vazar existência).
    other = seed_patient(app, "Outro")
    assert client.get(
        f"/pacientes/{other}/anexos/{att.id}/arquivo").status_code == 404


def test_upload_invalido_tipo_falso_e_grande(tmp_path):
    app = make_app(tmp_path, ATTACHMENT_MAX_BYTES=1024)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    # Executável renomeado e PNG com extensão de PDF: recusados.
    upload(client, pid, filename="virus.jpg", data=b"MZ" + b"\x00" * 64)
    upload(client, pid, filename="doc.pdf", data=PNG)
    upload(client, pid, filename="script.html", data=b"<html></html>")
    # Acima do limite configurado.
    upload(client, pid, filename="grande.png",
           data=PNG + b"\x00" * 2048)
    # Dente inválido.
    upload(client, pid, tooth="99")
    assert attachments(app, pid) == []
    assert os.listdir(str(tmp_path / "anexos")) == [] \
        if os.path.isdir(str(tmp_path / "anexos")) else True


def test_upload_pdf_dicom_e_vinculo_evolucao(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    other = seed_patient(app, "Outro")
    with app.app_context():
        db = app.extensions["db"]
        admin = db.scalar(select(User).where(User.username == "admin"))
        ev = Evolution(patient_id=pid, dentist_id=admin.id, tooth="36",
                       procedure="Endodontia", notes="Sessão 1")
        foreign = Evolution(patient_id=other, dentist_id=admin.id,
                            procedure="X", notes="Y")
        db.add_all([ev, foreign])
        db.commit()
        ev_id, foreign_id = ev.id, foreign.id
        db.remove()
    client = app.test_client()
    login(client)
    upload(client, pid, filename="laudo.pdf", data=PDF, category="exame",
           evolution_id=str(ev_id))
    upload(client, pid, filename="rx.dcm", data=DICOM)
    # Evolução de outro paciente: recusado.
    upload(client, pid, filename="x.png", evolution_id=str(foreign_id))
    rows = attachments(app, pid)
    assert len(rows) == 2
    assert rows[0].evolution_id == ev_id
    assert rows[0].content_type == "application/pdf"
    assert rows[1].content_type == "application/dicom"
    # DICOM sempre baixa (navegador não exibe).
    resp = client.get(f"/pacientes/{pid}/anexos/{rows[1].id}/arquivo")
    assert resp.status_code == 200
    assert "attachment" in resp.headers["Content-Disposition"]


def test_exclusao_logica_auditada(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    upload(client, pid)
    att = attachments(app, pid)[0]
    resp = client.post(f"/pacientes/{pid}/anexos/{att.id}/excluir",
                       data={"csrf": csrf(client,
                                          f"/pacientes/{pid}/prontuario"),
                             "reason": "arquivo duplicado"})
    assert resp.status_code == 302
    rows = attachments(app, pid)
    assert rows[0].deleted_at is not None
    assert rows[0].delete_reason == "arquivo duplicado"
    # Some da lista e do download; binário permanece no disco.
    html = client.get(f"/pacientes/{pid}/prontuario").get_data(as_text=True)
    assert "Anexos (0)" in html
    assert client.get(
        f"/pacientes/{pid}/anexos/{att.id}/arquivo").status_code == 404
    assert os.path.isfile(os.path.join(str(tmp_path / "anexos"),
                                       att.stored_name))
    with app.app_context():
        db = app.extensions["db"]
        actions = [a.action for a in db.scalars(select(AuditLog))]
        db.remove()
    assert "anexar arquivo" in actions and "excluir anexo" in actions


# ---------------- perfis ----------------

def test_perfis_sem_acesso_clinico_403(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    seed_user(app, "recep", "recepcao")
    seed_user(app, "finan", "financeiro")
    seed_user(app, "dent", "dentista")
    admin = app.test_client()
    login(admin)
    post_odonto(admin, pid)
    upload(admin, pid)
    att = attachments(app, pid)[0]
    entry = entries(app, pid)[0]

    for username in ("recep", "finan"):
        client = app.test_client()
        login(client, username, "senha-teste-123")
        token = csrf(client, "/")
        assert client.get(
            f"/pacientes/{pid}/odontograma").status_code == 403
        assert client.get(
            f"/pacientes/{pid}/prontuario").status_code == 403
        assert client.post(f"/pacientes/{pid}/odontograma", data={
            "csrf": token, "tooth": "36", "condition": "carie",
            "stage": "atual"}).status_code == 403
        assert client.post(
            f"/pacientes/{pid}/odontograma/{entry.id}/anular",
            data={"csrf": token}).status_code == 403
        assert client.get(
            f"/pacientes/{pid}/anexos/{att.id}/arquivo").status_code == 403
        assert client.post(
            f"/pacientes/{pid}/anexos/{att.id}/excluir",
            data={"csrf": token}).status_code == 403
        resp = client.post(f"/pacientes/{pid}/anexos", data={
            "csrf": token, "category": "foto",
            "arquivo": (io.BytesIO(PNG), "x.png")},
            content_type="multipart/form-data")
        assert resp.status_code == 403
    # Nada mudou pelas tentativas.
    assert len(entries(app, pid)) == 1
    assert attachments(app, pid)[0].deleted_at is None
    # Dentista acessa e edita normalmente.
    dent = app.test_client()
    login(dent, "dent", "senha-teste-123")
    assert dent.get(f"/pacientes/{pid}/odontograma").status_code == 200
    assert dent.get(
        f"/pacientes/{pid}/anexos/{att.id}/arquivo").status_code == 200
    post_odonto(dent, pid, tooth="46", condition="higido")
    assert len(entries(app, pid)) == 2


def test_exportacao_metadados_sem_binario(tmp_path):
    app = make_app(tmp_path)
    pid = seed_patient(app)
    client = app.test_client()
    login(client)
    post_odonto(client, pid)
    upload(client, pid, filename="segredo-rx.png")
    att = attachments(app, pid)[0]
    resp = client.get("/exportar")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
        assert "odontograma.csv" in names
        assert "anexos_metadados.csv" in names
        meta = zf.read("anexos_metadados.csv").decode("utf-8-sig")
        odonto = zf.read("odontograma.csv").decode("utf-8-sig")
        metadata = zf.read("metadados.json").decode("utf-8")
    assert att.sha256 in meta and "segredo-rx.png" in meta
    # Nem binário nem nome armazenado vazam na exportação.
    assert att.stored_name not in meta
    assert PNG[:8].decode("latin1") not in meta
    assert "36" in odonto and "carie" in odonto
    assert "ATTACHMENTS_DIR" in metadata
