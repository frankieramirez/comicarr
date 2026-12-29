#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
SQLite-to-target database migration tool.

Migrates data from an existing SQLite database to PostgreSQL or MySQL/MariaDB.

Usage:
    python3 Comicarr.py migrate --from sqlite:///old.db --to postgresql://user:pass@host/db
    python3 Comicarr.py migrate --from sqlite:///old.db --to postgresql://... --validate-only
    python3 Comicarr.py migrate --from sqlite:///old.db --to postgresql://... --yes

Data cleaning during migration:
    - String "None" in TEXT columns -> NULL, unless the column must have a value
    - Empty string "" in INTEGER columns -> NULL
    - Non-numeric strings in INTEGER columns -> NULL (logged)
    - Preserves NULL vs empty string distinction for TEXT columns
"""

import logging
import os
import re

from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from comicarr.app.core.schema import current_revision, upgrade_database
from comicarr.app.core.tables import UPSERT_KEYS, metadata


def _mask_password(url):
    """Mask password in database URL for logging."""
    try:
        u = make_url(url)
        return u.render_as_string(hide_password=True)
    except Exception:
        return re.sub(r"(://[^:]+:)(.+)@", r"\1***@", url)


logger = logging.getLogger("comicarr.app.system.db_migrate")

# Left behind on purpose. Every other table is copied, so a new one cannot be forgotten here.
NOT_COPIED = {
    "acquisition_schema_versions": "written by the upgrade of the target",
    "acquisition_maintenance_leases": "belongs to the process that ran on the old database",
    "acquisition_search_previews": "expires within minutes",
    "interactive_search_sessions": "expires within minutes",
    "interactive_search_candidates": "expires within minutes",
}

ALL_TABLES = [name for name in metadata.tables if name not in NOT_COPIED]

# The upgrade of the target already writes a row here, which the source's row replaces.
_CONTROL_TABLES = {"acquisition_maintenance", "acquisition_reconciliation"}

# In a source database, but not tables of Comicarr.
_BOOKKEEPING_TABLES = {"alembic_version", "sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}


def _validate_sqlite_file(path):
    """Check that the file is a real SQLite database."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"SQLite file not found: {path}")

    with open(path, "rb") as f:
        header = f.read(16)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ValueError(f"File is not a valid SQLite database: {path}")


def _get_integer_columns(table_name):
    """Return set of column names that are INTEGER type for a table."""
    table = metadata.tables.get(table_name)
    if table is None:
        return set()
    int_cols = set()
    for col in table.columns:
        type_name = str(col.type).upper()
        if "INT" in type_name or "FLOAT" in type_name or "NUMERIC" in type_name or "REAL" in type_name:
            int_cols.add(col.name)
    return int_cols


def _get_text_columns(table_name):
    """Return set of column names that are TEXT/String type and may be NULL for a table."""
    table = metadata.tables.get(table_name)
    if table is None:
        return set()
    text_cols = set()
    for col in table.columns:
        type_name = str(col.type).upper()
        if not col.nullable:
            continue
        if "TEXT" in type_name or "VARCHAR" in type_name or "STRING" in type_name or "CLOB" in type_name:
            text_cols.add(col.name)
    return text_cols


def _clean_row(row_dict, table_name, int_columns, text_columns):
    """Clean a single row during migration.

    - String "None" in TEXT columns -> None (NULL)
    - Empty string in INTEGER columns -> None (NULL)
    - Non-numeric strings in INTEGER columns -> None (NULL, logged)
    """
    cleaned = {}
    conversions = []

    for key, value in row_dict.items():
        if value is None:
            cleaned[key] = None
            continue

        if key in text_columns:
            if value == "None":
                cleaned[key] = None
                conversions.append(f"  {key}: 'None' -> NULL")
            else:
                cleaned[key] = value

        elif key in int_columns:
            if value == "" or value == "None":
                cleaned[key] = None
                conversions.append(f"  {key}: '{value}' -> NULL")
            elif isinstance(value, str):
                try:
                    cleaned[key] = int(value) if "." not in value else float(value)
                except (ValueError, TypeError):
                    cleaned[key] = None
                    conversions.append(f"  {key}: '{value}' (non-numeric) -> NULL")
            else:
                cleaned[key] = value
        else:
            cleaned[key] = value

    return cleaned, conversions


def _quote_identifier(identifier):
    """Quote a SQLite identifier used in migration-only source queries."""
    return '"' + identifier.replace('"', '""') + '"'


def _stable_source_order(source_inspector, table_name):
    """Return a deterministic order for paginating a legacy SQLite table."""
    primary_key = source_inspector.get_pk_constraint(table_name) or {}
    primary_key_columns = primary_key.get("constrained_columns") or []
    if primary_key_columns:
        return ", ".join(_quote_identifier(column) for column in primary_key_columns)

    return "rowid"


