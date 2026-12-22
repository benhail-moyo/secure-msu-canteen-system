"""Copy a current canteen SQLite database into an empty PostgreSQL database."""

import argparse
import os
import sqlite3
from itertools import zip_longest
from pathlib import Path

from sqlalchemy import Integer, String, create_engine, func, inspect, literal, select, text
from sqlalchemy.exc import SQLAlchemyError

from config import database_url
from models import db


def migrate(source_path, destination_url):
    if destination_url.get_backend_name() != "postgresql":
        raise ValueError("DATABASE_URL must point to PostgreSQL.")

    source_uri = source_path.resolve(strict=True).as_uri() + "?mode=ro"
    source = create_engine("sqlite://", creator=lambda: sqlite3.connect(source_uri, uri=True))
    destination = create_engine(destination_url, hide_parameters=True)
    tables = db.metadata.sorted_tables
    counts = {}
    maxima = {}
    source_queries = {}

    try:
        with source.connect() as read, destination.begin() as write:
            read.exec_driver_sql("BEGIN")
            if read.exec_driver_sql("PRAGMA quick_check").scalar() != "ok":
                raise ValueError("SQLite integrity check failed.")
            if read.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise ValueError("SQLite contains foreign-key violations.")

            source_schema = inspect(read)
            for table in tables:
                if not source_schema.has_table(table.name):
                    if table.name in {"payment_notices", "paynow_payments", "staff_invitations", "staff_audit_events"}:
                        continue
                    raise ValueError(f"SQLite table {table.name} is missing.")
                source_columns = {column["name"] for column in source_schema.get_columns(table.name)}
                missing = set(table.c.keys()) - source_columns
                if table.name == "students":
                    missing.discard("access_version")
                if missing:
                    raise ValueError(f"SQLite table {table.name} is missing columns: {', '.join(sorted(missing))}.")
                source_queries[table.name] = select(*[
                    column if column.name in source_columns else literal(0).label(column.name)
                    for column in table.columns
                ]).order_by(*table.primary_key.columns)
                for column in table.columns:
                    if isinstance(column.type, String) and column.type.length:
                        longest = read.execute(select(func.max(func.length(column)))).scalar()
                        if longest and longest > column.type.length:
                            raise ValueError(f"SQLite values exceed the PostgreSQL length for {table.name}.{column.name}.")

            db.metadata.create_all(write)
            names = ", ".join(write.dialect.identifier_preparer.format_table(table) for table in tables)
            write.exec_driver_sql(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE")
            for table in tables:
                if write.execute(select(1).select_from(table).limit(1)).first():
                    raise ValueError(f"PostgreSQL table {table.name} already contains data. Use an empty destination.")

            for table in tables:
                source_query = source_queries.get(table.name)
                if source_query is None:
                    counts[table.name] = 0
                    continue
                primary_key = list(table.primary_key.columns)
                ordered = select(table).order_by(*primary_key)
                count = 0
                for batch in read.execute(source_query).mappings().partitions(500):
                    write.execute(table.insert(), [dict(row) for row in batch])
                    count += len(batch)
                    if len(primary_key) == 1 and isinstance(primary_key[0].type, Integer):
                        maxima[table.name] = (primary_key[0].name, batch[-1][primary_key[0].name])

                written = write.execution_options(stream_results=True)
                with written.execute(ordered) as results:
                    for original, copied in zip_longest(read.execute(source_query), results):
                        if original != copied:
                            raise ValueError(f"PostgreSQL verification failed for table {table.name}.")
                write.execution_options(stream_results=False)
                counts[table.name] = count

            for table, (column, maximum) in maxima.items():
                sequence = write.execute(
                    text("SELECT pg_get_serial_sequence(:table, :column)"),
                    {"table": table, "column": column},
                ).scalar_one()
                if sequence and maximum > 0:
                    write.execute(
                        text("SELECT setval(CAST(:sequence AS regclass), :maximum, true)"),
                        {"sequence": sequence, "maximum": maximum},
                    )
    finally:
        source.dispose()
        destination.dispose()

    return counts


def main():
    parser = argparse.ArgumentParser(
        description="Copy and verify SQLite canteen data in an empty PostgreSQL database. "
                    "Set DATABASE_URL to the destination and pause writes to SQLite before cutover."
    )
    parser.add_argument("--source", type=Path, default=Path("instance/canteen.db"),
                        help="SQLite path (default: instance/canteen.db)")
    args = parser.parse_args()
    value = os.environ.get("DATABASE_URL")
    if not value:
        parser.error("Set DATABASE_URL to an empty PostgreSQL database first.")
    try:
        counts = migrate(args.source, database_url(value))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Migration stopped: {error}\n")
    except SQLAlchemyError as error:
        parser.exit(1, f"Migration stopped: {type(error).__name__}. Check database access and schema.\n")
    for table, count in counts.items():
        print(f"{table}: {count} rows copied and verified")


if __name__ == "__main__":
    main()
