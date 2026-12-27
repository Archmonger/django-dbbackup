import warnings
from io import BytesIO
from unittest.mock import Mock, mock_open, patch

from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import TestCase, TransactionTestCase

from dbbackup.db.exceptions import RestoreError
from dbbackup.db.sqlite import SqliteBackupConnector, SqliteConnector, SqliteCPConnector
from tests.testapp.models import CharModel, TextModel


class SqliteConnectorTest(TestCase):
    def test_write_dump(self):
        dump_file = BytesIO()
        connector = SqliteConnector()
        connector._write_dump(dump_file)
        dump_file.seek(0)
        for line in dump_file:
            assert line.strip().endswith(b";")

    def test_create_dump(self):
        connector = SqliteConnector()
        dump = connector.create_dump()
        assert dump.read()

    def test_create_dump_with_unicode(self):
        CharModel.objects.create(field="\xe9")
        connector = SqliteConnector()
        dump = connector.create_dump()
        assert dump.read()

    def test_create_dump_with_newline(self):
        TextModel.objects.create(field=f'INSERT ({"foo" * 5000}\nbar\n WHERE \nbaz IS\n "great" );\n')

        connector = SqliteConnector()
        dump = connector.create_dump()
        assert dump.read()

    def test_restore_dump(self):
        TextModel.objects.create(field="T\nf\nw\nnl")
        connector = SqliteConnector()
        dump = connector.create_dump()
        connector.restore_dump(dump)

    def test_restore_dump_with_multiline_js_content(self):
        """Test restore of objects with JavaScript/HTML content containing '); patterns"""
        # Create content that contains "); patterns that could confuse the restore logic
        js_content = """function showAlert() {
    alert("Hello world!");
    console.log("Debug info");
    return true;
}

<script>
    document.addEventListener("DOMContentLoaded", function() {
        console.log("Ready!");
    });
</script>"""

        # Create, backup, delete, restore cycle
        original_obj = TextModel.objects.create(field=js_content)
        original_id = original_obj.id

        connector = SqliteConnector()
        dump = connector.create_dump()

        # Delete the original
        original_obj.delete()
        assert not TextModel.objects.filter(id=original_id).exists()

        # Restore and verify
        dump.seek(0)
        connector.restore_dump(dump)

        restored_objects = TextModel.objects.filter(id=original_id)
        assert restored_objects.exists(), "Object should be restored"

        restored_obj = restored_objects.first()
        assert restored_obj.field == js_content, "Content should match exactly"

    def test_restore_dump_with_first_line_ending_in_paren(self):
        content = "Try alert(1);\nworks"
        obj_id = TextModel.objects.create(field=content).id
        connector = SqliteConnector()
        dump = connector.create_dump()
        TextModel.objects.all().delete()

        connector.restore_dump(dump)

        assert TextModel.objects.get(id=obj_id).field == content

    def test_restore_dump_with_escaped_quote_before_line_end(self):
        content = "it's alert(1);"
        obj_id = TextModel.objects.create(field=content).id
        connector = SqliteConnector()
        dump = connector.create_dump()
        TextModel.objects.all().delete()

        connector.restore_dump(dump)

        assert TextModel.objects.get(id=obj_id).field == content

    def test_restore_dump_with_apostrophe_in_table_identifier(self):
        # The connector cannot dump such a table itself, but restore_dump
        # accepts dumps produced by other tools (for example sqlite3 .dump).
        with connection.cursor() as cursor:
            cursor.execute("""CREATE TABLE IF NOT EXISTS "weird'name" (id INTEGER PRIMARY KEY, v TEXT)""")

        dump = BytesIO(
            b'CREATE TABLE IF NOT EXISTS "weird\'name" (id INTEGER PRIMARY KEY, v TEXT);\n'
            b"INSERT OR REPLACE INTO \"weird'name\" VALUES(1, 'hello');\n"
        )

        SqliteConnector().restore_dump(dump)

        with connection.cursor() as cursor:
            cursor.execute("""SELECT v FROM "weird'name" WHERE id = 1""")
            assert cursor.fetchone() == ("hello",)

    def test_restore_dump_with_crlf_line_endings(self):
        dump = BytesIO(
            b"CREATE TABLE IF NOT EXISTS crlf_table (id INTEGER PRIMARY KEY, v TEXT);\r\n"
            b"INSERT OR REPLACE INTO crlf_table VALUES(1, 'x');\r\n"
        )

        SqliteConnector().restore_dump(dump)

        with connection.cursor() as cursor:
            cursor.execute("SELECT v FROM crlf_table WHERE id = 1")
            assert cursor.fetchone() == ("x",)

    def test_restore_dump_may_warn_for_already_exists(self):
        """Test that restore may produce warnings for already existing objects"""
        import warnings

        # Create some test data
        CharModel.objects.create(field="test1")
        TextModel.objects.create(field="test content")

        connector = SqliteConnector()
        dump = connector.create_dump()

        # Clear all data but keep schema (tables/indexes still exist)
        CharModel.objects.all().delete()
        TextModel.objects.all().delete()

        # Restore may produce warnings for already existing schema objects
        dump.seek(0)
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")  # Capture all warnings
            connector.restore_dump(dump)

        # Verify data was restored despite any warnings
        assert CharModel.objects.filter(field="test1").exists()
        assert TextModel.objects.filter(field="test content").exists()

    def test_restore_dump_warns_only_for_serious_errors(self):
        """Test that restore only warns for serious errors like 'no such table'"""
        import warnings
        from io import BytesIO

        # Create a malformed dump with reference to non-existent table
        bad_dump = BytesIO()
        bad_dump.write(b"INSERT INTO nonexistent_table VALUES(1, 'test');\n")
        bad_dump.seek(0)

        connector = SqliteConnector()

        with warnings.catch_warnings(record=True) as warning_list:
            warnings.simplefilter("always")
            connector.restore_dump(bad_dump)

        # Should warn about the serious error
        dbbackup_warnings = [w for w in warning_list if "dbbackup" in str(w.filename)]
        assert dbbackup_warnings, "Should warn about 'no such table' error"

        warning_messages = [str(w.message) for w in dbbackup_warnings]
        assert any("no such table" in msg.lower() for msg in warning_messages), (
            f"Should warn about 'no such table', got: {warning_messages}"
        )

    def test_create_dump_with_virtual_tables(self):
        with connection.cursor() as c:
            c.execute("CREATE VIRTUAL TABLE lookup USING fts5(field)")

        connector = SqliteConnector()
        dump = connector.create_dump()
        assert dump.read()

    def test_restore_dump_unique_conflict_updates_row(self):
        """
        Test that restoring a dump updates an existing row when a UNIQUE constraint conflict occurs,
        verifying that INSERT OR REPLACE is used to restore the original data.
        """
        # Create initial row
        obj = CharModel.objects.create(field="original")
        obj_id = obj.id
        # Backup
        connector = SqliteConnector()
        dump = connector.create_dump()
        # Modify the existing row so that restoring will cause UNIQUE constraint failure on primary key
        CharModel.objects.filter(id=obj_id).update(field="changed")
        # Restore should update row back to original content via INSERT OR REPLACE retry
        dump.seek(0)
        connector.restore_dump(dump)
        assert CharModel.objects.get(id=obj_id).field == "original"

    def test_schema_objects_use_if_not_exists(self):
        """Test that indexes, triggers, and views use IF NOT EXISTS syntax"""
        from io import BytesIO

        # Create a test table, index, trigger, and view
        with connection.cursor() as c:
            c.execute("CREATE TABLE test_schema (id INTEGER PRIMARY KEY, value TEXT)")
            c.execute("CREATE INDEX test_idx ON test_schema(value)")
            c.execute(
                "CREATE TRIGGER test_trigger AFTER INSERT ON test_schema BEGIN UPDATE test_schema SET value = NEW.value || '_triggered' WHERE id = NEW.id; END"
            )
            c.execute("CREATE VIEW test_view AS SELECT * FROM test_schema WHERE value IS NOT NULL")

        connector = SqliteConnector()
        dump_file = BytesIO()
        connector._write_dump(dump_file)

        # Check that the dump contains IF NOT EXISTS for all schema objects
        dump_content = dump_file.getvalue().decode("utf-8")

        assert "CREATE INDEX IF NOT EXISTS" in dump_content, "Indexes should use IF NOT EXISTS"
        assert "CREATE TRIGGER IF NOT EXISTS" in dump_content, "Triggers should use IF NOT EXISTS"
        assert "CREATE VIEW IF NOT EXISTS" in dump_content, "Views should use IF NOT EXISTS"

    def test_restore_warns_about_already_exists_errors(self):
        """Test that restore warns about 'already exists' errors"""
        import warnings
        from io import BytesIO

        # Create dump content that would trigger "already exists" errors - WITHOUT IF NOT EXISTS
        dump_content = """
CREATE TABLE test_exists (id INTEGER PRIMARY KEY);
CREATE INDEX test_exists_idx ON test_exists(id);
CREATE TRIGGER test_exists_trigger AFTER INSERT ON test_exists BEGIN UPDATE test_exists SET id = NEW.id; END;
CREATE VIEW test_exists_view AS SELECT * FROM test_exists;
        """.strip()

        dump_file = BytesIO(dump_content.encode("utf-8"))
        connector = SqliteConnector()

        # First create the schema objects to ensure "already exists" situations
        with connection.cursor() as c:
            c.execute("CREATE TABLE test_exists (id INTEGER PRIMARY KEY)")
            c.execute("CREATE INDEX test_exists_idx ON test_exists(id)")
            c.execute(
                "CREATE TRIGGER test_exists_trigger AFTER INSERT ON test_exists BEGIN UPDATE test_exists SET id = NEW.id; END"
            )
            c.execute("CREATE VIEW test_exists_view AS SELECT * FROM test_exists")

        with warnings.catch_warnings(record=True) as warning_list:
            warnings.simplefilter("always")
            connector.restore_dump(dump_file)

        # Filter warnings from this package
        dbbackup_warnings = [w for w in warning_list if "dbbackup" in str(w.filename)]

        # Should warn about "already exists" errors now that filtering is removed
        assert dbbackup_warnings, "Should have warnings for 'already exists' errors"

        # Verify we get warnings about "already exists"
        already_exists_warnings = [w for w in dbbackup_warnings if "already exists" in str(w.message).lower()]
        assert already_exists_warnings, "Should warn about 'already exists' errors"


