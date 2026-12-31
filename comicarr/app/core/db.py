#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Database connection handler using SQLAlchemy Core.

Provides:
  - get_engine()      — lazily creates the SQLAlchemy Engine
  - get_connection()  — context manager yielding a Connection
  - get_dialect()     — returns "sqlite" | "postgresql" | "mysql"
  - upsert()          — dialect-aware atomic upsert
  - ci_compare()      — dialect-aware case-insensitive comparison

The raw_* helpers translate raw SQL with ? placeholders to SQLAlchemy text()
queries with :param_N named parameters.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Integer,
    String,
    Text,
    and_,
    create_engine,
    event,
    func,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import Column, Table
    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.sql.expression import BinaryExpression

from comicarr.app.core import logger, pacing, runtime
from comicarr.app.core.tables import TABLE_MAP, UPSERT_KEYS, WANTED_ISSUES, issues

_engine = None
_engine_lock = threading.Lock()

_db_lock = threading.Lock()


def _get_database_url() -> str:
    """Build database URL from config or environment."""
    url = os.environ.get("DATABASE_URL")
    if url:
        return url

    if hasattr(runtime.current(), "config") and runtime.current().config is not None:
        config_url = getattr(runtime.current().config, "DATABASE_URL", None)
        if config_url:
            return config_url

    db_path = os.path.join(runtime.current().data_dir, "comicarr.db")
    return f"sqlite:///{db_path}"


def _mask_password(url: str) -> str:
    """Mask password in database URL for logging."""
    try:
        u = make_url(url)
        return u.render_as_string(hide_password=True)
    except Exception:
        return re.sub(r"(://[^:]+:)(.+)@", r"\1***@", url)


def _apply_sqlite_pragmas(dbapi_conn, _connection_record):
    """Set SQLite PRAGMAs on every new connection."""
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA busy_timeout = 15000")
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute("PRAGMA synchronous = NORMAL")
    cursor.execute("PRAGMA mmap_size = 67108864")
    cursor.execute("PRAGMA journal_size_limit = 67108864")
    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA cache_size = -64000")
    cursor.close()


# A full disk is an I/O error when SQLite cannot grow its shared-memory file.
_SQLITE_OUTAGES = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN)
# Connection lost, out of disk or connections, shutting down or starting.
_POSTGRESQL_OUTAGES = ("08", "53", "57P")
# Too many connections, shutting down, no server, connection lost.
_MYSQL_OUTAGES = (1040, 1053, 2002, 2003, 2006, 2013)


def is_unavailable(error):
    """True when ``error`` says that the database cannot be used now and may be again without a restart.

    A damaged database, a read-only file, a deadlock and a wrong statement are not outages.
    """
    if not isinstance(error, (OperationalError, InterfaceError)):
        return False
    cause = error.orig
    if error.connection_invalidated:
        return True
    if isinstance(cause, sqlite3.Error):
        return getattr(cause, "sqlite_errorcode", 0) & 0xFF in _SQLITE_OUTAGES
    if hasattr(cause, "pgcode"):
        # Without a code the server did not answer.
        return cause.pgcode is None or cause.pgcode.startswith(_POSTGRESQL_OUTAGES)
    return bool(getattr(cause, "args", None)) and cause.args[0] in _MYSQL_OUTAGES


_OUTAGE_REMINDER_SECONDS = 600


