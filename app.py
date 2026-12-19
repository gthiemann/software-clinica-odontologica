"""Software de gestão para clínica odontológica — MVP incremento 1.

Stack: Python/Flask + SQLAlchemy. PostgreSQL em produção (Docker Compose),
SQLite para desenvolvimento/teste local. Interface server-side em pt-BR,
sem dependência de CDN.
"""
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps

import segno
from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from sqlalchemy import (Boolean, Date, DateTime, ForeignKey, Integer, String,
                        Text, create_engine, func, select)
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
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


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
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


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


def fmt_money(cents):
    cents = int(cents or 0)
    return f"R$ {cents // 100:,}".replace(",", ".") + f",{abs(cents) % 100:02d}"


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
    )
    url = db_url or os.environ.get("DATABASE_URL", "sqlite:///clinica.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(url, pool_pre_ping=True)
    db = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))
    app.extensions["db"] = db
    Base.metadata.create_all(engine)

    # Admin inicial por variável de ambiente (só se ainda não houver usuários)
    admin_pw = os.environ.get("ADMIN_PASSWORD", "")
    if admin_pw and not db.scalar(select(func.count(User.id))):
        db.add(User(username=os.environ.get("ADMIN_USERNAME", "admin"),
                    name=os.environ.get("ADMIN_NAME", "Administrador"),
                    role="admin",
                    password_hash=generate_password_hash(admin_pw)))
        db.commit()
    db.remove()

    login_attempts = {}

    @app.teardown_appcontext
    def remove_session(_exc=None):
        db.remove()

    @app.before_request
    def load_user_and_csrf():
        g.user = db.get(User, session["uid"]) if session.get("uid") else None
        if g.user and not g.user.active:
            session.clear()
            g.user = None
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            if not secrets.compare_digest(request.form.get("csrf", ""),
                                          session.get("csrf", "")):
                abort(400, "Token CSRF inválido. Recarregue a página.")

    @app.context_processor
    def inject():
        return {"user": g.get("user"), "csrf": session.get("csrf", ""),
                "clinic": app.config["CLINIC_NAME"], "roles": ROLES,
                "fmt_money": fmt_money, "today": date.today()}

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

    def audit(action, entity="", entity_id=None):
        db.add(AuditLog(user_id=g.user.id if g.user else None, action=action,
                        entity=entity, entity_id=entity_id))

    # ---------------- autenticação ----------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()
            now = time.time()
            tries = [t for t in login_attempts.get(username, [])
                     if now - t < 600]
            if len(tries) >= 8:
                flash("Muitas tentativas. Aguarde alguns minutos.", "erro")
                return render_template("login.html"), 429
            user = db.scalar(select(User).where(
                func.lower(User.username) == username))
            if user and user.active and check_password_hash(
                    user.password_hash, request.form.get("password", "")):
                session.clear()
                session["uid"] = user.id
                session["csrf"] = secrets.token_urlsafe(32)
                session.permanent = True
                login_attempts.pop(username, None)
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") else url_for("dashboard"))
            tries.append(now)
            login_attempts[username] = tries
            flash("Usuário ou senha inválidos.", "erro")
        return render_template("login.html")

    @app.post("/logout")
    @login_required()
    def logout():
        session.clear()
        return redirect(url_for("login"))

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
                db.add(User(username=username,
                            name=request.form.get("name", "").strip() or username,
                            role=role, password_hash=generate_password_hash(pw)))
                audit("criar usuário", "user")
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
            audit("alternar usuário", "user", u.id)
            db.commit()
        return redirect(url_for("users"))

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
        return render_template("dashboard.html", todays=todays, pending=pending,
                               low=low, soon=soon,
                               received_today=received_today,
                               received_month=received_month)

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
        p = db.get(Patient, pid) or abort(404)
        audit("visualizar prontuário", "patient", p.id)
        db.commit()
        return render_template(
            "patient_detail.html", p=p,
            appointments=sorted(p.appointments, key=lambda a: a.starts_at,
                                reverse=True)[:10],
            evolutions=sorted(p.evolutions, key=lambda e: e.created_at,
                              reverse=True),
            budgets=sorted(p.budgets, key=lambda b: b.created_at, reverse=True),
            payments=sorted(p.payments, key=lambda x: x.paid_at, reverse=True))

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
        return redirect(url_for("patient_detail", pid=p.id) + "#prontuario")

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
        return redirect(url_for("patient_detail", pid=p.id) + "#prontuario")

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
        return redirect(request.form.get("back") or url_for(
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

    @app.get("/saude")
    def health():
        return {"status": "ok"}

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
