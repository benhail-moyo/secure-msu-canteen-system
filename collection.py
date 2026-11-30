"""Collection timetable and email reminders."""

from datetime import datetime, timedelta, timezone

from flask_mail import Message
from sqlalchemy.exc import IntegrityError

from models import CollectionNotice, CollectionWindow, Order, db
from tickets import LOCAL_TIMEZONE, expiry_for


WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "Every day")
CLOSED_ORDER_STATES = ("completed", "cancelled")
RETRY_DELAY = timedelta(minutes=5)


def open_until(now):
    """Return the closing time of the active collection window in Harare."""
    ends = []
    for window in CollectionWindow.query.all():
        for day in (now.date(), now.date() - timedelta(days=1)):
            if window.weekday not in (day.weekday(), 7):
                continue
            start = datetime.combine(day, window.starts_at, LOCAL_TIMEZONE)
            end_day = day + timedelta(days=1) if window.ends_at < window.starts_at else day
            end = datetime.combine(end_day, window.ends_at, LOCAL_TIMEZONE)
            if start <= now < end:
                ends.append(end)
    return max(ends, default=None)


def ticket_problem(order, now):
    if not order or not order.ticket_code:
        return "Invalid ticket code or registration number."
    if not order.paid_at:
        return "Ticket has no confirmed payment."
    if order.collected_at:
        return "Ticket already collected."
    if order.status == "cancelled":
        return "Order was cancelled."
    if order.status == "completed":
        return "Order already completed."
    if not order.created_at or now >= expiry_for(order.created_at, order.ticket_extension_days or 0):
        return "Ticket expired."
    return None


def collection_status(order, now, closes_at):
    if closes_at and not ticket_problem(order, now):
        return "ready"
    if order.status == "ready":
        return "pending"
    return order.status


def claim_notice(order_id, now):
    notice = db.session.get(CollectionNotice, order_id)
    if notice is None:
        db.session.add(CollectionNotice(order_id=order_id, attempted_at=now))
        try:
            db.session.commit()
            return True
        except IntegrityError:
            db.session.rollback()
            return False

    changed = CollectionNotice.query.filter(
        CollectionNotice.order_id == order_id,
        CollectionNotice.sent_at.is_(None),
        CollectionNotice.attempted_at <= now - RETRY_DELAY,
    ).update({"attempted_at": now}, synchronize_session=False)
    db.session.commit()
    return bool(changed)


def send_collection_reminders(app, mail):
    """Send one collection notice per eligible ticket, retrying SMTP failures."""
    now = datetime.now(LOCAL_TIMEZONE)
    if not open_until(now) or not all(app.config.get(key) for key in ("MAIL_USERNAME", "MAIL_PASSWORD")):
        return 0

    recent_cutoff = now.astimezone(timezone.utc).replace(tzinfo=None) - timedelta(days=3)
    orders = db.session.query(Order.id).outerjoin(CollectionNotice).filter(
        Order.status.notin_(CLOSED_ORDER_STATES),
        Order.created_at >= recent_cutoff,
        Order.paid_at.is_not(None),
        Order.ticket_code.is_not(None),
        Order.collected_at.is_(None),
        CollectionNotice.sent_at.is_(None),
    ).all()
    sent = 0
    for (order_id,) in orders:
        now = datetime.now(LOCAL_TIMEZONE)
        closes_at = open_until(now)
        if not closes_at:
            break
        order = db.session.get(Order, order_id)
        if ticket_problem(order, now):
            continue
        if not claim_notice(order_id, now.astimezone(timezone.utc).replace(tzinfo=None)):
            continue
        order = db.session.get(Order, order_id)
        now = datetime.now(LOCAL_TIMEZONE)
        closes_at = open_until(now)
        if not closes_at or ticket_problem(order, now):
            continue
        closes_at = min(closes_at, expiry_for(order.created_at, order.ticket_extension_days or 0))
        closing = closes_at.strftime("%H:%M on %A, %d %B")
        try:
            mail.send(Message(
                subject="Your MSU Canteen meal is ready for collection",
                recipients=[order.student.email],
                body=(
                    f"Hello {order.student.name},\n\n"
                    f"Your meal for order {order.order_number} is ready for collection. "
                    f"Please show your ticket at the canteen counter before {closing} (Harare time).\n\n"
                    "MSU Canteen"
                ),
            ))
        except Exception:
            app.logger.exception("Could not send collection reminder for order %s", order_id)
            continue
        notice = db.session.get(CollectionNotice, order_id)
        notice.sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()
        sent += 1
    return sent
