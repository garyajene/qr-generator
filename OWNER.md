# BUTTN private owner access

Bookmark this URL privately, replacing the placeholder with the actual token:

```text
https://mybuttn.com/owner-access#YOUR_BUTTN_OWNER_LINK_TOKEN
```

Keep the `#` before the token. The browser removes the fragment from the address
bar and sends it directly to BUTTN for sign-in, then takes you to `/admin`. The full
bookmark grants owner access. Save it in a password manager and keep it out of
GitHub, pull requests, chat, and screenshots.

## Activate in Railway

1. In a password manager, generate a **48-character random password** using only
   uppercase letters, lowercase letters, and digits. Use a fresh value dedicated
   to BUTTN. Keep it in the password manager.
2. In Railway, open **Buttn → production → qr-generator → Variables**. Add
   `BUTTN_OWNER_LINK_TOKEN` with the generated value. Seal the variable if desired
   after storing a private copy.
3. If the owner account is already provisioned, leave `BUTTN_OWNER_EMAIL` unset.
   For a first-time setup, register your intended owner email on BUTTN, complete
   email verification, and set `BUTTN_OWNER_EMAIL` to that account's email.
   If you are unsure whether an owner exists, leave the email unset and try the
   link first. If needed, set it to the intended verified account. A different
   email cannot replace an existing owner.
4. Deploy the reviewed revision and apply the staged Railway variables. Keep
   the existing `SECRET_KEY`, database, email, Turnstile, and Stripe settings.
   The new revision no longer uses `OWNER_MFA_ENCRYPTION_KEY`. You can remove it
   from the web service once the new owner link works.
5. Open the private link. On first use, a configured active, verified account
   becomes the owner only if there is no owner already. The app retains the
   account ID, existing profiles, and billing records. The owner role grants
   unlimited Pro access without a payment or expiration.

The normal login form remains available for customers. Owners sign in using the
private link. Earlier owner sessions require a fresh sign-in. To revoke the link
and sessions created with it, remove or rotate `BUTTN_OWNER_LINK_TOKEN` and apply
the Railway variable change. Save a new private bookmark after rotating.

## Troubleshoot a rejected link

Open the production web service's deploy logs and search for
`Owner access rejected`. The public page uses the same error for several cases.
`token_configuration_invalid` means the live variable is missing or fails the
format check. `token_missing` or `token_mismatch` means the browser did not send the
matching fragment. `owner_email_missing`, `owner_account_not_found`,
`owner_account_ambiguous`, and `owner_account_ineligible` indicate an account setup
problem after the token matched. `existing_owner_email_mismatch` and
`existing_owner_ineligible` indicate that the current owner failed an account
check. The logs contain reason codes only. Compare the token privately if needed.

## Dashboard

`/admin` retains the customer directory, search, suspension, reactivation, audit
history, and Stripe reporting. Suspension invalidates customer sessions and
leaves public profiles and Stripe billing records in place. The owner account
cannot be suspended or deleted through customer controls.

Stripe revenue uses read access to Stripe balance transactions. A restricted
Stripe key needs that permission in addition to its existing billing permissions.
The dashboard loads the last 30 days of account-wide Stripe payments and refunds
on request. The Paid count uses synced subscriptions for the current Stripe mode.

## Complimentary Pro

From `/admin`, enter the recipient email in **New complimentary account**,
choose 30 days, 90 days, or lifetime, then click **Create Complimentary Account**.
The recipient gets a single-use
password setup link by email. Use **Resend setup link** in **Complimentary
accounts** if delivery fails or the link expires.

For an existing customer, search the directory and choose **Grant complimentary
Pro**. An extension adds time to an active end date. A fresh or expired grant
starts from today. Revoking or expiring a grant returns the account to its
underlying plan, usually Free. Existing subscriptions and account data are
preserved.

## Local verification

Install `requirements.txt` and `pytest`. Set a local random `SECRET_KEY` and
point `TEST_DATABASE_URL` at a disposable PostgreSQL database, then run
`python -m pytest -q`. Integration tests use isolated schemas and mock external
providers. After deployment, check the private link and Stripe report on the
production HTTPS origin using the existing service settings.
