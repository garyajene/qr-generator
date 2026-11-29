"""Request authorization, signed session binding, and master owner MFA."""
import hashlib
import hmac
import os
import time
from getpass import getpass

import click
import pyotp
from cryptography.fernet import Fernet, InvalidToken
from flask import abort, current_app, g, redirect, request, session
from sqlalchemy import text

import auth_email


PUBLIC_ENDPOINTS = {
    "static", "landing_page", "register", "login", "logout", "owner_mfa",
    "verify_email", "resend_verification", "forgot_password", "reset_password",
    "buttn_contact_page", "buttn_public_profile", "buttn_public_profile_root",
    "buttn_test_alias", "buttn_track_link_click", "buttn_submit_lead",
    "stripe_webhook",
}
EMAIL_CSRF_ENDPOINTS = {
    "register", "login", "verify_email", "resend_verification",
    "forgot_password", "reset_password",
}
USER_FIELDS = "id, email, password_hash, email_verified, role, suspended_at, session_version"


def migrate(conn):
    conn.execute(text("""
        ALTER TABLE users
            ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'customer'
                CHECK (role IN ('customer', 'owner')),
            ADD COLUMN IF NOT EXISTS suspended_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS owner_mfa_secret BYTEA,
            ADD COLUMN IF NOT EXISTS owner_mfa_step BIGINT NOT NULL DEFAULT -1,
            ADD COLUMN IF NOT EXISTS owner_mfa_bucket BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS owner_mfa_attempts INTEGER NOT NULL DEFAULT 0
    """))
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS users_single_owner ON users (role) WHERE role = 'owner'
    """))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS admin_audit_log (
            id BIGSERIAL PRIMARY KEY,
            actor_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('provision_owner', 'suspend', 'reactivate')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """))


def is_owner():
    user = getattr(g, "account", None)
    return bool(user and user["role"] == "owner")


