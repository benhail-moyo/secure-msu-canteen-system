from calendar import month_abbr, month_name
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from flask import Flask, g, render_template, request, redirect, url_for, flash, session, jsonify, render_template_string
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from flask_mail import Mail, Message
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import Float, MetaData, String, cast, extract, func, inspect, or_, text
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.exc import IntegrityError, OperationalError
from datetime import datetime, time, timedelta
from threading import Thread
from account_access import PRIVILEGED, STAFF_ROLES, configure_session_key, privileged_login, register_access, require_csrf
from payment_demo import demo, begin_demo, METHODS
from payment_notices import prepare_notice, send_payment_notices
from payments import reconcile, release_hosted, ECOCASH_TEST_NUMBERS, paynow, configured as paynow_configured, register_payment, PaynowError, PaynowRejected
from time import sleep
from zoneinfo import ZoneInfo
from werkzeug.serving import is_running_from_reloader
import hmac
from hashlib import sha256
import os
from pathlib import Path
import random
import secrets
import string
import subprocess

from config import config, load_local_mail_config, load_local_paynow_config
from models import db, Student, Category, MenuItem, Order, OrderItem, Feedback, Alert, PasswordResetToken, CollectionWindow, PaynowPayment, StaffAuditEvent
from tickets import load_private_key, issue_ticket, verify_ticket_payload, expiry_for
from collection import CLOSED_ORDER_STATES, collection_status, open_until, send_collection_reminders, ticket_problem
from university_identity import UniversityIdentity, IdentityError

mail = Mail()

STALE_LOGIN_2FA_DAYS = 7
HIGH_VALUE_ORDER_LIMIT = Decimal("100.00")
MONEY_QUANTUM = Decimal("0.01")
ZERO_MONEY = Decimal("0.00")
MONEY_COLUMNS = {
    "menu_items": ("price",),
    "orders": ("total_amount",),
    "order_items": ("unit_price", "subtotal"),
}
ORDER_CURRENCIES = ("USD", "ZWG")
ORDER_STATUSES = ("pending", "confirmed", "preparing", "ready", "completed", "cancelled")
MANUAL_ORDER_STATUSES = tuple(status for status in ORDER_STATUSES if status != "ready")
DEFAULT_COLLECTION_NAMES = ("Morning", "Afternoon", "Dinner")
TICKET_TIMEZONE = ZoneInfo("Africa/Harare")
COMMON_WEAK_PASSWORDS = {
    "password",
    "password1",
    "123456",
    "12345678",
    "qwerty",
    "admin",
    "letmein",
    "welcome",
}


def parse_menu_price(raw_price, item_name):
    """Parse a menu price without accepting more precision than the database stores."""
    try:
        price = Decimal(raw_price)
        if not price.is_finite():
            raise ValueError("Invalid price.")
        rounded_price = price.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid price.") from exc

    maximum = Decimal("0.30") if item_name.casefold() == "water" else Decimal("1.50")
    if price != rounded_price or not ZERO_MONEY < price <= maximum:
        raise ValueError("Invalid price.")
    return rounded_price


def calculate_subtotal(unit_price, quantity):
    return (unit_price * quantity).quantize(MONEY_QUANTUM)


def create_app(config_name=None):
    """Create and configure the Flask application."""

    if config_name is None:
        config_name = os.environ.get("FLASK_ENV", "development")

    app = Flask(__name__)
    app.config.from_object(config[config_name])
    if config_name in ("development", "default"):
        load_local_mail_config(app)
        load_local_paynow_config(app)
    if config_name == "production" and len(app.secret_key or "") < 32:
        raise RuntimeError("Configure a unique SECRET_KEY for production")
    configure_session_key(app)
    app.ticket_private_key = load_private_key(app)

    db.init_app(app)
    # SMTP debug output includes authentication data and email contents.
    app.config["MAIL_DEBUG"] = False
    mail.init_app(app)

    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = "login"
    login_manager.login_message = "Please log in to access this page."
    login_manager.login_message_category = "warning"

    @login_manager.user_loader
    def load_user(user_id):
        try:
            student = Student.query.get(int(user_id))
            if student and student.is_verified and student.is_active:
                if student.role not in PRIVILEGED or (
                    student.access_version > 0 and session.get("access_version") == student.access_version
                ):
                    return student
        except (ValueError, TypeError):
            return None

    register_routes(app)
    if app.config["PAYMENT_MODE"] not in ("paynow", "simulation"):
        raise RuntimeError("PAYMENT_MODE must be paynow or simulation")
    if app.config["PAYMENT_MODE"] == "simulation":
        if config_name not in ("development", "default", "testing"):
            raise RuntimeError("Payment simulation is restricted to development and testing")
        app.register_blueprint(demo)
    app.jinja_env.globals["demo_methods"] = METHODS if "demo" in app.blueprints else {}
    app.config["EXPRESS_TEST"] = config_name in ("development", "default", "testing") and "demo" not in app.blueprints
    app.jinja_env.globals["ecocash_numbers"] = ECOCASH_TEST_NUMBERS
    app.register_blueprint(paynow)
    app.jinja_env.globals["paynow_configured"] = paynow_configured
    register_access(app)

    @app.cli.command("collection-notifications")
    def collection_notifications():
        """Run the collection email worker for a deployed web app."""
        run_collection_notifications(app)

    with app.app_context():
        new_timetable = not inspect(db.engine).has_table(CollectionWindow.__tablename__)
        db.create_all()
        if new_timetable:
            db.session.add_all([
                CollectionWindow(name="Morning", starts_at=time(8), ends_at=time(10)),
                CollectionWindow(name="Afternoon", starts_at=time(12), ends_at=time(14)),
                CollectionWindow(name="Dinner", starts_at=time(16, 30), ends_at=time(19)),
            ])
        sync_database_schema(app)
        for order in Order.query.filter(Order.ticket_code.is_(None), Order.paid_at.is_not(None)).all():
            order.ticket_code = secrets.token_hex(8).upper()
        db.session.commit()
        seed_database()

    return app


