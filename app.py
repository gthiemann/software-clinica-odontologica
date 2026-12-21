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
    patient = relationship("Patient", back_populates="appointments")
    dentist = relationship("User")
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


class Budget(Base):
    __tablename__ = "budgets"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    status: Mapped[str] = mapped_column(String(20), default="rascunho")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    patient = relationship("Patient", back_populates="budgets")
    items = relationship("BudgetItem", back_populates="budget",
                         cascade="all, delete-orphan")
    @property
    def total_cents(self):
        return sum(i.qty * i.unit_cents for i in self.items)


class BudgetItem(Base):
    __tablename__ = "budget_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id"))
    description: Mapped[str] = mapped_column(String(200))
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
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    )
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
        if g.get("user"):
            wa_open = db.scalar(select(func.count(WaDemand.id)).where(
                WaDemand.status.notin_(["resolvida", "cancelada"]))) or 0
        return {"user": g.get("user"), "csrf": session.get("csrf", ""),
                "clinic": app.config["CLINIC_NAME"], "roles": ROLES,
                "fmt_money": fmt_money, "today": date.today(),
                "wa_open": wa_open, "category_labels": CATEGORY_LABELS}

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

        datasets = [
            ("pacientes.csv",
             ["id", "nome", "cpf", "nascimento", "telefone", "email",
              "endereco", "tipo", "convenio", "carteirinha", "alertas",
              "consentimento_contato", "consentimento_em", "ativo",
              "criado_em"],
             [(p.id, p.name, p.cpf, p.birth_date, p.phone, p.email,
               p.address, p.payer_type, p.insurer, p.insurer_card,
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
             ["id", "paciente_id", "paciente", "status", "observacoes",
              "total_centavos", "criado_em"],
             [(b.id, b.patient_id, patient_name.get(b.patient_id, ""),
               b.status, b.notes, b.total_cents, b.created_at)
              for b in budgets]),
            ("orcamento_itens.csv",
             ["id", "orcamento_id", "descricao", "dente", "quantidade",
              "valor_unitario_centavos"],
             [(i.id, i.budget_id, i.description, i.tooth, i.qty,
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
                           "(só o resumo das conversas). Não substitui "
                           "o backup do banco de dados.",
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
        return render_template("patient_form.html", p=p, title="Novo paciente")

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
        return render_template(
            "patient_record.html", p=p,
            evolutions=sorted(p.evolutions, key=lambda e: e.created_at,
                              reverse=True))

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
        return render_template("patient_form.html", p=p, title="Editar paciente")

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
        appt = Appointment(patient_id=patient_id, dentist_id=dentist_id,
                           starts_at=starts, duration_min=duration,
                           procedure=request.form.get("procedure", "").strip(),
                           notes=request.form.get("notes", "").strip())
        db.add(appt)
        db.flush()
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
            a.status = status
            audit(f"agendamento {status}", "appointment", a.id)
            db.commit()
            flash("Status atualizado.", "ok")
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
        return render_template("budgets.html", budgets=items,
                               patients=patients_all, statuses=BUDGET_STATUS)

    @app.post("/orcamentos/novo")
    @login_required("admin", "recepcao", "dentista")
    def budget_new():
        try:
            patient_id = int(request.form["patient_id"])
            descs = request.form.getlist("description")
            teeth = request.form.getlist("tooth")
            qtys = request.form.getlist("qty")
            values = request.form.getlist("unit_value")
            items = []
            for i, desc in enumerate(descs):
                if not desc.strip():
                    continue
                items.append(BudgetItem(
                    description=desc.strip(),
                    tooth=teeth[i].strip() if i < len(teeth) else "",
                    qty=max(1, int(qtys[i] or 1)),
                    unit_cents=parse_money(values[i])))
        except (KeyError, ValueError, IndexError):
            flash("Dados do orçamento inválidos.", "erro")
            return redirect(url_for("budgets"))
        if not db.get(Patient, patient_id) or not items:
            flash("Selecione o paciente e ao menos um item.", "erro")
            return redirect(url_for("budgets"))
        b = Budget(patient_id=patient_id, items=items,
                   notes=request.form.get("notes", "").strip())
        db.add(b)
        db.flush()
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
        return render_template("budget_detail.html", b=b, paid=paid,
                               statuses=BUDGET_STATUS)

    @app.post("/orcamentos/<int:bid>/status")
    @login_required("admin", "recepcao", "dentista")
    def budget_status(bid):
        b = db.get(Budget, bid) or abort(404)
        if request.form.get("status") in BUDGET_STATUS:
            b.status = request.form["status"]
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
        return render_template("stock.html", products=products, lots=lots,
                               movements=movements, reasons=MOV_REASONS,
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
                a.status = "cancelado"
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

        # Com humano no comando, automação só age em confirmação/cancelamento/
        # opt-out e ack de urgência; o resto fica para a equipe responder.
        if conv.opt_out and intent != "opt_out":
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
    else:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