def _session_proof(user):
    message = f'{user["id"]}:{user["role"]}:{user["session_version"]}:{user["password_hash"]}'
    return hmac.new(current_app.secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()


def _matches(user, proof):
    return isinstance(proof, str) and hmac.compare_digest(_session_proof(user).encode(), proof.encode())


def sign_in(user, *, mfa=False):
    session.clear()
    session.update(user_id=user["id"], proof=_session_proof(user), owner_mfa=mfa)


def start_owner_challenge(user):
    session.clear()
    session.update(pending_owner=user["id"], pending_proof=_session_proof(user),
                   pending_until=int(time.time()) + 300)


def valid_csrf():
    expected = session.get("email_csrf")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    return isinstance(expected, str) and hmac.compare_digest(expected.encode(), supplied.encode())


def _mfa_cipher():
    return Fernet(os.environ.get("OWNER_MFA_ENCRYPTION_KEY", "").encode())


def verify_owner_challenge(engine, code):
    user_id = session.get("pending_owner")
    if not user_id or session.get("pending_until", 0) < time.time():
        return "expired"
    if not code.isascii() or not code.isdigit() or len(code) != 6:
        return "invalid"

    current_step = int(time.time()) // 30
    bucket = current_step // 10
    with engine.begin() as conn:
        user = conn.execute(text(f"""
            SELECT {USER_FIELDS}, owner_mfa_secret, owner_mfa_step, owner_mfa_bucket, owner_mfa_attempts
            FROM users WHERE id = :id FOR UPDATE
        """), {"id": user_id}).mappings().first()
        if (not user or user["role"] != "owner" or not user["email_verified"]
                or user["suspended_at"] or not _matches(user, session.get("pending_proof"))):
            return "expired"
        attempts = user["owner_mfa_attempts"] if user["owner_mfa_bucket"] == bucket else 0
        if attempts >= 5:
            return "limited"
        try:
            secret = _mfa_cipher().decrypt(bytes(user["owner_mfa_secret"])).decode()
        except (TypeError, ValueError, InvalidToken):
            current_app.logger.error("Owner MFA key or enrollment is unavailable")
            return "unavailable"
        totp = pyotp.TOTP(secret)
        for step in (current_step, current_step - 1, current_step + 1):
            if step > user["owner_mfa_step"] and hmac.compare_digest(totp.at(step * 30), code):
                conn.execute(text("""
                    UPDATE users SET owner_mfa_step = :step, owner_mfa_attempts = 0,
                        owner_mfa_bucket = :bucket WHERE id = :id
                """), {"step": step, "bucket": bucket, "id": user_id})
                break
        else:
            conn.execute(text("""
                UPDATE users SET owner_mfa_attempts = :attempts, owner_mfa_bucket = :bucket WHERE id = :id
            """), {"attempts": attempts + 1, "bucket": bucket, "id": user_id})
            return "invalid"
    sign_in(user, mfa=True)
    return "ok"


def audit(conn, actor_id, target_id, action):
    conn.execute(text("""
        INSERT INTO admin_audit_log (actor_id, target_id, action) VALUES (:actor, :target, :action)
    """), {"actor": actor_id, "target": target_id, "action": action})


def install(app, get_engine, init_database, auth_page):
    @app.before_request
    def authorize_request():
        endpoint = request.endpoint
        if endpoint is None or endpoint == "static":
            return
        g.account = None
        if session.get("user_id") and endpoint not in {"stripe_webhook", "logout"}:
            try:
                with get_engine().connect() as conn:
                    user = conn.execute(text(f"SELECT {USER_FIELDS} FROM users WHERE id = :id"),
                                        {"id": session["user_id"]}).mappings().first()
            except Exception:
                if endpoint not in PUBLIC_ENDPOINTS:
                    abort(503)
            else:
                if (user and user["email_verified"] and not user["suspended_at"]
                        and _matches(user, session.get("proof"))
                        and (user["role"] != "owner" or session.get("owner_mfa") is True)):
                    g.account = user
                else:
                    session.pop("user_id", None)
                    session.pop("proof", None)
                    session.pop("owner_mfa", None)

        if endpoint not in PUBLIC_ENDPOINTS and g.account is None:
            return redirect("/login", code=303)
        if (endpoint in {"admin_dashboard", "admin_account_status", "db_status", "generate_test_lab"}
                and not is_owner()):
            abort(403)
        if (request.method not in {"GET", "HEAD", "OPTIONS"}
                and endpoint != "stripe_webhook" and endpoint not in EMAIL_CSRF_ENDPOINTS
                and not valid_csrf()):
            abort(400, "Invalid CSRF token. Reload the page and try again.")

    @app.after_request
    def protect_private_responses(response):
        endpoint = request.endpoint
        if endpoint != "static" and (
            endpoint not in PUBLIC_ENDPOINTS or session.modified
            or endpoint in {"register", "login", "owner_mfa", "logout"}
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.route("/owner-mfa", methods=["GET", "POST"])
    def owner_mfa():
        if not session.get("pending_owner") or session.get("pending_until", 0) < time.time():
            session.clear()
            return redirect("/login")
        fields = ('<label for="owner_code">Authenticator code</label>'
                  '<input id="owner_code" name="code" inputmode="numeric" pattern="[0-9]{6}" '
                  'maxlength="6" autocomplete="one-time-code" required>'
                  '<button type="submit">Verify code</button>')
        if request.method == "GET":
            return auth_page("Owner verification", form_html=fields)
        try:
            result = verify_owner_challenge(get_engine(), request.form.get("code", ""))
        except Exception:
            current_app.logger.error("Owner authentication database unavailable")
            result = "unavailable"
        if result == "ok":
            return redirect("/account", code=303)
        if result == "expired":
            session.clear()
            return redirect("/login", code=303)
        if result == "limited":
            return auth_page("Owner verification", "Too many attempts. Try again in a few minutes.", form_html=fields), 429
        if result == "unavailable":
            return auth_page("Owner verification", "Owner authentication is unavailable.", form_html=fields), 503
        return auth_page("Owner verification", "Enter a fresh authenticator code.", form_html=fields), 400

    @app.cli.command("provision-owner")
    @click.option("--email", required=True, help="Existing verified account email.")
    def provision_owner(email):
        """Provision the single master owner with an enrolled authenticator."""
        engine = get_engine()
        if engine is None:
            raise click.ClickException("DATABASE_URL is required.")
        init_database()
        email = email.strip().lower()
        try:
            cipher = _mfa_cipher()
        except ValueError:
            raise click.ClickException("Set a valid OWNER_MFA_ENCRYPTION_KEY.") from None
        with engine.connect() as conn:
            eligible = conn.execute(text("""
                SELECT id FROM users WHERE email = :email AND email_verified AND suspended_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM users WHERE role = 'owner')
            """), {"email": email}).scalar()
        if eligible is None:
            raise click.ClickException("An active verified account and an unassigned owner role are required.")
        if not click.confirm(f"Grant the master owner role to {email}?"):
            return
        secret = pyotp.random_base32()
        click.echo(f"In your authenticator, add a time-based account for BUTTN ({email}).")
        click.echo(f"Setup key (keep private): {secret}")
        code = getpass("Enter the current six-digit authenticator code: ").strip()
        provision_owner_account(engine, eligible, cipher, secret, code)


def provision_owner_account(engine, user_id, cipher, secret, code):
    totp = pyotp.TOTP(secret)
    current_step = int(time.time()) // 30
    enrolled_step = next((step for step in (current_step, current_step - 1, current_step + 1)
                          if hmac.compare_digest(totp.at(step * 30).encode(), code.encode())), None)
    if enrolled_step is None:
        raise click.ClickException("Authenticator verification failed. No account was changed.")
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(542793101)"))
        if conn.execute(text("SELECT id FROM users WHERE role = 'owner'")).first():
            raise click.ClickException("The master owner is already provisioned.")
        updated = conn.execute(text("""
            UPDATE users SET role = 'owner', owner_mfa_secret = :secret, owner_mfa_step = :step,
                session_version = session_version + 1
            WHERE id = :id AND role = 'customer' AND email_verified AND suspended_at IS NULL
        """), {"id": user_id, "secret": cipher.encrypt(secret.encode()), "step": enrolled_step})
        if updated.rowcount != 1:
            raise click.ClickException("The designated account is no longer eligible.")
        audit(conn, user_id, user_id, "provision_owner")
    click.echo("Master owner provisioned. Wait for a fresh code before signing in.")