def keep_trying(write, waiting):
    """Call ``write`` until the database takes it. False when the app stops first.

    Only for a worker that holds no lock and no transaction. ``waiting`` names in the log what waits.
    """
    delay = 1
    began = time.monotonic()
    told = None
    while True:
        try:
            write()
        except Exception as e:
            if not is_unavailable(e):
                raise
            now = time.monotonic()
            if told is None or now - told >= _OUTAGE_REMINDER_SECONDS:
                told = now
                logger.error(
                    "[DATABASE] The database cannot be used (%d minutes so far). %s waits until it answers: %s"
                    % ((now - began) // 60, waiting, e.orig)
                )
        else:
            if told is not None:
                logger.info("[DATABASE] The database answers again. %s goes on." % waiting)
            return True
        if pacing.stopped_within(delay):
            return False
        delay = min(delay * 2, 30)


def get_engine() -> Engine:
    """Get or create the global SQLAlchemy Engine."""
    global _engine
    if _engine is not None:
        return _engine

    with _engine_lock:
        if _engine is not None:
            return _engine

        url = _get_database_url()
        dialect = make_url(url).get_backend_name()

        kwargs = {
            "query_cache_size": 1500,
        }

        if dialect == "sqlite":
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 20}
        else:
            kwargs["pool_size"] = 5
            kwargs["max_overflow"] = 5
            kwargs["pool_pre_ping"] = True
            kwargs["pool_recycle"] = 1800

            if dialect in ("postgresql", "mysql") and "@" in url:
                host_part = url.split("@")[1].split("/")[0].split(":")[0]
                if host_part not in ("localhost", "127.0.0.1", "::1"):
                    ssl_indicators = ("sslmode=", "ssl=", "ssl_ca=", "ssl_cert=")
                    if not any(s in url for s in ssl_indicators):
                        logger.warn(
                            "Database URL connects to non-localhost host '%s' without SSL parameters. "
                            "Consider adding ?sslmode=require for PostgreSQL or ?ssl=true for MySQL.",
                            host_part,
                        )

        logger.fdebug("Initializing database engine: %s", _mask_password(url))
        _engine = create_engine(url, **kwargs)

        if dialect == "sqlite":
            event.listen(_engine, "connect", _apply_sqlite_pragmas)

        return _engine


def shutdown_engine() -> None:
    """Dispose of the engine and all pooled connections."""
    global _engine
    if _engine is not None:
        _engine.dispose()
        _engine = None
        logger.fdebug("Database engine shut down.")


def get_connection() -> Connection:
    """Context manager yielding a SQLAlchemy Connection."""
    return get_engine().connect()


def get_dialect() -> str:
    """Return the dialect name: 'sqlite', 'postgresql', or 'mysql'."""
    return get_engine().dialect.name


def select_all(stmt):
    """Execute a SELECT statement and return all rows as list of dicts."""
    with get_engine().connect() as conn:
        result = conn.execute(stmt)
        return [dict(row._mapping) for row in result]


def select_all_at_once(stmt):
    """``select_all`` for the lists a page shows. See :func:`fetch_at_once`."""
    with get_engine().connect() as conn:
        return fetch_at_once(conn, stmt)


def fetch_at_once(conn, stmt):
    """Return every row as a dict, like ``select_all``, with one wait for the interpreter lock.

    The SQLite driver gives the interpreter lock up for each row it steps to.
    While another thread computes, each step can then wait 5 ms to get it back,
    which is two seconds for a list of 400 rows. Here SQLite hands over the whole
    list as one JSON row. Building that query costs up to a millisecond, so a
    lookup of a few rows is better off with ``select_all``.
    """
    rows = _fetch_packed(conn, stmt) if conn.dialect.name == "sqlite" else None
    if rows is None:
        rows = [dict(row._mapping) for row in conn.execute(stmt)]
    return rows


def _fetch_packed(conn, stmt):
    """Read ``stmt`` as one JSON row, or return None when JSON cannot carry its values exactly."""
    if not stmt._order_by_clauses and stmt._limit_clause is None:
        # An ORDER BY or a LIMIT keeps SQLite from merging the statement into the
        # query around it, so the rows come in the order the statement gives alone.
        stmt = stmt.limit(literal_column("-1"))
    inner = stmt.subquery()
    columns = list(inner.c)
    if not all(type(column.type) in (String, Text, Integer, BigInteger) for column in columns):
        return None
    # Newer SQLite versions read some BLOBs as JSON instead of refusing them.
    has_blob = func.max(or_(*(func.typeof(column) == literal_column("'blob'") for column in columns)))
    packed = select(func.json_group_array(func.json_array(*columns)), has_blob).select_from(inner)
    try:
        text_rows, blob = conn.execute(packed).one()
        if blob:
            return None
        values = json.loads(text_rows, parse_float=_refuse_number)
    except (DBAPIError, ValueError):
        return None
    names = [column.name for column in columns]
    return [dict(zip(names, row, strict=True)) for row in values]


def _refuse_number(number):
    """A REAL loses digits in the JSON of some SQLite versions."""
    raise ValueError(number)


def select_one(stmt):
    """Execute a SELECT statement and return the first row as dict, or None."""
    with get_engine().connect() as conn:
        result = conn.execute(stmt)
        row = result.fetchone()
        return dict(row._mapping) if row is not None else None


