"""Security integration tests against an isolated PostgreSQL schema."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, text
from werkzeug.security import generate_password_hash

import app as buttn
import owner_admin


PASSWORD = "fixture-only-password"


@pytest.fixture
def security_db(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "security_test_" + secrets.token_hex(8)
    database = create_engine(url)
    with database.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(buttn, "engine", scoped)
    monkeypatch.setattr(buttn, "_db_initialized", False)
    monkeypatch.setitem(buttn.app.config, "TESTING", True)
    buttn.init_database()
    try:
        yield scoped
    finally:
        scoped.dispose()
        with database.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        database.dispose()


def add_user(db, email, *, verified=True, plan="trial"):
    with db.begin() as conn:
        return conn.execute(text("""
            INSERT INTO users (email, password_hash, email_verified, account_type)
            VALUES (:email, :password, :verified, :plan) RETURNING id
        """), {"email": email, "password": generate_password_hash(PASSWORD),
               "verified": verified, "plan": plan}).scalar_one()


def csrf(client, path):
    response = client.get(path)
    return re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))[1]


def login(client, email, **extra):
    return client.post("/login", data={"csrf_token": csrf(client, "/login"),
                                       "email": email, "password": PASSWORD, **extra})


@pytest.fixture
def owner_link_token(monkeypatch):
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("BUTTN_OWNER_LINK_TOKEN", token)
    monkeypatch.delenv("BUTTN_OWNER_EMAIL", raising=False)
    return token


def redeem(client, token):
    return client.post("/owner-access", json={"token": token})


def test_owner_link_rejects_missing_or_invalid_tokens(monkeypatch, owner_link_token, caplog):
    client = buttn.app.test_client()
    response = client.get("/owner-access")
    assert response.status_code == 200
    assert owner_link_token.encode() not in response.data
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    for token in ("", None, "é" * 43, secrets.token_urlsafe(32)):
        assert redeem(client, token).status_code == 404
    assert client.post("/owner-access", data={"token": owner_link_token}).status_code == 404
    monkeypatch.delenv("BUTTN_OWNER_LINK_TOKEN")
    assert redeem(client, owner_link_token).status_code == 404
    assert client.get("/admin").location == "/login"
    for reason in ("token_missing", "token_mismatch", "token_configuration_invalid"):
        assert "reason=" + reason in caplog.text


def test_owner_activation_normalizes_config_and_legacy_account_email(
    security_db, monkeypatch, owner_link_token, caplog,
):
    email = "  Master@Example.com "
    owner_id = add_user(security_db, email, plan="pro")
    monkeypatch.setenv("BUTTN_OWNER_EMAIL", " master@example.com ")
    monkeypatch.setenv("BUTTN_OWNER_LINK_TOKEN", owner_link_token + "\n")
    client = buttn.app.test_client()
    wrong_token = secrets.token_urlsafe(32)
    assert redeem(client, wrong_token).status_code == 404
    assert "reason=token_mismatch" in caplog.text

    assert redeem(client, owner_link_token + " ").json == {"ok": True, "redirect": "/admin"}
    assert client.get("/admin").status_code == 200
    assert b"BUTTN Pro" in client.get("/account").data
    assert "reason=owner_provisioned" in caplog.text
    for private_value in (owner_link_token, wrong_token, email.strip(), "master@example.com"):
        assert private_value not in caplog.text
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT id, email, account_type FROM users WHERE role = 'owner'")).one() == (
            owner_id, email, "pro",
        )


def test_owner_activation_rejects_ambiguous_email(security_db, monkeypatch, owner_link_token, caplog):
    monkeypatch.setenv("BUTTN_OWNER_EMAIL", "master@example.com")
    add_user(security_db, "MASTER@example.com")
    add_user(security_db, "master@example.com")
    assert redeem(buttn.app.test_client(), owner_link_token).status_code == 404
    assert "reason=owner_account_ambiguous" in caplog.text
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM users WHERE role = 'owner'")).scalar_one() == 0


def test_owner_provisioning_requires_active_verified_account_and_is_idempotent(
    security_db, monkeypatch, owner_link_token,
):
    email = "master@example.com"
    owner_id = add_user(security_db, email, verified=False)
    other_id = add_user(security_db, "other@example.com")
    monkeypatch.setenv("BUTTN_OWNER_EMAIL", email)
    assert redeem(buttn.app.test_client(), owner_link_token).status_code == 404
    with security_db.begin() as conn:
        conn.execute(text("UPDATE users SET email_verified = TRUE, suspended_at = NOW() WHERE id = :id"),
                     {"id": owner_id})
    assert redeem(buttn.app.test_client(), owner_link_token).status_code == 404
    with security_db.begin() as conn:
        conn.execute(text("UPDATE users SET suspended_at = NULL WHERE id = :id"), {"id": owner_id})

    def activate(_):
        return redeem(buttn.app.test_client(), owner_link_token).json

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(activate, range(2))) == [{"ok": True, "redirect": "/admin"}] * 2

    monkeypatch.setenv("BUTTN_OWNER_EMAIL", "other@example.com")
    assert redeem(buttn.app.test_client(), owner_link_token).status_code == 404
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT id, role FROM users ORDER BY id")).all() == [
            (owner_id, "owner"), (other_id, "customer"),
        ]
        assert conn.execute(text("SELECT target_id FROM admin_audit_log")).scalars().all() == [owner_id]


def test_existing_owner_preserved_and_token_rotation_revokes_session(
    security_db, monkeypatch, owner_link_token,
):
    owner_id = add_user(security_db, "previous-owner@example.com")
    with security_db.begin() as conn:
        conn.execute(text("UPDATE users SET role = 'owner', session_version = 7 WHERE id = :id"), {"id": owner_id})
    client = buttn.app.test_client()
    assert redeem(client, owner_link_token).json == {"ok": True, "redirect": "/admin"}
    assert client.get("/admin").status_code == 200
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT id, session_version FROM users WHERE role = 'owner'")).one() == (owner_id, 7)
        assert conn.execute(text("SELECT COUNT(*) FROM admin_audit_log")).scalar_one() == 0

    # A previously signed MFA session cannot reach the dashboard after migration.
    with client.session_transaction() as owner_session:
        owner_session.pop("owner_link_fingerprint")
        owner_session["owner_mfa"] = True
    assert client.get("/admin").location == "/login"
    assert redeem(client, owner_link_token).status_code == 200
    rotated = secrets.token_urlsafe(32)
    monkeypatch.setenv("BUTTN_OWNER_LINK_TOKEN", rotated)
    assert client.get("/admin").location == "/login"
    assert redeem(client, owner_link_token).status_code == 404
    assert redeem(client, rotated).status_code == 200


def test_public_and_private_route_boundaries(security_db):
    client = buttn.app.test_client()
    for path in ("/", "/login", "/register", "/forgot-password", "/resend-verification",
                 "/buttn/test", "/test", "/buttn/contact/test"):
        assert client.get(path).status_code == 200, path
    for path in ("/verify-email", "/reset-password"):
        assert client.get(path).status_code == 400
    for path in ("/generate", "/generate-test", "/account", "/account/upgrade",
                 "/buttn/edit/test", "/buttn/start/test", "/account/leads/test",
                 "/account/leads/test/export", "/account/analytics/test", "/admin",
                 "/db-status", "/api/check-url", "/api/spotlight-thumbnail",
                 "/api/spotlight-thumbnail-image"):
        response = client.get(path)
        assert (response.status_code, response.location) == (303, "/login"), path
    for path in ("/generate", "/account/delete", "/account/create-profile",
                 "/admin/accounts/1/status", "/buttn/edit/test"):
        assert client.post(path).location == "/login"
    response = buttn.app.test_client().get("/login")
    cookie = response.headers["Set-Cookie"]
    assert cookie.startswith("__Host-buttn-session=")
    assert all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"))
    assert response.headers["Cache-Control"] == "no-store"


def test_customer_owns_only_their_profiles_and_account(security_db):
    client = buttn.app.test_client()
    unverified_id = add_user(security_db, "pending@example.com", verified=False)
    customer_id = add_user(security_db, "customer@example.com")
    other_id = add_user(security_db, "other@example.com")
    with security_db.begin() as conn:
        conn.execute(text("INSERT INTO profiles (username, name, user_id) VALUES ('other-qr', 'Private target', :id)"),
                     {"id": other_id})
    assert b"verify your email" in login(client, "pending@example.com").data
    assert client.get("/generate").location == "/login"
    assert login(client, "customer@example.com", role="owner", user_id=unverified_id).location == "/account"
    token = csrf(client, "/account")
    assert client.get("/generate").status_code == 200
    assert client.get("/admin").status_code == 403
    assert client.get("/generate-test").status_code == 403
    assert client.post(f"/admin/accounts/{other_id}/status", data={"csrf_token": token}).status_code == 403
    for path in ("/buttn/edit/other-qr", "/buttn/start/other-qr"):
        assert client.get(path).status_code == 404
        assert client.post(path, data={"csrf_token": token, "name": "changed"}).status_code == 404
    for path in ("/account/leads/other-qr", "/account/leads/other-qr/export", "/account/analytics/other-qr"):
        assert client.get(path).location == "/account"
    assert client.get("/api/check-url?username=other-qr&current=other-qr").json["available"] is False

    assert client.post("/account/create-profile", data={"username": "my-qr"}).status_code == 400
    assert client.post("/generate", headers={"X-CSRF-Token": "wrong"}).status_code == 400
    assert client.post("/generate", headers={"X-CSRF-Token": token}).status_code == 200
    assert client.post("/logout").status_code == 400
    setup = client.post("/buttn/start/test", data={"csrf_token": token, "bg_override": "#334455"})
    assert b"Create your BUTTN profile" in setup.data
    assert b'value="#334455"' in setup.data
    created = client.post("/account/create-profile", data={
        "csrf_token": token, "username": "my-qr", "profile_name": "My profile",
        "bg_override": "#334455", "user_id": other_id,
    })
    assert created.location == "/buttn/edit/my-qr"
    assert b"My profile" in client.get(created.location).data
    client.post(created.location, data={"csrf_token": token, "name": "changed", "buttn_url": "other-qr"})
    assert client.post("/account/delete", data={"csrf_token": token, "confirm_email": "other@example.com",
                                                "user_id": other_id}).status_code == 200
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT user_id, header_bg_color FROM profiles WHERE username = 'my-qr'")).one() == (customer_id, "#334455")
        assert conn.execute(text("SELECT name FROM profiles WHERE username = 'other-qr'")).scalar_one() == "Private target"
        assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 3
    assert b"Private target" in buttn.app.test_client().get("/other-qr").data
    assert client.post("/logout", data={"csrf_token": token}).location == "/login"
    assert client.get("/account").location == "/login"


def test_owner_link_plan_admin_controls_and_auditing(security_db, monkeypatch, owner_link_token):
    monkeypatch.setattr(buttn, "STRIPE_SECRET_KEY", "sk_test_fixture")
    customer_id = add_user(security_db, "subscriber@example.com", plan="pro")
    owner_id = add_user(security_db, "master@example.com")
    monkeypatch.setenv("BUTTN_OWNER_EMAIL", "master@example.com")
    with security_db.begin() as conn:
        conn.execute(text("""
            INSERT INTO profiles (username, user_id)
            SELECT 'owner-profile-' || idx, :id FROM generate_series(1, 10) AS idx
        """), {"id": owner_id})
        conn.execute(text("INSERT INTO profiles (username, user_id) VALUES ('paid-profile', :id)"), {"id": customer_id})
        conn.execute(text("""
            INSERT INTO buttn_stripe_subscriptions VALUES ('sub_fixture', :id, 'cus_fixture', FALSE, 'active', TRUE, NOW())
        """), {"id": customer_id})
        conn.execute(text("UPDATE users SET trial_ends_at = NOW() - INTERVAL '1 day' WHERE id = :id"), {"id": owner_id})
    customer = buttn.app.test_client()
    assert login(customer, "subscriber@example.com").location == "/account"
    cookie = customer.get_cookie(buttn.app.config["SESSION_COOKIE_NAME"]).value

    owner = buttn.app.test_client()
    # The designated email does not grant access through password login.
    assert login(owner, "master@example.com").location == "/account"
    assert owner.get("/admin").status_code == 403
    assert redeem(owner, owner_link_token).json == {"ok": True, "redirect": "/admin"}
    assert login(buttn.app.test_client(), "master@example.com").status_code == 403

    dashboard = owner.get("/admin?q=paid-profile")
    assert dashboard.status_code == 200
    assert b"subscriber@example.com" in dashboard.data
    assert b"master@example.com" not in dashboard.data
    assert b"cus_fixture" not in dashboard.data
    assert b"<dt>Paid</dt><dd>1</dd>" in dashboard.data
    assert b"subscriber@example.com" in owner.get("/admin?q=SUBSCRIBER").data
    assert b"No matching accounts" in owner.get("/admin?q=%25").data
    with monkeypatch.context() as context:
        context.setattr(buttn, "STRIPE_SECRET_KEY", "")
        unconfigured = owner.get("/admin?revenue=1")
        assert unconfigured.status_code == 200
        assert b"Stripe revenue is unavailable" in unconfigured.data
    assert b"BUTTN Pro" in owner.get("/account").data
    assert b"Upgrade to Pro" not in owner.get("/account").data
    assert owner.get("/generate-test").status_code == 200
    token = csrf(owner, "/admin")
    assert owner.post("/account/upgrade", data={"csrf_token": token}).location == "/account"
    assert owner.post("/account/delete", data={"csrf_token": token, "confirm_email": "master@example.com"}).status_code == 403
    response = owner.post("/account/create-profile", data={"csrf_token": token,
                                                          "username": "owner-extra", "profile_name": "Extra"})
    assert response.location == "/buttn/edit/owner-extra"
    assert b"data-link-row=" in owner.get(response.location).data
    data = {f"link{i}_label": f"Owner link {i}" for i in range(1, 21)}
    data.update(csrf_token=token, name="Extra")
    assert owner.post(response.location, data=data).location == "/owner-extra"
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM profile_links")).scalar_one() == 20

    path = f"/admin/accounts/{customer_id}/status"
    assert owner.post(path, data={"action": "suspend", "confirm": "suspend"}).status_code == 400
    assert owner.post(path, data={"csrf_token": token, "action": "suspend"}).status_code == 400
    assert owner.post(f"/admin/accounts/{owner_id}/status", data={
        "csrf_token": token, "action": "suspend", "confirm": "suspend",
    }).status_code == 404
    for action in ("suspend", "reactivate"):
        response = owner.post(path, data={"csrf_token": token, "action": action, "confirm": action})
        assert response.location == f"/admin?status={action}"
        assert owner.post(path, data={"csrf_token": token, "action": action, "confirm": action}).location == "/admin"
        customer.set_cookie(buttn.app.config["SESSION_COOKIE_NAME"], cookie)
        assert customer.get("/generate").location == "/login"
        assert buttn.app.test_client().get("/paid-profile").status_code == 200
        if action == "suspend":
            assert login(customer, "subscriber@example.com").status_code == 403
            assert customer.get("/api/check-url").location == "/login"
    assert login(customer, "subscriber@example.com").location == "/account"
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT actor_id, target_id, action FROM admin_audit_log ORDER BY id")).all() == [
            (owner_id, owner_id, "provision_owner"),
            (owner_id, customer_id, "suspend"),
            (owner_id, customer_id, "reactivate"),
        ]
        assert conn.execute(text("SELECT account_type FROM users WHERE id=:id"), {"id": customer_id}).scalar_one() == "pro"


def test_turnstile_server_validation_and_role_injection(security_db, monkeypatch):
    client = buttn.app.test_client()
    monkeypatch.setattr(buttn, "TURNSTILE_SITE_KEY", "site-fixture")
    monkeypatch.setattr(buttn, "TURNSTILE_SECRET_KEY", "server-fixture")
    monkeypatch.setattr(buttn.auth_email, "send_for_user", lambda *_: True)
    provider = Mock(side_effect=[BytesIO(b'{"success":"false"}'), TimeoutError(), BytesIO(b'{"success":true}')])
    monkeypatch.setattr(buttn.urllib.request, "urlopen", provider)
    form = {"csrf_token": csrf(client, "/register"), "email": "new@example.com", "password": PASSWORD,
            "role": "owner", "email_verified": True}
    assert b"security check" in client.post("/register", data=form).data
    assert provider.call_count == 0
    form["cf-turnstile-response"] = "submitted-token"
    for _ in range(2):
        assert b"security check" in client.post("/register", data=form).data
    assert b"Account created" in client.post("/register", data=form).data
    req = provider.call_args.args[0]
    assert req.full_url == "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    assert b"secret=server-fixture&response=submitted-token" in req.data
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT role, email_verified FROM users")).one() == ("customer", False)


def test_webhook_still_checks_stripe_signature_without_csrf(monkeypatch):
    monkeypatch.setattr(buttn, "STRIPE_WEBHOOK_SECRET", "whsec_fixture")
    monkeypatch.setattr(buttn, "STRIPE_SECRET_KEY", "sk_test_fixture")
    client = buttn.app.test_client()
    body = json.dumps({"id": "evt_fixture", "type": "unhandled", "livemode": False, "data": {"object": {}}}).encode()
    timestamp = str(int(time.time()))
    digest = hmac.new(b"whsec_fixture", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    header = {"Stripe-Signature": f"t={timestamp},v1={digest}"}
    assert client.post("/stripe/webhook", data=body).status_code == 400
    assert client.post("/stripe/webhook", data=body + b" ", headers=header).status_code == 400
    assert client.post("/stripe/webhook", data=body, headers=header).status_code == 200


def test_stripe_revenue_reads_actual_posted_transactions_and_paginates(monkeypatch):
    def row(row_id, category, currency, amount, net):
        return dict(id=row_id, reporting_category=category, currency=currency, amount=amount, net=net)

    pages = [
        {"data": [row("txn_1", "charge", "usd", 1500, 1410),
                  row("txn_2", "payout", "usd", -3000, -3000)], "has_more": True},
        {"data": [row("txn_3", "charge_refund", "usd", -500, -500),
                  row("txn_4", "charge", "eur", 1000, 900)], "has_more": False},
    ]
    provider = Mock(side_effect=[BytesIO(json.dumps(page).encode()) for page in pages])
    monkeypatch.setattr(owner_admin.urllib.request, "urlopen", provider)
    assert owner_admin.stripe_revenue("sk_test_fixture", now=3_000_000) == {
        "USD": {"gross": 1500, "refunds": -500, "net": 910},
        "EUR": {"gross": 1000, "refunds": 0, "net": 900},
    }
    assert provider.call_args.args[0].full_url.endswith("starting_after=txn_2")
    assert provider.call_args.args[0].get_header("Authorization") == "Bearer sk_test_fixture"


def test_thumbnail_backend_does_not_fetch_unknown_hosts(monkeypatch):
    fetch = Mock()
    monkeypatch.setattr(buttn, "_fetch_text_url", fetch)
    monkeypatch.setattr(buttn, "_fetch_json_url", fetch)
    for url in ("https://example.com", "https://unknown.instagram.com",
                "https://vimeo.com.example.com", "https://instagram.com:444"):
        assert buttn._spotlight_thumbnail_url(url) == ""
    assert buttn._spotlight_thumbnail_url("https://www.youtube.com/watch?v=sample") == (
        "https://img.youtube.com/vi/sample/hqdefault.jpg"
    )
    fetch.assert_not_called()


def test_complimentary_invitation_setup_and_expiration(security_db, monkeypatch, owner_link_token):
    import auth_email

    master_id = add_user(security_db, "master@example.com")
    with security_db.begin() as conn:
        conn.execute(text("UPDATE users SET role = 'owner' WHERE id = :id"), {"id": master_id})
    owner = buttn.app.test_client()
    assert redeem(owner, owner_link_token).status_code == 200
    dashboard = owner.get("/admin").get_data(as_text=True)
    form = re.search(r'<form class="create-account" method="post" action="/admin/complimentary/create">(.*?)</form>',
                     dashboard, re.S)[1]
    assert '<button type="submit">Create Complimentary Account</button>' in form
    assert "<summary" not in dashboard.split("</section>", 1)[0]
    csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', form)[1]
    ses = Mock()
    monkeypatch.setattr(auth_email.boto3, "client", Mock(return_value=ses))

    def invite():
        return owner.post("/admin/complimentary/create", data={
            "email": " Guest@example.com ", "duration": "30", "csrf_token": csrf_token,
        })

    ses.send_email.side_effect = OSError("Fixture delivery failure")
    assert invite().status_code == 303
    assert invite().status_code == 303
    ses.send_email.assert_called_once()
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM account_email_tokens WHERE purpose = 'setup'")).scalar_one() == 0
        pending_id = conn.execute(text("SELECT id FROM users WHERE email = 'guest@example.com'")).scalar_one()
    ses.send_email.side_effect = None
    assert owner.post(f"/admin/complimentary/{pending_id}", data={
        "csrf_token": csrf_token, "action": "resend",
    }).status_code == 303
    assert ses.send_email.call_count == 2
    message = ses.send_email.call_args.kwargs
    assert message["Destination"]["ToAddresses"] == ["guest@example.com"]
    setup = re.search(r"https://mybuttn.com(/account/setup-password\?token=[\w-]+)", message["Message"]["Body"]["Text"]["Data"])[1]

    with security_db.begin() as conn:
        guest_id = conn.execute(text("""
            SELECT u.id FROM users u JOIN complimentary_pro cp ON cp.user_id = u.id
            WHERE u.email = 'guest@example.com' AND NOT u.email_verified AND u.account_type = 'free'
              AND cp.expires_at BETWEEN NOW() + INTERVAL '29 days' AND NOW() + INTERVAL '30 days'
        """)).scalar_one()
        conn.execute(text("INSERT INTO profiles (username, user_id) VALUES ('guest-profile', :id)"), {"id": guest_id})
    assert buttn._db_profile_account_type("guest-profile") == "pro"
    assert b"guest@example.com" not in owner.get("/admin").data
    complimentary_page = owner.get("/admin?group=complimentary").data
    assert b"guest@example.com" in complimentary_page and b"<dt>Paid</dt><dd>0</dd>" in complimentary_page

    guest = buttn.app.test_client()
    assert guest.get(setup.replace("/account/setup-password", "/reset-password")).status_code == 400
    token = csrf(guest, setup)
    assert guest.post(setup, data={"csrf_token": token, "password": PASSWORD,
                                   "confirm_password": PASSWORD}).status_code == 200
    assert guest.get(setup).status_code == 400
    assert login(guest, "guest@example.com").location == "/account"
    assert b"Upgrade to Pro" not in guest.get("/account").data

    guest_csrf = csrf(guest, "/account")
    assert guest.post("/admin/complimentary/create", data={"csrf_token": guest_csrf}).status_code == 403
    assert guest.post(f"/admin/complimentary/{guest_id}", data={
        "csrf_token": guest_csrf, "action": "grant", "duration": "lifetime",
    }).status_code == 403

    with security_db.begin() as conn:
        conn.execute(text("UPDATE complimentary_pro SET expires_at = NOW() - INTERVAL '1 hour' WHERE user_id = :id"),
                     {"id": guest_id})
        assert conn.execute(text("SELECT COUNT(*) FROM buttn_stripe_subscriptions")).scalar_one() == 0
    assert buttn._db_profile_account_type("guest-profile") == "free"
    assert b"Upgrade to Pro" in guest.get("/account").data
    assert buttn.app.test_client().get("/guest-profile").status_code == 200


def test_owner_grant_extension_lifetime_and_revocation_preserve_paid_plan(
    security_db, monkeypatch, owner_link_token,
):
    master_id = add_user(security_db, "master@example.com")
    customer_id = add_user(security_db, "paid@example.com", plan="pro")
    monkeypatch.setattr(buttn, "STRIPE_SECRET_KEY", "sk_test_fixture")
    with security_db.begin() as conn:
        conn.execute(text("UPDATE users SET role = 'owner' WHERE id = :id"), {"id": master_id})
        conn.execute(text("""
            INSERT INTO buttn_stripe_subscriptions
            VALUES ('sub_fixture', :id, 'cus_fixture', FALSE, 'active', TRUE, NOW())
        """), {"id": customer_id})
    owner = buttn.app.test_client()
    assert redeem(owner, owner_link_token).status_code == 200
    csrf_token = csrf(owner, "/admin")

    def change(action, duration=""):
        return owner.post(f"/admin/complimentary/{customer_id}", data={
            "action": action, "duration": duration, "csrf_token": csrf_token,
        })

    def expiry():
        with security_db.connect() as conn:
            return conn.execute(text("SELECT expires_at FROM complimentary_pro WHERE user_id = :id"),
                                {"id": customer_id}).scalar_one()

    assert change("grant", "7").status_code == 400
    assert change("grant", "30").status_code == 303
    first_expiry = expiry()
    assert change("grant", "90").status_code == 303
    assert (expiry() - first_expiry).days == 90
    assert change("grant", "lifetime").status_code == 303
    assert expiry() is None
    assert change("revoke").status_code == 303
    assert b"Revoked" in owner.get("/admin?group=complimentary").data
    with security_db.connect() as conn:
        assert conn.execute(text("SELECT account_type FROM users WHERE id = :id"),
                            {"id": customer_id}).scalar_one() == "pro"
        assert conn.execute(text("SELECT grants_pro FROM buttn_stripe_subscriptions")).scalar_one() is True
    assert b"<dt>Paid</dt><dd>1</dd>" in owner.get("/admin").data


@pytest.mark.parametrize("role", ["owner", "free", "pro"])
def test_qr_setup_keeps_signed_in_account_and_artwork(security_db, monkeypatch, owner_link_token, role):
    import base64
    from PIL import Image

    client = buttn.app.test_client()
    email = f"{role}@example.com"
    user_id = add_user(security_db, email, plan="free" if role == "owner" else role)
    if role == "owner":
        monkeypatch.setenv("BUTTN_OWNER_EMAIL", email)
        assert redeem(client, owner_link_token).json["redirect"] == "/admin"
        assert client.get("/admin").status_code == 200
    else:
        assert login(client, email).location == "/account"

    def field(page, name):
        return re.search(rf'name="{name}"[^>]*value="([^"]+)"', page.get_data(as_text=True))[1]

    logo = BytesIO()
    Image.new("RGB", (44, 28), "red").save(logo, "PNG")
    logo.seek(0)
    generated = client.post("/generate", data={
        "csrf_token": csrf(client, "/generate"), "data": "https://example.com",
        "artfile": (logo, "logo.png"), "qr_style": "artistic",
        "bg_override": "#334455", "bg_manual_override": "1",
    })
    assert b'form="qr-setup"' in generated.data
    form = re.search(r'<form id="qr-setup"[^>]*>(.*?)</form>', generated.get_data(as_text=True), re.S)[1]
    assert 'name="artfile"' not in form
    payload = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))
    keys = ("csrf_token", "art_data", "bg_override")
    setup = client.post("/buttn/start/test", content_type="multipart/form-data",
                        data=payload)
    assert setup.status_code == 200
    assert b'action="/account/create-profile"' in setup.data
    assert b"Create or access your BUTTN account" not in setup.data
    for path in ("/login", "/register", "/forgot-password", "/resend-verification"):
        assert f'href="{path}"'.encode() not in setup.data
    data = {key: field(setup, key) for key in keys}
    assert data["art_data"] and data["art_data"] == field(generated, "art_data")
    assert f'data:image/png;base64,{data["art_data"]}'.encode() in setup.data
    assert data["bg_override"] == "#334455"
    username = f"{role}-sample"
    data.update(profile_name="Sample", username="test", from_qr_setup=field(setup, "from_qr_setup"))
    retry = client.post("/account/create-profile", data=data, content_type="multipart/form-data")
    assert b"already taken" in retry.data
    assert field(retry, "art_data") == data["art_data"]
    data = {key: field(retry, key) for key in data}
    data["username"] = username
    created = client.post("/account/create-profile", data=data, content_type="multipart/form-data")
    assert created.location == f"/buttn/edit/{username}"
    editor = client.get(created.location)
    assert b'id="live_buttn_preview"' in editor.data
    assert f'const existingLogoData = "{data["art_data"]}"'.encode() in editor.data
    assert re.search(r'<img id="current_profile_logo"[^>]+src="data:image/png;base64,' +
                     re.escape(data["art_data"]), editor.get_data(as_text=True))
    original = Image.open(BytesIO(base64.b64decode(data["art_data"])))
    assert original.size == (44, 28) and original.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
    saved = client.post(created.location, data={
        "csrf_token": field(editor, "csrf_token"), "name": "Edited", "header_bg_color": data["bg_override"],
    })
    assert saved.location == f"/{username}"
    assert b"Edited" in client.get(saved.location).data
    with security_db.connect() as conn:
        assert conn.execute(text("""
            SELECT user_id, logo_b64, header_bg_color FROM profiles WHERE username = :username
        """), {"username": username}).one() == (user_id, data["art_data"], "#334455")
    if role == "owner":
        assert client.get("/admin").status_code == 200

    assert data["art_data"].encode() in client.get(created.location).data
    replacement = BytesIO()
    Image.new("RGB", (26, 30), "blue").save(replacement, "PNG")
    replacement.seek(0)
    assert client.post(created.location, data={
        "csrf_token": data["csrf_token"], "name": "Edited", "logo_file": (replacement, "blue.png"),
    }).location == f"/{username}"
    refreshed = client.get(created.location).get_data(as_text=True)
    encoded = re.search(r'const existingLogoData = "([^"]+)"', refreshed)[1]
    assert Image.open(BytesIO(base64.b64decode(encoded))).size == (26, 30)
    assert data["art_data"] not in refreshed

    fresh = client.post("/generate", data={"csrf_token": data["csrf_token"],
                                            "data": "https://example.org", "qr_style": "simple"})
    assert b'name="art_data" value=""' in fresh.data
    assert data["art_data"].encode() not in fresh.data
    empty = client.post("/buttn/start/test", data={"csrf_token": data["csrf_token"], "art_data": ""})
    assert b'name="art_data" value=""' in empty.data


def test_large_qr_artwork_uses_bounded_setup_form(security_db):
    import base64
    from PIL import Image

    client = buttn.app.test_client()
    add_user(security_db, "large@example.com")
    login(client, "large@example.com")
    logo = BytesIO()
    Image.frombytes("RGB", (1100, 1100), os.urandom(1100 * 1100 * 3)).save(logo, "JPEG")
    logo.seek(0)
    page = client.post("/generate", data={
        "csrf_token": csrf(client, "/generate"), "data": "https://example.org",
        "artfile": (logo, "large.jpg"), "qr_style": "simple",
    }).get_data(as_text=True)
    source = re.search(r'id="art_data"[^>]*value="([^"]+)"', page)[1]
    assert len(source) > buttn.app.config["MAX_FORM_MEMORY_SIZE"]
    form = re.search(r'<form id="qr-setup"[^>]*>(.*?)</form>', page, re.S)[1]
    payload = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))
    assert Image.open(BytesIO(base64.b64decode(payload["art_data"]))).size == (600, 600)
    setup = client.post("/buttn/start/test", data=payload, content_type="multipart/form-data")
    assert setup.status_code == 200
    assert payload["art_data"].encode() in setup.data


def test_pricing_navigation_for_existing_account(security_db):
    client = buttn.app.test_client()
    add_user(security_db, "pricing@example.com")
    assert login(client, "pricing@example.com").location == "/account"
    page = client.get("/pricing")
    assert page.status_code == 200
    assert b'href="/account"' in page.data
    assert b'href="/register"' not in page.data
    assert b'href="/login"' not in page.data
    home = client.get("/")
    assert home.status_code == 200
    assert b'href="/account"' in home.data
    assert b'href="/generate"' in home.data
    assert b'href="/pricing"' in home.data
    assert b'href="/register"' not in home.data