def sync_database_schema(app):
    """Add model columns that are missing from existing database tables."""
    try:
        inspector = inspect(db.engine)
        existing_tables = inspector.get_table_names()

        if "students" in existing_tables:
            columns = {col["name"] for col in inspector.get_columns("students")}
            if "is_verified" not in columns:
                with db.engine.begin() as connection:
                    connection.execute(text("ALTER TABLE students ADD COLUMN is_verified BOOLEAN DEFAULT FALSE"))
            if "last_login_at" not in columns:
                with db.engine.begin() as connection:
                    add_column_to_table("students", Student.__table__.c.last_login_at)
            if "last_2fa_at" not in columns:
                with db.engine.begin() as connection:
                    add_column_to_table("students", Student.__table__.c.last_2fa_at)

        if "orders" in existing_tables:
            columns = {col["name"] for col in inspector.get_columns("orders")}
            if "ticket_extension_days" not in columns:
                with db.engine.begin() as connection:
                    connection.execute(text("ALTER TABLE orders ADD COLUMN ticket_extension_days INTEGER NOT NULL DEFAULT 0"))
            else:
                with db.engine.begin() as connection:
                    connection.execute(text("UPDATE orders SET ticket_extension_days = 0 WHERE ticket_extension_days IS NULL"))

        inspector = inspect(db.engine)
        for table in db.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue

            columns = {col["name"] for col in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in columns or column.primary_key:
                    continue
                add_column_to_table(table.name, column)
    except Exception as e:
        app.logger.warning(f"Could not sync database schema: {e}")
        return

    migrate_legacy_sqlite_money_columns(app)


def migrate_legacy_sqlite_money_columns(app):
    """Rebuild legacy SQLite money columns as NUMERIC while preserving table data."""
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    tables_to_migrate = []

    for table_name, money_column_names in MONEY_COLUMNS.items():
        if table_name not in existing_tables:
            continue
        columns = {column["name"]: column["type"] for column in inspector.get_columns(table_name)}
        if any(isinstance(columns.get(name), Float) for name in money_column_names):
            tables_to_migrate.append(table_name)

    if not tables_to_migrate:
        return
    if db.engine.dialect.name != "sqlite":
        raise RuntimeError(
            "Legacy floating-point money columns require a database migration "
            f"for {db.engine.dialect.name}."
        )

    dialect = db.engine.dialect
    preparer = dialect.identifier_preparer
    connection = db.engine.raw_connection()
    cursor = connection.cursor()
    foreign_keys_enabled = cursor.execute("PRAGMA foreign_keys").fetchone()[0]

    try:
        cursor.execute("PRAGMA foreign_keys = OFF")
        cursor.execute("BEGIN IMMEDIATE")

        for table_name in tables_to_migrate:
            source_table = db.metadata.tables[table_name]
            temporary_name = f"_decimal_migration_{table_name}"
            migration_metadata = MetaData()
            for table in db.metadata.tables.values():
                table.to_metadata(migration_metadata)
            temporary_table = source_table.to_metadata(
                migration_metadata,
                name=temporary_name
            )
            cursor.execute(str(CreateTable(temporary_table).compile(dialect=dialect)))

            column_names = [column.name for column in source_table.columns]
            quoted_columns = ", ".join(preparer.quote(name) for name in column_names)
            source_name = preparer.quote(table_name)
            temporary_table_name = preparer.quote(temporary_name)
            select_cursor = connection.cursor()
            select_cursor.execute(f"SELECT {quoted_columns} FROM {source_name}")
            placeholders = ", ".join("?" for _ in column_names)
            insert_sql = (
                f"INSERT INTO {temporary_table_name} ({quoted_columns}) "
                f"VALUES ({placeholders})"
            )
            money_indexes = {
                column_names.index(name)
                for name in MONEY_COLUMNS[table_name]
                if name in column_names
            }

            while rows := select_cursor.fetchmany(500):
                converted_rows = []
                for row in rows:
                    values = list(row)
                    for index in money_indexes:
                        if values[index] is not None:
                            amount = Decimal(str(values[index])).quantize(
                                MONEY_QUANTUM,
                                rounding=ROUND_HALF_UP
                            )
                            values[index] = format(amount, "f")
                    converted_rows.append(values)
                cursor.executemany(insert_sql, converted_rows)
            select_cursor.close()

            cursor.execute(f"DROP TABLE {source_name}")
            cursor.execute(
                f"ALTER TABLE {temporary_table_name} "
                f"RENAME TO {source_name}"
            )
            for index in source_table.indexes:
                cursor.execute(str(CreateIndex(index).compile(dialect=dialect)))

        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        try:
            cursor.execute(f"PRAGMA foreign_keys = {int(foreign_keys_enabled)}")
        finally:
            cursor.close()
            connection.close()

    app.logger.info(
        "Migrated legacy floating-point money columns to decimal storage in: %s",
        ", ".join(tables_to_migrate)
    )


def add_column_to_table(table_name, column):
    """Add a missing model column to a SQLite table without making the DB read-only."""
    preparer = db.engine.dialect.identifier_preparer
    column_type = column.type.compile(dialect=db.engine.dialect)
    sql = (
        f"ALTER TABLE {preparer.quote(table_name)} "
        f"ADD COLUMN {preparer.quote(column.name)} {column_type}"
    )

    if column.server_default is not None:
        default_sql = str(column.server_default.arg)
        sql += f" DEFAULT {default_sql}"
        if not column.nullable:
            sql += " NOT NULL"

    with db.engine.begin() as connection:
        connection.execute(text(sql))


def evaluate_password_strength(password, student_id=None, name=None, email=None):
    """Return password strength and practical feedback for registration."""
    feedback = []
    score = 0
    normalized_password = (password or "").lower()

    if len(password) >= 12:
        score += 2
    elif len(password) >= 8:
        score += 1
    else:
        feedback.append("use at least 8 characters")

    checks = [
        (any(char.islower() for char in password), "add lowercase letters"),
        (any(char.isupper() for char in password), "add uppercase letters"),
        (any(char.isdigit() for char in password), "add at least one number"),
        (any(not char.isalnum() for char in password), "add a special character"),
    ]

    for passed, message in checks:
        if passed:
            score += 1
        else:
            feedback.append(message)

    personal_values = [student_id, name, email.split("@")[0] if email and "@" in email else email]
    for value in personal_values:
        value = (value or "").strip().lower()
        if value and len(value) >= 3 and value in normalized_password:
            score -= 1
            feedback.append("avoid using your name, student ID, or email in the password")
            break

    if normalized_password in COMMON_WEAK_PASSWORDS:
        score = 0
        feedback.append("avoid common passwords")

    if score >= 6:
        strength = "Strong"
    elif score >= 4:
        strength = "Medium"
    else:
        strength = "Weak"

    return strength, sorted(set(feedback))


def register_routes(app):
    """Register all application routes."""

    def send_2fa_email(email, code, purpose="verify your account"):
        """Send 2FA verification code via email."""
        if not app.config.get("MAIL_USERNAME") or not app.config.get("MAIL_PASSWORD"):
            app.logger.error("Email credentials are not configured for verification emails.")
            return False

        msg = Message(
            subject="Your MSU Canteen Account Verification Code",
            recipients=[email],
            body=f"Your verification code is: {code}\n\nPlease enter this code to {purpose}."
        )
        try:
            mail.send(msg)
            return True
        except Exception as exc:
            app.logger.error("Failed to send 2FA email: %s", exc)
            return False

    app.extensions["access_send_email"] = send_2fa_email

    def email_code_digest(code, user_id, purpose):
        value = f"{user_id}:{purpose}:{code}".encode("utf-8")
        return hmac.new(app.secret_key.encode("utf-8"), value, "sha256").hexdigest()

    def start_2fa(student, purpose, message, **extra_session_data):
        """Start an email 2FA challenge for a specific purpose."""
        code = f"{secrets.randbelow(1_000_000):06d}"
        if not send_2fa_email(student.email, code, message.lower()):
            return False

        session['2fa_code'] = email_code_digest(code, student.id, purpose)
        session['2fa_purpose'] = purpose
        session['pending_user_id'] = student.id
        for key, value in extra_session_data.items():
            session[key] = value

        if purpose == "registration":
            session["registration_code_sent_at"] = int(datetime.now(TICKET_TIMEZONE).timestamp())
        return True

    def is_stale_login(student):
        """Require 2FA when the previous login was at least a week ago."""
        if not student.last_login_at:
            return False
        return datetime.utcnow() - student.last_login_at >= timedelta(days=STALE_LOGIN_2FA_DAYS)

    def finish_login(student):
        student.last_login_at = datetime.utcnow()
        db.session.commit()
        login_user(student)

    def ensure_daily_meal_limit(student, cart_data, currency="USD"):
        if currency not in ORDER_CURRENCIES:
            raise ValueError("Unsupported order currency")

        limit = app.config["MAX_ORDER_ITEMS"]
        now = datetime.now(TICKET_TIMEZONE)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        start_utc = day_start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        end_utc = day_end.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        ordered_by_currency_and_meal = {
            (currency_code, meal_id): quantity
            for currency_code, meal_id, quantity in db.session.query(
                Order.currency,
                OrderItem.menu_item_id,
                func.coalesce(func.sum(OrderItem.quantity), 0)
            ).join(Order, Order.id == OrderItem.order_id).filter(
                Order.student_id == student.id,
                Order.paid_at.isnot(None),
                Order.created_at >= start_utc,
                Order.created_at < end_utc
            ).group_by(Order.currency, OrderItem.menu_item_id).all()
        }
        ordered_today = sum(ordered_by_currency_and_meal.values())
        cart_quantity = sum(cart_data.values())

        if ordered_today + cart_quantity > limit:
            raise ValueError(
                f"Daily meal limit of {limit} exceeded. You have ordered "
                f"{ordered_today} meals today and this cart contains "
                f"{cart_quantity}."
            )

        for item_id, quantity in cart_data.items():
            item = db.session.get(MenuItem, int(item_id))
            if not item:
                raise ValueError("Cart changed or contains unavailable items")
            currency_limit_enabled = (
                item.daily_limit_usd_enabled if currency == "USD"
                else item.daily_limit_zig_enabled
            )
            if not currency_limit_enabled:
                continue
            ordered_quantity = ordered_by_currency_and_meal.get((currency, item.id), 0)
            if ordered_quantity + quantity > item.daily_limit_per_user:
                currency_name = "ZiG" if currency == "ZWG" else "USD"
                raise ValueError(
                    f"Daily {currency_name} limit for {item.name} is "
                    f"{item.daily_limit_per_user}. You have already ordered "
                    f"{ordered_quantity} today and this cart contains "
                    f"{quantity}."
                )

    def start_checkout(student):
        checkout_token = session.get("checkout_csrf")
        if not checkout_token:
            raise ValueError("Checkout session expired. Please try again.")
        reference = sha256(f"{student.id}:{checkout_token}".encode()).hexdigest()[:32]
        previous = PaynowPayment.query.filter_by(reference=reference).first()
        if previous:
            return redirect(url_for("paynow.status", reference=previous.reference), code=303)
        active = PaynowPayment.query.filter_by(open_student_id=student.id).first()
        if active:
            return redirect(url_for("paynow.status", reference=active.reference), code=303)
        if "demo" not in app.blueprints and not paynow_configured():
            flash("Paynow sandbox checkout is unavailable. Please try again later.", "warning")
            return redirect(url_for("checkout"), code=303)
        cart_data = session.get("cart", {})
        if not cart_data or any(
            not isinstance(quantity, int) or not 1 <= quantity <= 10 or
            not (item := db.session.get(MenuItem, int(item_id))) or not item.is_available
            for item_id, quantity in cart_data.items()
        ):
            raise ValueError("Cart changed or contains unavailable items")
        ensure_daily_meal_limit(student, cart_data, "USD")
        if "demo" in app.blueprints:
            return begin_demo(student, cart_data)
        order_number = generate_order_number()
        total = ZERO_MONEY

        order = Order(
            order_number=order_number,
            payment_method="paynow",
            currency="USD",
            status="awaiting_payment",
            student_id=student.id,
            total_amount=ZERO_MONEY,
            notes=None
        )
        db.session.add(order)
        db.session.flush()

        for item_id, quantity in cart_data.items():
            item = MenuItem.query.get(int(item_id))
            if item and item.is_available and isinstance(quantity, int) and 1 <= quantity <= 10:
                subtotal = calculate_subtotal(item.price, quantity)
                total += subtotal
                db.session.add(OrderItem(
                    order_id=order.id,
                    menu_item_id=item.id,
                    quantity=quantity,
                    unit_price=item.price,
                    subtotal=subtotal
                ))

        order.total_amount = total
        payment = PaynowPayment(order=order, open_student_id=student.id, reference=reference)
        db.session.add(payment)
        prepare_notice(payment)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            active = PaynowPayment.query.filter(or_(
                PaynowPayment.open_student_id == student.id, PaynowPayment.reference == reference
            )).first()
            if active:
                return redirect(url_for("paynow.status", reference=active.reference), code=303)
            raise
        try:
            destination = register_payment(payment, session.pop("express_phone", None))
        except PaynowRejected:
            changed = PaynowPayment.query.filter_by(order_id=order.id, state="starting").update(
                {"state": "failed", "open_student_id": None}, synchronize_session=False
            )
            if changed:
                order.status = "cancelled"
            db.session.commit()
            if not changed:
                return redirect(url_for("paynow.status", reference=reference), code=303)
            session.pop("checkout_csrf", None)
            flash("Paynow could not start this payment. Your cart is available to retry.", "warning")
            return redirect(url_for("checkout"), code=303)
        except PaynowError:
            PaynowPayment.query.filter_by(order_id=order.id, state="starting").update(
                {"state": "uncertain"}, synchronize_session=False
            )
            db.session.commit()
            session.pop("cart", None)
            session.pop("checkout_csrf", None)
            return redirect(url_for("paynow.status", reference=reference), code=303)
        session.pop("cart", None)
        session.pop("checkout_csrf", None)
        return redirect(destination, code=303)

    @app.route("/")
    def index():
        if current_user.is_authenticated:
            return redirect_user_by_role(current_user)
        categories = Category.query.filter_by(
            is_active=True
        ).order_by(Category.display_order).all()
        featured_items = MenuItem.query.filter_by(
            is_available=True
        ).order_by(MenuItem.id).limit(3).all()
        return render_template(
            "index.html",
            categories=categories,
            featured_items=featured_items
        )

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if current_user.is_authenticated:
            return redirect_user_by_role(current_user)

        if request.method == "POST":
            require_csrf()
            account_type = request.form.get("account_type", "student").strip().lower()
            if account_type not in ["student", "visitor"]:
                account_type = "student"

            student_id = (request.form.get("student_id") or "").strip()
            name = (request.form.get("name") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            password = request.form.get("password")
            department = (request.form.get("department") or "").strip()
            phone = (request.form.get("phone") or "").strip()
            confirm_password = request.form.get("confirm_password")
            university_password = request.form.get("university_password") or ""

            if account_type == "student":
                try:
                    identity = UniversityIdentity(app.config).authenticate(email, university_password)
                except IdentityError as exc:
                    app.logger.info("University identity verification rejected during signup")
                    flash(str(exc), "danger")
                    return render_template("register.html")
                student_id = identity["sub"].strip()
                name = f"{identity['given_name'].strip()} {identity['family_name'].strip()}"
                email = identity["email"].strip().lower()
                department = identity["department"].strip()

            if account_type == "visitor":
                student_id = ""
                department = "Visitor"
            elif not student_id:
                flash("Please provide your Student ID.", "danger")
                return render_template("register.html")

            if not name or not email or not password:
                flash("Please fill in all required fields.", "danger")
                return render_template("register.html")

            if password != confirm_password:
                flash("Passwords do not match.", "danger")
                return render_template("register.html")

            strength, password_feedback = evaluate_password_strength(
                password,
                student_id=student_id,
                name=name,
                email=email
            )
            if strength == "Weak":
                flash(
                    "Password strength: Weak. Improve it by choosing a less predictable password: "
                    + "; ".join(password_feedback)
                    + ".",
                    "danger"
                )
                return render_template("register.html")
            if password_feedback:
                flash(
                    "Password strength: Medium. You can make it stronger if you "
                    + "; ".join(password_feedback)
                    + ".",
                    "warning"
                )

            existing_id = Student.query.filter_by(student_id=student_id).first() if account_type == "student" else None
            existing_email = Student.query.filter(func.lower(Student.email) == email).first()

            if (existing_email and existing_email.role == account_type and not existing_email.is_verified
                    and (account_type == "visitor" or existing_id == existing_email)
                    and check_password_hash(existing_email.password_hash, password)):
                if not start_2fa(existing_email, "registration", "complete your registration"):
                    flash("Unable to send verification email right now. Please try again later.", "danger")
                    return render_template("register.html")
                flash("Please check your email for the verification code.", "success")
                return redirect(url_for("verify_2fa"))

            if existing_id:
                flash("Student ID already registered.", "danger")
                return render_template("register.html")

            if existing_email:
                flash("Email already registered.", "danger")
                return render_template("register.html")

            student = Student(
                student_id=student_id or generate_system_user_id("visitor"),
                name=name,
                email=email,
                password_hash=generate_password_hash(password),
                department=department,
                phone=phone,
                role=account_type,
                is_verified=False
            )

            db.session.add(student)
            db.session.commit()

            if not start_2fa(
                student,
                "registration",
                "complete your registration"
            ):
                flash("Unable to send verification email right now. Please try again later.", "danger")
                return render_template("register.html")

            flash("Registration successful! Please check your email for the verification code.", "success")
            return redirect(url_for("verify_2fa"))

        return render_template("register.html")

    @app.route("/verify-2fa", methods=["GET", "POST"])
    def verify_2fa():
        purpose = session.get('2fa_purpose')

        if current_user.is_authenticated and purpose != "high_value_order":
            return redirect_user_by_role(current_user)

        if 'pending_user_id' not in session or '2fa_code' not in session:
            flash("No pending verification. Please register first.", "danger")
            return redirect(url_for("register"))

        if request.method == "POST":
            require_csrf()
            if purpose == "registration" and request.form.get("action") == "resend":
                student = db.session.get(Student, session["pending_user_id"])
                seconds_since_send = int(datetime.now(TICKET_TIMEZONE).timestamp()) - session.get("registration_code_sent_at", 0)
                if not student or student.is_verified:
                    flash("Please sign in to continue.", "warning")
                    return redirect(url_for("login"))
                if seconds_since_send < 60:
                    flash("Please wait one minute before requesting another code.", "warning")
                elif start_2fa(student, "registration", "complete your registration"):
                    flash("A new verification code was sent to your email.", "success")
                else:
                    flash("Unable to send a new code right now. Please try again later.", "danger")
                return redirect(url_for("verify_2fa"))

            entered_code = request.form.get("code")
            if entered_code and secrets.compare_digest(
                email_code_digest(entered_code, session['pending_user_id'], purpose), session['2fa_code']
            ):
                user_id = session['pending_user_id']
                student = Student.query.get(user_id)
                if student:
                    student.last_2fa_at = datetime.utcnow()

                    if purpose == "registration":
                        student.is_verified = True
                        finish_login(student)
                        success_message = "Verification successful! Welcome!"
                        redirect_response = redirect_user_by_role(student)
                    elif purpose == "stale_login":
                        finish_login(student)
                        success_message = "Verification successful. Welcome back!"
                        redirect_response = redirect_user_by_role(student)
                    elif purpose == "high_value_order":
                        if not current_user.is_authenticated or current_user.id != student.id:
                            flash("Please log in again before completing this order.", "danger")
                            return redirect(url_for("login"))
                        if session.get("cart") != session.get("pending_order_cart"):
                            flash("Cart changed during verification. Please check out again.", "danger")
                            session.pop("pending_order_cart", None)
                            return redirect(url_for("checkout"))
                        db.session.commit()
                        session.pop("2fa_code", None)
                        session.pop("pending_user_id", None)
                        session.pop("2fa_purpose", None)
                        session.pop("pending_order_cart", None)
                        try:
                            return start_checkout(student)
                        except ValueError as exc:
                            flash(str(exc), "danger")
                            return redirect(url_for("checkout"))
                    else:
                        flash("Unknown verification request. Please try again.", "danger")
                        return redirect(url_for("login"))

                    session.pop('2fa_code', None)
                    session.pop('pending_user_id', None)
                    session.pop('2fa_purpose', None)
                    session.pop('registration_code_sent_at', None)
                    session.pop('pending_order_cart', None)
                    flash(success_message, "success")
                    return redirect_response
                else:
                    flash("User not found.", "danger")
            else:
                flash("Invalid verification code.", "danger")

        return render_template("verify_2fa.html", purpose=purpose)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect_user_by_role(current_user)

        if request.method == "POST":
            require_csrf()
            login_input = (request.form.get("student_id") or request.form.get("email") or "").strip()
            password = request.form.get("password")

            if not login_input or not password:
                flash("Please provide your login credentials.", "danger")
                return render_template("login.html")

            if "@" in login_input:
                student = Student.query.filter(
                    func.lower(Student.email) == login_input.lower(),
                    Student.role.in_(["student", "visitor"])
                ).first()
            else:
                student = Student.query.filter(
                    Student.student_id == login_input,
                    Student.role.in_(["student", "visitor"])
                ).first()

            if student and check_password_hash(student.password_hash, password):
                if not student.is_verified:
                    if not start_2fa(
                        student,
                        "registration",
                        "verify your account"
                    ):
                        flash("Unable to send verification email right now. Please try again later.", "danger")
                        return render_template("login.html")
                    flash("Please verify your account first. Check your email for the code.", "warning")
                    return redirect(url_for("verify_2fa"))
                if is_stale_login(student):
                    if not start_2fa(
                        student,
                        "stale_login",
                        "confirm your login"
                    ):
                        flash("Unable to send verification email right now. Please try again later.", "danger")
                        return render_template("login.html")
                    flash("Please check your email for a verification code.", "warning")
                    return redirect(url_for("verify_2fa"))
                finish_login(student)
                flash("Logged in successfully!", "success")
                return redirect_user_by_role(student)

            flash("Invalid email/student ID or password.", "danger")

        return render_template("login.html")

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if current_user.is_authenticated:
            return redirect_user_by_role(current_user)

        if request.method == "POST":
            require_csrf()
            email = request.form.get("email", "").strip().lower()
            if not email:
                flash("Please enter your email address.", "danger")
                return render_template("forgot_password.html")

            student = Student.query.filter(
                func.lower(Student.email) == email, Student.role.in_(("student", "visitor"))
            ).first()
            if not student:
                flash("Those details don't match an account. Check them and try again.", "danger")
                return render_template("forgot_password.html")

            token = secrets.token_urlsafe(32)
            otp_code = f"{secrets.randbelow(1_000_000):06d}"
            PasswordResetToken.query.filter_by(student_id=student.id).delete()
            reset_request = PasswordResetToken(
                student_id=student.id,
                token=token,
                otp_code=otp_code,
                expires_at=datetime.utcnow() + timedelta(hours=1),
                otp_verified=False
            )
            db.session.add(reset_request)
            db.session.commit()

            if not send_2fa_email(student.email, otp_code, "reset your password"):
                db.session.delete(reset_request)
                db.session.commit()
                flash("Unable to send a verification email right now. Please try again later.", "danger")
                return render_template("forgot_password.html")

            session["password_reset_token"] = token
            return redirect(url_for("verify_otp_password_reset"))

        return render_template("forgot_password.html")

    @app.route("/verify-otp-password-reset", methods=["GET", "POST"])
    def verify_otp_password_reset():
        token = session.get("password_reset_token")
        reset_request = PasswordResetToken.query.filter_by(token=token).first() if token else None
        if not reset_request or reset_request.used_at or reset_request.is_expired():
            session.pop("password_reset_token", None)
            flash("Your password reset verification has expired. Please start again.", "warning")
            return redirect(url_for("forgot_password"))

        if request.method == "POST":
            require_csrf()
            entered_otp = request.form.get("otp", "").strip()
            if not entered_otp:
                flash("Please enter the verification code.", "danger")
                return render_template("verify_otp_password_reset.html")
            if not secrets.compare_digest(entered_otp, reset_request.otp_code or ""):
                flash("That verification code is incorrect. Please try again.", "danger")
                return render_template("verify_otp_password_reset.html")

            reset_request.otp_verified = True
            db.session.commit()
            flash("Your email has been verified. You can now choose a new password.", "success")
            return redirect(url_for("reset_password", token=reset_request.token))

        return render_template("verify_otp_password_reset.html")

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    def reset_password(token):
        if current_user.is_authenticated:
            return redirect_user_by_role(current_user)

        reset_request = PasswordResetToken.query.filter_by(token=token).first()
        if not reset_request:
            flash("That password reset link is invalid or has already been used.", "danger")
            return redirect(url_for("login"))

        if reset_request.used_at or reset_request.is_expired():
            flash("That password reset link has expired or is no longer valid.", "warning")
            return redirect(url_for("login"))

        if reset_request.otp_code and (
            not reset_request.otp_verified
            or session.get("password_reset_token") != reset_request.token
        ):
            flash("Please verify the email code before resetting your password.", "warning")
            return redirect(url_for("verify_otp_password_reset"))

        student = Student.query.get(reset_request.student_id)
        if not student or student.role in PRIVILEGED:
            flash("The account associated with this reset link could not be found.", "danger")
            return redirect(url_for("login"))

        if request.method == "POST":
            require_csrf()
            password = request.form.get("password")
            confirm_password = request.form.get("confirm_password")

            if not password or not confirm_password:
                flash("Please complete both password fields.", "danger")
                return render_template("reset_password.html", token=token, student=student)

            if password != confirm_password:
                flash("Passwords do not match.", "danger")
                return render_template("reset_password.html", token=token, student=student)

            strength, password_feedback = evaluate_password_strength(
                password,
                student_id=student.student_id,
                name=student.name,
                email=student.email
            )
            if strength == "Weak":
                flash(
                    "Password strength: Weak. Improve it by choosing a less predictable password: "
                    + "; ".join(password_feedback)
                    + ".",
                    "danger"
                )
                return render_template("reset_password.html", token=token, student=student)
            if password_feedback:
                flash(
                    "Password strength: Medium. You can make it stronger if you "
                    + "; ".join(password_feedback)
                    + ".",
                    "warning"
                )

            student.password_hash = generate_password_hash(password)
            reset_request.used_at = datetime.utcnow()
            db.session.commit()
            session.pop("password_reset_token", None)

            flash("Your password has been reset successfully. Please login with your new password.", "success")
            return redirect(url_for("login"))

        return render_template("reset_password.html", token=token, student=student)

    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        return privileged_login({"admin"}, "Admin Login", "access_key", redirect_user_by_role)

    @app.route("/manager/login", methods=["GET", "POST"])
    def manager_login():
        return redirect(url_for("staff_login"), code=303)

    @app.route("/staff/login", methods=["GET", "POST"])
    def staff_login():
        return privileged_login(STAFF_ROLES, "Staff Sign-in", "password", redirect_user_by_role)

    @app.post("/logout")
    @login_required
    def logout():
        require_csrf()
        session.pop("access_version", None)
        session.pop("account_access_csrf", None)
        logout_user()
        flash("You have been logged out.", "info")
        return redirect(url_for("login"))

    # ─────────────────────────────────────────────
    # DASHBOARDS  (all now include a link to menu)
    # ─────────────────────────────────────────────

    @app.route("/admin/dashboard")
    @login_required
    def admin_dashboard():
        if current_user.role != "admin":
            flash("Access denied. Admins only.", "danger")
            return redirect_user_by_role(current_user)

        total_students = Student.query.filter_by(role="student").count()
        total_visitors = Student.query.filter_by(role="visitor").count()
        total_staff = Student.query.filter_by(role="staff").count()
        total_orders = Order.query.count()
        total_menu_items = MenuItem.query.count()

        return render_template(
            "admin_dashboard.html",
            admins=Student.query.filter_by(role="admin").order_by(Student.email).all(),
            total_students=total_students,
            total_staff=total_staff,
            total_orders=total_orders,
            total_menu_items=total_menu_items
        )

    @app.route("/manager/dashboard")
    @login_required
    def manager_dashboard():
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        total_orders = Order.query.count()
        pending_orders = Order.query.filter_by(status="pending").count()
        completed_orders = Order.query.filter_by(status="completed").count()

        orders = Order.query.all()
        total_sales = sum(
            (order.total_amount for order in orders if order.paid_at and
             (not order.paynow_payment or order.paynow_payment.state == "paid")),
            start=ZERO_MONEY
        )

        return render_template(
            "manager_dashboard.html",
            total_orders=total_orders,
            pending_orders=pending_orders,
            completed_orders=completed_orders,
            total_sales=total_sales
        )

    @app.route("/staff/dashboard")
    @login_required
    def staff_dashboard():
        if current_user.role != "staff":
            flash("Access denied. Staff only.", "danger")
            return redirect_user_by_role(current_user)

        orders = Order.query.order_by(Order.created_at.desc()).all()
        return render_template("staff_dashboard.html", orders=orders)

    @app.template_global()
    def display_order_status(order):
        if "collection_now" not in g:
            g.collection_now = datetime.now(TICKET_TIMEZONE)
            g.collection_closes_at = open_until(g.collection_now)
        return collection_status(order, g.collection_now, g.collection_closes_at)

    def ticket_error(order):
        now = datetime.now(TICKET_TIMEZONE)
        return ticket_problem(order, now) or (
            None if open_until(now) else "Collection is closed. Please return during a scheduled collection window."
        )

    @app.route("/staff/serve")
    @login_required
    def serve_orders():
        if current_user.role != "staff":
            return redirect_user_by_role(current_user)
        token = secrets.token_urlsafe(32)
        session["serve_csrf"] = token
        return render_template("serve_orders.html", serve_csrf=token)

    @app.route("/staff/serve/verify", methods=["POST"])
    @login_required
    def verify_ticket():
        if current_user.role != "staff":
            return jsonify(error="Staff access required."), 403
        if request.headers.get("X-Serve-CSRF") != session.get("serve_csrf") or not session.get("serve_csrf"):
            return jsonify(error="Session expired. Reload this page."), 403
        data = request.get_json(silent=True) or {}
        scanned_value = str(data.get("code", "")).strip()
        code = scanned_value.upper()
        reg = str(data.get("registration", "")).strip()
        if not code or (data.get("mode") == "manual" and not reg):
            return jsonify(error="Enter both registration number and ticket code."), 400
        if data.get("mode") == "scan" and scanned_value.startswith("MSUT1."):
            payload = verify_ticket_payload(scanned_value, app.ticket_private_key.public_key())
            if not payload:
                return jsonify(error="Invalid ticket signature."), 400
            order = db.session.get(Order, payload["id"])
            if not order or order.ticket_code != payload.get("code") or order.student.student_id != payload.get("reg") or not order.ticket_started_at or payload.get("exp") not in (int(expiry_for(order.ticket_started_at, days).timestamp()) for days in range((order.ticket_extension_days or 0) + 1)):
                return jsonify(error="Ticket details do not match the server."), 400
        else:
            order = Order.query.filter_by(ticket_code=code).first()
        if order and reg and order.student.student_id.casefold() != reg.casefold():
            order = None
        error = ticket_error(order)
        if error:
            return jsonify(error=error), 400
        return jsonify(order_id=order.id, code=order.ticket_code,
                       registration=order.student.student_id,
                       items=[{"name": item.menu_item.name, "quantity": item.quantity} for item in order.items])

    @app.route("/staff/serve/approve", methods=["POST"])
    @login_required
    def approve_ticket():
        if current_user.role != "staff":
            return jsonify(error="Staff access required."), 403
        if request.headers.get("X-Serve-CSRF") != session.get("serve_csrf") or not session.get("serve_csrf"):
            return jsonify(error="Session expired. Reload this page."), 403
        data = request.get_json(silent=True) or {}
        code = str(data.get("code", "")).strip().upper()
        reg = str(data.get("registration", "")).strip()
        order = Order.query.filter_by(ticket_code=code).first()
        if order and order.student.student_id.casefold() != reg.casefold():
            order = None
        error = ticket_error(order)
        if error:
            return jsonify(error=error), 400
        order_id = order.id
        # A competing approval or cancellation must not collect the same ticket.
        changed = Order.query.filter(
            Order.id == order_id,
            Order.status.notin_(CLOSED_ORDER_STATES),
            Order.collected_at.is_(None),
            Order.paid_at.is_not(None),
            ~Order.paynow_payment.has(PaynowPayment.state != "paid"),
        ).update({
            "collected_at": datetime.utcnow(), "collected_by_id": current_user.id,
            "status": "completed"}, synchronize_session=False)
        if not changed:
            db.session.rollback()
            error = ticket_error(db.session.get(Order, order_id))
            return jsonify(error=error or "Order changed. Verify the ticket again."), 400
        db.session.commit()
        return jsonify(message="Meal collected successfully.")

    # ─────────────────────────────────────────────
    # MANAGER ROUTES  (Manager only)
    # ─────────────────────────────────────────────

    @app.route("/manager/meals")
    @login_required
    def manager_meals():
        """Display all menu items for management."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        page = request.args.get("page", 1, type=int)
        items = MenuItem.query.paginate(page=page, per_page=12)
        categories = Category.query.filter_by(is_active=True).all()

        return render_template(
            "manager_meals.html",
            items=items,
            categories=categories
        )

    @app.route("/manager/meal/add", methods=["GET", "POST"])
    @login_required
    def add_meal():
        """Add a new meal to the menu."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            price = request.form.get("price", "")
            category_id = request.form.get("category_id", type=int)
            try:
                daily_limit_per_user = int(request.form.get("daily_limit_per_user", ""))
            except (TypeError, ValueError):
                daily_limit_per_user = 0
            daily_limit_usd_enabled = request.form.get("daily_limit_usd_enabled") == "on"
            daily_limit_zig_enabled = request.form.get("daily_limit_zig_enabled") == "on"
            image_url = request.form.get("image_url", "").strip()
            preparation_time = request.form.get("preparation_time", 15, type=int)
            calories = request.form.get("calories", "", type=lambda x: int(x) if x else None)
            is_vegetarian = request.form.get("is_vegetarian") == "on"
            is_vegan = request.form.get("is_vegan") == "on"
            is_gluten_free = request.form.get("is_gluten_free") == "on"

            if not name or not price or not category_id:
                flash("Name, price, and category are required.", "danger")
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", categories=categories)

            if not 1 <= daily_limit_per_user <= app.config["MAX_ORDER_ITEMS"]:
                flash(
                    f"Daily meal limit must be between 1 and "
                    f"{app.config['MAX_ORDER_ITEMS']}.",
                    "danger"
                )
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", categories=categories)

            if not daily_limit_usd_enabled and not daily_limit_zig_enabled:
                flash("Apply the daily meal limit to at least one currency.", "danger")
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", categories=categories)

            try:
                price = parse_menu_price(price, name)
            except ValueError:
                flash("Price must be between $0.01 and $1.50 ($0.30 maximum for water).", "danger")
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", categories=categories)

            category = Category.query.get(category_id)
            if not category:
                flash("Invalid category selected.", "danger")
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", categories=categories)

            item = MenuItem(
                name=name,
                description=description,
                price=price,
                category_id=category_id,
                daily_limit_per_user=daily_limit_per_user,
                daily_limit_usd_enabled=daily_limit_usd_enabled,
                daily_limit_zig_enabled=daily_limit_zig_enabled,
                image_url=image_url if image_url else None,
                preparation_time=preparation_time,
                calories=calories,
                is_vegetarian=is_vegetarian,
                is_vegan=is_vegan,
                is_gluten_free=is_gluten_free,
                is_available=True
            )

            db.session.add(item)
            db.session.commit()

            flash(f"Meal '{name}' added successfully!", "success")
            return redirect(url_for("manager_meals"))

        categories = Category.query.filter_by(is_active=True).all()
        return render_template("manager_meal_form.html", categories=categories)

    @app.route("/manager/meal/<int:item_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_meal(item_id):
        """Edit an existing meal."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        item = MenuItem.query.get_or_404(item_id)

        if request.method == "POST":
            try:
                daily_limit_per_user = int(request.form.get("daily_limit_per_user", ""))
            except (TypeError, ValueError):
                daily_limit_per_user = 0
            if not 1 <= daily_limit_per_user <= app.config["MAX_ORDER_ITEMS"]:
                flash(
                    f"Daily meal limit must be between 1 and "
                    f"{app.config['MAX_ORDER_ITEMS']}.",
                    "danger"
                )
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", item=item, categories=categories)

            daily_limit_usd_enabled = request.form.get("daily_limit_usd_enabled") == "on"
            daily_limit_zig_enabled = request.form.get("daily_limit_zig_enabled") == "on"
            if not daily_limit_usd_enabled and not daily_limit_zig_enabled:
                flash("Apply the daily meal limit to at least one currency.", "danger")
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", item=item, categories=categories)

            item.name = request.form.get("name", "").strip() or item.name
            item.description = request.form.get("description", "").strip()
            item.daily_limit_per_user = daily_limit_per_user
            item.daily_limit_usd_enabled = daily_limit_usd_enabled
            item.daily_limit_zig_enabled = daily_limit_zig_enabled
            
            price = request.form.get("price", "")
            if price:
                try:
                    price = parse_menu_price(price, item.name)
                    item.price = price
                except ValueError:
                    flash("Price must be between $0.01 and $1.50 ($0.30 maximum for water).", "danger")
                    categories = Category.query.filter_by(is_active=True).all()
                    return render_template("manager_meal_form.html", item=item, categories=categories)

            category_id = request.form.get("category_id", type=int)
            if category_id:
                category = Category.query.get(category_id)
                if category:
                    item.category_id = category_id
                else:
                    flash("Invalid category selected.", "danger")
                    categories = Category.query.filter_by(is_active=True).all()
                    return render_template("manager_meal_form.html", item=item, categories=categories)

            item.image_url = request.form.get("image_url", "").strip() or None
            item.preparation_time = request.form.get("preparation_time", item.preparation_time, type=int)
            
            calories = request.form.get("calories", "")
            if calories:
                try:
                    item.calories = int(calories)
                except ValueError:
                    pass

            item.is_vegetarian = request.form.get("is_vegetarian") == "on"
            item.is_vegan = request.form.get("is_vegan") == "on"
            item.is_gluten_free = request.form.get("is_gluten_free") == "on"
            item.is_available = request.form.get("is_available") == "on"
            if item.name.casefold() == "water" and item.price > Decimal("0.30"):
                flash("Water cannot cost more than $0.30.", "danger")
                categories = Category.query.filter_by(is_active=True).all()
                return render_template("manager_meal_form.html", item=item, categories=categories)

            db.session.commit()
            flash(f"Meal '{item.name}' updated successfully!", "success")
            return redirect(url_for("manager_meals"))

        categories = Category.query.filter_by(is_active=True).all()
        return render_template("manager_meal_form.html", item=item, categories=categories)

    @app.route("/manager/meal/<int:item_id>/delete", methods=["POST"])
    @login_required
    def delete_meal(item_id):
        """Delete a meal from the menu."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        item = MenuItem.query.get_or_404(item_id)
        item_name = item.name

        db.session.delete(item)
        db.session.commit()

        flash(f"Meal '{item_name}' deleted successfully!", "success")
        return redirect(url_for("manager_meals"))

    @app.route("/manager/alerts")
    @login_required
    def manager_alerts():
        """Manage canteen alerts and announcements."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        alerts = Alert.query.order_by(Alert.created_at.desc()).all()
        return render_template("manager_alerts.html", alerts=alerts)

    @app.route("/manager/alert/create", methods=["POST"])
    @login_required
    def create_alert():
        """Create a new alert."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        title = request.form.get("title", "").strip()
        message = request.form.get("message", "").strip()
        alert_type = request.form.get("alert_type", "info")

        if not title or not message:
            flash("Title and message are required.", "danger")
            return redirect(url_for("manager_alerts"))

        if alert_type not in ["info", "warning", "urgent"]:
            alert_type = "info"

        alert = Alert(
            title=title,
            message=message,
            alert_type=alert_type,
            created_by=current_user.id,
            is_active=True
        )

        db.session.add(alert)
        db.session.commit()

        flash(f"Alert '{title}' created successfully!", "success")
        return redirect(url_for("manager_alerts"))

    @app.route("/manager/alert/<int:alert_id>/delete", methods=["POST"])
    @login_required
    def delete_alert(alert_id):
        """Delete an alert."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        alert = Alert.query.get_or_404(alert_id)
        alert_title = alert.title

        db.session.delete(alert)
        db.session.commit()

        flash(f"Alert '{alert_title}' deleted successfully!", "success")
        return redirect(url_for("manager_alerts"))

    @app.route("/manager/alert/<int:alert_id>/toggle", methods=["POST"])
    @login_required
    def toggle_alert(alert_id):
        """Toggle alert active status."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        alert = Alert.query.get_or_404(alert_id)
        alert.is_active = not alert.is_active
        db.session.commit()

        status = "activated" if alert.is_active else "deactivated"
        flash(f"Alert '{alert.title}' {status}!", "success")
        return redirect(url_for("manager_alerts"))

    @app.route("/manager/collection-timetable", methods=["GET", "POST"])
    @login_required
    def collection_timetable():
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        if request.method == "POST":
            token = session.get("collection_timetable_csrf")
            if not token or not secrets.compare_digest(token, request.form.get("csrf_token", "")):
                return "Session expired. Reload the timetable.", 403
            window_id = request.form.get("window_id", type=int)
            action = request.form.get("action")
            if action == "add":
                name = request.form.get("name", "").strip()
                if not 1 <= len(name) <= 60 or name.casefold() in {label.casefold() for label in DEFAULT_COLLECTION_NAMES}:
                    flash("Choose a name for the custom window that differs from the default names.", "danger")
                    return redirect(url_for("collection_timetable"))
                window = CollectionWindow(name=name)
            elif window_id is not None:
                window = db.get_or_404(CollectionWindow, window_id)
            else:
                return "Select an existing collection window.", 400

            if action == "delete":
                if window.name in DEFAULT_COLLECTION_NAMES:
                    return "Default collection windows cannot be removed.", 400
                db.session.add(StaffAuditEvent(actor_id=current_user.id, action="collection_window_removed",
                                              subject_id=window.id))
                db.session.delete(window)
                db.session.commit()
                flash("Custom collection window removed.", "success")
                return redirect(url_for("collection_timetable"))
            try:
                starts_at = time.fromisoformat(request.form.get("starts_at", ""))
                ends_at = time.fromisoformat(request.form.get("ends_at", ""))
                if starts_at == ends_at or any(
                    value.tzinfo or value.second or value.microsecond for value in (starts_at, ends_at)
                ):
                    raise ValueError
            except ValueError:
                flash("Select two different times.", "danger")
                return redirect(url_for("collection_timetable"))
            window.starts_at, window.ends_at = starts_at, ends_at
            db.session.add(window)
            try:
                db.session.flush()
                db.session.add(StaffAuditEvent(actor_id=current_user.id,
                                              action="collection_window_added" if action == "add" else "collection_window_updated",
                                              subject_id=window.id))
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash("That collection window already exists.", "warning")
            else:
                flash("Collection window saved.", "success")
            return redirect(url_for("collection_timetable"))

        if "collection_timetable_csrf" not in session:
            session["collection_timetable_csrf"] = secrets.token_urlsafe(32)
        windows = CollectionWindow.query.order_by(CollectionWindow.starts_at).all()
        return render_template("collection_timetable.html", windows=windows,
                               default_window_names=DEFAULT_COLLECTION_NAMES,
                               csrf_token=session["collection_timetable_csrf"])

    @app.route("/manager/orders/modify")
    @login_required
    def manager_modify_orders():
        """Search and manage orders, including replacing unavailable items."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        search_term = request.args.get("q", "").strip()
        status_filter = request.args.get("status", "pending")
        if status_filter not in ("", *ORDER_STATUSES):
            status_filter = "pending"

        orders_query = Order.query
        if search_term:
            orders_query = orders_query.filter(
                Order.order_number.ilike(f"%{search_term}%")
            )
            status_filter = ""
        orders = orders_query.order_by(Order.created_at.desc()).all()
        if status_filter:
            orders = [order for order in orders if display_order_status(order) == status_filter]

        available_items = MenuItem.query.filter_by(is_available=True).all()
        session["manager_order_csrf"] = secrets.token_urlsafe(32)
        return render_template(
            "manager_modify_orders.html",
            orders=orders,
            available_items=available_items,
            manager_order_csrf=session["manager_order_csrf"],
            ticket_expiry=lambda order: expiry_for(order.ticket_started_at, order.ticket_extension_days or 0),
            can_extend_ticket=lambda order: order.paid_at and order.ticket_code and not order.collected_at
                and order.status not in ("completed", "cancelled") and not order.ticket_extension_days
                and order.ticket_started_at and datetime.now(TICKET_TIMEZONE) < expiry_for(order.ticket_started_at, 1),
            status_filter=status_filter,
            search_term=search_term,
            order_statuses=MANUAL_ORDER_STATUSES
        )

    @app.route("/manager/order/<int:order_id>/status", methods=["POST"])
    @login_required
    def update_order_status(order_id):
        """Update an order's status, including reopening completed orders."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        order = Order.query.get_or_404(order_id)
        if order.paynow_payment and order.paynow_payment.state != "paid":
            flash("Manage payment changes through Paynow before changing this order.", "warning")
            return redirect(url_for("manager_modify_orders", q=order.order_number))
        new_status = request.form.get("status", "").strip()
        if new_status not in MANUAL_ORDER_STATUSES:
            flash("Select a valid order status.", "danger")
            return redirect(url_for("manager_modify_orders", q=order.order_number))

        previous_status = order.status
        if order.collected_at and new_status != "completed":
            flash("Collected orders cannot be reopened.", "danger")
            return redirect(url_for("manager_modify_orders", q=order.order_number))
        order.status = new_status
        db.session.commit()

        flash(
            f"Order {order.order_number} status changed from "
            f"{previous_status.title()} to {new_status.title()}.",
            "success"
        )
        search_term = request.form.get("order_search", "").strip()
        if search_term:
            return redirect(url_for("manager_modify_orders", q=search_term))
        return redirect(url_for("manager_modify_orders", status=new_status))

    @app.route("/manager/order/<int:order_id>/modify-items", methods=["POST"])
    @login_required
    def modify_order_items(order_id):
        """Edit each meal and quantity in an order."""
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)

        order = Order.query.get_or_404(order_id)
        if order.paynow_payment:
            flash("Manage payment changes through Paynow before changing this order.", "warning")
            return redirect(url_for("manager_modify_orders", q=order.order_number))
        if not session.get("manager_order_csrf") or not secrets.compare_digest(request.form.get("manager_order_csrf", ""), session["manager_order_csrf"]):
            flash("Manager session expired. Reload the order page.", "danger")
            return redirect(url_for("manager_modify_orders", q=order.order_number))
        if order.collected_at or order.status in ("completed", "cancelled"):
            flash("Collected, completed, or cancelled orders cannot be edited.", "danger")
            return redirect(url_for("manager_modify_orders", q=order.order_number))

        changes = []
        for order_item in order.items:
            try:
                new_item_id = int(request.form.get(f"meal_{order_item.id}"))
                quantity = int(request.form.get(f"quantity_{order_item.id}"))
            except (TypeError, ValueError):
                flash("Select a valid meal and quantity for every item.", "danger")
                return redirect(url_for("manager_modify_orders", q=order.order_number))
            new_item = db.session.get(MenuItem, new_item_id)
            if (not new_item or not 1 <= quantity <= 10 or
                    (not new_item.is_available and new_item.id != order_item.menu_item_id)):
                flash("Select an available meal and a quantity from 1 to 10.", "danger")
                return redirect(url_for("manager_modify_orders", q=order.order_number))
            changes.append((order_item, new_item, quantity))

        for order_item, new_item, quantity in changes:
            order_item.menu_item_id = new_item.id
            order_item.quantity = quantity
            order_item.unit_price = new_item.price
            order_item.subtotal = calculate_subtotal(new_item.price, quantity)

        order.total_amount = sum(
            (item.subtotal for item in order.items),
            start=ZERO_MONEY
        )
        db.session.commit()
        flash("Order meals and quantities updated.", "success")
        return redirect(url_for("manager_modify_orders", q=order.order_number))

    @app.route("/manager/order/<int:order_id>/extend-ticket", methods=["POST"])
    @login_required
    def extend_ticket(order_id):
        if current_user.role != "manager":
            flash("Access denied. Managers only.", "danger")
            return redirect_user_by_role(current_user)
        order = Order.query.get_or_404(order_id)
        if not session.get("manager_order_csrf") or not secrets.compare_digest(request.form.get("manager_order_csrf", ""), session["manager_order_csrf"]):
            flash("Manager session expired. Reload the order page.", "danger")
            return redirect(url_for("manager_modify_orders", q=order.order_number))
        if (not order.paid_at or not order.ticket_code or order.collected_at or
                order.status in ("completed", "cancelled") or order.ticket_extension_days or
                not order.ticket_started_at or datetime.now(TICKET_TIMEZONE) >= expiry_for(order.ticket_started_at, 1)):
            flash("This ticket cannot be extended.", "danger")
            return redirect(url_for("manager_modify_orders", q=order.order_number))
        order.ticket_extension_days = 1
        db.session.commit()
        flash("Ticket extended by one day. The holder will see the new expiry on their ticket.", "success")
        return redirect(url_for("manager_modify_orders", q=order.order_number))

    # ─────────────────────────────────────────────
    # MENU  (accessible to ALL authenticated roles)
    # ─────────────────────────────────────────────

    @app.route("/menu")
    def menu():
        category_id = request.args.get("category", type=int)
        search_query = request.args.get("q", "").strip()
        items_query = MenuItem.query.filter_by(is_available=True)

        if category_id:
            items_query = items_query.filter_by(category_id=category_id)
        if search_query:
            items_query = items_query.filter(
                MenuItem.name.ilike(f"%{search_query}%")
            )
        items = items_query.all()

        categories = Category.query.filter_by(
            is_active=True
        ).order_by(Category.display_order).all()

        return render_template(
            "menu.html",
            items=items,
            categories=categories,
            selected_category=category_id,
            search_query=search_query,
            cart_summary=build_cart_summary()
        )

    @app.route("/menu/<int:item_id>")
    def menu_item_detail(item_id):
        item = MenuItem.query.get_or_404(item_id)
        return render_template("item_detail.html", item=item)

    # ─────────────────────────────────────────────
    # CART  (students only for placing orders)
    # ─────────────────────────────────────────────

    def build_cart_summary():
        cart_data = session.get("cart", {})
        items = []
        total = ZERO_MONEY
        count = 0

        for item_id, quantity in cart_data.items():
            try:
                item_id = int(item_id)
            except (TypeError, ValueError):
                continue
            if not isinstance(quantity, int) or not 1 <= quantity <= 10:
                continue
            item = db.session.get(MenuItem, item_id)
            if item and item.is_available:
                subtotal = calculate_subtotal(item.price, quantity)
                items.append({
                    "id": item.id,
                    "name": item.name,
                    "quantity": quantity,
                    "subtotal": subtotal,
                    "unit_price": item.price,
                })
                total += subtotal
                count += quantity

        return {"items": items, "total": total.quantize(MONEY_QUANTUM), "count": count}

    def cart_json_response(message=None, status=200):
        response = build_cart_summary()
        if message:
            response["message"] = message
        return jsonify(response), status

    def wants_cart_json():
        return request.headers.get("X-Requested-With") == "XMLHttpRequest"

    @app.route("/cart")
    def cart():
        cart_data = session.get("cart", {})
        cart_items = []
        total = ZERO_MONEY

        for item_id, quantity in cart_data.items():
            item = MenuItem.query.get(int(item_id))
            if item and item.is_available:
                subtotal = calculate_subtotal(item.price, quantity)
                cart_items.append({"item": item, "quantity": quantity, "subtotal": subtotal})
                total += subtotal

        return render_template("cart.html", cart_items=cart_items, total=total)

    @app.route("/cart/add/<int:item_id>", methods=["POST"])
    def add_to_cart(item_id):
        item = MenuItem.query.get_or_404(item_id)
        menu_url = url_for("menu", category=request.args.get("category"), q=request.args.get("q"))

        if not item.is_available:
            if wants_cart_json():
                return jsonify(error="This item is currently unavailable."), 400
            flash("This item is currently unavailable.", "danger")
            return redirect(menu_url)

        quantity = request.form.get("quantity", 1, type=int)
        if quantity is None or not 1 <= quantity <= 10:
            if wants_cart_json():
                return jsonify(error="Choose a quantity from 1 to 10."), 400
            flash("Choose a quantity from 1 to 10.", "danger")
            return redirect(menu_url)
        cart_data = session.get("cart", {})
        cart_data[str(item_id)] = min(10, cart_data.get(str(item_id), 0) + quantity)
        session["cart"] = cart_data

        if wants_cart_json():
            return cart_json_response(f"{item.name} added to cart.")
        flash(f"{item.name} added to cart!", "success")
        return redirect(menu_url)

    @app.route("/cart/update/<int:item_id>", methods=["POST"])
    def update_cart(item_id):
        try:
            quantity = int(request.form.get("quantity", "0"))
        except (TypeError, ValueError):
            quantity = -1
        if quantity < 0 or quantity > 10:
            if wants_cart_json():
                return jsonify(error="Choose a quantity from 1 to 10."), 400
            flash("Choose a quantity from 1 to 10.", "danger")
            return redirect(url_for("cart"))
        cart_data = session.get("cart", {})

        if quantity > 0:
            item = db.session.get(MenuItem, item_id)
            if not item or not item.is_available:
                if wants_cart_json():
                    return jsonify(error="This item is currently unavailable."), 400
                flash("This item is currently unavailable.", "danger")
                return redirect(url_for("cart"))
            cart_data[str(item_id)] = quantity
        else:
            cart_data.pop(str(item_id), None)

        session["cart"] = cart_data
        if wants_cart_json():
            return cart_json_response("Cart updated.")
        flash("Cart updated.", "success")
        return redirect(url_for("cart"))

    @app.route("/cart/remove/<int:item_id>", methods=["POST"])
    def remove_from_cart(item_id):
        cart_data = session.get("cart", {})
        cart_data.pop(str(item_id), None)
        session["cart"] = cart_data
        if wants_cart_json():
            return cart_json_response("Item removed from cart.")
        flash("Item removed from cart.", "info")
        return redirect(url_for("cart"))

    @app.route("/cart/clear", methods=["POST"])
    def clear_cart():
        session.pop("cart", None)
        if wants_cart_json():
            return cart_json_response("Cart cleared.")
        flash("Cart cleared.", "info")
        return redirect(url_for("cart"))

    @app.route("/checkout", methods=["GET", "POST"])
    @login_required
    def checkout():
        if current_user.role not in ["student", "visitor"]:
            flash("Only students and visitors can place orders.", "danger")
            return redirect_user_by_role(current_user)

        active = PaynowPayment.query.filter_by(open_student_id=current_user.id).first()
        cart_data = session.get("cart", {})
        if active and not cart_data:
            return redirect(url_for("paynow.status", reference=active.reference), code=303)

        if not cart_data:
            flash("Your cart is empty.", "warning")
            return redirect(url_for("menu"))

        total = ZERO_MONEY
        order_items = []

        for item_id, quantity in cart_data.items():
            item = MenuItem.query.get(int(item_id))
            if item and item.is_available and isinstance(quantity, int) and 1 <= quantity <= 10:
                subtotal = calculate_subtotal(item.price, quantity)
                order_items.append({"item": item, "quantity": quantity, "subtotal": subtotal})
                total += subtotal

        if not order_items or len(order_items) != len(cart_data):
            flash("Some cart items are unavailable. Review your cart before paying.", "danger")
            return redirect(url_for("cart"))

        if request.method == "POST":
            if not session.get("checkout_csrf") or not secrets.compare_digest(request.form.get("checkout_csrf", ""), session["checkout_csrf"]):
                flash("Checkout session expired. Please try again.", "danger")
                return redirect(url_for("checkout"))
            currency = "USD"
            if "demo" not in app.blueprints and not paynow_configured():
                flash("Paynow sandbox checkout is unavailable.", "warning")
                return redirect(url_for("checkout"))
            try:
                ensure_daily_meal_limit(current_user, cart_data, currency)
            except ValueError as exc:
                flash(str(exc), "danger")
                return redirect(url_for("checkout"))
            session.pop("express_phone", None)
            if app.config["EXPRESS_TEST"]:
                choice = request.form.get("payment_option")
                if choice in ECOCASH_TEST_NUMBERS:
                    session["express_phone"] = choice
                elif choice != "hosted":
                    flash("Select a Paynow payment option.", "warning")
                    return redirect(url_for("checkout"))
            if "demo" in app.blueprints:
                method = request.form.get("method")
                if method not in METHODS:
                    flash("Choose a payment method.", "warning")
                    return redirect(url_for("checkout"))
                session["demo_method"] = method
            if active:
                if (not session.get("express_phone") or not active.browser_url
                        or request.form.get("replace_hosted") != active.reference):
                    return redirect(url_for("paynow.status", reference=active.reference), code=303)
                try:
                    if not release_hosted(active, reconcile(active)):
                        return redirect(url_for("paynow.status", reference=active.reference), code=303)
                except PaynowError:
                    flash("Could not verify the earlier payment. No new payment was started.", "warning")
                    return redirect(url_for("checkout"))
            if total > HIGH_VALUE_ORDER_LIMIT:
                if not start_2fa(
                    current_user,
                    "high_value_order",
                    f"confirm your ${total:.2f} order",
                    pending_order_cart=dict(cart_data)
                ):
                    flash("Unable to send verification email right now. Please try again later.", "danger")
                    return render_template("checkout.html", order_items=order_items, total=total, checkout_csrf=session["checkout_csrf"])
                flash("Please verify this order with the code sent to your email.", "warning")
                return redirect(url_for("verify_2fa"))

            try:
                return start_checkout(current_user)
            except ValueError as exc:
                flash(str(exc), "danger")
                return redirect(url_for("checkout"))

        session.setdefault("checkout_csrf", secrets.token_urlsafe(32))
        return render_template("checkout.html", active=active, order_items=order_items, total=total, checkout_csrf=session["checkout_csrf"])

    @app.route("/order/<int:order_id>")
    @login_required
    def order_confirmation(order_id):
        order = Order.query.get_or_404(order_id)

        if current_user.role in ["student", "visitor"] and order.student_id != current_user.id:
            flash("Access denied.", "danger")
            return redirect(url_for("menu"))

        signed_ticket = issue_ticket(order, app.ticket_private_key) if order.paid_at and order.ticket_code and (not order.paynow_payment or order.paynow_payment.state == "paid") else None
        expires_at = expiry_for(order.ticket_started_at, order.ticket_extension_days or 0) if signed_ticket else None
        return render_template("order_confirmation.html", order=order, signed_ticket=signed_ticket, expires_at=expires_at)

    @app.route("/orders")
    @login_required
    def my_orders():
        search_term = request.args.get("q", "").strip()
        page = max(request.args.get("page", 1, type=int), 1)

        if current_user.role in ["student", "visitor"]:
            orders_query = Order.query.filter_by(
                student_id=current_user.id
            )
        else:
            orders_query = Order.query

        for token in search_term.split():
            matches = [
                Order.order_number.ilike(f"%{token}%"),
                Order.ticket_code.ilike(f"%{token}%"),
                cast(Order.created_at, String).ilike(f"%{token}%"),
                cast(Order.total_amount, String).ilike(f"%{token.lstrip('$')}%"),
            ]
            month = next(
                (
                    value for value in range(1, 13)
                    if token.casefold() in {
                        month_name[value].casefold(), month_abbr[value].casefold()
                    }
                ),
                None,
            )
            if month:
                matches.append(extract("month", Order.created_at) == month)
            amount_token = token.replace("$", "").replace(",", "")
            try:
                amount = Decimal(amount_token)
                if amount.is_finite():
                    matches.append(Order.total_amount == amount)
            except InvalidOperation:
                pass
            orders_query = orders_query.filter(or_(*matches))

        orders = orders_query.order_by(Order.created_at.desc()).paginate(
            page=page, per_page=10, error_out=False
        )

        return render_template(
            "my_orders.html", orders=orders, search_term=search_term
        )

    @app.route("/order/<int:order_id>/status")
    @login_required
    def order_status(order_id):
        order = Order.query.get_or_404(order_id)

        if current_user.role in ["student", "visitor"] and order.student_id != current_user.id:
            return jsonify({"error": "Access denied"}), 403

        return jsonify({"order_number": order.order_number, "status": display_order_status(order)})

    @app.route("/order/<int:order_id>/feedback", methods=["GET", "POST"])
    @login_required
    def submit_feedback(order_id):
        if current_user.role not in ["student", "visitor"]:
            flash("Only students and visitors can submit feedback.", "danger")
            return redirect_user_by_role(current_user)

        order = Order.query.get_or_404(order_id)

        if order.student_id != current_user.id:
            flash("Access denied.", "danger")
            return redirect(url_for("menu"))

        if order.status != "completed":
            flash("You can only provide feedback for completed orders.", "warning")
            return redirect(url_for("my_orders"))

        if order.feedback:
            flash("Feedback already submitted for this order.", "info")
            return redirect(url_for("my_orders"))

        if request.method == "POST":
            rating = int(request.form.get("rating"))
            comment = request.form.get("comment")

            feedback = Feedback(
                order_id=order.id,
                rating=rating,
                comment=comment
            )

            db.session.add(feedback)
            db.session.commit()

            flash("Thank you for your feedback!", "success")
            return redirect(url_for("my_orders"))

        return render_template("feedback.html", order=order)

    @app.route("/api/menu")
    def api_menu():
        items = MenuItem.query.filter_by(is_available=True).all()
        return jsonify([item.to_dict() for item in items])

    @app.route("/api/categories")
    def api_categories():
        categories = Category.query.filter_by(
            is_active=True
        ).order_by(Category.display_order).all()
        return jsonify([category.to_dict() for category in categories])


# ─────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────

def redirect_user_by_role(user):
    """Redirect logged-in users to the correct dashboard."""
    if user.role == "admin":
        return redirect(url_for("admin_dashboard"))
    if user.role == "manager":
        return redirect(url_for("manager_dashboard"))
    if user.role == "staff":
        return redirect(url_for("staff_dashboard"))
    return redirect(url_for("menu"))


def generate_system_user_id(role):
    """Generate a short unique ID for admin, manager, and staff accounts."""
    prefix = role.upper()[:5]
    while True:
        random_suffix = "".join(random.choices(string.digits, k=6))
        generated_id = f"{prefix}{random_suffix}"
        if not Student.query.filter_by(student_id=generated_id).first():
            return generated_id


def generate_order_number():
    """Generate a unique cafeteria order number."""
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M")
    random_suffix = "".join(random.choices(string.digits, k=4))
    return f"MSU-{timestamp}-{random_suffix}"


def seed_database():
    """Seed and refresh the affordable Zimbabwean canteen menu."""
    categories = [
        Category(name="Main Meals", description="Hearty main dishes", icon="utensils", display_order=1),
        Category(name="Fast Food", description="Quick bites and snacks", icon="hamburger", display_order=2),
        Category(name="Beverages", description="Drinks and refreshments", icon="coffee", display_order=3),
        Category(name="Snacks", description="Light snacks and treats", icon="cookie", display_order=4),
        Category(name="Vegetarian", description="Vegetarian options", icon="leaf", display_order=5),
    ]
    if not Category.query.first():
        db.session.add_all(categories)
        db.session.flush()

    menu = {
        "Chicken Stew": (Decimal("1.50"), "Chicken stew served with sadza", "Main Meals"),
        "Beef Sadza": (Decimal("1.50"), "Sadza with beef stew and vegetables", "Main Meals"),
        "Rice and Stew": (Decimal("1.20"), "Rice with vegetable stew", "Main Meals"),
        "Sadza and Beans": (Decimal("0.80"), "Sadza with sugar beans and vegetables", "Main Meals"),
        "Sadza and Vegetables": (Decimal("0.70"), "Sadza with seasonal greens", "Vegetarian"),
        "Rice and Chicken": (Decimal("1.50"), "Rice with chicken stew", "Main Meals"),
        "Maputi": (Decimal("0.40"), "Roasted maize snack", "Snacks"),
        "Fried Chips": (Decimal("0.80"), "Freshly fried potato chips", "Snacks"),
        "Samosa": (Decimal("0.50"), "Vegetable samosa", "Snacks"),
        "Banana": (Decimal("0.30"), "Fresh banana", "Snacks"),
        "Tea": (Decimal("0.30"), "Hot tea", "Beverages"),
        "Water": (Decimal("0.30"), "Bottled water 500ml", "Beverages"),
        "Bean Stew": (Decimal("1.00"), "Sugar beans served with rice", "Vegetarian"),
    }
    category_ids = {category.name: category.id for category in Category.query.all()}
    retired_items = {"Fish and Chips", "Pasta Carbonara", "Hamburger", "Chicken Wrap",
                     "Pizza Slice", "Hot Dog", "Fresh Juice", "Coffee", "Soft Drink",
                     "Sandwich", "Fruit Salad", "Vegetable Curry", "Veggie Burger"}
    for item in MenuItem.query.all():
        if item.name in menu:
            price, description, category = menu[item.name]
            if item.price > Decimal("1.50") or (
                item.name == "Water" and item.price != Decimal("0.30")
            ):
                item.price = price
            item.description = description
            item.category_id = category_ids[category]
        elif item.name in retired_items:
            if item.order_items.count():
                item.is_available = False
            else:
                db.session.delete(item)
        elif item.price > Decimal("1.50"):
            item.is_available = False
    for name, (price, description, category) in menu.items():
        if not MenuItem.query.filter_by(name=name).first():
            db.session.add(MenuItem(name=name, price=price, description=description,
                                    category_id=category_ids[category], is_available=True))
    db.session.commit()


def run_collection_notifications(app):
    while True:
        try:
            with app.app_context():
                send_payment_notices(mail)
                send_collection_reminders(app, mail)
        except Exception:
            app.logger.exception("Canteen notification worker failed")
        sleep(30)


def start_local_postgres():
    root = Path(__file__).resolve().parent
    launcher = root / "instance" / "start-postgres.bat"
    if (os.name != "nt" or os.environ.get("DATABASE_URL") or
            not (launcher.parent / "postgres.url").is_file() or not launcher.is_file()):
        return
    subprocess.run(
        ["cmd.exe", "/d", "/c", "call", str(launcher.relative_to(root))],
        cwd=root, check=True, timeout=45,
    )


if __name__ == "__main__":
    if not is_running_from_reloader():
        try:
            start_local_postgres()
        except (OSError, subprocess.SubprocessError):
            raise SystemExit("Could not start local PostgreSQL. Check instance/postgres/server.log.") from None
    try:
        app = create_app()
    except OperationalError:
        raise SystemExit("Could not connect to the configured database. Check that it is running and verify your database settings.") from None
    # A tunnel must never expose the development debugger.
    if app.debug and app.config["PAYMENT_MODE"] == "paynow" and app.config["PAYNOW_PUBLIC_URL"]:
        app.debug = False
        Thread(target=run_collection_notifications, args=(app,), daemon=True).start()
        app.run(host="127.0.0.1", port=5000, use_reloader=False)
    else:
        if is_running_from_reloader():
            Thread(target=run_collection_notifications, args=(app,), daemon=True).start()
        app.run(host="0.0.0.0", port=5000)
