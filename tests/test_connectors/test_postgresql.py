from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

from django.db import DatabaseError
from django.test import TestCase

from dbbackup.db.base import _split_command
from dbbackup.db.exceptions import CommandConnectorError
from dbbackup.db.postgresql import (
    PgDumpBinaryConnector,
    PgDumpConnector,
    PgDumpGisConnector,
    _identity_prelude_file,
    _identity_prelude_from_sql,
    _identity_prelude_from_text_dump,
    parse_postgres_settings,
)


def _positionals(argv):
    """Return the positional arguments of *argv*, skipping flag values."""
    positionals = []
    index = 1
    while index < len(argv):
        if argv[index] in ("--set", "-f", "-t", "--file"):
            index += 2
            continue
        if argv[index].startswith("-"):
            index += 1
            continue
        positionals.append(argv[index])
        index += 1
    return positionals


@patch(
    "dbbackup.db.postgresql.PgDumpConnector.run_command",
    return_value=(BytesIO(b"foo"), BytesIO()),
)
class PgDumpConnectorTest(TestCase):
    def setUp(self):
        self.connector = PgDumpConnector()
        self.connector.settings["ENGINE"] = "django.db.backends.postgresql"
        self.connector.settings["NAME"] = "dbname"
        self.connector.settings["HOST"] = "hostname"

    def test_user_uses_special_characters(self, mock_dump_cmd):
        self.connector.settings["USER"] = "@"
        self.connector.create_dump()
        assert "postgresql://%40@hostname/dbname" in mock_dump_cmd.call_args[0][0]

    def test_create_dump(self, mock_dump_cmd):
        dump = self.connector.create_dump()
        # Test dump
        dump_content = dump.read()
        assert dump_content
        assert dump_content == b"foo"
        # Test cmd
        assert mock_dump_cmd.called

    def test_create_dump_without_host(self, mock_dump_cmd):
        # this is allowed now: https://github.com/Archmonger/django-dbbackup/issues/520
        self.connector.settings.pop("HOST", None)
        self.connector.create_dump()

    def test_password_but_no_user(self, mock_dump_cmd):
        self.connector.settings.pop("USER", None)
        self.connector.settings["PASSWORD"] = "hello"
        self.connector.create_dump()
        assert "postgresql://hostname/dbname" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_host(self, mock_dump_cmd):
        # With
        self.connector.settings["HOST"] = "foo"
        self.connector.create_dump()
        assert "postgresql://foo/dbname" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_port(self, mock_dump_cmd):
        # Without
        self.connector.settings.pop("PORT", None)
        self.connector.create_dump()
        assert "postgresql://hostname/dbname" in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.settings["PORT"] = 42
        self.connector.create_dump()
        assert "postgresql://hostname:42/dbname" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_options(self, mock_dump_cmd):
        self.connector.dump_options = "--no-owner --no-privileges"
        self.connector.create_dump()
        assert " --no-owner --no-privileges" in mock_dump_cmd.call_args[0][0]

        self.connector.dump_options = ["--inserts", "--column-inserts"]
        self.connector.create_dump()
        assert " --inserts --column-inserts" in mock_dump_cmd.call_args[0][0]

    def test_restore_dump_options_placed_before_database_name(self, mock_run_command):
        self.connector.restore_options = ["--echo-errors", "--quiet"]
        self.connector.restore_dump(BytesIO(b"SELECT 1;"))
        cmd = mock_run_command.call_args[0][0]
        assert " --echo-errors --quiet" in cmd
        assert "--dbname=postgresql://hostname/dbname" in cmd
        assert not cmd.rstrip().endswith(" dbname")

    def test_create_dump_user(self, mock_dump_cmd):
        # Without
        self.connector.settings.pop("USER", None)
        self.connector.create_dump()
        assert "postgresql://hostname/dbname" in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.settings["USER"] = "foo"
        self.connector.create_dump()
        assert "postgresql://foo@hostname/dbname" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_exclude(self, mock_dump_cmd):
        # Without
        self.connector.create_dump()
        assert " --exclude-table-data=" not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.exclude = ("foo",)
        self.connector.create_dump()
        assert " --exclude-table-data=foo" in mock_dump_cmd.call_args[0][0]
        # With several
        self.connector.exclude = ("foo", "bar")
        self.connector.create_dump()
        assert " --exclude-table-data=foo" in mock_dump_cmd.call_args[0][0]
        assert " --exclude-table-data=bar" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_quotes_schemas_and_exclude(self, mock_dump_cmd):
        """Regression #08: schemas and exclude values with spaces or quotes
        survive the shell-style command splitting as single arguments."""
        self.connector.schemas = ["my schema"]
        self.connector.exclude = ["o'reilly", "my table"]
        self.connector.create_dump()
        argv = _split_command(mock_dump_cmd.call_args[0][0])
        assert "my schema" in argv
        assert "--exclude-table-data=o'reilly" in argv
        assert "--exclude-table-data=my table" in argv

    def test_create_dump_if_exists_requires_clean(self, mock_dump_cmd):
        """Regression #02: pg_dump rejects --if-exists without --clean."""
        # Without drop, --if-exists must not be emitted
        self.connector.drop = False
        self.connector.create_dump()
        command = mock_dump_cmd.call_args[0][0]
        assert " --clean" not in command
        assert " --if-exists" not in command

        # With drop, --clean and --if-exists travel together
        self.connector.drop = True
        self.connector.create_dump()
        command = mock_dump_cmd.call_args[0][0]
        assert " --clean" in command
        assert " --if-exists" in command

        # An explicit if_exists=False removes --if-exists even with --clean
        self.connector.if_exists = False
        self.connector.create_dump()
        command = mock_dump_cmd.call_args[0][0]
        assert " --clean" in command
        assert " --if-exists" not in command

    def test_create_dump_drop(self, mock_dump_cmd):
        # Without
        self.connector.drop = False
        self.connector.create_dump()
        assert " --clean" not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.drop = True
        self.connector.create_dump()
        assert " --clean" in mock_dump_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.postgresql.PgDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump(self, mock_dump_cmd, mock_restore_cmd):
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        # Test cmd
        assert mock_restore_cmd.called

    @patch(
        "dbbackup.db.postgresql.PgDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_user(self, mock_dump_cmd, mock_restore_cmd):
        dump = self.connector.create_dump()
        # Without
        self.connector.settings.pop("USER", None)
        self.connector.restore_dump(dump)

        assert "postgresql://hostname/dbname" in mock_restore_cmd.call_args[0][0]

        assert " --username=" not in mock_restore_cmd.call_args[0][0]
        # With
        self.connector.settings["USER"] = "foo"
        self.connector.restore_dump(dump)
        assert "postgresql://foo@hostname/dbname" in mock_restore_cmd.call_args[0][0]

    def test_create_dump_schema(self, mock_dump_cmd):
        # Without
        self.connector.create_dump()
        assert " -n " not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.schemas = ["public"]
        self.connector.create_dump()
        assert " -n public" in mock_dump_cmd.call_args[0][0]
        # With several
        self.connector.schemas = ["public", "foo"]
        self.connector.create_dump()
        assert " -n public" in mock_dump_cmd.call_args[0][0]
        assert " -n foo" in mock_dump_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.postgresql.PgDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_schema(self, mock_dump_cmd, mock_restore_cmd):
        # Regression #04: psql has no schema filter (its -n is --no-readline,
        # which takes no argument), so the restore command never carries -n;
        # the schema selection happens at dump time.
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert " -n " not in mock_restore_cmd.call_args[0][0]
        # With
        self.connector.schemas = ["public"]
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert " -n " not in mock_restore_cmd.call_args[0][0]
        # With several
        self.connector.schemas = ["public", "foo"]
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert " -n " not in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.postgresql.PgDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_has_no_positional_dbname(self, mock_dump_cmd, mock_restore_cmd):
        """Regression #03: psql consumes a leftover positional NAME as the
        login username when the --dbname= URI carries no user. The database
        name already travels in the URI, so no positional may be repeated."""
        self.connector.settings["USER"] = ""
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        argv = _split_command(mock_restore_cmd.call_args[0][0])
        assert any(arg.startswith("--dbname=postgresql://") for arg in argv)
        assert _positionals(argv) == []

    @patch(
        "dbbackup.db.postgresql.PgDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_without_name_setting(self, mock_dump_cmd, mock_restore_cmd):
        """Regression #03: a service-only configuration without a NAME setting
        must not raise KeyError."""
        self.connector.settings.pop("NAME", None)
        self.connector.settings["USER"] = ""
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        argv = _split_command(mock_restore_cmd.call_args[0][0])
        assert _positionals(argv) == []

    def test_create_dump_password_excluded(self, mock_dump_cmd):
        self.connector.settings["PASSWORD"] = "secret"
        self.connector.create_dump()
        assert "secret" not in mock_dump_cmd.call_args[0][0]

    def test_restore_dump_password_excluded(self, mock_dump_cmd):
        self.connector.settings["PASSWORD"] = "secret"
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert "secret" not in mock_dump_cmd.call_args[0][0]

    def test_create_dump_ssl_options(self, mock_dump_cmd):
        """Test the SSL options reach pg_dump through the environment, not the command line"""
        self.connector.settings["OPTIONS"] = {"sslmode": "verify-full", "sslcert": "/tmp/foo bar/cert.crt"}
        self.connector.create_dump()
        command = mock_dump_cmd.call_args[0][0]
        env = mock_dump_cmd.call_args[1]["env"]
        assert "?" not in command
        assert "sslmode" not in command
        assert "PGSSLMODE" not in command
        assert env["PGSSLMODE"] == "verify-full"
        assert env["PGSSLCERT"] == "/tmp/foo bar/cert.crt"

    def test_restore_dump_ssl_options(self, mock_dump_cmd):
        """Test the SSL options reach psql through the environment"""
        self.connector.settings["OPTIONS"] = {"sslmode": "verify-full", "sslrootcert": "/tmp/foo bar/ca.crt"}
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        command = mock_dump_cmd.call_args[0][0]
        env = mock_dump_cmd.call_args[1]["env"]
        assert "?" not in command
        assert env["PGSSLMODE"] == "verify-full"
        assert env["PGSSLROOTCERT"] == "/tmp/foo bar/ca.crt"

    def test_ssl_options_precedence_over_dump_env(self, mock_dump_cmd):
        """Test an option takes precedence over the same variable set in DUMP_ENV"""
        self.connector.dump_env = {"PGSSLMODE": "require"}
        self.connector.settings["OPTIONS"] = {"sslmode": "verify-full"}
        self.connector.create_dump()
        assert mock_dump_cmd.call_args[1]["env"]["PGSSLMODE"] == "verify-full"

    def test_dump_env_without_options(self, mock_dump_cmd):
        """Test DUMP_ENV keeps applying when no option is configured"""
        self.connector.dump_env = {"PGSSLMODE": "require"}
        self.connector.create_dump()
        assert mock_dump_cmd.call_args[1]["env"]["PGSSLMODE"] == "require"


@patch(
    "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
    return_value=(BytesIO(b"foo"), BytesIO()),
)
class PgDumpBinaryConnectorTest(TestCase):
    def setUp(self):
        self.connector = PgDumpBinaryConnector()
        self.connector.settings["HOST"] = "hostname"
        self.connector.settings["ENGINE"] = "django.db.backends.postgresql"
        self.connector.settings["NAME"] = "dbname"

    def test_create_dump(self, mock_dump_cmd):
        dump = self.connector.create_dump()
        # Test dump
        dump_content = dump.read()
        assert dump_content
        assert dump_content == b"foo"
        # Test cmd
        assert mock_dump_cmd.called
        assert "--format=custom" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_exclude(self, mock_dump_cmd):
        # Without
        self.connector.create_dump()
        assert " --exclude-table-data=" not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.exclude = ("foo",)
        self.connector.create_dump()
        assert " --exclude-table-data=foo" in mock_dump_cmd.call_args[0][0]
        # With several
        self.connector.exclude = ("foo", "bar")
        self.connector.create_dump()
        assert " --exclude-table-data=foo" in mock_dump_cmd.call_args[0][0]
        assert " --exclude-table-data=bar" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_drop(self, mock_dump_cmd):
        # Without
        self.connector.drop = False
        self.connector.create_dump()
        assert " --clean" not in mock_dump_cmd.call_args[0][0]
        # Binary drop at restore level
        self.connector.drop = True
        self.connector.create_dump()
        assert " --clean" not in mock_dump_cmd.call_args[0][0]

    def test_create_dump_if_exists(self, mock_run_command):
        dump = self.connector.create_dump()

        # Regression #02: pg_restore rejects --if-exists without --clean, so
        # --if-exists must not be emitted when drop=False (dbrestore --no-drop).
        self.connector.drop = False
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert " --clean" not in cmd_args
        assert " --if-exists" not in cmd_args

        # With drop and if_exists both enabled, the flags travel together.
        self.connector.drop = True
        self.connector.if_exists = True
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert " --clean" in cmd_args
        assert " --if-exists" in cmd_args

        # Disabling if_exists explicitly should remove the flag even with --clean
        self.connector.if_exists = False
        self.connector.drop = True
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert " --clean" in cmd_args
        assert " --if-exists" not in cmd_args

    def test_if_exists_requires_clean(self, mock_run_command):
        """Regression #02: --if-exists is only emitted together with --clean.

        pg_dump and pg_restore abort with "option --if-exists requires option
        -c/--clean", so an explicit if_exists=False must be honored even when
        drop=True adds --clean.
        """
        dump = self.connector.create_dump()

        # When drop=True and if_exists=True, --clean and --if-exists travel together
        self.connector.drop = True
        self.connector.if_exists = True
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert " --clean" in cmd_args
        assert " --if-exists" in cmd_args

        # An explicit if_exists=False removes --if-exists even with --clean
        self.connector.if_exists = False
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert " --clean" in cmd_args
        assert " --if-exists" not in cmd_args

        # When drop=False and if_exists=False, --if-exists should not be added
        self.connector.drop = False
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert " --clean" not in cmd_args
        assert " --if-exists" not in cmd_args

    def test_pg_options(self, mock_run_command):
        dump = self.connector.create_dump()
        self.connector.pg_options = "--foo"
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert "--foo" in cmd_args

    def test_dump_options(self, mock_run_command):
        self.connector.dump_options = ["--no-owner", "--no-privileges"]
        self.connector.create_dump()
        cmd_args = mock_run_command.call_args[0][0]
        assert " --no-owner --no-privileges" in cmd_args

    def test_restore_options(self, mock_run_command):
        dump = self.connector.create_dump()
        self.connector.restore_options = ["--no-owner", "--no-privileges"]
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert "--no-owner --no-privileges" in cmd_args
        assert cmd_args.index("--no-owner") < cmd_args.index("--dbname=")

    def test_restore_dump_quotes_pg_options_list(self, mock_run_command):
        """Regression #08: list pg_options items are each quoted, so a value
        with spaces survives the shell-style command splitting as one token."""
        dump = self.connector.create_dump()
        self.connector.pg_options = ["--table", "my table"]
        self.connector.restore_dump(dump)
        argv = _split_command(mock_run_command.call_args[0][0])
        assert "--table" in argv
        assert "my table" in argv

    def test_restore_prefix(self, mock_run_command):
        dump = self.connector.create_dump()
        self.connector.restore_prefix = "foo"
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert cmd_args.startswith("foo ")

    def test_restore_suffix(self, mock_run_command):
        dump = self.connector.create_dump()
        self.connector.restore_suffix = "foo"
        self.connector.restore_dump(dump)
        cmd_args = mock_run_command.call_args[0][0]
        assert cmd_args.endswith(" foo")

    @patch(
        "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump(self, mock_dump_cmd, mock_restore_cmd):
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        # Test cmd
        assert mock_restore_cmd.called

    def test_create_dump_schema(self, mock_dump_cmd):
        # Without
        self.connector.create_dump()
        assert " -n " not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.schemas = ["public"]
        self.connector.create_dump()
        assert " -n public" in mock_dump_cmd.call_args[0][0]
        # With several
        self.connector.schemas = ["public", "foo"]
        self.connector.create_dump()
        assert " -n public" in mock_dump_cmd.call_args[0][0]
        assert " -n foo" in mock_dump_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_schema(self, mock_dump_cmd, mock_restore_cmd):
        # Without
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert " -n " not in mock_restore_cmd.call_args[0][0]
        # With
        self.connector.schemas = ["public"]
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert " -n public" in mock_restore_cmd.call_args[0][0]
        # With several
        self.connector.schemas = ["public", "foo"]
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert " -n public" in mock_restore_cmd.call_args[0][0]
        assert " -n foo" in mock_restore_cmd.call_args[0][0]

    def test_create_dump_password_excluded(self, mock_dump_cmd):
        self.connector.settings["PASSWORD"] = "secret"
        self.connector.create_dump()
        assert "secret" not in mock_dump_cmd.call_args[0][0]

    def test_restore_dump_password_excluded(self, mock_dump_cmd):
        self.connector.settings["PASSWORD"] = "secret"
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        assert "secret" not in mock_dump_cmd.call_args[0][0]

    def test_restore_dump_quotes_unix_socket_host(self, mock_run_command):
        self.connector.settings["HOST"] = "/run/postgresql"
        self.connector.settings["PORT"] = 5432
        self.connector.settings["USER"] = "example"

        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)

        assert "--dbname=postgresql://example@%2Frun%2Fpostgresql:5432/dbname" in mock_run_command.call_args[0][0]

    def test_restore_dump_ssl_options(self, mock_run_command):
        """Test the SSL options reach pg_restore through the environment"""
        self.connector.settings["OPTIONS"] = {
            "sslmode": "verify-full",
            "sslcert": "C:\\Program Files\\pg\\cert.crt",
        }
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        command = mock_run_command.call_args[0][0]
        env = mock_run_command.call_args[1]["env"]
        assert "?" not in command
        assert "Program" not in command
        assert env["PGSSLMODE"] == "verify-full"
        assert env["PGSSLCERT"] == "C:\\Program Files\\pg\\cert.crt"

    def test_restore_dump_uses_restore_env(self, mock_run_command):
        """Test pg_restore gets RESTORE_ENV and not DUMP_ENV"""
        self.connector.dump_env = {"PGSSLMODE": "require", "FROM_DUMP": "yes"}
        self.connector.restore_env = {"PGSSLMODE": "disable", "FROM_RESTORE": "yes"}
        dump = self.connector.create_dump()
        self.connector.restore_dump(dump)
        env = mock_run_command.call_args[1]["env"]
        assert env["FROM_RESTORE"] == "yes"
        assert env["PGSSLMODE"] == "disable"
        assert "FROM_DUMP" not in env

    def test_create_dump_still_uses_dump_env(self, mock_run_command):
        """Test pg_dump keeps getting DUMP_ENV and not RESTORE_ENV"""
        self.connector.dump_env = {"FROM_DUMP": "yes"}
        self.connector.restore_env = {"FROM_RESTORE": "yes"}
        self.connector.create_dump()
        env = mock_run_command.call_args[1]["env"]
        assert env["FROM_DUMP"] == "yes"
        assert "FROM_RESTORE" not in env


class IdentityColumnRestoreTest(TestCase):
    """Restore a serial-backed dump over tables which use identity columns."""

    def setUp(self):
        self.connector = PgDumpConnector()
        self.connector.settings["ENGINE"] = "django.db.backends.postgresql"
        self.connector.settings["NAME"] = "dbname"
        self.connector.settings["HOST"] = "hostname"

    def _binary_connector(self):
        connector = PgDumpBinaryConnector()
        connector.settings.update(
            {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": "dbname",
                "HOST": "hostname",
            }
        )
        return connector

    def test_identity_prelude_from_sql(self):
        sql = (
            b"ALTER TABLE IF EXISTS ONLY public.t DROP CONSTRAINT IF EXISTS t_pkey;\n"
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
            b'ALTER TABLE IF EXISTS public."Weird Table" ALTER COLUMN "Weird Column" DROP DEFAULT;\n'
            b"DROP SEQUENCE IF EXISTS public.t_id_seq;\n"
        )
        assert _identity_prelude_from_sql(sql) == (
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
            b'ALTER TABLE IF EXISTS public."Weird Table" ALTER COLUMN "Weird Column" DROP IDENTITY IF EXISTS;\n'
        )

    def test_identity_prelude_from_text_dump_stops_at_create(self):
        dump = BytesIO(
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
            b"CREATE TABLE public.t (id bigint NOT NULL);\n"
            b"ALTER TABLE IF EXISTS public.other ALTER COLUMN id DROP DEFAULT;\n"
        )
        assert _identity_prelude_from_text_dump(dump) == (
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        )

    def test_identity_prelude_rejects_injected_semicolon_comment(self):
        for payload in (
            b"ALTER TABLE public.x ALTER COLUMN id; SELECT 1; -- DROP DEFAULT;\n",
            b"ALTER TABLE IF EXISTS public.no_such_table ALTER COLUMN id DROP DEFAULT; SELECT 1; -- DROP DEFAULT;\n",
        ):
            with self.subTest(payload=payload):
                assert _identity_prelude_from_sql(payload) == b""
                assert _identity_prelude_from_text_dump(BytesIO(payload)) == b""

    def test_identity_prelude_ignores_multiline_quoted_identifiers(self):
        sql = b'DROP TABLE IF EXISTS public."t\nALTER TABLE public.x ALTER COLUMN id DROP DEFAULT;\n";\n'
        assert _identity_prelude_from_sql(sql) == b""
        assert _identity_prelude_from_text_dump(BytesIO(sql)) == b""

    def test_identity_prelude_ignores_block_comments(self):
        sql = (
            b"/*\n"
            b"ALTER TABLE public.x ALTER COLUMN id DROP DEFAULT;\n"
            b"/* nested */\n"
            b"*/\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP DEFAULT;\n"
        )
        expected = b"ALTER TABLE public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        assert _identity_prelude_from_sql(sql) == expected
        assert _identity_prelude_from_text_dump(BytesIO(sql)) == expected

    def test_identity_prelude_ignores_dollar_quoted_bodies(self):
        sql = (
            b"SELECT $body$\n"
            b"ALTER TABLE public.x ALTER COLUMN id DROP DEFAULT;\n"
            b"$body$;\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP DEFAULT;\n"
        )
        expected = b"ALTER TABLE public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        assert _identity_prelude_from_sql(sql) == expected
        assert _identity_prelude_from_text_dump(BytesIO(sql)) == expected

        sql = (
            b"ALTER TABLE public.t$body$ ALTER COLUMN id DROP DEFAULT;\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP DEFAULT;\n"
        )
        expected = (
            b"ALTER TABLE public.t$body$ ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        )
        assert _identity_prelude_from_sql(sql) == expected
        assert _identity_prelude_from_text_dump(BytesIO(sql)) == expected

    def test_identity_prelude_ignores_multiline_single_quoted_strings(self):
        sql = (
            b"SELECT E'foo \\' ;\n"
            b"ALTER TABLE public.x ALTER COLUMN id DROP DEFAULT;\n"
            b"';\n"
        )
        assert _identity_prelude_from_sql(sql) == b""
        assert _identity_prelude_from_text_dump(BytesIO(sql)) == b""

    def test_identity_prelude_stops_at_create_copy_or_insert(self):
        for statement in (
            b"CREATE TABLE public.t (id bigint);\n",
            b"COPY public.t FROM stdin;\n",
            b"INSERT INTO public.t VALUES (1);\n",
        ):
            sql = (
                b"ALTER TABLE public.t ALTER COLUMN id DROP DEFAULT;\n"
                + statement
                + b"ALTER TABLE public.other ALTER COLUMN id DROP DEFAULT;\n"
            )
            expected = b"ALTER TABLE public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
            with self.subTest(statement=statement):
                assert _identity_prelude_from_sql(sql) == expected
                assert _identity_prelude_from_text_dump(BytesIO(sql)) == expected

    def test_identity_prelude_accepts_only_expected_alter_table_forms(self):
        sql = (
            b"ALTER TABLE IF EXISTS ONLY public.t ALTER COLUMN id DROP DEFAULT;\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP DEFAULT; -- trailing comment\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP DEFAULT;\n"
        )
        expected = (
            b"ALTER TABLE IF EXISTS ONLY public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
            b"ALTER TABLE public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        )
        assert _identity_prelude_from_sql(sql) == expected
        assert _identity_prelude_from_text_dump(BytesIO(sql)) == expected

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpConnector.run_command")
    def test_restore_text_dump_over_identity_columns(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        self.connector._target_has_identity_columns = Mock(return_value=True)
        dump = BytesIO(
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
            b"CREATE TABLE public.t (id bigint NOT NULL);\n"
        )

        self.connector.restore_dump(dump)

        assert mock_prelude_file.call_args[0][0] == (
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        )
        command = mock_run_command.call_args[0][0]
        # Regression #03: the database name travels in the --dbname= URI only.
        assert "-f /tmp/prelude.sql -f -" in command
        assert " dbname" not in command
        assert mock_run_command.call_args[1]["stdin"] is dump

    @patch("dbbackup.db.postgresql.PgDumpConnector.run_command")
    def test_restore_text_dump_without_identity_columns_uses_standard_command(
        self, mock_run_command
    ):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        self.connector._target_has_identity_columns = Mock(return_value=False)
        dump = BytesIO(
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
        )

        self.connector.restore_dump(dump)

        command = mock_run_command.call_args[0][0]
        assert "-f " not in command
        # Regression #03: no positional database name; the URI carries it.
        assert "--dbname=postgresql://hostname/dbname" in command
        assert " dbname" not in command

    @patch("dbbackup.db.postgresql.PgDumpConnector.run_command")
    def test_restore_text_dump_ignores_malicious_identifier_in_clean_section(
        self, mock_run_command
    ):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        self.connector._target_has_identity_columns = Mock(return_value=True)
        self.connector.drop = False
        dump = BytesIO(
            b'DROP TABLE IF EXISTS public."t\n'
            b"ALTER TABLE public.x ALTER COLUMN id; SELECT 1; -- DROP DEFAULT;\n"
            b'";\nCREATE TABLE public.t (id bigint);\n'
        )

        self.connector.restore_dump(dump)

        command = mock_run_command.call_args[0][0]
        assert "-f " not in command
        # Regression #03: no positional database name; the URI carries it.
        assert "--dbname=postgresql://hostname/dbname" in command
        assert " dbname" not in command

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpConnector.run_command")
    def test_restore_text_dump_over_identity_columns_without_drop(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        self.connector._target_has_identity_columns = Mock(return_value=True)
        self.connector.drop = False
        dump = BytesIO(
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
            b"CREATE TABLE public.t (id bigint NOT NULL);\n"
        )

        self.connector.restore_dump(dump)

        command = mock_run_command.call_args[0][0]
        # Regression #03: the database name travels in the --dbname= URI only.
        assert "-f /tmp/prelude.sql -f -" in command
        assert " dbname" not in command

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpConnector.run_command")
    def test_restore_text_dump_over_identity_columns_without_single_transaction(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        self.connector._target_has_identity_columns = Mock(return_value=True)
        self.connector.single_transaction = False
        dump = BytesIO(
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
        )

        self.connector.restore_dump(dump)

        command = mock_run_command.call_args[0][0]
        # Regression #03: the database name travels in the --dbname= URI only.
        assert "-f /tmp/prelude.sql -f -" in command
        assert " dbname" not in command
        assert "--single-transaction" not in command

    def test_build_pg_restore_sql_cmd_without_drop(self):
        connector = self._binary_connector()
        connector.pg_options = ["--no-owner"]
        connector.schemas = ["public", "my schema"]
        connector.drop = False
        connector.if_exists = False

        command = connector._build_pg_restore_sql_cmd(pre_data=True)

        assert "--no-owner" in command
        assert "-f -" in command
        assert "--clean" not in command
        assert "--if-exists" not in command
        assert "-n public" in command
        assert "-n 'my schema'" in command
        assert "--section=pre-data" in command

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_over_identity_columns_with_prefix_and_suffix(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(
                    b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
                ),
                BytesIO(),
            ),
            (BytesIO(b"CREATE TABLE public.t (id bigint NOT NULL);\n"), BytesIO()),
            (BytesIO(), BytesIO()),
        ]
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.restore_prefix = "sudo"
        connector.restore_suffix = "--quiet"
        connector.single_transaction = False
        dump = BytesIO(b"archive")

        with self.assertLogs("dbbackup.command", level="WARNING") as logs:
            connector.restore_dump(dump)

        pre_data_cmd = mock_run_command.call_args_list[0][0][0]
        assert pre_data_cmd.startswith("sudo pg_restore ")
        assert pre_data_cmd.endswith(" --quiet")
        full_sql_cmd = mock_run_command.call_args_list[1][0][0]
        assert full_sql_cmd.startswith("sudo pg_restore ")
        assert full_sql_cmd.endswith(" --quiet")
        psql_cmd = mock_run_command.call_args_list[2][0][0]
        assert psql_cmd.startswith("sudo psql ")
        assert "--quiet" not in psql_cmd
        assert "--single-transaction" not in psql_cmd
        assert "without a single transaction" in logs.output[0]

    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_falls_back_when_sql_generation_fails(
        self, mock_run_command
    ):
        mock_run_command.side_effect = [
            CommandConnectorError("pg_restore failed"),
            (BytesIO(), BytesIO()),
        ]
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        dump = BytesIO(b"archive")

        with self.assertLogs("dbbackup.command", level="WARNING"):
            connector.restore_dump(dump)

        assert mock_run_command.call_count == 2
        assert "pg_restore" in mock_run_command.call_args_list[1][0][0]

    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_falls_back_when_full_sql_generation_fails(
        self, mock_run_command
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(
                    b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
                ),
                BytesIO(),
            ),
            CommandConnectorError("pg_restore failed"),
            (BytesIO(), BytesIO()),
        ]
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        dump = BytesIO(b"archive")

        with self.assertLogs("dbbackup.command", level="WARNING"):
            connector.restore_dump(dump)

        assert mock_run_command.call_count == 3
        assert "pg_restore" in mock_run_command.call_args_list[2][0][0]

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_over_identity_columns(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(
                    b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
                ),
                BytesIO(),
            ),
            (BytesIO(b"CREATE TABLE public.t (id bigint NOT NULL);\n"), BytesIO()),
            (BytesIO(), BytesIO()),
        ]
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        pre_data_cmd = mock_run_command.call_args_list[0][0][0]
        assert "--section=pre-data" in pre_data_cmd
        assert "-f -" in pre_data_cmd
        assert "--clean" in pre_data_cmd
        assert "--if-exists" in pre_data_cmd

        full_sql_cmd = mock_run_command.call_args_list[1][0][0]
        assert "--section=pre-data" not in full_sql_cmd
        assert "-f -" in full_sql_cmd

        psql_cmd = mock_run_command.call_args_list[2][0][0]
        assert psql_cmd.startswith("psql ")
        assert "-f /tmp/prelude.sql -f -" in psql_cmd
        assert "--set ON_ERROR_STOP=on" in psql_cmd
        assert "--single-transaction" in psql_cmd
        assert mock_run_command.call_args_list[2][1]["stdin"].read() == (
            b"CREATE TABLE public.t (id bigint NOT NULL);\n"
        )

    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_without_serial_columns_uses_standard_command(
        self, mock_run_command
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(
                    b"CREATE TABLE public.t (id bigint GENERATED BY DEFAULT AS IDENTITY);\n"
                ),
                BytesIO(),
            ),
            (BytesIO(), BytesIO()),
        ]
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        assert mock_run_command.call_count == 2
        assert "--section=pre-data" in mock_run_command.call_args_list[0][0][0]
        assert "--section=pre-data" not in mock_run_command.call_args_list[1][0][0]

    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_skips_identity_path_for_jobs(self, mock_run_command):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.pg_options = "--jobs=2"
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        assert mock_run_command.call_count == 1
        assert "--jobs=2" in mock_run_command.call_args[0][0]

    def test_identity_prelude_from_text_dump_without_create(self):
        dump = BytesIO(
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
            b"DROP SEQUENCE IF EXISTS public.t_id_seq;\n"
        )
        assert _identity_prelude_from_text_dump(dump) == (
            b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP IDENTITY IF EXISTS;\n"
        )

    def test_identity_prelude_file_is_written_and_removed(self):
        with _identity_prelude_file(b"SELECT 1;\n") as path:
            assert Path(path).read_bytes() == b"SELECT 1;\n"
        assert not Path(path).exists()

    def test_target_has_identity_columns_true(self):
        cursor = Mock()
        cursor.__enter__ = Mock(return_value=cursor)
        cursor.__exit__ = Mock(return_value=False)
        cursor.fetchone.return_value = (True,)
        self.connector.connection = Mock(
            vendor="postgresql", cursor=Mock(return_value=cursor)
        )
        assert self.connector._target_has_identity_columns() is True

    def test_target_has_identity_columns_false_when_query_fails(self):
        cursor = Mock()
        cursor.__enter__ = Mock(return_value=cursor)
        cursor.__exit__ = Mock(return_value=False)
        cursor.execute.side_effect = DatabaseError("connection lost")
        self.connector.connection = Mock(
            vendor="postgresql", cursor=Mock(return_value=cursor)
        )
        with self.assertLogs("dbbackup.command", level="WARNING"):
            assert self.connector._target_has_identity_columns() is False

    def test_target_has_identity_columns_false_for_non_postgres(self):
        assert self.connector._target_has_identity_columns() is False

    def test_pg_options_allow_sql_generation(self):
        connector = PgDumpBinaryConnector()
        for options in (
            "-j 2",
            "--jobs=2",
            "-d dbname",
            "--dbname=dbname",
            "-j2",
            "-dname",
            "-f file",
            "--file=file",
            "--role role",
            "--role=role",
            "-f/tmp/file",
        ):
            connector.pg_options = options
            assert connector._pg_options_allow_sql_generation() is False
        for options in (None, "", "--no-owner", "-n public"):
            connector.pg_options = options
            assert connector._pg_options_allow_sql_generation() is True

    def test_pg_options_select_pre_data(self):
        connector = self._binary_connector()
        for options in (
            None,
            "",
            "--no-owner",
            "--section=pre-data",
            "--section pre-data",
            "--section=pre-data --section=data",
        ):
            connector.pg_options = options
            assert connector._pg_options_select_pre_data() is True
        for options in (
            "--data-only",
            "-a",
            "--section=data",
            "--section=post-data",
            "--section data",
        ):
            connector.pg_options = options
            assert connector._pg_options_select_pre_data() is False

    def test_pg_options_single_transaction(self):
        connector = self._binary_connector()
        for options in ("-1", "--single-transaction", "--no-owner --single-transaction"):
            connector.pg_options = options
            assert connector._pg_options_single_transaction() is True
        for options in (None, "", "--no-owner"):
            connector.pg_options = options
            assert connector._pg_options_single_transaction() is False

    def test_build_pg_restore_sql_cmd_strips_single_transaction(self):
        connector = self._binary_connector()
        connector.pg_options = ["--single-transaction", "--no-owner"]

        command = connector._build_pg_restore_sql_cmd()

        assert "--single-transaction" not in command
        assert "--no-owner" in command

    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_skips_identity_path_for_data_section(
        self, mock_run_command
    ):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.pg_options = "--section=data"
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        assert mock_run_command.call_count == 1
        assert "--section=data" in mock_run_command.call_args[0][0]

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_honors_pg_options_single_transaction(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(
                    b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"
                ),
                BytesIO(),
            ),
            (BytesIO(b"CREATE TABLE public.t (id bigint NOT NULL);\n"), BytesIO()),
            (BytesIO(), BytesIO()),
        ]
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.pg_options = "--single-transaction"
        connector.single_transaction = False
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        for call in mock_run_command.call_args_list[:2]:
            assert "--single-transaction" not in call[0][0]
        assert "--single-transaction" in mock_run_command.call_args_list[2][0][0]

    def test_restore_suffix_allow_sql_generation(self):
        connector = self._binary_connector()
        for suffix in (
            "-j 2",
            "--jobs=2",
            "-d dbname",
            "--dbname=dbname",
            "-j2",
            "-dname",
            "-f file",
            "--file=file",
            "--role role",
            "--role=role",
            "-f/tmp/file",
        ):
            connector.restore_suffix = suffix
            assert connector._pg_options_allow_sql_generation() is False
        for suffix in ("", "--no-owner", "--quiet"):
            connector.restore_suffix = suffix
            assert connector._pg_options_allow_sql_generation() is True

    def test_restore_suffix_select_pre_data(self):
        connector = self._binary_connector()
        for suffix in ("", "--no-owner", "--section=pre-data", "--section=pre-data --section=data"):
            connector.restore_suffix = suffix
            assert connector._pg_options_select_pre_data() is True
        for suffix in ("--data-only", "-a", "--section=data", "--section=post-data", "--section data"):
            connector.restore_suffix = suffix
            assert connector._pg_options_select_pre_data() is False

    def test_restore_suffix_single_transaction(self):
        connector = self._binary_connector()
        for suffix in ("-1", "--single-transaction", "--no-owner --single-transaction"):
            connector.restore_suffix = suffix
            assert connector._pg_options_single_transaction() is True
        for suffix in ("", "--no-owner"):
            connector.restore_suffix = suffix
            assert connector._pg_options_single_transaction() is False

    def test_build_pg_restore_sql_cmd_strips_single_transaction_from_restore_suffix(self):
        connector = self._binary_connector()
        connector.restore_suffix = "--single-transaction --no-owner"

        command = connector._build_pg_restore_sql_cmd()

        assert "--single-transaction" not in command
        assert "--no-owner" in command

    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_skips_identity_path_for_restore_suffix_role(self, mock_run_command):
        mock_run_command.return_value = (BytesIO(), BytesIO())
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.restore_suffix = "--role=app_user"
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        assert mock_run_command.call_count == 1
        assert "--role=app_user" in mock_run_command.call_args[0][0]

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_honors_restore_suffix_single_transaction(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"),
                BytesIO(),
            ),
            (BytesIO(b"CREATE TABLE public.t (id bigint NOT NULL);\n"), BytesIO()),
            (BytesIO(), BytesIO()),
        ]
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.restore_suffix = "--single-transaction --no-owner"
        connector.single_transaction = False
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        for call in mock_run_command.call_args_list[:2]:
            assert "--single-transaction" not in call[0][0]
            assert "--no-owner" in call[0][0]
        assert "--single-transaction" in mock_run_command.call_args_list[2][0][0]

    def test_restore_options_identity_helpers(self):
        connector = self._binary_connector()
        for options in ("--jobs=2", ["-j", "4"], "--role=app_user", "-f /tmp/out.sql", "--dbname=other"):
            connector.restore_options = options
            assert connector._pg_options_allow_sql_generation() is False
        connector.restore_options = ["--no-owner", "--no-privileges"]
        assert connector._pg_options_allow_sql_generation() is True

        connector.restore_options = "--data-only"
        assert connector._pg_options_select_pre_data() is False
        connector.restore_options = ["--section=post-data"]
        assert connector._pg_options_select_pre_data() is False
        connector.restore_options = ["--section=pre-data"]
        assert connector._pg_options_select_pre_data() is True

        connector.restore_options = ["--single-transaction", "--no-owner"]
        assert connector._pg_options_single_transaction() is True
        sql_cmd = connector._build_pg_restore_sql_cmd()
        assert "--single-transaction" not in sql_cmd
        assert "--no-owner" in sql_cmd

    @patch("dbbackup.db.postgresql._identity_prelude_file")
    @patch("dbbackup.db.postgresql.PgDumpBinaryConnector.run_command")
    def test_restore_binary_dump_honors_restore_options_single_transaction(
        self, mock_run_command, mock_prelude_file
    ):
        mock_run_command.side_effect = [
            (
                BytesIO(b"ALTER TABLE IF EXISTS public.t ALTER COLUMN id DROP DEFAULT;\n"),
                BytesIO(),
            ),
            (BytesIO(b"CREATE TABLE public.t (id bigint NOT NULL);\n"), BytesIO()),
            (BytesIO(), BytesIO()),
        ]
        mock_prelude_file.return_value.__enter__.return_value = "/tmp/prelude.sql"
        connector = self._binary_connector()
        connector._target_has_identity_columns = Mock(return_value=True)
        connector.restore_options = ["--single-transaction", "--no-owner"]
        connector.single_transaction = False
        dump = BytesIO(b"archive")

        connector.restore_dump(dump)

        for call in mock_run_command.call_args_list[:2]:
            assert "--single-transaction" not in call[0][0]
            assert "--no-owner" in call[0][0]
        assert "--single-transaction" in mock_run_command.call_args_list[2][0][0]


@patch(
    "dbbackup.db.postgresql.PgDumpGisConnector.run_command",
    return_value=(BytesIO(b"foo"), BytesIO()),
)
class PgDumpGisConnectorTest(TestCase):
    def setUp(self):
        self.connector = PgDumpGisConnector()
        self.connector.settings["HOST"] = "hostname"

    @patch(
        "dbbackup.db.postgresql.PgDumpGisConnector.run_command",
        return_value=(BytesIO(b"foo"), BytesIO()),
    )
    def test_restore_dump(self, mock_dump_cmd, mock_restore_cmd):
        dump = self.connector.create_dump()
        # Without ADMINUSER
        self.connector.settings.pop("ADMIN_USER", None)
        self.connector.restore_dump(dump)
        assert mock_restore_cmd.called
        # With
        self.connector.settings["ADMIN_USER"] = "foo"
        self.connector.restore_dump(dump)
        assert mock_restore_cmd.called

    def test_enable_postgis(self, mock_dump_cmd):
        self.connector.settings["ADMIN_USER"] = "foo"
        self.connector._enable_postgis()
        assert '"CREATE EXTENSION IF NOT EXISTS postgis;"' in mock_dump_cmd.call_args[0][0]
        assert "--username=foo" in mock_dump_cmd.call_args[0][0]

    def test_enable_postgis_targets_settings_name(self, mock_dump_cmd):
        """Regression #01: without --dbname psql connects to the database
        named after the ADMIN_USER role, so PostGIS would be enabled in the
        wrong database. The target NAME must be passed explicitly."""
        self.connector.settings["ADMIN_USER"] = "postgres"
        self.connector.settings["NAME"] = "target_gis_db"
        self.connector._enable_postgis()
        argv = _split_command(mock_dump_cmd.call_args[0][0])
        assert "--dbname=target_gis_db" in argv

    def test_enable_postgis_without_name(self, mock_dump_cmd):
        """Regression #01: without a NAME setting no --dbname is invented."""
        self.connector.settings["ADMIN_USER"] = "postgres"
        self.connector.settings.pop("NAME", None)
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        assert "--dbname=" not in command

    def test_enable_postgis_strips_ipv6_brackets(self, mock_dump_cmd):
        """Regression #07: the URI brackets around an IPv6 host are URI-only
        syntax; psql --host wants the bare address."""
        self.connector.settings["ADMIN_USER"] = "postgres"
        self.connector.settings["HOST"] = "[2001:db8::1234]"
        self.connector._enable_postgis()
        argv = _split_command(mock_dump_cmd.call_args[0][0])
        assert "--host=2001:db8::1234" in argv

    def test_enable_postgis_host(self, mock_dump_cmd):
        self.connector.settings["ADMIN_USER"] = "foo"
        # Without
        self.connector.settings.pop("HOST", None)
        self.connector._enable_postgis()
        assert " --host=" not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.settings["HOST"] = "foo"
        self.connector._enable_postgis()
        assert " --host=foo" in mock_dump_cmd.call_args[0][0]

    def test_enable_postgis_port(self, mock_dump_cmd):
        self.connector.settings["ADMIN_USER"] = "foo"
        # Without
        self.connector.settings.pop("PORT", None)
        self.connector._enable_postgis()
        assert " --port=" not in mock_dump_cmd.call_args[0][0]
        # With
        self.connector.settings["PORT"] = 42
        self.connector._enable_postgis()
        assert " --port=42" in mock_dump_cmd.call_args[0][0]

    def test_enable_postgis_special_characters(self, mock_dump_cmd):
        """Test that special characters in GIS connector parameters are properly escaped"""
        # Test admin user with special characters
        self.connector.settings["ADMIN_USER"] = "admin user"  # Space
        self.connector.settings["HOST"] = "localhost"
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        assert "'admin user'" in command  # Should be quoted

        # Test host with special characters
        self.connector.settings["ADMIN_USER"] = "admin"
        self.connector.settings["HOST"] = "host@domain.com"  # @ symbol
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        assert "host@domain.com" in command  # @ in hostname is safe, no quotes needed

        # Test admin user with quotes
        self.connector.settings["ADMIN_USER"] = "admin'user"  # Single quote
        self.connector.settings["HOST"] = "localhost"
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        # Should escape the single quote properly
        assert "'admin'\"'\"'user'" in command

    def test_enable_postgis_ssl_options(self, mock_dump_cmd):
        """Test the administrative connection uses the same TLS settings as the restore"""
        self.connector.settings["ADMIN_USER"] = "foo"
        self.connector.settings["OPTIONS"] = {
            "sslmode": "verify-full",
            "sslrootcert": "/tmp/foo bar/ca.crt",
            "sslcert": "C:\\Program Files\\pg\\admin.crt",
            "sslkey": "/tmp/foo bar/admin.key",
        }
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        env = mock_dump_cmd.call_args[1]["env"]
        assert "?" not in command
        assert "verify-full" not in command
        assert env["PGSSLMODE"] == "verify-full"
        assert env["PGSSLROOTCERT"] == "/tmp/foo bar/ca.crt"
        assert env["PGSSLCERT"] == "C:\\Program Files\\pg\\admin.crt"
        assert env["PGSSLKEY"] == "/tmp/foo bar/admin.key"

    def test_enable_postgis_restore_env(self, mock_dump_cmd):
        """Test RESTORE_ENV applies to the administrative connection, options winning"""
        self.connector.settings["ADMIN_USER"] = "foo"
        self.connector.restore_env = {"PGSSLMODE": "require", "PGSSLCERT": "/tmp/restore.crt"}
        self.connector.settings["OPTIONS"] = {"sslcert": "/tmp/option.crt"}
        self.connector._enable_postgis()
        env = mock_dump_cmd.call_args[1]["env"]
        assert env["PGSSLMODE"] == "require"
        assert env["PGSSLCERT"] == "/tmp/option.crt"

    def test_enable_postgis_ignores_user_password(self, mock_dump_cmd):
        """Test the administrator connection does not reuse the database password"""
        self.connector.settings["ADMIN_USER"] = "foo"
        self.connector.settings["PASSWORD"] = "userpass"
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        env = mock_dump_cmd.call_args[1]["env"]
        assert "userpass" not in command
        assert "PGPASSWORD" not in env
        assert "--no-password" in command

    def test_enable_postgis_admin_password(self, mock_dump_cmd):
        """Test ADMIN_PASSWORD is used for the administrative connection"""
        self.connector.settings["ADMIN_USER"] = "foo"
        self.connector.settings["ADMIN_PASSWORD"] = "secret"
        self.connector._enable_postgis()
        command = mock_dump_cmd.call_args[0][0]
        env = mock_dump_cmd.call_args[1]["env"]
        assert "secret" not in command
        assert env["PGPASSWORD"] == "secret"
        assert "--no-password" in command


@patch(
    "dbbackup.db.base.Popen",
    **{
        "return_value.wait.return_value": True,
        "return_value.poll.return_value": False,
    },
)
class PgDumpConnectorRunCommandTest(TestCase):
    def test_run_command(self, mock_popen):
        connector = PgDumpConnector()
        connector.settings["HOST"] = "hostname"
        connector.create_dump()
        assert mock_popen.call_args[0][0][0] == "pg_dump"

    def test_run_command_with_password(self, mock_popen):
        connector = PgDumpConnector()
        connector.settings["HOST"] = "hostname"
        connector.settings["PASSWORD"] = "foo"
        connector.create_dump()
        assert mock_popen.call_args[0][0][0] == "pg_dump"
        assert "foo" not in " ".join(mock_popen.call_args[0][0])
        assert mock_popen.call_args[1]["env"]["PGPASSWORD"] == "foo"

    def test_run_command_with_password_and_other(self, mock_popen):
        connector = PgDumpConnector(env={"foo": "bar"})
        connector.settings["HOST"] = "hostname"
        connector.settings["PASSWORD"] = "foo"
        connector.create_dump()
        assert mock_popen.call_args[0][0][0] == "pg_dump"
        assert "foo" in mock_popen.call_args[1]["env"]
        assert mock_popen.call_args[1]["env"]["foo"] == "bar"
        assert "foo" not in " ".join(mock_popen.call_args[0][0])
        assert mock_popen.call_args[1]["env"]["PGPASSWORD"] == "foo"


class CreatePostgresDbNameAndEnvTest(TestCase):
    """Test the parse_postgres_settings helper function"""

    def test_function_with_normal_parameters(self):
        """Test function with normal parameters"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "PASSWORD": "testpass",
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@localhost:5432/testdb"
        assert env == {"PGPASSWORD": "testpass"}

    def test_function_with_special_characters(self):
        """Test function with special characters in user and password"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "user@domain.com",  # Email-style username
            "PASSWORD": "my'pass\"word",  # Password with quotes
        }

        cmd_part, env = parse_postgres_settings(connector)

        # User should be URL-encoded in the connection string
        assert "user%40domain.com" in cmd_part
        # Password should be in environment variable unchanged
        assert env["PGPASSWORD"] == "my'pass\"word"
        # Password should not appear in URL
        assert "my'pass" not in cmd_part

    def test_function_url_quotes_unix_socket_host(self):
        """Test function URL-quotes unix socket hosts in the connection string"""
        connector = Mock()
        connector.settings = {
            "HOST": "/run/postgresql",
            "PORT": 5432,
            "NAME": "inventree",
            "USER": "inventree",
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://inventree@%2Frun%2Fpostgresql:5432/inventree"
        assert env == {}

    def test_function_preserves_ipv6_host(self):
        """Test function preserves valid IPv6 host syntax in the URI hostspec"""
        connector = Mock()
        connector.settings = {
            "HOST": "[2001:db8::1234]",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@[2001:db8::1234]:5432/testdb"
        assert env == {}

    def test_function_brackets_bare_ipv6_host(self):
        """Regression #07: a bare IPv6 HOST (as Django/psycopg carry it) is
        bracketed in the URI hostspec, keeping host and port parseable."""
        connector = Mock()
        connector.settings = {
            "HOST": "2001:db8::1234",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@[2001:db8::1234]:5432/testdb"
        parsed = urlsplit(cmd_part.split("=", 1)[1])
        assert parsed.hostname == "2001:db8::1234"
        assert parsed.port == 5432
        assert env == {}
        # The bracketed host survives the shell-style splitting as one token.
        assert _split_command(f"pg_dump {cmd_part}") == ["pg_dump", cmd_part]

    def test_function_percent_encodes_dbname(self):
        """Regression #05: NAME is percent-encoded into the libpq URI so
        URI-reserved characters cannot corrupt it."""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "my db?#100%",
            "USER": "testuser",
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@localhost:5432/my%20db%3F%23100%25"
        parsed = urlsplit(cmd_part.split("=", 1)[1])
        assert unquote(parsed.path) == "/my db?#100%"
        assert parsed.query == ""
        assert parsed.fragment == ""
        assert env == {}
        # The encoded name survives the shell-style splitting as one argument
        assert len(_split_command(f"pg_dump {cmd_part}")) == 2

    def test_function_dbname_with_quote_survives_shell_split(self):
        """Regression #05: a quote in NAME must not crash the command splitting."""
        connector = Mock()
        connector.settings = {"HOST": "localhost", "NAME": "o'db", "USER": "u"}

        cmd_part, _ = parse_postgres_settings(connector)

        assert _split_command(f"pg_dump {cmd_part}") == [
            "pg_dump",
            "--dbname=postgresql://u@localhost/o%27db",
        ]

    def test_function_encodes_slash_in_user(self):
        """Regression #06: a '/' in USER must not terminate the URI authority
        section (libpq would otherwise read host='corp' and lose the user)."""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "corp/alice",
        }

        cmd_part, _ = parse_postgres_settings(connector)

        parsed = urlsplit(cmd_part.split("=", 1)[1])
        assert parsed.hostname == "localhost"
        assert parsed.username == "corp%2Falice"
        assert parsed.path == "/testdb"

    def test_function_defaults_none_host_to_localhost(self):
        """Test function defaults an unset HOST value to localhost"""
        connector = Mock()
        connector.settings = {"HOST": None, "PORT": 5432, "NAME": "testdb"}

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://localhost:5432/testdb"
        assert env == {}

    def test_function_without_user_or_password(self):
        """Test function without user or password"""
        connector = Mock()
        connector.settings = {"HOST": "localhost", "PORT": 5432, "NAME": "testdb"}

        cmd, env = parse_postgres_settings(connector)

        # No user means no @ in the URL
        assert cmd == "--dbname=postgresql://localhost:5432/testdb"
        # No password means empty environment
        assert env == {}

    def test_function_with_empty_password(self):
        """Test function with empty password"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "PASSWORD": "",  # Empty password
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert "testuser@localhost" in cmd_part
        # Empty password should not create PGPASSWORD env var
        assert env == {}

        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "PASSWORD": None,  # "no password" case
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert "testuser@localhost" in cmd_part
        # "None" password should not create PGPASSWORD env var, but should add --no-password flag
        assert env == {}
        assert "--no-password" in cmd_part

    def test_function_with_client_certificate_authentication(self):
        """Test client certificate authentication is passed through the environment"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "PASSWORD": "",
            "OPTIONS": {
                "sslcert": "/tmp/foo/bar/cert.crt",
                "sslkey": "/tmp/foo/bar/cert.key",
                "sslrootcert": "/tmp/foo/bar/ca.crt",
                "sslmode": "verify-full",
            },
        }

        cmd_part, env = parse_postgres_settings(connector)

        # No query string: libpq expands "%XX" triplets only, anything else
        # would reach the command line tools corrupted.
        assert cmd_part == "--dbname=postgresql://testuser@localhost:5432/testdb"
        assert env == {
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/tmp/foo/bar/ca.crt",
            "PGSSLCERT": "/tmp/foo/bar/cert.crt",
            "PGSSLKEY": "/tmp/foo/bar/cert.key",
        }

    def test_function_with_paths_needing_no_encoding(self):
        """Test certificate paths are transmitted verbatim, whatever they contain"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "OPTIONS": {
                "sslcert": "C:\\Program Files\\pg\\cert.crt",
                "sslkey": "/home/user/my certs/client.key",
                "sslrootcert": "/home/user/100% sure/ca.pem",
                "sslmode": "verify-full",
            },
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert "?" not in cmd_part
        assert env == {
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/home/user/100% sure/ca.pem",
            "PGSSLCERT": "C:\\Program Files\\pg\\cert.crt",
            "PGSSLKEY": "/home/user/my certs/client.key",
        }

    def test_function_with_pathlib_option_values(self):
        """Test pathlib values are accepted and stringified"""
        # Relative paths, as libpq resolves certificate paths against the working
        # directory, with a space which has to survive untouched.
        cert = Path("my certs") / "cert.crt"
        ca = Path("my certs") / "ca.crt"
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "NAME": "testdb",
            "USER": "testuser",
            "OPTIONS": {
                "sslcert": cert,
                "sslrootcert": ca,
                "sslmode": Path("verify-full"),
            },
        }

        _cmd_part, env = parse_postgres_settings(connector)

        # The expectation comes from the paths themselves: str() renders the
        # separator of the platform running the backup, "\" on Windows.
        assert env == {
            "PGSSLCERT": str(cert),
            "PGSSLROOTCERT": str(ca),
            "PGSSLMODE": "verify-full",
        }
        # An environment accepts strings only, a Path would be passed over as is
        # by subprocess and rejected by any quoting.
        assert all(isinstance(value, str) for value in env.values())
        assert " " in env["PGSSLCERT"]

    def test_function_with_password_file_and_service(self):
        """Test the other options Django forwards to its own command line tools"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "OPTIONS": {
                "passfile": "/home/user/.pgpass",
                "service": "my_service",
            },
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@localhost:5432/testdb"
        assert env == {"PGPASSFILE": "/home/user/.pgpass", "PGSERVICE": "my_service"}

    def test_function_with_partial_ssl_options(self):
        """Test a single option is forwarded on its own, and empty values are ignored"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "OPTIONS": {"sslmode": "require"},
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@localhost:5432/testdb"
        assert env == {"PGSSLMODE": "require"}

        connector.settings["OPTIONS"] = {"sslmode": "require", "sslcert": "", "sslkey": None}

        _cmd_part, env = parse_postgres_settings(connector)

        assert env == {"PGSSLMODE": "require"}

    def test_function_ignores_unsupported_options(self):
        """Test options which do not affect the command line tools are not forwarded"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "OPTIONS": {
                "application_name": "dbbackup",
                "connect_timeout": 10,
                "options": "-c statement_timeout=0",
                "ssl": True,
            },
        }

        _cmd_part, env = parse_postgres_settings(connector)

        assert env == {}

    def test_function_without_options(self):
        """Test a missing or unset OPTIONS setting produces no extra environment"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
        }

        _cmd_part, env = parse_postgres_settings(connector)

        assert env == {}

        connector.settings["OPTIONS"] = None

        _cmd_part, env = parse_postgres_settings(connector)

        assert env == {}

    def test_function_keeps_password_with_ssl_options(self):
        """Test the password and the options end up together in the environment"""
        connector = Mock()
        connector.settings = {
            "HOST": "localhost",
            "PORT": 5432,
            "NAME": "testdb",
            "USER": "testuser",
            "PASSWORD": "testpass",
            "OPTIONS": {"sslmode": "verify-full", "sslrootcert": "/tmp/foo/bar/ca.crt"},
        }

        cmd_part, env = parse_postgres_settings(connector)

        assert cmd_part == "--dbname=postgresql://testuser@localhost:5432/testdb"
        assert env == {
            "PGPASSWORD": "testpass",
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/tmp/foo/bar/ca.crt",
        }
