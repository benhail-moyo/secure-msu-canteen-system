"""Session-only payment walkthrough. Never writes orders or signs tickets."""
import secrets
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from time import time

from flask import Blueprint, abort, current_app, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from models import MenuItem, db

demo = Blueprint("demo", __name__, url_prefix="/payments/demo")
METHODS = {
    "ecocash": ("EcoCash", "mobile-screen-button"),
    "innbucks": ("InnBucks", "wallet"),
    "card": ("Bank card (Visa or Mastercard)", "credit-card"),
}


def begin_demo(student, cart):
    method = session.pop("demo_method", None)
    if method not in METHODS:
        raise ValueError("Choose a payment method again.")
    total = sum(db.session.get(MenuItem, int(key)).price * count for key, count in cart.items())
    reference = "T-" + secrets.token_hex(5).upper()
    session["payment_demo"] = {
        "owner": student.id, "reference": reference, "method": method,
        "amount": format(total, ".2f"), "state": "pending",
        "csrf": secrets.token_urlsafe(32), "expires": time() + 300,
        "code": f"{secrets.randbelow(1000000):06d}", "cart": dict(cart),
    }
    session.pop("checkout_csrf", None)
    return redirect(url_for("demo.status", reference=reference), code=303)


@demo.route("/<reference>", methods=["GET", "POST"])
@login_required
def status(reference):
    payment = session.get("payment_demo")
    if (not payment or payment["reference"] != reference
            or payment["owner"] != current_user.id or current_user.role not in ("student", "visitor")):
        abort(404)
    if payment["state"] == "pending" and time() >= payment["expires"]:
        payment["state"] = "expired"
        session.modified = True
    if request.method == "POST":
        if not secrets.compare_digest(payment["csrf"].encode(), request.form.get("csrf_token", "").encode()):
            abort(403)
        outcome = request.form.get("outcome")
        if outcome not in ("confirm", "cancelled"):
            abort(400)
        if payment["state"] == "pending":
            if outcome == "confirm":
                outcome = "failed" if current_app.config.get("TEST_PAYMENT_DECLINE") else "paid"
            if payment["cart"] != session.get("cart"):
                outcome = "changed"
            payment["state"] = outcome
            session.modified = True
            if outcome == "paid":
                payment["approved_at"] = time()
                session.pop("cart", None)
        return redirect(url_for("demo.status", reference=reference), code=303)
    if payment["state"] == "paid":
        order = SimpleNamespace(
            order_number=reference, ticket_code="TEST-" + reference[2:],
            created_at=datetime.fromtimestamp(payment.get("approved_at", payment["expires"] - 300),
                                              ZoneInfo("Africa/Harare")),
            total_amount=Decimal(payment["amount"]),
            items=[SimpleNamespace(menu_item=db.session.get(MenuItem, int(key)), quantity=count)
                   for key, count in payment["cart"].items()],
        )
        return render_template("order_confirmation.html", order=order, preview=True,
                               preview_code="TEST ONLY " + order.ticket_code)
    return render_template("payment_demo.html", payment=payment, method=METHODS[payment["method"]])
