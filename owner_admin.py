"""Owner-only account controls and read-only Stripe reporting."""
from collections import defaultdict
import json
import time
import urllib.parse
import urllib.request

from flask import abort, current_app, g, redirect, render_template, request
from markupsafe import Markup
from sqlalchemy import text

from account_security import audit
from auth_email import csrf_field


def stripe_revenue(key, now=None):
    """Report posted payment activity in Stripe minor units, per currency."""
    if not key:
        return None
    now = int(time.time()) if now is None else now
    params = {"limit": 100, "created[gte]": now - 30 * 86400, "created[lte]": now}
    totals = defaultdict(lambda: {"gross": 0, "refunds": 0, "net": 0})
    # Bound dashboard latency; never present a partial period as complete.
    deadline = time.monotonic() + 8
    for _ in range(20):
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            break
        url = "https://api.stripe.com/v1/balance_transactions?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            page = json.load(response)
        rows = page["data"]
        for row in rows:
            category = row.get("reporting_category")
            if category not in {"charge", "charge_refund", "charge_refund_reversal"}:
                continue
            total = totals[row["currency"].upper()]
            total["gross" if category == "charge" else "refunds"] += row["amount"]
            total["net"] += row["net"]
        if not page["has_more"]:
            return dict(sorted(totals.items()))
        params["starting_after"] = rows[-1]["id"]
    raise ValueError("Stripe report exceeded the dashboard request limit")


def install(app, get_engine, stripe_mode, stripe_key, navigation, nav_css):
    @app.route("/admin")
    def admin_dashboard():
        query = (request.args.get("q") or "").strip()[:254]
        page = max(1, min(100000, request.args.get("page", default=1, type=int)))
        try:
            mode = stripe_mode()
        except ValueError:
            mode = None
        params = {
            "query": "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%",
            "mode": mode, "offset": (page - 1) * 25,
        }
        with get_engine().connect() as conn:
            stats = conn.execute(text("""
                WITH paid AS (
                    SELECT DISTINCT user_id FROM buttn_stripe_subscriptions
                    WHERE livemode = :mode AND grants_pro
                )
                SELECT COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE email_verified) AS verified,
                    COUNT(*) FILTER (WHERE NOT email_verified) AS unverified,
                    COUNT(*) FILTER (WHERE suspended_at IS NULL AND email_verified) AS active,
                    COUNT(*) FILTER (WHERE suspended_at IS NOT NULL) AS suspended,
                    COUNT(*) FILTER (WHERE u.role = 'customer' AND (u.account_type = 'free'
                        OR (u.account_type = 'trial' AND COALESCE(u.trial_ends_at, NOW()) <= NOW()))) AS free,
                    COUNT(*) FILTER (WHERE u.role = 'customer' AND u.account_type = 'trial'
                        AND u.trial_ends_at > NOW()) AS trial,
                    COUNT(paid.user_id) AS paid
                FROM users u LEFT JOIN paid ON paid.user_id = u.id
            """), params).mappings().one()
            customers = conn.execute(text("""
                SELECT u.id, u.email, u.email_verified, u.role, u.suspended_at, u.created_at, u.trial_ends_at,
                    CASE WHEN u.role = 'owner' THEN 'Owner'
                         WHEN u.account_type = 'pro' THEN 'Pro'
                         WHEN u.account_type = 'trial' AND u.trial_ends_at > NOW() THEN 'Trial'
                         ELSE 'Free' END AS plan,
                    COALESCE(profiles.usernames, '') AS usernames,
                    COALESCE(billing.statuses, '') AS subscription_status
                FROM users u
                LEFT JOIN LATERAL (
                    SELECT string_agg(p.username, ', ' ORDER BY p.username) AS usernames
                    FROM profiles p WHERE p.user_id = u.id
                ) profiles ON TRUE
                LEFT JOIN LATERAL (
                    SELECT string_agg(DISTINCT s.status, ', ' ORDER BY s.status) AS statuses
                    FROM buttn_stripe_subscriptions s WHERE s.user_id = u.id AND s.livemode = :mode
                ) billing ON TRUE
                WHERE u.email ILIKE :query ESCAPE '!' OR EXISTS (
                    SELECT 1 FROM profiles p WHERE p.user_id = u.id AND p.username ILIKE :query ESCAPE '!'
                )
                ORDER BY u.created_at DESC, u.id DESC LIMIT 26 OFFSET :offset
            """), params).mappings().all()
            events = conn.execute(text("""
                SELECT actor_id, target_id, action, created_at
                FROM admin_audit_log ORDER BY id DESC LIMIT 25
            """)).mappings().all()

        revenue = None
        if request.args.get("revenue") == "1":
            try:
                if mode is not None:
                    revenue = stripe_revenue(stripe_key())
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                current_app.logger.warning("Stripe revenue overview unavailable")
        return render_template(
            "owner_admin.html", navigation=Markup(navigation()), nav_css=Markup(nav_css()),
            csrf=Markup(csrf_field()), stats=stats, customers=customers[:25], events=events,
            q=query, page=page, has_more=len(customers) > 25, revenue=revenue,
            revenue_requested=request.args.get("revenue") == "1",
            stripe_mode={True: "Live", False: "Test", None: "Unconfigured"}[mode],
            status=request.args.get("status") if request.args.get("status") in {"suspend", "reactivate"} else "",
        )

    @app.post("/admin/accounts/<int:user_id>/status")
    def admin_account_status(user_id):
        action = request.form.get("action")
        if action not in {"suspend", "reactivate"} or request.form.get("confirm") != action:
            abort(400)
        suspend = action == "suspend"
        actor = g.account["id"]
        with get_engine().begin() as conn:
            changed = conn.execute(text("""
                UPDATE users SET suspended_at = CASE WHEN :suspend THEN NOW() ELSE NULL END,
                    session_version = session_version + 1
                WHERE id = :id AND role = 'customer' AND (suspended_at IS NULL) = :suspend
                RETURNING id
            """), {"id": user_id, "suspend": suspend}).scalar()
            if changed is None:
                target = conn.execute(text("SELECT role FROM users WHERE id = :id"), {"id": user_id}).scalar()
                if target != "customer":
                    abort(404)
                return redirect("/admin", code=303)
            audit(conn, actor, user_id, action)
        return redirect("/admin?status=" + action, code=303)
