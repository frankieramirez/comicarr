#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

import configparser
import contextlib
import os
import re
import sqlite3
import threading

import sqlalchemy as sa

from comicarr.app.core import db, encrypted, logger, runtime
from comicarr.app.core.tables import mylar_info
from comicarr.app.system import maintenance

_migration_lock = threading.Lock()
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _set_acquisition_reconciliation(state, message):
    """Mirror a durable reconciliation gate into legacy progress globals."""

    try:
        from comicarr.app.acquisition.maintenance import set_reconciliation_state

        persisted = set_reconciliation_state(state, message)
        runtime.current().migration_reconciliation = persisted
    except Exception as e:
        runtime.current().migration_reconciliation = {"state": "failed", "reason": "reconciliation_state_unavailable"}
        logger.error("[MIGRATION] Unable to persist reconciliation state: %s" % e)


MIGRATABLE_TABLES = [
    "comics",
    "issues",
    "annuals",
    "snatched",
    "nzblog",
    "failed",
    "storyarcs",
    "readlist",
    "weekly",
    "rssdb",
    "upcoming",
    "futureupcoming",
    "ddl_info",
    "ref32p",
    "oneoffhistory",
    "jobhistory",
]

CREDENTIAL_KEYS = [
    "SAB_PASSWORD",
    "SAB_APIKEY",
    "NZBGET_PASSWORD",
    "UTORRENT_PASSWORD",
    "TRANSMISSION_PASSWORD",
    "DELUGE_PASSWORD",
    "QBITTORRENT_PASSWORD",
    "RTORRENT_PASSWORD",
    "PROWL_KEYS",
    "PUSHOVER_APIKEY",
    "PUSHOVER_USERKEY",
    "BOXCAR_TOKEN",
    "PUSHBULLET_APIKEY",
    "TELEGRAM_TOKEN",
    "COMICVINE_API",
    "PASSWORD_32P",
    "PASSKEY_32P",
    "USERNAME_32P",
    "SEEDBOX_PASS",
    "API_KEY",
]

PATH_SETTINGS = [
    "DESTINATION_DIR",
    "CACHE_DIR",
    "GRABBAG_DIR",
    "NEWCOM_DIR",
    "BACKUP_LOCATION",
    "LOG_DIR",
    "WEEKFOLDER_LOC",
    "FOLDER_CACHE_LOCATION",
]


def _validate_source_path(source_path):
    if "\x00" in source_path or ".." in source_path:
        return False, "Invalid path characters"

    real_path = os.path.realpath(source_path)
    if not os.path.isdir(real_path):
        return False, "Path is not a directory"

    # The linuxserver.io image keeps its data in config/mylar, so a mount of its
    # whole config directory has the database one folder down.
    nested = os.path.realpath(os.path.join(real_path, "mylar"))
    if not os.path.isfile(os.path.join(real_path, "mylar.db")) and os.path.isfile(os.path.join(nested, "mylar.db")):
        real_path = nested

    db_path = os.path.join(real_path, "mylar.db")
    if not os.path.isfile(db_path):
        return False, "No mylar.db found at path"

    config_path = os.path.join(real_path, "config.ini")
    if not os.path.isfile(config_path):
        return False, "No config.ini found at path"

    if os.path.realpath(runtime.current().data_dir) == real_path:
        return False, "Cannot migrate from own data directory"

    return True, db_path


DATABASE_LOCKED = "mylar.db is in use by another program. Stop Mylar3 and try again."
DATABASE_UNREADABLE = "mylar.db is there but cannot be read. It is damaged, or Comicarr has no permission to open it."
DATABASE_NOT_MYLAR = "mylar.db is empty or is not a Mylar3 database."
DATABASE_PROBLEM_CODES = {
    DATABASE_LOCKED: "database_locked",
    DATABASE_UNREADABLE: "database_unreadable",
    DATABASE_NOT_MYLAR: "database_not_mylar",
}


def _source_db_problem(error):
    if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        return DATABASE_LOCKED
    if isinstance(error, sqlite3.DatabaseError):
        return DATABASE_UNREADABLE
    return str(error)


@contextlib.contextmanager
def _open_source_db(path):
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        yield conn
    finally:
        conn.close()


