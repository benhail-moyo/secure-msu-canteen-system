from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from datetime import datetime

db = SQLAlchemy()


class Student(UserMixin, db.Model):
    __tablename__ = "students"

    id = db.Column(db.Integer, primary_key=True)

    student_id = db.Column(db.String(20), unique=True, nullable=False, index=True)

    name = db.Column(db.String(100), nullable=False, default="System User")

    email = db.Column(db.String(120), unique=True, nullable=False, index=True)

    password_hash = db.Column(db.String(256), nullable=False)

    department = db.Column(db.String(100))

    phone = db.Column(db.String(20))

    role = db.Column(db.String(20), default="student", nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    is_active = db.Column(db.Boolean, default=True)

    is_verified = db.Column(db.Boolean, default=False)

    last_login_at = db.Column(db.DateTime)

    last_2fa_at = db.Column(db.DateTime)
    access_version = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    def __repr__(self):
        return f"<Student {self.email} - {self.role}>"

    def to_dict(self):
        return {
            "id": self.id,
            "student_id": self.student_id,
            "name": self.name,
            "email": self.email,
            "department": self.department,
            "role": self.role
        }


class Category(db.Model):
    __tablename__ = "categories"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(50), unique=True, nullable=False)

    description = db.Column(db.String(200))

    icon = db.Column(db.String(50), default="food")

    display_order = db.Column(db.Integer, default=0)

    is_active = db.Column(db.Boolean, default=True)

    items = db.relationship("MenuItem", backref="category", lazy="dynamic")

    def __repr__(self):
        return f"<Category {self.name}>"

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "icon": self.icon
        }


class MenuItem(db.Model):
    __tablename__ = "menu_items"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(100), nullable=False)

    description = db.Column(db.Text)

    price = db.Column(db.Numeric(10, 2), nullable=False)

    category_id = db.Column(
        db.Integer,
        db.ForeignKey("categories.id"),
        nullable=False
    )

    image_url = db.Column(db.String(200))

    is_available = db.Column(db.Boolean, default=True)

    daily_limit_per_user = db.Column(
        db.Integer,
        nullable=False,
        default=20,
        server_default="20"
    )
    daily_limit_usd_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default="1"
    )
    daily_limit_zig_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default="1"
    )

    preparation_time = db.Column(db.Integer, default=15)

    calories = db.Column(db.Integer)

    is_vegetarian = db.Column(db.Boolean, default=False)

    is_vegan = db.Column(db.Boolean, default=False)

    is_gluten_free = db.Column(db.Boolean, default=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    order_items = db.relationship("OrderItem", backref="menu_item", lazy="dynamic")

    def __repr__(self):
        return f"<MenuItem {self.name}>"

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "price": self.price,
            "category": self.category.name if self.category else None,
            "image_url": self.image_url,
            "preparation_time": self.preparation_time,
            "calories": self.calories,
            "is_vegetarian": self.is_vegetarian,
            "is_vegan": self.is_vegan,
            "is_gluten_free": self.is_gluten_free
        }


class CollectionWindow(db.Model):
    __tablename__ = "collection_windows"
    __table_args__ = (db.UniqueConstraint("weekday", "starts_at", "ends_at"),)

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False)
    weekday = db.Column(db.Integer, nullable=False, default=7)
    starts_at = db.Column(db.Time, nullable=False)
    ends_at = db.Column(db.Time, nullable=False)


class CollectionNotice(db.Model):
    __tablename__ = "collection_notices"

    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    attempted_at = db.Column(db.DateTime, nullable=False)
    sent_at = db.Column(db.DateTime)


class Order(db.Model):
    __tablename__ = "orders"

    id = db.Column(db.Integer, primary_key=True)

    order_number = db.Column(db.String(32), unique=True, nullable=False, index=True)
    ticket_code = db.Column(db.String(32), unique=True, index=True)
    ticket_extension_days = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    payment_method = db.Column(db.String(30))
    currency = db.Column(db.String(3), nullable=False, default="USD", server_default="'USD'")
    paid_at = db.Column(db.DateTime)
    collected_at = db.Column(db.DateTime)
    collected_by_id = db.Column(db.Integer, db.ForeignKey("students.id"))

    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id"),
        nullable=False
    )

    status = db.Column(db.String(20), default="pending", index=True)

    total_amount = db.Column(db.Numeric(12, 2), nullable=False)

    notes = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow
    )

    estimated_ready_time = db.Column(db.DateTime)

    student = db.relationship("Student", foreign_keys=[student_id], backref="orders")

    items = db.relationship(
        "OrderItem",
        backref="order",
        lazy="dynamic",
        cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<Order {self.order_number}>"

    @property
    def ticket_started_at(self):
        return self.paid_at if self.payment_method == "paynow" else self.created_at

    def to_dict(self):
        return {
            "id": self.id,
            "order_number": self.order_number,
            "student": self.student.to_dict() if self.student else None,
            "status": self.status,
            "total_amount": self.total_amount,
            "currency": self.currency,
            "items": [item.to_dict() for item in self.items],
            "created_at": self.created_at.isoformat() if self.created_at else None
        }


class PaynowPayment(db.Model):
    __tablename__ = "paynow_payments"

    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), primary_key=True)
    open_student_id = db.Column(db.Integer, db.ForeignKey("students.id"), unique=True)
    reference = db.Column(db.String(32), nullable=False, unique=True)
    provider_reference = db.Column(db.String(80), unique=True)
    browser_url = db.Column(db.Text)
    poll_url = db.Column(db.Text)
    state = db.Column(db.String(24), nullable=False, default="starting")
    order = db.relationship("Order", backref=db.backref("paynow_payment", uselist=False))


