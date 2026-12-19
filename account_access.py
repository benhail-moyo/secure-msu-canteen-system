"""Individual privileged accounts and email-verified staff invitations."""

from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, new as hmac_new
from pathlib import Path
import os
import re
import secrets
from urllib.parse import urlsplit

import click
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from models import StaffInvitation, Student, db

access = Blueprint("access", __name__)
STAFF_ROLES = {"manager": "Manager", "staff": "Cashier"}
PRIVILEGED = {"admin", *STAFF_ROLES}


def configure_session_key(app):
    if app.secret_key:
        return
    if app.testing:
        app.secret_key = secrets.token_hex(32)
        return
    directory = Path(app.instance_path)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "session.key"
    if not path.exists():
        temp = directory / f".session-{secrets.token_hex(8)}.key"
        try:
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as handle:
                handle.write(secrets.token_hex(32))
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    app.secret_key = path.read_text(encoding="ascii").strip()
    if len(app.secret_key) < 64:
        raise RuntimeError("Invalid local session key.")


def access_csrf():
    return session.setdefault("account_access_csrf", secrets.token_urlsafe(32))


def require_csrf():
    expected = session.get("account_access_csrf", "")
    given = request.form.get("csrf_token", "")
    if not expected or not compare_digest(expected.encode(), given.encode()):
        abort(403)


def normalized_email(value):
    email = value.strip().lower()
    return email if len(email) <= 120 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) else None


def account_for(email):
    return Student.query.filter(func.lower(Student.email) == email).first() if email else None


def valid_password(value):
    return 15 <= len(value) <= 128


def rotate_credential(account, value):
    account.password_hash = generate_password_hash(value)
    account.access_version = (account.access_version or 0) + 1


def privileged_login(roles, title, field, redirect_user):
    if current_user.is_authenticated:
        return redirect_user(current_user)
    if request.method == "POST":
        require_csrf()
        account = account_for(normalized_email(request.form.get("email", "")))
        value = request.form.get(field, "")
        if (account and account.role in roles and account.is_active and account.is_verified
                and account.access_version > 0 and valid_password(value)
                and check_password_hash(account.password_hash, value)):
            authenticated_version = account.access_version
            account.last_login_at = datetime.utcnow()
            db.session.commit()
            login_user(account)
            session["access_version"] = authenticated_version
            session.pop("account_access_csrf", None)
            return redirect_user(account)
        flash("Invalid email or credential.", "danger")
    return render_template("privileged_login.html", title=title, field=field, csrf_token=access_csrf())


def require_admin():
    if current_user.role != "admin":
        abort(403)


def locked_invitation(query):
    invitation = query.first_or_404()
    StaffInvitation.query.filter_by(id=invitation.id).update(
        {StaffInvitation.token_hash: StaffInvitation.token_hash}, synchronize_session=False
    )
    db.session.refresh(invitation)
    return invitation


def revoke(invitation, actor_id):
    invitation.revoked_at = datetime.utcnow()
    invitation.revoked_by_id = actor_id
    invitation.active_email = None
    invitation.otp_hash = None
    if invitation.account:
        invitation.account.is_active = False
        invitation.account.access_version += 1


def digest_token(token):
    return sha256(token.encode()).hexdigest()


def invitation_url(token):
    base = current_app.config.get("ACCOUNT_PUBLIC_URL", "").rstrip("/")
    parts = urlsplit(base)
    if base and (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                 or parts.path or parts.query or parts.fragment):
        raise RuntimeError("ACCOUNT_PUBLIC_URL must be an HTTPS origin.")
    if not base and current_app.config.get("SESSION_COOKIE_SECURE"):
        raise RuntimeError("Configure ACCOUNT_PUBLIC_URL for shareable invitations.")
    return (base + url_for("access.accept", token=token)) if base else url_for("access.accept", token=token, _external=True)


