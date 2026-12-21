"""Software de gestão para clínica odontológica — MVP + WhatsApp (incremento 2).

Stack: Python/Flask + SQLAlchemy. PostgreSQL em produção (Docker Compose),
SQLite para desenvolvimento/teste local. Interface server-side em pt-BR,
sem dependência de CDN.
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import struct
import time
import unicodedata
import urllib.error
import xml.etree.ElementTree as ET
import urllib.request
import zipfile
from urllib.parse import quote
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

import segno
from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_file, session, url_for)
from whatsapp import (CATEGORY_LABELS, DEMAND_STATUS, INTENTS,
                      OPPORTUNITY_STATUS, classify_intent, llm_reply,
                      normalize_phone_br, phones_match, sender_from_env)
from sqlalchemy import (BigInteger, Boolean, Date, DateTime, ForeignKey,
                        Integer, String, Text, create_engine, func, inspect,
                        select, text)
from sqlalchemy.orm import (DeclarativeBase, Mapped, mapped_column,
                            relationship, scoped_session, sessionmaker)
from werkzeug.security import check_password_hash, generate_password_hash

ROLES = {"admin": "Administrador", "recepcao": "Recepção",
         "dentista": "Dentista", "financeiro": "Financeiro/Estoque"}
APPT_STATUS = ["agendado", "confirmado", "atendido", "faltou", "cancelado"]
BUDGET_STATUS = ["rascunho", "apresentado", "aprovado", "recusado", "expirado"]
PAY_METHODS = ["Pix", "Dinheiro", "Cartão de crédito", "Cartão de débito",
               "Boleto", "Transferência", "Convênio"]
MOV_REASONS = ["uso em procedimento", "vencimento/descarte", "quebra/perda",
               "ajuste de inventário", "outro"]


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20), default="recepcao")
    password_hash: Mapped[str] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Incrementado a cada troca de senha: sessões antigas (outros
    # navegadores/dispositivos) deixam de valer na próxima requisição.
    session_version: Mapped[int] = mapped_column(Integer, default=0)
    # 2FA TOTP (Bloco 1): segredo base32 só é gravado após a confirmação
    # com um código válido; códigos de recuperação ficam só como hash.
    totp_secret: Mapped[str] = mapped_column(String(64), default="")
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_enabled_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    # JSON com os hashes (SHA-256) dos códigos de recuperação restantes.
    totp_recovery_hashes: Mapped[str] = mapped_column(Text, default="")
    # Último contador TOTP aceito: impede reuso do mesmo código (replay).
    totp_last_counter: Mapped[int] = mapped_column(BigInteger, default=-1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


class LoginAttempt(Base):
    """Tentativa de login malsucedida, gravada no banco para o limite
    valer entre workers do gunicorn e sobreviver a restart."""
    __tablename__ = "login_attempts"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(60), index=True)
    attempted_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)


class Patient(Base):
    __tablename__ = "patients"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), index=True)
    cpf: Mapped[str] = mapped_column(String(20), default="", index=True)
    birth_date: Mapped[date] = mapped_column(Date, nullable=True)
    phone: Mapped[str] = mapped_column(String(30), default="", index=True)
    email: Mapped[str] = mapped_column(String(160), default="")
    address: Mapped[str] = mapped_column(String(255), default="")
    payer_type: Mapped[str] = mapped_column(String(20), default="particular")
    insurer: Mapped[str] = mapped_column(String(120), default="")
    insurer_card: Mapped[str] = mapped_column(String(60), default="")
    # Bloco 3: vínculo com a operadora cadastrada (o texto `insurer`
    # continua como exibição/legado e é sincronizado com o nome dela).
    insurer_operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), nullable=True)
    insurer_card_expiry: Mapped[date] = mapped_column(Date, nullable=True)
    insurer_plan: Mapped[str] = mapped_column(String(120), default="")
    alerts: Mapped[str] = mapped_column(Text, default="")
    anamnesis: Mapped[str] = mapped_column(Text, default="")
    anamnesis_updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    consent_contact: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    appointments = relationship("Appointment", back_populates="patient")
    evolutions = relationship("Evolution", back_populates="patient")
    budgets = relationship("Budget", back_populates="patient")
    payments = relationship("Payment", back_populates="patient")
    insurer_operator = relationship("InsuranceOperator")


class Appointment(Base):
    __tablename__ = "appointments"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    dentist_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    starts_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    duration_min: Mapped[int] = mapped_column(Integer, default=30)
    procedure: Mapped[str] = mapped_column(String(160), default="")
    status: Mapped[str] = mapped_column(String(20), default="agendado")
    notes: Mapped[str] = mapped_column(Text, default="")
    confirmation_sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    confirmation_channel: Mapped[str] = mapped_column(String(20), default="")
    insurer_operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), nullable=True)
    patient = relationship("Patient", back_populates="appointments")
    dentist = relationship("User")
    insurer_operator = relationship("InsuranceOperator")
    @property
    def ends_at(self):
        return self.starts_at + timedelta(minutes=self.duration_min or 30)


class Evolution(Base):
    __tablename__ = "evolutions"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    dentist_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    tooth: Mapped[str] = mapped_column(String(20), default="")
    procedure: Mapped[str] = mapped_column(String(200), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    patient = relationship("Patient", back_populates="evolutions")
    dentist = relationship("User")


# ---------------- Bloco 5: odontograma e anexos ----------------
# Notação FDI. Permanente: quadrantes 1-4, dentes 1-8. Decídua:
# quadrantes 5-8, dentes 1-5.
FDI_PERMANENT = [f"{q}{d}" for q in (1, 2, 3, 4) for d in range(1, 9)]
FDI_DECIDUOUS = [f"{q}{d}" for q in (5, 6, 7, 8) for d in range(1, 6)]
FDI_ALL = set(FDI_PERMANENT + FDI_DECIDUOUS)
# Linhas do desenho (vista de frente para o paciente: o lado direito
# dele aparece à esquerda da tela).
ODONTO_ROWS = {
    "permanente": [
        [str(n) for n in range(18, 10, -1)] + [str(n) for n in range(21, 29)],
        [str(n) for n in range(48, 40, -1)] + [str(n) for n in range(31, 39)],
    ],
    "decidua": [
        [str(n) for n in range(55, 50, -1)] + [str(n) for n in range(61, 66)],
        [str(n) for n in range(85, 80, -1)] + [str(n) for n in range(71, 76)],
    ],
}
# Faces: V vestibular, L lingual/palatina, M mesial, D distal,
# O oclusal, I incisal.
TOOTH_FACES = {"V": "Vestibular", "L": "Lingual/palatina", "M": "Mesial",
               "D": "Distal", "O": "Oclusal", "I": "Incisal"}
# Condição -> (rótulo, cor do desenho). A cor é só apresentação; o
# registro guarda a chave.
TOOTH_CONDITIONS = {
    "higido": ("Hígido", "#ffffff"),
    "carie": ("Cárie", "#e5484d"),
    "restauracao": ("Restauração", "#3e7cb1"),
    "selante": ("Selante", "#7fb069"),
    "fratura": ("Fratura", "#9c6644"),
    "endodontia": ("Endodontia (canal tratado)", "#c04df9"),
    "coroa": ("Coroa", "#e0a800"),
    "protese": ("Prótese", "#17a2b8"),
    "implante": ("Implante", "#6c5ce7"),
    "ausente": ("Ausente", "#adb5bd"),
    "extracao_indicada": ("Extração indicada", "#fd7e14"),
    "resto_radicular": ("Resto radicular", "#868e96"),
    "incluso": ("Incluso/impactado", "#f2c9e0"),
    "outro": ("Outro (ver observação)", "#ced4da"),
}
# Etapa do registro: "atual" = condição observada; "planejado" =
# procedimento a fazer (não muda o estado atual); "executado" =
# procedimento feito (passa a ser o estado atual).
ODONTO_STAGES = {"atual": "Condição atual", "planejado": "Planejado",
                 "executado": "Executado"}
ATTACHMENT_CATEGORIES = {"foto": "Foto", "radiografia": "Radiografia",
                         "documento": "Documento", "exame": "Exame",
                         "outro": "Outro"}
# Extensão aceita -> (tipo detectado pelos magic bytes, content-type).
ATTACHMENT_TYPES = {
    ".jpg": ("jpeg", "image/jpeg"), ".jpeg": ("jpeg", "image/jpeg"),
    ".png": ("png", "image/png"), ".webp": ("webp", "image/webp"),
    ".pdf": ("pdf", "application/pdf"),
    ".dcm": ("dicom", "application/dicom"),
    ".dicom": ("dicom", "application/dicom"),
}
ATTACHMENT_CANONICAL_EXT = {"jpeg": ".jpg", "png": ".png", "webp": ".webp",
                            "pdf": ".pdf", "dicom": ".dcm"}


class OdontogramEntry(Base):
    """Um lançamento do odontograma (histórico é a fonte da verdade).

    O estado atual de cada dente/face é derivado do lançamento mais
    recente não anulado com etapa atual/executado (ver
    odontogram_state). Correção = anular com motivo e lançar de novo;
    nada é apagado nem editado no lugar.
    """
    __tablename__ = "odontogram_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    tooth: Mapped[str] = mapped_column(String(2), index=True)
    # Faces separadas por vírgula (ex.: "O,V"); vazio = dente inteiro.
    faces: Mapped[str] = mapped_column(String(20), default="")
    condition: Mapped[str] = mapped_column(String(30), default="higido")
    stage: Mapped[str] = mapped_column(String(20), default="atual")
    procedure: Mapped[str] = mapped_column(String(200), default="")
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True)
    evolution_id: Mapped[int] = mapped_column(ForeignKey("evolutions.id"),
                                              nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    voided_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    voided_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                           nullable=True)
    void_reason: Mapped[str] = mapped_column(String(255), default="")
    patient = relationship("Patient")
    budget = relationship("Budget")
    evolution = relationship("Evolution")
    author = relationship("User", foreign_keys=[created_by])
    voider = relationship("User", foreign_keys=[voided_by])

    @property
    def face_list(self):
        return [f for f in (self.faces or "").split(",") if f]

    @property
    def condition_label(self):
        return TOOTH_CONDITIONS.get(self.condition, (self.condition, ""))[0]

    @property
    def stage_label(self):
        return ODONTO_STAGES.get(self.stage, self.stage)


class PatientAttachment(Base):
    """Anexo do prontuário (foto/radiografia/PDF/DICOM).

    O binário fica fora de static/, em ATTACHMENTS_DIR, com nome
    aleatório (stored_name) — nunca URL pública/adivinhável; o acesso
    é sempre pela rota autenticada. Exclusão é lógica: o arquivo
    permanece no disco para eventual recuperação/auditoria e a purga
    definitiva é manual, fora do sistema.
    """
    __tablename__ = "patient_attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    evolution_id: Mapped[int] = mapped_column(ForeignKey("evolutions.id"),
                                              nullable=True)
    tooth: Mapped[str] = mapped_column(String(2), default="")
    category: Mapped[str] = mapped_column(String(20), default="outro")
    description: Mapped[str] = mapped_column(String(255), default="")
    original_name: Mapped[str] = mapped_column(String(255), default="")
    stored_name: Mapped[str] = mapped_column(String(80), unique=True)
    thumb_name: Mapped[str] = mapped_column(String(80), default="")
    content_type: Mapped[str] = mapped_column(String(60), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    uploaded_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                             nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    deleted_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    deleted_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    delete_reason: Mapped[str] = mapped_column(String(255), default="")
    patient = relationship("Patient")
    evolution = relationship("Evolution")
    uploader = relationship("User", foreign_keys=[uploaded_by])
    deleter = relationship("User", foreign_keys=[deleted_by])

    @property
    def category_label(self):
        return ATTACHMENT_CATEGORIES.get(self.category, self.category)

    @property
    def is_image(self):
        return self.content_type in ("image/jpeg", "image/png",
                                     "image/webp")


def odontogram_state(entries):
    """Estado atual derivado do histórico, por dente.

    Retorna {dente: {"faces": {face: lançamento}, "whole": último
    lançamento de dente inteiro, "last": lançamento vigente mais
    recente, "planned": [lançamentos planejados vigentes]}}.
    Lançamento de dente inteiro pinta todas as faces; lançamento de
    face posterior sobrescreve só aquela face (e vice-versa).
    Planejado não altera o estado: fica listado à parte.
    """
    state = {}
    ordered = sorted(
        (e for e in entries if not e.voided_at),
        key=lambda e: (e.created_at or datetime.min, e.id or 0))
    for entry in ordered:
        tooth_state = state.setdefault(
            entry.tooth, {"faces": {}, "whole": None, "last": None,
                          "planned": []})
        if entry.stage == "planejado":
            tooth_state["planned"].append(entry)
            continue
        tooth_state["last"] = entry
        if entry.face_list:
            for face in entry.face_list:
                tooth_state["faces"][face] = entry
        else:
            tooth_state["whole"] = entry
            for face in TOOTH_FACES:
                tooth_state["faces"][face] = entry
    return state


def tooth_face_layout(tooth):
    """Posição no desenho -> face. Superior: vestibular em cima;
    inferior: vestibular embaixo. Mesial sempre voltada para a linha
    média (quadrantes direitos 1/4/5/8 ficam à esquerda da tela)."""
    quadrant, position = int(tooth[0]), int(tooth[1])
    upper = quadrant in (1, 2, 5, 6)
    right_side = quadrant in (1, 4, 5, 8)
    return {
        "top": "V" if upper else "L",
        "bottom": "L" if upper else "V",
        "left": "D" if right_side else "M",
        "right": "M" if right_side else "D",
        "center": "I" if position <= 3 else "O",
    }


def detect_attachment_type(filename, data):
    """Valida extensão + magic bytes. Retorna (extensão canônica,
    content-type) ou None se o conteúdo não bate com a extensão —
    renomear um executável para .jpg não passa."""
    ext = os.path.splitext(filename or "")[1].lower()
    expected = ATTACHMENT_TYPES.get(ext)
    if not expected or not data:
        return None
    kind, content_type = expected
    if kind == "jpeg":
        ok = data[:3] == b"\xff\xd8\xff"
    elif kind == "png":
        ok = data[:8] == b"\x89PNG\r\n\x1a\n"
    elif kind == "webp":
        ok = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    elif kind == "pdf":
        ok = data[:5] == b"%PDF-"
    elif kind == "dicom":
        # DICOM PS3.10: preâmbulo de 128 bytes + "DICM". Arquivo sem
        # preâmbulo (formato antigo/cru de alguns sensores) é recusado
        # de propósito; exporte do software do sensor em DICOM padrão
        # ou como JPG/PNG.
        ok = len(data) > 132 and data[128:132] == b"DICM"
    else:
        ok = False
    if not ok:
        return None
    return ATTACHMENT_CANONICAL_EXT[kind], content_type


class Budget(Base):
    __tablename__ = "budgets"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    insurer_operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="rascunho")
    notes: Mapped[str] = mapped_column(Text, default="")
    # Bloco 4 (CRM): funil. `status` continua existindo (compatível com
    # convênio/Pix/assinatura); `funnel_stage` é a etapa do funil e os
    # dois são sincronizados nas rotas (ver CRM_STAGE_FROM_STATUS).
    funnel_stage: Mapped[str] = mapped_column(String(20), default="")
    stage_changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    dentist_id: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    origin: Mapped[str] = mapped_column(String(30), default="balcao")
    lost_reason: Mapped[str] = mapped_column(String(40), default="")
    lost_reason_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    patient = relationship("Patient", back_populates="budgets")
    insurer_operator = relationship("InsuranceOperator")
    dentist = relationship("User")
    items = relationship("BudgetItem", back_populates="budget",
                         cascade="all, delete-orphan", lazy="selectin")
    @property
    def total_cents(self):
        return sum(i.qty * i.unit_cents for i in self.items)


class BudgetItem(Base):
    __tablename__ = "budget_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"))
    description: Mapped[str] = mapped_column(String(200))
    # Código TUSS do procedimento (Bloco 3): usado ao gerar a guia.
    tuss_code: Mapped[str] = mapped_column(String(20), default="")
    tooth: Mapped[str] = mapped_column(String(20), default="")
    qty: Mapped[int] = mapped_column(Integer, default=1)
    unit_cents: Mapped[int] = mapped_column(Integer, default=0)
    budget = relationship("Budget", back_populates="items")


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"), nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(40), default="Pix")
    paid_at: Mapped[date] = mapped_column(Date, default=date.today)
    notes: Mapped[str] = mapped_column(String(255), default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    patient = relationship("Patient", back_populates="payments")
    budget = relationship("Budget")


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(180), index=True)
    category: Mapped[str] = mapped_column(String(80), default="")
    unit: Mapped[str] = mapped_column(String(40), default="unidade")
    min_stock: Mapped[int] = mapped_column(Integer, default=0)
    location: Mapped[str] = mapped_column(String(80), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    lots = relationship("StockLot", back_populates="product")
    @property
    def balance(self):
        return sum(l.qty_balance for l in self.lots)


class StockLot(Base):
    __tablename__ = "stock_lots"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    batch: Mapped[str] = mapped_column(String(80), default="")
    expiry: Mapped[date] = mapped_column(Date, nullable=True)
    supplier: Mapped[str] = mapped_column(String(160), default="")
    unit_cost_cents: Mapped[int] = mapped_column(Integer, default=0)
    qty_in: Mapped[int] = mapped_column(Integer, default=0)
    qty_balance: Mapped[int] = mapped_column(Integer, default=0)
    received_at: Mapped[date] = mapped_column(Date, default=date.today)
    product = relationship("Product", back_populates="lots")


class StockMovement(Base):
    __tablename__ = "stock_movements"
    id: Mapped[int] = mapped_column(primary_key=True)
    lot_id: Mapped[int] = mapped_column(ForeignKey("stock_lots.id"))
    kind: Mapped[str] = mapped_column(String(10))  # entrada | baixa
    qty: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(80), default="")
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    lot = relationship("StockLot")
    user = relationship("User")


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(80))
    entity: Mapped[str] = mapped_column(String(80), default="")
    entity_id: Mapped[int] = mapped_column(Integer, nullable=True)
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    user = relationship("User")


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class WaConversation(Base):
    """Conversa de WhatsApp (um número = uma conversa)."""
    __tablename__ = "wa_conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    contact_name: Mapped[str] = mapped_column(String(160), default="")
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), nullable=True)
    automation_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    last_inbound_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    patient = relationship("Patient")
    messages = relationship("WaMessage", back_populates="conversation",
                            order_by="WaMessage.id")
    demands = relationship("WaDemand", back_populates="conversation",
                           order_by="WaDemand.id.desc()")
    opportunities = relationship("WaOpportunity", back_populates="conversation",
                                 order_by="WaOpportunity.id.desc()")

    @property
    def display_name(self):
        if self.patient:
            return self.patient.name
        return self.contact_name or self.phone

    @property
    def in_24h_window(self):
        return bool(self.last_inbound_at and
                    _now() - self.last_inbound_at < timedelta(hours=24))

    @property
    def open_demand(self):
        for d in self.demands:
            if d.status not in ("resolvida", "cancelada"):
                return d
        return None


class WaMessage(Base):
    __tablename__ = "wa_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("wa_conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    wamid: Mapped[str] = mapped_column(String(120), unique=True, nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="text")
    body: Mapped[str] = mapped_column(Text, default="")
    intent: Mapped[str] = mapped_column(String(30), default="")
    # recebida | enviada | simulada | pendente | entregue | lida | falhou
    status: Mapped[str] = mapped_column(String(20), default="recebida")
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.id"), nullable=True)
    sent_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    conversation = relationship("WaConversation", back_populates="messages")
    sender = relationship("User")


class WaDemand(Base):
    """Demanda triada a partir de uma conversa."""
    __tablename__ = "wa_demands"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("wa_conversations.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), nullable=True)
    category: Mapped[str] = mapped_column(String(20), default="outro")
    status: Mapped[str] = mapped_column(String(30), default="nova")
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    summary: Mapped[str] = mapped_column(Text, default="")
    assigned_to: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    conversation = relationship("WaConversation", back_populates="demands")
    patient = relationship("Patient")
    assignee = relationship("User")
    appointment = relationship("Appointment")


class WaOpportunity(Base):
    """Oportunidade de orçamento nascida de uma conversa."""
    __tablename__ = "wa_opportunities"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("wa_conversations.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), nullable=True)
    interest: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(30), default="novo")
    estimated_cents: Mapped[int] = mapped_column(Integer, nullable=True)
    follow_up_date: Mapped[date] = mapped_column(Date, nullable=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"), nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    conversation = relationship("WaConversation", back_populates="opportunities")
    patient = relationship("Patient")
    budget = relationship("Budget")


# ---------------- Bloco 4: CRM ----------------
# Etapas fixas do funil (sensatas p/ clínica pequena; configuráveis no
# sentido de prazos/limites por env — a lista em si é fixa de propósito,
# para conversão/relatório não quebrarem a cada renomeação).
CRM_STAGES = ["novo", "contatado", "negociacao", "aprovado", "perdido",
              "concluido"]
CRM_STAGE_LABELS = {"novo": "Novo", "contatado": "Contatado",
                    "negociacao": "Negociação", "aprovado": "Aprovado",
                    "perdido": "Perdido", "concluido": "Concluído"}
CRM_OPEN_STAGES = ["novo", "contatado", "negociacao"]
# Mapeamento status legado <-> etapa, sem quebrar quem usa `status`
# (guia de convênio exige aprovado; Pix/assinatura leem o status).
CRM_STAGE_FROM_STATUS = {"rascunho": "novo", "apresentado": "contatado",
                         "aprovado": "aprovado", "recusado": "perdido",
                         "expirado": "perdido"}
CRM_STATUS_FROM_STAGE = {"novo": "rascunho", "contatado": "apresentado",
                         "negociacao": "apresentado",
                         "aprovado": "aprovado", "perdido": "recusado",
                         "concluido": "aprovado"}
CRM_LOST_REASONS = ["preco", "sem_resposta", "fez_em_outro_lugar",
                    "adiou", "sem_convenio", "medo_desconforto", "outro"]
CRM_LOST_REASON_LABELS = {
    "preco": "Preço", "sem_resposta": "Sem resposta do paciente",
    "fez_em_outro_lugar": "Fez em outro lugar", "adiou": "Adiou o tratamento",
    "sem_convenio": "Convênio não cobriu", "medo_desconforto": "Medo/desconforto",
    "outro": "Outro"}
CRM_ORIGINS = ["balcao", "whatsapp", "indicacao", "instagram", "convenio",
               "recall", "outro"]
CRM_ORIGIN_LABELS = {"balcao": "Balcão/presencial", "whatsapp": "WhatsApp",
                     "indicacao": "Indicação", "instagram": "Instagram",
                     "convenio": "Convênio", "recall": "Recall/resgate",
                     "outro": "Outro"}
CRM_SEGMENTS = ["ultima_visita", "tratamento_incompleto",
                "orcamento_parado", "falta_recente", "aniversario"]
CRM_SEGMENT_LABELS = {
    "ultima_visita": "Última visita há muito tempo",
    "tratamento_incompleto": "Orçamento aprovado sem agendar",
    "orcamento_parado": "Orçamento parado no funil",
    "falta_recente": "Faltou e não remarcou",
    "aniversario": "Aniversário próximo"}
CRM_RECIPIENT_STATUS = ["pendente", "bloqueado", "falhou", "enviado",
                        "simulado", "respondeu", "agendou", "converteu"]
WAITLIST_PRIORITIES = ["baixa", "normal", "alta", "urgente"]
WAITLIST_PERIODS = {"qualquer": "Qualquer período", "manha": "Manhã",
                    "tarde": "Tarde", "noite": "Noite"}
# Texto padrão de recall: sem diagnóstico, sem preço fechado, com saída
# (PARAR = opt-out) e oferta de humano. Editável por campanha; a clínica
# deve aprovar o texto final (pendência registrada no roadmap).
CRM_DEFAULT_RECALL_MESSAGE = (
    "Olá, {nome}! Aqui é da {clinica}. Faz um tempo desde a sua última "
    "visita e queremos saber como você está. Se quiser, podemos agendar "
    "uma revisão/avaliação — é só responder por aqui com o período que "
    "prefere, ou responder *atendente* para falar com nossa equipe. "
    "Se não quiser receber estas mensagens, responda PARAR.")


class BudgetStageEvent(Base):
    """Histórico de etapas do funil (tempo parado/conversão honestos)."""
    __tablename__ = "budget_stage_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"), index=True)
    from_stage: Mapped[str] = mapped_column(String(20), default="")
    to_stage: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(String(255), default="")
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    budget = relationship("Budget")
    user = relationship("User")


class CrmTask(Base):
    """Tarefa/follow-up do CRM (orçamento e/ou paciente)."""
    __tablename__ = "crm_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True, index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200))
    assigned_to: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                             nullable=True)
    due_date: Mapped[date] = mapped_column(Date, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="aberta")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    budget = relationship("Budget")
    patient = relationship("Patient")
    assignee = relationship("User", foreign_keys=[assigned_to])
    creator = relationship("User", foreign_keys=[created_by])

    @property
    def overdue(self):
        return bool(self.status == "aberta" and self.due_date
                    and self.due_date < date.today())


class RecallCampaign(Base):
    """Campanha de recall/resgate consentido (WhatsApp)."""
    __tablename__ = "recall_campaigns"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    segment: Mapped[str] = mapped_column(String(40))
    message_template: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="enviada")
    send_limit: Mapped[int] = mapped_column(Integer, default=50)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    creator = relationship("User")
    recipients = relationship("RecallRecipient", back_populates="campaign",
                              order_by="RecallRecipient.id",
                              lazy="selectin")


class RecallRecipient(Base):
    """Registro por paciente da campanha (enviado/respondeu/agendou/
    converteu, ou bloqueado com o motivo — nunca some em silêncio)."""
    __tablename__ = "recall_recipients"
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("recall_campaigns.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    status: Mapped[str] = mapped_column(String(20), default="pendente")
    blocked_reason: Mapped[str] = mapped_column(String(255), default="")
    detail: Mapped[str] = mapped_column(String(255), default="")
    wa_message_id: Mapped[int] = mapped_column(
        ForeignKey("wa_messages.id"), nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    responded_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id"), nullable=True)
    converted_budget_id: Mapped[int] = mapped_column(
        ForeignKey("budgets.id"), nullable=True)
    converted_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    campaign = relationship("RecallCampaign", back_populates="recipients")
    patient = relationship("Patient")


class WaitlistEntry(Base):
    """Paciente na lista de espera da agenda."""
    __tablename__ = "waitlist_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    dentist_id: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    procedure: Mapped[str] = mapped_column(String(160), default="")
    window_start: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    window_end: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    preferred_period: Mapped[str] = mapped_column(String(20),
                                                  default="qualquer")
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    # aguardando | ofertado | agendado | cancelado
    status: Mapped[str] = mapped_column(String(20), default="aguardando")
    # Recepção confirma que o paciente pediu para ser chamado p/ encaixe.
    consent_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    patient = relationship("Patient")
    dentist = relationship("User", foreign_keys=[dentist_id])
    offers = relationship("WaitlistOffer", back_populates="entry",
                          order_by="WaitlistOffer.id.desc()",
                          lazy="selectin")


class WaitlistOffer(Base):
    """Oferta de encaixe (horário que abriu) para quem espera."""
    __tablename__ = "waitlist_offers"
    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("waitlist_entries.id"),
                                          index=True)
    # Consulta cancelada que abriu o horário (quando veio de cancelamento).
    source_appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id"), nullable=True)
    dentist_id: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    offered_starts_at: Mapped[datetime] = mapped_column(DateTime)
    duration_min: Mapped[int] = mapped_column(Integer, default=30)
    procedure: Mapped[str] = mapped_column(String(160), default="")
    # pendente | aceita | recusada | expirada | cancelada
    status: Mapped[str] = mapped_column(String(20), default="pendente")
    # enviada | simulada | bloqueada | falhou | nao_enviada
    send_status: Mapped[str] = mapped_column(String(20), default="nao_enviada")
    send_detail: Mapped[str] = mapped_column(String(255), default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    responded_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id"), nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    entry = relationship("WaitlistEntry", back_populates="offers")
    dentist = relationship("User", foreign_keys=[dentist_id])



# ---------------- Bloco 2: dinheiro/documento ----------------
PIX_CHARGE_STATUS = ["pendente", "paga", "cancelada", "erro"]
STATEMENT_STATUS = ["pendente", "conciliado", "ignorado"]
NFSE_STATUS = ["pendente", "enviada", "autorizada", "erro", "cancelada"]
SIGNATURE_STATUS = ["pendente", "assinado", "expirado", "cancelado"]
SIGNATURE_KINDS = {"termo": "Termo de consentimento",
                   "orcamento": "Orçamento",
                   "outro": "Documento"}


class PixCharge(Base):
    """Cobrança Pix vinculada a paciente/orçamento.

    Modo manual: payload BR Code gerado localmente com a chave da
    clínica (PIX_KEY); a baixa é manual ou pela conciliação.
    Modo provedor: cobrança criada no provedor configurado por env;
    a baixa vem do webhook (fail-closed) ou da consulta de status.
    A baixa cria um Payment (financeiro) uma única vez.
    """
    __tablename__ = "pix_charges"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"),
                                            nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(String(255), default="")
    due_date: Mapped[date] = mapped_column(Date, nullable=True)
    txid: Mapped[str] = mapped_column(String(35), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(40), default="manual")
    provider_charge_id: Mapped[str] = mapped_column(String(120), default="",
                                                    index=True)
    status: Mapped[str] = mapped_column(String(20), default="pendente",
                                        index=True)
    payload: Mapped[str] = mapped_column(Text, default="")  # copia e cola
    end_to_end_id: Mapped[str] = mapped_column(String(64), default="")
    provider_error: Mapped[str] = mapped_column(Text, default="")
    paid_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    patient = relationship("Patient")
    budget = relationship("Budget")
    payment = relationship("Payment")

    @property
    def overdue(self):
        return bool(self.status == "pendente" and self.due_date
                    and self.due_date < date.today())


class BankStatementEntry(Base):
    """Lançamento de extrato importado (OFX/CSV) para conciliação.

    fingerprint evita importar o mesmo lançamento duas vezes ao
    reimportar o mesmo arquivo. O casamento confirmado aponta para
    um Payment (existente ou criado na baixa da cobrança/orçamento).
    """
    __tablename__ = "bank_statement_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True,
                                             index=True)
    source_format: Mapped[str] = mapped_column(String(10), default="CSV")
    external_id: Mapped[str] = mapped_column(String(120), default="")
    posted_at: Mapped[date] = mapped_column(Date, index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)  # sinal: + crédito
    description: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(20), default="pendente",
                                        index=True)
    matched_payment_id: Mapped[int] = mapped_column(
        ForeignKey("payments.id"), nullable=True)
    matched_charge_id: Mapped[int] = mapped_column(
        ForeignKey("pix_charges.id"), nullable=True)
    imported_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                             nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    matched_payment = relationship("Payment")
    matched_charge = relationship("PixCharge")


class NfseInvoice(Base):
    """Fila de NFS-e a partir de pagamento/orçamento.

    Sem provedor configurado fica em fila (pendente) para emissão
    manual no portal da prefeitura, com registro do número manual.
    Com provedor agregador (env), envio/consulta/cancelamento usam
    o cliente HTTP genérico documentado no README.
    """
    __tablename__ = "nfse_invoices"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"),
                                            nullable=True)
    taker_name: Mapped[str] = mapped_column(String(160), default="")
    taker_document: Mapped[str] = mapped_column(String(20), default="")
    taker_email: Mapped[str] = mapped_column(String(160), default="")
    service_description: Mapped[str] = mapped_column(String(255),
                                                     default="")
    service_code: Mapped[str] = mapped_column(String(20), default="")
    municipality_code: Mapped[str] = mapped_column(String(10), default="")
    amount_cents: Mapped[int] = mapped_column(Integer)
    iss_rate_bps: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pendente",
                                        index=True)
    provider: Mapped[str] = mapped_column(String(40), default="manual")
    provider_id: Mapped[str] = mapped_column(String(120), default="",
                                             index=True)
    number: Mapped[str] = mapped_column(String(40), default="")
    verification_code: Mapped[str] = mapped_column(String(80), default="")
    document_url: Mapped[str] = mapped_column(String(500), default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    authorized_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    patient = relationship("Patient")
    budget = relationship("Budget")
    payment = relationship("Payment")

    @property
    def iss_cents(self):
        return round(self.amount_cents * (self.iss_rate_bps or 0) / 10000)


class SignableDocument(Base):
    """Documento para aceite eletrônico registrado (modo interno) ou
    assinatura em provedor externo configurado por env.

    O token do link público é guardado só como hash SHA-256 e vale
    uma única vez: depois de assinado/expirado/cancelado o link não
    aceita novo aceite. O modo interno NÃO é assinatura qualificada
    ICP-Brasil — isso fica escrito no documento e na tela pública.
    """
    __tablename__ = "signable_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            nullable=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="termo")
    title: Mapped[str] = mapped_column(String(200), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(20), default="pendente",
                                        index=True)
    token_hash: Mapped[str] = mapped_column(String(64), default="",
                                            index=True)
    token_expires_at: Mapped[datetime] = mapped_column(DateTime,
                                                       nullable=True)
    provider: Mapped[str] = mapped_column(String(40), default="interno")
    provider_id: Mapped[str] = mapped_column(String(120), default="")
    external_url: Mapped[str] = mapped_column(String(500), default="")
    provider_error: Mapped[str] = mapped_column(Text, default="")
    signer_name: Mapped[str] = mapped_column(String(160), default="")
    signer_cpf: Mapped[str] = mapped_column(String(14), default="")
    signed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    signed_ip: Mapped[str] = mapped_column(String(64), default="")
    signed_user_agent: Mapped[str] = mapped_column(String(255), default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    patient = relationship("Patient")
    budget = relationship("Budget")

    @property
    def expired(self):
        return bool(self.status == "pendente" and self.token_expires_at
                    and _now() > self.token_expires_at)

    @property
    def display_status(self):
        return "expirado" if self.expired else self.status

# ---------------- Bloco 3: convênio sem glosa evitável ----------------
ELIGIBILITY_RESULTS = ["elegivel", "inelegivel", "erro"]
AUTHORIZATION_STATUS = ["solicitada", "autorizada", "negada", "vencida",
                        "cancelada", "erro"]
GUIDE_STATUS = ["rascunho", "pronta", "enviada", "paga", "parcial",
                "glosada", "cancelada", "erro"]
BATCH_STATUS = ["aberto", "fechado", "enviado", "retornado", "erro"]
GLOSA_STATUS = ["aberta", "em_recurso", "deferida", "indeferida",
                "encerrada"]
APPEAL_STATUS = ["rascunho", "enviado", "deferido", "indeferido"]
# Teto do lote TISS: até 100 guias do mesmo tipo por lote (ANS).
TISS_BATCH_MAX_GUIDES = 100


class InsuranceOperator(Base):
    """Operadora de convênio cadastrada, com prazos e regras.

    Os prazos (dias) alimentam a validação pré-envio e os alertas:
    autorização (validade padrão), envio da guia após o atendimento
    e recurso de glosa após a notificação.
    """
    __tablename__ = "insurance_operators"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), index=True)
    ans_registry: Mapped[str] = mapped_column(String(20), default="")
    # Código do prestador (a clínica) nesta operadora — vai no XML.
    provider_code: Mapped[str] = mapped_column(String(40), default="")
    requires_prior_auth: Mapped[bool] = mapped_column(Boolean,
                                                      default=True)
    auth_deadline_days: Mapped[int] = mapped_column(Integer, default=30)
    submission_deadline_days: Mapped[int] = mapped_column(Integer,
                                                          default=30)
    appeal_deadline_days: Mapped[int] = mapped_column(Integer, default=30)
    waiting_period_notes: Mapped[str] = mapped_column(Text, default="")
    required_documents: Mapped[str] = mapped_column(Text, default="")
    portal_url: Mapped[str] = mapped_column(String(500), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    procedures = relationship("InsuranceProcedure",
                              back_populates="operator",
                              cascade="all, delete-orphan",
                              lazy="selectin",
                              order_by="InsuranceProcedure.tuss_code")


class InsuranceProcedure(Base):
    """Item da tabela de procedimentos da operadora (TUSS + valor)."""
    __tablename__ = "insurance_procedures"
    id: Mapped[int] = mapped_column(primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), index=True)
    tuss_code: Mapped[str] = mapped_column(String(20), index=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    value_cents: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    operator = relationship("InsuranceOperator",
                            back_populates="procedures")


class EligibilityCheck(Base):
    """Verificação de elegibilidade registrada (manual ou via API)."""
    __tablename__ = "insurance_eligibility_checks"
    id: Mapped[int] = mapped_column(primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    result: Mapped[str] = mapped_column(String(20), default="elegivel")
    protocol: Mapped[str] = mapped_column(String(80), default="")
    source: Mapped[str] = mapped_column(String(20), default="manual")
    details: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    operator = relationship("InsuranceOperator")
    patient = relationship("Patient")


class AuthorizationRequest(Base):
    """Solicitação de autorização prévia (manual registrada ou API)."""
    __tablename__ = "insurance_authorizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id"), nullable=True)
    tuss_code: Mapped[str] = mapped_column(String(20), default="")
    description: Mapped[str] = mapped_column(String(255), default="")
    qty: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="solicitada",
                                        index=True)
    guide_number: Mapped[str] = mapped_column(String(60), default="")
    protocol: Mapped[str] = mapped_column(String(80), default="")
    source: Mapped[str] = mapped_column(String(20), default="manual")
    provider_id: Mapped[str] = mapped_column(String(120), default="",
                                             index=True)
    requested_at: Mapped[date] = mapped_column(Date, default=date.today)
    valid_until: Mapped[date] = mapped_column(Date, nullable=True)
    error_message: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    operator = relationship("InsuranceOperator")
    patient = relationship("Patient")
    budget = relationship("Budget")
    appointment = relationship("Appointment")

    @property
    def display_status(self):
        if (self.status == "autorizada" and self.valid_until
                and self.valid_until < date.today()):
            return "vencida"
        return self.status

    def expiring_in(self, days):
        return bool(self.display_status == "autorizada"
                    and self.valid_until
                    and date.today() <= self.valid_until
                    <= date.today() + timedelta(days=days))


class InsuranceBatch(Base):
    """Lote de guias TISS (um tipo de guia, até 100 por lote)."""
    __tablename__ = "insurance_batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), index=True)
    number: Mapped[str] = mapped_column(String(40), unique=True,
                                        index=True)
    status: Mapped[str] = mapped_column(String(20), default="aberto",
                                        index=True)
    protocol: Mapped[str] = mapped_column(String(80), default="")
    submitted_at: Mapped[date] = mapped_column(Date, nullable=True)
    returned_at: Mapped[date] = mapped_column(Date, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    operator = relationship("InsuranceOperator")
    guides = relationship("InsuranceGuide", back_populates="batch",
                          lazy="selectin")

    @property
    def total_cents(self):
        return sum(g.total_cents for g in self.guides)


class InsuranceGuide(Base):
    """Guia de tratamento odontológico (GTO/TISS) a faturar.

    Nasce de orçamento/atendimento autorizado (ou manual), passa
    pela validação pré-envio, entra num lote, é enviada (XML ou
    portal) e a baixa do recebimento cria um Payment "Convênio"
    vinculado ao orçamento.
    """
    __tablename__ = "insurance_guides"
    id: Mapped[int] = mapped_column(primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_operators.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            index=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"),
                                           nullable=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id"), nullable=True)
    authorization_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_authorizations.id"), nullable=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_batches.id"), nullable=True, index=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"),
                                            nullable=True)
    guide_number: Mapped[str] = mapped_column(String(60), unique=True,
                                              index=True)
    status: Mapped[str] = mapped_column(String(20), default="rascunho",
                                        index=True)
    service_date: Mapped[date] = mapped_column(Date, default=date.today)
    received_cents: Mapped[int] = mapped_column(Integer, default=0)
    protocol: Mapped[str] = mapped_column(String(80), default="")
    submitted_at: Mapped[date] = mapped_column(Date, nullable=True)
    returned_at: Mapped[date] = mapped_column(Date, nullable=True)
    return_status: Mapped[str] = mapped_column(String(60), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    operator = relationship("InsuranceOperator")
    patient = relationship("Patient")
    budget = relationship("Budget")
    appointment = relationship("Appointment")
    authorization = relationship("AuthorizationRequest")
    batch = relationship("InsuranceBatch", back_populates="guides")
    payment = relationship("Payment")
    items = relationship("InsuranceGuideItem", back_populates="guide",
                         cascade="all, delete-orphan", lazy="selectin")
    glosas = relationship("InsuranceGlosa", back_populates="guide",
                          lazy="selectin")

    @property
    def total_cents(self):
        return sum(i.qty * i.unit_cents for i in self.items)

    @property
    def submission_deadline(self):
        if self.operator and self.service_date:
            return self.service_date + timedelta(
                days=self.operator.submission_deadline_days or 0)
        return None


class InsuranceGuideItem(Base):
    __tablename__ = "insurance_guide_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    guide_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_guides.id"), index=True)
    tuss_code: Mapped[str] = mapped_column(String(20), default="")
    description: Mapped[str] = mapped_column(String(255), default="")
    tooth: Mapped[str] = mapped_column(String(20), default="")
    face: Mapped[str] = mapped_column(String(20), default="")
    qty: Mapped[int] = mapped_column(Integer, default=1)
    unit_cents: Mapped[int] = mapped_column(Integer, default=0)
    guide = relationship("InsuranceGuide", back_populates="items")

    @property
    def total_cents(self):
        return self.qty * self.unit_cents


class InsuranceGlosa(Base):
    """Glosa apontada pela operadora, com prazo de recurso e alerta."""
    __tablename__ = "insurance_glosas"
    id: Mapped[int] = mapped_column(primary_key=True)
    guide_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_guides.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    reason_code: Mapped[str] = mapped_column(String(20), default="")
    reason_description: Mapped[str] = mapped_column(String(500),
                                                    default="")
    notified_at: Mapped[date] = mapped_column(Date, default=date.today)
    appeal_deadline: Mapped[date] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="aberta",
                                        index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    guide = relationship("InsuranceGuide", back_populates="glosas")
    appeals = relationship("InsuranceAppeal", back_populates="glosa",
                           cascade="all, delete-orphan",
                           lazy="selectin")

    @property
    def appeal_overdue(self):
        return bool(self.status in ("aberta", "em_recurso")
                    and self.appeal_deadline
                    and self.appeal_deadline < date.today())

    def appeal_due_in(self, days):
        return bool(self.status in ("aberta", "em_recurso")
                    and self.appeal_deadline
                    and date.today() <= self.appeal_deadline
                    <= date.today() + timedelta(days=days))


class InsuranceAppeal(Base):
    """Recurso contra uma glosa (texto, envio e resultado)."""
    __tablename__ = "insurance_appeals"
    id: Mapped[int] = mapped_column(primary_key=True)
    glosa_id: Mapped[int] = mapped_column(
        ForeignKey("insurance_glosas.id"), index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="rascunho",
                                        index=True)
    protocol: Mapped[str] = mapped_column(String(80), default="")
    sent_at: Mapped[date] = mapped_column(Date, nullable=True)
    result: Mapped[str] = mapped_column(String(500), default="")
    result_at: Mapped[date] = mapped_column(Date, nullable=True)
    recovered_cents: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    glosa = relationship("InsuranceGlosa", back_populates="appeals")


# ---------------- Bloco 6: preços, POPs, BI e IA assistiva ----------------
# 1) Pesquisa de preços ligada ao estoque QR.
PRICE_SOURCE_KINDS = {"site": "Site de dental", "representante": "Representante",
                      "outro": "Outro"}
PRICE_OBS_KINDS = {"manual": "Manual", "representante": "Cotação de representante",
                   "csv": "Importação CSV", "url": "Coleta de URL cadastrada"}
PRICE_OBS_STATUS = ["nova", "aproveitada", "ignorada"]


class PriceSource(Base):
    """Fonte de preço cadastrada (site/representante) por produto.

    A coleta automática vem DESLIGADA: só coleta se `active` E
    `terms_confirmed` (a clínica confirmou que os termos da fonte
    permitem a consulta). Sem isso, a fonte é só cadastro/referência
    e o preço entra manual/CSV/cotação.
    """
    __tablename__ = "price_sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"),
                                            index=True)
    name: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(20), default="site")
    url: Mapped[str] = mapped_column(String(1000), default="")
    # Regex simples com 1 grupo de captura do preço (ex.: R$ ([0-9.,]+)).
    # Vazio = procura o primeiro "R$ x" da página.
    price_regex: Mapped[str] = mapped_column(String(500), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    terms_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str] = mapped_column(Text, default="")
    last_checked_at: Mapped[datetime] = mapped_column(DateTime,
                                                      nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now,
                                                 onupdate=_now)
    product = relationship("Product")

    @property
    def kind_label(self):
        return PRICE_SOURCE_KINDS.get(self.kind, self.kind)

    @property
    def collect_enabled(self):
        return bool(self.active and self.terms_confirmed and self.url)


class PriceObservation(Base):
    """Um preço observado p/ um produto (manual, representante, CSV
    ou coleta de URL ativa). Oportunidade é derivada: preço total
    (preço+frete) abaixo da última compra/média pelo limiar env."""
    __tablename__ = "price_observations"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"),
                                            index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("price_sources.id"),
                                           nullable=True)
    supplier_name: Mapped[str] = mapped_column(String(160), default="")
    kind: Mapped[str] = mapped_column(String(20), default="manual")
    price_cents: Mapped[int] = mapped_column(Integer, default=0)
    freight_cents: Mapped[int] = mapped_column(Integer, default=0)
    url: Mapped[str] = mapped_column(String(1000), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    observed_at: Mapped[date] = mapped_column(Date, default=date.today,
                                              index=True)
    valid_until: Mapped[date] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="nova",
                                        index=True)
    status_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                           nullable=True)
    status_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    product = relationship("Product")
    source = relationship("PriceSource")

    @property
    def total_cents(self):
        return (self.price_cents or 0) + (self.freight_cents or 0)

    @property
    def kind_label(self):
        return PRICE_OBS_KINDS.get(self.kind, self.kind)

    def is_fresh(self, max_age_days, today=None):
        today = today or date.today()
        if self.valid_until and self.valid_until < today:
            return False
        return bool(self.observed_at
                    and self.observed_at >= today - timedelta(
                        days=max_age_days))


def fetch_price_url(url, timeout=10):
    """GET simples de página pública de preço (texto). Testes fazem
    monkeypatch desta função — nenhum teste chama rede de verdade.
    Recusa esquema não-http(s) e host local/privado (SSRF básico)."""
    from urllib.parse import urlparse
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("URL da fonte precisa ser http(s) pública")
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        raise ValueError("URL da fonte não pode ser endereço local")
    try:
        import ipaddress
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            raise ValueError("URL da fonte não pode ser IP privado/local")
    except ValueError as exc:
        if "privado" in str(exc) or "local" in str(exc):
            raise
    req = urllib.request.Request(url, headers={
        "User-Agent": "LoddiPrecos/1.0 (consulta manual da clinica)",
        "Accept": "text/html,application/xhtml+xml"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
            charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"falha ao coletar fonte: {exc}") from exc


def extract_price_cents(html_text, pattern=""):
    """Extrai o preço (centavos) do HTML: regex cadastrada (grupo 1)
    ou primeiro 'R$ 1.234,56'. Retorna None se não achar."""
    text_value = re.sub(r"<[^>]+>", " ", html_text or "")
    candidates = []
    if pattern:
        try:
            match = re.search(pattern, html_text or "", re.IGNORECASE)
        except re.error:
            match = None
        if match:
            candidates.append(match.group(1) if match.groups()
                              else match.group(0))
    candidates += re.findall(r"R\$\s*([0-9]{1,3}(?:\.[0-9]{3})*,[0-9]{2}"
                             r"|[0-9]+,[0-9]{2}|[0-9]+\.[0-9]{2})",
                             text_value)
    for candidate in candidates:
        try:
            cents = parse_money(str(candidate))
        except (ValueError, TypeError):
            continue
        if cents > 0:
            return cents
    return None


# 2) POPs/checklists embutidos (biblioteca em pops/, ver
# scripts/importar_pops.py). Status: minuta aguardando RT.
POP_AREAS = [
    ("implantodontia", "Implantodontia"),
    ("dentistica", "Dentística / clínica geral"),
    ("endodontia", "Endodontia"),
    ("periodontia", "Periodontia"),
    ("protese", "Prótese"),
    ("ortodontia", "Ortodontia"),
    ("odontopediatria", "Odontopediatria"),
    ("cirurgia-oral", "Cirurgia oral menor"),
    ("estomatologia", "Estomatologia / câncer bucal"),
    ("dtm", "DTM / dor orofacial"),
    ("radiologia", "Radiologia"),
    ("biosseguranca", "Biossegurança / esterilização / resíduos"),
    ("urgencias", "Urgências / emergências"),
]
POP_STATUS_LABEL = ("⚠️ Minuta aguardando validação e assinatura do "
                    "responsável técnico (RT) — não é protocolo aprovado")


def pops_dir():
    configured = os.environ.get("POPS_DIR", "").strip()
    if configured:
        return configured
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "pops")


def parse_pop_markdown(text_value):
    """Índice de um POP em Markdown: título, seções (##), checklists
    executáveis (subseções da seção Checklists, itens - [ ]/- ☐) e
    modelos/formulários (subseções da seção Modelos)."""
    title = ""
    sections = []
    checklists = []
    models = []
    current_section = ""
    current_checklist = None
    in_models = False
    for line in (text_value or "").splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip()
        elif line.startswith("## "):
            current_section = line[3:].strip()
            sections.append(current_section)
            current_checklist = None
            in_models = bool(re.search(r"modelos|formul[aá]rios",
                                       current_section, re.I))
            if re.search(r"\bMOD-[A-Z]+-\d+", current_section):
                models.append(current_section)
        elif line.startswith("### "):
            heading = line[4:].strip()
            if re.search(r"checklist", current_section, re.I):
                current_checklist = {"title": heading, "itens": []}
                checklists.append(current_checklist)
            elif in_models:
                models.append(heading)
                current_checklist = None
            else:
                current_checklist = None
        elif current_checklist is not None:
            match = re.match(r"\s*[-*]\s*(?:\[\s*\]|☐|□)\s*(.+)", line)
            if match:
                current_checklist["itens"].append(match.group(1).strip())
    checklists = [c for c in checklists if c["itens"]]
    return {"title": title, "sections": sections,
            "checklists": checklists, "models": models}


_pop_library_cache = {}


def load_pop_library(base_dir=None):
    """Biblioteca indexada das 13 áreas (cache por mtime do índice)."""
    base = base_dir or pops_dir()
    index_path = os.path.join(base, "indice.json")
    try:
        stamp = os.path.getmtime(index_path)
    except OSError:
        stamp = None
    cached = _pop_library_cache.get(base)
    if cached and cached[0] == stamp:
        return cached[1]
    index = {}
    if stamp is not None:
        try:
            with open(index_path, encoding="utf-8") as fh:
                index = json.load(fh).get("areas", {})
        except (OSError, ValueError):
            index = {}
    areas = []
    for slug, label in POP_AREAS:
        path = os.path.join(base, f"{slug}.md")
        text_value = ""
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                text_value = fh.read()
        parsed = parse_pop_markdown(text_value)
        meta = index.get(slug, {})
        areas.append({
            "slug": slug, "label": label,
            "title": parsed["title"] or label,
            "available": bool(text_value), "text": text_value,
            "sections": parsed["sections"],
            "checklists": parsed["checklists"],
            "models": parsed["models"],
            "models_word": meta.get("modelos_word", []),
            "documents_word": meta.get("documentos_word", []),
            "checklists_word": meta.get("checklists_word", []),
            "decisions_rt": text_value.count("[DECISÃO RT"),
        })
    _pop_library_cache[base] = (stamp, areas)
    return areas


def md_to_html(text_value):
    """Markdown -> HTML mínimo e seguro (escapa tudo antes; sem HTML
    do documento passa). Cobre títulos, listas, tabelas, código,
    negrito/itálico e citações — suficiente p/ ler o POP no sistema."""
    import html as html_lib

    def inline(value):
        value = html_lib.escape(value)
        value = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", value)
        value = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>",
                       value)
        value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
        return value

    out, in_list, in_code, in_table = [], False, False, False

    def close_blocks():
        nonlocal in_list, in_table
        if in_list:
            out.append("</ul>")
            in_list = False
        if in_table:
            out.append("</tbody></table>")
            in_table = False

    for raw in (text_value or "").splitlines():
        line = raw.rstrip()
        if line.strip().startswith("```"):
            if in_code:
                out.append("</code></pre>")
                in_code = False
            else:
                close_blocks()
                out.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            out.append(html_lib.escape(line))
            continue
        heading = re.match(r"(#{1,4})\s+(.+)", line)
        if heading:
            close_blocks()
            level = min(6, len(heading.group(1)) + 1)
            anchor = re.sub(r"[^a-z0-9]+", "-",
                            _strip_accents(heading.group(2)).lower()
                            ).strip("-")
            out.append(f'<h{level} id="{anchor}">'
                       f'{inline(heading.group(2))}</h{level}>')
            continue
        if re.match(r"\s*\|.*\|\s*$", line):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c or "-") for c in cells):
                continue
            if not in_table:
                if in_list:
                    out.append("</ul>")
                    in_list = False
                out.append("<table><tbody>")
                in_table = True
            out.append("<tr>" + "".join(
                f"<td>{inline(c)}</td>" for c in cells) + "</tr>")
            continue
        if in_table:
            out.append("</tbody></table>")
            in_table = False
        item = re.match(r"\s*(?:[-*]|\d+[.)])\s+(.+)", line)
        if item:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(item.group(1))}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not line.strip():
            continue
        if re.fullmatch(r"\s*-{3,}\s*", line):
            out.append("<hr>")
        elif line.lstrip().startswith(">"):
            out.append(f"<blockquote>{inline(line.lstrip()[1:].strip())}"
                       "</blockquote>")
        else:
            out.append(f"<p>{inline(line.strip())}</p>")
    if in_code:
        out.append("</code></pre>")
    close_blocks()
    return "\n".join(out)


class PopChecklistRun(Base):
    """Execução de um checklist de POP, vinculada (ou não) a
    paciente/atendimento. Concluir com paciente registra evolução no
    prontuário + auditoria."""
    __tablename__ = "pop_checklist_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    area: Mapped[str] = mapped_column(String(40), index=True)
    title: Mapped[str] = mapped_column(String(255))
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            nullable=True, index=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id"), nullable=True)
    responsible_id: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                                nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="aberta",
                                        index=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    evolution_id: Mapped[int] = mapped_column(ForeignKey("evolutions.id"),
                                              nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    completed_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                              nullable=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    patient = relationship("Patient")
    appointment = relationship("Appointment")
    responsible = relationship("User", foreign_keys=[responsible_id])
    creator = relationship("User", foreign_keys=[created_by])
    completer = relationship("User", foreign_keys=[completed_by])
    items = relationship("PopChecklistItem", back_populates="run",
                         cascade="all, delete-orphan", lazy="selectin",
                         order_by="PopChecklistItem.position")

    @property
    def area_label(self):
        return dict(POP_AREAS).get(self.area, self.area)

    @property
    def done_count(self):
        return sum(1 for i in self.items if i.done)


class PopChecklistItem(Base):
    __tablename__ = "pop_checklist_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("pop_checklist_runs.id"),
                                        index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    done_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                         nullable=True)
    done_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str] = mapped_column(String(500), default="")
    run = relationship("PopChecklistRun", back_populates="items")
    doer = relationship("User", foreign_keys=[done_by])


# 4) IA assistiva com revisão humana obrigatória.
AI_DRAFT_KINDS = {"evolucao": "Rascunho de evolução",
                  "resumo_whatsapp": "Resumo de conversa WhatsApp",
                  "triagem": "Triagem sugerida de demanda"}
AI_DRAFT_STATUS = ["rascunho", "aprovado", "rejeitado"]


class AiDraft(Base):
    """Rascunho gerado por IA (ou template local) aguardando revisão.

    Nunca é enviado/aplicado sozinho: só vira evolução/triagem após
    um humano editar (se quiser), marcar a revisão e aprovar. A chave
    do provedor NUNCA é gravada aqui (só provedor/modelo)."""
    __tablename__ = "ai_drafts"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"),
                                            nullable=True, index=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("wa_conversations.id"), nullable=True, index=True)
    input_text: Mapped[str] = mapped_column(Text, default="")
    draft_text: Mapped[str] = mapped_column(Text, default="")
    edited_text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="rascunho",
                                        index=True)
    provider: Mapped[str] = mapped_column(String(60), default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    used_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    applied_entity: Mapped[str] = mapped_column(String(40), default="")
    applied_id: Mapped[int] = mapped_column(Integer, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                            nullable=True)
    reviewed_by: Mapped[int] = mapped_column(ForeignKey("users.id"),
                                             nullable=True)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    patient = relationship("Patient")
    conversation = relationship("WaConversation")
    creator = relationship("User", foreign_keys=[created_by])
    reviewer = relationship("User", foreign_keys=[reviewed_by])

    @property
    def kind_label(self):
        return AI_DRAFT_KINDS.get(self.kind, self.kind)

    @property
    def final_text(self):
        return (self.edited_text or self.draft_text or "").strip()


def ai_fallback_draft(kind, input_text, context=None):
    """Template local simples quando a IA está desligada/sem chave:
    estrutura o que o humano digitou, sem inventar conteúdo clínico."""
    context = context or {}
    text_value = (input_text or "").strip()
    if kind == "evolucao":
        lines = ["[Rascunho por modelo local — IA desligada; revisar e "
                 "completar antes de aprovar]",
                 f"Paciente: {context.get('patient_name', '')}",
                 "Procedimento/observações (notas do profissional):",
                 text_value or "(sem notas digitadas)",
                 "Orientações ao paciente: (completar)",
                 "Retorno/próximos passos: (completar)"]
        return "\n".join(lines)
    if kind == "resumo_whatsapp":
        return ("[Resumo por modelo local — IA desligada; revisar]\n"
                "Últimas mensagens da conversa:\n"
                + (text_value or "(sem mensagens)"))
    if kind == "triagem":
        category = context.get("category", "outro")
        priority = context.get("priority", "normal")
        return (f"Categoria: {category}\nPrioridade: {priority}\n"
                f"Resumo: {text_value[:300]}\n"
                "[Sugestão por regras locais — IA desligada; um humano "
                "confirma categoria/prioridade antes de aprovar]")
    return text_value


def _tiss_money(cents):
    return f"{int(cents or 0) / 100:.2f}"


def validate_insurance_guide(guide, table_by_code, provider=None,
                             today=None):
    """Validação pré-envio: erros acionáveis (lista de textos pt-BR).

    table_by_code: {codigo_tuss: InsuranceProcedure ativo da
    operadora}. provider: dict com dados do prestador (cnes/cro)
    vindos do env; quando informado, falta de dado obrigatório do
    XML também é erro. Lista vazia = pronta para enviar.
    """
    today = today or date.today()
    errors = []
    op = guide.operator
    patient = guide.patient
    if not op:
        errors.append("Guia sem operadora: selecione a operadora.")
    elif not op.active:
        errors.append(f"Operadora {op.name} está inativa: reative o "
                      "cadastro ou troque a operadora da guia.")
    if op and not (op.ans_registry or "").strip():
        errors.append(f"Operadora {op.name} sem registro ANS: "
                      "preencha em Convênios → operadora.")
    if op and not (op.provider_code or "").strip():
        errors.append("Código do prestador nesta operadora não "
                      "cadastrado: preencha em Convênios → operadora "
                      "(é o código da clínica no contrato).")
    if not patient:
        errors.append("Guia sem paciente/beneficiário.")
    else:
        if not (patient.insurer_card or "").strip():
            errors.append(f"Carteirinha ausente para {patient.name}: "
                          "cadastre o número da carteirinha no "
                          "paciente antes de enviar.")
        if (patient.insurer_card_expiry
                and patient.insurer_card_expiry < today):
            errors.append(
                "Carteirinha vencida em "
                f"{patient.insurer_card_expiry:%d/%m/%Y}: peça a "
                "carteirinha atualizada ao paciente e atualize o "
                "cadastro.")
        if (op and patient.insurer_operator_id
                and patient.insurer_operator_id != op.id):
            errors.append("Paciente vinculado a outra operadora no "
                          "cadastro: confira se a guia é da operadora "
                          "certa.")
    auth = guide.authorization
    if op and op.requires_prior_auth:
        if not auth:
            errors.append("Sem autorização prévia: esta operadora "
                          "exige autorização — solicite em Convênios "
                          "→ Autorizações e vincule à guia.")
        elif auth.display_status != "autorizada":
            errors.append(
                f"Autorização vinculada está '{auth.display_status}'"
                + (f" (validade {auth.valid_until:%d/%m/%Y})"
                   if auth.valid_until else "")
                + ": só envie com autorização vigente; solicite "
                  "nova autorização se venceu/foi negada.")
        elif not (auth.guide_number or "").strip():
            errors.append("Autorização sem número da guia/senha da "
                          "operadora: registre o número antes de "
                          "enviar.")
    if auth and op and auth.operator_id != op.id:
        errors.append("Autorização vinculada é de outra operadora.")
    if auth and patient and auth.patient_id != patient.id:
        errors.append("Autorização vinculada é de outro paciente.")
    if not guide.items:
        errors.append("Guia sem procedimentos: adicione ao menos um "
                      "item TUSS.")
    for item in guide.items:
        code = (item.tuss_code or "").strip()
        label = item.description or code or "item"
        if not code:
            errors.append(f"Procedimento '{label}' sem código TUSS: "
                          "informe o código da tabela da operadora.")
            continue
        table_item = (table_by_code or {}).get(code)
        if table_item is None:
            errors.append(
                f"Código TUSS {code} fora da tabela da operadora: "
                "cadastre o procedimento na tabela (Convênios → "
                "operadora) ou corrija o código da guia.")
        elif item.unit_cents != table_item.value_cents:
            errors.append(
                f"Valor divergente no TUSS {code}: guia "
                f"{fmt_money(item.unit_cents)} × tabela "
                f"{fmt_money(table_item.value_cents)} — ajuste a "
                "guia ou atualize a tabela se houve reajuste.")
        if item.qty <= 0:
            errors.append(f"Quantidade inválida no TUSS {code}.")
    if guide.service_date and guide.service_date > today:
        errors.append("Data do atendimento no futuro: corrija a data "
                      "de realização antes de enviar.")
    deadline = guide.submission_deadline
    if deadline and today > deadline and guide.status not in (
            "enviada", "paga", "parcial", "glosada"):
        errors.append(
            f"Prazo de envio vencido em {deadline:%d/%m/%Y} "
            f"(atendimento {guide.service_date:%d/%m/%Y} + "
            f"{op.submission_deadline_days} dias da operadora): "
            "envie mesmo assim só se a operadora aceitar fora do "
            "prazo, ou registre a perda.")
    if provider is not None:
        if not (provider.get("cnes") or "").strip():
            errors.append("CNES da clínica não configurado "
                          "(CLINIC_CNES no .env): obrigatório no "
                          "XML TISS.")
        if not (provider.get("cro") or "").strip():
            errors.append("CRO do profissional executante não "
                          "configurado (INSURANCE_PROVIDER_CRO no "
                          ".env): obrigatório no XML TISS.")
    return errors


def build_tiss_xml(guides, batch_number, provider, seq=1, now=None):
    """XML TISS odontológico (mensagemTISS/loteGuias/guiaOdontologia).

    Estrutura sintetizada do padrão ANS (componente de comunicação):
    cabeçalho da transação, lote com até 100 guias do mesmo tipo,
    guiaOdontologia com cabeçalho, beneficiário, contratado
    executante, profissional e procedimentos executados (TUSS,
    dente/face, quantidade e valores), total e epílogo com hash
    MD5 do corpo. A versão (Padrao) e os códigos de domínio devem
    ser conferidos com a operadora/XSD vigente antes do 1º envio
    real — cada operadora acorda a versão aceita.
    provider: dict name/cnpj/cnes/cro/cro_uf/tiss_version.
    """
    now = now or datetime.now(LOCAL_TZ)
    guides = list(guides)
    if not guides:
        raise ValueError("lote sem guias")
    if len(guides) > TISS_BATCH_MAX_GUIDES:
        raise ValueError(f"lote TISS aceita até "
                         f"{TISS_BATCH_MAX_GUIDES} guias")
    op = guides[0].operator
    ns = "http://www.ans.gov.br/padroes/tiss/schemas"
    ET.register_namespace("ans", ns)

    def el(parent, tag, text_value=None):
        node = ET.SubElement(parent, f"{{{ns}}}{tag}")
        if text_value is not None:
            node.text = str(text_value)
        return node

    root = ET.Element(f"{{{ns}}}mensagemTISS")
    cab = el(root, "cabecalho")
    ident = el(cab, "identificacaoTransacao")
    el(ident, "tipoTransacao", "ENVIO_LOTE_GUIAS")
    el(ident, "sequencialTransacao", seq)
    el(ident, "dataRegistroTransacao", now.strftime("%Y-%m-%d"))
    el(ident, "horaRegistroTransacao", now.strftime("%H:%M:%S"))
    origem = el(cab, "origem")
    prest = el(origem, "identificacaoPrestador")
    if op and (op.provider_code or "").strip():
        el(prest, "codigoPrestadorNaOperadora", op.provider_code)
    elif (provider.get("cnpj") or "").strip():
        el(prest, "CNPJ", re.sub(r"\D", "", provider["cnpj"]))
    destino = el(cab, "destino")
    el(destino, "registroANS", op.ans_registry if op else "")
    el(cab, "Padrao", provider.get("tiss_version") or "4.03.00")

    corpo = el(root, "prestadorParaOperadora")
    lote = el(corpo, "loteGuias")
    el(lote, "numeroLote", batch_number)
    guias = el(lote, "guiasTISS")
    for guide in guides:
        g = el(guias, "guiaOdontologia")
        cab_guia = el(g, "cabecalhoGuia")
        el(cab_guia, "registroANS", op.ans_registry if op else "")
        el(cab_guia, "numeroGuiaPrestador", guide.guide_number)
        if guide.authorization and guide.authorization.guide_number:
            el(g, "numeroGuiaOperadora",
               guide.authorization.guide_number)
            if guide.authorization.requested_at:
                el(g, "dataAutorizacao",
                   guide.authorization.requested_at.isoformat())
        benef = el(g, "dadosBeneficiario")
        el(benef, "numeroCarteira",
           guide.patient.insurer_card if guide.patient else "")
        el(benef, "nomeBeneficiario",
           guide.patient.name if guide.patient else "")
        if guide.patient and guide.patient.insurer_card_expiry:
            el(benef, "dataValidadeCarteira",
               guide.patient.insurer_card_expiry.isoformat())
        contratado = el(g, "dadosContratadoExecutante")
        if op and (op.provider_code or "").strip():
            el(contratado, "codigoPrestadorNaOperadora",
               op.provider_code)
        el(contratado, "nomeContratado", provider.get("name") or "")
        if (provider.get("cnes") or "").strip():
            el(contratado, "CNES", provider["cnes"])
        profissional = el(g, "dadosProfissionalExecutante")
        el(profissional, "nomeProfissional",
           provider.get("professional_name") or provider.get("name")
           or "")
        el(profissional, "conselhoProfissional", "CRO")
        el(profissional, "numeroConselhoProfissional",
           provider.get("cro") or "")
        el(profissional, "UF", provider.get("cro_uf") or "")
        el(profissional, "CBOS", provider.get("cbos") or "223208")
        el(g, "tipoAtendimentoOdontologia", "1")
        el(g, "tipoFaturamento", "1")
        if guide.service_date:
            el(g, "dataTerminoTratamento",
               guide.service_date.isoformat())
        procs = el(g, "procedimentosExecutados")
        for item in guide.items:
            proc = el(procs, "procedimentoExecutado")
            el(proc, "dataExecucao",
               (guide.service_date or date.today()).isoformat())
            procedimento = el(proc, "procedimento")
            el(procedimento, "codigoTabela", "22")
            el(procedimento, "codigoProcedimento", item.tuss_code)
            el(procedimento, "descricaoProcedimento",
               item.description)
            if item.tooth:
                el(proc, "denteRegiao", item.tooth)
            if item.face:
                el(proc, "face", item.face)
            el(proc, "quantidadeExecutada", item.qty)
            el(proc, "valorUnitario", _tiss_money(item.unit_cents))
            el(proc, "valorTotal", _tiss_money(item.total_cents))
        total = el(g, "valorTotal")
        el(total, "valorProcedimentos",
           _tiss_money(guide.total_cents))
        el(total, "valorTotalGeral", _tiss_money(guide.total_cents))
    corpo_xml = ET.tostring(corpo, encoding="unicode")
    epilogo = el(root, "epilogo")
    el(epilogo, "hash",
       hashlib.md5(corpo_xml.encode("utf-8")).hexdigest())
    xml_body = ET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body)


def parse_insurance_return(raw_bytes):
    """Retorno simplificado da operadora (CSV ou XML) -> lista de dicts.

    CSV (`;` ou `,`) com cabeçalho: guia;status;valor_pago;protocolo;
    motivo_glosa_codigo;motivo_glosa;valor_glosa. XML simplificado:
    <retorno><guia numero="" status="" valorPago="" protocolo="">
    <glosa codigo="" valor="" motivo=""/></guia></retorno>
    (namespace ignorado). Valores em reais ("123,45").
    """
    text_value = raw_bytes.decode("utf-8-sig", "replace").strip()
    rows = []
    if text_value.startswith("<"):
        root = ET.fromstring(text_value)

        def local(tag):
            return tag.rsplit("}", 1)[-1]

        for node in root.iter():
            if local(node.tag) not in ("guia", "guiaOdontologia",
                                       "demonstrativoGuia"):
                continue
            row = {"guia": node.get("numero") or node.get("guia") or "",
                   "status": node.get("status") or "",
                   "valor_pago": node.get("valorPago")
                   or node.get("valor_pago") or "",
                   "protocolo": node.get("protocolo") or "",
                   "glosa_codigo": "", "glosa_motivo": "",
                   "valor_glosa": ""}
            for child in node.iter():
                name = local(child.tag)
                if name == "numeroGuiaPrestador" and child.text:
                    row["guia"] = child.text.strip()
                elif name in ("valorPago", "valorLiberado") \
                        and child.text:
                    row["valor_pago"] = child.text.strip()
                elif name == "glosa":
                    row["glosa_codigo"] = child.get("codigo") or ""
                    row["valor_glosa"] = child.get("valor") or ""
                    row["glosa_motivo"] = child.get("motivo") or ""
            if row["guia"]:
                rows.append(row)
        return rows
    first = text_value.splitlines()[0] if text_value else ""
    delimiter = ";" if ";" in first else ","
    reader = csv.DictReader(io.StringIO(text_value),
                            delimiter=delimiter)
    for raw in reader:
        row = {(k or "").strip().lower(): (v or "").strip()
               for k, v in raw.items()}
        guia = row.get("guia") or row.get("numero_guia") or ""
        if not guia:
            continue
        rows.append({
            "guia": guia,
            "status": row.get("status") or "",
            "valor_pago": row.get("valor_pago") or row.get("pago")
            or "",
            "protocolo": row.get("protocolo") or "",
            "glosa_codigo": row.get("motivo_glosa_codigo")
            or row.get("codigo_glosa") or "",
            "glosa_motivo": row.get("motivo_glosa")
            or row.get("motivo") or "",
            "valor_glosa": row.get("valor_glosa")
            or row.get("glosa") or "",
        })
    return rows


def parse_money(value):
    """'1.234,56' ou '1234.56' -> centavos (int). Levanta ValueError."""
    s = (value or "").strip().replace("R$", "").strip()
    if not s:
        return 0
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    cents = round(float(s) * 100)
    if cents < 0:
        raise ValueError("valor negativo")
    return cents


def local_path(url):
    """Só aceita caminho interno ("/x"); recusa "//host", "/\\host" e URLs
    absolutas, que viram redirecionamento para outro site."""
    url = url or ""
    if url.startswith("/") and not url.startswith("//") and "\\" not in url:
        return url
    return None


def fmt_money(cents):
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return (f"{sign}R$ {cents // 100:,}".replace(",", ".")
            + f",{cents % 100:02d}")


LOCAL_TZ = ZoneInfo("America/Sao_Paulo")


def fmt_localtime(value, fmt="%d/%m/%Y %H:%M"):
    """Exibe timestamp gravado em UTC (naive) na hora de São Paulo.

    Só para campos de registro (created_at, consent_at, mensagens etc.).
    Horários já locais, como Appointment.starts_at, NÃO passam por aqui.
    """
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LOCAL_TZ).strftime(fmt)


# ---------------- 2FA TOTP (RFC 6238, só stdlib) ----------------
def generate_totp_secret():
    """Segredo de 160 bits em base32 (formato dos apps autenticadores)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_code_for_counter(secret, counter):
    padded = secret.upper() + "=" * (-len(secret) % 8)
    key = base64.b32decode(padded)
    digest = hmac.new(key, struct.pack(">Q", counter),
                      hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def totp_code(secret, timestamp=None):
    """Código de 6 dígitos do período atual (30 s)."""
    counter = int((time.time() if timestamp is None else timestamp) // 30)
    return _totp_code_for_counter(secret, counter)


def verify_totp(secret, code, timestamp=None, last_counter=-1):
    """Confere o código aceitando ±1 período (relógio do celular).

    Retorna o contador aceito ou None. Contador <= last_counter é
    recusado, então o mesmo código não entra duas vezes.
    """
    code = re.sub(r"\D", "", code or "")
    if not secret or len(code) != 6:
        return None
    counter = int((time.time() if timestamp is None else timestamp) // 30)
    for candidate in (counter - 1, counter, counter + 1):
        if candidate <= (last_counter if last_counter is not None else -1):
            continue
        if secrets.compare_digest(_totp_code_for_counter(secret, candidate),
                                  code):
            return candidate
    return None


def totp_uri(secret, username, issuer):
    label = quote(f"{issuer}:{username}", safe="")
    return (f"otpauth://totp/{label}?secret={secret}"
            f"&issuer={quote(issuer, safe='')}&algorithm=SHA1"
            "&digits=6&period=30")


_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_recovery_codes(count=8):
    """Códigos de uso único no formato XXXXX-XXXXX (~50 bits cada)."""
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def _normalize_recovery(code):
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def hash_recovery_code(code):
    return hashlib.sha256(_normalize_recovery(code).encode()).hexdigest()


def recovery_hashes(user):
    try:
        values = json.loads(user.totp_recovery_hashes or "[]")
    except (ValueError, TypeError):
        return []
    return values if isinstance(values, list) else []



# ---------------- Bloco 2: helpers (Pix/OFX/CSV/provedores) ----------------
def _strip_accents(text_value):
    normalized = unicodedata.normalize("NFKD", text_value or "")
    return "".join(c for c in normalized if not unicodedata.combining(c))


def crc16_ccitt(data):
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF) do BR Code.

    Vetor de conferência conhecido: crc16_ccitt("123456789") == "29B1".
    """
    crc = 0xFFFF
    for byte in (data or "").encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 \
                else (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _emv(field_id, value):
    return f"{field_id}{len(value):02d}{value}"


def _pix_text(value, max_len, fallback=""):
    text_value = _strip_accents(value or "").upper()
    text_value = re.sub(r"[^A-Z0-9 ]", " ", text_value)
    text_value = re.sub(r"\s+", " ", text_value).strip()[:max_len].strip()
    return text_value or fallback


def pix_brcode_payload(key, merchant_name, merchant_city, amount_cents,
                       txid, description=""):
    """Payload BR Code (EMV) estático com valor e txid, gerado local.

    Sem rede e sem provedor: o QR/copia-e-cola aponta para a chave
    Pix da clínica; a confirmação do recebimento é manual, pela
    conciliação do extrato ou pelo webhook do provedor (modo b).
    """
    key = (key or "").strip()
    if not key:
        raise ValueError("chave Pix não configurada")
    txid = re.sub(r"[^A-Za-z0-9]", "", txid or "")[:25] or "***"
    account = _emv("00", "br.gov.bcb.pix") + _emv("01", key)
    desc = _strip_accents(description or "").strip()
    if desc:
        room = 99 - len(account) - 4  # campo 26 inteiro <= 99 chars
        if room > 0:
            account += _emv("02", desc[:room])
    payload = (
        _emv("00", "01")
        + _emv("01", "12")  # uso único (cobrança específica)
        + _emv("26", account)
        + _emv("52", "0000")
        + _emv("53", "986")  # BRL
        + (_emv("54", f"{amount_cents / 100:.2f}") if amount_cents else "")
        + _emv("58", "BR")
        + _emv("59", _pix_text(merchant_name, 25, "CLINICA"))
        + _emv("60", _pix_text(merchant_city, 15, "BRASIL"))
        + _emv("62", _emv("05", txid))
        + "6304"
    )
    return payload + crc16_ccitt(payload)


def parse_signed_cents(value):
    """Valor de extrato -> centavos com sinal.

    Aceita '1.234,56', '-250,00', '(250,00)', '250.00', '250,00 D/C'.
    """
    s = str(value or "").strip().replace("R$", "").strip()
    if not s:
        raise ValueError("valor vazio")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1].strip()
    m = re.search(r"\s*([DC])\s*$", s, re.IGNORECASE)
    if m:
        negative = m.group(1).upper() == "D"
        s = s[:m.start()].strip()
    if s.startswith("-"):
        negative, s = True, s[1:].strip()
    elif s.startswith("+"):
        s = s[1:].strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    cents = round(float(s) * 100)
    return -cents if negative else cents


def _parse_statement_date(value):
    s = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    raise ValueError(f"data inválida: {value!r}")


def parse_ofx(text_value):
    """Extrato OFX (SGML) -> [{posted_at, amount_cents, description,
    external_id}]. Só stdlib; ignora blocos sem data/valor válidos."""
    entries = []
    blocks = re.findall(r"<STMTTRN>(.*?)(?:</STMTTRN>|<STMTTRN>|$)",
                        text_value or "", re.IGNORECASE | re.DOTALL)
    for block in blocks:
        def field(tag):
            m = re.search(rf"<{tag}>([^<\r\n]*)", block, re.IGNORECASE)
            return m.group(1).strip() if m else ""
        try:
            posted = _parse_statement_date(field("DTPOSTED")[:8])
            amount = parse_signed_cents(field("TRNAMT"))
        except ValueError:
            continue
        description = " ".join(
            p for p in (field("NAME"), field("MEMO")) if p).strip()
        entries.append({
            "posted_at": posted, "amount_cents": amount,
            "description": (description or field("TRNTYPE"))[:255],
            "external_id": field("FITID")[:120],
        })
    return entries


_CSV_DATE_COLS = ("data", "date", "dtposted", "posted_at", "data_lancamento")
_CSV_DESC_COLS = ("descricao", "description", "historico", "memo",
                  "name", "nome", "lancamento")
_CSV_AMOUNT_COLS = ("valor", "amount", "trnamt", "montante")
_CSV_ID_COLS = ("id", "fitid", "external_id", "documento", "numero")


def parse_csv_statement(text_value):
    """Extrato CSV com cabeçalho -> mesma forma do parse_ofx.

    Colunas reconhecidas (sem acento/caixa): data, descricao/
    historico, valor (com sinal ou sufixo D/C) e id/documento
    opcional. Separador ';' ou ',' detectado pela 1ª linha.
    """
    lines = [ln for ln in (text_value or "").splitlines() if ln.strip()]
    if not lines:
        return []
    delimiter = ";" if lines[0].count(";") >= lines[0].count(",") else ","
    reader = csv.DictReader(io.StringIO("\n".join(lines)),
                            delimiter=delimiter)
    if not reader.fieldnames:
        return []

    def norm(name):
        return _strip_accents(name or "").strip().lower().replace(" ", "_")

    columns = {norm(fn): fn for fn in reader.fieldnames if fn}

    def pick(row, options):
        for option in options:
            if option in columns:
                return (row.get(columns[option]) or "").strip()
        return ""

    entries = []
    for row in reader:
        try:
            posted = _parse_statement_date(pick(row, _CSV_DATE_COLS))
            amount = parse_signed_cents(pick(row, _CSV_AMOUNT_COLS))
        except ValueError:
            continue
        entries.append({
            "posted_at": posted, "amount_cents": amount,
            "description": pick(row, _CSV_DESC_COLS)[:255],
            "external_id": pick(row, _CSV_ID_COLS)[:120],
        })
    return entries


def statement_fingerprint(source_format, entry, occurrence=0):
    """Identidade do lançamento p/ reimportação não duplicar.

    occurrence distingue lançamentos idênticos dentro do mesmo
    arquivo (dois Pix iguais no mesmo dia continuam dois)."""
    raw = "|".join([
        source_format, entry["posted_at"].isoformat(),
        str(entry["amount_cents"]),
        _strip_accents(entry["description"]).upper().strip(),
        entry.get("external_id", ""), str(occurrence)])
    return hashlib.sha256(raw.encode()).hexdigest()


def valid_cpf(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    for pos in (9, 10):
        total = sum(int(digits[i]) * (pos + 1 - i) for i in range(pos))
        check = (total * 10) % 11
        if check == 10:
            check = 0
        if check != int(digits[pos]):
            return False
    return True


def provider_http_json(method, url, token, payload=None, timeout=15):
    """Cliente HTTP genérico dos provedores (Pix/NFS-e/assinatura).

    Contrato documentado no README: JSON, Authorization: Bearer.
    Retorna (status_http, dict). Levanta RuntimeError em falha de
    rede/timeout/JSON inválido. Testes fazem monkeypatch desta
    função — nenhum teste chama rede de verdade.
    """
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            parsed = json.loads(body) if body.strip() else {}
        except ValueError:
            parsed = {"erro": body[:300]}
        return exc.code, parsed if isinstance(parsed, dict) else {}
    except (urllib.error.URLError, TimeoutError, OSError,
            ValueError) as exc:
        raise RuntimeError(f"falha ao chamar provedor: {exc}") from exc


def _provider_pick(data, *keys):
    for key in keys:
        value = (data or {}).get(key)
        if value not in (None, ""):
            return value
    return ""

def _ensure_columns(engine):
    """Migração leve e idempotente para banco já em uso (sem Alembic).

    create_all cria as tabelas novas; aqui só adicionamos colunas novas em
    tabelas existentes. Nunca apaga nem altera dados. Faça backup antes de
    atualizar (ver README).
    """
    wanted = {
        "users": {
            "session_version": "INTEGER DEFAULT 0",
            "totp_secret": "VARCHAR(64) DEFAULT ''",
            "totp_enabled": "BOOLEAN DEFAULT FALSE",
            "totp_enabled_at": "TIMESTAMP",
            "totp_recovery_hashes": "TEXT DEFAULT ''",
            "totp_last_counter": "BIGINT DEFAULT -1",
        },
        "audit_log": {
            "details": "TEXT DEFAULT ''",
        },
        "appointments": {
            "confirmation_sent_at": "TIMESTAMP",
            "confirmation_channel": "VARCHAR(20) DEFAULT ''",
            "insurer_operator_id": "INTEGER",
        },
        # Bloco 3: vínculo paciente/orçamento com a operadora e TUSS.
        "patients": {
            "insurer_operator_id": "INTEGER",
            "insurer_card_expiry": "DATE",
            "insurer_plan": "VARCHAR(120) DEFAULT ''",
        },
        "budgets": {
            "insurer_operator_id": "INTEGER",
            # Bloco 4 (CRM): funil de orçamentos.
            "funnel_stage": "VARCHAR(20) DEFAULT ''",
            "stage_changed_at": "TIMESTAMP",
            "dentist_id": "INTEGER",
            "origin": "VARCHAR(30) DEFAULT 'balcao'",
            "lost_reason": "VARCHAR(40) DEFAULT ''",
            "lost_reason_text": "TEXT DEFAULT ''",
        },
        "budget_items": {
            "tuss_code": "VARCHAR(20) DEFAULT ''",
        },
    }
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, columns in wanted.items():
            if not insp.has_table(table):
                continue
            existing = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(
                        f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ddl}'))
        # Índices da tela de auditoria (sintaxe válida em PG e SQLite).
        if insp.has_table("audit_log"):
            for column in ("created_at", "user_id", "action", "entity"):
                conn.execute(text(
                    f'CREATE INDEX IF NOT EXISTS "ix_audit_log_{column}" '
                    f'ON "audit_log" ("{column}")'))


def create_app(db_url=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        CLINIC_NAME=os.environ.get("CLINIC_NAME", "Clínica Odontológica"),
        PUBLIC_URL=os.environ.get("PUBLIC_URL", "").rstrip("/"),
        CLINIC_ADDRESS=os.environ.get("CLINIC_ADDRESS", ""),
        CLINIC_HOURS=os.environ.get("CLINIC_HOURS", ""),
        CLINIC_INSURERS=os.environ.get("CLINIC_INSURERS", ""),
        WHATSAPP_VERIFY_TOKEN=os.environ.get("WHATSAPP_VERIFY_TOKEN", ""),
        WHATSAPP_APP_SECRET=os.environ.get("WHATSAPP_APP_SECRET", ""),
        WHATSAPP_TEMPLATE_CONFIRMATION=os.environ.get(
            "WHATSAPP_TEMPLATE_CONFIRMATION", ""),
        WHATSAPP_TEMPLATE_LANG=os.environ.get("WHATSAPP_TEMPLATE_LANG", "pt_BR"),
        # Gateway QR (whatsapp_gateway/): token compartilhado e filtro de
        # remetentes (número de teste compartilhado com outros usos).
        WHATSAPP_GATEWAY_TOKEN=os.environ.get("WHATSAPP_GATEWAY_TOKEN", ""),
        WHATSAPP_QR_ONLY_PATIENTS=os.environ.get(
            "WHATSAPP_QR_ONLY_PATIENTS", "1") != "0",
        # Bloco 2 — Pix (manual com chave ou provedor por env)
        PIX_KEY=os.environ.get("PIX_KEY", ""),
        PIX_MERCHANT_NAME=os.environ.get("PIX_MERCHANT_NAME", ""),
        PIX_MERCHANT_CITY=os.environ.get("PIX_MERCHANT_CITY", ""),
        PIX_PROVIDER=os.environ.get("PIX_PROVIDER", ""),
        PIX_API_URL=os.environ.get("PIX_API_URL", ""),
        PIX_API_TOKEN=os.environ.get("PIX_API_TOKEN", ""),
        PIX_WEBHOOK_SECRET=os.environ.get("PIX_WEBHOOK_SECRET", ""),
        # Bloco 2 — NFS-e (fila manual ou provedor agregador por env)
        NFSE_PROVIDER=os.environ.get("NFSE_PROVIDER", ""),
        NFSE_API_URL=os.environ.get("NFSE_API_URL", ""),
        NFSE_API_TOKEN=os.environ.get("NFSE_API_TOKEN", ""),
        NFSE_MUNICIPALITY_CODE=os.environ.get(
            "NFSE_MUNICIPALITY_CODE", ""),
        NFSE_SERVICE_CODE=os.environ.get("NFSE_SERVICE_CODE", ""),
        NFSE_SERVICE_DESCRIPTION=os.environ.get(
            "NFSE_SERVICE_DESCRIPTION", ""),
        NFSE_ISS_PERCENT=os.environ.get("NFSE_ISS_PERCENT", ""),
        NFSE_CLINIC_CNPJ=os.environ.get("NFSE_CLINIC_CNPJ", ""),
        NFSE_CLINIC_MUNICIPAL_REGISTRATION=os.environ.get(
            "NFSE_CLINIC_MUNICIPAL_REGISTRATION", ""),
        # Bloco 2 — assinatura (aceite interno ou provedor por env)
        SIGNATURE_PROVIDER=os.environ.get("SIGNATURE_PROVIDER", ""),
        SIGNATURE_API_URL=os.environ.get("SIGNATURE_API_URL", ""),
        SIGNATURE_API_TOKEN=os.environ.get("SIGNATURE_API_TOKEN", ""),
        SIGNATURE_LINK_DAYS=os.environ.get("SIGNATURE_LINK_DAYS", "7"),
        INTEGRATION_HTTP_TIMEOUT=os.environ.get(
            "INTEGRATION_HTTP_TIMEOUT", "15"),
        # Bloco 3 — convênio/TISS (sem API = manual registrado)
        INSURANCE_API_URL=os.environ.get("INSURANCE_API_URL", ""),
        INSURANCE_API_TOKEN=os.environ.get("INSURANCE_API_TOKEN", ""),
        INSURANCE_ALERT_DAYS=os.environ.get("INSURANCE_ALERT_DAYS", "7"),
        CLINIC_CNPJ=os.environ.get("CLINIC_CNPJ", ""),
        CLINIC_CNES=os.environ.get("CLINIC_CNES", ""),
        INSURANCE_PROVIDER_NAME=os.environ.get(
            "INSURANCE_PROVIDER_NAME", ""),
        INSURANCE_PROVIDER_CRO=os.environ.get(
            "INSURANCE_PROVIDER_CRO", ""),
        INSURANCE_PROVIDER_CRO_UF=os.environ.get(
            "INSURANCE_PROVIDER_CRO_UF", ""),
        INSURANCE_PROVIDER_CBOS=os.environ.get(
            "INSURANCE_PROVIDER_CBOS", ""),
        TISS_VERSION=os.environ.get("TISS_VERSION", "4.03.00"),
        # Bloco 4 — CRM (prazos/limites; textos e prazos finais são
        # decisão da clínica, ver README/roadmap)
        CRM_STALE_BUDGET_DAYS=os.environ.get("CRM_STALE_BUDGET_DAYS", "7"),
        CRM_RECALL_MONTHS=os.environ.get("CRM_RECALL_MONTHS", "6"),
        CRM_NO_SHOW_DAYS=os.environ.get("CRM_NO_SHOW_DAYS", "30"),
        CRM_BIRTHDAY_DAYS=os.environ.get("CRM_BIRTHDAY_DAYS", "7"),
        CRM_CAMPAIGN_MAX=os.environ.get("CRM_CAMPAIGN_MAX", "50"),
        CRM_RECALL_RESPONSE_DAYS=os.environ.get(
            "CRM_RECALL_RESPONSE_DAYS", "30"),
        CRM_WAITLIST_OFFER_HOURS=os.environ.get(
            "CRM_WAITLIST_OFFER_HOURS", "4"),
        CRM_WAITLIST_OFFER_LIMIT=os.environ.get(
            "CRM_WAITLIST_OFFER_LIMIT", "3"),
        # Template aprovado p/ recall fora da janela de 24h (Cloud API)
        WHATSAPP_TEMPLATE_RECALL=os.environ.get(
            "WHATSAPP_TEMPLATE_RECALL", ""),
        # Bloco 5 — anexos do prontuário. ATTACHMENTS_DIR fica fora de
        # static/ (no Compose é o volume clinica_anexos); o limite por
        # arquivo é ATTACHMENT_MAX_MB (padrão 20 MB).
        ATTACHMENTS_DIR=os.environ.get("ATTACHMENTS_DIR", "dados/anexos"),
        ATTACHMENT_MAX_MB=os.environ.get("ATTACHMENT_MAX_MB", "20"),
        # Bloco 6 — preços/POPs/BI/IA assistiva (tudo opcional;
        # coleta web e IA nascem desligadas, ver README).
        PRICE_OPPORTUNITY_THRESHOLD_PERCENT=os.environ.get(
            "PRICE_OPPORTUNITY_THRESHOLD_PERCENT", "10"),
        PRICE_OBSERVATION_MAX_AGE_DAYS=os.environ.get(
            "PRICE_OBSERVATION_MAX_AGE_DAYS", "90"),
        PRICE_COLLECT_TIMEOUT=os.environ.get("PRICE_COLLECT_TIMEOUT", "10"),
        POPS_DIR=os.environ.get("POPS_DIR", ""),
        BI_EXPIRY_DAYS=os.environ.get("BI_EXPIRY_DAYS", "30"),
        AI_PROVIDER=os.environ.get("AI_PROVIDER", ""),
        AI_API_URL=os.environ.get("AI_API_URL", ""),
        AI_API_KEY=os.environ.get("AI_API_KEY", ""),
        AI_MODEL=os.environ.get("AI_MODEL", ""),
        AI_TIMEOUT=os.environ.get("AI_TIMEOUT", "30"),
    )
    # O teto global de requisição precisa caber o anexo máximo (+
    # margem do multipart); sem isso o Flask recusava com 413 antes
    # da validação da rota. Formulários comuns continuam pequenos.
    try:
        _attach_mb = max(1, min(200, int(
            app.config["ATTACHMENT_MAX_MB"] or 20)))
    except (TypeError, ValueError):
        _attach_mb = 20
    app.config["MAX_CONTENT_LENGTH"] = max(
        5 * 1024 * 1024, (_attach_mb + 2) * 1024 * 1024)
    url = db_url or os.environ.get("DATABASE_URL", "sqlite:///clinica.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(url, pool_pre_ping=True)
    db = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))
    app.extensions["db"] = db
    app.extensions["whatsapp_sender"] = sender_from_env()
    Base.metadata.create_all(engine)
    _ensure_columns(engine)
    # Bloco 4: orçamentos antigos ganham etapa a partir do status legado
    # (idempotente; stage_changed_at = criação, o melhor que se sabe).
    for _b in db.scalars(select(Budget).where(
            (Budget.funnel_stage == "") | Budget.funnel_stage.is_(None))):
        _b.funnel_stage = CRM_STAGE_FROM_STATUS.get(_b.status, "novo")
        _b.stage_changed_at = _b.stage_changed_at or _b.created_at
        _b.origin = _b.origin or "balcao"
    db.commit()

    # Admin inicial por variável de ambiente (só se ainda não houver usuários)
    admin_pw = os.environ.get("ADMIN_PASSWORD", "")
    if admin_pw and not db.scalar(select(func.count(User.id))):
        db.add(User(username=os.environ.get("ADMIN_USERNAME", "admin"),
                    name=os.environ.get("ADMIN_NAME", "Administrador"),
                    role="admin",
                    password_hash=generate_password_hash(admin_pw)))
        db.commit()
    db.remove()
    # O gunicorn roda com --preload: este bloco (tabelas + admin) executa uma
    # vez só, no processo mestre, antes de criar os workers. Sem isso os
    # workers criavam as tabelas ao mesmo tempo e um caía no 1º boot. Fecha as
    # conexões do mestre para nenhum worker herdar um socket compartilhado.
    engine.dispose()

    app.jinja_env.filters["localtime"] = fmt_localtime

    @app.teardown_appcontext
    def remove_session(_exc=None):
        db.remove()

    @app.before_request
    def load_user_and_csrf():
        g.user = db.get(User, session["uid"]) if session.get("uid") else None
        if g.user and (not g.user.active or
                       session.get("sv", 0) != (g.user.session_version or 0)):
            # usuário inativado ou senha trocada em outra sessão
            session.clear()
            g.user = None
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST" and not request.path.startswith(
                "/webhooks/"):
            if not secrets.compare_digest(request.form.get("csrf", ""),
                                          session.get("csrf", "")):
                abort(400, "Token CSRF inválido. Recarregue a página.")

    @app.context_processor
    def inject():
        wa_open = 0
        insurance_alerts = 0
        crm_alerts = 0
        if g.get("user"):
            wa_open = db.scalar(select(func.count(WaDemand.id)).where(
                WaDemand.status.notin_(["resolvida", "cancelada"]))) or 0
            if g.user.role in ("admin", "financeiro", "recepcao"):
                # Alertas de convênio: autorização vencendo/vencida e
                # prazo de recurso de glosa próximo/vencido.
                try:
                    alert_days = max(0, int(app.config.get(
                        "INSURANCE_ALERT_DAYS") or 7))
                except (TypeError, ValueError):
                    alert_days = 7
                horizon = date.today() + timedelta(days=alert_days)
                insurance_alerts = (db.scalar(select(func.count(
                    AuthorizationRequest.id)).where(
                    AuthorizationRequest.status == "autorizada",
                    AuthorizationRequest.valid_until.is_not(None),
                    AuthorizationRequest.valid_until <= horizon)) or 0)
                insurance_alerts += (db.scalar(select(func.count(
                    InsuranceGlosa.id)).where(
                    InsuranceGlosa.status.in_(["aberta", "em_recurso"]),
                    InsuranceGlosa.appeal_deadline.is_not(None),
                    InsuranceGlosa.appeal_deadline <= horizon)) or 0)
        if g.get("user") and g.user.role in ("admin", "recepcao"):
            # CRM: orçamento parado no funil + tarefa vencida.
            try:
                stale_days = max(0, int(app.config.get(
                    "CRM_STALE_BUDGET_DAYS") or 7))
            except (TypeError, ValueError):
                stale_days = 7
            cutoff = _now() - timedelta(days=stale_days)
            crm_alerts = (db.scalar(select(func.count(Budget.id)).where(
                Budget.funnel_stage.in_(CRM_OPEN_STAGES),
                Budget.stage_changed_at.is_not(None),
                Budget.stage_changed_at < cutoff)) or 0)
            crm_alerts += (db.scalar(select(func.count(CrmTask.id)).where(
                CrmTask.status == "aberta",
                CrmTask.due_date.is_not(None),
                CrmTask.due_date < date.today())) or 0)
        return {"user": g.get("user"), "csrf": session.get("csrf", ""),
                "clinic": app.config["CLINIC_NAME"], "roles": ROLES,
                "fmt_money": fmt_money, "today": date.today(),
                "wa_open": wa_open, "category_labels": CATEGORY_LABELS,
                "insurance_alerts": insurance_alerts,
                "crm_alerts": crm_alerts}

    def login_required(*roles):
        def deco(fn):
            @wraps(fn)
            def wrapper(*args, **kwargs):
                if not g.user:
                    return redirect(url_for("login", next=request.path))
                if roles and g.user.role not in roles:
                    abort(403, "Seu perfil não tem acesso a esta área.")
                return fn(*args, **kwargs)
            return wrapper
        return deco

    def audit(action, entity="", entity_id=None, details="", user_id=None):
        db.add(AuditLog(
            user_id=user_id if user_id is not None
            else (g.user.id if g.user else None),
            action=action, entity=entity, entity_id=entity_id,
            details=(details or "")[:1000]))

    @app.errorhandler(413)
    def too_large(_exc):
        # Upload acima do teto global: volta para a tela de origem com
        # mensagem em pt-BR em vez da página padrão do Flask.
        flash("Arquivo grande demais para o limite configurado "
              "(ATTACHMENT_MAX_MB). Reduza o arquivo ou ajuste o "
              "limite no servidor.", "erro")
        referrer = request.referrer or ""
        if referrer.startswith(request.host_url):
            return redirect(referrer)
        return redirect(url_for("dashboard"))

    # ---------------- autenticação ----------------
    def login_attempts_blocked(username):
        """Limite no banco: vale entre workers e sobrevive a restart.
        Mesma janela/limite de antes: 8 falhas em 10 minutos."""
        cutoff = _now() - timedelta(seconds=600)
        db.query(LoginAttempt).filter(
            LoginAttempt.attempted_at < cutoff).delete(
                synchronize_session=False)
        db.commit()
        tries = db.scalar(select(func.count(LoginAttempt.id)).where(
            LoginAttempt.username == username)) or 0
        return tries >= 8

    def finish_login(user, next_url, via_2fa=False, recovery_used=False):
        session.clear()
        session["uid"] = user.id
        session["sv"] = user.session_version or 0
        session["csrf"] = secrets.token_urlsafe(32)
        session.permanent = True
        db.query(LoginAttempt).filter(
            LoginAttempt.username == user.username.lower()).delete(
                synchronize_session=False)
        audit("login com 2FA" if via_2fa else "login", "user", user.id,
              details="código de recuperação usado" if recovery_used else "",
              user_id=user.id)
        db.commit()
        return redirect(local_path(next_url) or url_for("dashboard"))

    def check_second_factor(user, code):
        """TOTP ou código de recuperação. Retorna 'totp', 'recuperacao'
        ou None; consome o código (quem chama faz o commit)."""
        counter = verify_totp(user.totp_secret, code,
                              last_counter=user.totp_last_counter)
        if counter is not None:
            user.totp_last_counter = counter
            return "totp"
        hashes = recovery_hashes(user)
        digest = hash_recovery_code(code)
        for stored in hashes:
            if secrets.compare_digest(stored, digest):
                hashes.remove(stored)
                user.totp_recovery_hashes = json.dumps(hashes)
                return "recuperacao"
        return None

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()
            if login_attempts_blocked(username):
                flash("Muitas tentativas. Aguarde alguns minutos.", "erro")
                return render_template("login.html"), 429
            user = db.scalar(select(User).where(
                func.lower(User.username) == username))
            if user and user.active and check_password_hash(
                    user.password_hash, request.form.get("password", "")):
                if user.totp_enabled:
                    # Senha ok, mas a sessão só nasce após o 2º fator.
                    session.clear()
                    session["pending_2fa_uid"] = user.id
                    session["pending_2fa_exp"] = time.time() + 300
                    session["pending_2fa_next"] = request.args.get("next", "")
                    session["csrf"] = secrets.token_urlsafe(32)
                    return redirect(url_for("login_2fa"))
                return finish_login(user, request.args.get("next"))
            db.add(LoginAttempt(username=username))
            db.commit()
            flash("Usuário ou senha inválidos.", "erro")
        return render_template("login.html")

    @app.route("/login/2fa", methods=["GET", "POST"])
    def login_2fa():
        uid = session.get("pending_2fa_uid")
        user = db.get(User, uid) if uid else None
        if (not user or not user.active or not user.totp_enabled
                or time.time() > session.get("pending_2fa_exp", 0)):
            session.pop("pending_2fa_uid", None)
            flash("Sessão de login expirada. Entre novamente.", "erro")
            return redirect(url_for("login"))
        if request.method == "POST":
            if login_attempts_blocked(user.username.lower()):
                flash("Muitas tentativas. Aguarde alguns minutos.", "erro")
                return render_template("login_2fa.html"), 429
            result = check_second_factor(
                user, request.form.get("code", ""))
            if result:
                next_url = session.get("pending_2fa_next", "")
                remaining = len(recovery_hashes(user))
                response = finish_login(
                    user, next_url, via_2fa=True,
                    recovery_used=result == "recuperacao")
                if result == "recuperacao":
                    flash("Código de recuperação usado. Restam "
                          f"{remaining}. Gere novos em Minha conta "
                          "se estiverem acabando.", "erro")
                return response
            db.add(LoginAttempt(username=user.username.lower()))
            audit("falha no 2FA", "user", user.id, user_id=user.id)
            db.commit()
            flash("Código inválido. Confira o app autenticador "
                  "(ou use um código de recuperação).", "erro")
        return render_template("login_2fa.html")

    @app.post("/login/2fa/cancelar")
    def login_2fa_cancel():
        session.clear()
        return redirect(url_for("login"))

    @app.post("/logout")
    @login_required()
    def logout():
        audit("logout", "user", g.user.id)
        db.commit()
        session.clear()
        return redirect(url_for("login"))

    @app.route("/minha-senha", methods=["GET", "POST"])
    @login_required()
    def change_password():
        if request.method == "POST":
            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            if not check_password_hash(g.user.password_hash, current):
                flash("Senha atual incorreta.", "erro")
            elif len(new) < 10:
                flash("A nova senha precisa de pelo menos 10 caracteres.",
                      "erro")
            elif new != confirm:
                flash("A confirmação não confere com a nova senha.", "erro")
            elif new == current:
                flash("A nova senha precisa ser diferente da atual.", "erro")
            else:
                g.user.password_hash = generate_password_hash(new)
                # Invalida as outras sessões; esta continua válida.
                g.user.session_version = (g.user.session_version or 0) + 1
                audit("trocar própria senha", "user", g.user.id)
                db.commit()
                session["sv"] = g.user.session_version
                session["csrf"] = secrets.token_urlsafe(32)
                flash("Senha alterada. Outras sessões foram encerradas.",
                      "ok")
                return redirect(url_for("dashboard"))
        return render_template("change_password.html")

    @app.route("/minha-conta")
    @login_required()
    def my_account():
        return render_template(
            "minha_conta.html",
            recovery_remaining=len(recovery_hashes(g.user)))

    @app.post("/minha-conta/2fa/iniciar")
    @login_required()
    def totp_setup_start():
        if g.user.totp_enabled:
            flash("O 2FA já está ativo na sua conta.", "erro")
            return redirect(url_for("my_account"))
        if not check_password_hash(g.user.password_hash,
                                   request.form.get("password", "")):
            flash("Senha incorreta.", "erro")
            return redirect(url_for("my_account"))
        # O segredo fica só na sessão até ser confirmado com um código;
        # nada é gravado no banco numa ativação abandonada no meio.
        session["totp_setup_secret"] = generate_totp_secret()
        return redirect(url_for("totp_setup"))

    @app.route("/minha-conta/2fa/configurar", methods=["GET", "POST"])
    @login_required()
    def totp_setup():
        secret = session.get("totp_setup_secret")
        if g.user.totp_enabled or not secret:
            return redirect(url_for("my_account"))
        if request.method == "POST":
            counter = verify_totp(secret, request.form.get("code", ""))
            if counter is None:
                flash("Código inválido. Confira o app e tente de novo.",
                      "erro")
            else:
                codes = generate_recovery_codes()
                g.user.totp_secret = secret
                g.user.totp_enabled = True
                g.user.totp_enabled_at = _now()
                g.user.totp_last_counter = counter
                g.user.totp_recovery_hashes = json.dumps(
                    [hash_recovery_code(c) for c in codes])
                # Outras sessões passam a precisar entrar com 2FA.
                g.user.session_version = (g.user.session_version or 0) + 1
                audit("ativar 2FA", "user", g.user.id)
                db.commit()
                session.pop("totp_setup_secret", None)
                session["sv"] = g.user.session_version
                flash("2FA ativado. Guarde os códigos de recuperação "
                      "abaixo: eles aparecem só desta vez.", "ok")
                return render_template(
                    "minha_conta.html", recovery_codes=codes,
                    recovery_remaining=len(codes))
        uri = totp_uri(secret, g.user.username, app.config["CLINIC_NAME"])
        qr_svg = segno.make(uri, error="m").svg_inline(scale=4)
        return render_template("totp_setup.html", secret=secret,
                               qr_svg=qr_svg)

    @app.post("/minha-conta/2fa/cancelar")
    @login_required()
    def totp_setup_cancel():
        session.pop("totp_setup_secret", None)
        return redirect(url_for("my_account"))

    def _confirm_password_and_code():
        """Para desativar/regenerar: senha atual + segundo fator válido."""
        if not check_password_hash(g.user.password_hash,
                                   request.form.get("password", "")):
            flash("Senha incorreta.", "erro")
            return False
        if not check_second_factor(g.user, request.form.get("code", "")):
            flash("Código do autenticador (ou de recuperação) inválido.",
                  "erro")
            return False
        return True

    @app.post("/minha-conta/2fa/desativar")
    @login_required()
    def totp_disable():
        if not g.user.totp_enabled:
            return redirect(url_for("my_account"))
        if _confirm_password_and_code():
            g.user.totp_secret = ""
            g.user.totp_enabled = False
            g.user.totp_enabled_at = None
            g.user.totp_recovery_hashes = ""
            g.user.totp_last_counter = -1
            g.user.session_version = (g.user.session_version or 0) + 1
            audit("desativar 2FA", "user", g.user.id)
            db.commit()
            session["sv"] = g.user.session_version
            flash("2FA desativado.", "ok")
        return redirect(url_for("my_account"))

    @app.post("/minha-conta/2fa/recuperacao")
    @login_required()
    def totp_regenerate_recovery():
        if not g.user.totp_enabled:
            return redirect(url_for("my_account"))
        if _confirm_password_and_code():
            codes = generate_recovery_codes()
            g.user.totp_recovery_hashes = json.dumps(
                [hash_recovery_code(c) for c in codes])
            audit("gerar novos códigos de recuperação 2FA", "user",
                  g.user.id)
            db.commit()
            flash("Novos códigos gerados (os antigos deixaram de valer). "
                  "Eles aparecem só desta vez.", "ok")
            return render_template("minha_conta.html",
                                   recovery_codes=codes,
                                   recovery_remaining=len(codes))
        return redirect(url_for("my_account"))

    @app.route("/usuarios", methods=["GET", "POST"])
    @login_required("admin")
    def users():
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()
            role = request.form.get("role", "recepcao")
            pw = request.form.get("password", "")
            if not re.fullmatch(r"[a-z0-9._-]{3,60}", username):
                flash("Usuário inválido (letras, números, . _ -).", "erro")
            elif role not in ROLES or len(pw) < 8:
                flash("Perfil inválido ou senha com menos de 8 caracteres.", "erro")
            elif db.scalar(select(User).where(
                    func.lower(User.username) == username)):
                flash("Já existe usuário com esse login.", "erro")
            else:
                new_user = User(
                    username=username,
                    name=request.form.get("name", "").strip() or username,
                    role=role, password_hash=generate_password_hash(pw))
                db.add(new_user)
                db.flush()
                audit("criar usuário", "user", new_user.id,
                      details=f"login {username}, perfil {role}")
                db.commit()
                flash("Usuário criado.", "ok")
                return redirect(url_for("users"))
        return render_template("users.html",
                               users=db.scalars(select(User).order_by(User.name)).all())

    @app.post("/usuarios/<int:uid>/alternar")
    @login_required("admin")
    def user_toggle(uid):
        u = db.get(User, uid) or abort(404)
        if u.id == g.user.id:
            flash("Você não pode inativar o próprio usuário.", "erro")
        else:
            u.active = not u.active
            audit("alternar usuário", "user", u.id,
                  details=f"{u.username} {'ativado' if u.active else 'inativado'}")
            db.commit()
        return redirect(url_for("users"))

    @app.post("/usuarios/<int:uid>/resetar-2fa")
    @login_required("admin")
    def user_reset_2fa(uid):
        u = db.get(User, uid) or abort(404)
        if u.id == g.user.id:
            flash("Para a sua própria conta, use Minha conta.", "erro")
        elif not u.totp_enabled:
            flash("Esse usuário não tem 2FA ativo.", "erro")
        else:
            u.totp_secret = ""
            u.totp_enabled = False
            u.totp_enabled_at = None
            u.totp_recovery_hashes = ""
            u.totp_last_counter = -1
            # Encerra as sessões dele: próximo login só com senha,
            # e ele deve reativar o 2FA em Minha conta.
            u.session_version = (u.session_version or 0) + 1
            audit("resetar 2FA de usuário", "user", u.id,
                  details=f"login {u.username}")
            db.commit()
            flash(f"2FA de {u.name} resetado. Peça para reativar em "
                  "Minha conta no próximo acesso.", "ok")
        return redirect(url_for("users"))

    # ---------------- auditoria (só admin) ----------------
    @app.route("/auditoria")
    @login_required("admin")
    def audit_page():
        per_page = 50
        try:
            page = max(1, int(request.args.get("pagina", 1)))
        except ValueError:
            page = 1
        user_id = request.args.get("usuario", "")
        action_q = request.args.get("acao", "").strip()
        entity_q = request.args.get("entidade", "").strip()
        date_from = request.args.get("de", "").strip()
        date_to = request.args.get("ate", "").strip()
        stmt = select(AuditLog)
        count_stmt = select(func.count(AuditLog.id))
        filters = []
        if user_id.isdigit():
            filters.append(AuditLog.user_id == int(user_id))
        if action_q:
            filters.append(AuditLog.action.ilike(f"%{action_q}%"))
        if entity_q:
            filters.append(AuditLog.entity == entity_q)
        # created_at é UTC; o filtro de período é em data local (SP).
        for value, is_end in ((date_from, False), (date_to, True)):
            if not value:
                continue
            try:
                day = date.fromisoformat(value)
            except ValueError:
                continue
            local = datetime.combine(
                day + timedelta(days=1) if is_end else day,
                datetime.min.time(), tzinfo=LOCAL_TZ)
            utc_naive = local.astimezone(timezone.utc).replace(tzinfo=None)
            filters.append(AuditLog.created_at < utc_naive if is_end
                           else AuditLog.created_at >= utc_naive)
        for f in filters:
            stmt = stmt.where(f)
            count_stmt = count_stmt.where(f)
        total = db.scalar(count_stmt) or 0
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        rows = db.scalars(stmt.order_by(AuditLog.created_at.desc(),
                                        AuditLog.id.desc())
                          .limit(per_page)
                          .offset((page - 1) * per_page)).all()
        entities = sorted({e for e in db.scalars(
            select(AuditLog.entity).distinct()) if e})
        return render_template(
            "auditoria.html", rows=rows, total=total, page=page,
            pages=pages, entities=entities,
            all_users=db.scalars(select(User).order_by(User.name)).all(),
            filtros={"usuario": user_id, "acao": action_q,
                     "entidade": entity_q, "de": date_from,
                     "ate": date_to})

    # ---------------- exportação completa (só admin) ----------------
    def _csv_bytes(headers, rows):
        def cell(value):
            if value is None:
                return ""
            if isinstance(value, bool):
                return "sim" if value else "não"
            if isinstance(value, (datetime, date)):
                return value.isoformat(sep=" ") \
                    if isinstance(value, datetime) else value.isoformat()
            text_value = str(value)
            # Evita fórmula executável ao abrir no Excel/planilha.
            if text_value[:1] in ("=", "+", "-", "@", "\t", "\r"):
                return "'" + text_value
            return text_value
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(headers)
        for row in rows:
            writer.writerow([cell(v) for v in row])
        # utf-8-sig: Excel em pt-BR abre acentos sem configuração.
        return buf.getvalue().encode("utf-8-sig")

    @app.get("/exportar")
    @login_required("admin")
    def export_data():
        """Zip com CSVs de tudo (sem senhas nem segredos de 2FA).

        Serve para portabilidade/LGPD e como cópia legível; NÃO
        substitui o backup do banco (deploy/backup-db.sh).
        """
        patients = db.scalars(select(Patient).order_by(Patient.id)).all()
        users_all = db.scalars(select(User).order_by(User.id)).all()
        patient_name = {p.id: p.name for p in patients}
        user_name = {u.id: u.name for u in users_all}
        products = db.scalars(select(Product).order_by(Product.id)).all()
        product_name = {p.id: p.name for p in products}
        appointments = db.scalars(
            select(Appointment).order_by(Appointment.id)).all()
        evolutions = db.scalars(
            select(Evolution).order_by(Evolution.id)).all()
        budgets = db.scalars(select(Budget).order_by(Budget.id)).all()
        budget_items = db.scalars(
            select(BudgetItem).order_by(BudgetItem.id)).all()
        payments = db.scalars(select(Payment).order_by(Payment.id)).all()
        lots = db.scalars(select(StockLot).order_by(StockLot.id)).all()
        movements = db.scalars(
            select(StockMovement).order_by(StockMovement.id)).all()
        conversations = db.scalars(
            select(WaConversation).order_by(WaConversation.id)).all()
        pix_charges = db.scalars(
            select(PixCharge).order_by(PixCharge.id)).all()
        statement_entries = db.scalars(select(BankStatementEntry).order_by(
            BankStatementEntry.id)).all()
        nfse_invoices = db.scalars(
            select(NfseInvoice).order_by(NfseInvoice.id)).all()
        signable_docs = db.scalars(select(SignableDocument).order_by(
            SignableDocument.id)).all()
        operators = db.scalars(select(InsuranceOperator).order_by(
            InsuranceOperator.id)).all()
        operator_name = {o.id: o.name for o in operators}
        ins_procedures = db.scalars(select(InsuranceProcedure).order_by(
            InsuranceProcedure.id)).all()
        eligibility = db.scalars(select(EligibilityCheck).order_by(
            EligibilityCheck.id)).all()
        authorizations = db.scalars(select(AuthorizationRequest).order_by(
            AuthorizationRequest.id)).all()
        ins_guides = db.scalars(select(InsuranceGuide).order_by(
            InsuranceGuide.id)).all()
        ins_guide_items = db.scalars(select(InsuranceGuideItem).order_by(
            InsuranceGuideItem.id)).all()
        ins_batches = db.scalars(select(InsuranceBatch).order_by(
            InsuranceBatch.id)).all()
        ins_glosas = db.scalars(select(InsuranceGlosa).order_by(
            InsuranceGlosa.id)).all()
        ins_appeals = db.scalars(select(InsuranceAppeal).order_by(
            InsuranceAppeal.id)).all()
        # Bloco 4 (CRM)
        stage_events = db.scalars(select(BudgetStageEvent).order_by(
            BudgetStageEvent.id)).all()
        crm_tasks = db.scalars(select(CrmTask).order_by(
            CrmTask.id)).all()
        recall_campaigns = db.scalars(select(RecallCampaign).order_by(
            RecallCampaign.id)).all()
        recall_recipients = db.scalars(select(RecallRecipient).order_by(
            RecallRecipient.id)).all()
        waitlist_entries = db.scalars(select(WaitlistEntry).order_by(
            WaitlistEntry.id)).all()
        waitlist_offers = db.scalars(select(WaitlistOffer).order_by(
            WaitlistOffer.id)).all()
        # Bloco 5 (clínico): odontograma completo e só os METADADOS
        # dos anexos — binário não entra no zip (backup do volume de
        # anexos é à parte, ver README).
        odonto_entries = db.scalars(select(OdontogramEntry).order_by(
            OdontogramEntry.id)).all()
        attachments = db.scalars(select(PatientAttachment).order_by(
            PatientAttachment.id)).all()
        # Bloco 6: preços, checklists POP e rascunhos de IA (sem
        # chave de provedor — ela nunca é gravada no banco).
        price_sources = db.scalars(select(PriceSource).order_by(
            PriceSource.id)).all()
        price_observations = db.scalars(select(PriceObservation).order_by(
            PriceObservation.id)).all()
        pop_runs = db.scalars(select(PopChecklistRun).order_by(
            PopChecklistRun.id)).all()
        pop_items = db.scalars(select(PopChecklistItem).order_by(
            PopChecklistItem.id)).all()
        ai_drafts = db.scalars(select(AiDraft).order_by(
            AiDraft.id)).all()

        datasets = [
            ("pacientes.csv",
             ["id", "nome", "cpf", "nascimento", "telefone", "email",
              "endereco", "tipo", "convenio", "operadora_id",
              "carteirinha", "carteirinha_validade", "plano", "alertas",
              "consentimento_contato", "consentimento_em", "ativo",
              "criado_em"],
             [(p.id, p.name, p.cpf, p.birth_date, p.phone, p.email,
               p.address, p.payer_type, p.insurer,
               p.insurer_operator_id, p.insurer_card,
               p.insurer_card_expiry, p.insurer_plan,
               p.alerts, p.consent_contact, p.consent_at, p.active,
               p.created_at) for p in patients]),
            ("anamnese.csv",
             ["paciente_id", "paciente", "anamnese", "atualizada_em"],
             [(p.id, p.name, p.anamnesis, p.anamnesis_updated_at)
              for p in patients if p.anamnesis]),
            ("agenda.csv",
             ["id", "paciente_id", "paciente", "dentista_id", "dentista",
              "inicio", "duracao_min", "procedimento", "status",
              "observacoes", "confirmacao_enviada_em", "canal_confirmacao"],
             [(a.id, a.patient_id, patient_name.get(a.patient_id, ""),
               a.dentist_id, user_name.get(a.dentist_id, ""), a.starts_at,
               a.duration_min, a.procedure, a.status, a.notes,
               a.confirmation_sent_at, a.confirmation_channel)
              for a in appointments]),
            ("evolucoes.csv",
             ["id", "paciente_id", "paciente", "dentista_id", "dentista",
              "dente", "procedimento", "evolucao", "criado_em"],
             [(e.id, e.patient_id, patient_name.get(e.patient_id, ""),
               e.dentist_id, user_name.get(e.dentist_id, ""), e.tooth,
               e.procedure, e.notes, e.created_at) for e in evolutions]),
            ("orcamentos.csv",
             ["id", "paciente_id", "paciente", "operadora_id",
              "operadora", "status", "etapa_funil", "etapa_desde",
              "dentista_id", "dentista", "origem", "motivo_perda",
              "motivo_perda_texto", "observacoes",
              "total_centavos", "criado_em"],
             [(b.id, b.patient_id, patient_name.get(b.patient_id, ""),
               b.insurer_operator_id,
               operator_name.get(b.insurer_operator_id, ""),
               b.status, b.funnel_stage, b.stage_changed_at,
               b.dentist_id, user_name.get(b.dentist_id, ""),
               b.origin, b.lost_reason, b.lost_reason_text,
               b.notes, b.total_cents, b.created_at)
              for b in budgets]),
            ("orcamento_itens.csv",
             ["id", "orcamento_id", "descricao", "codigo_tuss", "dente",
              "quantidade", "valor_unitario_centavos"],
             [(i.id, i.budget_id, i.description, i.tuss_code, i.tooth,
               i.qty,
               i.unit_cents) for i in budget_items]),
            ("pagamentos.csv",
             ["id", "paciente_id", "paciente", "orcamento_id",
              "valor_centavos", "forma", "pago_em", "observacoes",
              "registrado_por"],
             [(p.id, p.patient_id, patient_name.get(p.patient_id, ""),
               p.budget_id, p.amount_cents, p.method, p.paid_at, p.notes,
               user_name.get(p.created_by, "")) for p in payments]),
            ("produtos.csv",
             ["id", "nome", "categoria", "unidade", "estoque_minimo",
              "local", "saldo_total", "ativo"],
             [(p.id, p.name, p.category, p.unit, p.min_stock, p.location,
               p.balance, p.active) for p in products]),
            ("estoque_lotes.csv",
             ["id", "produto_id", "produto", "codigo", "lote", "validade",
              "fornecedor", "custo_unitario_centavos", "quantidade_entrada",
              "saldo", "recebido_em"],
             [(l.id, l.product_id, product_name.get(l.product_id, ""),
               l.code, l.batch, l.expiry, l.supplier, l.unit_cost_cents,
               l.qty_in, l.qty_balance, l.received_at) for l in lots]),
            ("estoque_movimentos.csv",
             ["id", "lote_id", "produto", "tipo", "quantidade", "motivo",
              "usuario", "criado_em"],
             [(m.id, m.lot_id,
               product_name.get(m.lot.product_id, "") if m.lot else "",
               m.kind, m.qty, m.reason, user_name.get(m.user_id, ""),
               m.created_at) for m in movements]),
            # Resumo das conversas (sem o corpo das mensagens).
            ("whatsapp_conversas.csv",
             ["id", "telefone", "contato", "paciente_id", "paciente",
              "mensagens_recebidas", "mensagens_enviadas",
              "automacao_pausada", "opt_out", "ultima_mensagem_em",
              "demanda_aberta_categoria", "demanda_aberta_status",
              "oportunidades", "criada_em"],
             [(c.id, c.phone, c.contact_name, c.patient_id,
               patient_name.get(c.patient_id, ""),
               sum(1 for m in c.messages if m.direction == "in"),
               sum(1 for m in c.messages if m.direction == "out"),
               c.automation_paused, c.opt_out, c.last_message_at,
               c.open_demand.category if c.open_demand else "",
               c.open_demand.status if c.open_demand else "",
               len(c.opportunities), c.created_at)
              for c in conversations]),
            ("pix_cobrancas.csv",
             ["id", "paciente_id", "paciente", "orcamento_id",
              "pagamento_id", "valor_centavos", "descricao",
              "vencimento", "txid", "modo", "status", "pago_em",
              "criado_em"],
             [(c.id, c.patient_id, patient_name.get(c.patient_id, ""),
               c.budget_id, c.payment_id, c.amount_cents, c.description,
               c.due_date, c.txid, c.provider, c.status, c.paid_at,
               c.created_at) for c in pix_charges]),
            ("conciliacao_extrato.csv",
             ["id", "formato", "id_externo", "data", "valor_centavos",
              "descricao", "status", "pagamento_id", "cobranca_pix_id"],
             [(e.id, e.source_format, e.external_id, e.posted_at,
               e.amount_cents, e.description, e.status,
               e.matched_payment_id, e.matched_charge_id)
              for e in statement_entries]),
            ("nfse.csv",
             ["id", "paciente_id", "paciente", "orcamento_id",
              "pagamento_id", "tomador", "documento_tomador",
              "servico", "codigo_servico", "municipio",
              "valor_centavos", "iss_bps", "status", "modo", "numero",
              "codigo_verificacao", "criado_em"],
             [(i.id, i.patient_id, patient_name.get(i.patient_id, ""),
               i.budget_id, i.payment_id, i.taker_name,
               i.taker_document, i.service_description, i.service_code,
               i.municipality_code, i.amount_cents, i.iss_rate_bps,
               i.status, i.provider, i.number, i.verification_code,
               i.created_at) for i in nfse_invoices]),
            # Sem token do link, sem IP/user-agent do aceite.
            ("assinaturas.csv",
             ["id", "paciente_id", "paciente", "orcamento_id", "tipo",
              "titulo", "hash_sha256", "status", "modo", "assinante",
              "cpf_assinante", "assinado_em", "criado_em"],
             [(d.id, d.patient_id, patient_name.get(d.patient_id, ""),
               d.budget_id, d.kind, d.title, d.content_hash,
               d.display_status, d.provider, d.signer_name,
               d.signer_cpf, d.signed_at, d.created_at)
              for d in signable_docs]),
            ("convenio_operadoras.csv",
             ["id", "nome", "registro_ans", "codigo_prestador",
              "exige_autorizacao_previa", "prazo_autorizacao_dias",
              "prazo_envio_dias", "prazo_recurso_dias",
              "carencia_observacoes", "documentos_exigidos",
              "portal", "ativo", "criado_em"],
             [(o.id, o.name, o.ans_registry, o.provider_code,
               o.requires_prior_auth, o.auth_deadline_days,
               o.submission_deadline_days, o.appeal_deadline_days,
               o.waiting_period_notes, o.required_documents,
               o.portal_url, o.active, o.created_at)
              for o in operators]),
            ("convenio_tabela_procedimentos.csv",
             ["id", "operadora_id", "operadora", "codigo_tuss",
              "descricao", "valor_centavos", "ativo"],
             [(i.id, i.operator_id,
               operator_name.get(i.operator_id, ""), i.tuss_code,
               i.description, i.value_cents, i.active)
              for i in ins_procedures]),
            ("convenio_elegibilidade.csv",
             ["id", "operadora_id", "operadora", "paciente_id",
              "paciente", "resultado", "protocolo", "origem",
              "detalhes", "verificado_em"],
             [(e.id, e.operator_id,
               operator_name.get(e.operator_id, ""), e.patient_id,
               patient_name.get(e.patient_id, ""), e.result,
               e.protocol, e.source, e.details, e.checked_at)
              for e in eligibility]),
            ("convenio_autorizacoes.csv",
             ["id", "operadora_id", "operadora", "paciente_id",
              "paciente", "orcamento_id", "agendamento_id",
              "codigo_tuss", "descricao", "quantidade", "status",
              "numero_guia", "protocolo", "origem", "solicitada_em",
              "validade", "criado_em"],
             [(a.id, a.operator_id,
               operator_name.get(a.operator_id, ""), a.patient_id,
               patient_name.get(a.patient_id, ""), a.budget_id,
               a.appointment_id, a.tuss_code, a.description, a.qty,
               a.display_status, a.guide_number, a.protocol, a.source,
               a.requested_at, a.valid_until, a.created_at)
              for a in authorizations]),
            ("convenio_guias.csv",
             ["id", "numero_guia", "operadora_id", "operadora",
              "paciente_id", "paciente", "orcamento_id",
              "agendamento_id", "autorizacao_id", "lote_id",
              "pagamento_id", "status", "data_atendimento",
              "total_centavos", "recebido_centavos", "protocolo",
              "enviada_em", "retorno_em", "status_retorno",
              "criado_em"],
             [(g.id, g.guide_number, g.operator_id,
               operator_name.get(g.operator_id, ""), g.patient_id,
               patient_name.get(g.patient_id, ""), g.budget_id,
               g.appointment_id, g.authorization_id, g.batch_id,
               g.payment_id, g.status, g.service_date,
               g.total_cents, g.received_cents, g.protocol,
               g.submitted_at, g.returned_at, g.return_status,
               g.created_at) for g in ins_guides]),
            ("convenio_guia_itens.csv",
             ["id", "guia_id", "codigo_tuss", "descricao", "dente",
              "face", "quantidade", "valor_unitario_centavos",
              "total_centavos"],
             [(i.id, i.guide_id, i.tuss_code, i.description, i.tooth,
               i.face, i.qty, i.unit_cents, i.total_cents)
              for i in ins_guide_items]),
            ("convenio_lotes.csv",
             ["id", "numero", "operadora_id", "operadora", "status",
              "protocolo", "enviado_em", "retorno_em", "criado_em"],
             [(b.id, b.number, b.operator_id,
               operator_name.get(b.operator_id, ""), b.status,
               b.protocol, b.submitted_at, b.returned_at,
               b.created_at) for b in ins_batches]),
            ("convenio_glosas.csv",
             ["id", "guia_id", "valor_centavos", "motivo_codigo_ans",
              "motivo", "notificada_em", "prazo_recurso", "status",
              "criado_em"],
             [(g.id, g.guide_id, g.amount_cents, g.reason_code,
               g.reason_description, g.notified_at,
               g.appeal_deadline, g.status, g.created_at)
              for g in ins_glosas]),
            ("convenio_recursos_glosa.csv",
             ["id", "glosa_id", "texto", "status", "protocolo",
              "enviado_em", "resultado", "resultado_em",
              "recuperado_centavos", "criado_em"],
             [(a.id, a.glosa_id, a.text, a.status, a.protocol,
               a.sent_at, a.result, a.result_at, a.recovered_cents,
               a.created_at) for a in ins_appeals]),
            ("crm_orcamento_etapas.csv",
             ["id", "orcamento_id", "de_etapa", "para_etapa", "motivo",
              "usuario", "criado_em"],
             [(e.id, e.budget_id, e.from_stage, e.to_stage, e.reason,
               user_name.get(e.user_id, ""), e.created_at)
              for e in stage_events]),
            ("crm_tarefas.csv",
             ["id", "orcamento_id", "paciente_id", "paciente", "titulo",
              "responsavel", "vencimento", "status", "observacoes",
              "criada_por", "concluida_em", "criada_em"],
             [(t.id, t.budget_id, t.patient_id,
               patient_name.get(t.patient_id, ""), t.title,
               user_name.get(t.assigned_to, ""), t.due_date, t.status,
               t.notes, user_name.get(t.created_by, ""), t.completed_at,
               t.created_at) for t in crm_tasks]),
            ("crm_campanhas_recall.csv",
             ["id", "nome", "segmento", "mensagem_modelo", "status",
              "limite_envio", "criada_por", "enviada_em", "criada_em"],
             [(c.id, c.name, c.segment, c.message_template, c.status,
               c.send_limit, user_name.get(c.created_by, ""), c.sent_at,
               c.created_at) for c in recall_campaigns]),
            ("crm_campanha_destinatarios.csv",
             ["id", "campanha_id", "paciente_id", "paciente", "status",
              "motivo_bloqueio", "detalhe_segmento", "enviado_em",
              "respondeu_em", "agendamento_id", "orcamento_convertido_id",
              "convertido_em", "criado_em"],
             [(r.id, r.campaign_id, r.patient_id,
               patient_name.get(r.patient_id, ""), r.status,
               r.blocked_reason, r.detail, r.sent_at, r.responded_at,
               r.appointment_id, r.converted_budget_id, r.converted_at,
               r.created_at) for r in recall_recipients]),
            ("crm_lista_espera.csv",
             ["id", "paciente_id", "paciente", "dentista_id", "dentista",
              "procedimento", "janela_inicio", "janela_fim", "periodo",
              "prioridade", "status", "consentimento_encaixe",
              "observacoes", "criada_por", "criada_em"],
             [(e.id, e.patient_id, patient_name.get(e.patient_id, ""),
               e.dentist_id, user_name.get(e.dentist_id, ""),
               e.procedure, e.window_start, e.window_end,
               e.preferred_period, e.priority, e.status,
               e.consent_confirmed, e.notes,
               user_name.get(e.created_by, ""), e.created_at)
              for e in waitlist_entries]),
            ("crm_ofertas_encaixe.csv",
             ["id", "lista_espera_id", "paciente_id", "paciente",
              "consulta_cancelada_id", "dentista_id", "dentista",
              "horario_oferecido", "duracao_min", "procedimento",
              "status", "envio_status", "envio_detalhe", "expira_em",
              "respondido_em", "agendamento_criado_id", "criada_em"],
             [(o.id, o.entry_id,
               o.entry.patient_id if o.entry else None,
               patient_name.get(o.entry.patient_id, "") if o.entry else "",
               o.source_appointment_id, o.dentist_id,
               user_name.get(o.dentist_id, ""), o.offered_starts_at,
               o.duration_min, o.procedure, o.status, o.send_status,
               o.send_detail, o.expires_at, o.responded_at,
               o.created_appointment_id, o.created_at)
              for o in waitlist_offers]),
            ("odontograma.csv",
             ["id", "paciente_id", "paciente", "dente_fdi", "faces",
              "condicao", "etapa", "procedimento", "orcamento_id",
              "evolucao_id", "observacoes", "registrado_por",
              "criado_em", "anulado_em", "anulado_por",
              "motivo_anulacao"],
             [(e.id, e.patient_id, patient_name.get(e.patient_id, ""),
               e.tooth, e.faces, e.condition, e.stage, e.procedure,
               e.budget_id, e.evolution_id, e.notes,
               user_name.get(e.created_by, ""), e.created_at,
               e.voided_at, user_name.get(e.voided_by, ""),
               e.void_reason) for e in odonto_entries]),
            # Metadados dos anexos, sem o binário e sem o nome
            # armazenado: o hash permite conferir a cópia do volume.
            ("anexos_metadados.csv",
             ["id", "paciente_id", "paciente", "evolucao_id", "dente_fdi",
              "categoria", "descricao", "nome_original", "tipo",
              "tamanho_bytes", "sha256", "enviado_por", "criado_em",
              "excluido_em", "excluido_por", "motivo_exclusao"],
             [(a.id, a.patient_id, patient_name.get(a.patient_id, ""),
               a.evolution_id, a.tooth, a.category, a.description,
               a.original_name, a.content_type, a.size_bytes, a.sha256,
               user_name.get(a.uploaded_by, ""), a.created_at,
               a.deleted_at, user_name.get(a.deleted_by, ""),
               a.delete_reason) for a in attachments]),
            ("precos_fontes.csv",
             ["id", "produto_id", "produto", "nome", "tipo", "url",
              "regex_preco", "coleta_ativa", "termos_confirmados",
              "ultima_coleta", "ultimo_erro", "criada_em"],
             [(s.id, s.product_id, product_name.get(s.product_id, ""),
               s.name, s.kind, s.url, s.price_regex, s.active,
               s.terms_confirmed, s.last_checked_at, s.last_error,
               s.created_at) for s in price_sources]),
            ("precos_observacoes.csv",
             ["id", "produto_id", "produto", "fonte_id", "fornecedor",
              "tipo", "preco_centavos", "frete_centavos",
              "total_centavos", "url", "observado_em", "valido_ate",
              "status", "criada_em"],
             [(o.id, o.product_id, product_name.get(o.product_id, ""),
               o.source_id, o.supplier_name, o.kind, o.price_cents,
               o.freight_cents, o.total_cents, o.url, o.observed_at,
               o.valid_until, o.status, o.created_at)
              for o in price_observations]),
            ("pop_checklists.csv",
             ["id", "area", "titulo", "paciente_id", "paciente",
              "atendimento_id", "responsavel", "status", "itens_feitos",
              "itens_total", "evolucao_id", "concluido_em", "criado_em"],
             [(r.id, r.area, r.title, r.patient_id,
               patient_name.get(r.patient_id, ""), r.appointment_id,
               user_name.get(r.responsible_id, ""), r.status,
               r.done_count, len(r.items), r.evolution_id,
               r.completed_at, r.created_at) for r in pop_runs]),
            ("pop_checklist_itens.csv",
             ["id", "checklist_id", "posicao", "item", "feito",
              "feito_por", "feito_em", "observacao"],
             [(i.id, i.run_id, i.position, i.text, i.done,
               user_name.get(i.done_by, ""), i.done_at, i.notes)
              for i in pop_items]),
            ("ia_rascunhos.csv",
             ["id", "tipo", "paciente_id", "paciente", "conversa_id",
              "status", "provedor", "modelo", "fallback_local",
              "texto_final", "aplicado_em", "aplicado_id",
              "criado_por", "revisado_por", "revisado_em", "criado_em"],
             [(d.id, d.kind, d.patient_id,
               patient_name.get(d.patient_id, ""), d.conversation_id,
               d.status, d.provider, d.model, d.used_fallback,
               d.final_text, d.applied_entity, d.applied_id,
               user_name.get(d.created_by, ""),
               user_name.get(d.reviewed_by, ""), d.reviewed_at,
               d.created_at) for d in ai_drafts]),
            ("usuarios.csv",
             ["id", "login", "nome", "perfil", "ativo", "2fa_ativo",
              "criado_em"],
             [(u.id, u.username, u.name, u.role, u.active,
               bool(u.totp_enabled), u.created_at) for u in users_all]),
        ]
        generated_at = _now()
        counts = {name: len(rows) for name, _h, rows in datasets}
        metadata = {
            "formato": "loddi-exportacao-v1",
            "clinica": app.config["CLINIC_NAME"],
            "gerado_em_utc": generated_at.isoformat() + "Z",
            "gerado_em_sao_paulo": fmt_localtime(generated_at),
            "gerado_por": g.user.username,
            "arquivos": counts,
            "total_registros": sum(counts.values()),
            "csv": "separador ';', UTF-8 com BOM, valores monetários "
                   "em centavos",
            "observacoes": "Sem senhas, sem segredos/códigos de 2FA e "
                           "sem o corpo das mensagens de WhatsApp "
                           "(só o resumo das conversas). Anexos do "
                           "prontuário entram só como metadados "
                           "(anexos_metadados.csv, com SHA-256): os "
                           "arquivos ficam no volume de anexos "
                           "(ATTACHMENTS_DIR) e precisam de backup "
                           "junto ao banco. Não substitui o backup "
                           "do banco de dados.",
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, headers, rows in datasets:
                zf.writestr(name, _csv_bytes(headers, rows))
            zf.writestr("metadados.json", json.dumps(
                metadata, ensure_ascii=False, indent=2))
        buf.seek(0)
        audit("exportar dados", "exportacao",
              details=f"{metadata['total_registros']} registros em "
                      f"{len(datasets)} CSVs")
        db.commit()
        stamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d-%H%M")
        return send_file(buf, mimetype="application/zip",
                         as_attachment=True,
                         download_name=f"loddi-exportacao-{stamp}.zip")

    # ---------------- dashboard ----------------
    @app.route("/")
    @login_required()
    def dashboard():
        today = date.today()
        start = datetime.combine(today, datetime.min.time())
        end = start + timedelta(days=1)
        todays = db.scalars(select(Appointment).where(
            Appointment.starts_at >= start, Appointment.starts_at < end,
            Appointment.status != "cancelado").order_by(
            Appointment.starts_at)).all()
        pending = db.scalar(select(func.count(Appointment.id)).where(
            Appointment.starts_at >= start,
            Appointment.starts_at < end + timedelta(days=1),
            Appointment.status == "agendado")) or 0
        products = db.scalars(select(Product).where(Product.active)).all()
        low = [p for p in products if p.balance <= p.min_stock]
        soon = db.scalars(select(StockLot).where(
            StockLot.qty_balance > 0, StockLot.expiry.is_not(None),
            StockLot.expiry <= today + timedelta(days=30)).order_by(
            StockLot.expiry)).all()
        received_today = db.scalar(select(func.coalesce(
            func.sum(Payment.amount_cents), 0)).where(
            Payment.paid_at == today)) or 0
        received_month = db.scalar(select(func.coalesce(
            func.sum(Payment.amount_cents), 0)).where(
            Payment.paid_at >= today.replace(day=1))) or 0
        wa_demands = db.scalars(select(WaDemand).where(
            WaDemand.status.notin_(["resolvida", "cancelada"])).order_by(
            WaDemand.priority.desc(), WaDemand.created_at).limit(8)).all()
        return render_template("dashboard.html", todays=todays, pending=pending,
                               low=low, soon=soon,
                               received_today=received_today,
                               received_month=received_month,
                               wa_demands=wa_demands)

    # ---------------- pacientes ----------------
    def active_operators():
        return db.scalars(select(InsuranceOperator).where(
            InsuranceOperator.active).order_by(
            InsuranceOperator.name)).all()

    def patient_from_form(p):
        p.name = request.form.get("name", "").strip()
        p.cpf = re.sub(r"\D", "", request.form.get("cpf", ""))
        p.phone = request.form.get("phone", "").strip()
        p.email = request.form.get("email", "").strip()
        p.address = request.form.get("address", "").strip()
        p.payer_type = ("convenio" if request.form.get("payer_type") == "convenio"
                        else "particular")
        p.insurer = request.form.get("insurer", "").strip()
        p.insurer_card = request.form.get("insurer_card", "").strip()
        # Bloco 3: operadora cadastrada (select) tem prioridade e
        # sincroniza o texto legado `insurer`.
        operator = None
        raw_operator = request.form.get("insurer_operator_id", "")
        if raw_operator:
            try:
                operator = db.get(InsuranceOperator, int(raw_operator))
            except ValueError:
                operator = None
        p.insurer_operator_id = operator.id if operator else None
        if operator:
            p.insurer = operator.name
            p.payer_type = "convenio"
        expiry = request.form.get("insurer_card_expiry", "")
        try:
            p.insurer_card_expiry = (date.fromisoformat(expiry)
                                     if expiry else None)
        except ValueError:
            p.insurer_card_expiry = None
        p.insurer_plan = request.form.get("insurer_plan", "").strip()
        p.alerts = request.form.get("alerts", "").strip()
        bd = request.form.get("birth_date", "")
        p.birth_date = date.fromisoformat(bd) if bd else None
        consent = request.form.get("consent_contact") == "1"
        if consent and not p.consent_contact:
            p.consent_at = datetime.now(timezone.utc).replace(tzinfo=None)
        p.consent_contact = consent
        return p

    @app.route("/pacientes")
    @login_required()
    def patients():
        q = request.args.get("q", "").strip()
        stmt = select(Patient).where(Patient.active).order_by(Patient.name)
        if q:
            like = f"%{q}%"
            digits = re.sub(r"\D", "", q)
            stmt = stmt.where(Patient.name.ilike(like) |
                              Patient.phone.ilike(like) |
                              (Patient.cpf == digits if digits else Patient.name.ilike(like)))
        return render_template("patients.html",
                               patients=db.scalars(stmt.limit(200)).all(), q=q)

    @app.route("/pacientes/novo", methods=["GET", "POST"])
    @login_required("admin", "recepcao", "dentista")
    def patient_new():
        p = Patient()
        if request.method == "POST":
            patient_from_form(p)
            if len(p.name) < 3:
                flash("Informe o nome do paciente.", "erro")
            elif p.cpf and db.scalar(select(Patient).where(Patient.cpf == p.cpf)):
                flash("Já existe paciente com esse CPF.", "erro")
            else:
                db.add(p)
                db.flush()
                audit("criar paciente", "patient", p.id)
                db.commit()
                flash("Paciente cadastrado.", "ok")
                return redirect(url_for("patient_detail", pid=p.id))
        return render_template("patient_form.html", p=p, title="Novo paciente",
                               operators=active_operators())

    @app.route("/pacientes/<int:pid>")
    @login_required()
    def patient_detail(pid):
        # Cadastro/orçamentos/consultas. O prontuário (anamnese e
        # evoluções) fica em rota própria, só dentista/admin (LGPD).
        p = db.get(Patient, pid) or abort(404)
        audit("visualizar paciente", "patient", p.id)
        db.commit()
        return render_template(
            "patient_detail.html", p=p,
            appointments=sorted(p.appointments, key=lambda a: a.starts_at,
                                reverse=True)[:10],
            budgets=sorted(p.budgets, key=lambda b: b.created_at, reverse=True),
            payments=sorted(p.payments, key=lambda x: x.paid_at, reverse=True))

    @app.route("/pacientes/<int:pid>/prontuario")
    @login_required("admin", "dentista")
    def patient_record(pid):
        p = db.get(Patient, pid) or abort(404)
        audit("visualizar prontuário", "patient", p.id)
        db.commit()
        attachments = db.scalars(select(PatientAttachment).where(
            PatientAttachment.patient_id == p.id,
            PatientAttachment.deleted_at.is_(None)).order_by(
            PatientAttachment.created_at.desc(),
            PatientAttachment.id.desc())).all()
        planned = db.scalar(select(func.count(OdontogramEntry.id)).where(
            OdontogramEntry.patient_id == p.id,
            OdontogramEntry.stage == "planejado",
            OdontogramEntry.voided_at.is_(None))) or 0
        try:
            selected_evolution = int(request.args.get("evolucao", ""))
        except ValueError:
            selected_evolution = None
        return render_template(
            "patient_record.html", p=p,
            evolutions=sorted(p.evolutions, key=lambda e: e.created_at,
                              reverse=True),
            attachments=attachments,
            attachment_categories=ATTACHMENT_CATEGORIES,
            attachment_max_mb=attachment_max_bytes() // (1024 * 1024) or 1,
            odonto_planned=planned,
            pop_runs=db.scalars(select(PopChecklistRun).where(
                PopChecklistRun.patient_id == p.id).order_by(
                PopChecklistRun.id.desc())).all(),
            fdi_teeth=sorted(FDI_ALL),
            selected_evolution=selected_evolution)

    @app.route("/pacientes/<int:pid>/editar", methods=["GET", "POST"])
    @login_required("admin", "recepcao")
    def patient_edit(pid):
        p = db.get(Patient, pid) or abort(404)
        if request.method == "POST":
            patient_from_form(p)
            if len(p.name) < 3:
                flash("Informe o nome do paciente.", "erro")
            else:
                audit("editar paciente", "patient", p.id)
                db.commit()
                flash("Paciente atualizado.", "ok")
                return redirect(url_for("patient_detail", pid=p.id))
        return render_template("patient_form.html", p=p, title="Editar paciente",
                               operators=active_operators())

    @app.post("/pacientes/<int:pid>/anamnese")
    @login_required("admin", "dentista")
    def patient_anamnesis(pid):
        p = db.get(Patient, pid) or abort(404)
        p.anamnesis = request.form.get("anamnesis", "").strip()
        p.anamnesis_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        audit("atualizar anamnese", "patient", p.id)
        db.commit()
        flash("Anamnese salva.", "ok")
        return redirect(url_for("patient_record", pid=p.id))

    @app.post("/pacientes/<int:pid>/evolucao")
    @login_required("admin", "dentista")
    def evolution_new(pid):
        p = db.get(Patient, pid) or abort(404)
        notes = request.form.get("notes", "").strip()
        procedure = request.form.get("procedure", "").strip()
        if not notes and not procedure:
            flash("Descreva o procedimento ou a evolução.", "erro")
        else:
            ev = Evolution(patient_id=p.id, dentist_id=g.user.id,
                           tooth=request.form.get("tooth", "").strip(),
                           procedure=procedure, notes=notes)
            db.add(ev)
            db.flush()
            audit("criar evolução", "evolution", ev.id)
            db.commit()
            flash("Evolução registrada.", "ok")
        return redirect(url_for("patient_record", pid=p.id))

    # ---------------- Bloco 5: odontograma e anexos ----------------
    # Decisão restritiva (documentada no README): odontograma e anexos
    # são dado clínico — só dentista/admin, nem leitura para
    # recepção/financeiro (403), igual ao prontuário.
    CLINICAL_ROLES = ("admin", "dentista")

    def attachment_max_bytes():
        override = app.config.get("ATTACHMENT_MAX_BYTES")
        if override:
            return int(override)
        try:
            mb = max(1, min(200, int(
                app.config.get("ATTACHMENT_MAX_MB") or 20)))
        except (TypeError, ValueError):
            mb = 20
        return mb * 1024 * 1024

    def attachments_dir():
        path = app.config.get("ATTACHMENTS_DIR") or "dados/anexos"
        os.makedirs(path, exist_ok=True)
        return path

    def attachment_path(stored_name):
        """Caminho seguro dentro de ATTACHMENTS_DIR (sem traversal)."""
        base = os.path.realpath(attachments_dir())
        path = os.path.realpath(os.path.join(
            base, os.path.basename(stored_name or "")))
        if not path.startswith(base + os.sep):
            abort(404)
        return path

    def odonto_view(entries, dentition):
        """Linhas de dentes prontas para o desenho SVG do template."""
        state = odontogram_state(entries)
        rows = []
        for row in ODONTO_ROWS[dentition]:
            cells = []
            for tooth in row:
                ts = state.get(tooth, {"faces": {}, "whole": None,
                                       "last": None, "planned": []})
                layout = tooth_face_layout(tooth)
                polygons = {}
                for position, face in layout.items():
                    entry = ts["faces"].get(face)
                    polygons[position] = {
                        "face": face,
                        "color": (TOOTH_CONDITIONS[entry.condition][1]
                                  if entry else "#ffffff"),
                        "condition": entry.condition if entry else "",
                    }
                whole = ts["whole"]
                cells.append({
                    "tooth": tooth, "polygons": polygons,
                    "whole_label": (whole.condition_label
                                    if whole and ts["last"] is whole
                                    and whole.condition != "higido"
                                    else ""),
                    "cross": bool(whole and ts["last"] is whole
                                  and whole.condition in
                                  ("ausente", "extracao_indicada")),
                    "planned": bool(ts["planned"]),
                    "planned_label": "; ".join(
                        f"{e.procedure or e.condition_label}"
                        for e in ts["planned"]),
                })
            rows.append(cells)
        return rows, state

    @app.route("/pacientes/<int:pid>/odontograma")
    @login_required(*CLINICAL_ROLES)
    def odontogram(pid):
        p = db.get(Patient, pid) or abort(404)
        dentition = request.args.get("denticao", "permanente")
        if dentition not in ODONTO_ROWS:
            dentition = "permanente"
        entries = db.scalars(select(OdontogramEntry).where(
            OdontogramEntry.patient_id == p.id).order_by(
            OdontogramEntry.created_at.desc(),
            OdontogramEntry.id.desc())).all()
        rows, _state = odonto_view(entries, dentition)
        tooth_filter = request.args.get("dente", "")
        history = [e for e in entries
                   if not tooth_filter or e.tooth == tooth_filter]
        audit("visualizar odontograma", "patient", p.id,
              details=f"dentição {dentition}")
        db.commit()
        return render_template(
            "odontograma.html", p=p, dentition=dentition, rows=rows,
            history=history, tooth_filter=tooth_filter,
            conditions=TOOTH_CONDITIONS, faces=TOOTH_FACES,
            stages=ODONTO_STAGES,
            teeth=(FDI_PERMANENT if dentition == "permanente"
                   else FDI_DECIDUOUS),
            budgets=sorted(p.budgets, key=lambda b: b.created_at,
                           reverse=True),
            printed_at=datetime.now(LOCAL_TZ))

    @app.post("/pacientes/<int:pid>/odontograma")
    @login_required(*CLINICAL_ROLES)
    def odontogram_new(pid):
        p = db.get(Patient, pid) or abort(404)
        tooth = request.form.get("tooth", "").strip()
        condition = request.form.get("condition", "")
        stage = request.form.get("stage", "atual")
        faces = [f for f in request.form.getlist("faces")
                 if f in TOOTH_FACES]
        procedure = request.form.get("procedure", "").strip()
        dentition = ("decidua" if tooth in FDI_DECIDUOUS
                     else "permanente")
        error = ""
        if tooth not in FDI_ALL:
            error = "Dente inválido (use a notação FDI, ex.: 36 ou 75)."
        elif condition not in TOOTH_CONDITIONS:
            error = "Condição inválida."
        elif stage not in ODONTO_STAGES:
            error = "Etapa inválida."
        elif stage in ("planejado", "executado") and not procedure:
            error = ("Informe o procedimento para lançamento "
                     "planejado/executado.")
        budget = None
        raw_budget = request.form.get("budget_id", "")
        if raw_budget and not error:
            try:
                budget = db.get(Budget, int(raw_budget))
            except ValueError:
                budget = None
            if not budget or budget.patient_id != p.id:
                error = "Orçamento não pertence a este paciente."
                budget = None
        if error:
            flash(error, "erro")
            return redirect(url_for("odontogram", pid=p.id,
                                    denticao=dentition))
        entry = OdontogramEntry(
            patient_id=p.id, tooth=tooth,
            faces=",".join(sorted(set(faces))), condition=condition,
            stage=stage, procedure=procedure,
            budget_id=budget.id if budget else None,
            notes=request.form.get("notes", "").strip(),
            created_by=g.user.id)
        db.add(entry)
        db.flush()
        audit("registrar odontograma", "odontogram_entry", entry.id,
              details=(f"paciente {p.id} dente {tooth} "
                       f"faces {entry.faces or 'inteiro'} "
                       f"{condition} ({stage})"
                       + (f" procedimento: {procedure}" if procedure
                          else "")
                       + (f" orçamento #{budget.id}" if budget else "")))
        db.commit()
        flash(f"Dente {tooth} registrado: {entry.condition_label} "
              f"({entry.stage_label.lower()}).", "ok")
        return redirect(url_for("odontogram", pid=p.id,
                                denticao=dentition, dente=tooth))

    @app.post("/pacientes/<int:pid>/odontograma/<int:eid>/anular")
    @login_required(*CLINICAL_ROLES)
    def odontogram_void(pid, eid):
        p = db.get(Patient, pid) or abort(404)
        entry = db.get(OdontogramEntry, eid)
        if not entry or entry.patient_id != p.id:
            abort(404)
        if entry.voided_at:
            flash("Este lançamento já estava anulado.", "erro")
        else:
            entry.voided_at = _now()
            entry.voided_by = g.user.id
            entry.void_reason = request.form.get(
                "reason", "").strip()[:255]
            audit("anular odontograma", "odontogram_entry", entry.id,
                  details=(f"paciente {p.id} dente {entry.tooth} "
                           f"{entry.condition} ({entry.stage}); "
                           f"motivo: {entry.void_reason or '-'}"))
            db.commit()
            flash("Lançamento anulado (o histórico foi mantido).", "ok")
        dentition = ("decidua" if entry.tooth in FDI_DECIDUOUS
                     else "permanente")
        return redirect(url_for("odontogram", pid=p.id,
                                denticao=dentition, dente=entry.tooth))

    @app.post("/pacientes/<int:pid>/anexos")
    @login_required(*CLINICAL_ROLES)
    def attachment_new(pid):
        p = db.get(Patient, pid) or abort(404)
        upload = request.files.get("arquivo")
        category = request.form.get("category", "outro")
        tooth = request.form.get("tooth", "").strip()
        evolution = None
        raw_evolution = request.form.get("evolution_id", "")
        if raw_evolution:
            try:
                evolution = db.get(Evolution, int(raw_evolution))
            except ValueError:
                evolution = None
            if not evolution or evolution.patient_id != p.id:
                flash("Evolução não pertence a este paciente.", "erro")
                return redirect(url_for("patient_record", pid=p.id)
                                + "#anexos")
        if category not in ATTACHMENT_CATEGORIES:
            category = "outro"
        if tooth and tooth not in FDI_ALL:
            flash("Dente inválido (use a notação FDI, ex.: 36 ou 75).",
                  "erro")
            return redirect(url_for("patient_record", pid=p.id) + "#anexos")
        if not upload or not upload.filename:
            flash("Selecione um arquivo para anexar.", "erro")
            return redirect(url_for("patient_record", pid=p.id) + "#anexos")
        max_bytes = attachment_max_bytes()
        data = upload.read(max_bytes + 1)
        if len(data) > max_bytes:
            flash(f"Arquivo maior que o limite de "
                  f"{max_bytes // (1024 * 1024) or 1} MB "
                  "(ATTACHMENT_MAX_MB).", "erro")
            return redirect(url_for("patient_record", pid=p.id) + "#anexos")
        detected = detect_attachment_type(upload.filename, data)
        if not detected:
            flash("Tipo de arquivo não aceito. Envie JPG, PNG, WebP, "
                  "PDF ou DICOM (.dcm) — o conteúdo precisa bater com "
                  "a extensão.", "erro")
            return redirect(url_for("patient_record", pid=p.id) + "#anexos")
        ext, content_type = detected
        stored_name = secrets.token_hex(16) + ext
        path = os.path.join(attachments_dir(), stored_name)
        thumb_name = ""
        try:
            with open(path, "wb") as fh:
                fh.write(data)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            # Miniatura só se o Pillow já estiver instalado (não é
            # dependência do projeto); sem ele a lista usa o original
            # reduzido por CSS.
            if content_type.startswith("image/"):
                try:
                    from PIL import Image
                    thumb_name = "thumb_" + stored_name.rsplit(
                        ".", 1)[0] + ".jpg"
                    with Image.open(io.BytesIO(data)) as img:
                        img.thumbnail((320, 320))
                        img.convert("RGB").save(
                            os.path.join(attachments_dir(), thumb_name),
                            "JPEG", quality=80)
                except Exception:
                    thumb_name = ""
            attachment = PatientAttachment(
                patient_id=p.id,
                evolution_id=evolution.id if evolution else None,
                tooth=tooth, category=category,
                description=request.form.get(
                    "description", "").strip()[:255],
                original_name=os.path.basename(upload.filename)[:255],
                stored_name=stored_name, thumb_name=thumb_name,
                content_type=content_type, size_bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                uploaded_by=g.user.id)
            db.add(attachment)
            db.flush()
            audit("anexar arquivo", "patient_attachment", attachment.id,
                  details=(f"paciente {p.id} {category} "
                           f"{attachment.original_name} "
                           f"{len(data)} bytes "
                           f"sha256:{attachment.sha256[:12]}"))
            db.commit()
        except Exception:
            db.rollback()
            for leftover in (path, os.path.join(
                    attachments_dir(), thumb_name) if thumb_name else ""):
                if leftover and os.path.exists(leftover):
                    os.remove(leftover)
            raise
        flash("Anexo salvo no prontuário.", "ok")
        return redirect(url_for("patient_record", pid=p.id) + "#anexos")

    @app.get("/pacientes/<int:pid>/anexos/<int:aid>/arquivo")
    @login_required(*CLINICAL_ROLES)
    def attachment_file(pid, aid):
        attachment = db.get(PatientAttachment, aid)
        if (not attachment or attachment.patient_id != pid
                or attachment.deleted_at):
            abort(404)
        thumb = request.args.get("thumb") == "1" and attachment.is_image
        if thumb and attachment.thumb_name:
            path = attachment_path(attachment.thumb_name)
            mimetype, download_name = "image/jpeg", "miniatura.jpg"
        else:
            path = attachment_path(attachment.stored_name)
            mimetype = attachment.content_type
            download_name = attachment.original_name or "anexo"
        if not os.path.isfile(path):
            abort(404)
        # Miniatura da listagem não gera auditoria própria (a abertura
        # do prontuário já é auditada); visualização/download do
        # arquivo, sim. DICOM sempre baixa (o navegador não exibe).
        download = (request.args.get("download") == "1"
                    or attachment.content_type == "application/dicom")
        if not thumb:
            audit("baixar anexo" if download else "visualizar anexo",
                  "patient_attachment", attachment.id,
                  details=f"paciente {pid} {attachment.original_name}")
            db.commit()
        response = send_file(
            path, mimetype=mimetype,
            as_attachment=download and not thumb,
            download_name=download_name)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/pacientes/<int:pid>/anexos/<int:aid>/excluir")
    @login_required(*CLINICAL_ROLES)
    def attachment_delete(pid, aid):
        attachment = db.get(PatientAttachment, aid)
        if not attachment or attachment.patient_id != pid:
            abort(404)
        if attachment.deleted_at:
            flash("Este anexo já estava excluído.", "erro")
        else:
            attachment.deleted_at = _now()
            attachment.deleted_by = g.user.id
            attachment.delete_reason = request.form.get(
                "reason", "").strip()[:255]
            audit("excluir anexo", "patient_attachment", attachment.id,
                  details=(f"paciente {pid} {attachment.original_name} "
                           f"sha256:{attachment.sha256[:12]}; motivo: "
                           f"{attachment.delete_reason or '-'}"))
            db.commit()
            flash("Anexo excluído da lista (exclusão lógica, "
                  "auditada).", "ok")
        return redirect(url_for("patient_record", pid=pid) + "#anexos")

    # ---------------- agenda ----------------
    @app.route("/agenda")
    @login_required()
    def agenda():
        day_s = request.args.get("dia", "")
        try:
            day = date.fromisoformat(day_s) if day_s else date.today()
        except ValueError:
            day = date.today()
        start = datetime.combine(day, datetime.min.time())
        appts = db.scalars(select(Appointment).where(
            Appointment.starts_at >= start,
            Appointment.starts_at < start + timedelta(days=1)).order_by(
            Appointment.starts_at)).all()
        dentists = db.scalars(select(User).where(
            User.active, User.role.in_(["dentista", "admin"])).order_by(
            User.name)).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        return render_template("agenda.html", day=day, appts=appts,
                               operators=active_operators(),
                               dentists=dentists, patients=patients_all,
                               statuses=APPT_STATUS,
                               prev_day=day - timedelta(days=1),
                               next_day=day + timedelta(days=1))

    @app.post("/agenda/novo")
    @login_required("admin", "recepcao", "dentista")
    def appointment_new():
        try:
            starts = datetime.fromisoformat(request.form["starts_at"])
            duration = max(5, min(480, int(request.form.get("duration_min", 30))))
            patient_id = int(request.form["patient_id"])
            dentist_id = int(request.form["dentist_id"])
        except (KeyError, ValueError):
            flash("Dados do agendamento inválidos.", "erro")
            return redirect(url_for("agenda"))
        if not db.get(Patient, patient_id) or not db.get(User, dentist_id):
            flash("Paciente ou dentista não encontrado.", "erro")
            return redirect(url_for("agenda"))
        ends = starts + timedelta(minutes=duration)
        conflict = None
        for a in db.scalars(select(Appointment).where(
                Appointment.dentist_id == dentist_id,
                Appointment.status.notin_(["cancelado", "faltou"]),
                Appointment.starts_at < ends,
                Appointment.starts_at >= starts - timedelta(hours=8))):
            if a.ends_at > starts:
                conflict = a
                break
        if conflict and request.form.get("force") != "1":
            flash(f"Conflito: {conflict.patient.name} já está agendado com "
                  f"esse dentista às {conflict.starts_at:%H:%M}. "
                  "Marque 'encaixe' para forçar.", "erro")
            return redirect(url_for("agenda", dia=starts.date().isoformat()))
        operator_id = None
        raw_op = request.form.get("insurer_operator_id", "")
        if raw_op:
            try:
                op = db.get(InsuranceOperator, int(raw_op))
                operator_id = op.id if op else None
            except ValueError:
                operator_id = None
        if operator_id is None:
            patient = db.get(Patient, patient_id)
            operator_id = patient.insurer_operator_id if patient else None
        appt = Appointment(patient_id=patient_id, dentist_id=dentist_id,
                           starts_at=starts, duration_min=duration,
                           insurer_operator_id=operator_id,
                           procedure=request.form.get("procedure", "").strip(),
                           notes=request.form.get("notes", "").strip())
        db.add(appt)
        db.flush()
        crm_mark_appointment(patient_id, appt)
        audit("criar agendamento", "appointment", appt.id)
        db.commit()
        flash("Agendamento criado.", "ok")
        return redirect(url_for("agenda", dia=starts.date().isoformat()))

    @app.post("/agenda/<int:aid>/status")
    @login_required("admin", "recepcao", "dentista")
    def appointment_status(aid):
        a = db.get(Appointment, aid) or abort(404)
        status = request.form.get("status", "")
        if status in APPT_STATUS:
            was = a.status
            a.status = status
            audit(f"agendamento {status}", "appointment", a.id)
            offers = []
            if status == "cancelado" and was != "cancelado":
                # Horário abriu: oferece encaixe a quem espera.
                offers = crm_on_cancellation(a, user_id=g.user.id)
            db.commit()
            flash("Status atualizado."
                  + (f" Encaixe oferecido a {len(offers)} paciente(s) "
                     "da lista de espera (ver CRM → Lista de espera)."
                     if offers else ""), "ok")
        return redirect(local_path(request.form.get("back")) or url_for(
            "agenda", dia=a.starts_at.date().isoformat()))

    # ---------------- orçamentos ----------------
    @app.route("/orcamentos")
    @login_required("admin", "recepcao", "dentista", "financeiro")
    def budgets():
        items = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        dentists = db.scalars(select(User).where(
            User.active, User.role.in_(["dentista", "admin"])).order_by(
            User.name)).all()
        return render_template("budgets.html", budgets=items,
                               operators=active_operators(),
                               patients=patients_all, statuses=BUDGET_STATUS,
                               dentists=dentists, origins=CRM_ORIGINS,
                               origin_labels=CRM_ORIGIN_LABELS,
                               stage_labels=CRM_STAGE_LABELS)

    @app.post("/orcamentos/novo")
    @login_required("admin", "recepcao", "dentista")
    def budget_new():
        try:
            patient_id = int(request.form["patient_id"])
            descs = request.form.getlist("description")
            teeth = request.form.getlist("tooth")
            qtys = request.form.getlist("qty")
            values = request.form.getlist("unit_value")
            tuss_codes = request.form.getlist("tuss_code")
            items = []
            for i, desc in enumerate(descs):
                if not desc.strip():
                    continue
                items.append(BudgetItem(
                    description=desc.strip(),
                    tuss_code=(tuss_codes[i].strip()
                               if i < len(tuss_codes) else ""),
                    tooth=teeth[i].strip() if i < len(teeth) else "",
                    qty=max(1, int(qtys[i] or 1)),
                    unit_cents=parse_money(values[i])))
        except (KeyError, ValueError, IndexError):
            flash("Dados do orçamento inválidos.", "erro")
            return redirect(url_for("budgets"))
        if not db.get(Patient, patient_id) or not items:
            flash("Selecione o paciente e ao menos um item.", "erro")
            return redirect(url_for("budgets"))
        operator_id = None
        raw_op = request.form.get("insurer_operator_id", "")
        if raw_op:
            try:
                op = db.get(InsuranceOperator, int(raw_op))
                operator_id = op.id if op else None
            except ValueError:
                operator_id = None
        if operator_id is None:
            patient = db.get(Patient, patient_id)
            operator_id = patient.insurer_operator_id if patient else None
        raw_dentist = request.form.get("dentist_id", "")
        dentist = db.get(User, int(raw_dentist)) \
            if raw_dentist.isdigit() else None
        origin = request.form.get("origin", "balcao")
        b = Budget(patient_id=patient_id, items=items,
                   insurer_operator_id=operator_id,
                   dentist_id=dentist.id if dentist else None,
                   origin=origin if origin in CRM_ORIGINS else "balcao",
                   funnel_stage="novo", stage_changed_at=_now(),
                   notes=request.form.get("notes", "").strip())
        db.add(b)
        db.flush()
        db.add(BudgetStageEvent(budget_id=b.id, from_stage="",
                                to_stage="novo", user_id=g.user.id))
        audit("criar orçamento", "budget", b.id)
        db.commit()
        flash(f"Orçamento criado: {fmt_money(b.total_cents)}.", "ok")
        return redirect(url_for("budget_detail", bid=b.id))

    @app.route("/orcamentos/<int:bid>")
    @login_required("admin", "recepcao", "dentista", "financeiro")
    def budget_detail(bid):
        b = db.get(Budget, bid) or abort(404)
        paid = db.scalar(select(func.coalesce(func.sum(
            Payment.amount_cents), 0)).where(Payment.budget_id == b.id)) or 0
        dentists = db.scalars(select(User).where(
            User.active, User.role.in_(["dentista", "admin"])).order_by(
            User.name)).all()
        tasks = db.scalars(select(CrmTask).where(
            CrmTask.budget_id == b.id).order_by(
            CrmTask.status, CrmTask.due_date.is_(None),
            CrmTask.due_date)).all()
        history = db.scalars(select(BudgetStageEvent).where(
            BudgetStageEvent.budget_id == b.id).order_by(
            BudgetStageEvent.id)).all()
        staff = db.scalars(select(User).where(User.active).order_by(
            User.name)).all()
        return render_template(
            "budget_detail.html", b=b, paid=paid, statuses=BUDGET_STATUS,
            stage=crm_stage_of(b), stages=CRM_STAGES,
            stage_labels=CRM_STAGE_LABELS, days_in_stage=crm_days_in_stage(b),
            is_stale=crm_is_stale(b), lost_reasons=CRM_LOST_REASONS,
            lost_reason_labels=CRM_LOST_REASON_LABELS,
            origins=CRM_ORIGINS, origin_labels=CRM_ORIGIN_LABELS,
            dentists=dentists, tasks=tasks, history=history, staff=staff,
            can_operate_crm=g.user.role in ("admin", "recepcao"))

    @app.post("/orcamentos/<int:bid>/status")
    @login_required("admin", "recepcao", "dentista")
    def budget_status(bid):
        b = db.get(Budget, bid) or abort(404)
        if request.form.get("status") in BUDGET_STATUS:
            b.status = request.form["status"]
            # Status legado e etapa do funil andam juntos.
            crm_set_stage(b, CRM_STAGE_FROM_STATUS[b.status],
                          user_id=g.user.id)
            b.status = request.form["status"]  # preserva expirado etc.
            audit(f"orçamento {b.status}", "budget", b.id)
            db.commit()
        return redirect(url_for("budget_detail", bid=b.id))

    # ---------------- financeiro ----------------
    @app.route("/financeiro")
    @login_required("admin", "financeiro")
    def finance():
        audit("visualizar financeiro", "financeiro")
        db.commit()
        month = request.args.get("mes", date.today().strftime("%Y-%m"))
        try:
            first = date.fromisoformat(month + "-01")
        except ValueError:
            first = date.today().replace(day=1)
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        payments = db.scalars(select(Payment).where(
            Payment.paid_at >= first, Payment.paid_at < nxt).order_by(
            Payment.paid_at.desc(), Payment.id.desc())).all()
        total = sum(p.amount_cents for p in payments)
        by_method = {}
        for p in payments:
            by_method[p.method] = by_method.get(p.method, 0) + p.amount_cents
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        budgets_all = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        return render_template("finance.html", payments=payments, total=total,
                               by_method=by_method, month=first.strftime("%Y-%m"),
                               patients=patients_all, budgets=budgets_all,
                               methods=PAY_METHODS)

    @app.post("/financeiro/novo")
    @login_required("admin", "financeiro", "recepcao")
    def payment_new():
        try:
            patient_id = int(request.form["patient_id"])
            amount = parse_money(request.form.get("amount", ""))
            paid_at = date.fromisoformat(request.form.get("paid_at") or
                                         date.today().isoformat())
            budget_id = int(request.form["budget_id"]) if request.form.get(
                "budget_id") else None
        except (KeyError, ValueError):
            flash("Dados do recebimento inválidos.", "erro")
            return redirect(url_for("finance"))
        if amount <= 0 or not db.get(Patient, patient_id):
            flash("Informe paciente e valor maior que zero.", "erro")
            return redirect(url_for("finance"))
        if budget_id:
            b = db.get(Budget, budget_id)
            if not b or b.patient_id != patient_id:
                flash("Orçamento não pertence a esse paciente.", "erro")
                return redirect(url_for("finance"))
        method = request.form.get("method", "Pix")
        pay = Payment(patient_id=patient_id, budget_id=budget_id,
                      amount_cents=amount,
                      method=method if method in PAY_METHODS else "Pix",
                      paid_at=paid_at,
                      notes=request.form.get("notes", "").strip(),
                      created_by=g.user.id)
        db.add(pay)
        db.flush()
        audit("registrar recebimento", "payment", pay.id)
        db.commit()
        flash(f"Recebimento de {fmt_money(amount)} registrado.", "ok")
        return redirect(url_for("finance", mes=paid_at.strftime("%Y-%m")))

    # ---------------- estoque ----------------
    @app.route("/estoque")
    @login_required()
    def stock():
        products = db.scalars(select(Product).where(
            Product.active).order_by(Product.name)).all()
        lots = db.scalars(select(StockLot).where(
            StockLot.qty_balance > 0).order_by(
            StockLot.expiry.is_(None), StockLot.expiry)).all()
        movements = db.scalars(select(StockMovement).order_by(
            StockMovement.id.desc()).limit(30)).all()
        # Bloco 6: melhor preço conhecido (observação fresca) p/
        # acompanhar o alerta de estoque mínimo.
        best_prices = {}
        if g.user.role in ("admin", "financeiro"):
            for product in products:
                best = best_price_observation(product.id)
                if best:
                    best_prices[product.id] = best
        return render_template("stock.html", products=products, lots=lots,
                               movements=movements, reasons=MOV_REASONS,
                               best_prices=best_prices,
                               code=request.args.get("codigo", ""))

    @app.post("/estoque/produto")
    @login_required("admin", "financeiro")
    def product_new():
        name = request.form.get("name", "").strip()
        if len(name) < 2:
            flash("Informe o nome do produto.", "erro")
            return redirect(url_for("stock"))
        try:
            min_stock = max(0, int(request.form.get("min_stock") or 0))
        except ValueError:
            min_stock = 0
        p = Product(name=name,
                    category=request.form.get("category", "").strip(),
                    unit=request.form.get("unit", "unidade").strip() or "unidade",
                    min_stock=min_stock,
                    location=request.form.get("location", "").strip())
        db.add(p)
        db.flush()
        audit("criar produto", "product", p.id)
        db.commit()
        flash("Produto cadastrado.", "ok")
        return redirect(url_for("stock"))

    @app.post("/estoque/entrada")
    @login_required("admin", "financeiro")
    def stock_entry():
        try:
            product_id = int(request.form["product_id"])
            qty = int(request.form["qty"])
            cost = parse_money(request.form.get("unit_cost", ""))
            expiry_s = request.form.get("expiry", "")
            expiry = date.fromisoformat(expiry_s) if expiry_s else None
        except (KeyError, ValueError):
            flash("Dados da entrada inválidos.", "erro")
            return redirect(url_for("stock"))
        product = db.get(Product, product_id)
        if not product or qty <= 0:
            flash("Selecione o produto e quantidade maior que zero.", "erro")
            return redirect(url_for("stock"))
        lot = StockLot(product_id=product_id, code="PENDENTE",
                       batch=request.form.get("batch", "").strip(),
                       expiry=expiry,
                       supplier=request.form.get("supplier", "").strip(),
                       unit_cost_cents=cost, qty_in=qty, qty_balance=qty)
        db.add(lot)
        db.flush()
        lot.code = f"LOTE-{lot.id:06d}-{secrets.token_hex(2).upper()}"
        db.add(StockMovement(lot_id=lot.id, kind="entrada", qty=qty,
                             reason="entrada", user_id=g.user.id))
        audit("entrada estoque", "stock_lot", lot.id)
        db.commit()
        flash(f"Entrada registrada. Etiqueta {lot.code} pronta para imprimir.", "ok")
        return redirect(url_for("stock_label", lot_id=lot.id))

    @app.route("/estoque/etiqueta/<int:lot_id>")
    @login_required()
    def stock_label(lot_id):
        lot = db.get(StockLot, lot_id) or abort(404)
        audit("visualizar etiqueta estoque", "stock_lot", lot.id)
        db.commit()
        base = app.config["PUBLIC_URL"] or request.url_root.rstrip("/")
        qr_content = f"{base}/estoque?codigo={lot.code}"
        qr_svg = segno.make(qr_content, error="m").svg_inline(scale=4)
        return render_template("label.html", lot=lot, qr_svg=qr_svg,
                               qr_content=qr_content)

    @app.post("/estoque/baixa")
    @login_required("admin", "financeiro", "dentista", "recepcao")
    def stock_out():
        code = request.form.get("code", "").strip().upper()
        # Aceita URL completa do QR ou só o código
        m = re.search(r"LOTE-\d{6}-[0-9A-F]{4}", code)
        if m:
            code = m.group(0)
        try:
            qty = int(request.form.get("qty") or 1)
        except ValueError:
            qty = 0
        reason = request.form.get("reason", MOV_REASONS[0])
        lot = db.scalar(select(StockLot).where(StockLot.code == code))
        if not lot:
            flash(f"Código {code or '(vazio)'} não encontrado.", "erro")
        elif qty <= 0:
            flash("Quantidade deve ser maior que zero.", "erro")
        elif qty > lot.qty_balance:
            flash(f"Saldo insuficiente: lote tem {lot.qty_balance} "
                  f"{lot.product.unit}(s).", "erro")
        elif (lot.expiry and lot.expiry < date.today()
              and reason == "uso em procedimento"):
            flash("Lote vencido não pode ser baixado como uso em paciente. "
                  "Use vencimento/descarte.", "erro")
        else:
            lot.qty_balance -= qty
            db.add(StockMovement(lot_id=lot.id, kind="baixa", qty=qty,
                                 reason=reason if reason in MOV_REASONS else "outro",
                                 user_id=g.user.id))
            audit("baixa estoque", "stock_lot", lot.id)
            db.commit()
            flash(f"Baixa de {qty} × {lot.product.name} registrada. "
                  f"Saldo do lote: {lot.qty_balance}.", "ok")
        return redirect(url_for("stock"))

    # ---------------- Bloco 2: Pix / conciliação / NFS-e / assinatura ----
    FIN_ROLES = ("admin", "financeiro")
    PIX_ROLES = ("admin", "financeiro", "recepcao")
    SIGN_ROLES = ("admin", "recepcao", "dentista", "financeiro")

    def _cfg(name):
        return (app.config.get(name) or "").strip() \
            if isinstance(app.config.get(name), str) \
            else app.config.get(name)

    def pix_provider_configured():
        return bool(_cfg("PIX_PROVIDER") and _cfg("PIX_API_URL")
                    and _cfg("PIX_API_TOKEN"))

    def nfse_provider_configured():
        return bool(_cfg("NFSE_PROVIDER") and _cfg("NFSE_API_URL")
                    and _cfg("NFSE_API_TOKEN"))

    def signature_provider_configured():
        return bool(_cfg("SIGNATURE_PROVIDER")
                    and _cfg("SIGNATURE_API_URL")
                    and _cfg("SIGNATURE_API_TOKEN"))

    def _http_timeout():
        try:
            return max(1, int(app.config.get(
                "INTEGRATION_HTTP_TIMEOUT") or 15))
        except (TypeError, ValueError):
            return 15

    def settle_pix_charge(charge, source, user_id=None, paid_date=None,
                          end_to_end_id=""):
        """Baixa a cobrança no financeiro uma única vez (idempotente).

        Retorna True se baixou agora, False se já estava paga.
        Quem chama faz o commit.
        """
        if charge.status == "paga":
            return False
        pay = Payment(
            patient_id=charge.patient_id, budget_id=charge.budget_id,
            amount_cents=charge.amount_cents, method="Pix",
            paid_at=paid_date or datetime.now(LOCAL_TZ).date(),
            notes=f"Pix cobrança #{charge.id} ({source})"[:255],
            created_by=user_id)
        db.add(pay)
        db.flush()
        charge.payment_id = pay.id
        charge.status = "paga"
        charge.paid_at = _now()
        if end_to_end_id:
            charge.end_to_end_id = str(end_to_end_id)[:64]
        charge.provider_error = ""
        audit("baixar cobrança pix", "pix_charge", charge.id,
              details=f"origem={source} pagamento={pay.id} "
                      f"valor={charge.amount_cents}",
              user_id=user_id)
        return True

    def pix_provider_create(charge):
        """Cria a cobrança no provedor; preenche payload/id/status.
        Levanta RuntimeError com mensagem amigável em falha."""
        url = _cfg("PIX_API_URL").rstrip("/") + "/charges"
        payload = {
            "txid": charge.txid, "amount_cents": charge.amount_cents,
            "amount": round(charge.amount_cents / 100, 2),
            "description": charge.description,
            "due_date": charge.due_date.isoformat()
            if charge.due_date else None,
            "patient_name": charge.patient.name if charge.patient else "",
            "budget_id": charge.budget_id,
            "webhook_url": ((_cfg("PUBLIC_URL") or
                             request.url_root.rstrip("/"))
                            + "/webhooks/pix"),
        }
        status, data = provider_http_json(
            "POST", url, _cfg("PIX_API_TOKEN"), payload,
            timeout=_http_timeout())
        if status >= 400:
            raise RuntimeError(
                f"provedor Pix respondeu {status}: "
                f"{_provider_pick(data, 'erro', 'error', 'message')}")
        charge.provider_charge_id = str(_provider_pick(
            data, "id", "charge_id", "provider_charge_id"))[:120]
        charge.payload = str(_provider_pick(
            data, "payload", "copia_e_cola", "qr_code", "brcode"))
        remote = str(_provider_pick(data, "status")).lower()
        if remote in ("paid", "paga", "concluida", "concluída"):
            settle_pix_charge(charge, "provedor", user_id=g.user.id
                              if g.user else None)
        elif not charge.payload:
            raise RuntimeError("provedor Pix não devolveu o "
                               "copia-e-cola (payload) da cobrança")

    # ---- Pix: telas ----
    @app.route("/pix")
    @login_required(*PIX_ROLES)
    def pix_list():
        charges = db.scalars(select(PixCharge).order_by(
            PixCharge.id.desc()).limit(200)).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        budgets_all = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        pre_budget = None
        if request.args.get("orcamento", "").isdigit():
            pre_budget = db.get(Budget, int(request.args["orcamento"]))
        return render_template(
            "pix.html", charges=charges, patients=patients_all,
            budgets=budgets_all, pre_budget=pre_budget,
            manual_ready=bool(_cfg("PIX_KEY")),
            provider_ready=pix_provider_configured(),
            provider_name=_cfg("PIX_PROVIDER"))

    @app.post("/pix/nova")
    @login_required(*PIX_ROLES)
    def pix_new():
        try:
            budget_id = int(request.form["budget_id"]) \
                if request.form.get("budget_id") else None
            budget = db.get(Budget, budget_id) if budget_id else None
            patient_id = int(request.form["patient_id"]) \
                if request.form.get("patient_id") else \
                (budget.patient_id if budget else None)
            amount_raw = request.form.get("amount", "").strip()
            if amount_raw:
                amount = parse_money(amount_raw)
            elif budget:
                paid = db.scalar(select(func.coalesce(func.sum(
                    Payment.amount_cents), 0)).where(
                    Payment.budget_id == budget.id)) or 0
                amount = budget.total_cents - paid
            else:
                amount = 0
            due_raw = request.form.get("due_date", "").strip()
            due_date = date.fromisoformat(due_raw) if due_raw else None
        except (KeyError, ValueError):
            flash("Dados da cobrança inválidos.", "erro")
            return redirect(url_for("pix_list"))
        patient = db.get(Patient, patient_id) if patient_id else None
        if not patient or amount <= 0:
            flash("Informe paciente e valor maior que zero (ou um "
                  "orçamento com saldo).", "erro")
            return redirect(url_for("pix_list"))
        if budget and budget.patient_id != patient.id:
            flash("Orçamento não pertence a esse paciente.", "erro")
            return redirect(url_for("pix_list"))
        if not pix_provider_configured() and not _cfg("PIX_KEY"):
            flash("Pix não configurado: preencha PIX_KEY (modo manual) "
                  "ou PIX_PROVIDER/PIX_API_URL/PIX_API_TOKEN (provedor) "
                  "no .env do servidor.", "erro")
            return redirect(url_for("pix_list"))
        description = request.form.get("description", "").strip() or (
            f"Orçamento #{budget.id} - {app.config['CLINIC_NAME']}"
            if budget else f"Atendimento - {app.config['CLINIC_NAME']}")
        charge = PixCharge(
            patient_id=patient.id, budget_id=budget_id,
            amount_cents=amount, description=description[:255],
            due_date=due_date,
            txid="LODDI" + secrets.token_hex(8).upper(),
            provider=_cfg("PIX_PROVIDER") if pix_provider_configured()
            else "manual",
            created_by=g.user.id)
        db.add(charge)
        db.flush()
        try:
            if pix_provider_configured():
                pix_provider_create(charge)
            else:
                charge.payload = pix_brcode_payload(
                    _cfg("PIX_KEY"),
                    _cfg("PIX_MERCHANT_NAME") or app.config["CLINIC_NAME"],
                    _cfg("PIX_MERCHANT_CITY") or "BRASIL",
                    amount, charge.txid, description)
        except (RuntimeError, ValueError) as exc:
            charge.status = "erro"
            charge.provider_error = str(exc)[:1000]
            audit("criar cobrança pix com erro", "pix_charge", charge.id,
                  details=str(exc)[:300])
            db.commit()
            flash(f"Cobrança #{charge.id} criada, mas falhou: {exc} "
                  "Corrija e use Reenviar na tela da cobrança.", "erro")
            return redirect(url_for("pix_detail", cid=charge.id))
        audit("criar cobrança pix", "pix_charge", charge.id,
              details=f"modo={charge.provider} valor={amount}")
        db.commit()
        flash(f"Cobrança Pix #{charge.id} de {fmt_money(amount)} criada.",
              "ok")
        return redirect(url_for("pix_detail", cid=charge.id))

    @app.route("/pix/<int:cid>")
    @login_required(*PIX_ROLES)
    def pix_detail(cid):
        charge = db.get(PixCharge, cid) or abort(404)
        qr_svg = segno.make(charge.payload, error="m").svg_inline(
            scale=5) if charge.payload else ""
        base = app.config["PUBLIC_URL"] or request.url_root.rstrip("/")
        return render_template(
            "pix_detail.html", c=charge, qr_svg=qr_svg,
            share_url=f"{base}/cobranca/{charge.txid}",
            can_settle=g.user.role in FIN_ROLES)

    @app.post("/pix/<int:cid>/confirmar")
    @login_required(*FIN_ROLES)
    def pix_confirm(cid):
        charge = db.get(PixCharge, cid) or abort(404)
        if charge.status == "cancelada":
            flash("Cobrança cancelada não pode ser baixada.", "erro")
        elif settle_pix_charge(charge, "confirmação manual",
                               user_id=g.user.id):
            db.commit()
            flash("Recebimento Pix baixado no financeiro.", "ok")
        else:
            flash("Cobrança já estava paga (nada duplicado).", "ok")
        return redirect(url_for("pix_detail", cid=cid))

    @app.post("/pix/<int:cid>/cancelar")
    @login_required(*FIN_ROLES)
    def pix_cancel(cid):
        charge = db.get(PixCharge, cid) or abort(404)
        if charge.status == "paga":
            flash("Cobrança já paga não pode ser cancelada.", "erro")
        else:
            charge.status = "cancelada"
            audit("cancelar cobrança pix", "pix_charge", charge.id)
            db.commit()
            flash("Cobrança cancelada.", "ok")
        return redirect(url_for("pix_detail", cid=cid))

    @app.post("/pix/<int:cid>/reenviar")
    @login_required(*FIN_ROLES)
    def pix_retry(cid):
        """Retry: provedor cria de novo; manual regenera o payload."""
        charge = db.get(PixCharge, cid) or abort(404)
        if charge.status in ("paga", "cancelada"):
            flash("Cobrança paga/cancelada não é reenviada.", "erro")
            return redirect(url_for("pix_detail", cid=cid))
        try:
            if pix_provider_configured():
                charge.provider = _cfg("PIX_PROVIDER")
                pix_provider_create(charge)
            elif _cfg("PIX_KEY"):
                charge.provider = "manual"
                charge.payload = pix_brcode_payload(
                    _cfg("PIX_KEY"),
                    _cfg("PIX_MERCHANT_NAME") or app.config["CLINIC_NAME"],
                    _cfg("PIX_MERCHANT_CITY") or "BRASIL",
                    charge.amount_cents, charge.txid, charge.description)
            else:
                raise RuntimeError("Pix não configurado no .env")
        except (RuntimeError, ValueError) as exc:
            charge.status = "erro"
            charge.provider_error = str(exc)[:1000]
            audit("reenviar cobrança pix com erro", "pix_charge",
                  charge.id, details=str(exc)[:300])
            db.commit()
            flash(f"Falhou de novo: {exc}", "erro")
            return redirect(url_for("pix_detail", cid=cid))
        if charge.status == "erro":
            charge.status = "pendente"
        charge.provider_error = ""
        audit("reenviar cobrança pix", "pix_charge", charge.id)
        db.commit()
        flash("Cobrança Pix pronta (QR/copia-e-cola atualizado).", "ok")
        return redirect(url_for("pix_detail", cid=cid))

    @app.post("/pix/<int:cid>/consultar")
    @login_required(*FIN_ROLES)
    def pix_query_provider(cid):
        charge = db.get(PixCharge, cid) or abort(404)
        if not pix_provider_configured() or not charge.provider_charge_id:
            flash("Consulta só existe no modo provedor, após a "
                  "cobrança ser criada nele.", "erro")
            return redirect(url_for("pix_detail", cid=cid))
        url = (_cfg("PIX_API_URL").rstrip("/") + "/charges/"
               + quote(charge.provider_charge_id, safe=""))
        try:
            status, data = provider_http_json(
                "GET", url, _cfg("PIX_API_TOKEN"),
                timeout=_http_timeout())
        except RuntimeError as exc:
            flash(str(exc), "erro")
            return redirect(url_for("pix_detail", cid=cid))
        if status >= 400:
            flash(f"Provedor respondeu {status}.", "erro")
            return redirect(url_for("pix_detail", cid=cid))
        remote = str(_provider_pick(data, "status")).lower()
        if remote in ("paid", "paga", "concluida", "concluída",
                      "confirmada"):
            settle_pix_charge(
                charge, "consulta ao provedor", user_id=g.user.id,
                end_to_end_id=_provider_pick(
                    data, "end_to_end_id", "endToEndId"))
            db.commit()
            flash("Provedor confirma o pagamento: baixado no "
                  "financeiro.", "ok")
        else:
            audit("consultar cobrança pix", "pix_charge", charge.id,
                  details=f"status provedor={remote or '?'}")
            db.commit()
            flash(f"Provedor ainda não confirma (status: "
                  f"{remote or 'desconhecido'}).", "ok")
        return redirect(url_for("pix_detail", cid=cid))

    @app.route("/cobranca/<txid>")
    def pix_public(txid):
        """Página compartilhável da cobrança (link com txid aleatório).

        Mostra só clínica, valor, vencimento e QR — sem dados do
        prontuário. Quem tem o link paga; a baixa continua manual/
        webhook/conciliação.
        """
        charge = db.scalar(select(PixCharge).where(
            PixCharge.txid == txid)) or abort(404)
        qr_svg = segno.make(charge.payload, error="m").svg_inline(
            scale=5) if charge.payload and charge.status == "pendente" \
            else ""
        return render_template("pix_public.html", c=charge, qr_svg=qr_svg)

    @app.post("/webhooks/pix")
    def pix_webhook():
        """Confirmação do provedor Pix. Fail-closed: sem
        PIX_WEBHOOK_SECRET o webhook fica desligado (503); segredo
        errado (header X-Webhook-Secret ou assinatura HMAC
        X-Signature: sha256=...) é 403. Baixa idempotente."""
        secret = _cfg("PIX_WEBHOOK_SECRET")
        if not secret:
            abort(503, "Webhook Pix desligado: falta PIX_WEBHOOK_SECRET.")
        raw = request.get_data(cache=True) or b""
        header_secret = request.headers.get("X-Webhook-Secret", "")
        signature = (request.headers.get("X-Signature", "")
                     or request.headers.get("X-Pix-Signature", ""))
        expected_sig = "sha256=" + hmac.new(
            secret.encode(), raw, hashlib.sha256).hexdigest()
        if not (secrets.compare_digest(header_secret, secret)
                or secrets.compare_digest(signature, expected_sig)):
            abort(403)
        data = request.get_json(silent=True) or {}
        if isinstance(data.get("charge"), dict):
            data = {**data, **data["charge"]}
        txid = str(_provider_pick(data, "txid", "tx_id") or "")
        provider_id = str(_provider_pick(
            data, "provider_charge_id", "charge_id", "id") or "")
        charge = None
        if txid:
            charge = db.scalar(select(PixCharge).where(
                PixCharge.txid == txid))
        if not charge and provider_id:
            charge = db.scalar(select(PixCharge).where(
                PixCharge.provider_charge_id == provider_id))
        if not charge:
            return {"status": "ignorada", "motivo": "cobrança não "
                    "encontrada"}, 404
        remote = str(_provider_pick(data, "status", "evento",
                                    "event")).lower()
        if remote and remote not in (
                "paid", "paga", "pago", "concluida", "concluída",
                "confirmada", "confirmado", "pix.recebido",
                "charge.paid", "payment.confirmed"):
            audit("webhook pix sem baixa", "pix_charge", charge.id,
                  details=f"status={remote}", user_id=None)
            db.commit()
            return {"status": "ok", "baixada": False}
        amount = data.get("amount_cents")
        if amount is None and data.get("amount") is not None:
            try:
                amount = round(float(data["amount"]) * 100)
            except (TypeError, ValueError):
                amount = None
        if amount is not None and int(amount) != charge.amount_cents:
            charge.provider_error = (
                f"webhook com valor divergente: {amount} centavos "
                f"(cobrança: {charge.amount_cents})")
            audit("webhook pix valor divergente", "pix_charge",
                  charge.id, details=charge.provider_error, user_id=None)
            db.commit()
            return {"status": "erro", "motivo": "valor divergente"}, 409
        if charge.status == "cancelada":
            return {"status": "erro", "motivo": "cobrança cancelada"}, 409
        settled = settle_pix_charge(
            charge, "webhook do provedor", user_id=None,
            end_to_end_id=_provider_pick(data, "end_to_end_id",
                                         "endToEndId", "e2e_id"))
        db.commit()
        return {"status": "ok", "baixada": settled,
                "ja_estava_paga": not settled}

    # ---- conciliação de recebimentos (OFX/CSV) ----
    def statement_candidates():
        """Alvos de casamento, montados uma vez por tela (sem N+1)."""
        charges = [{
            "id": ch.id, "amount": ch.amount_cents,
            "when": ch.due_date or ch.created_at.date(),
            "name": ch.patient.name if ch.patient else "",
            "extra": ch.txid,
            "label": f"Cobrança Pix #{ch.id} — {ch.patient.name} — "
                     f"{fmt_money(ch.amount_cents)}",
        } for ch in db.scalars(select(PixCharge).where(
            PixCharge.status == "pendente"))]
        matched_ids = {e.matched_payment_id for e in db.scalars(
            select(BankStatementEntry).where(
                BankStatementEntry.matched_payment_id.isnot(None)))}
        payments = [{
            "id": pay.id, "amount": pay.amount_cents, "when": pay.paid_at,
            "name": pay.patient.name if pay.patient else "", "extra": "",
            "label": f"Recebimento #{pay.id} já registrado — "
                     f"{pay.patient.name} — {pay.method} em "
                     f"{pay.paid_at.strftime('%d/%m/%Y')}",
        } for pay in db.scalars(select(Payment).order_by(
            Payment.id.desc()).limit(500)) if pay.id not in matched_ids]
        paid_by_budget = dict(db.execute(
            select(Payment.budget_id, func.sum(Payment.amount_cents))
            .where(Payment.budget_id.isnot(None))
            .group_by(Payment.budget_id)).all())
        budgets = []
        for budget in db.scalars(select(Budget).order_by(
                Budget.id.desc()).limit(500)):
            balance = budget.total_cents - (
                paid_by_budget.get(budget.id) or 0)
            if balance <= 0:
                continue
            budgets.append({
                "id": budget.id, "amount": balance,
                "when": budget.created_at.date(),
                "name": budget.patient.name if budget.patient else "",
                "extra": f"#{budget.id}",
                "label": f"Orçamento #{budget.id} — "
                         f"{budget.patient.name} — saldo "
                         f"{fmt_money(balance)}"})
        return {"charge": charges, "payment": payments,
                "budget": budgets}

    def statement_suggestions(entry, candidates):
        """Casamentos sugeridos por valor/data/descrição.

        Alvos: cobrança Pix pendente (baixa cria o pagamento),
        orçamento com saldo (baixa parcial/total cria pagamento) e
        recebimento já registrado ainda não conciliado (só vincula,
        sem duplicar). Só créditos têm sugestão de recebimento.
        """
        if entry.amount_cents <= 0:
            return []
        desc = _strip_accents(entry.description).upper()
        suggestions = []
        for kind, targets in candidates.items():
            for target in targets:
                if kind == "budget":
                    if target["amount"] < entry.amount_cents:
                        continue
                elif target["amount"] != entry.amount_cents:
                    continue
                points, reasons = 0, []
                if target["amount"] == entry.amount_cents:
                    points += 50
                    reasons.append("valor igual")
                else:
                    reasons.append(
                        f"parcial do saldo {fmt_money(target['amount'])}")
                if target["when"]:
                    days = abs((entry.posted_at - target["when"]).days)
                    if days <= 3:
                        points += 20 - days * 3
                        reasons.append(f"data a {days} dia(s)")
                    elif days <= 10:
                        points += 5
                        reasons.append(f"data a {days} dia(s)")
                name = _strip_accents(target["name"]).upper()
                if name and len(name) >= 5 and name in desc:
                    points += 25
                    reasons.append("nome do paciente no extrato")
                if target["extra"] and target["extra"].upper() in desc:
                    points += 25
                    reasons.append("referência no extrato")
                suggestions.append({
                    "target": f"{kind}:{target['id']}", "score": points,
                    "label": target["label"],
                    "reasons": ", ".join(reasons)})
        suggestions.sort(key=lambda s: -s["score"])
        return suggestions[:5]

    @app.route("/conciliacao")
    @login_required(*FIN_ROLES)
    def reconciliation():
        status_filter = request.args.get("status", "pendente")
        stmt = select(BankStatementEntry).order_by(
            BankStatementEntry.posted_at.desc(),
            BankStatementEntry.id.desc()).limit(300)
        if status_filter in STATEMENT_STATUS:
            stmt = stmt.where(BankStatementEntry.status == status_filter)
        entries = db.scalars(stmt).all()
        report = {}
        for st in STATEMENT_STATUS:
            rows = db.scalars(select(BankStatementEntry).where(
                BankStatementEntry.status == st)).all()
            report[st] = {
                "count": len(rows),
                "credits": sum(r.amount_cents for r in rows
                               if r.amount_cents > 0),
                "debits": sum(r.amount_cents for r in rows
                              if r.amount_cents < 0)}
        candidates = statement_candidates()
        suggestions = {e.id: statement_suggestions(e, candidates)
                       for e in entries if e.status == "pendente"}
        return render_template(
            "conciliacao.html", entries=entries, report=report,
            status_filter=status_filter, suggestions=suggestions)

    @app.post("/conciliacao/importar")
    @login_required(*FIN_ROLES)
    def reconciliation_import():
        upload = request.files.get("arquivo")
        if not upload or not upload.filename:
            flash("Selecione o arquivo OFX ou CSV do extrato.", "erro")
            return redirect(url_for("reconciliation"))
        raw = upload.read()
        if len(raw) > 5 * 1024 * 1024:
            flash("Arquivo maior que 5 MB.", "erro")
            return redirect(url_for("reconciliation"))
        text_value = raw.decode("utf-8-sig", "replace")
        if "<OFX" in text_value.upper() or \
                "<STMTTRN>" in text_value.upper() or \
                upload.filename.lower().endswith(".ofx"):
            source, parsed = "OFX", parse_ofx(text_value)
            if not parsed:  # alguns bancos exportam OFX em latin-1
                parsed = parse_ofx(raw.decode("latin-1", "replace"))
        else:
            source, parsed = "CSV", parse_csv_statement(text_value)
        if not parsed:
            flash("Nenhum lançamento reconhecido. Confira o formato "
                  "(OFX ou CSV com cabeçalho data;descricao;valor).",
                  "erro")
            return redirect(url_for("reconciliation"))
        seen, imported, skipped = {}, 0, 0
        for entry in parsed:
            key = (entry["posted_at"], entry["amount_cents"],
                   entry["description"], entry["external_id"])
            occurrence = seen.get(key, 0)
            seen[key] = occurrence + 1
            fingerprint = statement_fingerprint(source, entry, occurrence)
            exists = db.scalar(select(BankStatementEntry).where(
                BankStatementEntry.fingerprint == fingerprint))
            if exists:
                skipped += 1
                continue
            db.add(BankStatementEntry(
                fingerprint=fingerprint, source_format=source,
                external_id=entry["external_id"],
                posted_at=entry["posted_at"],
                amount_cents=entry["amount_cents"],
                description=entry["description"],
                imported_by=g.user.id))
            imported += 1
        audit("importar extrato", "bank_statement",
              details=f"{source}: {imported} novo(s), "
                      f"{skipped} já existia(m)")
        db.commit()
        flash(f"Extrato {source} importado: {imported} lançamento(s) "
              f"novo(s), {skipped} já existia(m) (sem duplicar).", "ok")
        return redirect(url_for("reconciliation"))

    @app.post("/conciliacao/<int:eid>/confirmar")
    @login_required(*FIN_ROLES)
    def reconciliation_confirm(eid):
        entry = db.get(BankStatementEntry, eid) or abort(404)
        if entry.status == "conciliado":
            flash("Lançamento já conciliado (nada duplicado).", "ok")
            return redirect(url_for("reconciliation"))
        if entry.amount_cents <= 0:
            flash("Só créditos são casados com recebimentos; "
                  "débitos podem ser ignorados.", "erro")
            return redirect(url_for("reconciliation"))
        target = request.form.get("target", "")
        kind, _, raw_id = target.partition(":")
        if not raw_id.isdigit():
            flash("Selecione um casamento sugerido.", "erro")
            return redirect(url_for("reconciliation"))
        target_id = int(raw_id)
        if kind == "charge":
            charge = db.get(PixCharge, target_id)
            if not charge or charge.status != "pendente" or \
                    charge.amount_cents != entry.amount_cents:
                flash("Cobrança inválida ou valor diferente do "
                      "lançamento.", "erro")
                return redirect(url_for("reconciliation"))
            settle_pix_charge(charge, "conciliação de extrato",
                              user_id=g.user.id,
                              paid_date=entry.posted_at)
            entry.matched_charge_id = charge.id
            entry.matched_payment_id = charge.payment_id
        elif kind == "payment":
            pay = db.get(Payment, target_id)
            already = db.scalar(select(BankStatementEntry).where(
                BankStatementEntry.matched_payment_id == target_id,
                BankStatementEntry.id != entry.id))
            if not pay or pay.amount_cents != entry.amount_cents \
                    or already:
                flash("Recebimento inválido, valor diferente ou já "
                      "conciliado com outro lançamento.", "erro")
                return redirect(url_for("reconciliation"))
            entry.matched_payment_id = pay.id
        elif kind == "budget":
            budget = db.get(Budget, target_id)
            paid = db.scalar(select(func.coalesce(func.sum(
                Payment.amount_cents), 0)).where(
                Payment.budget_id == target_id)) or 0 if budget else 0
            if not budget or budget.total_cents - paid < \
                    entry.amount_cents:
                flash("Orçamento inválido ou saldo menor que o "
                      "lançamento.", "erro")
                return redirect(url_for("reconciliation"))
            method = "Pix" if "PIX" in _strip_accents(
                entry.description).upper() else "Transferência"
            pay = Payment(patient_id=budget.patient_id,
                          budget_id=budget.id,
                          amount_cents=entry.amount_cents, method=method,
                          paid_at=entry.posted_at,
                          notes="Conciliação de extrato"[:255],
                          created_by=g.user.id)
            db.add(pay)
            db.flush()
            entry.matched_payment_id = pay.id
        else:
            flash("Casamento inválido.", "erro")
            return redirect(url_for("reconciliation"))
        entry.status = "conciliado"
        audit("conciliar lançamento", "bank_statement_entry", entry.id,
              details=f"alvo={target} pagamento="
                      f"{entry.matched_payment_id}")
        db.commit()
        flash("Lançamento conciliado e recebimento baixado/vinculado.",
              "ok")
        return redirect(url_for("reconciliation"))

    @app.post("/conciliacao/<int:eid>/ignorar")
    @login_required(*FIN_ROLES)
    def reconciliation_ignore(eid):
        entry = db.get(BankStatementEntry, eid) or abort(404)
        if entry.status == "conciliado":
            flash("Lançamento conciliado não pode ser ignorado.", "erro")
        else:
            entry.status = "ignorado"
            audit("ignorar lançamento extrato", "bank_statement_entry",
                  entry.id)
            db.commit()
            flash("Lançamento ignorado.", "ok")
        return redirect(url_for("reconciliation"))

    @app.post("/conciliacao/<int:eid>/reabrir")
    @login_required(*FIN_ROLES)
    def reconciliation_reopen(eid):
        entry = db.get(BankStatementEntry, eid) or abort(404)
        if entry.status == "ignorado":
            entry.status = "pendente"
            audit("reabrir lançamento extrato", "bank_statement_entry",
                  entry.id)
            db.commit()
            flash("Lançamento voltou para pendentes.", "ok")
        return redirect(url_for("reconciliation",
                                status=request.args.get("status",
                                                        "pendente")))

    # ---- NFS-e: fila / provedor / manual ----
    def nfse_apply_provider_data(invoice, data, status_http):
        remote = str(_provider_pick(data, "status")).lower()
        invoice.provider_id = str(_provider_pick(
            data, "id", "invoice_id", "provider_id")
            or invoice.provider_id)[:120]
        invoice.number = str(_provider_pick(
            data, "number", "numero", "nfse_number")
            or invoice.number)[:40]
        invoice.verification_code = str(_provider_pick(
            data, "verification_code", "codigo_verificacao")
            or invoice.verification_code)[:80]
        invoice.document_url = str(_provider_pick(
            data, "document_url", "pdf_url", "url")
            or invoice.document_url)[:500]
        if status_http >= 400 or remote in ("erro", "error", "rejeitada",
                                            "rejected"):
            invoice.status = "erro"
            invoice.error_message = str(_provider_pick(
                data, "erro", "error", "message", "mensagem")
                or f"provedor respondeu {status_http}")[:1000]
        elif remote in ("autorizada", "authorized", "emitida",
                        "issued") or invoice.number:
            invoice.status = "autorizada"
            invoice.authorized_at = invoice.authorized_at or _now()
            invoice.error_message = ""
        elif remote in ("cancelada", "cancelled", "canceled"):
            invoice.status = "cancelada"
            invoice.cancelled_at = invoice.cancelled_at or _now()
        else:
            invoice.status = "enviada"
            invoice.error_message = ""

    @app.route("/nfse")
    @login_required(*FIN_ROLES)
    def nfse_list():
        status_filter = request.args.get("status", "")
        stmt = select(NfseInvoice).order_by(NfseInvoice.id.desc()).limit(200)
        if status_filter in NFSE_STATUS:
            stmt = stmt.where(NfseInvoice.status == status_filter)
        invoices = db.scalars(stmt).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        budgets_all = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        payments_all = db.scalars(select(Payment).order_by(
            Payment.id.desc()).limit(200)).all()
        pre_payment = None
        if request.args.get("pagamento", "").isdigit():
            pre_payment = db.get(Payment, int(request.args["pagamento"]))
        return render_template(
            "nfse.html", invoices=invoices, patients=patients_all,
            budgets=budgets_all, payments=payments_all,
            statuses=NFSE_STATUS, status_filter=status_filter,
            pre_payment=pre_payment,
            provider_ready=nfse_provider_configured(),
            provider_name=_cfg("NFSE_PROVIDER"),
            default_service=_cfg("NFSE_SERVICE_DESCRIPTION")
            or "Serviços odontológicos",
            default_iss=_cfg("NFSE_ISS_PERCENT") or "")

    @app.post("/nfse/nova")
    @login_required(*FIN_ROLES)
    def nfse_new():
        try:
            payment_id = int(request.form["payment_id"]) \
                if request.form.get("payment_id") else None
            payment = db.get(Payment, payment_id) if payment_id else None
            budget_id = int(request.form["budget_id"]) \
                if request.form.get("budget_id") else \
                (payment.budget_id if payment else None)
            budget = db.get(Budget, budget_id) if budget_id else None
            patient_id = int(request.form["patient_id"]) \
                if request.form.get("patient_id") else \
                (payment.patient_id if payment else
                 budget.patient_id if budget else None)
            amount_raw = request.form.get("amount", "").strip()
            amount = parse_money(amount_raw) if amount_raw else (
                payment.amount_cents if payment else
                budget.total_cents if budget else 0)
            iss_raw = (request.form.get("iss_percent", "").strip()
                       or _cfg("NFSE_ISS_PERCENT") or "0")
            iss_bps = round(float(iss_raw.replace(",", ".")) * 100)
        except (KeyError, ValueError):
            flash("Dados da NFS-e inválidos.", "erro")
            return redirect(url_for("nfse_list"))
        patient = db.get(Patient, patient_id) if patient_id else None
        if not patient or amount <= 0 or iss_bps < 0 or iss_bps > 10000:
            flash("Informe paciente, valor maior que zero e ISS "
                  "entre 0% e 100%.", "erro")
            return redirect(url_for("nfse_list"))
        taker_document = re.sub(
            r"\D", "", request.form.get("taker_document", "")
            or patient.cpf or "")
        if taker_document and len(taker_document) not in (11, 14):
            flash("CPF/CNPJ do tomador deve ter 11 ou 14 dígitos.",
                  "erro")
            return redirect(url_for("nfse_list"))
        invoice = NfseInvoice(
            patient_id=patient.id, budget_id=budget_id,
            payment_id=payment_id,
            taker_name=request.form.get("taker_name", "").strip()
            or patient.name,
            taker_document=taker_document,
            taker_email=request.form.get("taker_email", "").strip()
            or patient.email or "",
            service_description=request.form.get(
                "service_description", "").strip()
            or _cfg("NFSE_SERVICE_DESCRIPTION")
            or "Serviços odontológicos",
            service_code=request.form.get("service_code", "").strip()
            or _cfg("NFSE_SERVICE_CODE") or "",
            municipality_code=request.form.get(
                "municipality_code", "").strip()
            or _cfg("NFSE_MUNICIPALITY_CODE") or "",
            amount_cents=amount, iss_rate_bps=iss_bps,
            provider=_cfg("NFSE_PROVIDER")
            if nfse_provider_configured() else "manual",
            created_by=g.user.id)
        db.add(invoice)
        db.flush()
        audit("enfileirar nfse", "nfse_invoice", invoice.id,
              details=f"valor={amount} modo={invoice.provider}")
        db.commit()
        flash(f"NFS-e #{invoice.id} na fila "
              f"({'provedor' if nfse_provider_configured() else 'manual'}).",
              "ok")
        return redirect(url_for("nfse_list"))

    @app.post("/nfse/<int:iid>/enviar")
    @login_required(*FIN_ROLES)
    def nfse_send(iid):
        invoice = db.get(NfseInvoice, iid) or abort(404)
        if invoice.status in ("autorizada", "cancelada"):
            flash("NFS-e autorizada/cancelada não é reenviada.", "erro")
            return redirect(url_for("nfse_list"))
        if not nfse_provider_configured():
            invoice.error_message = ("Sem provedor configurado: emita "
                                     "no portal da prefeitura e "
                                     "registre o número manual.")
            audit("nfse aguardando emissão manual", "nfse_invoice",
                  invoice.id)
            db.commit()
            flash("Sem provedor NFS-e configurado: a nota fica na "
                  "fila manual. Emita no portal da prefeitura e "
                  "registre o número aqui.", "erro")
            return redirect(url_for("nfse_list"))
        if not invoice.taker_document:
            flash("Informe o CPF/CNPJ do tomador antes de enviar "
                  "ao provedor.", "erro")
            return redirect(url_for("nfse_list"))
        invoice.provider = _cfg("NFSE_PROVIDER")
        invoice.attempts = (invoice.attempts or 0) + 1
        invoice.sent_at = _now()
        payload = {
            "external_id": f"nfse-{invoice.id}",
            "taker": {"name": invoice.taker_name,
                      "document": invoice.taker_document,
                      "email": invoice.taker_email},
            "service": {"description": invoice.service_description,
                        "code": invoice.service_code,
                        "municipality_code": invoice.municipality_code},
            "amount_cents": invoice.amount_cents,
            "amount": round(invoice.amount_cents / 100, 2),
            "iss_rate_percent": invoice.iss_rate_bps / 100,
            "iss_cents": invoice.iss_cents,
            "clinic_cnpj": _cfg("NFSE_CLINIC_CNPJ") or "",
            "clinic_municipal_registration":
                _cfg("NFSE_CLINIC_MUNICIPAL_REGISTRATION") or "",
        }
        try:
            status, data = provider_http_json(
                "POST", _cfg("NFSE_API_URL").rstrip("/") + "/invoices",
                _cfg("NFSE_API_TOKEN"), payload,
                timeout=_http_timeout())
            nfse_apply_provider_data(invoice, data, status)
        except RuntimeError as exc:
            invoice.status = "erro"
            invoice.error_message = str(exc)[:1000]
        audit("enviar nfse ao provedor", "nfse_invoice", invoice.id,
              details=f"status={invoice.status} "
                      f"tentativa={invoice.attempts}")
        db.commit()
        flash(f"NFS-e #{invoice.id}: {invoice.status}."
              + (f" {invoice.error_message}"
                 if invoice.error_message else ""),
              "ok" if invoice.status != "erro" else "erro")
        return redirect(url_for("nfse_list"))

    @app.post("/nfse/<int:iid>/consultar")
    @login_required(*FIN_ROLES)
    def nfse_query(iid):
        invoice = db.get(NfseInvoice, iid) or abort(404)
        if not nfse_provider_configured() or not invoice.provider_id:
            flash("Consulta só existe com provedor e após o envio.",
                  "erro")
            return redirect(url_for("nfse_list"))
        try:
            status, data = provider_http_json(
                "GET", _cfg("NFSE_API_URL").rstrip("/") + "/invoices/"
                + quote(invoice.provider_id, safe=""),
                _cfg("NFSE_API_TOKEN"), timeout=_http_timeout())
            nfse_apply_provider_data(invoice, data, status)
        except RuntimeError as exc:
            flash(str(exc), "erro")
            return redirect(url_for("nfse_list"))
        audit("consultar nfse", "nfse_invoice", invoice.id,
              details=f"status={invoice.status}")
        db.commit()
        flash(f"NFS-e #{invoice.id}: {invoice.status}.", "ok")
        return redirect(url_for("nfse_list"))

    @app.post("/nfse/<int:iid>/cancelar")
    @login_required(*FIN_ROLES)
    def nfse_cancel(iid):
        invoice = db.get(NfseInvoice, iid) or abort(404)
        if invoice.status == "cancelada":
            flash("NFS-e já cancelada.", "ok")
            return redirect(url_for("nfse_list"))
        if nfse_provider_configured() and invoice.provider_id:
            try:
                status, data = provider_http_json(
                    "POST", _cfg("NFSE_API_URL").rstrip("/") + "/invoices/"
                    + quote(invoice.provider_id, safe="") + "/cancel",
                    _cfg("NFSE_API_TOKEN"),
                    {"reason": request.form.get("reason", "").strip()},
                    timeout=_http_timeout())
            except RuntimeError as exc:
                flash(str(exc), "erro")
                return redirect(url_for("nfse_list"))
            if status >= 400:
                invoice.error_message = str(_provider_pick(
                    data, "erro", "error", "message")
                    or f"provedor respondeu {status}")[:1000]
                audit("cancelar nfse recusado pelo provedor",
                      "nfse_invoice", invoice.id,
                      details=invoice.error_message[:300])
                db.commit()
                flash(f"Provedor recusou o cancelamento: "
                      f"{invoice.error_message}", "erro")
                return redirect(url_for("nfse_list"))
        invoice.status = "cancelada"
        invoice.cancelled_at = _now()
        invoice.error_message = ""
        audit("cancelar nfse", "nfse_invoice", invoice.id)
        db.commit()
        flash(f"NFS-e #{invoice.id} cancelada.", "ok")
        return redirect(url_for("nfse_list"))

    @app.post("/nfse/<int:iid>/manual")
    @login_required(*FIN_ROLES)
    def nfse_manual_number(iid):
        invoice = db.get(NfseInvoice, iid) or abort(404)
        number = request.form.get("number", "").strip()
        if invoice.status in ("autorizada", "cancelada"):
            flash("NFS-e já autorizada/cancelada.", "erro")
        elif not number:
            flash("Informe o número da NFS-e emitida manualmente.",
                  "erro")
        else:
            invoice.number = number[:40]
            invoice.verification_code = request.form.get(
                "verification_code", "").strip()[:80]
            invoice.status = "autorizada"
            invoice.authorized_at = _now()
            invoice.error_message = ""
            audit("registrar nfse manual", "nfse_invoice", invoice.id,
                  details=f"numero={invoice.number}")
            db.commit()
            flash(f"NFS-e #{invoice.id} registrada como autorizada "
                  f"(nº {invoice.number}).", "ok")
        return redirect(url_for("nfse_list"))

    # ---- assinatura eletrônica / aceite registrado ----
    SIGNATURE_DISCLAIMER = (
        "Aceite eletrônico registrado pelo sistema da clínica "
        "(nome, CPF, data/hora, IP e navegador registrados, com "
        "hash SHA-256 do documento). Não é assinatura qualificada "
        "ICP-Brasil.")

    def signature_template(kind, patient, budget):
        clinic = app.config["CLINIC_NAME"]
        today_str = datetime.now(LOCAL_TZ).strftime("%d/%m/%Y")
        if kind == "orcamento" and budget:
            lines = [f"ORÇAMENTO Nº {budget.id} — {clinic}", "",
                     f"Paciente: {budget.patient.name}",
                     f"Data: {today_str}", ""]
            for item in budget.items:
                lines.append(
                    f"- {item.description}"
                    + (f" (dente {item.tooth})" if item.tooth else "")
                    + f" — {item.qty} × {fmt_money(item.unit_cents)}"
                    f" = {fmt_money(item.qty * item.unit_cents)}")
            lines += ["", f"Total: {fmt_money(budget.total_cents)}", "",
                      "Declaro que recebi e aceito o orçamento acima, "
                      "ciente dos procedimentos, valores e condições "
                      "combinados com a clínica.", "",
                      SIGNATURE_DISCLAIMER]
            return "\n".join(lines)
        return "\n".join([
            f"TERMO DE CONSENTIMENTO — {clinic}", "",
            f"Paciente: {patient.name if patient else ''}",
            f"Data: {today_str}", "",
            "Declaro que fui informado(a) sobre o tratamento "
            "odontológico proposto, seus benefícios, riscos, "
            "alternativas e cuidados necessários, tive oportunidade "
            "de fazer perguntas e consinto com a realização dos "
            "procedimentos combinados com a equipe da clínica.", "",
            "Este modelo é um ponto de partida: a clínica deve "
            "adaptar o texto ao procedimento e validar com o "
            "responsável técnico antes do uso.", "",
            SIGNATURE_DISCLAIMER])

    def signature_new_token(doc):
        token = secrets.token_urlsafe(32)
        doc.token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            days = int(app.config.get("SIGNATURE_LINK_DAYS") or 7)
        except (TypeError, ValueError):
            days = 7
        doc.token_expires_at = _now() + timedelta(
            days=max(1, min(30, days)))
        return token

    def signature_provider_create(doc):
        """Cria o documento no provedor externo; guarda o link dele.
        Levanta RuntimeError em falha (o aceite interno continua)."""
        base = app.config["PUBLIC_URL"] or request.url_root.rstrip("/")
        payload = {
            "external_id": f"assinatura-{doc.id}", "title": doc.title,
            "content": doc.content, "content_hash": doc.content_hash,
            "signer": {"name": doc.patient.name if doc.patient else "",
                       "cpf": re.sub(r"\D", "",
                                     doc.patient.cpf or "")
                       if doc.patient else "",
                       "email": doc.patient.email if doc.patient else ""},
            "expires_at": doc.token_expires_at.isoformat()
            if doc.token_expires_at else None,
            "callback_url": f"{base}/assinaturas/{doc.id}",
        }
        status, data = provider_http_json(
            "POST", _cfg("SIGNATURE_API_URL").rstrip("/") + "/documents",
            _cfg("SIGNATURE_API_TOKEN"), payload,
            timeout=_http_timeout())
        if status >= 400:
            raise RuntimeError(
                f"provedor de assinatura respondeu {status}: "
                f"{_provider_pick(data, 'erro', 'error', 'message')}")
        doc.provider_id = str(_provider_pick(
            data, "id", "document_id", "provider_id"))[:120]
        doc.external_url = str(_provider_pick(
            data, "sign_url", "url", "external_url"))[:500]
        if not doc.external_url:
            raise RuntimeError("provedor de assinatura não devolveu "
                               "o link de assinatura (sign_url)")

    @app.route("/assinaturas")
    @login_required(*SIGN_ROLES)
    def signatures():
        docs = db.scalars(select(SignableDocument).order_by(
            SignableDocument.id.desc()).limit(200)).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        budgets_all = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        pre_budget = None
        if request.args.get("orcamento", "").isdigit():
            pre_budget = db.get(Budget, int(request.args["orcamento"]))
        return render_template(
            "assinaturas.html", docs=docs, patients=patients_all,
            budgets=budgets_all, kinds=SIGNATURE_KINDS,
            pre_budget=pre_budget,
            provider_ready=signature_provider_configured(),
            provider_name=_cfg("SIGNATURE_PROVIDER"),
            disclaimer=SIGNATURE_DISCLAIMER)

    @app.post("/assinaturas/nova")
    @login_required(*SIGN_ROLES)
    def signature_new():
        kind = request.form.get("kind", "termo")
        if kind not in SIGNATURE_KINDS:
            kind = "termo"
        try:
            budget_id = int(request.form["budget_id"]) \
                if request.form.get("budget_id") else None
            budget = db.get(Budget, budget_id) if budget_id else None
            patient_id = int(request.form["patient_id"]) \
                if request.form.get("patient_id") else \
                (budget.patient_id if budget else None)
        except ValueError:
            flash("Dados do documento inválidos.", "erro")
            return redirect(url_for("signatures"))
        patient = db.get(Patient, patient_id) if patient_id else None
        if not patient:
            flash("Selecione o paciente.", "erro")
            return redirect(url_for("signatures"))
        if kind == "orcamento" and not budget:
            flash("Para assinar orçamento, selecione o orçamento.",
                  "erro")
            return redirect(url_for("signatures"))
        content = request.form.get("content", "").strip() or \
            signature_template(kind, patient, budget)
        if SIGNATURE_DISCLAIMER not in content and \
                not signature_provider_configured():
            content = content.rstrip() + "\n\n" + SIGNATURE_DISCLAIMER
        doc = SignableDocument(
            patient_id=patient.id, budget_id=budget_id, kind=kind,
            title=request.form.get("title", "").strip()
            or f"{SIGNATURE_KINDS[kind]} — {patient.name}",
            content=content,
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
            provider=_cfg("SIGNATURE_PROVIDER")
            if signature_provider_configured() else "interno",
            created_by=g.user.id)
        db.add(doc)
        db.flush()
        token = signature_new_token(doc)
        base = app.config["PUBLIC_URL"] or request.url_root.rstrip("/")
        session[f"signature_link_{doc.id}"] = f"{base}/assinar/{token}"
        if signature_provider_configured():
            try:
                signature_provider_create(doc)
            except RuntimeError as exc:
                doc.provider_error = str(exc)[:1000]
                flash(f"Provedor externo falhou ({exc}). O link de "
                      "aceite interno foi gerado mesmo assim.", "erro")
        audit("criar documento assinável", "signable_document", doc.id,
              details=f"tipo={kind} modo={doc.provider} "
                      f"hash={doc.content_hash[:12]}")
        db.commit()
        flash("Documento criado. Copie o link de assinatura na tela "
              "seguinte (ele aparece uma vez; dá para gerar outro).",
              "ok")
        return redirect(url_for("signature_detail", did=doc.id))

    @app.route("/assinaturas/<int:did>")
    @login_required(*SIGN_ROLES)
    def signature_detail(did):
        doc = db.get(SignableDocument, did) or abort(404)
        trail = db.scalars(select(AuditLog).where(
            AuditLog.entity == "signable_document",
            AuditLog.entity_id == doc.id).order_by(
            AuditLog.id)).all()
        return render_template(
            "assinatura_detail.html", d=doc, kinds=SIGNATURE_KINDS,
            trail=trail, disclaimer=SIGNATURE_DISCLAIMER,
            one_time_link=session.pop(f"signature_link_{doc.id}", None))

    @app.post("/assinaturas/<int:did>/novo-link")
    @login_required(*SIGN_ROLES)
    def signature_regenerate(did):
        doc = db.get(SignableDocument, did) or abort(404)
        if doc.display_status not in ("pendente", "expirado"):
            flash("Documento assinado/cancelado não gera novo link.",
                  "erro")
            return redirect(url_for("signature_detail", did=did))
        doc.status = "pendente"
        token = signature_new_token(doc)
        base = app.config["PUBLIC_URL"] or request.url_root.rstrip("/")
        session[f"signature_link_{doc.id}"] = f"{base}/assinar/{token}"
        if signature_provider_configured():
            doc.provider = _cfg("SIGNATURE_PROVIDER")
            try:
                signature_provider_create(doc)
                doc.provider_error = ""
            except RuntimeError as exc:
                doc.provider_error = str(exc)[:1000]
                flash(f"Provedor externo falhou ({exc}); link interno "
                      "gerado.", "erro")
        audit("gerar novo link de assinatura", "signable_document",
              doc.id)
        db.commit()
        flash("Novo link gerado (o anterior deixou de valer).", "ok")
        return redirect(url_for("signature_detail", did=did))

    @app.post("/assinaturas/<int:did>/cancelar")
    @login_required(*SIGN_ROLES)
    def signature_cancel(did):
        doc = db.get(SignableDocument, did) or abort(404)
        if doc.status == "assinado":
            flash("Documento já assinado não pode ser cancelado.",
                  "erro")
        else:
            doc.status = "cancelado"
            audit("cancelar documento assinável", "signable_document",
                  doc.id)
            db.commit()
            flash("Documento cancelado; o link não aceita mais "
                  "assinatura.", "ok")
        return redirect(url_for("signature_detail", did=did))

    @app.route("/assinar/<token>", methods=["GET", "POST"])
    def signature_public(token):
        """Página pública de aceite (link com token de uso único)."""
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        doc = db.scalar(select(SignableDocument).where(
            SignableDocument.token_hash == token_hash)) or abort(404)
        if doc.status == "assinado":
            return render_template("assinar_public.html", d=doc,
                                   state="assinado",
                                   disclaimer=SIGNATURE_DISCLAIMER)
        if doc.status == "cancelado" or doc.expired:
            return render_template("assinar_public.html", d=doc,
                                   state="expirado",
                                   disclaimer=SIGNATURE_DISCLAIMER), 410
        if request.method == "POST":
            name = request.form.get("signer_name", "").strip()
            cpf = re.sub(r"\D", "", request.form.get("signer_cpf", ""))
            if len(name) < 5 or not valid_cpf(cpf) or \
                    request.form.get("aceite") != "1":
                flash("Informe nome completo, CPF válido e marque o "
                      "aceite para assinar.", "erro")
                return render_template("assinar_public.html", d=doc,
                                       state="pendente",
                                       disclaimer=SIGNATURE_DISCLAIMER)
            forwarded = request.headers.get("X-Forwarded-For", "")
            doc.signer_name = name[:160]
            doc.signer_cpf = cpf
            doc.signed_at = _now()
            doc.signed_ip = (forwarded.split(",")[0].strip()
                             or request.remote_addr or "")[:64]
            doc.signed_user_agent = (request.headers.get(
                "User-Agent", "") or "")[:255]
            doc.status = "assinado"
            audit("aceite eletrônico registrado", "signable_document",
                  doc.id,
                  details=f"hash={doc.content_hash[:12]} "
                          f"ip={doc.signed_ip}",
                  user_id=None)
            db.commit()
            return render_template("assinar_public.html", d=doc,
                                   state="assinado",
                                   disclaimer=SIGNATURE_DISCLAIMER)
        return render_template("assinar_public.html", d=doc,
                               state="pendente",
                               disclaimer=SIGNATURE_DISCLAIMER)

    # ---------------- Bloco 3: convênio / TISS ----------------
    INS_VIEW_ROLES = ("admin", "financeiro", "recepcao")
    INS_ADMIN_ROLES = ("admin", "financeiro")

    def insurance_api_configured():
        return bool(_cfg("INSURANCE_API_URL")
                    and _cfg("INSURANCE_API_TOKEN"))

    def insurance_alert_days():
        try:
            return max(0, int(app.config.get("INSURANCE_ALERT_DAYS")
                              or 7))
        except (TypeError, ValueError):
            return 7

    def insurance_provider_data():
        return {
            "name": app.config.get("CLINIC_NAME") or "",
            "cnpj": _cfg("CLINIC_CNPJ") or _cfg("NFSE_CLINIC_CNPJ"),
            "cnes": _cfg("CLINIC_CNES"),
            "professional_name": _cfg("INSURANCE_PROVIDER_NAME"),
            "cro": _cfg("INSURANCE_PROVIDER_CRO"),
            "cro_uf": _cfg("INSURANCE_PROVIDER_CRO_UF"),
            "cbos": _cfg("INSURANCE_PROVIDER_CBOS"),
            "tiss_version": _cfg("TISS_VERSION") or "4.03.00",
        }

    def _form_date(name, default=None):
        raw = request.form.get(name, "").strip()
        if not raw:
            return default
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return default

    def _form_int(name, default=0, lo=None, hi=None):
        try:
            value = int(request.form.get(name) or default)
        except (TypeError, ValueError):
            value = default
        if lo is not None:
            value = max(lo, value)
        if hi is not None:
            value = min(hi, value)
        return value

    def _form_id(name):
        raw = request.form.get(name, "")
        try:
            return int(raw) if raw else None
        except ValueError:
            return None

    def insurance_table_by_code(operator_id):
        rows = db.scalars(select(InsuranceProcedure).where(
            InsuranceProcedure.operator_id == operator_id,
            InsuranceProcedure.active)).all()
        return {r.tuss_code.strip(): r for r in rows}

    def guide_errors(guide):
        return validate_insurance_guide(
            guide, insurance_table_by_code(guide.operator_id),
            provider=insurance_provider_data())

    def insurance_alert_lists():
        days = insurance_alert_days()
        auths = db.scalars(select(AuthorizationRequest).where(
            AuthorizationRequest.status == "autorizada",
            AuthorizationRequest.valid_until.is_not(None),
            AuthorizationRequest.valid_until
            <= date.today() + timedelta(days=days)).order_by(
            AuthorizationRequest.valid_until)).all()
        glosas = db.scalars(select(InsuranceGlosa).where(
            InsuranceGlosa.status.in_(["aberta", "em_recurso"]),
            InsuranceGlosa.appeal_deadline.is_not(None),
            InsuranceGlosa.appeal_deadline
            <= date.today() + timedelta(days=days)).order_by(
            InsuranceGlosa.appeal_deadline)).all()
        return auths, glosas

    def settle_guide_payment(guide, amount_cents, paid_date=None,
                             protocol="", source="manual"):
        """Baixa recebimento do convênio: cria Payment uma vez por
        valor informado e atualiza recebido/status da guia."""
        amount_cents = int(amount_cents or 0)
        if amount_cents <= 0:
            return None
        pay = Payment(
            patient_id=guide.patient_id, budget_id=guide.budget_id,
            amount_cents=amount_cents, method="Convênio",
            paid_at=paid_date or date.today(),
            notes=(f"Convênio guia {guide.guide_number} "
                   f"({guide.operator.name if guide.operator else ''})"
                   + (f" protocolo {protocol}" if protocol else "")
                   + f" [{source}]")[:255],
            created_by=g.user.id if g.user else None)
        db.add(pay)
        db.flush()
        guide.received_cents = (guide.received_cents or 0) + amount_cents
        guide.payment_id = pay.id
        if protocol:
            guide.protocol = protocol[:80]
        guide.status = ("paga" if guide.received_cents
                        >= guide.total_cents else "parcial")
        audit("recebimento convênio", "insurance_guide", guide.id,
              details=f"pagamento={pay.id} valor={amount_cents} "
                      f"origem={source} protocolo={protocol}")
        return pay

    # ---- operadoras e tabelas ----
    def operator_from_form(op):
        op.name = request.form.get("name", "").strip()
        op.ans_registry = re.sub(
            r"\D", "", request.form.get("ans_registry", ""))
        op.provider_code = request.form.get("provider_code",
                                            "").strip()
        op.requires_prior_auth = (
            request.form.get("requires_prior_auth") == "1")
        op.auth_deadline_days = _form_int("auth_deadline_days", 30,
                                          lo=0, hi=3650)
        op.submission_deadline_days = _form_int(
            "submission_deadline_days", 30, lo=0, hi=3650)
        op.appeal_deadline_days = _form_int("appeal_deadline_days", 30,
                                            lo=0, hi=3650)
        op.waiting_period_notes = request.form.get(
            "waiting_period_notes", "").strip()
        op.required_documents = request.form.get(
            "required_documents", "").strip()
        op.portal_url = request.form.get("portal_url", "").strip()
        op.notes = request.form.get("notes", "").strip()
        op.active = request.form.get("active", "1") == "1"
        return op

    @app.route("/convenios", methods=["GET", "POST"])
    @login_required(*INS_VIEW_ROLES)
    def insurance_operators():
        if request.method == "POST":
            if g.user.role not in INS_ADMIN_ROLES:
                abort(403, "Seu perfil não cadastra operadoras.")
            op = operator_from_form(InsuranceOperator())
            if len(op.name) < 2:
                flash("Informe o nome da operadora.", "erro")
            else:
                db.add(op)
                db.flush()
                audit("criar operadora", "insurance_operator", op.id,
                      details=f"ans={op.ans_registry}")
                db.commit()
                flash(f"Operadora {op.name} cadastrada. Agora cadastre "
                      "a tabela de procedimentos (TUSS).", "ok")
                return redirect(url_for("insurance_operator_detail",
                                        oid=op.id))
        operators = db.scalars(select(InsuranceOperator).order_by(
            InsuranceOperator.active.desc(),
            InsuranceOperator.name)).all()
        auth_alerts, glosa_alerts = insurance_alert_lists()
        return render_template(
            "convenios.html", operators=operators,
            auth_alerts=auth_alerts, glosa_alerts=glosa_alerts,
            alert_days=insurance_alert_days(),
            api_configured=insurance_api_configured())

    @app.route("/convenios/<int:oid>")
    @login_required(*INS_VIEW_ROLES)
    def insurance_operator_detail(oid):
        op = db.get(InsuranceOperator, oid) or abort(404)
        return render_template("convenio_detail.html", op=op)

    @app.post("/convenios/<int:oid>/editar")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_operator_edit(oid):
        op = db.get(InsuranceOperator, oid) or abort(404)
        operator_from_form(op)
        if len(op.name) < 2:
            flash("Informe o nome da operadora.", "erro")
            db.rollback()
        else:
            audit("editar operadora", "insurance_operator", op.id)
            db.commit()
            flash("Operadora atualizada.", "ok")
        return redirect(url_for("insurance_operator_detail", oid=op.id))

    @app.post("/convenios/<int:oid>/procedimentos")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_procedure_new(oid):
        op = db.get(InsuranceOperator, oid) or abort(404)
        code = request.form.get("tuss_code", "").strip()
        try:
            value = parse_money(request.form.get("value", ""))
        except ValueError:
            value = -1
        if not code or value < 0:
            flash("Informe código TUSS e valor válido.", "erro")
        elif db.scalar(select(InsuranceProcedure).where(
                InsuranceProcedure.operator_id == op.id,
                InsuranceProcedure.tuss_code == code,
                InsuranceProcedure.active)):
            flash(f"Código TUSS {code} já está na tabela ativa desta "
                  "operadora; edite o item existente.", "erro")
        else:
            item = InsuranceProcedure(
                operator_id=op.id, tuss_code=code,
                description=request.form.get("description",
                                             "").strip(),
                value_cents=value)
            db.add(item)
            db.flush()
            audit("criar procedimento tabela convênio",
                  "insurance_procedure", item.id,
                  details=f"operadora={op.id} tuss={code} "
                          f"valor={value}")
            db.commit()
            flash(f"TUSS {code} incluído na tabela de {op.name}.",
                  "ok")
        return redirect(url_for("insurance_operator_detail", oid=op.id))

    @app.post("/convenios/procedimentos/<int:iid>/editar")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_procedure_edit(iid):
        item = db.get(InsuranceProcedure, iid) or abort(404)
        try:
            value = parse_money(request.form.get("value", ""))
        except ValueError:
            flash("Valor inválido.", "erro")
            return redirect(url_for("insurance_operator_detail",
                                    oid=item.operator_id))
        item.description = request.form.get("description",
                                            "").strip()
        item.value_cents = value
        item.active = request.form.get("active", "1") == "1"
        audit("editar procedimento tabela convênio",
              "insurance_procedure", item.id,
              details=f"tuss={item.tuss_code} valor={value} "
                      f"ativo={item.active}")
        db.commit()
        flash("Procedimento da tabela atualizado.", "ok")
        return redirect(url_for("insurance_operator_detail",
                                oid=item.operator_id))

    @app.post("/convenios/<int:oid>/procedimentos/importar")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_procedures_import(oid):
        """Importa tabela CSV: codigo_tuss;descricao;valor."""
        op = db.get(InsuranceOperator, oid) or abort(404)
        upload = request.files.get("file")
        raw = upload.read() if upload else b""
        if not raw:
            flash("Selecione o arquivo CSV da tabela.", "erro")
            return redirect(url_for("insurance_operator_detail",
                                    oid=op.id))
        text_value = raw.decode("utf-8-sig", "replace")
        first = text_value.splitlines()[0] if text_value else ""
        delimiter = ";" if ";" in first else ","
        reader = csv.DictReader(io.StringIO(text_value),
                                delimiter=delimiter)
        created = updated = skipped = 0
        existing = {r.tuss_code: r for r in db.scalars(select(
            InsuranceProcedure).where(
            InsuranceProcedure.operator_id == op.id)).all()}
        for raw_row in reader:
            row = {(k or "").strip().lower(): (v or "").strip()
                   for k, v in raw_row.items()}
            code = (row.get("codigo_tuss") or row.get("tuss")
                    or row.get("codigo") or "")
            if not code:
                skipped += 1
                continue
            try:
                value = parse_money(row.get("valor") or "0")
            except ValueError:
                skipped += 1
                continue
            desc = row.get("descricao") or row.get("description") or ""
            if code in existing:
                existing[code].description = desc
                existing[code].value_cents = value
                existing[code].active = True
                updated += 1
            else:
                item = InsuranceProcedure(operator_id=op.id,
                                          tuss_code=code,
                                          description=desc,
                                          value_cents=value)
                db.add(item)
                existing[code] = item
                created += 1
        audit("importar tabela convênio", "insurance_operator", op.id,
              details=f"criados={created} atualizados={updated} "
                      f"ignorados={skipped}")
        db.commit()
        flash(f"Tabela importada: {created} novo(s), {updated} "
              f"atualizado(s), {skipped} linha(s) ignorada(s).", "ok")
        return redirect(url_for("insurance_operator_detail", oid=op.id))

    # ---- elegibilidade e autorização ----
    def insurance_api_call(path, payload):
        url = _cfg("INSURANCE_API_URL").rstrip("/") + path
        status, data = provider_http_json(
            "POST", url, _cfg("INSURANCE_API_TOKEN"), payload,
            timeout=_http_timeout())
        if status >= 400:
            raise RuntimeError(
                f"API de convênio respondeu {status}: "
                f"{_provider_pick(data, 'erro', 'error', 'message')}")
        return data

    def _normalize_auth_status(raw):
        value = str(raw or "").strip().lower()
        mapping = {"authorized": "autorizada", "approved": "autorizada",
                   "autorizada": "autorizada", "aprovada": "autorizada",
                   "denied": "negada", "negada": "negada",
                   "rejected": "negada", "pending": "solicitada",
                   "solicitada": "solicitada", "expired": "vencida",
                   "vencida": "vencida", "cancelled": "cancelada",
                   "cancelada": "cancelada"}
        return mapping.get(value, "solicitada")

    @app.route("/convenios/autorizacoes")
    @login_required(*INS_VIEW_ROLES)
    def insurance_authorizations():
        auths = db.scalars(select(AuthorizationRequest).order_by(
            AuthorizationRequest.id.desc()).limit(200)).all()
        checks = db.scalars(select(EligibilityCheck).order_by(
            EligibilityCheck.id.desc()).limit(50)).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        budgets_all = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        auth_alerts, glosa_alerts = insurance_alert_lists()
        return render_template(
            "autorizacoes.html", auths=auths, checks=checks,
            operators=active_operators(), patients=patients_all,
            budgets=budgets_all, statuses=AUTHORIZATION_STATUS,
            results=ELIGIBILITY_RESULTS,
            api_configured=insurance_api_configured(),
            alert_days=insurance_alert_days(),
            auth_alerts=auth_alerts, glosa_alerts=glosa_alerts)

    @app.post("/convenios/elegibilidade")
    @login_required(*INS_VIEW_ROLES)
    def insurance_eligibility_new():
        operator = db.get(InsuranceOperator,
                          _form_id("operator_id") or 0)
        patient = db.get(Patient, _form_id("patient_id") or 0)
        if not operator or not patient:
            flash("Selecione operadora e paciente.", "erro")
            return redirect(url_for("insurance_authorizations"))
        check = EligibilityCheck(
            operator_id=operator.id, patient_id=patient.id,
            result=(request.form.get("result")
                    if request.form.get("result")
                    in ELIGIBILITY_RESULTS else "elegivel"),
            protocol=request.form.get("protocol", "").strip(),
            details=request.form.get("details", "").strip(),
            source="manual", created_by=g.user.id)
        if request.form.get("use_api") == "1":
            if not insurance_api_configured():
                flash("Sem API de convênio configurada "
                      "(INSURANCE_API_URL/TOKEN): verificação "
                      "registrada como manual.", "erro")
            else:
                try:
                    data = insurance_api_call("/eligibility", {
                        "operator_ans": operator.ans_registry,
                        "operator_name": operator.name,
                        "card_number": patient.insurer_card,
                        "patient_name": patient.name,
                        "patient_cpf": patient.cpf})
                    eligible = _provider_pick(
                        data, "eligible", "elegivel", "result",
                        "status")
                    check.result = (
                        "elegivel" if eligible is True or str(
                            eligible).lower() in (
                            "true", "sim", "elegivel", "eligible",
                            "ativo", "active") else "inelegivel")
                    check.protocol = str(_provider_pick(
                        data, "protocol", "protocolo"))[:80]
                    check.details = str(_provider_pick(
                        data, "details", "detalhes", "message",
                        "mensagem"))[:1000]
                    check.source = "api"
                except RuntimeError as exc:
                    check.result = "erro"
                    check.details = str(exc)[:1000]
                    check.source = "api"
        db.add(check)
        db.flush()
        audit("verificar elegibilidade convênio",
              "insurance_eligibility", check.id,
              details=f"resultado={check.result} "
                      f"origem={check.source} "
                      f"protocolo={check.protocol}")
        db.commit()
        flash(f"Elegibilidade de {patient.name} em {operator.name}: "
              f"{check.result}"
              + (f" (protocolo {check.protocol})"
                 if check.protocol else "") + ".",
              "ok" if check.result == "elegivel" else "erro")
        return redirect(url_for("insurance_authorizations"))

    @app.post("/convenios/autorizacoes/nova")
    @login_required(*INS_VIEW_ROLES)
    def insurance_authorization_new():
        operator = db.get(InsuranceOperator,
                          _form_id("operator_id") or 0)
        patient = db.get(Patient, _form_id("patient_id") or 0)
        if not operator or not patient:
            flash("Selecione operadora e paciente.", "erro")
            return redirect(url_for("insurance_authorizations"))
        budget = db.get(Budget, _form_id("budget_id") or 0)
        if budget and budget.patient_id != patient.id:
            flash("Orçamento não pertence a esse paciente.", "erro")
            return redirect(url_for("insurance_authorizations"))
        auth = AuthorizationRequest(
            operator_id=operator.id, patient_id=patient.id,
            budget_id=budget.id if budget else None,
            appointment_id=_form_id("appointment_id"),
            tuss_code=request.form.get("tuss_code", "").strip(),
            description=request.form.get("description", "").strip(),
            qty=_form_int("qty", 1, lo=1, hi=999),
            status=(request.form.get("status")
                    if request.form.get("status")
                    in AUTHORIZATION_STATUS else "solicitada"),
            guide_number=request.form.get("guide_number",
                                          "").strip(),
            protocol=request.form.get("protocol", "").strip(),
            requested_at=_form_date("requested_at", date.today()),
            valid_until=_form_date("valid_until"),
            notes=request.form.get("notes", "").strip(),
            source="manual", created_by=g.user.id)
        if request.form.get("use_api") == "1":
            if not insurance_api_configured():
                flash("Sem API de convênio configurada "
                      "(INSURANCE_API_URL/TOKEN): solicitação "
                      "registrada como manual.", "erro")
            else:
                try:
                    data = insurance_api_call("/authorizations", {
                        "operator_ans": operator.ans_registry,
                        "operator_name": operator.name,
                        "card_number": patient.insurer_card,
                        "patient_name": patient.name,
                        "patient_cpf": patient.cpf,
                        "tuss_code": auth.tuss_code,
                        "description": auth.description,
                        "quantity": auth.qty,
                        "budget_id": auth.budget_id})
                    auth.status = _normalize_auth_status(
                        _provider_pick(data, "status"))
                    auth.guide_number = str(_provider_pick(
                        data, "guide_number", "authorization_number",
                        "numero_guia", "senha"))[:60]
                    auth.protocol = str(_provider_pick(
                        data, "protocol", "protocolo"))[:80]
                    auth.provider_id = str(_provider_pick(
                        data, "id", "authorization_id"))[:120]
                    valid = str(_provider_pick(
                        data, "valid_until", "validade") or "")
                    try:
                        auth.valid_until = date.fromisoformat(
                            valid[:10]) if valid else auth.valid_until
                    except ValueError:
                        pass
                    auth.source = "api"
                except RuntimeError as exc:
                    auth.status = "erro"
                    auth.error_message = str(exc)[:1000]
                    auth.source = "api"
        if (auth.status == "autorizada" and not auth.valid_until
                and operator.auth_deadline_days):
            auth.valid_until = (auth.requested_at or date.today()) \
                + timedelta(days=operator.auth_deadline_days)
        db.add(auth)
        db.flush()
        audit("solicitar autorização convênio",
              "insurance_authorization", auth.id,
              details=f"status={auth.status} origem={auth.source} "
                      f"guia={auth.guide_number}")
        db.commit()
        flash(f"Autorização registrada: {auth.display_status}"
              + (f", guia/senha {auth.guide_number}"
                 if auth.guide_number else "")
              + (f", validade {auth.valid_until:%d/%m/%Y}"
                 if auth.valid_until else "") + ".",
              "ok" if auth.status in ("autorizada", "solicitada")
              else "erro")
        return redirect(url_for("insurance_authorizations"))

    @app.post("/convenios/autorizacoes/<int:aid>/atualizar")
    @login_required(*INS_VIEW_ROLES)
    def insurance_authorization_update(aid):
        auth = db.get(AuthorizationRequest, aid) or abort(404)
        status = request.form.get("status", "")
        if status in AUTHORIZATION_STATUS:
            auth.status = status
        auth.guide_number = (request.form.get("guide_number", "")
                             .strip() or auth.guide_number)
        auth.protocol = (request.form.get("protocol", "").strip()
                         or auth.protocol)
        auth.valid_until = _form_date("valid_until", auth.valid_until)
        if (auth.status == "autorizada" and not auth.valid_until
                and auth.operator.auth_deadline_days):
            auth.valid_until = date.today() + timedelta(
                days=auth.operator.auth_deadline_days)
        audit("atualizar autorização convênio",
              "insurance_authorization", auth.id,
              details=f"status={auth.status} guia={auth.guide_number}")
        db.commit()
        flash("Autorização atualizada.", "ok")
        return redirect(url_for("insurance_authorizations"))

    @app.post("/convenios/autorizacoes/<int:aid>/consultar")
    @login_required(*INS_VIEW_ROLES)
    def insurance_authorization_query(aid):
        auth = db.get(AuthorizationRequest, aid) or abort(404)
        if not insurance_api_configured() or not auth.provider_id:
            flash("Consulta por API indisponível (sem "
                  "INSURANCE_API_URL/TOKEN ou sem id do provedor): "
                  "atualize manualmente com o retorno da operadora.",
                  "erro")
            return redirect(url_for("insurance_authorizations"))
        url = (_cfg("INSURANCE_API_URL").rstrip("/")
               + f"/authorizations/{auth.provider_id}")
        try:
            status, data = provider_http_json(
                "GET", url, _cfg("INSURANCE_API_TOKEN"),
                timeout=_http_timeout())
            if status >= 400:
                raise RuntimeError(f"API respondeu {status}")
        except RuntimeError as exc:
            auth.error_message = str(exc)[:1000]
            audit("consultar autorização convênio",
                  "insurance_authorization", auth.id,
                  details=f"erro={exc}")
            db.commit()
            flash(f"Falha na consulta: {exc}", "erro")
            return redirect(url_for("insurance_authorizations"))
        auth.status = _normalize_auth_status(
            _provider_pick(data, "status"))
        auth.guide_number = str(_provider_pick(
            data, "guide_number", "authorization_number",
            "numero_guia", "senha") or auth.guide_number)[:60]
        auth.protocol = str(_provider_pick(
            data, "protocol", "protocolo") or auth.protocol)[:80]
        valid = str(_provider_pick(data, "valid_until", "validade")
                    or "")
        try:
            if valid:
                auth.valid_until = date.fromisoformat(valid[:10])
        except ValueError:
            pass
        auth.error_message = ""
        audit("consultar autorização convênio",
              "insurance_authorization", auth.id,
              details=f"status={auth.status}")
        db.commit()
        flash(f"Autorização consultada: {auth.display_status}.", "ok")
        return redirect(url_for("insurance_authorizations"))

    # ---- guias GTO/TISS ----
    @app.route("/convenios/guias")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guides():
        status = request.args.get("status", "")
        stmt = select(InsuranceGuide).order_by(
            InsuranceGuide.id.desc()).limit(200)
        if status in GUIDE_STATUS:
            stmt = stmt.where(InsuranceGuide.status == status)
        guides = db.scalars(stmt).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        budgets_all = db.scalars(select(Budget).order_by(
            Budget.created_at.desc()).limit(200)).all()
        auths = db.scalars(select(AuthorizationRequest).where(
            AuthorizationRequest.status == "autorizada").order_by(
            AuthorizationRequest.id.desc()).limit(200)).all()
        pre_budget = None
        raw = request.args.get("orcamento", "")
        if raw.isdigit():
            pre_budget = db.get(Budget, int(raw))
        return render_template(
            "guias.html", guides=guides, operators=active_operators(),
            patients=patients_all, budgets=budgets_all, auths=auths,
            statuses=GUIDE_STATUS, status=status,
            pre_budget=pre_budget)

    @app.post("/convenios/guias/nova")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guide_new():
        operator = db.get(InsuranceOperator,
                          _form_id("operator_id") or 0)
        patient = db.get(Patient, _form_id("patient_id") or 0)
        budget = db.get(Budget, _form_id("budget_id") or 0)
        if budget and not patient:
            patient = budget.patient
        if budget and operator is None and budget.insurer_operator_id:
            operator = db.get(InsuranceOperator,
                              budget.insurer_operator_id)
        if not operator or not patient:
            flash("Selecione operadora e paciente (ou um orçamento "
                  "vinculado a operadora).", "erro")
            return redirect(url_for("insurance_guides"))
        if budget and budget.patient_id != patient.id:
            flash("Orçamento não pertence a esse paciente.", "erro")
            return redirect(url_for("insurance_guides"))
        auth = db.get(AuthorizationRequest,
                      _form_id("authorization_id") or 0)
        if auth and (auth.patient_id != patient.id
                     or auth.operator_id != operator.id):
            flash("Autorização não é deste paciente/operadora.",
                  "erro")
            return redirect(url_for("insurance_guides"))
        table = insurance_table_by_code(operator.id)
        items = []
        codes = request.form.getlist("item_tuss")
        descs = request.form.getlist("item_description")
        teeth = request.form.getlist("item_tooth")
        faces = request.form.getlist("item_face")
        qtys = request.form.getlist("item_qty")
        values = request.form.getlist("item_value")
        try:
            for i, code in enumerate(codes):
                code = code.strip()
                desc = descs[i].strip() if i < len(descs) else ""
                if not code and not desc:
                    continue
                raw_value = values[i] if i < len(values) else ""
                if raw_value.strip():
                    unit = parse_money(raw_value)
                elif code in table:
                    unit = table[code].value_cents
                else:
                    unit = 0
                if not desc and code in table:
                    desc = table[code].description
                items.append(InsuranceGuideItem(
                    tuss_code=code, description=desc,
                    tooth=teeth[i].strip() if i < len(teeth) else "",
                    face=faces[i].strip() if i < len(faces) else "",
                    qty=max(1, int(qtys[i] or 1))
                    if i < len(qtys) else 1,
                    unit_cents=unit))
        except ValueError:
            flash("Itens da guia inválidos (quantidade/valor).",
                  "erro")
            return redirect(url_for("insurance_guides"))
        if not items and budget:
            for bi in budget.items:
                code = (bi.tuss_code or "").strip()
                items.append(InsuranceGuideItem(
                    tuss_code=code, description=bi.description,
                    tooth=bi.tooth, qty=bi.qty,
                    unit_cents=bi.unit_cents))
        if not items:
            flash("Informe ao menos um procedimento TUSS (ou um "
                  "orçamento com itens).", "erro")
            return redirect(url_for("insurance_guides"))
        guide_number = request.form.get("guide_number", "").strip()
        if guide_number and db.scalar(select(InsuranceGuide).where(
                InsuranceGuide.guide_number == guide_number)):
            flash(f"Já existe guia com número {guide_number}.",
                  "erro")
            return redirect(url_for("insurance_guides"))
        guide = InsuranceGuide(
            operator_id=operator.id, patient_id=patient.id,
            budget_id=budget.id if budget else None,
            appointment_id=_form_id("appointment_id"),
            authorization_id=auth.id if auth else None,
            guide_number=guide_number
            or f"tmp-{secrets.token_hex(6)}",
            service_date=_form_date("service_date", date.today()),
            notes=request.form.get("notes", "").strip(),
            items=items, created_by=g.user.id)
        db.add(guide)
        db.flush()
        if not guide_number:
            guide.guide_number = f"GTO-{guide.id:06d}"
        audit("criar guia convênio", "insurance_guide", guide.id,
              details=f"numero={guide.guide_number} "
                      f"total={guide.total_cents}")
        db.commit()
        errors = guide_errors(guide)
        if errors:
            flash("Guia criada como rascunho com pendências de "
                  "validação (ver na guia).", "erro")
        else:
            flash("Guia criada e válida para envio.", "ok")
        return redirect(url_for("insurance_guide_detail",
                                gid=guide.id))

    @app.route("/convenios/guias/<int:gid>")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guide_detail(gid):
        guide = db.get(InsuranceGuide, gid) or abort(404)
        return render_template("guia_detail.html", guide=guide,
                               errors=guide_errors(guide))

    @app.post("/convenios/guias/<int:gid>/validar")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guide_validate(gid):
        guide = db.get(InsuranceGuide, gid) or abort(404)
        errors = guide_errors(guide)
        if errors:
            if guide.status == "pronta":
                guide.status = "rascunho"
            audit("validar guia convênio", "insurance_guide", guide.id,
                  details=f"{len(errors)} erro(s): "
                          + "; ".join(errors)[:800])
            db.commit()
            flash(f"Validação pré-envio: {len(errors)} pendência(s) "
                  "— corrija antes de fechar lote/enviar.", "erro")
        else:
            if guide.status == "rascunho":
                guide.status = "pronta"
            audit("validar guia convênio", "insurance_guide", guide.id,
                  details="sem erros")
            db.commit()
            flash("Guia válida: pronta para lote/envio.", "ok")
        return redirect(url_for("insurance_guide_detail", gid=guide.id))

    @app.post("/convenios/guias/<int:gid>/itens")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guide_item_new(gid):
        guide = db.get(InsuranceGuide, gid) or abort(404)
        if guide.status not in ("rascunho", "pronta"):
            flash("Guia já enviada/paga: itens não podem mudar.",
                  "erro")
            return redirect(url_for("insurance_guide_detail",
                                    gid=guide.id))
        code = request.form.get("tuss_code", "").strip()
        table = insurance_table_by_code(guide.operator_id)
        try:
            raw = request.form.get("value", "")
            unit = (parse_money(raw) if raw.strip()
                    else table[code].value_cents if code in table
                    else 0)
            qty = max(1, int(request.form.get("qty") or 1))
        except ValueError:
            flash("Quantidade/valor inválidos.", "erro")
            return redirect(url_for("insurance_guide_detail",
                                    gid=guide.id))
        item = InsuranceGuideItem(
            guide_id=guide.id, tuss_code=code,
            description=(request.form.get("description", "").strip()
                         or (table[code].description
                             if code in table else "")),
            tooth=request.form.get("tooth", "").strip(),
            face=request.form.get("face", "").strip(),
            qty=qty, unit_cents=unit)
        db.add(item)
        if guide.status == "pronta":
            guide.status = "rascunho"
        db.flush()
        audit("adicionar item guia convênio", "insurance_guide",
              guide.id, details=f"tuss={code} valor={unit}")
        db.commit()
        flash("Item adicionado; valide a guia novamente.", "ok")
        return redirect(url_for("insurance_guide_detail", gid=guide.id))

    @app.post("/convenios/guias/<int:gid>/itens/<int:iid>/remover")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guide_item_remove(gid, iid):
        guide = db.get(InsuranceGuide, gid) or abort(404)
        item = db.get(InsuranceGuideItem, iid) or abort(404)
        if item.guide_id != guide.id:
            abort(404)
        if guide.status not in ("rascunho", "pronta"):
            flash("Guia já enviada/paga: itens não podem mudar.",
                  "erro")
            return redirect(url_for("insurance_guide_detail",
                                    gid=guide.id))
        db.delete(item)
        if guide.status == "pronta":
            guide.status = "rascunho"
        audit("remover item guia convênio", "insurance_guide",
              guide.id, details=f"tuss={item.tuss_code}")
        db.commit()
        flash("Item removido; valide a guia novamente.", "ok")
        return redirect(url_for("insurance_guide_detail", gid=guide.id))

    @app.get("/convenios/guias/<int:gid>/xml")
    @login_required(*INS_VIEW_ROLES)
    def insurance_guide_xml(gid):
        guide = db.get(InsuranceGuide, gid) or abort(404)
        xml = build_tiss_xml([guide], guide.batch.number
                             if guide.batch else guide.guide_number,
                             insurance_provider_data(), seq=guide.id)
        audit("baixar XML guia convênio", "insurance_guide", guide.id)
        db.commit()
        return app.response_class(
            xml, mimetype="application/xml",
            headers={"Content-Disposition":
                     f'attachment; filename="guia-'
                     f'{guide.guide_number}.xml"'})

    @app.post("/convenios/guias/<int:gid>/recebimento")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_guide_payment(gid):
        guide = db.get(InsuranceGuide, gid) or abort(404)
        try:
            amount = parse_money(request.form.get("amount", ""))
        except ValueError:
            amount = 0
        if amount <= 0:
            flash("Informe o valor recebido do convênio.", "erro")
        elif guide.received_cents + amount > guide.total_cents:
            flash("Recebimento maior que o total da guia "
                  f"({fmt_money(guide.total_cents)}; já recebido "
                  f"{fmt_money(guide.received_cents)}). Confira o "
                  "valor antes de baixar.", "erro")
        else:
            settle_guide_payment(
                guide, amount,
                paid_date=_form_date("paid_at", date.today()),
                protocol=request.form.get("protocol", "").strip(),
                source="manual")
            db.commit()
            flash(f"Recebimento de {fmt_money(amount)} baixado no "
                  "financeiro (Convênio) e vinculado ao orçamento.",
                  "ok")
        return redirect(url_for("insurance_guide_detail", gid=guide.id))

    # ---- lotes, envio e retorno ----
    @app.route("/convenios/lotes")
    @login_required(*INS_VIEW_ROLES)
    def insurance_batches():
        batches = db.scalars(select(InsuranceBatch).order_by(
            InsuranceBatch.id.desc()).limit(200)).all()
        free_guides = db.scalars(select(InsuranceGuide).where(
            InsuranceGuide.batch_id.is_(None),
            InsuranceGuide.status.in_(["rascunho", "pronta"])).order_by(
            InsuranceGuide.id.desc()).limit(200)).all()
        return render_template("lotes.html", batches=batches,
                               free_guides=free_guides,
                               operators=active_operators())

    @app.post("/convenios/lotes/novo")
    @login_required(*INS_VIEW_ROLES)
    def insurance_batch_new():
        operator = db.get(InsuranceOperator,
                          _form_id("operator_id") or 0)
        guide_ids = []
        for raw in request.form.getlist("guide_ids"):
            try:
                guide_ids.append(int(raw))
            except ValueError:
                pass
        if not operator or not guide_ids:
            flash("Selecione a operadora e ao menos uma guia.",
                  "erro")
            return redirect(url_for("insurance_batches"))
        if len(guide_ids) > TISS_BATCH_MAX_GUIDES:
            flash(f"Lote TISS aceita até {TISS_BATCH_MAX_GUIDES} "
                  "guias do mesmo tipo.", "erro")
            return redirect(url_for("insurance_batches"))
        guides = db.scalars(select(InsuranceGuide).where(
            InsuranceGuide.id.in_(guide_ids))).all()
        if len(guides) != len(set(guide_ids)):
            flash("Alguma guia selecionada não existe mais.", "erro")
            return redirect(url_for("insurance_batches"))
        wrong = [g.guide_number for g in guides
                 if g.operator_id != operator.id or g.batch_id]
        if wrong:
            flash("Guias de outra operadora ou já em lote: "
                  + ", ".join(wrong), "erro")
            return redirect(url_for("insurance_batches"))
        batch = InsuranceBatch(
            operator_id=operator.id,
            number=f"tmp-{secrets.token_hex(6)}",
            notes=request.form.get("notes", "").strip(),
            created_by=g.user.id)
        db.add(batch)
        db.flush()
        batch.number = (f"LOTE-{date.today():%Y%m}-{batch.id:04d}")
        for guide in guides:
            guide.batch_id = batch.id
        audit("criar lote convênio", "insurance_batch", batch.id,
              details=f"numero={batch.number} guias={len(guides)}")
        db.commit()
        flash(f"Lote {batch.number} criado com {len(guides)} "
              "guia(s). Valide e feche antes de enviar.", "ok")
        return redirect(url_for("insurance_batch_detail",
                                bid=batch.id))

    @app.route("/convenios/lotes/<int:bid>")
    @login_required(*INS_VIEW_ROLES)
    def insurance_batch_detail(bid):
        batch = db.get(InsuranceBatch, bid) or abort(404)
        errors = {g.id: guide_errors(g) for g in batch.guides}
        return render_template("lote_detail.html", batch=batch,
                               errors=errors)

    @app.post("/convenios/lotes/<int:bid>/fechar")
    @login_required(*INS_VIEW_ROLES)
    def insurance_batch_close(bid):
        batch = db.get(InsuranceBatch, bid) or abort(404)
        if batch.status != "aberto":
            flash("Só lote aberto pode ser fechado.", "erro")
            return redirect(url_for("insurance_batch_detail",
                                    bid=batch.id))
        problems = []
        for guide in batch.guides:
            for error in guide_errors(guide):
                problems.append(f"{guide.guide_number}: {error}")
        if not batch.guides:
            problems.append("Lote sem guias.")
        if problems:
            audit("fechar lote convênio", "insurance_batch", batch.id,
                  details=f"bloqueado: {len(problems)} erro(s)")
            db.commit()
            flash("Lote NÃO fechado — validação pré-envio apontou: "
                  + " | ".join(problems[:5])
                  + (" …" if len(problems) > 5 else ""), "erro")
            return redirect(url_for("insurance_batch_detail",
                                    bid=batch.id))
        batch.status = "fechado"
        for guide in batch.guides:
            if guide.status == "rascunho":
                guide.status = "pronta"
        audit("fechar lote convênio", "insurance_batch", batch.id,
              details=f"guias={len(batch.guides)} "
                      f"total={batch.total_cents}")
        db.commit()
        flash("Lote fechado e validado. Baixe o XML e envie à "
              "operadora (portal/API), depois registre o protocolo.",
              "ok")
        return redirect(url_for("insurance_batch_detail", bid=batch.id))

    @app.get("/convenios/lotes/<int:bid>/xml")
    @login_required(*INS_VIEW_ROLES)
    def insurance_batch_xml(bid):
        batch = db.get(InsuranceBatch, bid) or abort(404)
        if not batch.guides:
            abort(404, "Lote sem guias.")
        xml = build_tiss_xml(batch.guides, batch.number,
                             insurance_provider_data(), seq=batch.id)
        audit("baixar XML lote convênio", "insurance_batch", batch.id,
              details=f"guias={len(batch.guides)}")
        db.commit()
        return app.response_class(
            xml, mimetype="application/xml",
            headers={"Content-Disposition":
                     f'attachment; filename="{batch.number}.xml"'})

    @app.post("/convenios/lotes/<int:bid>/enviar")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_batch_send(bid):
        batch = db.get(InsuranceBatch, bid) or abort(404)
        if batch.status != "fechado":
            flash("Feche o lote (com validação) antes de registrar "
                  "o envio.", "erro")
            return redirect(url_for("insurance_batch_detail",
                                    bid=batch.id))
        problems = [f"{g.guide_number}: {e}" for g in batch.guides
                    for e in guide_errors(g)]
        if problems:
            flash("Envio bloqueado pela validação pré-envio: "
                  + " | ".join(problems[:5]), "erro")
            return redirect(url_for("insurance_batch_detail",
                                    bid=batch.id))
        batch.status = "enviado"
        batch.protocol = request.form.get("protocol", "").strip()
        batch.submitted_at = _form_date("submitted_at", date.today())
        for guide in batch.guides:
            guide.status = "enviada"
            guide.submitted_at = batch.submitted_at
            if batch.protocol:
                guide.protocol = batch.protocol
        audit("enviar lote convênio", "insurance_batch", batch.id,
              details=f"protocolo={batch.protocol} "
                      f"guias={len(batch.guides)}")
        db.commit()
        flash("Envio do lote registrado"
              + (f" (protocolo {batch.protocol})"
                 if batch.protocol else "") + ".", "ok")
        return redirect(url_for("insurance_batch_detail", bid=batch.id))

    def apply_insurance_return(rows, batch=None):
        """Aplica retorno simplificado: status, baixa e glosa."""
        summary = {"guias": 0, "baixadas": 0, "glosas": 0,
                   "ignoradas": 0}
        for row in rows:
            guide = db.scalar(select(InsuranceGuide).where(
                InsuranceGuide.guide_number == row["guia"]))
            if guide is None and str(row["guia"]).isdigit():
                guide = db.get(InsuranceGuide, int(row["guia"]))
            if guide is None or (batch and guide.batch_id != batch.id):
                summary["ignoradas"] += 1
                continue
            summary["guias"] += 1
            guide.returned_at = date.today()
            guide.return_status = (row.get("status") or "")[:60]
            if row.get("protocolo"):
                guide.protocol = row["protocolo"][:80]
            try:
                paid = parse_money(row.get("valor_pago") or "")
            except ValueError:
                paid = 0
            if paid > guide.received_cents:
                amount = min(paid - guide.received_cents,
                             guide.total_cents - guide.received_cents)
                if amount > 0:
                    settle_guide_payment(
                        guide, amount, protocol=row.get("protocolo",
                                                         ""),
                        source="retorno operadora")
                    summary["baixadas"] += 1
            try:
                glosa_amount = parse_money(
                    row.get("valor_glosa") or "")
            except ValueError:
                glosa_amount = 0
            if glosa_amount > 0:
                code = (row.get("glosa_codigo") or "").strip()
                duplicate = db.scalar(select(InsuranceGlosa).where(
                    InsuranceGlosa.guide_id == guide.id,
                    InsuranceGlosa.amount_cents == glosa_amount,
                    InsuranceGlosa.reason_code == code,
                    InsuranceGlosa.notified_at == date.today()))
                if not duplicate:
                    deadline_days = (
                        guide.operator.appeal_deadline_days
                        if guide.operator else 30)
                    db.add(InsuranceGlosa(
                        guide_id=guide.id,
                        amount_cents=glosa_amount, reason_code=code,
                        reason_description=(
                            row.get("glosa_motivo") or "")[:500],
                        notified_at=date.today(),
                        appeal_deadline=date.today() + timedelta(
                            days=deadline_days or 0),
                        created_by=g.user.id if g.user else None))
                    summary["glosas"] += 1
                if guide.status != "paga":
                    guide.status = "glosada"
            status = (row.get("status") or "").strip().lower()
            if status in ("paga", "pago", "liberada") \
                    and guide.received_cents >= guide.total_cents:
                guide.status = "paga"
            elif status in ("glosada", "negada", "recusada") \
                    and guide.status != "paga":
                guide.status = "glosada"
            elif status in ("parcial",) \
                    and guide.status not in ("paga", "glosada"):
                guide.status = "parcial"
        if batch and summary["guias"]:
            batch.status = "retornado"
            batch.returned_at = date.today()
        return summary

    @app.post("/convenios/retorno/importar")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_return_import():
        batch = db.get(InsuranceBatch, _form_id("batch_id") or 0)
        upload = request.files.get("file")
        raw = upload.read() if upload else b""
        back = local_path(request.form.get("back")) or url_for(
            "insurance_batches")
        if not raw:
            flash("Selecione o arquivo de retorno (CSV ou XML).",
                  "erro")
            return redirect(back)
        try:
            rows = parse_insurance_return(raw)
        except ET.ParseError:
            flash("Arquivo XML de retorno inválido (malformado).",
                  "erro")
            return redirect(back)
        if not rows:
            flash("Nenhuma guia reconhecida no retorno. Confira o "
                  "formato documentado no README (Bloco 3).", "erro")
            return redirect(back)
        summary = apply_insurance_return(rows, batch=batch)
        audit("importar retorno convênio", "insurance_batch",
              batch.id if batch else None,
              details=str(summary))
        db.commit()
        flash(f"Retorno importado: {summary['guias']} guia(s) "
              f"atualizada(s), {summary['baixadas']} baixa(s) no "
              f"financeiro, {summary['glosas']} glosa(s) nova(s), "
              f"{summary['ignoradas']} linha(s) ignorada(s).", "ok")
        return redirect(back)

    @app.post("/convenios/lotes/<int:bid>/retorno")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_batch_return(bid):
        batch = db.get(InsuranceBatch, bid) or abort(404)
        batch.status = "retornado"
        batch.returned_at = _form_date("returned_at", date.today())
        if request.form.get("protocol", "").strip():
            batch.protocol = request.form["protocol"].strip()
        audit("registrar retorno lote convênio", "insurance_batch",
              batch.id, details=f"protocolo={batch.protocol}")
        db.commit()
        flash("Retorno do lote registrado. Baixe os recebimentos "
              "nas guias ou importe o arquivo de retorno.", "ok")
        return redirect(url_for("insurance_batch_detail", bid=batch.id))

    # ---- glosas e recursos ----
    @app.route("/convenios/glosas")
    @login_required(*INS_VIEW_ROLES)
    def insurance_glosas():
        glosas = db.scalars(select(InsuranceGlosa).order_by(
            InsuranceGlosa.appeal_deadline.is_(None),
            InsuranceGlosa.appeal_deadline,
            InsuranceGlosa.id.desc()).limit(200)).all()
        guides = db.scalars(select(InsuranceGuide).where(
            InsuranceGuide.status.in_(
                ["enviada", "parcial", "glosada", "paga"])).order_by(
            InsuranceGuide.id.desc()).limit(200)).all()
        _auth_alerts, glosa_alerts = insurance_alert_lists()
        return render_template(
            "glosas.html", glosas=glosas, guides=guides,
            statuses=GLOSA_STATUS, appeal_statuses=APPEAL_STATUS,
            alert_days=insurance_alert_days(),
            glosa_alerts=glosa_alerts)

    @app.post("/convenios/glosas/nova")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_glosa_new():
        guide = db.get(InsuranceGuide, _form_id("guide_id") or 0)
        try:
            amount = parse_money(request.form.get("amount", ""))
        except ValueError:
            amount = 0
        if not guide or amount <= 0:
            flash("Selecione a guia e informe o valor glosado.",
                  "erro")
            return redirect(url_for("insurance_glosas"))
        notified = _form_date("notified_at", date.today())
        deadline = _form_date("appeal_deadline")
        if not deadline:
            days = (guide.operator.appeal_deadline_days
                    if guide.operator else 30)
            deadline = notified + timedelta(days=days or 0)
        glosa = InsuranceGlosa(
            guide_id=guide.id, amount_cents=amount,
            reason_code=request.form.get("reason_code", "").strip(),
            reason_description=request.form.get(
                "reason_description", "").strip(),
            notified_at=notified, appeal_deadline=deadline,
            created_by=g.user.id)
        db.add(glosa)
        if guide.status != "paga":
            guide.status = "glosada"
        db.flush()
        audit("registrar glosa convênio", "insurance_glosa", glosa.id,
              details=f"guia={guide.guide_number} valor={amount} "
                      f"motivo={glosa.reason_code} "
                      f"prazo={deadline}")
        db.commit()
        flash(f"Glosa registrada. Prazo de recurso até "
              f"{deadline:%d/%m/%Y}.", "ok")
        return redirect(url_for("insurance_glosas"))

    @app.post("/convenios/glosas/<int:gid>/status")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_glosa_status(gid):
        glosa = db.get(InsuranceGlosa, gid) or abort(404)
        status = request.form.get("status", "")
        if status in GLOSA_STATUS:
            glosa.status = status
            audit("atualizar glosa convênio", "insurance_glosa",
                  glosa.id, details=f"status={status}")
            db.commit()
            flash("Glosa atualizada.", "ok")
        return redirect(url_for("insurance_glosas"))

    @app.post("/convenios/glosas/<int:gid>/recurso")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_appeal_new(gid):
        glosa = db.get(InsuranceGlosa, gid) or abort(404)
        text_value = request.form.get("text", "").strip()
        if not text_value:
            flash("Escreva o texto do recurso.", "erro")
            return redirect(url_for("insurance_glosas"))
        status = (request.form.get("status")
                  if request.form.get("status") in APPEAL_STATUS
                  else "rascunho")
        appeal = InsuranceAppeal(
            glosa_id=glosa.id, text=text_value, status=status,
            protocol=request.form.get("protocol", "").strip(),
            sent_at=(_form_date("sent_at", date.today())
                     if status == "enviado" else None),
            created_by=g.user.id)
        db.add(appeal)
        if status == "enviado":
            glosa.status = "em_recurso"
        db.flush()
        audit("criar recurso glosa", "insurance_appeal", appeal.id,
              details=f"glosa={glosa.id} status={status}")
        db.commit()
        flash("Recurso registrado"
              + (" e glosa marcada em recurso."
                 if status == "enviado" else " como rascunho."),
              "ok")
        return redirect(url_for("insurance_glosas"))

    @app.post("/convenios/recursos/<int:aid>/atualizar")
    @login_required(*INS_ADMIN_ROLES)
    def insurance_appeal_update(aid):
        appeal = db.get(InsuranceAppeal, aid) or abort(404)
        glosa = appeal.glosa
        status = request.form.get("status", "")
        if status in APPEAL_STATUS:
            appeal.status = status
        appeal.protocol = (request.form.get("protocol", "").strip()
                           or appeal.protocol)
        if appeal.status == "enviado" and not appeal.sent_at:
            appeal.sent_at = _form_date("sent_at", date.today())
            glosa.status = "em_recurso"
        appeal.result = (request.form.get("result", "").strip()
                         or appeal.result)
        try:
            recovered = parse_money(
                request.form.get("recovered", ""))
        except ValueError:
            recovered = 0
        if appeal.status in ("deferido", "indeferido"):
            appeal.result_at = _form_date("result_at", date.today())
            glosa.status = ("deferida" if appeal.status == "deferido"
                            else "indeferida")
            if appeal.status == "deferido" and recovered > 0:
                appeal.recovered_cents = recovered
                guide = glosa.guide
                amount = min(
                    recovered,
                    guide.total_cents - guide.received_cents)
                if amount > 0:
                    settle_guide_payment(
                        guide, amount, protocol=appeal.protocol,
                        source="recurso de glosa deferido")
        audit("atualizar recurso glosa", "insurance_appeal", appeal.id,
              details=f"status={appeal.status} "
                      f"recuperado={appeal.recovered_cents}")
        db.commit()
        flash("Recurso atualizado"
              + (f"; {fmt_money(appeal.recovered_cents)} baixado no "
                 "financeiro." if appeal.recovered_cents else "."),
              "ok")
        return redirect(url_for("insurance_glosas"))

    # ---------------- CRM (Bloco 4) ----------------
    # Recepção/admin operam; dentista só vê o funil dos próprios
    # orçamentos (dentist_id = ele) — valores ele já vê em Orçamentos,
    # mas campanha/lista de espera/tarefas dos outros não são dele.
    # Financeiro não opera CRM (já tem financeiro/Pix/conciliação).
    CRM_ROLES = ("admin", "recepcao")
    CRM_FUNIL_ROLES = ("admin", "recepcao", "dentista")

    def _cfg_int(name, default, lo=0, hi=100000):
        try:
            return max(lo, min(hi, int(app.config.get(name) or default)))
        except (TypeError, ValueError):
            return default

    def crm_stage_of(budget):
        return (budget.funnel_stage
                or CRM_STAGE_FROM_STATUS.get(budget.status, "novo"))

    def crm_days_in_stage(budget):
        since = budget.stage_changed_at or budget.created_at
        return max(0, (_now() - since).days) if since else 0

    def crm_is_stale(budget):
        return (crm_stage_of(budget) in CRM_OPEN_STAGES
                and crm_days_in_stage(budget)
                > _cfg_int("CRM_STALE_BUDGET_DAYS", 7, 0, 3650))

    def crm_mark_response(patient_id):
        """Paciente respondeu no WhatsApp: marca o recall recente."""
        if not patient_id:
            return
        cutoff = _now() - timedelta(
            days=_cfg_int("CRM_RECALL_RESPONSE_DAYS", 30, 1, 3650))
        rec = db.scalar(select(RecallRecipient).where(
            RecallRecipient.patient_id == patient_id,
            RecallRecipient.status.in_(["enviado", "simulado"]),
            RecallRecipient.sent_at >= cutoff).order_by(
            RecallRecipient.id.desc()))
        if rec:
            rec.status = "respondeu"
            rec.responded_at = _now()

    def crm_mark_appointment(patient_id, appt):
        if not patient_id or not appt:
            return
        cutoff = _now() - timedelta(
            days=_cfg_int("CRM_RECALL_RESPONSE_DAYS", 30, 1, 3650))
        rec = db.scalar(select(RecallRecipient).where(
            RecallRecipient.patient_id == patient_id,
            RecallRecipient.status.in_(["enviado", "simulado", "respondeu"]),
            RecallRecipient.sent_at >= cutoff).order_by(
            RecallRecipient.id.desc()))
        if rec:
            rec.status = "agendou"
            rec.appointment_id = appt.id
            if not rec.responded_at:
                rec.responded_at = _now()

    def crm_mark_conversion(patient_id, budget):
        if not patient_id or not budget:
            return
        cutoff = _now() - timedelta(
            days=_cfg_int("CRM_RECALL_RESPONSE_DAYS", 30, 1, 3650))
        rec = db.scalar(select(RecallRecipient).where(
            RecallRecipient.patient_id == patient_id,
            RecallRecipient.status.in_(
                ["enviado", "simulado", "respondeu", "agendou"]),
            RecallRecipient.sent_at >= cutoff).order_by(
            RecallRecipient.id.desc()))
        if rec:
            rec.status = "converteu"
            rec.converted_budget_id = budget.id
            rec.converted_at = _now()

    def crm_set_stage(budget, stage, user_id=None, lost_reason="",
                      lost_reason_text="", reason=""):
        """Move a etapa, sincroniza o status legado e grava histórico.
        Quem chama faz o commit. Retorna True se mudou."""
        if stage not in CRM_STAGES:
            return False
        old = crm_stage_of(budget)
        budget.funnel_stage = stage
        budget.status = CRM_STATUS_FROM_STAGE[stage]
        if stage == "perdido":
            budget.lost_reason = (lost_reason if lost_reason
                                  in CRM_LOST_REASONS else "outro")
            budget.lost_reason_text = (lost_reason_text or "")[:1000]
        elif stage != "perdido":
            budget.lost_reason = ""
            budget.lost_reason_text = ""
        if old == stage:
            return False
        budget.stage_changed_at = _now()
        db.add(BudgetStageEvent(
            budget_id=budget.id, from_stage=old, to_stage=stage,
            reason=(reason or budget.lost_reason or "")[:255],
            user_id=user_id))
        if stage in ("aprovado", "concluido"):
            crm_mark_conversion(budget.patient_id, budget)
        return True

    def crm_patient_block_reason(patient):
        """Motivo para NÃO enviar recall, ou '' se pode enviar.
        Consentimento do paciente + opt-out da conversa, sempre."""
        if not patient.active:
            return "paciente inativo"
        if not normalize_phone_br(patient.phone):
            return "sem telefone/WhatsApp cadastrado"
        if not patient.consent_contact:
            return "sem consentimento de contato registrado"
        conv = db.scalar(select(WaConversation).where(
            (WaConversation.patient_id == patient.id)
            | (WaConversation.phone
               == normalize_phone_br(patient.phone))))
        if conv and conv.opt_out:
            return "opt-out no WhatsApp (pediu para não receber)"
        return ""

    def _months_ago(today, months):
        year, month = today.year, today.month - months
        while month <= 0:
            month += 12
            year -= 1
        day = min(today.day, [31, 29 if year % 4 == 0
                              and (year % 100 != 0 or year % 400 == 0)
                              else 28, 31, 30, 31, 30, 31, 31, 30, 31,
                              30, 31][month - 1])
        return date(year, month, day)

    def crm_segments():
        """Segmentos calculados: {chave: [(paciente, detalhe), ...]}.
        Inclui quem está sem consentimento/opt-out (a tela mostra e o
        envio bloqueia com registro) — esconder esconderia o problema
        da base de consentimento."""
        today = date.today()
        patients = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        appts = db.scalars(select(Appointment)).all()
        budgets = db.scalars(select(Budget).order_by(
            Budget.created_at)).all()
        future_patients = {a.patient_id for a in appts
                           if a.status in ("agendado", "confirmado")
                           and a.starts_at.date() >= today}
        last_attended = {}
        last_no_show = {}
        for a in appts:
            if a.status == "atendido" and a.starts_at.date() <= today:
                if (a.patient_id not in last_attended
                        or a.starts_at > last_attended[a.patient_id]):
                    last_attended[a.patient_id] = a.starts_at
            if a.status == "faltou" and a.starts_at < datetime.now():
                if (a.patient_id not in last_no_show
                        or a.starts_at > last_no_show[a.patient_id]):
                    last_no_show[a.patient_id] = a.starts_at
        recall_cutoff = _months_ago(
            today, _cfg_int("CRM_RECALL_MONTHS", 6, 1, 120))
        no_show_cutoff = today - timedelta(
            days=_cfg_int("CRM_NO_SHOW_DAYS", 30, 1, 3650))
        birthday_days = _cfg_int("CRM_BIRTHDAY_DAYS", 7, 0, 366)
        segments = {key: [] for key in CRM_SEGMENTS}
        approved_no_appt = {}
        stale_budget = {}
        for b in budgets:
            if crm_stage_of(b) == "aprovado":
                approved_no_appt.setdefault(b.patient_id, b)
            if crm_is_stale(b):
                stale_budget.setdefault(b.patient_id, b)
        for p in patients:
            last = last_attended.get(p.id)
            if (last and last.date() <= recall_cutoff
                    and p.id not in future_patients):
                segments["ultima_visita"].append(
                    (p, f"última visita em {last:%d/%m/%Y}"))
            if p.id in approved_no_appt and p.id not in future_patients:
                b = approved_no_appt[p.id]
                segments["tratamento_incompleto"].append(
                    (p, f"orçamento #{b.id} aprovado "
                        f"({fmt_money(b.total_cents)}) sem agendamento"))
            if p.id in stale_budget:
                b = stale_budget[p.id]
                segments["orcamento_parado"].append(
                    (p, f"orçamento #{b.id} em "
                        f"{CRM_STAGE_LABELS[crm_stage_of(b)]} há "
                        f"{crm_days_in_stage(b)} dia(s)"))
            falta = last_no_show.get(p.id)
            if (falta and falta.date() >= no_show_cutoff
                    and p.id not in future_patients
                    and not (last and last > falta)):
                segments["falta_recente"].append(
                    (p, f"faltou em {falta:%d/%m/%Y} e não remarcou"))
            if p.birth_date:
                for year in (today.year, today.year + 1):
                    try:
                        bday = p.birth_date.replace(year=year)
                    except ValueError:  # 29/02 em ano não bissexto
                        bday = date(year, 2, 28)
                    if today <= bday <= today + timedelta(
                            days=birthday_days):
                        segments["aniversario"].append(
                            (p, f"aniversário em {bday:%d/%m}"))
                        break
        return segments

    def crm_campaign_metrics(campaign):
        counts = {status: 0 for status in CRM_RECIPIENT_STATUS}
        for r in campaign.recipients:
            counts[r.status] = counts.get(r.status, 0) + 1
        sent = sum(counts[s] for s in
                   ("enviado", "simulado", "respondeu", "agendou",
                    "converteu"))
        responded = sum(counts[s] for s in
                        ("respondeu", "agendou", "converteu"))
        booked = counts["agendou"] + counts["converteu"]
        return {"counts": counts, "total": len(campaign.recipients),
                "sent": sent, "responded": responded, "booked": booked,
                "converted": counts["converteu"],
                "response_rate": (round(100 * responded / sent)
                                  if sent else 0),
                "booking_rate": (round(100 * booked / sent) if sent else 0)}

    def crm_render_message(template, patient):
        first = patient.name.split()[0] if patient.name else ""
        return (template.replace("{nome}", first)
                .replace("{clinica}", app.config["CLINIC_NAME"]))

    def crm_send_campaign(campaign, rows, user_id=None):
        """Envia (ou simula/bloqueia com registro) para cada paciente
        do segmento até o limite da campanha. Quem chama commita."""
        for patient, detail in rows[:campaign.send_limit]:
            rec = RecallRecipient(campaign_id=campaign.id,
                                  patient_id=patient.id, detail=detail[:255])
            db.add(rec)
            db.flush()
            blocked = crm_patient_block_reason(patient)
            if blocked:
                rec.status = "bloqueado"
                rec.blocked_reason = blocked
                continue
            conv = wa_get_conversation(patient.phone, patient.name)
            if conv.opt_out:
                rec.status = "bloqueado"
                rec.blocked_reason = ("opt-out no WhatsApp (pediu para "
                                      "não receber)")
                continue
            body = crm_render_message(campaign.message_template, patient)
            sender = wa_sender()
            if (sender.configured and sender.needs_window
                    and not conv.in_24h_window):
                template = app.config.get("WHATSAPP_TEMPLATE_RECALL", "")
                if not template:
                    rec.status = "bloqueado"
                    rec.blocked_reason = (
                        "fora da janela de 24h da Cloud API e sem "
                        "template de recall aprovado "
                        "(WHATSAPP_TEMPLATE_RECALL)")
                    continue
                try:
                    result = sender.send_template(
                        conv.phone, template,
                        app.config["WHATSAPP_TEMPLATE_LANG"],
                        [patient.name.split()[0],
                         app.config["CLINIC_NAME"]])
                except Exception as exc:
                    result = {"status": "falhou", "wamid": None}
                    rec.blocked_reason = str(exc)[:255]
                msg = wa_record_out(conv, body, result, kind="template",
                                    intent="recall", sent_by=user_id)
            else:
                msg = wa_send_text(conv, body, intent="recall",
                                   sent_by=user_id)
            rec.wa_message_id = msg.id
            rec.sent_at = _now()
            rec.status = {"simulada": "simulado", "enviada": "enviado",
                          "falhou": "falhou"}.get(msg.status, "enviado")
            if rec.status == "falhou" and not rec.blocked_reason:
                rec.blocked_reason = "falha no envio pelo WhatsApp"
        campaign.sent_at = _now()
        return crm_campaign_metrics(campaign)

    # ---- lista de espera / encaixe ----
    def _period_matches(period, starts_at):
        if period == "manha":
            return starts_at.hour < 12
        if period == "tarde":
            return 12 <= starts_at.hour < 18
        if period == "noite":
            return starts_at.hour >= 18
        return True

    def _procedure_matches(wanted, offered):
        wanted = _strip_accents((wanted or "").strip().lower())
        offered = _strip_accents((offered or "").strip().lower())
        return (not wanted or not offered or wanted in offered
                or offered in wanted)

    def waitlist_candidates(appt):
        """Candidatos compatíveis com o horário que abriu, melhor
        primeiro (prioridade, depois quem espera há mais tempo)."""
        rank = {name: i for i, name in enumerate(WAITLIST_PRIORITIES)}
        entries = db.scalars(select(WaitlistEntry).where(
            WaitlistEntry.status == "aguardando")).all()
        compatible = []
        for e in entries:
            if e.patient_id == appt.patient_id or not e.patient.active:
                continue
            if e.dentist_id and e.dentist_id != appt.dentist_id:
                continue
            if e.window_start and appt.starts_at < e.window_start:
                continue
            if e.window_end and appt.starts_at > e.window_end:
                continue
            if not _period_matches(e.preferred_period, appt.starts_at):
                continue
            if not _procedure_matches(e.procedure, appt.procedure):
                continue
            compatible.append(e)
        compatible.sort(key=lambda e: (-rank.get(e.priority, 1),
                                       e.created_at or _now(), e.id))
        return compatible

    def crm_expire_offers():
        """Expira ofertas vencidas (preguiçoso: roda ao abrir o CRM,
        ao responder no WhatsApp e pelo comando de cron)."""
        expired = db.scalars(select(WaitlistOffer).where(
            WaitlistOffer.status == "pendente",
            WaitlistOffer.expires_at.is_not(None),
            WaitlistOffer.expires_at < _now())).all()
        for offer in expired:
            offer.status = "expirada"
            offer.responded_at = offer.responded_at or _now()
            entry = offer.entry
            others = [o for o in entry.offers
                      if o.id != offer.id and o.status == "pendente"]
            if entry.status == "ofertado" and not others:
                entry.status = "aguardando"
            audit("oferta de encaixe expirada", "waitlist_offer", offer.id)
        return len(expired)

    def crm_create_offer(entry, starts_at, duration_min, dentist_id,
                         procedure="", source_appointment_id=None,
                         created_by=None):
        """Cria a oferta e tenta avisar por WhatsApp (respeita opt-out
        e o consentimento específico do encaixe). Não commita."""
        hours = _cfg_int("CRM_WAITLIST_OFFER_HOURS", 4, 1, 24 * 30)
        offer = WaitlistOffer(
            entry_id=entry.id, source_appointment_id=source_appointment_id,
            dentist_id=dentist_id, offered_starts_at=starts_at,
            duration_min=duration_min or 30,
            procedure=procedure or entry.procedure,
            expires_at=_now() + timedelta(hours=hours),
            created_by=created_by)
        db.add(offer)
        db.flush()
        entry.status = "ofertado"
        patient = entry.patient
        dentist = db.get(User, dentist_id) if dentist_id else None
        body = (f"Olá, {patient.name.split()[0]}! Aqui é da "
                f"{app.config['CLINIC_NAME']}. Abriu um horário de "
                f"encaixe: {starts_at:%d/%m às %H:%M}"
                + (f" com {dentist.name}" if dentist else "")
                + (f" ({offer.procedure})" if offer.procedure else "")
                + f". A oferta vale até {fmt_localtime(offer.expires_at)}"
                " e é por ordem de resposta. Quer esse horário? "
                "Responda *ACEITAR ENCAIXE* para confirmar ou "
                "*RECUSAR ENCAIXE* para continuar na lista de espera. "
                "Se preferir, responda *atendente* que nossa equipe "
                "ajuda.")
        if not entry.consent_confirmed:
            offer.send_status = "bloqueada"
            offer.send_detail = ("sem confirmação de que o paciente pediu "
                                 "contato para encaixe; confirmar "
                                 "manualmente pela recepção")
        elif not normalize_phone_br(patient.phone):
            offer.send_status = "bloqueada"
            offer.send_detail = "sem telefone/WhatsApp cadastrado"
        else:
            conv = wa_get_conversation(patient.phone, patient.name)
            sender = wa_sender()
            if conv.opt_out:
                offer.send_status = "bloqueada"
                offer.send_detail = ("opt-out no WhatsApp; confirmar "
                                     "manualmente se o paciente procurar")
            elif (sender.configured and sender.needs_window
                    and not conv.in_24h_window):
                offer.send_status = "bloqueada"
                offer.send_detail = ("fora da janela de 24h da Cloud API "
                                     "sem template de encaixe; recepção "
                                     "confirma manualmente")
                wa_record_out(conv, body, {"status": "pendente",
                                           "wamid": None},
                              intent="encaixe", sent_by=created_by)
            else:
                msg = wa_send_text(conv, body, intent="encaixe",
                                   sent_by=created_by)
                offer.send_status = {"simulada": "simulada",
                                     "enviada": "enviada",
                                     "falhou": "falhou"}.get(
                                         msg.status, "enviada")
                if offer.send_status == "falhou":
                    offer.send_detail = "falha no envio pelo WhatsApp"
        audit("ofertar encaixe", "waitlist_offer", offer.id,
              details=f"paciente={patient.id} "
                      f"horario={starts_at:%Y-%m-%d %H:%M} "
                      f"envio={offer.send_status}",
              user_id=created_by)
        return offer

    def crm_on_cancellation(appt, user_id=None):
        """Consulta cancelada abre horário: oferece aos primeiros da
        lista compatíveis (limite por env). Não commita."""
        if not appt or appt.starts_at <= datetime.now():
            return []
        candidates = waitlist_candidates(appt)
        limit = _cfg_int("CRM_WAITLIST_OFFER_LIMIT", 3, 0, 20)
        offers = [crm_create_offer(
            entry, appt.starts_at, appt.duration_min, appt.dentist_id,
            procedure=appt.procedure or entry.procedure,
            source_appointment_id=appt.id, created_by=user_id)
            for entry in candidates[:limit]]
        if offers:
            audit("encaixe oferecido por cancelamento", "appointment",
                  appt.id,
                  details=f"{len(offers)} oferta(s) de "
                          f"{len(candidates)} candidato(s) compatível(is)",
                  user_id=user_id)
        return offers

    def crm_accept_offer(offer, via="manual", user_id=None):
        """Aceite (WhatsApp ou recepção): cria o agendamento e tira da
        lista. Retorna (ok, mensagem, agendamento_ou_None)."""
        crm_expire_offers()
        if offer.status != "pendente":
            return False, (f"Esta oferta já está {offer.status}; "
                           "a recepção pode oferecer outro horário."), None
        entry = offer.entry
        if offer.offered_starts_at <= datetime.now():
            offer.status = "expirada"
            if entry.status == "ofertado":
                entry.status = "aguardando"
            return False, "Esse horário já passou.", None
        ends = offer.offered_starts_at + timedelta(
            minutes=offer.duration_min or 30)
        conflict = None
        if offer.dentist_id:
            for a in db.scalars(select(Appointment).where(
                    Appointment.dentist_id == offer.dentist_id,
                    Appointment.status.notin_(["cancelado", "faltou"]),
                    Appointment.starts_at < ends,
                    Appointment.starts_at
                    >= offer.offered_starts_at - timedelta(hours=8))):
                if a.ends_at > offer.offered_starts_at:
                    conflict = a
                    break
        if conflict:
            offer.status = "cancelada"
            offer.send_detail = "horário preenchido por outro paciente"
            if entry.status == "ofertado":
                entry.status = "aguardando"
            return False, ("Esse horário acabou de ser preenchido. "
                           "Você continua na lista de espera e chamamos "
                           "no próximo encaixe."), None
        appt = Appointment(
            patient_id=entry.patient_id, dentist_id=offer.dentist_id,
            starts_at=offer.offered_starts_at,
            duration_min=offer.duration_min or 30,
            procedure=offer.procedure or entry.procedure,
            status="confirmado",
            notes=f"Encaixe da lista de espera (oferta #{offer.id}, "
                  f"aceite via {via})")
        db.add(appt)
        db.flush()
        offer.status = "aceita"
        offer.responded_at = _now()
        offer.created_appointment_id = appt.id
        entry.status = "agendado"
        # Mesmo horário oferecido a outros / outras ofertas do paciente:
        # encerram aqui, com registro.
        for other in db.scalars(select(WaitlistOffer).where(
                WaitlistOffer.status == "pendente",
                WaitlistOffer.id != offer.id)):
            same_slot = (offer.source_appointment_id
                         and other.source_appointment_id
                         == offer.source_appointment_id) or (
                             other.offered_starts_at
                             == offer.offered_starts_at
                             and other.dentist_id == offer.dentist_id)
            if same_slot or other.entry_id == entry.id:
                other.status = "cancelada"
                other.send_detail = "horário preenchido"
                if (other.entry_id != entry.id
                        and other.entry.status == "ofertado"):
                    other.entry.status = "aguardando"
        crm_mark_appointment(entry.patient_id, appt)
        audit("aceitar encaixe", "waitlist_offer", offer.id,
              details=f"via={via} agendamento={appt.id}", user_id=user_id)
        return True, (f"Encaixe confirmado para "
                      f"{appt.starts_at:%d/%m às %H:%M}. "
                      "Chegue uns 10 minutos antes, por favor."), appt

    def crm_refuse_offer(offer, via="manual", user_id=None):
        crm_expire_offers()
        if offer.status != "pendente":
            return False
        offer.status = "recusada"
        offer.responded_at = _now()
        entry = offer.entry
        others = [o for o in entry.offers
                  if o.id != offer.id and o.status == "pendente"]
        if entry.status == "ofertado" and not others:
            entry.status = "aguardando"
        audit("recusar encaixe", "waitlist_offer", offer.id,
              details=f"via={via}", user_id=user_id)
        return True

    app.extensions["crm_expire_offers"] = crm_expire_offers

    def crm_conversion(budgets):
        """Conversão: orçamento que chegou a aprovado/concluído (pelo
        histórico ou pela etapa atual, p/ legado sem histórico)."""
        ids = [b.id for b in budgets]
        converted_ids = set()
        if ids:
            converted_ids = set(db.scalars(select(
                BudgetStageEvent.budget_id).where(
                BudgetStageEvent.budget_id.in_(ids),
                BudgetStageEvent.to_stage.in_(["aprovado", "concluido"]))))
        converted = [b for b in budgets
                     if b.id in converted_ids
                     or crm_stage_of(b) in ("aprovado", "concluido")]
        return {"total": len(budgets), "converted": len(converted),
                "rate": (round(100 * len(converted) / len(budgets))
                         if budgets else 0),
                "value_total": sum(b.total_cents for b in budgets),
                "value_converted": sum(b.total_cents for b in converted)}

    # ---- telas/rotas do CRM ----
    @app.route("/crm")
    @login_required(*CRM_ROLES)
    def crm_home():
        crm_expire_offers()
        db.commit()
        segments = crm_segments()
        segment_rows = []
        for key in CRM_SEGMENTS:
            rows = segments[key]
            blocked = sum(1 for p, _d in rows
                          if crm_patient_block_reason(p))
            segment_rows.append({
                "key": key, "label": CRM_SEGMENT_LABELS[key],
                "rows": rows, "total": len(rows),
                "eligible": len(rows) - blocked, "blocked": blocked})
        campaigns = db.scalars(select(RecallCampaign).order_by(
            RecallCampaign.id.desc()).limit(30)).all()
        campaign_rows = [(c, crm_campaign_metrics(c)) for c in campaigns]
        stale = [b for b in db.scalars(select(Budget)).all()
                 if crm_is_stale(b)]
        overdue_tasks = db.scalars(select(CrmTask).where(
            CrmTask.status == "aberta",
            CrmTask.due_date.is_not(None),
            CrmTask.due_date < date.today()).order_by(
            CrmTask.due_date)).all()
        waiting = db.scalar(select(func.count(WaitlistEntry.id)).where(
            WaitlistEntry.status.in_(["aguardando", "ofertado"]))) or 0
        return render_template(
            "crm.html", segment_rows=segment_rows,
            campaign_rows=campaign_rows, stale=stale,
            overdue_tasks=overdue_tasks, waiting=waiting,
            default_message=CRM_DEFAULT_RECALL_MESSAGE,
            campaign_max=_cfg_int("CRM_CAMPAIGN_MAX", 50, 1, 10000),
            stale_days=_cfg_int("CRM_STALE_BUDGET_DAYS", 7, 0, 3650),
            recall_months=_cfg_int("CRM_RECALL_MONTHS", 6, 1, 120),
            wa_mode=wa_sender().mode)

    @app.post("/crm/campanhas")
    @login_required(*CRM_ROLES)
    def crm_campaign_new():
        segment = request.form.get("segment", "")
        message = request.form.get("message_template", "").strip()
        name = request.form.get("name", "").strip()
        if segment not in CRM_SEGMENTS:
            flash("Escolha um segmento válido.", "erro")
            return redirect(url_for("crm_home"))
        if not message:
            flash("Escreva a mensagem da campanha.", "erro")
            return redirect(url_for("crm_home"))
        # Guardrail: campanha não fecha preço nem promete diagnóstico.
        if "R$" in message:
            flash("A mensagem não pode fechar preço (R$): valor só após "
                  "avaliação. Tire o preço e tente de novo.", "erro")
            return redirect(url_for("crm_home"))
        cap = _cfg_int("CRM_CAMPAIGN_MAX", 50, 1, 10000)
        try:
            limit = int(request.form.get("send_limit") or cap)
        except ValueError:
            limit = cap
        limit = max(1, min(cap, limit))
        rows = crm_segments()[segment]
        if not rows:
            flash("Segmento vazio: ninguém para chamar agora.", "erro")
            return redirect(url_for("crm_home"))
        campaign = RecallCampaign(
            name=name or f"Recall — {CRM_SEGMENT_LABELS[segment]}",
            segment=segment, message_template=message, send_limit=limit,
            created_by=g.user.id)
        db.add(campaign)
        db.flush()
        metrics = crm_send_campaign(campaign, rows, user_id=g.user.id)
        audit("enviar campanha recall", "recall_campaign", campaign.id,
              details=f"segmento={segment} enviados={metrics['sent']} "
                      f"bloqueados={metrics['counts']['bloqueado']} "
                      f"falhas={metrics['counts']['falhou']}")
        db.commit()
        flash(f"Campanha registrada: {metrics['sent']} enviada(s)"
              + (" (simulada, sem credencial WhatsApp)"
                 if metrics["counts"]["simulado"] else "")
              + f", {metrics['counts']['bloqueado']} bloqueada(s) "
                "(sem consentimento/opt-out/janela), "
              f"{metrics['counts']['falhou']} falha(s).", "ok")
        return redirect(url_for("crm_campaign_detail", cid=campaign.id))

    @app.route("/crm/campanhas/<int:cid>")
    @login_required(*CRM_ROLES)
    def crm_campaign_detail(cid):
        campaign = db.get(RecallCampaign, cid) or abort(404)
        return render_template(
            "crm_campanha.html", campaign=campaign,
            metrics=crm_campaign_metrics(campaign),
            segment_label=CRM_SEGMENT_LABELS.get(campaign.segment,
                                                 campaign.segment))

    @app.post("/crm/campanhas/<int:cid>/destinatario/<int:rid>/status")
    @login_required(*CRM_ROLES)
    def crm_recipient_status(cid, rid):
        rec = db.get(RecallRecipient, rid) or abort(404)
        if rec.campaign_id != cid:
            abort(404)
        status = request.form.get("status", "")
        if status in ("respondeu", "agendou", "converteu"):
            rec.status = status
            if status == "respondeu" and not rec.responded_at:
                rec.responded_at = _now()
            if status == "converteu" and not rec.converted_at:
                rec.converted_at = _now()
            audit(f"recall destinatário {status}", "recall_recipient",
                  rec.id)
            db.commit()
            flash("Registro do paciente atualizado.", "ok")
        return redirect(url_for("crm_campaign_detail", cid=cid))

    @app.route("/crm/funil")
    @login_required(*CRM_FUNIL_ROLES)
    def crm_funil():
        crm_expire_offers()
        db.commit()
        budgets = db.scalars(select(Budget).order_by(
            Budget.created_at.desc())).all()
        if g.user.role == "dentista":
            budgets = [b for b in budgets if b.dentist_id == g.user.id]
        columns = []
        for stage in CRM_STAGES:
            items = [b for b in budgets if crm_stage_of(b) == stage]
            columns.append({
                "stage": stage, "label": CRM_STAGE_LABELS[stage],
                "budgets": items,
                "total_cents": sum(b.total_cents for b in items)})
        # Conversão por período (padrão: últimos 90 dias) / dentista /
        # origem, respeitando o escopo do dentista.
        def _parse_day(name, fallback):
            try:
                return date.fromisoformat(request.args.get(name, ""))
            except ValueError:
                return fallback
        end_day = _parse_day("ate", date.today())
        start_day = _parse_day("de", end_day - timedelta(days=90))
        period = [b for b in budgets
                  if start_day <= b.created_at.date() <= end_day]
        dentists = db.scalars(select(User).where(
            User.active, User.role.in_(["dentista", "admin"])).order_by(
            User.name)).all()
        by_dentist = []
        for d in dentists:
            own = [b for b in period if b.dentist_id == d.id]
            if own:
                by_dentist.append((d.name, crm_conversion(own)))
        no_dentist = [b for b in period if not b.dentist_id]
        if no_dentist:
            by_dentist.append(("(sem dentista)", crm_conversion(no_dentist)))
        by_origin = []
        for origin in CRM_ORIGINS:
            own = [b for b in period if (b.origin or "balcao") == origin]
            if own:
                by_origin.append((CRM_ORIGIN_LABELS[origin],
                                  crm_conversion(own)))
        tasks_stmt = select(CrmTask).where(
            CrmTask.status == "aberta").order_by(
            CrmTask.due_date.is_(None), CrmTask.due_date, CrmTask.id)
        tasks = db.scalars(tasks_stmt).all()
        if g.user.role == "dentista":
            own_budget_ids = {b.id for b in budgets}
            tasks = [t for t in tasks if t.assigned_to == g.user.id
                     or t.budget_id in own_budget_ids]
        stale = [b for b in budgets if crm_is_stale(b)]
        staff = db.scalars(select(User).where(User.active).order_by(
            User.name)).all()
        # Oportunidades nascidas no WhatsApp (incremento anterior)
        # entram no funil como pré-orçamento: recepção avalia, cria o
        # orçamento com origem whatsapp e ele segue nas etapas acima.
        opportunities = []
        if g.user.role in CRM_ROLES:
            opportunities = db.scalars(select(WaOpportunity).where(
                WaOpportunity.status.notin_(["aprovado", "perdido"]))
                .order_by(WaOpportunity.follow_up_date.is_(None),
                          WaOpportunity.follow_up_date,
                          WaOpportunity.id.desc())).all()
        return render_template(
            "crm_funil.html", columns=columns, stages=CRM_STAGES,
            opportunities=opportunities,
            stage_labels=CRM_STAGE_LABELS,
            lost_reasons=CRM_LOST_REASONS,
            lost_reason_labels=CRM_LOST_REASON_LABELS,
            days_in_stage=crm_days_in_stage, is_stale=crm_is_stale,
            stale=stale, stale_days=_cfg_int(
                "CRM_STALE_BUDGET_DAYS", 7, 0, 3650),
            conversion=crm_conversion(period), by_dentist=by_dentist,
            by_origin=by_origin, start_day=start_day, end_day=end_day,
            tasks=tasks, staff=staff, budgets=budgets,
            can_operate=g.user.role in CRM_ROLES)

    @app.post("/crm/orcamentos/<int:bid>/etapa")
    @login_required(*CRM_ROLES)
    def crm_budget_stage(bid):
        budget = db.get(Budget, bid) or abort(404)
        stage = request.form.get("stage", "")
        if stage not in CRM_STAGES:
            flash("Etapa inválida.", "erro")
            return redirect(local_path(request.form.get("back"))
                            or url_for("crm_funil"))
        lost_reason = request.form.get("lost_reason", "")
        if stage == "perdido" and lost_reason not in CRM_LOST_REASONS:
            flash("Informe o motivo da perda para mover para Perdido.",
                  "erro")
            return redirect(local_path(request.form.get("back"))
                            or url_for("crm_funil"))
        changed = crm_set_stage(
            budget, stage, user_id=g.user.id, lost_reason=lost_reason,
            lost_reason_text=request.form.get("lost_reason_text", ""))
        audit(f"funil orçamento {stage}", "budget", budget.id,
              details=(f"motivo={budget.lost_reason}"
                       if stage == "perdido" else ""))
        db.commit()
        flash(f"Orçamento #{budget.id} em "
              f"{CRM_STAGE_LABELS[stage]}"
              + ("." if changed else " (já estava nessa etapa)."), "ok")
        return redirect(local_path(request.form.get("back"))
                        or url_for("crm_funil"))

    @app.post("/crm/orcamentos/<int:bid>/dados")
    @login_required(*CRM_ROLES)
    def crm_budget_data(bid):
        budget = db.get(Budget, bid) or abort(404)
        raw_dentist = request.form.get("dentist_id", "")
        if raw_dentist:
            dentist = db.get(User, int(raw_dentist)) \
                if raw_dentist.isdigit() else None
            budget.dentist_id = dentist.id if dentist else None
        else:
            budget.dentist_id = None
        origin = request.form.get("origin", "")
        if origin in CRM_ORIGINS:
            budget.origin = origin
        audit("crm dados orçamento", "budget", budget.id,
              details=f"dentista={budget.dentist_id} "
                      f"origem={budget.origin}")
        db.commit()
        flash("Dentista/origem do orçamento atualizados.", "ok")
        return redirect(local_path(request.form.get("back"))
                        or url_for("budget_detail", bid=bid))

    @app.post("/crm/tarefas")
    @login_required(*CRM_ROLES)
    def crm_task_new():
        title = request.form.get("title", "").strip()
        if not title:
            flash("Descreva a tarefa/follow-up.", "erro")
            return redirect(local_path(request.form.get("back"))
                            or url_for("crm_funil"))
        def _opt_id(name, model):
            raw = request.form.get(name, "")
            if raw.isdigit():
                obj = db.get(model, int(raw))
                return obj.id if obj else None
            return None
        budget_id = _opt_id("budget_id", Budget)
        patient_id = _opt_id("patient_id", Patient)
        if budget_id and not patient_id:
            patient_id = db.get(Budget, budget_id).patient_id
        try:
            due = date.fromisoformat(request.form.get("due_date", ""))
        except ValueError:
            due = None
        task = CrmTask(title=title[:200], budget_id=budget_id,
                       patient_id=patient_id,
                       assigned_to=_opt_id("assigned_to", User),
                       due_date=due, notes=request.form.get(
                           "notes", "").strip(),
                       created_by=g.user.id)
        db.add(task)
        db.flush()
        audit("criar tarefa crm", "crm_task", task.id)
        db.commit()
        flash("Tarefa registrada.", "ok")
        return redirect(local_path(request.form.get("back"))
                        or url_for("crm_funil"))

    @app.post("/crm/tarefas/<int:tid>/<acao>")
    @login_required(*CRM_ROLES)
    def crm_task_action(tid, acao):
        task = db.get(CrmTask, tid) or abort(404)
        if acao == "concluir":
            task.status = "concluida"
            task.completed_at = _now()
        elif acao == "cancelar":
            task.status = "cancelada"
        else:
            abort(404)
        audit(f"tarefa crm {task.status}", "crm_task", task.id)
        db.commit()
        flash("Tarefa atualizada.", "ok")
        return redirect(local_path(request.form.get("back"))
                        or url_for("crm_funil"))

    @app.route("/crm/lista-espera")
    @login_required(*CRM_ROLES)
    def crm_waitlist():
        expired = crm_expire_offers()
        db.commit()
        entries = db.scalars(select(WaitlistEntry).order_by(
            WaitlistEntry.status, WaitlistEntry.created_at.desc())).all()
        offers = db.scalars(select(WaitlistOffer).order_by(
            WaitlistOffer.id.desc()).limit(50)).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        dentists = db.scalars(select(User).where(
            User.active, User.role.in_(["dentista", "admin"])).order_by(
            User.name)).all()
        return render_template(
            "crm_lista_espera.html", entries=entries, offers=offers,
            patients=patients_all, dentists=dentists,
            priorities=WAITLIST_PRIORITIES, periods=WAITLIST_PERIODS,
            expired=expired,
            offer_hours=_cfg_int("CRM_WAITLIST_OFFER_HOURS", 4, 1, 720))

    @app.post("/crm/lista-espera/nova")
    @login_required(*CRM_ROLES)
    def crm_waitlist_new():
        patient_id = request.form.get("patient_id", "")
        patient = db.get(Patient, int(patient_id)) \
            if patient_id.isdigit() else None
        if not patient:
            flash("Selecione o paciente.", "erro")
            return redirect(url_for("crm_waitlist"))
        dentist_id = request.form.get("dentist_id", "")
        dentist = db.get(User, int(dentist_id)) \
            if dentist_id.isdigit() else None
        def _opt_dt(name, end_of_day=False):
            raw = request.form.get(name, "")
            try:
                value = datetime.fromisoformat(raw)
            except ValueError:
                return None
            if end_of_day and "T" not in raw:
                value = value.replace(hour=23, minute=59)
            return value
        priority = request.form.get("priority", "normal")
        period = request.form.get("preferred_period", "qualquer")
        entry = WaitlistEntry(
            patient_id=patient.id,
            dentist_id=dentist.id if dentist else None,
            procedure=request.form.get("procedure", "").strip(),
            window_start=_opt_dt("window_start"),
            window_end=_opt_dt("window_end", end_of_day=True),
            preferred_period=period if period in WAITLIST_PERIODS
            else "qualquer",
            priority=priority if priority in WAITLIST_PRIORITIES
            else "normal",
            consent_confirmed=request.form.get("consent_confirmed") == "1",
            notes=request.form.get("notes", "").strip(),
            created_by=g.user.id)
        db.add(entry)
        db.flush()
        audit("entrar lista de espera", "waitlist_entry", entry.id)
        db.commit()
        flash(f"{patient.name} entrou na lista de espera.", "ok")
        return redirect(url_for("crm_waitlist"))

    @app.post("/crm/lista-espera/<int:eid>/cancelar")
    @login_required(*CRM_ROLES)
    def crm_waitlist_cancel(eid):
        entry = db.get(WaitlistEntry, eid) or abort(404)
        entry.status = "cancelado"
        for offer in entry.offers:
            if offer.status == "pendente":
                offer.status = "cancelada"
        audit("sair lista de espera", "waitlist_entry", entry.id)
        db.commit()
        flash("Paciente retirado da lista de espera.", "ok")
        return redirect(url_for("crm_waitlist"))

    @app.post("/crm/lista-espera/<int:eid>/ofertar")
    @login_required(*CRM_ROLES)
    def crm_waitlist_offer(eid):
        entry = db.get(WaitlistEntry, eid) or abort(404)
        if entry.status not in ("aguardando", "ofertado"):
            flash("Paciente não está aguardando encaixe.", "erro")
            return redirect(url_for("crm_waitlist"))
        try:
            starts = datetime.fromisoformat(request.form["starts_at"])
            duration = max(5, min(480, int(
                request.form.get("duration_min", 30))))
        except (KeyError, ValueError):
            flash("Informe o horário do encaixe.", "erro")
            return redirect(url_for("crm_waitlist"))
        dentist_id = request.form.get("dentist_id", "")
        dentist = db.get(User, int(dentist_id)) \
            if dentist_id.isdigit() else None
        offer = crm_create_offer(
            entry, starts, duration,
            dentist.id if dentist else entry.dentist_id,
            procedure=request.form.get("procedure", "").strip()
            or entry.procedure, created_by=g.user.id)
        db.commit()
        flash(f"Oferta de encaixe criada (envio: {offer.send_status}"
              + (f" — {offer.send_detail}" if offer.send_detail else "")
              + ").", "ok")
        return redirect(url_for("crm_waitlist"))

    @app.post("/crm/ofertas/<int:oid>/<acao>")
    @login_required(*CRM_ROLES)
    def crm_offer_action(oid, acao):
        offer = db.get(WaitlistOffer, oid) or abort(404)
        if acao == "aceitar":
            ok, message, _appt = crm_accept_offer(
                offer, via="recepção (manual)", user_id=g.user.id)
            db.commit()
            flash(message, "ok" if ok else "erro")
        elif acao == "recusar":
            ok = crm_refuse_offer(offer, via="recepção (manual)",
                                  user_id=g.user.id)
            db.commit()
            flash("Oferta recusada; paciente segue na lista."
                  if ok else "Oferta já encerrada.", "ok" if ok else "erro")
        else:
            abort(404)
        return redirect(url_for("crm_waitlist"))

    # ---------------- WhatsApp (Cloud API oficial) ----------------
    WA_ROLES = ("admin", "recepcao", "dentista")

    def wa_sender():
        return app.extensions["whatsapp_sender"]

    def wa_find_patient(phone):
        for p in db.scalars(select(Patient).where(Patient.active)):
            if p.phone and phones_match(p.phone, phone):
                return p
        return None

    def wa_get_conversation(phone, contact_name=""):
        phone = normalize_phone_br(phone)
        conv = db.scalar(select(WaConversation).where(
            WaConversation.phone == phone))
        if not conv:
            patient = wa_find_patient(phone)
            conv = WaConversation(phone=phone, contact_name=contact_name,
                                  patient_id=patient.id if patient else None)
            db.add(conv)
            db.flush()
        elif contact_name and not conv.contact_name:
            conv.contact_name = contact_name
        if not conv.patient_id:
            patient = wa_find_patient(phone)
            if patient:
                conv.patient_id = patient.id
        return conv

    def wa_record_out(conv, body, result, kind="text", intent="",
                      appointment_id=None, sent_by=None):
        msg = WaMessage(conversation_id=conv.id, direction="out",
                        wamid=result.get("wamid"), kind=kind, body=body,
                        intent=intent, status=result.get("status", "simulada"),
                        appointment_id=appointment_id, sent_by=sent_by)
        db.add(msg)
        conv.last_message_at = _now()
        return msg

    def wa_send_text(conv, body, intent="", appointment_id=None, sent_by=None):
        try:
            result = wa_sender().send_text(conv.phone, body)
        except Exception as exc:  # Graph API fora do ar etc.: registra e segue
            result = {"status": "falhou", "wamid": None}
            app.logger.warning("WhatsApp envio falhou: %s", exc)
        return wa_record_out(conv, body, result, intent=intent,
                             appointment_id=appointment_id, sent_by=sent_by)

    def wa_upsert_demand(conv, category, priority, summary,
                         appointment_id=None, force_new=False):
        demand = None if force_new else conv.open_demand
        if demand:
            # urgência e cancelamento sempre elevam a demanda existente
            if priority == "urgente" or demand.category == "outro":
                demand.category = category
            rank = {"normal": 0, "alta": 1, "urgente": 2}
            if rank[priority] > rank[demand.priority]:
                demand.priority = priority
            demand.summary = summary or demand.summary
            if appointment_id:
                demand.appointment_id = appointment_id
            if demand.status == "aguardando_paciente":
                demand.status = "em_atendimento"
        else:
            demand = WaDemand(conversation_id=conv.id,
                              patient_id=conv.patient_id, category=category,
                              priority=priority, summary=summary,
                              appointment_id=appointment_id)
            db.add(demand)
            db.flush()
        demand.updated_at = _now()
        return demand

    def wa_next_appointment(conv, appointment_id=None):
        if appointment_id:
            a = db.get(Appointment, appointment_id)
            if a and conv.patient_id and a.patient_id == conv.patient_id:
                return a
            # Conversa sem paciente vinculado: só vale se o telefone da
            # conversa for o do paciente da consulta (o id do botão sozinho
            # não prova quem está respondendo).
            if (a and not conv.patient_id and a.patient
                    and phones_match(a.patient.phone, conv.phone)):
                return a
            return None
        if not conv.patient_id:
            return None
        # starts_at é hora local (digitada na agenda); _now() é UTC.
        return db.scalar(select(Appointment).where(
            Appointment.patient_id == conv.patient_id,
            Appointment.starts_at >= datetime.now() - timedelta(hours=2),
            Appointment.status.in_(["agendado", "confirmado"])).order_by(
            Appointment.starts_at))

    def wa_first_name(conv):
        name = conv.display_name or ""
        return name.split()[0] if name and not name[0].isdigit() else ""

    def wa_free_slots_hint():
        """Horários livres básicos: próximos dias úteis, manhã/tarde."""
        hints, day = [], date.today() + timedelta(days=1)
        while len(hints) < 3 and day < date.today() + timedelta(days=10):
            if day.weekday() < 5:
                for hour in (9, 14):
                    start = datetime.combine(day, datetime.min.time()).replace(
                        hour=hour)
                    busy = db.scalar(select(func.count(Appointment.id)).where(
                        Appointment.starts_at >= start,
                        Appointment.starts_at < start + timedelta(minutes=30),
                        Appointment.status.notin_(["cancelado", "faltou"])))
                    if not busy:
                        hints.append(start.strftime("%d/%m às %Hh"))
                        break
            day += timedelta(days=1)
        return hints

    def wa_auto_reply(conv, intent, text, appointment_id=None):
        """Motor de interação natural (regras pt-BR, com guardrails).

        Retorna o texto de resposta ou None para não responder (humano no
        comando). Nunca dá diagnóstico/orientação clínica, nunca fecha preço
        sem avaliação, sempre oferece atendimento humano.
        """
        clinic = app.config["CLINIC_NAME"]
        nome = wa_first_name(conv)
        ola = f"Olá{', ' + nome if nome else ''}! "
        humano = " Se preferir, responda *atendente* que chamo nossa equipe."

        if intent == "opt_out":
            return ("Pronto, você não receberá mais mensagens automáticas "
                    f"da {clinic}. Se precisar, é só chamar por aqui.")
        if intent == "urgencia":
            return (ola + "Sinto muito que você esteja com dor. Já avisei "
                    "nossa equipe com prioridade e uma pessoa vai te "
                    "responder por aqui o quanto antes para encaixar um "
                    "atendimento. Se houver inchaço aumentando rápido, "
                    "febre, sangramento que não para ou dificuldade para "
                    "respirar/engolir, procure atendimento de urgência "
                    "imediatamente (SAMU 192).")
        if intent == "humano":
            return (ola + "Claro! Já chamei nossa equipe — uma pessoa "
                    "continua a conversa por aqui em instantes.")
        if intent == "confirmar":
            a = wa_next_appointment(conv, appointment_id)
            if a:
                a.status = "confirmado"
                return (f"Perfeito, presença confirmada para "
                        f"{a.starts_at:%d/%m às %H:%M} com {a.dentist.name}. "
                        "Chegue uns 10 minutos antes, por favor. Até lá!")
            return (ola + "Não encontrei uma consulta próxima no seu nome. "
                    "Me passa seu nome completo que a recepção confere?" + humano)
        if intent == "cancelar":
            a = wa_next_appointment(conv, appointment_id)
            if a:
                was = a.status
                a.status = "cancelado"
                if was != "cancelado":
                    # Horário abriu: oferece encaixe à lista de espera.
                    crm_on_cancellation(a)
                return (f"Consulta de {a.starts_at:%d/%m às %H:%M} cancelada, "
                        "sem problema. Quando quiser remarcar, é só me "
                        "chamar por aqui que a gente encontra um horário.")
            return (ola + "Não encontrei uma consulta próxima para cancelar. "
                    "Me confirma seu nome completo?" + humano)
        if intent == "remarcar":
            a = wa_next_appointment(conv, appointment_id)
            base = (f"Sua consulta está em {a.starts_at:%d/%m às %H:%M}. "
                    if a else "")
            hints = wa_free_slots_hint()
            sug = ("Tenho estes horários livres: " + ", ".join(hints) + ". "
                   if hints else "")
            return (ola + base + sug + "Qual dia e período funcionam melhor "
                    "para você? A recepção confirma a troca por aqui." + humano)
        if intent == "preco":
            return (ola + "Consigo te ajudar com isso. O valor fechado "
                    "depende de uma avaliação (cada caso é um caso), então "
                    "não passo preço fechado por mensagem para não te "
                    "passar um número errado. Me conta: qual tratamento "
                    "você procura? Já deixo registrado e a equipe te "
                    "responde com os próximos passos e a avaliação." + humano)
        if intent == "convenio":
            insurers = app.config["CLINIC_INSURERS"]
            if insurers:
                return (ola + f"Trabalhamos com: {insurers}. Me diz qual é "
                        "o seu convênio e o que você precisa que confiro "
                        "a cobertura do procedimento." + humano)
            return (ola + "Atendemos particular e convênio. Me diz qual é "
                    "o seu convênio que a recepção confirma a cobertura "
                    "para o que você precisa." + humano)
        if intent == "agendar":
            a = wa_next_appointment(conv)
            if a:
                return (ola + f"Você já tem consulta em "
                        f"{a.starts_at:%d/%m às %H:%M} com {a.dentist.name}. "
                        "Quer manter, remarcar ou agendar outra coisa?")
            hints = wa_free_slots_hint()
            sug = ("Horários livres nos próximos dias: " + ", ".join(hints)
                   + ". " if hints else "")
            return (ola + "Claro! " + sug + "Me conta o que você precisa "
                    "(avaliação, limpeza, dor, outro) e qual período "
                    "prefere, que a recepção fecha o agendamento." + humano)
        if intent == "endereco_horario":
            parts = []
            if app.config["CLINIC_ADDRESS"]:
                parts.append(f"Estamos em {app.config['CLINIC_ADDRESS']}.")
            if app.config["CLINIC_HOURS"]:
                parts.append(f"Funcionamos {app.config['CLINIC_HOURS']}.")
            if parts:
                return ola + " ".join(parts) + humano
            return (ola + "Já confirmo endereço e horários com a recepção "
                    "para te passar certinho." + humano)
        if intent == "saudacao":
            a = wa_next_appointment(conv)
            extra = (f" Você tem consulta em {a.starts_at:%d/%m às %H:%M} — "
                     "quer confirmar?" if a else "")
            return (ola + f"Aqui é da {clinic}. Posso ajudar a agendar, "
                    "confirmar consulta, tirar dúvida de convênio ou "
                    "registrar um orçamento." + extra + humano)
        return (ola + "Recebi sua mensagem e já deixei registrada para a "
                "equipe. Para eu te ajudar mais rápido: é sobre agendar, "
                "confirmar consulta, orçamento, convênio ou dor/urgência?"
                + humano)

    def wa_process_inbound(conv, text, button_id="", wamid=None,
                           kind="text"):
        """Registra mensagem recebida, tria e responde. Retorna a mensagem
        ou None se for duplicada (idempotência por wamid)."""
        if wamid and db.scalar(select(WaMessage).where(
                WaMessage.wamid == wamid)):
            return None
        intent, appointment_id = classify_intent(text, button_id)
        msg = WaMessage(conversation_id=conv.id, direction="in", wamid=wamid,
                        kind=kind, body=text, intent=intent,
                        status="recebida", appointment_id=appointment_id)
        db.add(msg)
        conv.last_inbound_at = _now()
        conv.last_message_at = _now()
        db.flush()

        category, priority = INTENTS.get(intent, ("outro", "normal"))
        summary = (text or kind)[:280]
        demand = wa_upsert_demand(conv, category, priority, summary,
                                  appointment_id=appointment_id)

        if intent == "opt_out":
            conv.opt_out = True
            demand.status = "resolvida"
        if intent in ("urgencia", "humano"):
            conv.automation_paused = True  # humano assume a conversa
        if intent == "preco":
            open_opp = [o for o in conv.opportunities
                        if o.status not in ("aprovado", "perdido")]
            if not open_opp:
                db.add(WaOpportunity(conversation_id=conv.id,
                                     patient_id=conv.patient_id,
                                     interest=summary,
                                     status="aguardando_avaliacao"))

        if intent != "opt_out":
            crm_mark_response(conv.patient_id)
        # Com humano no comando, automação só age em confirmação/cancelamento/
        # opt-out e ack de urgência; o resto fica para a equipe responder.
        if conv.opt_out and intent != "opt_out":
            db.commit()
            return msg
        # Resposta a oferta de encaixe da lista de espera: transacional,
        # vale mesmo com automação pausada (foi a clínica que ofereceu).
        plain = _strip_accents((text or "").strip().lower())
        bid = (button_id or "").strip().lower()
        encaixe = None
        if bid.startswith("encaixe_aceitar") or re.search(
                r"\b(aceitar|aceito|quero)\b[^.]*\bencaixe\b", plain):
            encaixe = "aceitar"
        elif bid.startswith("encaixe_recusar") or re.search(
                r"\b(recusar|recuso|nao quero)\b[^.]*\bencaixe\b", plain):
            encaixe = "recusar"
        if encaixe and conv.patient_id:
            crm_expire_offers()
            offer = db.scalar(select(WaitlistOffer).join(
                WaitlistEntry).where(
                WaitlistEntry.patient_id == conv.patient_id,
                WaitlistOffer.status == "pendente").order_by(
                WaitlistOffer.id.desc()))
            if offer:
                if encaixe == "aceitar":
                    ok, message, _appt = crm_accept_offer(
                        offer, via="whatsapp")
                    reply = (message if ok else
                             "Obrigado pela resposta! " + message)
                else:
                    crm_refuse_offer(offer, via="whatsapp")
                    reply = ("Sem problema, você continua na lista de "
                             "espera e chamamos quando abrir outro "
                             "horário. Se preferir, responda *atendente*.")
                wa_send_text(conv, reply, intent="encaixe")
                db.commit()
                return msg
        paused = conv.automation_paused and intent not in (
            "confirmar", "cancelar", "opt_out", "urgencia", "humano")
        if paused:
            db.commit()
            return msg

        reply = llm_reply(text, {"intent": intent, "clinic":
                                 app.config["CLINIC_NAME"]})
        if not reply:
            reply = wa_auto_reply(conv, intent, text, appointment_id)
        if intent == "cancelar":
            a = wa_next_appointment(conv, appointment_id)
            # a já foi cancelado em wa_auto_reply; demanda para a recepção
            wa_upsert_demand(conv, "agendamento", "alta",
                             "Paciente cancelou pelo WhatsApp: " + summary,
                             appointment_id=a.id if a else appointment_id,
                             force_new=False)
        if reply:
            wa_send_text(conv, reply, intent=intent,
                         appointment_id=appointment_id)
        db.commit()
        return msg

    def wa_send_confirmation(appt, sent_by=None):
        """Envia confirmação de presença. Retorna (ok, mensagem)."""
        patient = appt.patient
        phone = normalize_phone_br(patient.phone)
        if not phone:
            return False, "Paciente sem telefone/WhatsApp cadastrado."
        if not patient.consent_contact:
            return False, ("Paciente sem consentimento de contato registrado; "
                           "confirme o consentimento antes de enviar.")
        conv = wa_get_conversation(phone, patient.name)
        if conv.opt_out:
            db.commit()
            return False, "Paciente pediu para não receber mensagens (opt-out)."
        when = appt.starts_at.strftime("%d/%m/%Y às %H:%M")
        body = (f"Olá, {patient.name.split()[0]}! Aqui é da "
                f"{app.config['CLINIC_NAME']}. Sua consulta está agendada "
                f"para {when} com {appt.dentist.name}"
                + (f" ({appt.procedure})" if appt.procedure else "")
                + ". Você confirma presença?")
        sender = wa_sender()
        try:
            if (conv.in_24h_window or not sender.configured
                    or not sender.needs_window):
                result = sender.send_buttons(conv.phone, body, [
                    (f"confirmar:{appt.id}", "Confirmar"),
                    (f"remarcar:{appt.id}", "Remarcar"),
                    (f"cancelar:{appt.id}", "Cancelar")])
                kind = "interactive"
            elif app.config["WHATSAPP_TEMPLATE_CONFIRMATION"]:
                result = sender.send_template(
                    conv.phone, app.config["WHATSAPP_TEMPLATE_CONFIRMATION"],
                    app.config["WHATSAPP_TEMPLATE_LANG"],
                    [patient.name.split()[0], when, appt.dentist.name])
                kind = "template"
            else:
                wa_record_out(conv, body, {"status": "pendente", "wamid": None},
                              kind="template", intent="confirmar",
                              appointment_id=appt.id, sent_by=sent_by)
                db.commit()
                return False, ("Fora da janela de 24h e sem template de "
                               "confirmação configurado "
                               "(WHATSAPP_TEMPLATE_CONFIRMATION). Mensagem "
                               "registrada como pendente.")
        except Exception as exc:
            app.logger.warning("WhatsApp confirmação falhou: %s", exc)
            wa_record_out(conv, body, {"status": "falhou", "wamid": None},
                          kind="interactive", intent="confirmar",
                          appointment_id=appt.id, sent_by=sent_by)
            db.commit()
            return False, f"Falha no envio pelo WhatsApp: {exc}"
        wa_record_out(conv, body, result, kind=kind, intent="confirmar",
                      appointment_id=appt.id, sent_by=sent_by)
        appt.confirmation_sent_at = _now()
        appt.confirmation_channel = "whatsapp"
        db.commit()
        modo = " (simulado, sem credenciais Meta)" \
            if result["status"] == "simulada" else ""
        return True, f"Confirmação enviada por WhatsApp{modo}."

    def wa_send_pending_confirmations(hours_ahead=48):
        """Rotina chamável: confirma consultas próximas ainda não confirmadas."""
        now = _now()
        local = datetime.now()  # starts_at é hora local; confirmation_sent_at é UTC
        appts = db.scalars(select(Appointment).where(
            Appointment.starts_at >= local,
            Appointment.starts_at <= local + timedelta(hours=hours_ahead),
            Appointment.status == "agendado")).all()
        sent = skipped = 0
        for a in appts:
            if (a.confirmation_sent_at and
                    now - a.confirmation_sent_at < timedelta(hours=20)):
                skipped += 1
                continue
            ok, _msg = wa_send_confirmation(a)
            sent += 1 if ok else 0
            skipped += 0 if ok else 1
        return sent, skipped

    app.extensions["wa_send_pending_confirmations"] = \
        wa_send_pending_confirmations

    # ---- webhook oficial ----
    @app.route("/webhooks/whatsapp", methods=["GET"])
    def whatsapp_webhook_verify():
        token = app.config["WHATSAPP_VERIFY_TOKEN"]
        if (request.args.get("hub.mode") == "subscribe" and token and
                secrets.compare_digest(
                    request.args.get("hub.verify_token", ""), token)):
            return request.args.get("hub.challenge", ""), 200
        abort(403)

    @app.route("/webhooks/whatsapp", methods=["POST"])
    def whatsapp_webhook():
        secret = app.config["WHATSAPP_APP_SECRET"]
        raw = request.get_data(cache=True) or b""
        # Sem App Secret não há como saber se veio da Meta: recusa tudo.
        # (Antes aceitava sem conferir, e qualquer um na internet podia
        # mandar um "botão" cancelar:<id> e cancelar consultas.)
        if not secret:
            abort(503, "Webhook do WhatsApp desligado: falta WHATSAPP_APP_SECRET.")
        expected = "sha256=" + hmac.new(
            secret.encode(), raw, hashlib.sha256).hexdigest()
        if not secrets.compare_digest(
                request.headers.get("X-Hub-Signature-256", ""), expected):
            abort(403)
        payload = request.get_json(silent=True) or {}
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                contacts = {c.get("wa_id"): (c.get("profile") or {}).get(
                    "name", "") for c in value.get("contacts", [])}
                for st in value.get("statuses", []):
                    msg = db.scalar(select(WaMessage).where(
                        WaMessage.wamid == st.get("id")))
                    if msg:
                        status_map = {"sent": "enviada", "delivered": "entregue",
                                      "read": "lida", "failed": "falhou"}
                        msg.status = status_map.get(st.get("status"),
                                                    msg.status)
                for m in value.get("messages", []):
                    phone = m.get("from", "")
                    kind = m.get("type", "text")
                    text, button_id = "", ""
                    if kind == "text":
                        text = (m.get("text") or {}).get("body", "")
                    elif kind == "button":
                        btn = m.get("button") or {}
                        text = btn.get("text", "")
                        button_id = btn.get("payload", "")
                    elif kind == "interactive":
                        inter = m.get("interactive") or {}
                        reply = (inter.get("button_reply") or
                                 inter.get("list_reply") or {})
                        text = reply.get("title", "")
                        button_id = reply.get("id", "")
                    else:
                        text = f"[{kind} recebido — ver no WhatsApp Business]"
                    conv = wa_get_conversation(phone, contacts.get(phone, ""))
                    wa_process_inbound(conv, text, button_id=button_id,
                                       wamid=m.get("id"), kind=kind)
        db.commit()
        return {"status": "ok"}

    # ---- caixa de entrada / triagem ----
    @app.route("/whatsapp")
    @login_required(*WA_ROLES)
    def whatsapp_inbox():
        q = request.args.get("q", "").strip()
        category = request.args.get("categoria", "")
        convs = db.scalars(select(WaConversation).order_by(
            WaConversation.last_message_at.desc().nullslast(),
            WaConversation.id.desc()).limit(200)).all()
        if q:
            ql = q.lower()
            convs = [c for c in convs if ql in c.display_name.lower()
                     or q in c.phone]
        if category:
            convs = [c for c in convs if c.open_demand and
                     c.open_demand.category == category]
        return render_template("whatsapp.html", convs=convs, q=q,
                               category=category,
                               sender_configured=wa_sender().configured,
                               wa_mode=wa_sender().mode)

    @app.route("/whatsapp/<int:cid>")
    @login_required(*WA_ROLES)
    def whatsapp_detail(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        dentists = db.scalars(select(User).where(
            User.active, User.role.in_(["dentista", "admin"])).order_by(
            User.name)).all()
        staff = db.scalars(select(User).where(User.active).order_by(
            User.name)).all()
        return render_template(
            "whatsapp_detail.html", conv=conv, dentists=dentists, staff=staff,
            demand_status=DEMAND_STATUS, opp_status=OPPORTUNITY_STATUS,
            sender_configured=wa_sender().configured,
            wa_mode=wa_sender().mode)

    @app.post("/whatsapp/<int:cid>/responder")
    @login_required(*WA_ROLES)
    def whatsapp_reply(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        body = request.form.get("body", "").strip()
        if not body:
            flash("Escreva a mensagem.", "erro")
        elif conv.opt_out:
            flash("Paciente em opt-out: não envie mensagens.", "erro")
        elif (wa_sender().configured and wa_sender().needs_window
              and not conv.in_24h_window):
            flash("Fora da janela de 24h: a Meta só aceita template "
                  "aprovado. Aguarde o paciente chamar ou use um template "
                  "de confirmação pela agenda.", "erro")
        else:
            wa_send_text(conv, body, intent="humano", sent_by=g.user.id)
            audit("responder whatsapp", "wa_conversation", conv.id)
            if conv.open_demand:
                conv.open_demand.status = "em_atendimento"
                conv.open_demand.assigned_to = g.user.id
            db.commit()
            flash("Mensagem registrada" +
                  ("." if wa_sender().configured
                   else " (simulada, sem credenciais Meta)."), "ok")
        return redirect(url_for("whatsapp_detail", cid=cid))

    @app.post("/whatsapp/<int:cid>/triagem")
    @login_required(*WA_ROLES)
    def whatsapp_triage(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        demand = conv.open_demand or wa_upsert_demand(
            conv, "outro", "normal", "Demanda aberta manualmente")
        if request.form.get("category") in CATEGORY_LABELS:
            demand.category = request.form["category"]
        if request.form.get("status") in DEMAND_STATUS:
            demand.status = request.form["status"]
        if request.form.get("priority") in ("normal", "alta", "urgente"):
            demand.priority = request.form["priority"]
        assigned = request.form.get("assigned_to", "")
        demand.assigned_to = int(assigned) if assigned.isdigit() else None
        if request.form.get("summary", "").strip():
            demand.summary = request.form["summary"].strip()
        demand.updated_at = _now()
        audit("triagem whatsapp", "wa_demand", demand.id)
        db.commit()
        flash("Triagem atualizada.", "ok")
        return redirect(url_for("whatsapp_detail", cid=cid))

    @app.post("/whatsapp/<int:cid>/automacao")
    @login_required(*WA_ROLES)
    def whatsapp_automation(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        conv.automation_paused = request.form.get("paused") == "1"
        audit("automação whatsapp", "wa_conversation", conv.id,
              details="pausada" if conv.automation_paused else "retomada")
        db.commit()
        flash("Automação pausada nesta conversa (humano no comando)."
              if conv.automation_paused else "Automação retomada.", "ok")
        return redirect(url_for("whatsapp_detail", cid=cid))

    @app.post("/whatsapp/<int:cid>/oportunidade")
    @login_required(*WA_ROLES)
    def whatsapp_opportunity(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        try:
            estimated = parse_money(request.form.get("estimated", "")) or None
            follow = request.form.get("follow_up_date", "")
            follow_date = date.fromisoformat(follow) if follow else None
        except ValueError:
            flash("Valor ou data inválidos.", "erro")
            return redirect(url_for("whatsapp_detail", cid=cid))
        opp = WaOpportunity(
            conversation_id=conv.id, patient_id=conv.patient_id,
            interest=request.form.get("interest", "").strip() or
            "Interesse via WhatsApp",
            status="aguardando_avaliacao", estimated_cents=estimated,
            follow_up_date=follow_date,
            notes=request.form.get("notes", "").strip())
        db.add(opp)
        db.flush()
        audit("oportunidade whatsapp", "wa_opportunity", opp.id)
        db.commit()
        flash("Oportunidade de orçamento registrada.", "ok")
        return redirect(url_for("whatsapp_detail", cid=cid))

    @app.post("/whatsapp/oportunidade/<int:oid>/status")
    @login_required(*WA_ROLES)
    def whatsapp_opportunity_status(oid):
        opp = db.get(WaOpportunity, oid) or abort(404)
        if request.form.get("status") in OPPORTUNITY_STATUS:
            opp.status = request.form["status"]
            opp.updated_at = _now()
            audit(f"oportunidade whatsapp {opp.status}",
                  "wa_opportunity", opp.id)
            db.commit()
        return redirect(url_for("whatsapp_detail", cid=opp.conversation_id))

    @app.post("/whatsapp/<int:cid>/paciente")
    @login_required("admin", "recepcao")
    def whatsapp_create_patient(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        if conv.patient_id:
            flash("Conversa já vinculada a um paciente.", "erro")
        else:
            name = request.form.get("name", "").strip() or conv.contact_name
            if len(name) < 3:
                flash("Informe o nome do paciente.", "erro")
                return redirect(url_for("whatsapp_detail", cid=cid))
            p = Patient(name=name, phone=conv.phone, consent_contact=True,
                        consent_at=_now())
            db.add(p)
            db.flush()
            conv.patient_id = p.id
            for d in conv.demands:
                d.patient_id = p.id
            for o in conv.opportunities:
                o.patient_id = p.id
            audit("criar paciente via whatsapp", "patient", p.id)
            db.commit()
            flash("Paciente criado e vinculado à conversa.", "ok")
        return redirect(url_for("whatsapp_detail", cid=cid))

    @app.post("/whatsapp/<int:cid>/agendar")
    @login_required("admin", "recepcao", "dentista")
    def whatsapp_schedule(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        if not conv.patient_id:
            flash("Vincule/crie o paciente antes de agendar.", "erro")
            return redirect(url_for("whatsapp_detail", cid=cid))
        try:
            starts = datetime.fromisoformat(request.form["starts_at"])
            dentist_id = int(request.form["dentist_id"])
            duration = max(5, min(480, int(
                request.form.get("duration_min", 30))))
        except (KeyError, ValueError):
            flash("Dados do agendamento inválidos.", "erro")
            return redirect(url_for("whatsapp_detail", cid=cid))
        if not db.get(User, dentist_id):
            flash("Dentista não encontrado.", "erro")
            return redirect(url_for("whatsapp_detail", cid=cid))
        appt = Appointment(patient_id=conv.patient_id, dentist_id=dentist_id,
                           starts_at=starts, duration_min=duration,
                           procedure=request.form.get("procedure", "").strip(),
                           notes="Agendado a partir do WhatsApp")
        db.add(appt)
        db.flush()
        crm_mark_appointment(conv.patient_id, appt)
        if conv.open_demand:
            conv.open_demand.appointment_id = appt.id
            conv.open_demand.status = "resolvida"
        audit("agendar via whatsapp", "appointment", appt.id)
        db.commit()
        flash(f"Agendado para {starts:%d/%m às %H:%M}.", "ok")
        return redirect(url_for("agenda", dia=starts.date().isoformat()))

    @app.post("/agenda/<int:aid>/confirmacao-whatsapp")
    @login_required("admin", "recepcao")
    def appointment_whatsapp_confirmation(aid):
        a = db.get(Appointment, aid) or abort(404)
        ok, message = wa_send_confirmation(a, sent_by=g.user.id)
        audit("enviar confirmação whatsapp", "appointment", a.id,
              details="ok" if ok else message)
        db.commit()
        flash(message, "ok" if ok else "erro")
        return redirect(local_path(request.form.get("back")) or url_for(
            "agenda", dia=a.starts_at.date().isoformat()))

    @app.post("/whatsapp/confirmacoes/enviar")
    @login_required("admin", "recepcao")
    def whatsapp_send_confirmations():
        sent, skipped = wa_send_pending_confirmations()
        audit("enviar confirmações whatsapp em lote", "whatsapp",
              details=f"enviadas={sent} ignoradas={skipped}")
        db.commit()
        flash(f"Confirmações WhatsApp: {sent} enviada(s), "
              f"{skipped} ignorada(s) (sem consentimento/telefone, já "
              "enviada ou fora da janela sem template).", "ok")
        return redirect(url_for("whatsapp_inbox"))

    # ---- conexão por QR (gateway Baileys, igual ao bot da manutenção) ----
    def wa_gateway():
        sender = wa_sender()
        return sender if getattr(sender, "mode", "") == "qr" else None

    @app.route("/whatsapp/conexao")
    @login_required("admin")
    def whatsapp_connection():
        gw = wa_gateway()
        return render_template(
            "whatsapp_connection.html", gw=gw,
            st=gw.status() if gw else None, wa_mode=wa_sender().mode,
            only_patients=app.config["WHATSAPP_QR_ONLY_PATIENTS"],
            pair_code=session.pop("wa_pair_code", None))

    @app.post("/whatsapp/conexao/codigo")
    @login_required("admin")
    def whatsapp_connection_code():
        gw = wa_gateway() or abort(404)
        phone = request.form.get("phone", "")
        if not normalize_phone_br(phone):
            flash("Informe o número com DDD.", "erro")
        else:
            try:
                session["wa_pair_code"] = gw.pair(phone)
                audit("pedir código de conexão whatsapp", "whatsapp")
                db.commit()
            except Exception as exc:
                flash(f"Não foi possível gerar o código: {exc}", "erro")
        return redirect(url_for("whatsapp_connection"))

    @app.post("/whatsapp/conexao/sair")
    @login_required("admin")
    def whatsapp_connection_logout():
        gw = wa_gateway() or abort(404)
        try:
            gw.logout()
            audit("desconectar whatsapp", "whatsapp")
            db.commit()
            flash("Aparelho desvinculado. Um QR novo aparece em instantes.",
                  "ok")
        except Exception as exc:
            flash(f"Falha ao desconectar: {exc}", "erro")
        return redirect(url_for("whatsapp_connection"))

    @app.route("/webhooks/whatsapp-qr", methods=["POST"])
    def whatsapp_qr_webhook():
        """Mensagens que o gateway QR recebeu (só conversas individuais)."""
        token = app.config["WHATSAPP_GATEWAY_TOKEN"]
        if not token:
            abort(503, "Gateway QR desligado: falta WHATSAPP_GATEWAY_TOKEN.")
        if not secrets.compare_digest(
                request.headers.get("X-Gateway-Token", ""), token):
            abort(403)
        m = request.get_json(silent=True) or {}
        phone = normalize_phone_br(str(m.get("from", "")))
        if not phone:
            return {"status": "ignorada", "motivo": "sem telefone"}
        # Número de teste compartilhado: por padrão só conversa com quem já é
        # paciente; o resto nem é gravado (não guarda dado de terceiros).
        if (app.config["WHATSAPP_QR_ONLY_PATIENTS"]
                and not wa_find_patient(phone)):
            return {"status": "ignorada", "motivo": "não é paciente"}
        kind = str(m.get("kind") or "text")[:20]
        text = str(m.get("text") or "")[:4000]
        if not text and kind != "text":
            text = f"[{kind} recebido — ver no WhatsApp]"
        conv = wa_get_conversation(phone, str(m.get("name") or "")[:120])
        wa_process_inbound(conv, text,
                           button_id=str(m.get("button_id") or "")[:60],
                           wamid=str(m.get("id") or "")[:100] or None,
                           kind=kind)
        db.commit()
        return {"status": "ok"}

    # ---------------- Bloco 6: preços / POPs / BI / IA ----------------
    PRICE_ROLES = ("admin", "financeiro")
    POP_READ_ROLES = ("admin", "dentista", "recepcao", "financeiro")
    POP_RUN_ROLES = ("admin", "dentista", "recepcao")
    BI_ROLES = ("admin", "financeiro", "dentista")
    AI_ROLES = ("admin", "dentista", "recepcao")

    def _cfg_float(name, default):
        try:
            return float(str(app.config.get(name) or default).replace(
                ",", "."))
        except (TypeError, ValueError):
            return float(default)

    # ---- 1) pesquisa de preços ----
    def price_threshold():
        return max(0.0, min(90.0, _cfg_float(
            "PRICE_OPPORTUNITY_THRESHOLD_PERCENT", 10)))

    def price_max_age():
        return _cfg_int("PRICE_OBSERVATION_MAX_AGE_DAYS", 90, 1, 3650)

    def product_price_refs(product):
        lots = [lot for lot in product.lots if lot.unit_cost_cents > 0]
        lots.sort(key=lambda lot: (lot.received_at or date.min, lot.id))
        last = lots[-1] if lots else None
        average = (round(sum(lot.unit_cost_cents for lot in lots)
                         / len(lots)) if lots else 0)
        return last, average

    def best_price_observation(product_id):
        rows = db.scalars(select(PriceObservation).where(
            PriceObservation.product_id == product_id,
            PriceObservation.status == "nova")).all()
        fresh = [r for r in rows if r.is_fresh(price_max_age())
                 and r.total_cents > 0]
        return min(fresh, key=lambda r: r.total_cents) if fresh else None

    def price_opportunities():
        """Oportunidade = melhor preço fresco (nova) abaixo da última
        compra (ou da média, sem última) pelo limiar configurado."""
        threshold = price_threshold()
        rows = []
        for product in db.scalars(select(Product).where(
                Product.active).order_by(Product.name)).all():
            last, average = product_price_refs(product)
            reference = last.unit_cost_cents if last else average
            best = best_price_observation(product.id)
            if not reference or not best:
                continue
            drop_last = (round(100 * (reference - best.total_cents)
                               / reference, 1) if reference else 0)
            drop_avg = (round(100 * (average - best.total_cents)
                              / average, 1) if average else 0)
            if drop_last >= threshold and best.total_cents < reference:
                rows.append({"product": product, "best": best,
                             "last_lot": last, "average_cents": average,
                             "reference_cents": reference,
                             "drop_last_percent": drop_last,
                             "drop_avg_percent": drop_avg,
                             "saving_cents": reference - best.total_cents,
                             "low_stock": product.balance
                             <= product.min_stock})
        rows.sort(key=lambda r: -r["drop_last_percent"])
        return rows

    def price_collect_source(source, user_id=None):
        """Coleta UMA fonte ativa+termos confirmados. Retorna a
        observação criada ou levanta RuntimeError/ValueError."""
        if not source.collect_enabled:
            raise ValueError(
                "coleta desligada: ative a fonte e confirme que os "
                "termos dela permitem a consulta")
        timeout = _cfg_int("PRICE_COLLECT_TIMEOUT", 10, 1, 60)
        source.last_checked_at = _now()
        try:
            page = fetch_price_url(source.url, timeout=timeout)
            cents = extract_price_cents(page, source.price_regex)
            if not cents:
                raise RuntimeError("preço não encontrado na página "
                                   "(ajuste a regex da fonte)")
        except (RuntimeError, ValueError) as exc:
            source.last_error = str(exc)[:500]
            audit("coletar preço falhou", "price_source", source.id,
                  details=str(exc)[:300], user_id=user_id)
            db.commit()
            raise
        obs = PriceObservation(
            product_id=source.product_id, source_id=source.id,
            supplier_name=source.name, kind="url", price_cents=cents,
            url=source.url, observed_at=date.today(),
            created_by=user_id)
        db.add(obs)
        db.flush()
        source.last_error = ""
        audit("coletar preço", "price_observation", obs.id,
              details=f"fonte={source.id} preco_centavos={cents}",
              user_id=user_id)
        db.commit()
        return obs

    app.extensions["price_collect_active"] = lambda: [
        price_collect_source(s) for s in db.scalars(
            select(PriceSource).where(PriceSource.active)).all()
        if s.collect_enabled]

    @app.route("/precos")
    @login_required(*PRICE_ROLES)
    def prices_home():
        products = db.scalars(select(Product).where(
            Product.active).order_by(Product.name)).all()
        product_rows = []
        for product in products:
            last, average = product_price_refs(product)
            product_rows.append({
                "product": product, "last_lot": last,
                "average_cents": average,
                "best": best_price_observation(product.id),
                "low_stock": product.balance <= product.min_stock})
        observations = db.scalars(select(PriceObservation).order_by(
            PriceObservation.observed_at.desc(),
            PriceObservation.id.desc()).limit(200)).all()
        sources = db.scalars(select(PriceSource).order_by(
            PriceSource.name)).all()
        audit("visualizar preços", "precos")
        db.commit()
        return render_template(
            "precos.html", products=products, product_rows=product_rows,
            opportunities=price_opportunities(),
            observations=observations, sources=sources,
            threshold=price_threshold(), max_age=price_max_age(),
            source_kinds=PRICE_SOURCE_KINDS,
            obs_kinds=PRICE_OBS_KINDS, obs_status=PRICE_OBS_STATUS)

    @app.post("/precos/observacao")
    @login_required(*PRICE_ROLES)
    def price_observation_new():
        try:
            product_id = int(request.form["product_id"])
            price = parse_money(request.form.get("price", ""))
            freight = parse_money(request.form.get("freight", ""))
            observed = date.fromisoformat(
                request.form.get("observed_at") or date.today().isoformat())
            valid_raw = request.form.get("valid_until", "")
            valid_until = (date.fromisoformat(valid_raw)
                           if valid_raw else None)
        except (KeyError, ValueError):
            flash("Dados da observação inválidos.", "erro")
            return redirect(url_for("prices_home"))
        product = db.get(Product, product_id)
        if not product or price <= 0:
            flash("Selecione o produto e preço maior que zero.", "erro")
            return redirect(url_for("prices_home"))
        kind = request.form.get("kind", "manual")
        if kind not in ("manual", "representante"):
            kind = "manual"
        obs = PriceObservation(
            product_id=product.id, kind=kind, price_cents=price,
            freight_cents=freight,
            supplier_name=request.form.get("supplier_name", "").strip(),
            url=request.form.get("url", "").strip()[:1000],
            notes=request.form.get("notes", "").strip(),
            observed_at=observed, valid_until=valid_until,
            created_by=g.user.id)
        db.add(obs)
        db.flush()
        audit("registrar preço", "price_observation", obs.id,
              details=f"produto={product.id} tipo={kind} "
                      f"preco_centavos={price}")
        db.commit()
        flash(f"Preço de {product.name} registrado: "
              f"{fmt_money(obs.total_cents)}.", "ok")
        return redirect(url_for("prices_home"))

    @app.post("/precos/importar-csv")
    @login_required(*PRICE_ROLES)
    def price_import_csv():
        """CSV ';' ou ',': produto;preco;fornecedor;data;url;frete;
        validade (cabeçalho opcional; produto por nome ou id)."""
        upload = request.files.get("arquivo")
        raw = ""
        if upload and upload.filename:
            raw = upload.read().decode("utf-8-sig", "replace")
        else:
            raw = request.form.get("csv_text", "")
        if not raw.strip():
            flash("Envie o arquivo CSV ou cole o conteúdo.", "erro")
            return redirect(url_for("prices_home"))
        products = db.scalars(select(Product).where(
            Product.active)).all()
        by_name = {_strip_accents(p.name).lower(): p for p in products}
        by_id = {p.id: p for p in products}
        delimiter = ";" if ";" in raw.splitlines()[0] else ","
        created, errors = 0, []
        for line_no, row in enumerate(
                csv.reader(io.StringIO(raw), delimiter=delimiter), 1):
            if not row or not any(c.strip() for c in row):
                continue
            first = _strip_accents(row[0]).lower().strip()
            if first in ("produto", "product", "nome"):
                continue
            try:
                product = by_name.get(first)
                if product is None and row[0].strip().isdigit():
                    product = by_id.get(int(row[0].strip()))
                if product is None:
                    raise ValueError(f"produto não encontrado: {row[0]}")
                price = parse_money(row[1] if len(row) > 1 else "")
                if price <= 0:
                    raise ValueError("preço inválido")
                observed = (date.fromisoformat(row[3].strip())
                            if len(row) > 3 and row[3].strip()
                            else date.today())
                freight = (parse_money(row[5]) if len(row) > 5
                           and row[5].strip() else 0)
                valid_until = (date.fromisoformat(row[6].strip())
                               if len(row) > 6 and row[6].strip()
                               else None)
            except (ValueError, IndexError) as exc:
                errors.append(f"linha {line_no}: {exc}")
                continue
            db.add(PriceObservation(
                product_id=product.id, kind="csv", price_cents=price,
                freight_cents=freight,
                supplier_name=row[2].strip() if len(row) > 2 else "",
                url=row[4].strip()[:1000] if len(row) > 4 else "",
                observed_at=observed, valid_until=valid_until,
                created_by=g.user.id))
            created += 1
        audit("importar preços csv", "price_observation",
              details=f"criadas={created} erros={len(errors)}")
        db.commit()
        flash(f"Importação de preços: {created} observação(ões) criada(s)"
              + (f"; {len(errors)} linha(s) recusada(s): "
                 + "; ".join(errors[:5]) if errors else "."),
              "ok" if created else "erro")
        return redirect(url_for("prices_home"))

    @app.post("/precos/observacao/<int:oid>/status")
    @login_required(*PRICE_ROLES)
    def price_observation_status(oid):
        obs = db.get(PriceObservation, oid) or abort(404)
        status = request.form.get("status", "")
        if status not in PRICE_OBS_STATUS:
            flash("Status inválido.", "erro")
            return redirect(url_for("prices_home"))
        obs.status = status
        obs.status_by = g.user.id
        obs.status_at = _now()
        audit(f"preço {status}", "price_observation", obs.id)
        db.commit()
        flash(f"Observação marcada como {status}.", "ok")
        return redirect(url_for("prices_home"))

    @app.post("/precos/fonte")
    @login_required(*PRICE_ROLES)
    def price_source_new():
        try:
            product_id = int(request.form["product_id"])
        except (KeyError, ValueError):
            flash("Selecione o produto da fonte.", "erro")
            return redirect(url_for("prices_home"))
        name = request.form.get("name", "").strip()
        product = db.get(Product, product_id)
        if not product or len(name) < 2:
            flash("Informe produto e nome da fonte.", "erro")
            return redirect(url_for("prices_home"))
        kind = request.form.get("kind", "site")
        source = PriceSource(
            product_id=product.id, name=name,
            kind=kind if kind in PRICE_SOURCE_KINDS else "site",
            url=request.form.get("url", "").strip()[:1000],
            price_regex=request.form.get("price_regex", "").strip()[:500],
            # Nasce desligada; ativar exige termos confirmados.
            active=False, terms_confirmed=False,
            notes=request.form.get("notes", "").strip(),
            created_by=g.user.id)
        db.add(source)
        db.flush()
        audit("cadastrar fonte de preço", "price_source", source.id)
        db.commit()
        flash("Fonte cadastrada (coleta desligada). Para coletar, "
              "confirme os termos e ative.", "ok")
        return redirect(url_for("prices_home"))

    @app.post("/precos/fonte/<int:sid>/ativacao")
    @login_required(*PRICE_ROLES)
    def price_source_activation(sid):
        source = db.get(PriceSource, sid) or abort(404)
        activate = request.form.get("active") == "1"
        terms = request.form.get("terms_confirmed") == "1"
        if activate and not (terms or source.terms_confirmed):
            flash("Para ativar a coleta, confirme que os termos da "
                  "fonte permitem a consulta automática.", "erro")
            return redirect(url_for("prices_home"))
        if activate and not source.url:
            flash("Fonte sem URL não coleta.", "erro")
            return redirect(url_for("prices_home"))
        source.active = activate
        source.terms_confirmed = terms or source.terms_confirmed
        if not activate and request.form.get("terms_confirmed") == "0":
            source.terms_confirmed = False
        audit("ativar fonte de preço" if activate
              else "desativar fonte de preço", "price_source", source.id,
              details=f"termos_confirmados={source.terms_confirmed}")
        db.commit()
        flash("Coleta da fonte " + ("ativada." if activate
                                    else "desativada."), "ok")
        return redirect(url_for("prices_home"))

    @app.post("/precos/fonte/<int:sid>/coletar")
    @login_required(*PRICE_ROLES)
    def price_source_collect(sid):
        source = db.get(PriceSource, sid) or abort(404)
        try:
            obs = price_collect_source(source, user_id=g.user.id)
        except (RuntimeError, ValueError) as exc:
            flash(str(exc), "erro")
            return redirect(url_for("prices_home"))
        flash(f"Coleta registrada: {obs.product.name} a "
              f"{fmt_money(obs.total_cents)} em {source.name}.", "ok")
        return redirect(url_for("prices_home"))

    # ---- 2) POPs/checklists embutidos ----
    def pop_library():
        base = app.config.get("POPS_DIR") or None
        return load_pop_library(base)

    def pop_area(slug):
        for area in pop_library():
            if area["slug"] == slug:
                return area
        return None

    @app.route("/pops")
    @login_required(*POP_READ_ROLES)
    def pops_home():
        query = request.args.get("q", "").strip()
        areas = pop_library()
        results = []
        if query:
            needle = _strip_accents(query).lower()
            for area in areas:
                for section in area["sections"]:
                    if needle in _strip_accents(section).lower():
                        results.append({"area": area, "section": section,
                                        "snippet": ""})
                for checklist in area["checklists"]:
                    if needle in _strip_accents(
                            checklist["title"]).lower():
                        results.append({"area": area,
                                        "section": "Checklist: "
                                        + checklist["title"],
                                        "snippet": ""})
                if not any(r["area"] is area for r in results):
                    pos = _strip_accents(area["text"]).lower().find(needle)
                    if pos >= 0:
                        results.append({
                            "area": area, "section": "texto do POP",
                            "snippet": area["text"][max(0, pos - 80):
                                                    pos + 160]})
        runs = db.scalars(select(PopChecklistRun).order_by(
            PopChecklistRun.id.desc()).limit(30)).all()
        return render_template("pop_biblioteca.html", areas=areas,
                               q=query, results=results[:60], runs=runs,
                               pop_status=POP_STATUS_LABEL)

    @app.route("/pops/<slug>")
    @login_required(*POP_READ_ROLES)
    def pop_detail(slug):
        area = pop_area(slug) or abort(404)
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        appointments = db.scalars(select(Appointment).where(
            Appointment.status.in_(["agendado", "confirmado", "atendido"]),
            Appointment.starts_at >= datetime.now() - timedelta(days=7)
            ).order_by(Appointment.starts_at).limit(100)).all()
        audit("visualizar pop", "pop", details=f"area={slug}")
        db.commit()
        return render_template(
            "pop_area.html", area=area, html=md_to_html(area["text"]),
            patients=patients_all, appointments=appointments,
            pop_status=POP_STATUS_LABEL,
            can_run=g.user.role in POP_RUN_ROLES)

    @app.post("/pops/<slug>/checklist")
    @login_required(*POP_RUN_ROLES)
    def pop_checklist_new(slug):
        area = pop_area(slug) or abort(404)
        try:
            index = int(request.form.get("checklist_index", ""))
            checklist = area["checklists"][index]
        except (ValueError, IndexError):
            flash("Checklist não encontrado nesta área.", "erro")
            return redirect(url_for("pop_detail", slug=slug))
        patient = None
        if request.form.get("patient_id"):
            try:
                patient = db.get(Patient,
                                 int(request.form["patient_id"]))
            except ValueError:
                patient = None
            if not patient:
                flash("Paciente inválido.", "erro")
                return redirect(url_for("pop_detail", slug=slug))
        appointment = None
        if request.form.get("appointment_id"):
            try:
                appointment = db.get(
                    Appointment, int(request.form["appointment_id"]))
            except ValueError:
                appointment = None
            if appointment and patient and \
                    appointment.patient_id != patient.id:
                flash("Atendimento não é desse paciente.", "erro")
                return redirect(url_for("pop_detail", slug=slug))
            if appointment and not patient:
                patient = appointment.patient
        responsible = None
        if request.form.get("responsible_id"):
            try:
                responsible = db.get(
                    User, int(request.form["responsible_id"]))
            except ValueError:
                responsible = None
        run = PopChecklistRun(
            area=slug, title=checklist["title"],
            patient_id=patient.id if patient else None,
            appointment_id=appointment.id if appointment else None,
            responsible_id=(responsible.id if responsible
                            else g.user.id),
            created_by=g.user.id)
        db.add(run)
        db.flush()
        for position, text_value in enumerate(checklist["itens"]):
            db.add(PopChecklistItem(run_id=run.id, position=position,
                                    text=text_value))
        audit("iniciar checklist pop", "pop_checklist_run", run.id,
              details=f"area={slug} paciente={run.patient_id}")
        db.commit()
        return redirect(url_for("pop_checklist_detail", rid=run.id))

    @app.route("/pops/checklist/<int:rid>")
    @login_required(*POP_READ_ROLES)
    def pop_checklist_detail(rid):
        run = db.get(PopChecklistRun, rid) or abort(404)
        staff = db.scalars(select(User).where(User.active).order_by(
            User.name)).all()
        return render_template("pop_checklist.html", run=run, staff=staff,
                               pop_status=POP_STATUS_LABEL,
                               can_run=g.user.role in POP_RUN_ROLES)

    @app.post("/pops/checklist/<int:rid>/salvar")
    @login_required(*POP_RUN_ROLES)
    def pop_checklist_save(rid):
        run = db.get(PopChecklistRun, rid) or abort(404)
        if run.status != "aberta":
            flash("Checklist já encerrado.", "erro")
            return redirect(url_for("pop_checklist_detail", rid=rid))
        done_ids = set()
        for raw in request.form.getlist("done"):
            try:
                done_ids.add(int(raw))
            except ValueError:
                pass
        for item in run.items:
            was_done = item.done
            item.done = item.id in done_ids
            if item.done and not was_done:
                item.done_by = g.user.id
                item.done_at = _now()
            elif not item.done:
                item.done_by = None
                item.done_at = None
            item.notes = request.form.get(
                f"notes_{item.id}", "").strip()[:500]
        if request.form.get("responsible_id"):
            try:
                responsible = db.get(
                    User, int(request.form["responsible_id"]))
                if responsible:
                    run.responsible_id = responsible.id
            except ValueError:
                pass
        run.notes = request.form.get("notes", "").strip()
        audit("salvar checklist pop", "pop_checklist_run", run.id,
              details=f"feitos={run.done_count}/{len(run.items)}")
        db.commit()
        flash("Checklist salvo.", "ok")
        return redirect(url_for("pop_checklist_detail", rid=rid))

    @app.post("/pops/checklist/<int:rid>/concluir")
    @login_required(*POP_RUN_ROLES)
    def pop_checklist_complete(rid):
        run = db.get(PopChecklistRun, rid) or abort(404)
        if run.status != "aberta":
            flash("Checklist já encerrado.", "erro")
            return redirect(url_for("pop_checklist_detail", rid=rid))
        pending = [i for i in run.items if not i.done]
        justification = request.form.get("justification", "").strip()
        if pending and not justification:
            flash(f"Faltam {len(pending)} item(ns). Marque todos ou "
                  "justifique a conclusão parcial.", "erro")
            return redirect(url_for("pop_checklist_detail", rid=rid))
        if run.patient_id and g.user.role not in ("admin", "dentista"):
            flash("Checklist vinculado a paciente só é concluído por "
                  "dentista/admin (vira registro no prontuário).",
                  "erro")
            return redirect(url_for("pop_checklist_detail", rid=rid))
        run.status = "concluida"
        run.completed_by = g.user.id
        run.completed_at = _now()
        if justification:
            run.notes = ((run.notes + "\n") if run.notes else "") + \
                "Conclusão parcial justificada: " + justification
        if run.patient_id:
            summary = [f"Checklist POP {run.area_label} — {run.title} "
                       f"({run.done_count}/{len(run.items)} itens)"]
            summary += [f"{'[x]' if i.done else '[ ]'} {i.text}"
                        + (f" — {i.notes}" if i.notes else "")
                        for i in run.items]
            if run.notes:
                summary.append("Observações: " + run.notes)
            summary.append(POP_STATUS_LABEL)
            evolution = Evolution(
                patient_id=run.patient_id, dentist_id=g.user.id,
                procedure=f"Checklist POP: {run.title}"[:200],
                notes="\n".join(summary))
            db.add(evolution)
            db.flush()
            run.evolution_id = evolution.id
        audit("concluir checklist pop", "pop_checklist_run", run.id,
              details=f"feitos={run.done_count}/{len(run.items)} "
                      f"paciente={run.patient_id} "
                      f"evolucao={run.evolution_id}")
        db.commit()
        flash("Checklist concluído"
              + (" e registrado no prontuário." if run.evolution_id
                 else "."), "ok")
        return redirect(url_for("pop_checklist_detail", rid=rid))

    @app.post("/pops/checklist/<int:rid>/cancelar")
    @login_required(*POP_RUN_ROLES)
    def pop_checklist_cancel(rid):
        run = db.get(PopChecklistRun, rid) or abort(404)
        if run.status == "aberta":
            run.status = "cancelada"
            audit("cancelar checklist pop", "pop_checklist_run", run.id)
            db.commit()
            flash("Checklist cancelado.", "ok")
        return redirect(url_for("pop_checklist_detail", rid=rid))

    # ---- 3) BI / alertas acionáveis ----
    def bi_data(user):
        today = date.today()
        is_dentist = user.role == "dentista"
        can_finance = user.role in ("admin", "financeiro")
        alert_days = _cfg_int("INSURANCE_ALERT_DAYS", 7, 0, 365)
        expiry_days = _cfg_int("BI_EXPIRY_DAYS", 30, 0, 365)
        horizon = today + timedelta(days=alert_days)

        appts = db.scalars(select(Appointment).order_by(
            Appointment.starts_at.desc())).all()
        if is_dentist:
            appts = [a for a in appts if a.dentist_id == user.id]
        recent = [a for a in appts
                  if a.starts_at.date() >= today - timedelta(days=90)
                  and a.starts_at.date() <= today
                  and a.status in ("atendido", "faltou")]
        no_shows = [a for a in recent if a.status == "faltou"]
        no_show_rate = (round(100 * len(no_shows) / len(recent))
                        if recent else 0)

        budgets = db.scalars(select(Budget).order_by(
            Budget.created_at.desc())).all()
        if is_dentist:
            budgets = [b for b in budgets if b.dentist_id == user.id]
        stale = [b for b in budgets if crm_is_stale(b)]
        conversion = crm_conversion(budgets)
        funnel_counts = {stage: 0 for stage in CRM_STAGES}
        for budget in budgets:
            funnel_counts[crm_stage_of(budget)] = \
                funnel_counts.get(crm_stage_of(budget), 0) + 1

        data = {
            "is_dentist": is_dentist, "can_finance": can_finance,
            "alert_days": alert_days, "expiry_days": expiry_days,
            "no_shows": no_shows[:15], "no_show_total": len(no_shows),
            "attended_total": len(recent) - len(no_shows),
            "no_show_rate": no_show_rate,
            "stale_budgets": stale[:15], "stale_total": len(stale),
            "stale_days": _cfg_int("CRM_STALE_BUDGET_DAYS", 7, 0, 3650),
            "conversion": conversion, "funnel_counts": funnel_counts,
            "funnel_labels": CRM_STAGE_LABELS,
        }
        # Ocupação: minutos agendados nos próximos 7/30 dias sobre
        # 8h por dia útil por dentista ativo (aproximação documentada).
        dentists = db.scalars(select(User).where(
            User.active, User.role == "dentista")).all()
        if is_dentist:
            dentists = [user]
        occupancy = []
        for days in (7, 30):
            end = today + timedelta(days=days)
            booked_min = sum(
                a.duration_min or 30 for a in appts
                if a.status in ("agendado", "confirmado")
                and today <= a.starts_at.date() < end)
            weekdays = sum(1 for offset in range(days)
                           if (today + timedelta(days=offset)).weekday()
                           < 5)
            capacity = weekdays * 8 * 60 * max(1, len(dentists))
            occupancy.append({
                "days": days, "booked_min": booked_min,
                "capacity_min": capacity,
                "percent": round(100 * booked_min / capacity)
                if capacity else 0,
                "appointments": sum(
                    1 for a in appts
                    if a.status in ("agendado", "confirmado")
                    and today <= a.starts_at.date() < end)})
        data["occupancy"] = occupancy
        data["dentist_count"] = len(dentists)

        if can_finance:
            glosas = db.scalars(select(InsuranceGlosa).where(
                InsuranceGlosa.status.in_(["aberta", "em_recurso"]),
                InsuranceGlosa.appeal_deadline.is_not(None),
                InsuranceGlosa.appeal_deadline <= horizon).order_by(
                InsuranceGlosa.appeal_deadline)).all()
            authorizations = db.scalars(select(AuthorizationRequest).where(
                AuthorizationRequest.status == "autorizada",
                AuthorizationRequest.valid_until.is_not(None),
                AuthorizationRequest.valid_until <= horizon).order_by(
                AuthorizationRequest.valid_until)).all()
            products = db.scalars(select(Product).where(
                Product.active).order_by(Product.name)).all()
            low_stock = []
            for product in products:
                if product.balance <= product.min_stock:
                    low_stock.append({
                        "product": product,
                        "best": best_price_observation(product.id)})
            expiring = db.scalars(select(StockLot).where(
                StockLot.qty_balance > 0,
                StockLot.expiry.is_not(None),
                StockLot.expiry <= today + timedelta(days=expiry_days)
                ).order_by(StockLot.expiry)).all()
            cashflow = []
            payments = db.scalars(select(Payment)).all()
            approved = [b for b in db.scalars(select(Budget)).all()
                        if crm_stage_of(b) in ("aprovado", "concluido")]
            paid_by_budget = {}
            for payment in payments:
                if payment.budget_id:
                    paid_by_budget[payment.budget_id] = \
                        paid_by_budget.get(payment.budget_id, 0) \
                        + payment.amount_cents
            receivable = sum(max(0, b.total_cents
                                 - paid_by_budget.get(b.id, 0))
                             for b in approved)
            guides_pending = db.scalars(select(InsuranceGuide).where(
                InsuranceGuide.status.in_(
                    ["pronta", "enviada", "parcial", "glosada"]))).all()
            insurance_pending = sum(
                max(0, g.total_cents - (g.received_cents or 0))
                for g in guides_pending)
            for days in (30, 60, 90):
                received = sum(p.amount_cents for p in payments
                               if today - timedelta(days=days)
                               <= p.paid_at <= today)
                cashflow.append({"days": days, "received_cents": received,
                                 "receivable_cents": receivable,
                                 "insurance_pending_cents":
                                 insurance_pending})
            data.update({
                "glosas": glosas[:15], "glosas_total": len(glosas),
                "authorizations": authorizations[:15],
                "authorizations_total": len(authorizations),
                "low_stock": low_stock, "expiring_lots": expiring[:15],
                "expiring_total": len(expiring), "cashflow": cashflow,
                "guides_pending_total": len(guides_pending),
                "price_opportunities": price_opportunities()[:10],
            })
        # Recall devido: admin vê tudo; dentista só pacientes que ele
        # atendeu; financeiro não vê (dado operacional/clínico).
        if user.role in ("admin", "dentista"):
            recall_rows = crm_segments().get("ultima_visita", [])
            if is_dentist:
                my_patients = {a.patient_id for a in appts}
                recall_rows = [row for row in recall_rows
                               if row[0].id in my_patients]
            data["recall_due"] = recall_rows[:15]
            data["recall_total"] = len(recall_rows)
        return data

    @app.route("/bi")
    @login_required(*BI_ROLES)
    def bi_home():
        audit("visualizar bi", "bi")
        db.commit()
        return render_template("bi.html", bi=bi_data(g.user))

    # ---- 4) IA assistiva com revisão humana ----
    def ai_configured():
        return bool(_cfg("AI_API_URL") and _cfg("AI_API_KEY")
                    and _cfg("AI_MODEL"))

    def ai_generate(kind, input_text, context=None):
        """Retorna (texto, provedor, modelo, usou_fallback).
        Sem chave: template local. Com chave: cliente genérico
        OpenAI-compatível (POST /chat/completions). A chave vai só no
        header e nunca é gravada/logada."""
        context = context or {}
        if not ai_configured():
            return (ai_fallback_draft(kind, input_text, context),
                    "modelo local (template)", "", True)
        prompts = {
            "evolucao": "Você ajuda um dentista a transformar notas "
                        "digitadas em rascunho de evolução clínica em "
                        "pt-BR. Não invente achados, diagnóstico nem "
                        "conduta; marque o que falta completar. É um "
                        "rascunho para revisão humana.",
            "resumo_whatsapp": "Resuma a conversa de WhatsApp da "
                               "clínica em pt-BR: pedido do paciente, "
                               "urgência aparente, o que já foi "
                               "respondido e próximo passo sugerido. "
                               "Não diagnostique nem prometa preço.",
            "triagem": "Sugira a triagem da demanda de WhatsApp em "
                       "pt-BR respondendo exatamente nas linhas: "
                       "'Categoria: <agendamento|orcamento|duvida|"
                       "urgencia|convenio|outro>', 'Prioridade: "
                       "<normal|alta|urgente>' e 'Resumo: <uma frase>'. "
                       "É sugestão para confirmação humana.",
        }
        url = _cfg("AI_API_URL").rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        payload = {"model": _cfg("AI_MODEL"), "temperature": 0.2,
                   "messages": [
                       {"role": "system",
                        "content": prompts.get(kind, prompts["triagem"])},
                       {"role": "user", "content": input_text[:12000]}]}
        status, data = provider_http_json(
            "POST", url, _cfg("AI_API_KEY"), payload,
            timeout=_cfg_int("AI_TIMEOUT", 30, 1, 300))
        if status >= 400:
            raise RuntimeError(
                f"provedor de IA respondeu {status}: "
                f"{_provider_pick(data, 'erro', 'error', 'message')}")
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = _provider_pick(data, "content", "text", "resposta")
        if not str(content).strip():
            raise RuntimeError("provedor de IA devolveu resposta vazia")
        return (str(content).strip(),
                _cfg("AI_PROVIDER") or "openai-compativel",
                _cfg("AI_MODEL"), False)

    def ai_create_draft(kind, input_text, patient=None, conversation=None,
                        context=None):
        text_value, provider, model, fallback = ai_generate(
            kind, input_text, context)
        draft = AiDraft(
            kind=kind,
            patient_id=patient.id if patient else (
                conversation.patient_id if conversation else None),
            conversation_id=conversation.id if conversation else None,
            input_text=(input_text or "")[:12000], draft_text=text_value,
            provider=provider, model=model, used_fallback=fallback,
            created_by=g.user.id)
        db.add(draft)
        db.flush()
        audit("gerar rascunho ia", "ai_draft", draft.id,
              details=f"tipo={kind} provedor={provider} modelo={model} "
                      f"fallback={fallback}")
        db.commit()
        return draft

    @app.route("/ia")
    @login_required(*AI_ROLES)
    def ai_home():
        query = select(AiDraft).order_by(AiDraft.id.desc()).limit(100)
        if g.user.role != "admin":
            query = query.where(AiDraft.created_by == g.user.id)
        drafts = db.scalars(query).all()
        patients_all = db.scalars(select(Patient).where(
            Patient.active).order_by(Patient.name)).all()
        return render_template("ia.html", drafts=drafts,
                               patients=patients_all,
                               ai_configured=ai_configured(),
                               ai_provider=_cfg("AI_PROVIDER"),
                               ai_model=_cfg("AI_MODEL"))

    @app.post("/ia/evolucao")
    @login_required("admin", "dentista")
    def ai_evolution_draft():
        try:
            patient = db.get(Patient, int(request.form["patient_id"]))
        except (KeyError, ValueError):
            patient = None
        notes = request.form.get("notes", "").strip()
        if not patient or not notes:
            flash("Selecione o paciente e digite as notas da evolução.",
                  "erro")
            return redirect(url_for("ai_home"))
        try:
            draft = ai_create_draft(
                "evolucao", notes, patient=patient,
                context={"patient_name": patient.name})
        except RuntimeError as exc:
            flash(str(exc), "erro")
            return redirect(url_for("ai_home"))
        flash("Rascunho gerado. Revise/edite e aprove — nada entra no "
              "prontuário sem a sua aprovação.", "ok")
        return redirect(url_for("ai_draft_detail", did=draft.id))

    def ai_conversation_input(conv, limit=30):
        lines = []
        for message in conv.messages[-limit:]:
            who = "Paciente" if message.direction == "in" else "Clínica"
            lines.append(f"{who}: {message.body}")
        return "\n".join(lines)

    @app.post("/ia/whatsapp/<int:cid>/resumo")
    @login_required(*AI_ROLES)
    def ai_whatsapp_summary(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        try:
            draft = ai_create_draft(
                "resumo_whatsapp", ai_conversation_input(conv),
                conversation=conv)
        except RuntimeError as exc:
            flash(str(exc), "erro")
            return redirect(url_for("whatsapp_detail", cid=cid))
        flash("Resumo em rascunho para revisão — nada foi enviado ao "
              "paciente.", "ok")
        return redirect(url_for("ai_draft_detail", did=draft.id))

    @app.post("/ia/whatsapp/<int:cid>/triagem")
    @login_required(*AI_ROLES)
    def ai_whatsapp_triage(cid):
        conv = db.get(WaConversation, cid) or abort(404)
        input_text = ai_conversation_input(conv)
        intent, _appt = classify_intent(input_text)
        category, priority = INTENTS.get(intent, ("outro", "normal"))
        try:
            draft = ai_create_draft(
                "triagem", input_text, conversation=conv,
                context={"category": category, "priority": priority})
        except RuntimeError as exc:
            flash(str(exc), "erro")
            return redirect(url_for("whatsapp_detail", cid=cid))
        flash("Triagem sugerida em rascunho — só vale após revisão e "
              "aprovação humana.", "ok")
        return redirect(url_for("ai_draft_detail", did=draft.id))

    def ai_visible_draft(did):
        draft = db.get(AiDraft, did) or abort(404)
        if g.user.role != "admin" and draft.created_by != g.user.id:
            abort(403, "Este rascunho é de outro usuário.")
        return draft

    @app.route("/ia/<int:did>")
    @login_required(*AI_ROLES)
    def ai_draft_detail(did):
        return render_template("ia_rascunho.html",
                               draft=ai_visible_draft(did),
                               ai_configured=ai_configured())

    @app.post("/ia/<int:did>/aprovar")
    @login_required(*AI_ROLES)
    def ai_draft_approve(did):
        draft = ai_visible_draft(did)
        if draft.status != "rascunho":
            flash("Este rascunho já foi revisado.", "erro")
            return redirect(url_for("ai_draft_detail", did=did))
        edited = request.form.get("edited_text", "").strip()
        if not edited:
            flash("O texto final não pode ficar vazio.", "erro")
            return redirect(url_for("ai_draft_detail", did=did))
        if request.form.get("confirm_review") != "1":
            flash("Marque que você revisou o rascunho — aprovação "
                  "humana é obrigatória.", "erro")
            return redirect(url_for("ai_draft_detail", did=did))
        draft.edited_text = edited
        draft.status = "aprovado"
        draft.reviewed_by = g.user.id
        draft.reviewed_at = _now()
        if draft.kind == "evolucao":
            if g.user.role not in ("admin", "dentista"):
                flash("Evolução só é aprovada por dentista/admin.",
                      "erro")
                return redirect(url_for("ai_draft_detail", did=did))
            if not draft.patient_id:
                flash("Rascunho sem paciente não vira evolução.", "erro")
                return redirect(url_for("ai_draft_detail", did=did))
            evolution = Evolution(
                patient_id=draft.patient_id, dentist_id=g.user.id,
                procedure="Evolução (rascunho assistido, revisado)",
                notes=edited)
            db.add(evolution)
            db.flush()
            draft.applied_entity = "evolution"
            draft.applied_id = evolution.id
        elif draft.kind == "triagem" and draft.conversation_id:
            category, priority, summary = "outro", "normal", edited[:300]
            for line in edited.splitlines():
                low = _strip_accents(line).lower()
                if low.startswith("categoria:"):
                    value = low.split(":", 1)[1].strip()
                    if value in CATEGORY_LABELS:
                        category = value
                elif low.startswith("prioridade:"):
                    value = low.split(":", 1)[1].strip()
                    if value in ("normal", "alta", "urgente"):
                        priority = value
                elif low.startswith("resumo:"):
                    summary = line.split(":", 1)[1].strip()[:500]
            demand = wa_upsert_demand(draft.conversation, category,
                                      priority, summary)
            draft.applied_entity = "wa_demand"
            draft.applied_id = demand.id
        # resumo_whatsapp aprovado = só registrado; nunca envia nada.
        audit("aprovar rascunho ia", "ai_draft", draft.id,
              details=f"tipo={draft.kind} aplicado="
                      f"{draft.applied_entity}:{draft.applied_id} "
                      f"fallback={draft.used_fallback}")
        db.commit()
        flash("Rascunho aprovado e aplicado conforme o tipo. Nenhuma "
              "mensagem foi enviada automaticamente.", "ok")
        return redirect(url_for("ai_draft_detail", did=did))

    @app.post("/ia/<int:did>/rejeitar")
    @login_required(*AI_ROLES)
    def ai_draft_reject(did):
        draft = ai_visible_draft(did)
        if draft.status == "rascunho":
            draft.status = "rejeitado"
            draft.edited_text = request.form.get(
                "edited_text", draft.edited_text).strip()
            draft.reviewed_by = g.user.id
            draft.reviewed_at = _now()
            audit("rejeitar rascunho ia", "ai_draft", draft.id)
            db.commit()
            flash("Rascunho rejeitado; nada foi aplicado.", "ok")
        return redirect(url_for("ai_draft_detail", did=did))


    @app.get("/saude")
    def health():
        return {"status": "ok"}

    return app


app = create_app()

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "confirmacoes-whatsapp":
        # Rotina para cron no servidor:
        # docker compose exec app python app.py confirmacoes-whatsapp
        with app.app_context():
            sent, skipped = app.extensions[
                "wa_send_pending_confirmations"]()
            print(f"confirmacoes whatsapp: enviadas={sent} ignoradas={skipped}")
    elif len(sys.argv) > 1 and sys.argv[1] == "precos-coletar":
        # Rotina para cron: coleta só fontes ativas com termos
        # confirmados (coleta nasce desligada, ver README Bloco 6).
        # docker compose exec app python app.py precos-coletar
        with app.app_context():
            try:
                collected = app.extensions["price_collect_active"]()
                print(f"precos coletados: {len(collected)}")
            except (RuntimeError, ValueError) as exc:
                print(f"coleta de precos falhou: {exc}")
    elif len(sys.argv) > 1 and sys.argv[1] == "crm-expirar-ofertas":
        # Rotina para cron: expira ofertas de encaixe vencidas.
        # docker compose exec app python app.py crm-expirar-ofertas
        with app.app_context():
            expired = app.extensions["crm_expire_offers"]()
            app.extensions["db"].commit()
            print(f"ofertas de encaixe expiradas: {expired}")
    else:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
