"""Paynow hosted checkout and server-side reconciliation."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha512
from hmac import compare_digest
from urllib.parse import parse_qsl, urlsplit
import secrets

import requests
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from payment_notices import prepare_notice
from models import Order, PaynowPayment, db

paynow = Blueprint("paynow", __name__, url_prefix="/payments/paynow")
PROVIDER = "https://www.paynow.co.zw"
PAID_STATES = {"paid", "awaiting delivery", "delivered"}
ECOCASH_TEST_NUMBERS = {
    "0771111111": "Success in 5 seconds",
    "0772222222": "Success in 30 seconds",
    "0773333333": "Cancelled by customer",
    "0774444444": "Insufficient balance",
}
ACTIVE_STATES = {"starting", "pending", "uncertain"}


class PaynowError(Exception):
    pass


class PaynowRejected(PaynowError):
    pass


def configured():
    settings = current_app.config
    base = urlsplit(settings["PAYNOW_PUBLIC_URL"])
    return bool(
        base.scheme == "https" and base.hostname and not base.username and not base.password
        and not base.query and not base.fragment and not base.path
        and all(settings[key] for key in ("PAYNOW_INTEGRATION_ID", "PAYNOW_INTEGRATION_KEY", "PAYNOW_MERCHANT_EMAIL"))
    )


def message_hash(fields):
    key = current_app.config["PAYNOW_INTEGRATION_KEY"]
    return sha512(("".join(value for name, value in fields if name.lower() != "hash") + key).encode()).hexdigest().upper()


def verified_fields(fields):
    fields = list(fields)
    values = {key.lower(): value for key, value in fields}
    signature = values.get("hash", "")
    if len(values) != len(fields) or not signature.isascii() or not compare_digest(signature.upper(), message_hash(fields)):
        raise PaynowError("Invalid Paynow response signature.")
    return values


def provider_url(value):
    try:
        parts = urlsplit(value)
        valid = (parts.scheme == "https" and parts.hostname in ("www.paynow.co.zw", "paynow.co.zw")
                 and parts.port in (None, 443) and not parts.username and not parts.password)
    except ValueError:
        valid = False
    if not valid:
        raise PaynowError("Unexpected Paynow URL.")
    return value


def exchange(url, fields=(), signed=False):
    if signed:
        fields = [*fields, ("hash", message_hash(fields))]
    try:
        response = requests.post(provider_url(url), data=fields, timeout=(4, 10), allow_redirects=False)
        if response.status_code != 200 or len(response.content) > 16384:
            raise PaynowError("Unexpected Paynow HTTP response.")
        return parse_qsl(response.text, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
    except (requests.RequestException, ValueError) as exc:
        raise PaynowError("Paynow is temporarily unavailable.") from exc


def register_payment(payment, phone=None):
    settings = current_app.config
    base = settings["PAYNOW_PUBLIC_URL"]
    fields = [
        ("id", settings["PAYNOW_INTEGRATION_ID"]),
        ("reference", payment.reference),
        ("amount", f"{payment.order.total_amount:.2f}"),
        ("additionalinfo", f"MSU Canteen order {payment.order.order_number}"),
        ("returnurl", base + url_for("paynow.status", reference=payment.reference, returned=1)),
        ("resulturl", base + url_for("paynow.result")),
        ("authemail", settings["PAYNOW_MERCHANT_EMAIL"]),
        ("merchanttrace", payment.reference),
        ("status", "Message"),
    ]
    endpoint = "/interface/initiatetransaction"
    if phone:
        if not settings.get("EXPRESS_TEST") or phone not in ECOCASH_TEST_NUMBERS:
            raise PaynowRejected("Invalid EcoCash test number.")
        fields[-1:-1] = [("method", "ecocash"), ("phone", phone)]
        endpoint = "/interface/remotetransaction"
    reply = exchange(PROVIDER + endpoint, fields, signed=True)
    if {key.lower(): value for key, value in reply}.get("status", "").lower() == "error":
        raise PaynowRejected("Paynow declined to start the payment.")
    values = verified_fields(reply)
    if values.get("status", "").lower() != "ok":
        raise PaynowError("Unexpected Paynow initiation status.")
    browser_url = None if phone else provider_url(values.get("browserurl", ""))
    poll_url = provider_url(values.get("pollurl", ""))
    PaynowPayment.query.filter_by(order_id=payment.order_id, state="starting").update(
        {"browser_url": browser_url, "poll_url": poll_url, "state": "pending"}, synchronize_session=False
    )
    db.session.commit()
    return browser_url or url_for("paynow.status", reference=payment.reference)


def reconcile(payment, fallback_poll_url=None):
    poll_url = payment.poll_url or fallback_poll_url
    if poll_url:
        fields = exchange(poll_url)
    else:
        fields = exchange(PROVIDER + "/interface/trace", [
            ("id", current_app.config["PAYNOW_INTEGRATION_ID"]),
            ("merchanttrace", payment.reference),
            ("status", "Message"),
        ], signed=True)
    values = verified_fields(fields)
    if not poll_url and values.get("status", "").lower() == "notfound":
        if payment.order.created_at > datetime.utcnow() - timedelta(minutes=1):
            raise PaynowError("Paynow may still be creating this payment.")
        changed = PaynowPayment.query.filter(
            PaynowPayment.order_id == payment.order_id,
            PaynowPayment.poll_url.is_(None),
            PaynowPayment.state.in_(("starting", "uncertain")),
        ).update({"state": "failed", "open_student_id": None}, synchronize_session=False)
        if changed:
            payment.order.status = "cancelled"
            prepare_notice(payment)
        db.session.commit()
        return
    try:
        amount = Decimal(values.get("amount", ""))
    except InvalidOperation as exc:
        raise PaynowError("Paynow did not return a valid payment amount.") from exc
    reference = values.get("paynowreference", "")
    if (values.get("reference") != payment.reference or not amount.is_finite()
            or amount != payment.order.total_amount or not 1 <= len(reference) <= 80):
        raise PaynowError("Paynow payment details did not match the order.")
    poll_url = provider_url(values.get("pollurl") or poll_url or "")
    state = values.get("status", "").lower()
    if state not in PAID_STATES | {"created", "sent", "cancelled", "failed", "refunded", "disputed"}:
        raise PaynowError("Unknown Paynow payment status.")

    # Take a write lock before reading the current state, including on SQLite.
    PaynowPayment.query.filter_by(order_id=payment.order_id).update(
        {PaynowPayment.reference: PaynowPayment.reference}, synchronize_session=False
    )
    db.session.refresh(payment)
    db.session.refresh(payment.order)
    order = payment.order
    if payment.provider_reference and payment.provider_reference != reference:
        db.session.rollback()
        raise PaynowError("Paynow reference changed.")
    if payment.state in ACTIVE_STATES:
        prepare_notice(payment)
    payment.provider_reference = reference
    payment.poll_url = poll_url
    if state in PAID_STATES and payment.state in ACTIVE_STATES | {"disputed"}:
        payment.state = "paid"
        payment.open_student_id = None
        if not order.paid_at:
            order.paid_at = datetime.utcnow()
            order.ticket_code = secrets.token_hex(8).upper()
        if order.status == "awaiting_payment":
            order.status = "pending"
    elif state in {"cancelled", "failed", "refunded", "disputed"} and payment.state != "refunded":
        if state not in {"cancelled", "failed"} or payment.state in ACTIVE_STATES:
            payment.state = state
            payment.open_student_id = None
            if not order.collected_at and state != "disputed":
                order.status = "cancelled"
    elif state in {"created", "sent"} and payment.state in ACTIVE_STATES:
        payment.state = "pending"
    db.session.commit()
    return state


def release_hosted(payment, provider_state):
    """Release only a verified, unstarted sandbox checkout. Keep its callback history."""
    if not (current_app.config.get("EXPRESS_TEST") and provider_state == "created" and payment.browser_url):
        return False
    released = PaynowPayment.query.filter_by(
        order_id=payment.order_id, state="pending", open_student_id=current_user.id
    ).update({"open_student_id": None})
    db.session.commit()
    return bool(released)


@paynow.route("/<reference>", methods=["GET", "POST"])
@login_required
def status(reference):
    payment = PaynowPayment.query.filter_by(reference=reference).first_or_404()
    if payment.order.student_id != current_user.id:
        abort(404)
    if request.method == "POST":
        expected = session.get("paynow_status_csrf", "")
        if not expected or not compare_digest(expected.encode(), request.form.get("csrf_token", "").encode()):
            abort(403)
        if request.form.get("action") == "retry":
            if payment.state not in {"cancelled", "failed"}:
                abort(409)
            if not session.get("cart"):
                session["cart"] = {str(item.menu_item_id): item.quantity for item in payment.order.items}
            session.pop("checkout_csrf", None)
            return redirect(url_for("checkout"), code=303)
        if configured():
            try:
                state = reconcile(payment)
                if request.form.get("action") == "switch" and release_hosted(payment, state):
                    if not session.get("cart"):
                        session["cart"] = {str(i.menu_item_id): i.quantity for i in payment.order.items}
                    session.pop("checkout_csrf", None)
                    return redirect(url_for("checkout"), code=303)
            except PaynowError:
                flash("Payment confirmation is unavailable. Check again shortly.", "warning")
        checks = request.args.get("checks", type=int)
        return redirect(url_for("paynow.status", reference=reference, checks=checks), code=303)
    if payment.state == "paid":
        return redirect(url_for("order_confirmation", order_id=payment.order_id))
    token = session.setdefault("paynow_status_csrf", secrets.token_urlsafe(32))
    return render_template("paynow_status.html", payment=payment, csrf_token=token)


@paynow.post("/result")
def result():
    if not configured():
        abort(503)
    if request.content_length is None or request.content_length > 16384:
        abort(400)
    try:
        values = verified_fields(parse_qsl(request.get_data(as_text=True), keep_blank_values=True,
                                          strict_parsing=True, max_num_fields=32))
    except (ValueError, PaynowError):
        abort(400)
    payment = PaynowPayment.query.filter_by(reference=values.get("reference")).first_or_404()
    try:
        reconcile(payment, values.get("pollurl"))
    except PaynowError:
        abort(503)
    return "", 204