@access.route("/admin/invitations", methods=["GET", "POST"])
@login_required
def invitations():
    require_admin()
    new_link = None
    if request.method == "POST":
        require_csrf()
        action = request.form.get("action")
        if action in {"replace", "revoke"}:
            invitation = locked_invitation(StaffInvitation.query.filter_by(id=request.form.get("invitation_id", type=int)))
            if invitation.revoked_at:
                abort(409)
            role, email = invitation.role, invitation.email
            revoke(invitation, current_user.id)
            if action == "revoke":
                db.session.commit()
                flash("Invitation deactivated.", "success")
                return redirect(url_for("access.invitations"), code=303)
            db.session.flush()
        elif action == "create":
            role = request.form.get("role")
            email = normalized_email(request.form.get("email", ""))
        else:
            abort(400)
        if role not in STAFF_ROLES or not email:
            abort(400)
        account = account_for(email)
        if account and account.role != role:
            flash("That email belongs to a different account role.", "danger")
            return redirect(url_for("access.invitations"), code=303)
        if account and account.is_active and account.access_version > 0:
            flash("That staff account already has access. Use Replace Link to reissue its invitation.", "warning")
            return redirect(url_for("access.invitations"), code=303)
        token = secrets.token_urlsafe(32)
        new_link = invitation_url(token)
        db.session.add(StaffInvitation(email=email, active_email=email, role=role,
                                       token_hash=digest_token(token), created_by_id=current_user.id,
                                       expires_at=datetime.utcnow() + timedelta(hours=48)))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("An active invitation already exists. Use Replace Link to issue another.", "warning")
            return redirect(url_for("access.invitations"), code=303)
    response = current_app.make_response(render_template(
        "staff_invitations.html", roles=STAFF_ROLES, invitations=StaffInvitation.query.order_by(StaffInvitation.id.desc()).all(),
        now=datetime.utcnow(), new_link=new_link, csrf_token=access_csrf()
    ))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def otp_digest(invitation, code):
    value = f"staff-invitation:{invitation.id}:{code}".encode()
    return hmac_new(current_app.secret_key.encode(), value, sha256).hexdigest()


@access.route("/staff/invite/<token>", methods=["GET", "POST"])
def accept(token):
    query = StaffInvitation.query.filter_by(token_hash=digest_token(token))
    invitation = locked_invitation(query) if request.method == "POST" else query.first_or_404()
    now = datetime.utcnow()
    if invitation.revoked_at or invitation.accepted_at or now >= invitation.expires_at:
        abort(410)
    if current_user.is_authenticated:
        abort(409, "Sign out before accepting a staff invitation.")
    if request.method == "POST":
        require_csrf()
        email = normalized_email(request.form.get("email", ""))
        action = request.form.get("action")
        if email != invitation.email:
            flash("Enter the approved work email for this invitation.", "danger")
        elif action == "send":
            if invitation.otp_sent_at and now < invitation.otp_sent_at + timedelta(seconds=60):
                flash("Wait one minute before requesting another code.", "warning")
            else:
                code = f"{secrets.randbelow(1_000_000):06d}"
                digest = otp_digest(invitation, code)
                invitation.otp_hash = digest
                invitation.otp_sent_at = now
                invitation.otp_attempts = 0
                invitation_id = invitation.id
                db.session.commit()
                send_email = current_app.extensions["access_send_email"]
                if send_email(email, code, "activate your MSU Canteen staff account"):
                    flash("Verification code sent to your work email.", "success")
                else:
                    StaffInvitation.query.filter_by(id=invitation_id, otp_hash=digest).update(
                        {"otp_hash": None, "otp_sent_at": None}, synchronize_session=False
                    )
                    db.session.commit()
                    flash("The verification email could not be sent. Please try again.", "danger")
        elif action == "accept":
            password = request.form.get("password", "")
            code = request.form.get("code", "")
            if not valid_password(password) or password != request.form.get("confirm_password"):
                flash("Enter matching passwords of 15 to 128 characters.", "danger")
            elif (not invitation.otp_hash or not invitation.otp_sent_at or invitation.otp_attempts >= 5
                  or now >= invitation.otp_sent_at + timedelta(minutes=10)):
                flash("Request a fresh verification code.", "warning")
            elif not compare_digest(otp_digest(invitation, code), invitation.otp_hash):
                invitation.otp_attempts += 1
                db.session.commit()
                flash("Incorrect verification code.", "danger")
            else:
                account = account_for(email)
                if account and account.role != invitation.role:
                    abort(409)
                if not account:
                    account = Student(email=email, role=invitation.role, name=STAFF_ROLES[invitation.role],
                                      student_id="STAFF-" + secrets.token_hex(6))
                    db.session.add(account)
                rotate_credential(account, password)
                account.is_verified = True
                account.is_active = True
                invitation.account = account
                invitation.accepted_at = now
                invitation.otp_hash = None
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    abort(409)
                flash("Staff account activated. Sign in with your work email.", "success")
                return redirect(url_for("staff_login"), code=303)
        else:
            abort(400)
        return redirect(url_for("access.accept", token=token), code=303)
    response = current_app.make_response(render_template("staff_accept.html", role=STAFF_ROLES[invitation.role],
                                                         code_sent=bool(invitation.otp_hash), csrf_token=access_csrf()))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@access.post("/admin/change-key")