# Column names that PostgreSQL would read in lower case without quotes.
_CASED_COLUMNS = frozenset(
    column.name for table in TABLE_MAP.values() for column in table.columns if column.name != column.name.lower()
)
# A string value or a quoted name is matched whole, so nothing inside it is quoted.
_SQL_WORD = re.compile(r"""'(?:[^']|'')*'|"[^"]*"|:?[A-Za-z_][A-Za-z0-9_]*""")


def _quote_cased_columns(sql):
    """Quote column names with capitals, as PostgreSQL lower-cases a name without quotes."""
    return _SQL_WORD.sub(lambda word: '"%s"' % word[0] if word[0] in _CASED_COLUMNS else word[0], sql)


def raw_text(sql, engine):
    """Raw SQL as a statement that finds the same columns on every database."""
    return text(_quote_cased_columns(sql) if engine.dialect.name == "postgresql" else sql)


def raw_select_all(sql, args=None):
    """Execute raw SQL with ? placeholders and return all rows as list of dicts."""
    converted, params = _convert_positional_to_named(sql, args)
    engine = get_engine()
    with engine.connect() as conn:
        result = conn.execute(raw_text(converted, engine), params)
        return [dict(row._mapping) for row in result]


def raw_select_one(sql, args=None):
    """Execute raw SQL with ? placeholders and return the first row as dict, or None."""
    converted, params = _convert_positional_to_named(sql, args)
    engine = get_engine()
    with engine.connect() as conn:
        result = conn.execute(raw_text(converted, engine), params)
        row = result.fetchone()
        return dict(row._mapping) if row is not None else None


def raw_execute(sql, args=None, executemany=False):
    """Execute a raw SQL write statement with ? placeholders inside a transaction."""
    converted, params = _convert_positional_to_named(sql, args)
    engine = get_engine()
    statement = raw_text(converted, engine)
    with engine.begin() as conn:
        if executemany and args is not None:
            if isinstance(args, list) and args and isinstance(args[0], (list, tuple)):
                params_list = [{f"param_{i}": v for i, v in enumerate(row)} for row in args]
            else:
                params_list = args
            return conn.execute(statement, params_list)
        return conn.execute(statement, params)


def ci_compare(column: Column, value: Any) -> BinaryExpression:
    """Build a dialect-aware case-insensitive comparison expression.

    - SQLite: plain == (relies on COLLATE NOCASE on column/index)
    - PostgreSQL: func.lower() on both sides
    - MySQL: plain == (utf8mb4_general_ci is case-insensitive by default)
    """
    dialect = get_dialect()
    if dialect == "postgresql":
        return func.lower(column) == func.lower(value)
    return column == value


def wanted_issues() -> Any:
    """``Status = 'Wanted'`` for a query that needs only what the ``issues_wanted`` index holds.

    Only for a count: rows come in the order of that index. PostgreSQL and MySQL
    do not have it and get the plain comparison.
    """
    is_wanted = issues.c.Status == "Wanted"
    return and_(is_wanted, WANTED_ISSUES) if get_dialect() == "sqlite" else is_wanted


def _conflict_target(table: Table, upsert_keys: list[str], dialect: str) -> dict[str, Any]:
    """Name the unique index an upsert conflicts on; SQLite's leaves out empty keys."""
    target: dict[str, Any] = {"index_elements": upsert_keys}
    if dialect == "sqlite":
        target["index_where"] = and_(
            *(and_(table.c[key].is_not(None), table.c[key] != literal_column("''")) for key in upsert_keys)
        )
    return target


def _build_upsert_stmt(table_name: str, value_dict: dict, key_dict: dict):
    """Build the dialect-aware ON CONFLICT / ON DUPLICATE KEY upsert statement.

    Shared by upsert() (own transaction) and upsert_conn() (caller-supplied
    connection, for co-committing with another write in one begin() block).
    Conflict target is UPSERT_KEYS[table_name] — callers pass key_dict using
    the real column name (e.g. {"ID": ...}), never an ad-hoc lowercase alias.
    """
    table = TABLE_MAP.get(table_name)
    if table is None:
        raise ValueError(f"Unknown table for upsert: {table_name}")

    upsert_keys = UPSERT_KEYS.get(table_name)
    if upsert_keys is None:
        raise ValueError(f"Unknown table for upsert: {table_name}")

    all_values = {**value_dict, **key_dict}
    dialect = get_dialect()

    if dialect in ("sqlite", "postgresql"):
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as dialect_insert
        else:
            from sqlalchemy.dialects.postgresql import insert as dialect_insert

        stmt = dialect_insert(table).values(**all_values)
        stmt = stmt.on_conflict_do_update(set_=value_dict, **_conflict_target(table, upsert_keys, dialect))
    elif dialect == "mysql":
        from sqlalchemy.dialects.mysql import insert as dialect_insert

        stmt = dialect_insert(table).values(**all_values)
        stmt = stmt.on_duplicate_key_update(**value_dict)
    else:
        raise ValueError(f"Unsupported dialect for upsert: {dialect}")

    return stmt


