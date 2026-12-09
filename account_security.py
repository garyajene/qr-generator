"""Request authorization, signed sessions, and private owner link access."""
import hashlib
import hmac
import os
import re

from flask import abort, current_app, g, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


PUBLIC_ENDPOINTS = {
    "static", "landing_page", "register", "login", "logout", "owner_access",
    "verify_email", "resend_verification", "forgot_password", "reset_password", "setup_password",
    "buttn_contact_page", "buttn_public_profile", "buttn_public_profile_root",
    "buttn_test_alias", "buttn_track_link_click", "buttn_submit_lead",
    "stripe_webhook",
}
EMAIL_CSRF_ENDPOINTS = {
    "register", "login", "verify_email", "resend_verification",
    "forgot_password", "reset_password", "setup_password",
}
USER_FIELDS = "id, email, password_hash, email_verified, role, suspended_at, session_version"


def migrate(conn):
    conn.execute(text("""
        ALTER TABLE users
            ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'customer'
                CHECK (role IN ('customer', 'owner')),
            ADD COLUMN IF NOT EXISTS suspended_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0
    """))
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS users_single_owner ON users (role) WHERE role = 'owner'
    """))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS admin_audit_log (
            id BIGSERIAL PRIMARY KEY,
            actor_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """))
    conn.execute(text("""
        ALTER TABLE admin_audit_log DROP CONSTRAINT IF EXISTS admin_audit_log_action_check,
            ADD CONSTRAINT admin_audit_log_action_check CHECK (action IN (
                'provision_owner', 'suspend', 'reactivate', 'complimentary_create',
                'complimentary_grant', 'complimentary_revoke'
            ))
    """))


def is_owner():
    user = getattr(g, "account", None)
    return bool(user and user["role"] == "owner")


def _session_proof(user):
    message = f'{user["id"]}:{user["role"]}:{user["session_version"]}:{user["password_hash"]}'
    return hmac.new(current_app.secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()


def _matches(user, proof):
    return isinstance(proof, str) and hmac.compare_digest(_session_proof(user).encode(), proof.encode())


def sign_in(user):
    session.clear()
    session.update(user_id=user["id"], proof=_session_proof(user))


def _owner_token():
    token = os.environ.get("BUTTN_OWNER_LINK_TOKEN", "").strip()
    return token if re.fullmatch(r"[A-Za-z0-9_-]{43,256}", token) else ""


def _owner_fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _has_owner_link():
    token = _owner_token()
    fingerprint = session.get("owner_link_fingerprint")
    return bool(token and isinstance(fingerprint, str)
                and hmac.compare_digest(fingerprint.encode(), _owner_fingerprint(token).encode()))


def valid_csrf():
    expected = session.get("email_csrf")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    return isinstance(expected, str) and hmac.compare_digest(expected.encode(), supplied.encode())


def audit(conn, actor_id, target_id, action):
    conn.execute(text("""
        INSERT INTO admin_audit_log (actor_id, target_id, action) VALUES (:actor, :target, :action)
    """), {"actor": actor_id, "target": target_id, "action": action})


def _find_or_activate_owner(engine):
    email = os.environ.get("BUTTN_OWNER_EMAIL", "").strip().lower()
    with engine.begin() as conn:
        # First redemption can reach several web workers. The unique index also
        # enforces the invariant independently of this transaction.
        conn.execute(text("SELECT pg_advisory_xact_lock(542793101)"))
        owner = conn.execute(text(f"""
            SELECT {USER_FIELDS} FROM users WHERE role = 'owner'
        """)).mappings().first()
        if owner:
            if email and owner["email"].strip().lower() != email:
                return None, "existing_owner_email_mismatch"
            if not owner["email_verified"] or owner["suspended_at"]:
                return None, "existing_owner_ineligible"
            return owner, "existing_owner"
        if not email:
            return None, "owner_email_missing"

        matches = conn.execute(text(f"""
            SELECT {USER_FIELDS} FROM users
            WHERE lower(btrim(email)) = :email
            LIMIT 2 FOR UPDATE
        """), {"email": email}).mappings().all()
        if not matches:
            return None, "owner_account_not_found"
        if len(matches) != 1:
            return None, "owner_account_ambiguous"
        account = matches[0]
        if account["role"] != "customer" or not account["email_verified"] or account["suspended_at"]:
            return None, "owner_account_ineligible"

        owner = conn.execute(text(f"""
            UPDATE users SET role = 'owner', session_version = session_version + 1
            WHERE id = :id
            RETURNING {USER_FIELDS}
        """), {"id": account["id"]}).mappings().one()
        audit(conn, owner["id"], owner["id"], "provision_owner")
        return owner, "owner_provisioned"


def _reject_owner_access(reason, status=404):
    current_app.logger.warning("Owner access rejected reason=%s", reason)
    return jsonify(ok=False), status


def install(app, get_engine):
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
                        and (user["role"] != "owner" or _has_owner_link())):
                    g.account = user
                else:
                    session.pop("user_id", None)
                    session.pop("proof", None)
                    session.pop("owner_link_fingerprint", None)

        if endpoint not in PUBLIC_ENDPOINTS and g.account is None:
            return redirect("/login", code=303)
        if (endpoint in {"admin_dashboard", "admin_account_status", "admin_complimentary_create",
                         "admin_complimentary_manage", "db_status", "generate_test_lab"}
                and not is_owner()):
            abort(403)
        if (request.method not in {"GET", "HEAD", "OPTIONS"}
                and endpoint not in {"stripe_webhook", "owner_access"} and endpoint not in EMAIL_CSRF_ENDPOINTS
                and not valid_csrf()):
            abort(400, "Invalid CSRF token. Reload the page and try again.")

    @app.after_request
    def protect_private_responses(response):
        endpoint = request.endpoint
        if endpoint != "static" and (
            endpoint not in PUBLIC_ENDPOINTS or session.modified
            or endpoint in {"register", "login", "owner_access", "logout"}
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer" if endpoint == "owner_access" else "same-origin"
        if endpoint == "owner_access":
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            )
        return response

    @app.route("/owner-access", methods=["GET", "POST"])
    def owner_access():
        if request.method in {"GET", "HEAD"}:
            return render_template("owner_access.html")
        token = _owner_token()
        if not token:
            return _reject_owner_access("token_configuration_invalid")
        payload = request.get_json(silent=True)
        supplied = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(supplied, str) or not supplied.strip():
            return _reject_owner_access("token_missing")
        supplied = supplied.strip()
        if not supplied.isascii() or not hmac.compare_digest(supplied, token):
            return _reject_owner_access("token_mismatch")
        engine = get_engine()
        if engine is None:
            return _reject_owner_access("database_not_configured", 503)
        try:
            owner, reason = _find_or_activate_owner(engine)
        except SQLAlchemyError:
            return _reject_owner_access("database_error", 503)
        if owner is None:
            return _reject_owner_access(reason)
        if reason == "owner_provisioned":
            current_app.logger.warning("Owner access activated reason=%s", reason)
        sign_in(owner)
        session["owner_link_fingerprint"] = _owner_fingerprint(token)
        return jsonify(ok=True, redirect=url_for("admin_dashboard"))