def _get_common_columns(source_conn, dest_table, table):
    source_cols = {
        row[1]
        for row in source_conn.execute("PRAGMA table_info(%s)" % table).fetchall()
        if _SAFE_IDENTIFIER.match(row[1])
    }
    dest_cols = {column.name for column in dest_table.columns if _SAFE_IDENTIFIER.match(column.name)}
    if table == "weekly":
        source_cols.discard("rowid")
        dest_cols.discard("rowid")
    common = source_cols & dest_cols
    return sorted(common)


# Rows per multi-row INSERT on MySQL, well under the default max_allowed_packet.
_MYSQL_ROWS_PER_STATEMENT = 500


def _duplicate_skipping_writer(dest_table, dialect, columns):
    """Return ``write(conn, rows)`` that inserts rows and skips any whose key already exists (#1256).

    Only a duplicate key is skipped. MySQL's ``INSERT IGNORE`` would also turn a
    too-long or invalid value into a warning and store a changed row, so MySQL
    uses a no-op ``ON DUPLICATE KEY UPDATE`` and strict mode still fails the
    table's transaction on bad data. That statement goes out as one multi-row
    INSERT per chunk: PyMySQL's ``executemany`` parses an ``ON DUPLICATE KEY``
    suffix with a regex that backtracks for minutes on a wide table.
    """
    if dialect == "mysql":
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        keep = columns[0]

        def write_mysql(conn, rows):
            for start in range(0, len(rows), _MYSQL_ROWS_PER_STATEMENT):
                chunk = rows[start : start + _MYSQL_ROWS_PER_STATEMENT]
                stmt = mysql_insert(dest_table).values(chunk)
                conn.execute(stmt.on_duplicate_key_update({keep: dest_table.c[keep]}))

        return write_mysql

    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(dest_table).on_conflict_do_nothing()
    else:
        stmt = sa.insert(dest_table).prefix_with("OR IGNORE")

    def write(conn, rows):
        conn.execute(stmt, rows)

    return write


def _reflect_destination(engine, tables):
    metadata = sa.MetaData()
    metadata.reflect(bind=engine, only=lambda name, _metadata: name in tables)
    return metadata.tables


