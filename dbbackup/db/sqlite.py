import contextlib
import os
import re
import sqlite3
import warnings
from io import BytesIO
from shutil import copyfileobj
from tempfile import NamedTemporaryFile, SpooledTemporaryFile

from django.db import IntegrityError, OperationalError

from dbbackup.db.base import BaseDBConnector
from dbbackup.db.exceptions import RestoreError

DUMP_TABLES = """
SELECT "name", "type", "sql"
FROM "sqlite_master"
WHERE "sql" NOT NULL AND "type" == 'table'
ORDER BY "name"
"""
DUMP_ETC = """
SELECT "name", "type", "sql", "tbl_name"
FROM "sqlite_master"
WHERE "sql" NOT NULL AND "type" IN ('index', 'trigger', 'view')
"""


class SqliteConnector(BaseDBConnector):
    """
    Create a dump at SQL layer like could make ``.dumps`` in sqlite3.
    Restore by evaluate the created SQL.
    """

    @staticmethod
    def _is_virtual_table_sql(sql):
        return sql.lstrip().upper().startswith("CREATE VIRTUAL TABLE")

    @staticmethod
    def _flatten_create_table(sql):
        """Collapse a CREATE TABLE statement to a single line.

        Newlines are removed only OUTSIDE string literals, quoted identifiers
        and comments, and comments are dropped. A blind ``replace`` would glue
        tokens together (``TEXT\\n    NOT NULL`` -> ``TEXTNOT NULL``) or let a
        ``-- comment`` swallow the closing parenthesis, corrupting the schema.
        """
        out = []
        i = 0
        n = len(sql)
        while i < n:
            ch = sql[i]
            nxt = sql[i + 1] if i + 1 < n else ""
            if ch == "'":
                out.append(ch)
                i += 1
                # Single-quoted string literal: '' is an escaped quote.
                while i < n:
                    if sql[i] == "'":
                        out.append("'")
                        i += 1
                        if i < n and sql[i] == "'":
                            out.append("'")
                            i += 1
                            continue
                        break
                    out.append(sql[i])
                    i += 1
                continue
            if ch == '"':
                out.append(ch)
                i += 1
                # Quoted identifier: "" is an escaped double quote. Newlines are
                # kept verbatim because they are part of the identifier.
                while i < n:
                    if sql[i] == '"':
                        out.append('"')
                        i += 1
                        if i < n and sql[i] == '"':
                            out.append('"')
                            i += 1
                            continue
                        break
                    out.append(sql[i])
                    i += 1
                continue
            if ch == "-" and nxt == "-":
                # Line comment: drop it entirely (up to but excluding newline).
                j = sql.find("\n", i)
                i = n if j == -1 else j
                continue
            if ch == "/" and nxt == "*":
                # Block comment: drop it entirely.
                j = sql.find("*/", i + 2)
                i = n if j == -1 else j + 2
                continue
            if ch == "\n":
                i += 1  # drop the newline; surrounding spaces keep tokens apart
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    def _foreign_key_parents(self, cursor, table_name):
        """Return the set of referenced tables that are part of the dump."""
        quoted = table_name.replace('"', '""')
        cursor.execute(f'PRAGMA foreign_key_list("{quoted}")')
        return {row[2] for row in cursor.fetchall()}

    @staticmethod
    def _order_tables_by_dependencies(table_names, parents_of):
        """Order table names so that referenced (parent) tables come first.

        Restoring inside ``transaction.atomic()`` cannot disable foreign keys;
        ``PRAGMA defer_foreign_keys`` does not suppress ``ON DELETE CASCADE``.
        With parents restored before children, an ``INSERT OR REPLACE`` on a
        parent cannot cascade-delete rows that the dump is about to restore.
        Tables in a dependency cycle keep their relative (alphabetical) order.
        """
        name_set = set(table_names)
        remaining = list(table_names)
        ordered = []
        while remaining:
            unplaced = set(remaining)
            # A self-reference never blocks ordering: the table's rows are
            # written in one block anyway.
            ready = [t for t in remaining if not (parents_of(t) & name_set & unplaced - {t})]
            if not ready:
                # Dependency cycle among the remaining tables: keep them in
                # their relative (alphabetical) order.
                ordered.extend(remaining)
                break
            for t in ready:
                ordered.append(t)
                remaining.remove(t)
        return ordered

    def _write_dump(self, fileobj):
        cursor = self.connection.cursor()
        cursor.execute(DUMP_TABLES)
        tables = cursor.fetchall()

        # FTS5 (and other virtual table extensions) keep internal bookkeeping in
        # shadow tables named "<virtual table>_<suffix>". Dumping those shadow
        # tables alongside the virtual table duplicates rows and corrupts the
        # FTS index on restore, so skip them (like the sqlite3 CLI does).
        virtual_tables = [name for name, _, sql in tables if self._is_virtual_table_sql(sql)]

        def is_shadow_table(name):
            return any(name != vt and name.startswith(f"{vt}_") for vt in virtual_tables)

        kept = [
            (name, sql)
            for name, _, sql in tables
            if not name.startswith("sqlite_") and name not in self.exclude and not is_shadow_table(name)
        ]

        # Restore parents before children so cascades cannot eat restored rows
        # when foreign keys are active during restore.
        kept_sql = dict(kept)
        kept_names = list(kept_sql)
        parents_of = lambda t: self._foreign_key_parents(cursor, t)
        for table_name in self._order_tables_by_dependencies(kept_names, parents_of):
            sql = kept_sql[table_name]
            if sql.startswith("CREATE TABLE"):
                sql = sql.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)
                # Make SQL commands in 1 line without corrupting literals/comments
                sql = self._flatten_create_table(sql)
            fileobj.write(f"{sql};\n".encode())

            table_name_ident = table_name.replace('"', '""')
            cursor.execute(f'PRAGMA table_info("{table_name_ident}")')
            column_names = [str(table_info[1]) for table_info in cursor.fetchall()]
            is_virtual = self._is_virtual_table_sql(sql)
            if is_virtual:
                # Virtual tables (e.g. FTS5) reassign rowids on plain INSERT,
                # which would renumber rows after a delete left non-contiguous
                # rowids. Dump the rowid explicitly so restore preserves it.
                select_columns = ["rowid", *column_names]
                columns_part = ",".join(select_columns)
            else:
                select_columns = column_names
                columns_part = ""
            q = """SELECT 'INSERT OR REPLACE INTO "{0}"{1} VALUES({2})' FROM "{0}";\n""".format(
                table_name_ident,
                f"({columns_part})" if columns_part else "",
                ",".join(f"""'||quote("{col.replace('"', '""')}")||'""" for col in select_columns),
            )
            cursor.execute(q)
            for row in cursor:
                fileobj.write(f"{row[0]};\n".encode())

        # Dump indexes, triggers, and views after all tables are created
        cursor.execute(DUMP_ETC)
        for _name, _type, sql, tbl_name in cursor.fetchall():
            # Never emit schema objects belonging to excluded tables, SQLite
            # internals, or virtual-table shadow tables: they would fail with
            # "no such table" on restore.
            if tbl_name.startswith("sqlite_") or tbl_name in self.exclude or is_shadow_table(tbl_name):
                continue
            if _type == "view" and any(re.search(rf"\b{re.escape(excluded)}\b", sql) for excluded in self.exclude):
                continue
            if sql.startswith("CREATE UNIQUE INDEX"):
                sql = sql.replace("CREATE UNIQUE INDEX", "CREATE UNIQUE INDEX IF NOT EXISTS", 1)
            elif sql.startswith("CREATE INDEX"):
                sql = sql.replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS", 1)
            elif sql.startswith("CREATE TRIGGER"):
                sql = sql.replace("CREATE TRIGGER", "CREATE TRIGGER IF NOT EXISTS", 1)
            elif sql.startswith("CREATE VIEW"):
                sql = sql.replace("CREATE VIEW", "CREATE VIEW IF NOT EXISTS", 1)
            fileobj.write(f"{sql};\n".encode())
        cursor.close()

    def create_dump(self):
        if not self.connection.is_usable():
            self.connection.connect()
        dump_file = SpooledTemporaryFile(max_size=10 * 1024 * 1024)
        self._write_dump(dump_file)
        dump_file.seek(0)
        return dump_file

    def restore_dump(self, dump):
        if not self.connection.is_usable():
            self.connection.connect()
        cursor = self.connection.cursor()
        cursor.execute("PRAGMA foreign_keys")
        foreign_keys_enabled = bool(cursor.fetchone()[0])

        # Tables are dumped by name, so a child table can come before its
        # parent. Like sqlite3's own .dump, restore with foreign keys off.
        # SQLite ignores that pragma inside a transaction, so defer the
        # checks until commit instead.
        disabled = False
        if foreign_keys_enabled:
            disabled = self.connection.disable_constraint_checking()
            if not disabled:
                cursor.execute("PRAGMA defer_foreign_keys=ON")
        try:
            self._execute_dump(cursor, dump)
        finally:
            if disabled:
                self.connection.enable_constraint_checking()

        if foreign_keys_enabled:
            try:
                self.connection.check_constraints()
            except IntegrityError as err:
                warnings.warn(
                    "Restore completed with invalid foreign key references. "
                    f"Rows may reference tables excluded from the backup: {err}"
                )

    def _execute_dump(self, cursor, dump):
        sql_command = b""
        try:
            for line in dump.readlines():
                sql_command += line
                sql_str = sql_command.decode("UTF-8")
                if not sqlite3.complete_statement(sql_str):
                    continue
                try:
                    cursor.execute(sql_str)
                except (OperationalError, IntegrityError) as err:
                    err_str = str(err)
                    if not self._should_suppress_error(err_str):
                        warnings.warn(f"Error in db restore: {err}")
                sql_command = b""
        finally:
            cursor.close()

    @staticmethod
    def _should_suppress_error(msg: str):
        return (msg.startswith(("index", "trigger", "view"))) and msg.endswith("already exists")


