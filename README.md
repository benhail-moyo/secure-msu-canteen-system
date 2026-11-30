# MSU Canteen System

The MSU Canteen System is a Flask web application for browsing meals, placing orders, and collecting meals using signed tickets. Managers maintain the menu and collection timetable, and cashiers verify and redeem tickets. Checkout currently uses a demonstration payment flow.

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

Start the app with `.\run-app.bat` and open [the local canteen menu](http://127.0.0.1:5000/menu). On the existing local setup, the launcher uses the ignored `instance/start-postgres.bat` to start PostgreSQL if needed and the app reads `instance/postgres.url` when `DATABASE_URL` is unset. Those local files are created during setup and are absent from fresh clones. If neither connection setting is supplied, the app uses SQLite.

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