class PaymentNotice(db.Model):
    __tablename__ = "payment_notices"

    order_id = db.Column(db.Integer, db.ForeignKey("paynow_payments.order_id"), primary_key=True)
    recipient = db.Column(db.String(120), nullable=False)
    attempted_at = db.Column(db.DateTime)
    sent_at = db.Column(db.DateTime)
    payment = db.relationship("PaynowPayment", backref=db.backref("notice", uselist=False))


class StaffInvitation(db.Model):
    __tablename__ = "staff_invitations"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), nullable=False)
    active_email = db.Column(db.String(120), unique=True)
    role = db.Column(db.String(20), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False)
    revoked_by_id = db.Column(db.Integer, db.ForeignKey("students.id"))
    account_id = db.Column(db.Integer, db.ForeignKey("students.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    accepted_at = db.Column(db.DateTime)
    revoked_at = db.Column(db.DateTime)
    otp_hash = db.Column(db.String(64))
    otp_sent_at = db.Column(db.DateTime)
    otp_attempts = db.Column(db.Integer, nullable=False, default=0)
    account = db.relationship("Student", foreign_keys=[account_id])


class StaffAuditEvent(db.Model):
    __tablename__ = "staff_audit_events"

    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False)
    action = db.Column(db.String(60), nullable=False)
    subject_id = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class OrderItem(db.Model):
    __tablename__ = "order_items"

    id = db.Column(db.Integer, primary_key=True)

    order_id = db.Column(
        db.Integer,
        db.ForeignKey("orders.id"),
        nullable=False
    )

    menu_item_id = db.Column(
        db.Integer,
        db.ForeignKey("menu_items.id"),
        nullable=False
    )

    quantity = db.Column(db.Integer, nullable=False, default=1)

    unit_price = db.Column(db.Numeric(10, 2), nullable=False)

    subtotal = db.Column(db.Numeric(12, 2), nullable=False)

    special_instructions = db.Column(db.Text)

    def __repr__(self):
        return f"<OrderItem {self.id}>"

    def to_dict(self):
        return {
            "id": self.id,
            "menu_item": self.menu_item.to_dict() if self.menu_item else None,
            "quantity": self.quantity,
            "unit_price": self.unit_price,
            "subtotal": self.subtotal,
            "special_instructions": self.special_instructions
        }


class PasswordResetToken(db.Model):
    __tablename__ = "password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True)

    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id"),
        nullable=False
    )

    token = db.Column(db.String(128), unique=True, nullable=False, index=True)

    otp_code = db.Column(db.String(6), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    expires_at = db.Column(db.DateTime, nullable=False)

    otp_verified = db.Column(db.Boolean, default=False)

    used_at = db.Column(db.DateTime)

    student = db.relationship("Student", backref="password_reset_tokens")

    def is_expired(self):
        return datetime.utcnow() > self.expires_at

    def __repr__(self):
        return f"<PasswordResetToken {self.token}>"


class Feedback(db.Model):
    __tablename__ = "feedback"

    id = db.Column(db.Integer, primary_key=True)

    order_id = db.Column(
        db.Integer,
        db.ForeignKey("orders.id"),
        nullable=False
    )

    rating = db.Column(db.Integer, nullable=False)

    comment = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    order = db.relationship(
        "Order",
        backref=db.backref("feedback", uselist=False)
    )

    def __repr__(self):
        return f"<Feedback {self.id}>"


class Alert(db.Model):
    __tablename__ = "alerts"

    id = db.Column(db.Integer, primary_key=True)

    title = db.Column(db.String(200), nullable=False)

    message = db.Column(db.Text, nullable=False)

    alert_type = db.Column(db.String(20), nullable=False)  # 'info', 'warning', 'urgent'

    is_active = db.Column(db.Boolean, default=True)

    created_by = db.Column(
        db.Integer,
        db.ForeignKey("students.id"),
        nullable=False
    )

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow
    )

    expires_at = db.Column(db.DateTime)

    manager = db.relationship("Student", backref="alerts")

    def __repr__(self):
        return f"<Alert {self.title}>"

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "message": self.message,
            "alert_type": self.alert_type,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None
        }
