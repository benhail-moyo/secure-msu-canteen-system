# Student account API sandbox walkthrough

This walkthrough shows how to demonstrate university-backed student signup before the university endpoint is available. The app runs a local identity provider in `sandbox` mode. It validates demo credentials, issues a short-lived signed identity assertion, validates that assertion, and uses its student claims to create the canteen account. The signup route and assertion validation are the same parts used by the eventual university integration.

The sandbox is local demonstration infrastructure. It does not connect to the university and its fixture credentials do not represent real students. Never use it in production or put real university credentials in the fixture.

## What happens in the demonstration

```text
Demo student enters university email + sandbox password
        ↓
Canteen backend checks the local sandbox provider
        ↓
Provider issues a signed assertion (student ID, name, email, department, status)
        ↓
Canteen validates signature, issuer, audience, expiry, and active status
        ↓
Student confirms a separate canteen password; local account is created
        ↓
Existing canteen email verification completes registration
```

The university password field is used only for the sandbox identity check and is not saved. The canteen password is a separate credential used for future canteen logins. Phone is optional and supplied by the student. The canteen also has an existing email verification step; configure email delivery if you want to demonstrate that final step fully.

## 1. Prepare the application

From the repository root, use the project's normal Python environment and install the packages listed in `requirements.txt` if this is a fresh checkout. The application also needs its normal database configuration. It can use SQLite if `DATABASE_URL` and `instance/postgres.url` are both absent; an existing local setup may use PostgreSQL as described in `README.md`.

Create a private fixture by copying the example file:

```powershell
Copy-Item .\instance\university-sandbox.example.json .\instance\university-sandbox.json
```

Edit `instance/university-sandbox.json` and set a demo-only email/password. The supplied example is:

| Field | Example | Purpose |
|---|---|---|
| `email` | `student@example.msu.ac.zw` | University identity used at signup |
| `password` | `Sandbox-Student-2026!` | Sandbox-only university password |
| `student_id` | `R210001X` | Stable identity key returned in the assertion |
| `given_name` | `Tariro` | Authoritative profile claim |
| `family_name` | `Moyo` | Authoritative profile claim |
| `department` | `Information Systems` | Authoritative profile claim |
| `student_status` | `active` | Must be `active` to allow signup |

The JSON file is local and must remain out of version control. Add more objects to the array if you need multiple demo students. Give each record a unique email and student ID. A wrong password, unknown email, or non-active student status is rejected.

## 2. Set sandbox settings

In the same PowerShell window you will use to start the app, configure:

```powershell
$env:UNIVERSITY_IDENTITY_MODE = "sandbox"
$env:UNIVERSITY_ASSERTION_KEY = "replace-with-a-private-random-value-of-at-least-32-characters"
$env:UNIVERSITY_ISSUER = "msu-university-identity"
$env:UNIVERSITY_AUDIENCE = "msu-canteen"
```

Use a different random assertion key for each demonstration environment. Keep it private. The defaults for issuer and audience above match the application defaults; setting them explicitly makes the walkthrough repeatable. The default fixture location is `instance/university-sandbox.json`. To use another location, set `$env:UNIVERSITY_SANDBOX_FILE` to its full path.

The app's Flask `SECRET_KEY` must also be set for the existing session and CSRF features. If your local setup already has it configured, keep using that value. Otherwise, set a local development value in the PowerShell session:

```powershell
$env:SECRET_KEY = "use-a-private-local-development-key-of-at-least-32-characters"
```

These are development instructions, not production secret management. Do not commit secrets or fixture files.

## 3. Start the app

Start it from the repository root:

```powershell
python app.py
```

Or use `.un-app.bat` in a second PowerShell window, after setting the environment variables in that window. Open `http://127.0.0.1:5000/register`.

## 4. Demonstrate successful signup

1. Select **Student Account**.
2. Enter the fixture email and sandbox password as the university credentials.
3. Enter and confirm a strong, separate canteen password.
4. Submit the form.
5. Confirm that student ID, full name, email, and department are populated from the sandbox identity response. The student ID, name, and department fields are read-only; changing submitted form values does not override the verified assertion claims.
6. Complete the canteen email verification step if SMTP is configured. If email is not configured, the app will not be able to send the code and registration will remain pending; configure the existing mail settings in `instance/mail.json` or environment variables to demonstrate completion.
7. Log in with the student email and the canteen password, not the sandbox password.

The account is created with the returned university student ID, name, email, and department. Registration is rejected if that university email or student ID is already registered locally. For a repeated demonstration, use a new fixture identity or remove the previously created demo account through the normal database administration process.

## 5. Demonstrate rejection cases

Try each case with an email/student ID that has not already been registered locally:

- Incorrect sandbox password: identity verification is rejected.
- Email absent from the fixture: identity verification is rejected.
- `student_status` changed to `inactive`: the assertion is rejected.
- Stop the app, change `UNIVERSITY_IDENTITY_MODE` to `disabled`, and restart: student signup fails closed because no university identity provider is configured.

The app intentionally returns a generic identity failure rather than revealing whether an email exists in the university directory.

## 6. Reset the demo environment

Stop the app with `Ctrl+C`. Remove the private fixture when no longer needed:

```powershell
Remove-Item .\instance\university-sandbox.json
```

Unset the sandbox variables before using the app for any other purpose:

```powershell
Remove-Item Env:UNIVERSITY_IDENTITY_MODE -ErrorAction SilentlyContinue
Remove-Item Env:UNIVERSITY_ASSERTION_KEY -ErrorAction SilentlyContinue
Remove-Item Env:UNIVERSITY_ISSUER -ErrorAction SilentlyContinue
Remove-Item Env:UNIVERSITY_AUDIENCE -ErrorAction SilentlyContinue
Remove-Item Env:UNIVERSITY_SANDBOX_FILE -ErrorAction SilentlyContinue
```

This returns the integration to its default `disabled` mode. Deleting the fixture does not delete canteen accounts already created during the demo.

## University endpoint handoff

The sandbox is intentionally replaceable. Before enabling a real provider, University IT and the canteen team must agree on the protocol and endpoint, TLS and authentication, issuer, audience, claim names, signing-key discovery/rotation, expiry and nonce rules, enrollment status meaning, rate limits, and error behavior. OIDC Authorization Code with PKCE or a single-use portal enrollment code is preferred so the canteen does not receive a university password. A remote provider must return the same required claims (`sub`, `email`, `given_name`, `family_name`, `department`, and `student_status`) or map its claim names at the adapter boundary. The current remote HTTP transport is not enabled until that contract exists.

## Troubleshooting

| Symptom | Check |
|---|---|
| “University identity is not configured” | Confirm `UNIVERSITY_IDENTITY_MODE=sandbox` is set in the same process environment used to start the app. |
| “University identity service is unavailable” | Confirm the fixture path exists and contains valid JSON: an array of records with all listed fields. |
| Identity rejected | Check exact fixture email/password and that student status is `active`. |
| Assertion signing/configuration error | Confirm `UNIVERSITY_ASSERTION_KEY` is present and unchanged while the app runs. |
| Profile data not as expected | Edit the fixture, restart the app, and submit again; browser-supplied profile fields are not authoritative. |
| Verification email not received | Configure the app's existing SMTP settings and check spam/logs. This is canteen email verification, separate from university identity verification. |
| Duplicate student/email | Use a new fixture student identity or remove the previous demo account through approved database administration. |
