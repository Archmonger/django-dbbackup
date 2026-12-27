import contextlib
import os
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
        and comments, and comments are replaced by whitespace. A blind
        ``replace`` would glue tokens together (``TEXT\\n    NOT NULL`` ->
        ``TEXTNOT NULL``) or let a ``-- comment`` swallow the closing
        parenthesis, corrupting the schema.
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
            if ch == "`":
                out.append(ch)
                i += 1
                # Backtick-quoted identifier: `` is an escaped backtick.
                while i < n:
                    if sql[i] == "`":
                        out.append("`")
                        i += 1
                        if i < n and sql[i] == "`":
                            out.append("`")
                            i += 1
                            continue
                        break
                    out.append(sql[i])
                    i += 1
                continue
            if ch == "[":
                out.append(ch)
                i += 1
                # Bracket-quoted identifier: runs until the closing ].
                while i < n:
                    out.append(sql[i])
                    if sql[i] == "]":
                        i += 1
                        break
                    i += 1
                continue
            if ch == "-" and nxt == "-":
                # Line comment: drop the comment; the newline is replaced by a
                # space below so tokens on either side stay separated.
                j = sql.find("\n", i)
                i = n if j == -1 else j
                continue
            if ch == "/" and nxt == "*":
                # Block comment: drop it and keep a space so it still acts as
                # a token separator (``INTEGER/*c*/NOT NULL``).
                j = sql.find("*/", i + 2)
                i = n if j == -1 else j + 2
                out.append(" ")
                continue
            if ch in "\r\n":
                out.append(" ")
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    @staticmethod
    def _quote_identifier(name):
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def _foreign_key_parents(self, cursor, table_name):
        """Return the set of referenced tables that are part of the dump."""
        cursor.execute(f"PRAGMA foreign_key_list({self._quote_identifier(table_name)})")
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
        # SQLite table names are case-insensitive; map PRAGMA foreign_key_list
        # parent names back to the canonical casing from sqlite_master and
        # query each table's foreign keys once.
        canonical = {name.casefold(): name for name in table_names}
        deps = {
            name: {canonical[p.casefold()] for p in parents_of(name) if p.casefold() in canonical} - {name}
            for name in table_names
        }
        remaining = list(table_names)
        ordered = []
        while remaining:
            unplaced = set(remaining)
            ready = [t for t in remaining if not (deps[t] & unplaced)]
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
        shadow_tables = self._shadow_tables(cursor)
        cursor.execute(DUMP_TABLES)
        tables = cursor.fetchall()

        # FTS5 (and other virtual table extensions) keep internal bookkeeping in
        # shadow tables named "<virtual table>_<suffix>". Dumping those shadow
        # tables alongside the virtual table duplicates rows and corrupts the
        # FTS index on restore, so skip them (like the sqlite3 CLI does).
        virtual_tables = [name for name, _, sql in tables if self._is_virtual_table_sql(sql)]

        def is_shadow_table(name):
            if shadow_tables is not None:
                return name in shadow_tables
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

        def parents_of(t):
            return self._foreign_key_parents(cursor, t)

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
                # rowids. Dump the rowid explicitly so restore preserves it,
                # quoting column identifiers so reserved words or spaces work.
                select_columns = ["rowid", *column_names]
                columns_part = ",".join(self._quote_identifier(col) for col in select_columns)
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
            if _type in ("view", "trigger") and self._references_excluded_table(sql):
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

    @staticmethod
    def _shadow_tables(cursor):
        """Return names SQLite marks as virtual-table shadow tables.

        ``PRAGMA table_list`` distinguishes shadow tables from ordinary tables
        that merely share a virtual table's name prefix. Return ``None`` on
        SQLite versions that do not support the pragma so the caller can fall
        back to the historical prefix heuristic.
        """
        try:
            cursor.execute("PRAGMA table_list")
        except OperationalError:
            return None
        return {row[1] for row in cursor.fetchall() if len(row) >= 3 and row[2] == "shadow"}

    @staticmethod
    def _iter_sql_tokens(sql):
        """Yield ``(kind, value)`` tokens from SQL, skipping string literals and comments.

        ``kind`` is ``"word"`` for unquoted identifiers/keywords, ``"quoted"``
        for quoted identifiers, or ``"punct"`` for single-character punctuation.
        """
        i = 0
        n = len(sql)
        while i < n:
            ch = sql[i]
            nxt = sql[i + 1] if i + 1 < n else ""
            if ch == "'":
                # Single-quoted string literal: '' escapes a quote.
                i += 1
                while i < n:
                    if sql[i] == "'":
                        i += 1
                        if i < n and sql[i] == "'":
                            i += 1
                            continue
                        break
                    i += 1
                continue
            if ch == '"':
                # Double-quoted identifier: "" escapes a quote.
                i += 1
                chars = []
                while i < n:
                    if sql[i] == '"':
                        i += 1
                        if i < n and sql[i] == '"':
                            chars.append('"')
                            i += 1
                            continue
                        break
                    chars.append(sql[i])
                    i += 1
                yield ("quoted", "".join(chars))
                continue
            if ch == "`":
                # Backtick-quoted identifier: `` escapes a backtick.
                i += 1
                chars = []
                while i < n:
                    if sql[i] == "`":
                        i += 1
                        if i < n and sql[i] == "`":
                            chars.append("`")
                            i += 1
                            continue
                        break
                    chars.append(sql[i])
                    i += 1
                yield ("quoted", "".join(chars))
                continue
            if ch == "[":
                i += 1
                start = i
                while i < n and sql[i] != "]":
                    i += 1
                yield ("quoted", sql[start:i])
                i += 1 if i < n else 0
                continue
            if ch == "-" and nxt == "-":
                j = sql.find("\n", i)
                i = n if j == -1 else j + 1
                continue
            if ch == "/" and nxt == "*":
                j = sql.find("*/", i + 2)
                i = n if j == -1 else j + 2
                continue
            if ch.isalnum() or ch in "_$":
                start = i
                while i < n and (sql[i].isalnum() or sql[i] in "_$"):
                    i += 1
                yield ("word", sql[start:i])
                continue
            if not ch.isspace():
                yield ("punct", ch)
            i += 1

    @classmethod
    def _iter_sql_identifiers(cls, sql):
        """Yield identifiers from SQL, ignoring string literals and comments."""
        for kind, value in cls._iter_sql_tokens(sql):
            if kind in ("word", "quoted"):
                yield value

    _FROM_CLAUSE_END_KEYWORDS = frozenset({
        "WHERE",
        "GROUP",
        "HAVING",
        "ORDER",
        "LIMIT",
        "UNION",
        "EXCEPT",
        "INTERSECT",
        "WINDOW",
        "SET",
        "VALUES",
        "SELECT",
        "END",
        "RETURNING",
        "ON",
        "USING",
        "JOIN",
        "INNER",
        "LEFT",
        "RIGHT",
        "FULL",
        "CROSS",
        "NATURAL",
        "OUTER",
    })

    @classmethod
    def _iter_referenced_tables(cls, sql):
        """Yield table names appearing in table positions (FROM, JOIN, INTO, UPDATE)."""
        tokens = list(cls._iter_sql_tokens(sql))
        n = len(tokens)
        i = 0
        from_depths: list[int] = []
        depth = 0

        def read_table_name(idx):
            if idx >= n or tokens[idx][0] not in ("word", "quoted"):
                return None, idx
            if idx + 2 < n and tokens[idx + 1] == ("punct", ".") and tokens[idx + 2][0] in ("word", "quoted"):
                return tokens[idx + 2][1], idx + 3
            return tokens[idx][1], idx + 1

        while i < n:
            kind, value = tokens[i]
            if kind == "punct":
                if value == "(":
                    depth += 1
                elif value == ")":
                    if from_depths and from_depths[-1] == depth:
                        from_depths.pop()
                    depth = max(0, depth - 1)
                elif value == ";":
                    from_depths.clear()
                elif value == "," and from_depths and from_depths[-1] == depth:
                    table, next_i = read_table_name(i + 1)
                    if table is not None:
                        yield table
                        i = next_i
                        continue
                i += 1
                continue

            upper = value.upper() if kind == "word" else ""
            if from_depths and from_depths[-1] == depth and upper in cls._FROM_CLAUSE_END_KEYWORDS:
                from_depths.pop()

            if upper == "FROM":
                table, next_i = read_table_name(i + 1)
                from_depths.append(depth)
                if table is not None:
                    yield table
                    i = next_i
                    continue
            elif upper in ("JOIN", "INTO"):
                table, next_i = read_table_name(i + 1)
                if table is not None:
                    yield table
                    i = next_i
                    continue
            elif upper == "UPDATE":
                next_i = i + 1
                # Skip trigger event clauses (``UPDATE OF col ON tbl`` / ``UPDATE ON tbl``)
                if next_i < n and tokens[next_i][0] == "word" and tokens[next_i][1].upper() in ("OF", "ON"):
                    i += 1
                    continue
                # Handle ``UPDATE OR <conflict-action> tbl``
                if next_i + 1 < n and tokens[next_i][0] == "word" and tokens[next_i][1].upper() == "OR":
                    next_i += 2
                table, after_table = read_table_name(next_i)
                if table is not None:
                    yield table
                    i = after_table
                    continue
            i += 1

    def _references_excluded_table(self, sql):
        excluded_names = {name.casefold() for name in self.exclude}
        return any(table.casefold() in excluded_names for table in self._iter_referenced_tables(sql))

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
