"""Deliver Paynow outcomes independently of ticket issuance and collection hours."""
from datetime import datetime, timedelta

from flask import current_app
from flask_mail import Message

from models import db, PaymentNotice, PaynowPayment


OUTCOMES = {"paid": "successful", "failed": "failed", "cancelled": "cancelled"}


def prepare_notice(payment):
    # Snapshot the ordering account, never the merchant authentication address.
    # Also covers payments already in progress when this feature was installed.
    if payment.notice is None:
        db.session.add(PaymentNotice(payment=payment, recipient=payment.order.student.email))


def payment_message(notice):
    payment = notice.payment
    order = payment.order
    outcome = OUTCOMES[payment.state]
    reference = payment.provider_reference or payment.reference
    if payment.state == "paid":
        instructions = (
            "Your meal ticket is available in My Orders. "
            "Please wait for your collection notification before coming to the counter."
        )
    else:
        instructions = (
            "No meal ticket was issued for this payment. Open My Orders and select View payment "
            "to try again. If your account was debited, contact the canteen with the reference "
            "below before making another payment."
        )
    return Message(
        subject=f"MSU Canteen | Paynow payment {outcome} - {order.order_number}",
        sender=current_app.config["MAIL_DEFAULT_SENDER"],
        recipients=[notice.recipient],
        body=(
            f"Hello {order.student.name},\n\n"
            f"Your Paynow payment was {outcome}.\n\n"
            f"Order: {order.order_number}\n"
            f"Amount: {order.currency} {order.total_amount:.2f}\n"
            f"Payment reference: {reference}\n\n"
            f"{instructions}\n\nMSU Canteen"
        ),
    )


def send_payment_notices(mail):
    now = datetime.utcnow()
    eligible = (
        PaymentNotice.sent_at.is_(None),
        db.or_(PaymentNotice.attempted_at.is_(None), PaymentNotice.attempted_at < now - timedelta(minutes=5)),
        PaymentNotice.payment.has(PaynowPayment.state.in_(OUTCOMES)),
    )
    pending = db.session.query(PaymentNotice.order_id).filter(*eligible).order_by(PaymentNotice.order_id).limit(100).all()
    sent = 0
    for (order_id,) in pending:
        # Atomically lease a delivery so concurrent workers cannot both send it.
        claimed = PaymentNotice.query.filter(PaymentNotice.order_id == order_id, *eligible).update(
            {"attempted_at": datetime.utcnow()}, synchronize_session=False
        )
        db.session.commit()
        if not claimed:
            continue
        notice = db.session.get(PaymentNotice, order_id)
        if notice.payment.state not in OUTCOMES:
            continue
        try:
            mail.send(payment_message(notice))
        except Exception:
            current_app.logger.warning("Payment email for order %s will be retried", order_id)
            continue
        notice.sent_at = datetime.utcnow()
        db.session.commit()
        sent += 1
    return sent