@patch("dbbackup.db.sqlite.open", mock_open(read_data=b"foo"), create=True)
class SqliteCPConnectorTest(TestCase):
    def test_create_dump(self):
        connector = SqliteCPConnector()
        dump = connector.create_dump()
        dump_content = dump.read()
        assert dump_content
        assert dump_content == b"foo"

    def test_restore_dump(self):
        connector = SqliteCPConnector()
        dump = connector.create_dump()
        connector.restore_dump(dump)


class SqliteConnectorForeignKeyTest(TransactionTestCase):
    # TransactionTestCase runs outside an atomic block, so these tests cover
    # the autocommit path where foreign keys are actually disabled.
    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "b_parent" ("id" integer PRIMARY KEY)')
            cursor.execute(
                'CREATE TABLE "a_child" ("id" integer PRIMARY KEY, "parent_id" integer REFERENCES "b_parent" ("id"))'
            )
        self.addCleanup(self.drop_tables)

    def populate_and_dump(self):
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO "b_parent" VALUES (1)')
            cursor.execute('INSERT INTO "a_child" VALUES (1, 1)')
        connector = SqliteConnector()
        dump = connector.create_dump()
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM "a_child"')
            cursor.execute('DELETE FROM "b_parent"')
        return connector, dump

    def test_restore_dump_with_child_table_dumped_before_parent(self):
        # Tables are dumped by name: "a_child" comes before "b_parent".
        connector, dump = self.populate_and_dump()
        connector.restore_dump(dump)

        with connection.cursor() as cursor:
            cursor.execute('SELECT "id" FROM "b_parent"')
            assert cursor.fetchall() == [(1,)]
            cursor.execute('SELECT "parent_id" FROM "a_child"')
            assert cursor.fetchall() == [(1,)]
            cursor.execute("PRAGMA foreign_keys")
            assert cursor.fetchone()[0] == 1

    def test_restore_dump_inside_transaction_defers_foreign_keys(self):
        connector, dump = self.populate_and_dump()

        with transaction.atomic():
            connector.restore_dump(dump)

        with connection.cursor() as cursor:
            cursor.execute('SELECT "id" FROM "b_parent"')
            assert cursor.fetchall() == [(1,)]
            cursor.execute('SELECT "parent_id" FROM "a_child"')
            assert cursor.fetchall() == [(1,)]

    def test_restore_dump_inside_transaction_rejects_orphans_at_commit(self):
        connector, dump = self.populate_and_dump()
        lines = [line for line in dump.read().splitlines(keepends=True) if b'INTO "b_parent"' not in line]

        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            with self.assertRaises(IntegrityError), transaction.atomic():
                connector.restore_dump(BytesIO(b"".join(lines)))

    def test_restore_dump_warns_about_invalid_foreign_keys(self):
        connector, dump = self.populate_and_dump()
        # Remove the parent row so the child references a missing parent.
        lines = [line for line in dump.read().splitlines(keepends=True) if b'INTO "b_parent"' not in line]

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            connector.restore_dump(BytesIO(b"".join(lines)))

        assert any("foreign key" in str(warning.message).lower() for warning in caught)
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM "b_parent"')
            assert cursor.fetchone()[0] == 0
            cursor.execute('SELECT "parent_id" FROM "a_child"')
            assert cursor.fetchall() == [(1,)]

    def test_restore_dump_preserves_disabled_foreign_keys(self):
        connector, dump = self.populate_and_dump()
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_keys=OFF")
        self.addCleanup(self.enable_foreign_keys)

        connector.restore_dump(dump)

        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_keys")
            assert cursor.fetchone()[0] == 0
            cursor.execute('SELECT "parent_id" FROM "a_child"')
            assert cursor.fetchall() == [(1,)]

    def enable_foreign_keys(self):
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_keys=ON")

    def drop_tables(self):
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE "a_child"')
            cursor.execute('DROP TABLE "b_parent"')


