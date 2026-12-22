"""Session-only payment walkthrough. Never writes orders or signs tickets."""
import secrets
from time import time

from flask import Blueprint, abort, redirect, render_template, request, session, url_for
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
    reference = "DEMO-" + secrets.token_hex(5).upper()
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
        if outcome not in ("paid", "failed", "cancelled"):
            abort(400)
        if payment["state"] == "pending":
            if payment["cart"] != session.get("cart"):
                outcome = "changed"
            payment["state"] = outcome
            session.modified = True
            if outcome == "paid":
                session.pop("cart", None)
        return redirect(url_for("demo.status", reference=reference), code=303)
    return render_template("payment_demo.html", payment=payment, method=METHODS[payment["method"]])
