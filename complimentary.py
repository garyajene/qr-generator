"""Complimentary Pro grants, independent of the account's billing plan."""

from sqlalchemy import text

DURATIONS = {"30": 30, "90": 90, "lifetime": None}
ACTIVE = "(cp.user_id IS NOT NULL AND cp.revoked_at IS NULL AND (cp.expires_at IS NULL OR cp.expires_at > NOW()))"


def migrate(conn):
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS complimentary_pro (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            expires_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ,
            invited BOOLEAN NOT NULL DEFAULT FALSE
        )
    """))


def grant(conn, user_id, duration, *, invited=False):
    conn.execute(text("""
        INSERT INTO complimentary_pro (user_id, expires_at, invited)
        VALUES (:id, NOW() + CAST(:days AS INTEGER) * INTERVAL '1 day', :invited)
        ON CONFLICT (user_id) DO UPDATE SET
            expires_at = CASE
                WHEN complimentary_pro.revoked_at IS NULL AND complimentary_pro.expires_at IS NULL THEN NULL
                ELSE GREATEST(CASE WHEN complimentary_pro.revoked_at IS NULL THEN complimentary_pro.expires_at END, NOW())
                    + CAST(:days AS INTEGER) * INTERVAL '1 day'
            END,
            revoked_at = NULL
    """), {"id": user_id, "days": DURATIONS[duration], "invited": invited})