class SqliteCPConnector(BaseDBConnector):
    """
    Create a dump by copy the binary data file.
    Restore by simply copy to the good location.
    """

    def create_dump(self):
        path = self.connection.settings_dict["NAME"]
        dump = BytesIO()
        with open(path, "rb") as db_file:
            copyfileobj(db_file, dump)
        dump.seek(0)
        return dump

    def restore_dump(self, dump):
        path = self.connection.settings_dict["NAME"]
        with open(path, "wb") as db_file:
            copyfileobj(dump, db_file)


class SqliteBackupConnector(BaseDBConnector):
    """
    Create a dump using the SQLite backup command,
    which is safe to execute when the database is
    in use (unlike simply copying the database file).
    Restore with the same command in the other direction,
    so that SQLite's locks and write-ahead log are respected.
    """

    extension = "sqlite3"

    def _write_dump(self, fileobj):
        pass

    def create_dump(self):
        if not self.connection.is_usable():
            self.connection.connect()
        # Important: ensure the connection to the DB
        # has been established.
        self.connection.ensure_connection()
        src_db_connection = self.connection.connection

        # On Windows sqlite3 cannot open a NamedTemporaryFile that is still
        # open by another handle. Use delete=False then reopen.
        bkp_db_file = NamedTemporaryFile(delete=False)
        bkp_path = bkp_db_file.name
        bkp_db_file.close()  # Close so sqlite can open it on Windows.
        try:
            # closing() guarantees the connection is released, which also
            # makes the temporary file removable on Windows.
            with contextlib.closing(sqlite3.connect(bkp_path)) as bkp_db_connection:
                src_db_connection.backup(bkp_db_connection)
            with open(bkp_path, "rb") as reopened:
                spooled = SpooledTemporaryFile()
                copyfileobj(reopened, spooled)
            spooled.seek(0)
            return spooled
        finally:
            with contextlib.suppress(OSError):
                os.remove(bkp_path)

    def restore_dump(self, dump):
        # SQLite refuses to write into a connection that is in a transaction
        # ("destination database is in use") and Django cannot reconnect a
        # connection that was closed inside an atomic block. Fail early with
        # an actionable message instead of leaking a backend-specific error.
        if self.connection.in_atomic_block or self.connection.closed_in_transaction:
            msg = (
                "SQLite restores cannot run inside an open transaction, or on a connection that was "
                "closed inside one. Run the restore outside of transaction.atomic() and disable "
                "ATOMIC_REQUESTS for this database if it is enabled."
            )
            raise RestoreError(msg)

        self.connection.ensure_connection()
        dst_db_connection = self.connection.connection

        bkp_db_file = NamedTemporaryFile(delete=False)
        bkp_path = bkp_db_file.name
        try:
            with bkp_db_file:
                copyfileobj(dump, bkp_db_file)
            # sqlite3.connect() treats a 0-byte file as a valid empty database,
            # so a truncated/empty dump would silently wipe the target without
            # any error. Refuse it before touching the database.
            if os.path.getsize(bkp_path) == 0:
                msg = (
                    "SQLite restore received an empty (0-byte) dump; refusing to "
                    "wipe the database. The backup file may be truncated or the "
                    "download may have failed."
                )
                raise RestoreError(msg)
            with contextlib.closing(sqlite3.connect(bkp_path)) as bkp_db_connection:
                try:
                    bkp_db_connection.backup(dst_db_connection)
                except sqlite3.Error as err:
                    msg = f"SQLite could not restore the backup: {err}"
                    if isinstance(err, sqlite3.OperationalError):
                        msg += ". Another connection may be holding a write lock on the database."
                    raise RestoreError(msg) from err
        finally:
            with contextlib.suppress(OSError):
                os.remove(bkp_path)
