# BUTTN master owner setup

## Railway service variables

Set these on the BUTTN **web service** in the intended Railway environment. Stage
the changes with the reviewed release, then deploy manually when ready.

| Variable | Value |
| --- | --- |
| `SECRET_KEY` | Required at startup. Keep the existing value if it is a strong, private random key. Otherwise generate one with `python -c 'import secrets; print(secrets.token_hex(32))'`. Deploying the new cookie format signs customers out once. |
| `OWNER_MFA_ENCRYPTION_KEY` | New. Generate once with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` after installing `requirements.txt`. Save the key in a protected backup. The owner’s encrypted authenticator requires the same key after restarts and redeployments. |

Railway continues using the existing `DATABASE_URL`, `TURNSTILE_SITE_KEY`,
`TURNSTILE_SECRET_KEY`, `STRIPE_SECRET_KEY`, and `STRIPE_WEBHOOK_SECRET`. Stripe
revenue uses read access to Stripe balance transactions. A restricted Stripe
key needs that permission in addition to its existing billing permissions.
The dashboard loads the last 30 days of account-wide Stripe payments and
refunds on request. It displays separate currency totals in Stripe minor units,
with net amounts after applicable Stripe fees. The Paid total uses the
application’s synced Stripe subscriptions for the current Stripe mode.

## Activate the designated account

1. Register the designated email at `/register` if needed, verify it through the
   existing email flow, and confirm it can sign in. Use an active account you control.
2. Set the two variables above and manually release the reviewed revision. Wait
   for the web service to be healthy over HTTPS. The application uses its
   existing PostgreSQL initialization to add the role, suspension, and audit
   fields without rewriting existing account or subscription data.
3. Open a private interactive terminal in the running BUTTN web service. Railway
   CLI users can run `railway ssh --service WEB_SERVICE --environment ENVIRONMENT`
   from the linked Railway project. In the deployed application directory run:

   ```sh
   python -m flask --app app provision-owner --email 'YOUR_VERIFIED_EMAIL'
   ```

4. Check the email in the confirmation prompt. Add the displayed setup key as a
   time-based authenticator entry and enter the current six-digit code at the
   hidden prompt. Keep the setup key private and store a backup in your password
   manager. Provisioning grants the single owner role and records the change in
   the audit log. The command refuses to provision a second account.
5. Wait for a fresh authenticator code. Sign in normally, complete the authenticator
   challenge, and open `/admin`. The owner gets Pro access immediately, including
   accounts and profiles that have no subscription or an expired trial.

Suspension blocks private access immediately and invalidates existing sessions.
Reactivation allows fresh sign-ins. Existing public profile URLs and billing
relationships remain active. Record-preserving controls remain available in the
owner dashboard. The owner is excluded from self-deletion and customer
suspension controls.

## Verify locally

```sh
python -m pip install -r requirements.txt pytest
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export TEST_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@localhost:5432/DISPOSABLE_DB'
python -m pytest -q
```

Automated tests use disposable PostgreSQL schemas and mock Stripe, Turnstile,
and SES responses. After the manual release, verify real Turnstile registration,
the Stripe overview with the service's live Stripe credentials, and the owner
MFA flow on the production HTTPS origin.
