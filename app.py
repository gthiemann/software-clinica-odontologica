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
    return f"R$ {cents // 100:,}".replace(",", ".") + f",{abs(cents) % 100:02d}"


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