class SqliteConnectorRegressionTest(TestCase):
    """Regressions for _write_dump schema fidelity."""

    @staticmethod
    def _drop_table(name):
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TABLE IF EXISTS "{name}"')

    @staticmethod
    def _restore_into_fresh_db(dump_sql):
        """Execute a dump against a fresh in-memory database, statement by
        statement, and collect sqlite errors. Returns (fresh_conn, errors)."""
        import sqlite3

        fresh = sqlite3.connect(":memory:")
        errors = []
        buf = ""
        for line in dump_sql.splitlines(keepends=True):
            buf += line
            if sqlite3.complete_statement(buf):
                try:
                    fresh.execute(buf)
                except sqlite3.Error as err:
                    errors.append(f"{err} :: {buf.strip()[:100]}")
                buf = ""
        return fresh, errors

    def test_create_table_ddl_roundtrips_without_mangling(self):
        """-- comments, multiline column clauses and DEFAULT 'CREATE TABLE'
        literals must survive the dump, and CREATE UNIQUE INDEX must gain
        IF NOT EXISTS."""
        with connection.cursor() as cursor:
            cursor.execute(
                """CREATE TABLE t_comment (
    id INTEGER PRIMARY KEY, -- pk comment
    label TEXT DEFAULT 'CREATE TABLE'
)"""
            )
            cursor.execute(
                """CREATE TABLE t_multiline (
    id INTEGER PRIMARY KEY,
    val TEXT
    NOT NULL
)"""
            )
            cursor.execute("CREATE UNIQUE INDEX idx_t_multiline_val ON t_multiline(val)")
            cursor.execute("INSERT INTO t_comment VALUES (1, 'hello')")
            cursor.execute("INSERT INTO t_multiline VALUES (1, 'hi')")

        dump_sql = SqliteConnector().create_dump().read().decode("utf-8")

        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, f"Restore errors from mangled DDL: {errors}"

            tables = {r[0] for r in fresh.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "t_comment" in tables

            label_default = next(col[4] for col in fresh.execute("PRAGMA table_info(t_comment)") if col[1] == "label")
            assert label_default == "'CREATE TABLE'", f"DEFAULT literal corrupted: {label_default!r}"

            val_col = next(col for col in fresh.execute("PRAGMA table_info(t_multiline)") if col[1] == "val")
            assert val_col[2] == "TEXT" and val_col[3] == 1, f"Multiline column corrupted: {val_col!r}"

            assert fresh.execute("SELECT * FROM t_comment").fetchall() == [(1, "hello")]
            assert fresh.execute("SELECT * FROM t_multiline").fetchall() == [(1, "hi")]
        finally:
            fresh.close()

        assert "CREATE UNIQUE INDEX IF NOT EXISTS" in dump_sql

    def test_create_table_ddl_roundtrips_when_newlines_or_comments_separate_tokens(self):
        """Flattening must not glue tokens together when a newline or comment
        is the only whitespace between them."""
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE t_tight (\nid INTEGER--pk comment\nPRIMARY KEY,\nval TEXT/* type comment */NOT NULL\n)"
            )
            cursor.execute("INSERT INTO t_tight VALUES (1, 'hi')")

        dump_sql = SqliteConnector().create_dump().read().decode("utf-8")

        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, f"Restore errors from glued DDL tokens: {errors}"
            val_col = next(col for col in fresh.execute("PRAGMA table_info(t_tight)") if col[1] == "val")
            assert val_col[2] == "TEXT" and val_col[3] == 1, f"Tightly packed column corrupted: {val_col!r}"
            assert fresh.execute("SELECT * FROM t_tight").fetchall() == [(1, "hi")]
        finally:
            fresh.close()

    def test_fts5_virtual_table_roundtrip_preserves_rows_and_integrity(self):
        """Shadow tables must not be dumped, and the virtual table's rowids
        must be preserved so restore neither duplicates rows nor corrupts the
        FTS index."""
        with connection.cursor() as cursor:
            cursor.execute("CREATE VIRTUAL TABLE fts_docs_reg USING fts5(title)")
            self.addCleanup(self._drop_table, "fts_docs_reg")
            cursor.execute("INSERT INTO fts_docs_reg VALUES ('first')")
            cursor.execute("INSERT INTO fts_docs_reg VALUES ('second')")
            cursor.execute("DELETE FROM fts_docs_reg WHERE title = 'first'")
            orig_rows = cursor.execute("SELECT rowid, title FROM fts_docs_reg ORDER BY rowid").fetchall()
        assert orig_rows == [(2, "second")]

        dump_sql = SqliteConnector().create_dump().read().decode("utf-8")
        # Shadow tables must never appear in the dump.
        for shadow in (
            "fts_docs_reg_content",
            "fts_docs_reg_data",
            "fts_docs_reg_idx",
            "fts_docs_reg_docsize",
            "fts_docs_reg_config",
        ):
            assert f'INTO "{shadow}"' not in dump_sql

        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, errors
            restored_rows = fresh.execute("SELECT rowid, title FROM fts_docs_reg ORDER BY rowid").fetchall()
            assert restored_rows == orig_rows
            # Raises DatabaseError when the FTS index is corrupt.
            fresh.execute("INSERT INTO fts_docs_reg(fts_docs_reg) VALUES('integrity-check')")
        finally:
            fresh.close()

    def test_ordinary_table_with_virtual_table_prefix_is_not_skipped_as_shadow(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE VIRTUAL TABLE fts_shadow_reg USING fts5(title)")
            self.addCleanup(self._drop_table, "fts_shadow_reg")
            cursor.execute("CREATE TABLE fts_shadow_reg_archive (id INTEGER PRIMARY KEY, note TEXT)")
            cursor.execute("INSERT INTO fts_shadow_reg VALUES ('indexed')")
            cursor.execute("INSERT INTO fts_shadow_reg_archive VALUES (1, 'kept')")

        dump_sql = SqliteConnector().create_dump().read().decode("utf-8")

        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, errors
            assert fresh.execute("SELECT * FROM fts_shadow_reg_archive").fetchall() == [(1, "kept")]
        finally:
            fresh.close()

    def test_restore_inside_transaction_preserves_cascade_children(self):
        """Inside transaction.atomic() foreign keys cannot be disabled and
        defer_foreign_keys does not suppress ON DELETE CASCADE; dumping
        parents before children must keep restored child rows alive."""
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute('CREATE TABLE "b_parent_reg" (id INTEGER PRIMARY KEY, name TEXT)')
            cursor.execute(
                'CREATE TABLE "a_child_reg" ('
                "  id INTEGER PRIMARY KEY, "
                '  parent_id INTEGER REFERENCES "b_parent_reg"(id) ON DELETE CASCADE'
                ")"
            )
            cursor.execute("INSERT INTO \"b_parent_reg\" VALUES (1, 'orig')")
            cursor.execute('INSERT INTO "a_child_reg" VALUES (10, 1)')

        connector = SqliteConnector()
        dump = connector.create_dump()

        with transaction.atomic():
            connector.restore_dump(dump)

        with connection.cursor() as cursor:
            assert cursor.execute('SELECT * FROM "b_parent_reg"').fetchall() == [(1, "orig")]
            assert cursor.execute('SELECT * FROM "a_child_reg"').fetchall() == [(10, 1)]

    def test_exclude_skips_indexes_and_triggers_of_excluded_tables(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE kept_table_reg (id INTEGER PRIMARY KEY, val TEXT)")
            cursor.execute("CREATE TABLE excluded_table_reg (id INTEGER PRIMARY KEY, val TEXT)")
            cursor.execute("CREATE INDEX idx_excluded_reg_val ON excluded_table_reg(val)")
            cursor.execute("CREATE TRIGGER trg_excluded_reg AFTER INSERT ON excluded_table_reg BEGIN SELECT 1; END")

        connector = SqliteConnector()
        connector.exclude = ["excluded_table_reg"]
        dump_sql = connector.create_dump().read().decode("utf-8")

        assert "excluded_table_reg" not in dump_sql
        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, f"Excluded-table schema objects leaked into dump: {errors}"
            tables = {r[0] for r in fresh.execute("SELECT name FROM sqlite_master")}
            assert "kept_table_reg" in tables
            assert "excluded_table_reg" not in tables
        finally:
            fresh.close()

    def test_exclude_skips_triggers_and_views_referencing_excluded_tables(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE kept_refs_reg (id INTEGER PRIMARY KEY, val TEXT)")
            cursor.execute("CREATE TABLE excluded_refs_reg (id INTEGER PRIMARY KEY, val TEXT)")
            cursor.execute(
                "CREATE TRIGGER trg_kept_refs_reg AFTER INSERT ON kept_refs_reg BEGIN "
                "INSERT INTO excluded_refs_reg(val) VALUES (NEW.val); END"
            )
            cursor.execute("CREATE VIEW view_referencing_excluded_reg AS SELECT * FROM excluded_refs_reg")
            cursor.execute(
                "CREATE VIEW view_with_literal_reg AS SELECT 'excluded_refs_reg' AS note, id FROM kept_refs_reg"
            )
            cursor.execute(
                "CREATE TRIGGER trg_literal_reg AFTER INSERT ON kept_refs_reg BEGIN "
                "-- excluded_refs_reg in a comment\n"
                "SELECT 'excluded_refs_reg'; END"
            )

        connector = SqliteConnector()
        connector.exclude = ["excluded_refs_reg"]
        dump_sql = connector.create_dump().read().decode("utf-8")

        assert "CREATE TRIGGER trg_kept_refs_reg" not in dump_sql
        assert "CREATE VIEW view_referencing_excluded_reg" not in dump_sql
        assert "CREATE VIEW IF NOT EXISTS view_with_literal_reg" in dump_sql
        assert "CREATE TRIGGER IF NOT EXISTS trg_literal_reg" in dump_sql
        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, errors
            names = {r[0] for r in fresh.execute("SELECT name FROM sqlite_master WHERE type IN ('view', 'trigger')")}
            assert "view_with_literal_reg" in names
            assert "trg_literal_reg" in names
            assert "trg_kept_refs_reg" not in names
            assert "view_referencing_excluded_reg" not in names
        finally:
            fresh.close()

    def test_flatten_create_table_preserves_escaped_and_alternative_identifier_quotes(self):
        sql = (
            "CREATE TABLE t (\n"
            "a TEXT DEFAULT 'it''s\nok',\n"
            'b TEXT DEFAULT "co""l\numn",\n'
            "`c``ol\numn` TEXT,\n"
            "[br\nacket] TEXT\n"
            ")"
        )

        flattened = SqliteConnector._flatten_create_table(sql)

        assert "'it''s\nok'" in flattened
        assert '"co""l\numn"' in flattened
        assert "`c``ol\numn`" in flattened
        assert "[br\nacket]" in flattened
        outside_literals = (
            flattened
            .replace("'it''s\nok'", "")
            .replace('"co""l\numn"', "")
            .replace("`c``ol\numn`", "")
            .replace("[br\nacket]", "")
        )
        assert "\n" not in outside_literals

    def test_iter_sql_identifiers_handles_all_quote_styles_and_comments(self):
        sql = (
            "'skip ''quoted'' excluded' "
            '"double""quoted" '
            "`back``tick` "
            "[bracket] "
            "-- comment_excluded\n"
            "/* block_excluded */ "
            "kept"
        )

        assert list(SqliteConnector._iter_sql_identifiers(sql)) == [
            'double"quoted',
            "back`tick",
            "bracket",
            "kept",
        ]

    def test_fts5_virtual_table_with_reserved_and_spaced_columns_roundtrips(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE VIRTUAL TABLE fts_quoted_cols USING fts5("order", "doc title")')
            self.addCleanup(self._drop_table, "fts_quoted_cols")
            cursor.execute("""INSERT INTO fts_quoted_cols(rowid, "order", "doc title") VALUES (1, 'first', 'hello')""")
            cursor.execute("""INSERT INTO fts_quoted_cols(rowid, "order", "doc title") VALUES (5, 'fifth', 'world')""")

        dump_sql = SqliteConnector().create_dump().read().decode("utf-8")

        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, errors
            rows = fresh.execute('SELECT rowid, "order", "doc title" FROM fts_quoted_cols ORDER BY rowid').fetchall()
            assert rows == [(1, "first", "hello"), (5, "fifth", "world")]
        finally:
            fresh.close()

    def test_restore_inside_transaction_preserves_cascade_children_case_insensitive_fk(self):
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute('CREATE TABLE "z_parent_ci" (id INTEGER PRIMARY KEY, name TEXT)')
            cursor.execute(
                'CREATE TABLE "a_child_ci" ('
                "  id INTEGER PRIMARY KEY, "
                "  parent_id INTEGER REFERENCES Z_PARENT_CI(id) ON DELETE CASCADE"
                ")"
            )
            cursor.execute("INSERT INTO \"z_parent_ci\" VALUES (1, 'orig')")
            cursor.execute('INSERT INTO "a_child_ci" VALUES (10, 1)')

        connector = SqliteConnector()
        dump = connector.create_dump()

        with transaction.atomic():
            connector.restore_dump(dump)

        with connection.cursor() as cursor:
            assert cursor.execute('SELECT * FROM "z_parent_ci"').fetchall() == [(1, "orig")]
            assert cursor.execute('SELECT * FROM "a_child_ci"').fetchall() == [(10, 1)]

    def test_references_excluded_table_only_matches_table_positions(self):
        connector = SqliteConnector()
        connector.exclude = ["notes"]

        for sql in (
            'SELECT * FROM "notes"',
            "SELECT * FROM `notes`",
            "SELECT * FROM [notes]",
            "SELECT * FROM orders o, notes n WHERE o.id = n.id",
            "SELECT * FROM orders LEFT JOIN main.notes ON orders.id = notes.order_id",
            "SELECT * FROM (SELECT * FROM notes) sub, orders",
            "CREATE TRIGGER t AFTER INSERT ON orders BEGIN INSERT INTO main.notes(v) VALUES (NEW.v); END",
            "CREATE TRIGGER t AFTER INSERT ON orders BEGIN UPDATE OR IGNORE notes SET v = 'x'; END",
            "CREATE TRIGGER t AFTER INSERT ON orders BEGIN DELETE FROM notes WHERE id = NEW.id; END",
        ):
            assert connector._references_excluded_table(sql), sql

        for sql in (
            "SELECT 'notes'",
            "SELECT 1 -- notes",
            "SELECT 1 /* notes */",
            "CREATE VIEW v_orders AS SELECT id, notes FROM orders",
            "CREATE TRIGGER t AFTER UPDATE OF notes ON orders BEGIN UPDATE orders SET notes = 'ok'; END",
            "CREATE TRIGGER t AFTER UPDATE ON orders BEGIN SELECT NEW.notes FROM orders; END",
        ):
            assert not connector._references_excluded_table(sql), sql

    def test_exclude_keeps_view_and_trigger_with_same_named_column_on_kept_table(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE notes_col_reg (id INTEGER PRIMARY KEY, body TEXT)")
            cursor.execute("CREATE TABLE orders_col_reg (id INTEGER PRIMARY KEY, notes_col_reg TEXT)")
            cursor.execute("CREATE VIEW v_orders_col_reg AS SELECT id, notes_col_reg FROM orders_col_reg")
            cursor.execute(
                "CREATE TRIGGER trg_orders_col_reg AFTER UPDATE OF notes_col_reg ON orders_col_reg BEGIN "
                "UPDATE orders_col_reg SET notes_col_reg = 'synced' WHERE id = NEW.id; END"
            )

        connector = SqliteConnector()
        connector.exclude = ["notes_col_reg"]
        dump_sql = connector.create_dump().read().decode("utf-8")

        assert "CREATE VIEW IF NOT EXISTS v_orders_col_reg" in dump_sql
        assert "CREATE TRIGGER IF NOT EXISTS trg_orders_col_reg" in dump_sql
        fresh, errors = self._restore_into_fresh_db(dump_sql)
        try:
            assert not errors, errors
            names = {r[0] for r in fresh.execute("SELECT name FROM sqlite_master WHERE type IN ('view', 'trigger')")}
            assert "v_orders_col_reg" in names
            assert "trg_orders_col_reg" in names
        finally:
            fresh.close()

    def test_references_excluded_table_ignores_literals_and_comments_for_all_quote_styles(self):
        connector = SqliteConnector()
        connector.exclude = ["excluded_tbl"]

        for sql in (
            'SELECT * FROM "excluded_tbl"',
            "SELECT * FROM `excluded_tbl`",
            "SELECT * FROM [excluded_tbl]",
        ):
            assert connector._references_excluded_table(sql), sql
        for sql in (
            "SELECT 'excluded_tbl'",
            "SELECT 1 -- excluded_tbl",
            "SELECT 1 /* excluded_tbl */",
        ):
            assert not connector._references_excluded_table(sql), sql

    def test_shadow_tables_returns_none_when_pragma_is_unsupported(self):
        cursor = Mock()
        cursor.execute.side_effect = OperationalError("no such pragma: table_list")

        assert SqliteConnector._shadow_tables(cursor) is None

    def test_dump_falls_back_when_table_list_pragma_is_unavailable(self):
        with patch.object(SqliteConnector, "_shadow_tables", return_value=None):
            dump = SqliteConnector().create_dump().read()
        assert dump


class SqliteBackupConnectorTest(TransactionTestCase):
    def test_create_dump(self):
        connector = SqliteBackupConnector()
        dump = connector.create_dump()
        dump_content = dump.read()
        assert dump_content
        assert dump_content.startswith(b"SQLite format 3")

    def test_restore_dump(self):
        connector = SqliteBackupConnector()
        dump = connector.create_dump()
        connector.restore_dump(dump)

    def set_journal_mode(self, mode):
        with connection.cursor() as cursor:
            cursor.execute(f"PRAGMA journal_mode={mode}")

    def test_restore_dump_in_wal_mode(self):
        self.set_journal_mode("wal")
        self.addCleanup(self.set_journal_mode, "delete")
        CharModel.objects.create(field="kept")
        connector = SqliteBackupConnector()
        dump = connector.create_dump()
        CharModel.objects.all().delete()
        CharModel.objects.create(field="added after backup")

        connector.restore_dump(dump)

        assert list(CharModel.objects.values_list("field", flat=True)) == ["kept"]

    def test_restore_dump_in_atomic_block_raises(self):
        connector = SqliteBackupConnector()
        dump = connector.create_dump()

        with self.assertRaises(RestoreError), transaction.atomic():
            connector.restore_dump(dump)

    def test_restore_dump_with_invalid_dump_raises(self):
        connector = SqliteBackupConnector()

        with self.assertRaises(RestoreError):
            connector.restore_dump(BytesIO(b"not a database"))

    def test_restore_dump_with_empty_dump_raises_and_keeps_database(self):
        """A 0-byte dump (truncated download) must raise RestoreError instead
        of silently wiping the database: sqlite3 treats an empty file as a
        valid empty database."""
        connector = SqliteBackupConnector()
        CharModel.objects.create(field="important_production_row")

        with self.assertRaises(RestoreError):
            connector.restore_dump(BytesIO(b""))

        assert CharModel.objects.count() == 1

    def test_restore_dump_with_open_write_transaction_raises(self):
        connector = SqliteBackupConnector()
        dump = connector.create_dump()

        with connection.cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(RestoreError):
                connector.restore_dump(dump)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("ROLLBACK")


class SqliteConnectionHandlingTest(TestCase):
    """Test connection handling edge cases"""

    def test_sqlite_connector_restore_dump_with_unusable_connection(self):
        """Test restore_dump when connection is not usable"""
        from io import BytesIO
        from unittest.mock import MagicMock

        from dbbackup.db.sqlite import SqliteConnector

        connector = SqliteConnector()

        # Mock the connection to be unusable
        mock_connection = MagicMock()
        mock_connection.is_usable.return_value = False
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (1,)
        mock_connection.cursor.return_value = mock_cursor
        mock_connection.disable_constraint_checking.return_value = True
        connector.connection = mock_connection

        # Create a simple dump
        dump = BytesIO(b"SELECT 1;\n")

        # Call restore_dump which should reconnect
        connector.restore_dump(dump)

        # Verify connection.connect() was called
        mock_connection.connect.assert_called_once()

    def test_sqlite_backup_connector_create_dump_with_unusable_connection(self):
        """Test SqliteBackupConnector create_dump when connection is not usable"""
        from unittest.mock import Mock

        from dbbackup.db.sqlite import SqliteBackupConnector

        connector = SqliteBackupConnector()

        # Mock the connection to be unusable
        mock_connection = Mock()
        mock_connection.is_usable.return_value = False
        connector.connection = mock_connection

        # Call create_dump which should reconnect
        # This will call the _write_dump method which is a pass
        connector.create_dump()

        # Verify connection.connect() was called
        mock_connection.connect.assert_called_once()