class Mylar3Migration:
    def __init__(self, source_path):
        self.source_path = source_path
        self.real_path = None
        self.dbfile = None

    def validate(self):
        valid, result = _validate_source_path(self.source_path)
        if not valid:
            return {"valid": False, "error": result}

        self.dbfile = result
        self.real_path = os.path.dirname(self.dbfile)
        real_path = self.real_path

        try:
            with _open_source_db(self.dbfile) as conn:
                # Not guarded one by one like the counts below: a database that
                # cannot be read must not look like an empty library.
                names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"comics", "issues"} <= names:
                    return {"valid": False, "error": DATABASE_NOT_MYLAR}
                series_count = conn.execute("SELECT COUNT(*) FROM comics").fetchone()[0]
                issue_count = conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]

                version = "unknown"
                try:
                    row = conn.execute("SELECT DatabaseVersion FROM mylar_info").fetchone()
                    if row:
                        version = str(row["DatabaseVersion"])
                except Exception:
                    pass

                tables = []
                for table in MIGRATABLE_TABLES:
                    try:
                        row = conn.execute("SELECT COUNT(*) as cnt FROM %s" % table).fetchone()
                        tables.append(
                            {
                                "name": table,
                                "row_count": int(row["cnt"]) if row else 0,
                            }
                        )
                    except Exception:
                        pass

                config_categories = []
                config_path = os.path.join(real_path, "config.ini")
                try:
                    cp = configparser.RawConfigParser()
                    cp.read(config_path)
                    config_categories = cp.sections()
                except Exception:
                    pass

                path_warnings = []
                for key in PATH_SETTINGS:
                    for section in config_categories:
                        try:
                            val = cp.get(section, key.lower())
                            if val and val.strip():
                                path_warnings.append("%s = %s" % (key, val))
                        except (configparser.NoOptionError, configparser.NoSectionError):
                            pass

                return {
                    "valid": True,
                    "version": version,
                    "series_count": series_count,
                    "issue_count": issue_count,
                    "tables": tables,
                    "config_categories": config_categories,
                    "path_warnings": path_warnings,
                }
        except Exception as e:
            logger.error("[MIGRATION] Validation failed: %s" % e)
            return {"valid": False, "error": _source_db_problem(e)}

    def execute(self):
        if not _migration_lock.acquire(blocking=False):
            logger.error("[MIGRATION] Migration already in progress")
            return False

        try:
            runtime.current().migration_in_progress = True
            runtime.current().migration_status = "migrating"
            runtime.current().migration_error = None
            runtime.current().migration_tables_complete = 0
            _set_acquisition_reconciliation("migrating", "Mylar3 migration is mutating the destination database")

            if self.dbfile is None or self.real_path is None:
                valid, result = _validate_source_path(self.source_path)
                if not valid:
                    runtime.current().migration_status = "error"
                    runtime.current().migration_error = "Migration validation failed"
                    _set_acquisition_reconciliation(
                        "failed",
                        "Migration validation failed; operator review required before acquisition resumes",
                    )
                    return False
                self.dbfile = result
                self.real_path = os.path.dirname(self.dbfile)

            real_path = self.real_path

            if db.get_dialect() == "sqlite":
                logger.info("[MIGRATION] Creating pre-migration backup...")
                backup_dir = os.path.join(runtime.current().data_dir, "backups")
                if not maintenance.auto_backup_db(maintenance.active_sqlite_path(), backup_dir):
                    runtime.current().migration_status = "error"
                    runtime.current().migration_error = "SQLite backup failed before import"
                    _set_acquisition_reconciliation("failed", runtime.current().migration_error)
                    return False

            logger.info("[MIGRATION] Upgrading destination to Alembic head...")
            from comicarr.app.core.schema import upgrade_database

            upgrade_database()

            engine = db.get_engine()
            dialect = engine.dialect.name
            with _open_source_db(self.dbfile) as source_conn:
                source_tables = {
                    row[0]
                    for row in source_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                dest_tables = _reflect_destination(engine, set(MIGRATABLE_TABLES) & source_tables)
                tables_to_migrate = [t for t in MIGRATABLE_TABLES if t in source_tables and t in dest_tables]
                runtime.current().migration_tables_total = len(tables_to_migrate)

                for table in tables_to_migrate:
                    runtime.current().migration_current_table = table
                    logger.info("[MIGRATION][%s] Starting import..." % table.upper())

                    dest_table = dest_tables[table]
                    columns = _get_common_columns(source_conn, dest_table, table)
                    if not columns:
                        logger.warn("[MIGRATION][%s] No common columns found, skipping" % table.upper())
                        runtime.current().migration_tables_complete += 1
                        continue

                    write_rows = _duplicate_skipping_writer(dest_table, dialect, columns)
                    source_cursor = source_conn.execute("SELECT %s FROM %s" % (", ".join(columns), table))

                    try:
                        total_rows = 0
                        with engine.begin() as dest_conn:
                            if dialect == "sqlite":
                                dest_conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
                            while True:
                                batch = source_cursor.fetchmany(5000)
                                if not batch:
                                    break
                                write_rows(dest_conn, [dict(zip(columns, tuple(row), strict=True)) for row in batch])
                                total_rows += len(batch)
                            if table == "rssdb":
                                # The next start then checks whether an old Mylar3 left out the parsed names.
                                dest_conn.execute(sa.delete(mylar_info))
                        logger.info("[MIGRATION][%s] Imported %d rows" % (table.upper(), total_rows))
                    except Exception as e:
                        logger.error("[MIGRATION][%s] Failed: %s" % (table.upper(), e))
                        runtime.current().migration_status = "error"
                        runtime.current().migration_error = "Failed on table %s" % table
                        _set_acquisition_reconciliation(
                            "failed",
                            "Migration failed on table %s; operator review required before acquisition resumes" % table,
                        )
                        return False

                    runtime.current().migration_tables_complete += 1

            logger.info("[MIGRATION] Migrating config settings...")
            try:
                migrate_mylar3_config(real_path)
                # The import leaves the credentials encrypted in memory and the
                # client flags as they were. An empty save applies both.
                runtime.current().config.apply_transaction({})
            except Exception as e:
                logger.error("[MIGRATION] Config migration failed (data migration succeeded): %s" % e)

            logger.info("[MIGRATION] Verifying destination Alembic revision...")
            upgrade_database()

            _verify_migration(self.dbfile)

            runtime.current().db_empty = False
            runtime.current().migration_status = "complete"
            runtime.current().migration_current_table = ""
            _set_acquisition_reconciliation(
                "pending_preview",
                "Migration copied rows successfully. Preview acquisition reconciliation before enabling automatic search.",
            )
            logger.info("[MIGRATION] Migration completed successfully; acquisition reconciliation preview is pending")
            return True

        except Exception as e:
            logger.error("[MIGRATION] Migration failed: %s" % e)
            runtime.current().migration_status = "error"
            runtime.current().migration_error = "Migration failed unexpectedly"
            _set_acquisition_reconciliation(
                "failed", "Migration failed; inspect and reconcile before acquisition resumes"
            )
            return False
        finally:
            runtime.current().migration_in_progress = False
            _migration_lock.release()


INTERRUPTED_REASON = "The Mylar3 import was interrupted; import again or review before acquisition resumes"


def import_was_interrupted():
    """True until an import that a stop cut off is run again or released."""
    from comicarr.app.acquisition.maintenance import get_reconciliation_status

    status = get_reconciliation_status()
    return status["state"] == "failed" and status["reason"] == INTERRUPTED_REASON


def recover_interrupted_migration():
    """Give up an import that the previous process did not finish.

    Runs at startup, when no import can be running. The gate stays closed, but
    as "failed" it can be imported again or released, which "migrating" cannot.
    """
    from comicarr.app.acquisition.maintenance import (
        MaintenanceConflict,
        MaintenanceController,
        get_reconciliation_status,
        set_reconciliation_state,
    )

    controller = MaintenanceController()
    fence = controller.status()
    if fence.active and fence.owner == "migration":
        try:
            controller.abort_fence("startup", "Mylar3 import interrupted")
        except MaintenanceConflict as e:
            logger.error("[MIGRATION] Unable to release the fence of an interrupted import: %s" % e)
            return
    if get_reconciliation_status()["state"] == "migrating":
        set_reconciliation_state("failed", INTERRUPTED_REASON)
        logger.warn("[MIGRATION] The Mylar3 import was interrupted by a stop. It can be started again.")


_NOT_IMPORTED_KEYS = frozenset(
    {
        "CONFIG_VERSION",
        "MINIMAL_INI",
        # How this install is reached and who may sign in. The person has just
        # set these up here, and is signed in with them. Mylar3's port, address
        # and certificate belong to its own container or computer.
        "HTTP_PORT",
        "HTTP_HOST",
        "HTTP_ROOT",
        "ENABLE_HTTPS",
        "HTTPS_CERT",
        "HTTPS_KEY",
        "HTTP_USERNAME",
        "HTTP_PASSWORD",
        "AUTHENTICATION",
        # Holds the keys that sign sessions and encrypt this install's config.
        "SECURE_DIR",
    }
)


def _imported_value(raw_val):
    """Return a Mylar3 setting as Comicarr should import it, or None to skip it.

    Mylar3 writes an unset setting as the literal string ``None``. Importing
    that would encrypt ``"None"`` as a credential and hash it as the web
    password (#1255), so it is treated as absent and Comicarr's own default
    stays in place.
    """

    if raw_val is None:
        return None
    if isinstance(raw_val, str):
        raw_val = raw_val.strip()
        if raw_val.lower() == "none":
            return None
    return raw_val


def migrate_mylar3_config(source_path):
    config_path = os.path.join(source_path, "config.ini")
    if not os.path.isfile(config_path):
        logger.warn("[MIGRATION] No config.ini found at %s, skipping config migration" % source_path)
        return

    if not runtime.current().config.SECURE_DIR:
        runtime.current().config.SECURE_DIR = os.path.join(runtime.current().data_dir, ".secure")
    os.makedirs(runtime.current().config.SECURE_DIR, mode=0o700, exist_ok=True)

    fernet = encrypted._get_fernet()
    if fernet is None:
        raise RuntimeError("Cannot initialize encryption — credential migration aborted")

    source_config = configparser.RawConfigParser()
    source_config.read(config_path)

    from comicarr.app.config.ini import (
        _BAD_DEFINITIONS,
        _CONFIG_DEFINITIONS,
        minutes_to_search_delay_seconds,
        without_old_default_retention,
    )

    values = {}
    for key, definition in _CONFIG_DEFINITIONS.items():
        # Mylar3 keeps its own config_version counter. Copying it would make
        # the next start re-run Comicarr's config migrations on values that
        # are already Comicarr's (#1254); writeconfig stamps the current one.
        if key in _NOT_IMPORTED_KEYS:
            continue
        key_lower = key.lower()
        section = definition[1]
        try:
            raw_val = _imported_value(source_config.get(section, key_lower))
            if raw_val is not None:
                values[key] = raw_val
        except (configparser.NoOptionError, configparser.NoSectionError):
            pass

    for new_key, bad_def in _BAD_DEFINITIONS.items():
        if len(bad_def) >= 2:
            old_section = bad_def[0]
            old_key = bad_def[1]
            if old_key is None:
                continue
            try:
                old_val = _imported_value(source_config.get(old_section, old_key.lower()))
                if old_val is not None and new_key not in values and new_key not in _NOT_IMPORTED_KEYS:
                    values[new_key] = old_val
                    logger.fdebug("[MIGRATION] Remapped %s.%s -> %s" % (old_section, old_key, new_key))
            except (configparser.NoOptionError, configparser.NoSectionError):
                pass

    # Apps that used Mylar3 keep their key, but a key that Mylar3 did not accept
    # (API off) or that the next start would replace must not open Comicarr.
    api_enabled = str(values.pop("API_ENABLED", "")).lower() in ("1", "on", "true")
    api_key = values.get("API_KEY") or ""
    if api_key.startswith("^~$z$"):
        api_key = encrypted.Encryptor(api_key).decrypt_it().get("password") or ""
    if not api_enabled or len(api_key) != 32:
        values.pop("API_KEY", None)

    for key in CREDENTIAL_KEYS:
        if key in values and values[key]:
            old_val = values[key]
            dec = encrypted.Encryptor(old_val).decrypt_it()
            if dec["status"]:
                enc = encrypted.Encryptor(dec["password"]).encrypt_it()
                if enc["status"]:
                    values[key] = enc["password"]
                    logger.fdebug("[MIGRATION] Re-encrypted %s" % key)
                else:
                    logger.warn("[MIGRATION] Failed to re-encrypt %s, skipping" % key)
                    del values[key]
            else:
                enc = encrypted.Encryptor(old_val).encrypt_it()
                if enc["status"]:
                    values[key] = enc["password"]
                else:
                    logger.warn("[MIGRATION] Failed to encrypt %s, skipping" % key)
                    del values[key]

    if "SEARCH_DELAY" in values:
        values["SEARCH_DELAY"] = str(minutes_to_search_delay_seconds(values["SEARCH_DELAY"]))

    if "USENET_RETENTION" in values:
        values["USENET_RETENTION"] = str(without_old_default_retention(values["USENET_RETENTION"]))

    undefined = [key for key in values if key not in _CONFIG_DEFINITIONS]
    for key in undefined:
        logger.warn("[MIGRATION] Skipping %s — no config definition for it in this version" % key)
        del values[key]

    # The write stops at the first value of the wrong type and would lose every setting after it.
    for key in [key for key in values if _CONFIG_DEFINITIONS[key][0] is int]:
        try:
            int(values[key])
        except ValueError:
            logger.warn("[MIGRATION] Skipping %s: it is empty or not a whole number" % key)
            del values[key]

    runtime.current().config.writeconfig(values)
    logger.info("[MIGRATION] Config migration completed — %d settings imported" % len(values))


def _verify_migration(source_db_path):
    try:
        with _open_source_db(source_db_path) as source_conn, db.get_engine().connect() as dest_conn:
            for table in ["comics", "issues", "annuals"]:
                try:
                    src_count = source_conn.execute("SELECT COUNT(*) as cnt FROM %s" % table).fetchone()
                    src_n = int(src_count["cnt"]) if src_count else 0
                    dst_n = int(dest_conn.execute(sa.text("SELECT COUNT(*) FROM %s" % table)).scalar() or 0)
                    if src_n != dst_n:
                        logger.warn(
                            "[MIGRATION][VERIFY] Row count mismatch for %s: source=%d, destination=%d"
                            % (table, src_n, dst_n)
                        )
                    else:
                        logger.fdebug("[MIGRATION][VERIFY] %s: %d rows OK" % (table, dst_n))
                except Exception as e:
                    logger.warn("[MIGRATION][VERIFY] Could not verify %s: %s" % (table, e))

            try:
                from comicarr.app.core.tables import comics, issues

                orphans = (
                    sa.select(sa.func.count())
                    .select_from(issues)
                    .where(issues.c.ComicID.not_in(sa.select(comics.c.ComicID)))
                )
                orphan_count = int(dest_conn.execute(orphans).scalar() or 0)
                if orphan_count > 0:
                    logger.warn(
                        "[MIGRATION][VERIFY] %d orphaned issues found (referencing non-existent comics)" % orphan_count
                    )
            except Exception as e:
                logger.warn("[MIGRATION][VERIFY] Orphan check failed: %s" % e)
    except Exception as e:
        logger.warn("[MIGRATION][VERIFY] Verification failed: %s" % e)