@login_required
def change_key():
    require_admin()
    require_csrf()
    new_key = request.form.get("new_key", "")
    current_key = request.form.get("current_key", "")
    if (not valid_password(new_key) or new_key != request.form.get("confirm_key")
            or current_key == new_key or not valid_password(current_key)):
        flash("Choose a different Admin Key of 15 to 128 characters and confirm it.", "danger")
        return redirect(url_for("admin_dashboard"), code=303)
    Student.query.filter_by(id=current_user.id).update(
        {Student.access_version: Student.access_version}, synchronize_session=False
    )
    db.session.refresh(current_user._get_current_object())
    if (not current_user.is_active or session.get("access_version") != current_user.access_version
            or not check_password_hash(current_user.password_hash, current_key)):
        flash("Current Admin Key is incorrect or your session expired.", "danger")
        return redirect(url_for("admin_dashboard"), code=303)
    rotate_credential(current_user, new_key)
    db.session.commit()
    logout_user()
    session.pop("access_version", None)
    session.pop("account_access_csrf", None)
    flash("Admin Key changed. Sign in with your new key.", "success")
    return redirect(url_for("admin_login"), code=303)


def register_access(app):
    app.register_blueprint(access)
    app.jinja_env.globals["access_csrf"] = access_csrf

    @app.cli.command("provision-admin")
    @click.argument("email")
    @click.option("--name", prompt=True)
    @click.password_option("--admin-key")
    def provision_admin(email, name, admin_key):
        """Provision or rotate the key of an approved individual admin."""
        email = normalized_email(email)
        if not email or not 1 <= len(name.strip()) <= 100 or not valid_password(admin_key):
            raise click.ClickException("Supply a valid email, a name, and an Admin Key of 15 to 128 characters.")
        account = account_for(email)
        if account and account.role != "admin":
            raise click.ClickException("This email belongs to another account role.")
        if not account:
            account = Student(email=email, role="admin", student_id="ADMIN-" + secrets.token_hex(6))
            db.session.add(account)
        account.name = name.strip()
        account.is_active = True
        account.is_verified = True
        rotate_credential(account, admin_key)
        db.session.commit()
        click.echo("Individual Admin access provisioned.")

    @app.cli.command("revoke-admin")
    @click.argument("email")
    def revoke_admin(email):
        """Disable one approved Admin and invalidate their sessions."""
        account = account_for(normalized_email(email))
        if not account or account.role != "admin":
            raise click.ClickException("Admin account not found.")
        account.is_active = False
        account.access_version += 1
        db.session.commit()
        click.echo("Admin access revoked.")