def upsert_conn(conn, table_name: str, value_dict: dict, key_dict: dict) -> None:
    """Dialect-aware upsert on a caller-supplied connection.

    Executes within the caller's transaction so it co-commits (and rolls back)
    atomically with other writes in the same db.get_engine().begin() block —
    e.g. a ddl_info status write + its pipeline_journal transition. No internal
    retry: retry/rollback is the owning transaction's responsibility.
    """
    conn.execute(_build_upsert_stmt(table_name, value_dict, key_dict))


def upsert(table_name: str, value_dict: dict, key_dict: dict) -> None:
    """Dialect-aware atomic upsert.

    Uses ON CONFLICT DO UPDATE (SQLite/PostgreSQL) or
    ON DUPLICATE KEY UPDATE (MySQL) for atomicity.
    """
    stmt = _build_upsert_stmt(table_name, value_dict, key_dict)

    attempt = 0
    while attempt < 5:
        try:
            with get_engine().begin() as conn:
                conn.execute(stmt)
            return
        except OperationalError as e:
            err_msg = str(e)
            if "locked" in err_msg or "unable to open" in err_msg or "deadlock" in str(e.orig).lower():
                logger.warn("Database locked during upsert, retry %d: %s", attempt + 1, e)
                attempt += 1
                time.sleep(1)
            else:
                logger.error("Database error during upsert on %s: %s", table_name, e)
                raise
    else:
        raise OperationalError(f"Upsert on {table_name} failed after 5 retries", None, None)


UPSERT_BATCH_ROWS = 100


def upsert_many_conn(conn, table_name: str, pairs: list[tuple[dict, dict]]) -> None:
    """Store what ``upsert_conn()`` for each ``(value_dict, key_dict)`` in order would, in fewer statements."""
    for start in range(0, len(pairs), UPSERT_BATCH_ROWS):
        for stmt, params in _build_grouped_upserts(table_name, pairs[start : start + UPSERT_BATCH_ROWS]):
            conn.execute(stmt, params)


def run_transaction(work: Callable[[Connection], Any]) -> Any:
    """Run ``work(conn)`` in one transaction and return its result.

    A locked database, a deadlock or a dropped connection undoes all of it, so
    the whole transaction is tried again, up to five times.
    """
    engine = get_engine()
    for attempt in range(1, 6):
        try:
            with engine.connect() as conn:
                if engine.dialect.name == "mysql" and attempt == 1:
                    # MySQL's default also locks the gaps beside each row, which made writes to other
                    # rows deadlock. A server that refuses this level gets the default on the next try.
                    conn = conn.execution_options(isolation_level="READ COMMITTED")
                with conn.begin():
                    return work(conn)
        except (OperationalError, InterfaceError) as e:
            if attempt == 5:
                raise
            logger.warn("Database transaction failed, retry %d: %s", attempt, e.orig)
            time.sleep(1)