def _continue_numbering(target_engine, table):
    """Let PostgreSQL number new rows after the copied ones.

    Its sequence does not move when rows are inserted with their number, so
    the next row that Comicarr adds would get a number that is taken.
    """
    column = table.autoincrement_column
    if column is None or target_engine.dialect.name != "postgresql":
        return
    sequence = func.pg_get_serial_sequence(_quote_identifier(table.name), column.name)
    with target_engine.begin() as conn:
        conn.execute(select(func.setval(sequence, func.max(column))).select_from(table))


def _print_left_behind(source_engine, source_tables):
    """Name the source tables with rows that the migration does not copy."""
    for table_name in sorted(source_tables - set(ALL_TABLES) - _BOOKKEEPING_TABLES):
        with source_engine.connect() as conn:
            row_count = conn.execute(text(f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}")).scalar()
        if row_count:
            reason = NOT_COPIED.get(table_name, "not a table of this Comicarr version")
            print(f"  {row_count:>8,d} rows  {table_name:25s}  NOT COPIED ({reason})")


def validate(source_url, target_url):
    """Dry-run validation: report type mismatches, duplicates, and row counts."""
    print("\n=== Validation Mode ===")
    print(f"Source: {_mask_password(source_url)}")
    print(f"Target: {_mask_password(target_url)}")
    print()

    source_engine = create_engine(source_url)
    target_engine = create_engine(target_url)

    source_inspector = inspect(source_engine)
    source_tables = set(source_inspector.get_table_names())

    total_rows = 0
    total_cleaning = 0
    issues_found = []

    for table_name in ALL_TABLES:
        if table_name not in source_tables:
            print(f"  SKIP  {table_name:25s} (not in source)")
            continue

        with source_engine.connect() as conn:
            count_result = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}"))
            row_count = count_result.scalar()
            total_rows += row_count

        int_cols = _get_integer_columns(table_name)
        text_cols = _get_text_columns(table_name)

        cleaning_count = 0
        with source_engine.connect() as conn:
            sample = conn.execute(text(f"SELECT * FROM {table_name} LIMIT 100"))
            for row in sample:
                _, conversions = _clean_row(dict(row._mapping), table_name, int_cols, text_cols)
                cleaning_count += len(conversions)

        total_cleaning += cleaning_count
        status = "OK" if cleaning_count == 0 else f"{cleaning_count} cleanings (sampled)"
        print(f"  {row_count:>8,d} rows  {table_name:25s}  {status}")

    _print_left_behind(source_engine, source_tables)

    target_inspector = inspect(target_engine)
    target_tables = set(target_inspector.get_table_names())
    if target_tables:
        existing = target_tables & set(ALL_TABLES)
        if existing:
            issues_found.append(
                f"Target database already has tables: {', '.join(sorted(existing))}. "
                "Migration will FAIL on duplicate data. Drop tables first or use an empty database."
            )

    print(f"\n  Total: {total_rows:,d} rows across {len(ALL_TABLES)} tables")
    if total_cleaning > 0:
        print(f"  Data cleaning: ~{total_cleaning} conversions needed (based on 100-row sample)")

    if issues_found:
        print("\n  ISSUES:")
        for issue in issues_found:
            print(f"    ! {issue}")

    source_engine.dispose()
    target_engine.dispose()
    return len(issues_found) == 0


