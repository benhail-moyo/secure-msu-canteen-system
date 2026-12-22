# MSU Canteen System

The MSU Canteen System is a Flask web application for browsing meals, placing orders, and collecting meals using signed tickets. Managers maintain the menu and collection timetable, and cashiers verify and redeem tickets. Checkout supports Paynow hosted payments using a merchant integration in test mode.

## Run locally on Windows

From PowerShell in the project folder, install the Python dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

For a new PostgreSQL setup, create an empty database named `canteen` with a dedicated login role named `canteen_app` as its owner. Configure the connection before starting the app:

```powershell
$env:DATABASE_URL = 'postgresql+psycopg://canteen_app@127.0.0.1:5433/canteen'
$env:PGPASSFILE = (Resolve-Path 'instance/postgres/canteen.pgpass').Path
```

Use the port of your PostgreSQL server. The existing local canteen setup uses **5433**. Create the password file locally using the [PostgreSQL password file format](https://www.postgresql.org/docs/current/libpq-pgpass.html), or use credentials supplied by your deployment environment. Keep credentials out of Git.

Start the app with `python app.py` in Git Bash or `.\run-app.bat` in PowerShell, then open [the local canteen menu](http://127.0.0.1:5000/menu). For the existing Windows setup, `app.py` starts local PostgreSQL through `instance/start-postgres.bat` and reads `instance/postgres.url` when `DATABASE_URL` is unset. Those ignored local files are created during setup and are absent from fresh clones. If neither connection setting is supplied, the app uses SQLite.

## Move an existing SQLite database to PostgreSQL

Stop the canteen app so SQLite receives no new writes, then retain a backup of `instance/canteen.db`. Set `DATABASE_URL` to the empty PostgreSQL destination and configure its credentials as above. Run the migration before starting the app against the destination, since app startup seeds data.

```powershell
.\.venv\Scripts\python.exe migrate_sqlite_to_postgres.py --source instance/canteen.db
```

The script copies and verifies records, preserves existing IDs, and rejects destinations that already contain app data. Once it reports success, start the app with the PostgreSQL connection configured and confirm that the menu and existing orders load.

## Open the local database in pgAdmin 4

In [pgAdmin 4](https://www.pgadmin.org/docs/pgadmin4/latest/), right-click **Servers → Register → Server**. Use the following settings for the local canteen instance.

| Field | Value |
| --- | --- |
| General → Name | MSU Canteen |
| Connection → Host name/address | `127.0.0.1` |
| Connection → Port | `5433` |
| Connection → Maintenance database | `canteen` |
| Connection → Username | `canteen_app` |
| Parameters → Password File | Full path to `instance/postgres/canteen.pgpass` |

Click **Save**, then expand **Databases → canteen → Schemas → public → Tables**. Right-click a table such as **orders** and choose **View/Edit Data → First 100 Rows** to browse its records. [pgAdmin connection settings](https://www.pgadmin.org/docs/pgadmin4/latest/server_dialog.html)

## Local payment simulator

For a development demonstration without merchant credentials, add `"PAYMENT_MODE": "simulation"` to the JSON object in `instance/paynow.json` or set the environment variable `PAYMENT_MODE=simulation`. Restart the app. Environment variables take precedence. Production rejects simulation mode.

Sign in as a student or visitor, add a meal and open checkout. Choose EcoCash, InnBucks or bank card. The next screen simulates a wallet prompt, a payment code or bank approval. Confirm or cancel the payment. To exercise declines, restart with `TEST_PAYMENT_DECLINE=1`. Each attempt expires after five minutes. Existing high-value order email verification still applies.

Approval clears the cart and shows a session-only, non-redeemable demo ticket. Declines and cancellations keep the cart for retry. The simulator never contacts a payment provider, collects payment credentials, records sales or sends orders to the kitchen. It does not reproduce the provider's exact screens or network timing.

Set `PAYMENT_MODE` to `paynow` (the default), configure the integration below and restart to use hosted checkout. The merchant portal controls which methods are offered there. Run `python -m unittest test_payment_demo` for isolated simulation checks.

## Paynow sandbox checkout

Development checkout defaults to Paynow EcoCash Express with official test numbers. Hosted checkout remains available and is the only option in production. Set `"PAYMENT_MODE": "paynow"` in `instance/paynow.json` if switching from the simulator. With a public Paynow URL configured, `python app.py` in development listens on `127.0.0.1:5000` with debugging and automatic reload disabled. Forward the HTTPS tunnel to this address and open the canteen through the same public URL before signing in. Restart after configuration changes. Keep the JSON file private.

Create a **USD Paynow merchant integration in test mode**. Paynow controls test mode in the merchant portal. Use the test integration credentials and the email address of the merchant who created that integration. [Paynow test mode](https://developers.paynow.co.zw/docs/paynow/test_mode/)

Set these variables before starting the app. The public URL must be an HTTPS origin that reaches the canteen app. Paynow posts updates to `/payments/paynow/result` on that origin.

For local development, you can also store the four settings below as JSON string values in the Git-ignored `instance/paynow.json`. Restart the app after saving the file. Environment variables take precedence.

| Variable | Purpose |
| --- | --- |
| `PAYNOW_INTEGRATION_ID` | Test integration ID |
| `PAYNOW_INTEGRATION_KEY` | Test integration key, supplied privately |
| `PAYNOW_MERCHANT_EMAIL` | Email for the test integration's merchant |
| `PAYNOW_PUBLIC_URL` | Public HTTPS origin of the canteen app |

For EcoCash in development, confirm the integration is in test mode, select the desired [Paynow test number](https://developers.paynow.co.zw/docs/paynow/test_mode/) and press **Pay with Paynow**. The server submits a signed Express request and verifies status before issuing a ticket. Automatic checks stop after 12 attempts. Use **Check payment status** to continue. Test orders in the normal database count toward sales and meal limits. Use an isolated database for demonstrations. InnBucks Express is unavailable in test mode.

If an unpaid hosted checkout blocks testing, close its Paynow tab and choose **Switch to EcoCash checkout** on the payment status page. This only releases a hosted attempt that Paynow confirms is still Created. It does not cancel the earlier transaction with Paynow. Do not complete both attempts.

For hosted checkout:

1. Sign in as a student or visitor, add a meal, select hosted checkout and choose **Pay with Paynow**.
2. On the hosted page, sign in as the sandbox merchant and choose **TESTING: Faked Success**. Use a separate checkout to try cancellation.
3. Return to the canteen or use **Check payment status** from **My Orders**. The app issues one ticket after a verified Paynow response confirms the payment, order reference, and amount.

If initiation times out, use **Check payment status** before attempting another charge. Check the Paynow merchant portal if the order remains unresolved. [Paynow status polling](https://developers.paynow.co.zw/docs/paynow/polling_status/)

## Paynow email confirmations

The ordering account receives an email with the order number, amount and reference when Paynow confirms success, failure or cancellation. Pending or uncertain payments wait for confirmation. Collection reminders are separate.

The local app starts the notification worker automatically. For a deployed server, run `python -m flask --app app collection-notifications` as a persistent worker with the same database and mail configuration. It checks every 30 seconds and retries mail failures after five minutes. Delivery status is stored in `payment_notices`.

## Admin and staff access

Configure `MAIL_USERNAME`, `MAIL_PASSWORD`, and the SMTP settings for email verification. Set `ACCOUNT_PUBLIC_URL` to the HTTPS canteen origin when sharing invitations from a deployed app. Configure a unique `SECRET_KEY` of at least 32 characters in production.

For local development, save your SMTP settings in `instance/mail.json` and restart the app. Git ignores this file. Environment variables take precedence, and deployed apps should supply credentials through their environment.

```json
{
  "MAIL_USERNAME": "your-sender@gmail.com",
  "MAIL_PASSWORD": "your-google-app-password"
}
```

The defaults use Gmail SMTP on port 587 with STARTTLS. For Gmail, create an App Password for the sender account after enabling 2-Step Verification. [Google App Password instructions](https://support.google.com/mail/answer/185833?hl=en)

MSU IT provisions an individual Admin or replaces their key with the command below. Existing accounts created with shared keys require provisioning again. The command prompts for the key without displaying it.

```powershell
.\.venv\Scripts\python.exe -m flask --app app provision-admin admin@example.org
```

The Admin Dashboard lists all admins and provides **Change Admin Key**, which invalidates that admin's sessions. MSU IT can disable an admin with `flask --app app revoke-admin <email>`.

To grant staff access, open **Manage Manager and Cashier invitations**, enter the approved work email in the relevant role section, and share the generated link. The recipient verifies their email with an OTP, sets a password, and then uses **Staff Sign-in**. **Deactivate** blocks a pending invitation or disables an activated account and its sessions. **Replace Link** creates a fresh invitation for the same role and email.

Rotate any previously committed session, role, or mail credentials at their source as part of the cutover.