class UpsertBatch:
    """Group ``upsert()`` calls for one table into transactions of up to 100 rows.

    ``add()`` takes what ``upsert()`` takes, and the stored rows are the ones that
    calling ``upsert()`` for each pair in the same order would store. On a database
    server each ``upsert()`` costs four round trips and a disk flush; a group costs
    that once. Groups stay small so that other writers wait no longer than before.

    Leaving the ``with`` block writes what is pending, also after an exception:
    the rows added before it would already be stored one by one. A group the
    database refuses is written one by one, so one bad row fails alone and only
    after the rows before it are stored.

    With ``conn`` the rows go into the caller's transaction instead, which alone
    decides whether they are kept: nothing is retried or written after an error.
    """

    def __init__(self, table_name: str, conn: Connection | None = None):
        self._table_name = table_name
        self._conn = conn
        self._rows: list[tuple[dict, dict]] = []

    def __enter__(self) -> UpsertBatch:
        return self

    def __exit__(self, exc_type, *_exc) -> None:
        if self._conn is None or exc_type is None:
            self.flush()

    def add(self, value_dict: dict, key_dict: dict) -> None:
        self._rows.append((value_dict, key_dict))
        if len(self._rows) >= UPSERT_BATCH_ROWS:
            self.flush()

    def flush(self) -> None:
        rows, self._rows = self._rows, []
        if self._conn is not None:
            upsert_many_conn(self._conn, self._table_name, rows)
        elif not self._write_together(rows):
            for value_dict, key_dict in rows:
                upsert(self._table_name, value_dict, key_dict)

    def _write_together(self, rows: list[tuple[dict, dict]]) -> bool:
        """Write the rows in one transaction; False when they must go one by one."""
        if len(rows) < 2:
            return False
        for attempt in range(5):
            try:
                with get_engine().begin() as conn:
                    upsert_many_conn(conn, self._table_name, rows)
                return True
            except Exception as e:
                # Only the driver's own words: str(e) also quotes the rows, and a title can say "locked".
                reason = str(e.orig) if isinstance(e, OperationalError) else ""
                if "locked" not in reason and "unable to open" not in reason:
                    logger.fdebug("Writing %d %s rows one by one: %s", len(rows), self._table_name, type(e).__name__)
                    return False
                logger.warn("Database locked during upsert, retry %d: %s", attempt + 1, reason)
                time.sleep(1)
        raise OperationalError(f"Upsert on {self._table_name} failed after 5 retries", None, None)


def _build_grouped_upserts(table_name: str, rows: list[tuple[dict, dict]]) -> list[tuple[Any, list[dict] | None]]:
    """Build statements that store ``rows`` in order, as one ``upsert()`` for each would."""
    table = TABLE_MAP[table_name]
    upsert_keys = UPSERT_KEYS[table_name]

    # Neighbours share a statement while they set the same columns. Sorting the
    # rows to share more would change the order new rows are stored in, and
    # PostgreSQL refuses a statement that touches a row twice.
    groups: list[tuple[list[str], list[dict]]] = []
    shape = None
    seen: set[tuple] = set()
    for value_dict, key_dict in rows:
        key = tuple(key_dict.get(name) for name in upsert_keys)
        if shape != (value_dict.keys(), key_dict.keys()) or key in seen:
            shape = (value_dict.keys(), key_dict.keys())
            seen = set()
            groups.append((list(value_dict), []))
        seen.add(key)
        groups[-1][1].append({**value_dict, **key_dict})

    dialect = get_dialect()
    statements: list[tuple[Any, list[dict] | None]] = []
    for columns, group in groups:
        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert as mysql_insert

            stmt = mysql_insert(table).values(group)
            statements.append((stmt.on_duplicate_key_update({name: stmt.inserted[name] for name in columns}), None))
            continue
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as dialect_insert
        else:
            from sqlalchemy.dialects.postgresql import insert as dialect_insert

        stmt = dialect_insert(table)
        params = None
        if dialect == "sqlite":
            params = group  # no round trip to save, and one short statement is quicker to prepare
        else:
            stmt = stmt.values(group)
        updated = {name: stmt.excluded[name] for name in columns}
        stmt = stmt.on_conflict_do_update(set_=updated, **_conflict_target(table, upsert_keys, dialect))
        statements.append((stmt, params))
    return statements


def _convert_positional_to_named(query, args=None):
    """Convert ? placeholders to :param_N named parameters.

    Uses a state machine to skip ? inside single-quoted strings.
    Returns (converted_query, params_dict).
    """
    result = []
    param_index = 0
    in_string = False
    i = 0
    while i < len(query):
        char = query[i]
        if char == "'" and not in_string:
            in_string = True
        elif char == "'" and in_string:
            if i + 1 < len(query) and query[i + 1] == "'":
                result.append("''")
                i += 2
                continue
            in_string = False
        elif char == "?" and not in_string:
            result.append(f":param_{param_index}")
            param_index += 1
            i += 1
            continue
        result.append(char)
        i += 1

    converted = "".join(result)

    if args is None:
        return converted, {}

    if isinstance(args, (list, tuple)):
        return converted, {f"param_{i}": v for i, v in enumerate(args)}

    return converted, args