def migrate(source_url, target_url, batch_size=5000):
    """Migrate all data from source SQLite to target database.

    Args:
        source_url: SQLAlchemy URL for source SQLite database
        target_url: SQLAlchemy URL for target database
        batch_size: Number of rows per batch insert (default 5000)
    """
    print("\n=== Migration Starting ===")
    print(f"Source: {_mask_password(source_url)}")
    print(f"Target: {_mask_password(target_url)}")
    print(f"Batch size: {batch_size}")
    print()

    if source_url.startswith("sqlite:///"):
        db_path = source_url.replace("sqlite:///", "")
        _validate_sqlite_file(db_path)

    source_engine = create_engine(source_url)
    target_engine = create_engine(target_url)

    if "@" in target_url:
        host_part = target_url.split("@")[1].split("/")[0].split(":")[0]
        if host_part not in ("localhost", "127.0.0.1", "::1"):
            print(f"  WARNING: Target host is '{host_part}' (non-localhost)")

    print("Upgrading target to Alembic head...")
    target_head = upgrade_database(target_engine)
    print(f"  Target is at revision {target_head}.")

    source_inspector = inspect(source_engine)
    source_tables = set(source_inspector.get_table_names())

    total_migrated = 0
    total_cleaned = 0
    total_deduped = {}
    failed_tables = []

    for table_name in ALL_TABLES:
        if table_name not in source_tables:
            print(f"  SKIP  {table_name} (not in source)")
            continue

        int_cols = _get_integer_columns(table_name)
        text_cols = _get_text_columns(table_name)
        table_obj = metadata.tables.get(table_name)

        if table_obj is None:
            print(f"  SKIP  {table_name} (not in metadata)")
            continue

        target_cols = {c.name for c in table_obj.columns}
        table_identifier = _quote_identifier(table_name)
        table_migrated = 0
        table_cleaned = 0
        table_deduped = 0

        try:
            with source_engine.connect() as source_conn:
                count_result = source_conn.execute(text(f"SELECT COUNT(*) FROM {table_identifier}"))
                row_count = count_result.scalar()

                if row_count == 0:
                    print(f"  {table_name:25s}  0 rows (empty)")
                    continue

                offset = 0
                seen_keys = set()
                upsert_keys = UPSERT_KEYS.get(table_name)
                source_order = _stable_source_order(source_inspector, table_name)

                while offset < row_count:
                    rows = source_conn.execute(
                        text(f"SELECT * FROM {table_identifier} ORDER BY {source_order} LIMIT :limit OFFSET :offset"),
                        {"limit": batch_size, "offset": offset},
                    )

                    batch = []
                    batch_cleaned = 0
                    for row in rows:
                        row_dict = dict(row._mapping)
                        row_dict = {k: v for k, v in row_dict.items() if k in target_cols}
                        cleaned, conversions = _clean_row(row_dict, table_name, int_cols, text_cols)
                        table_cleaned += len(conversions)
                        batch_cleaned += len(conversions)

                        if upsert_keys:
                            key_vals = tuple(cleaned.get(k) for k in upsert_keys)
                            if any(v is None for v in key_vals):
                                batch.append(cleaned)
                            elif key_vals in seen_keys:
                                table_deduped += 1
                                continue
                            else:
                                seen_keys.add(key_vals)
                                batch.append(cleaned)
                        else:
                            batch.append(cleaned)

                    if batch:
                        with target_engine.begin() as target_conn:
                            if table_name in _CONTROL_TABLES:
                                control_ids = [row["control_id"] for row in batch]
                                target_conn.execute(table_obj.delete().where(table_obj.c.control_id.in_(control_ids)))
                            target_conn.execute(table_obj.insert(), batch)
                        table_migrated += len(batch)
                        total_migrated += len(batch)

                    total_cleaned += batch_cleaned

                    offset += batch_size

                _continue_numbering(target_engine, table_obj)
                total_deduped[table_name] = table_deduped
                parts = []
                if table_cleaned:
                    parts.append(f"{table_cleaned} cleaned")
                if table_deduped:
                    parts.append(f"{table_deduped} deduped")
                status = f"({', '.join(parts)})" if parts else ""
                print(f"  {table_name:25s}  {table_migrated:>8,d} rows migrated  {status}")

        except DBAPIError as e:
            failed_tables.append((table_name, str(e)))
            print(f"  FAIL  {table_name}: {e}")

    print("\n=== Verification ===")
    verify_ok = True
    failed_table_names = {name for name, _ in failed_tables}
    for table_name in ALL_TABLES:
        if table_name not in source_tables:
            continue
        table_obj = metadata.tables.get(table_name)
        if table_obj is None:
            continue

        table_identifier = _quote_identifier(table_name)
        with source_engine.connect() as conn:
            src_count = conn.execute(text(f"SELECT COUNT(*) FROM {table_identifier}")).scalar()
        with target_engine.connect() as conn:
            tgt_count = conn.execute(select(func.count()).select_from(table_obj)).scalar()

        deduped = total_deduped.get(table_name, 0)
        if table_name in failed_table_names:
            match = "FAILED"
            verify_ok = False
        elif src_count == tgt_count:
            match = "OK"
        elif table_name in _CONTROL_TABLES and tgt_count > src_count:
            match = "OK (written by the upgrade)"
        elif deduped and src_count == tgt_count + deduped:
            match = f"OK ({deduped} deduped)"
        else:
            match = "MISMATCH"
            verify_ok = False
        print(f"  {table_name:25s}  source={src_count:>8,d}  target={tgt_count:>8,d}  {match}")

    _print_left_behind(source_engine, source_tables)

    actual_revision = current_revision(target_engine)
    if actual_revision != target_head:
        verify_ok = False
        print("  schema revision  expected=%s actual=%s  FAILED" % (target_head, actual_revision))

    print("\n=== Migration Summary ===")
    print(f"  Total rows migrated: {total_migrated:,d}")
    print(f"  Data cleaning conversions: {total_cleaned:,d}")
    print(f"  Failed tables: {len(failed_tables)}")
    if failed_tables:
        for name, err in failed_tables:
            print(f"    FAILED: {name} — {err}")
    print(f"  Verification: {'PASSED' if verify_ok else 'FAILED'}")

    if verify_ok and not failed_tables:
        print("\n  Migration completed successfully.")
        print("  WARNING: Securely delete or encrypt the old SQLite file.")
    else:
        print("\n  Migration completed with issues. Review output above.")

    source_engine.dispose()
    target_engine.dispose()
    return verify_ok and not failed_tables
