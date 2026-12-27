from io import BytesIO
from shlex import split
from unittest.mock import patch

from django.test import TestCase

from dbbackup.db.mysql import MysqlDumpConnector


@patch(
    "dbbackup.db.mysql.MysqlDumpConnector.run_command",
    return_value=(BytesIO(b"foo"), BytesIO()),
)
class MysqlDumpConnectorTest(TestCase):
    def test_create_dump(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()
        # Test dump
        dump_content = dump.read()
        assert dump_content
        assert dump_content == b"foo"
        # Test cmd
        assert mock_dump_cmd.called

    def test_create_dump_host(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        # Without
        connector.settings.pop("HOST", None)
        connector.create_dump()
        assert " --host=" not in mock_dump_cmd.call_args[0][0]
        # With
        connector.settings["HOST"] = "foo"
        connector.create_dump()
        assert " --host=foo" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_host_with_space(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        connector.settings["HOST"] = "foo bar"
        connector.create_dump()
        args = split(mock_dump_cmd.call_args.args[0])
        assert "--host=foo bar" in args

    def test_create_dump_unix_socket(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        connector.settings["HOST"] = "/var/run/mysql custom/mysql.sock"
        connector.settings["PORT"] = 3306
        connector.create_dump()

        args = split(mock_dump_cmd.call_args.args[0])
        assert "--socket=/var/run/mysql custom/mysql.sock" in args
        assert not any(arg.startswith(("--host=", "--port=")) for arg in args)

    def test_create_dump_port(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        # Without
        connector.settings.pop("PORT", None)
        connector.create_dump()
        assert " --port=" not in mock_dump_cmd.call_args[0][0]
        # With
        connector.settings["PORT"] = 42
        connector.create_dump()
        assert " --port=42" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_user(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        # Without
        connector.settings.pop("USER", None)
        connector.create_dump()
        assert " --user=" not in mock_dump_cmd.call_args[0][0]
        # With
        connector.settings["USER"] = "foo"
        connector.create_dump()
        assert " --user=foo" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_password(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        # Without
        connector.settings.pop("PASSWORD", None)
        connector.create_dump()
        assert " --password=" not in mock_dump_cmd.call_args[0][0]
        # With
        connector.settings["PASSWORD"] = "foo"
        connector.create_dump()
        assert " --password=foo" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_password_with_special_chars(self, mock_dump_cmd):
        connector = MysqlDumpConnector()

        # Test password with spaces
        connector.settings["PASSWORD"] = "password with spaces"
        connector.create_dump()
        cmd = mock_dump_cmd.call_args[0][0]
        # Should be properly escaped with quotes
        assert " --password='password with spaces'" in cmd

        # Test password with special characters that could break shells
        connector.settings["PASSWORD"] = "pass!@#$%^&*()"
        connector.create_dump()
        cmd = mock_dump_cmd.call_args[0][0]
        # Should be properly escaped - exact format depends on shlex.quote()
        assert " --password='pass!@#$%^&*()'" in cmd

        # Test password with quotes - this is the trickiest case
        connector.settings["PASSWORD"] = "pass'word\"test"
        connector.create_dump()
        cmd = mock_dump_cmd.call_args[0][0]
        # Should be properly escaped
        assert " --password='pass'\"'\"'word\"test'" in cmd

    def test_create_dump_exclude(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        connector.settings["NAME"] = "db"
        # Without
        connector.create_dump()
        assert " --ignore-table=" not in mock_dump_cmd.call_args[0][0]
        # With
        connector.exclude = ("foo",)
        connector.create_dump()
        assert " --ignore-table=db.foo" in mock_dump_cmd.call_args[0][0]
        # With several
        connector.exclude = ("foo", "bar")
        connector.create_dump()
        assert " --ignore-table=db.foo" in mock_dump_cmd.call_args[0][0]
        assert " --ignore-table=db.bar" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_quotes_name_user_and_exclude(self, mock_dump_cmd):
        """NAME, USER and --ignore-table values must reach mysqldump as single
        arguments: a space must not split them and an embedded option must not
        be injected."""
        connector = MysqlDumpConnector()
        connector.settings["NAME"] = "my db"
        connector.settings["USER"] = "admin --skip-ssl"
        connector.exclude = ("my table",)
        connector.create_dump()

        args = split(mock_dump_cmd.call_args[0][0])
        assert "my db" in args, f'NAME "my db" was split: {args}'
        assert "--skip-ssl" not in args, f"USER injected option: {args}"
        assert "--ignore-table=my db.my table" in args, f"excluded table split: {args}"

    def test_create_dump_user_with_apostrophe_does_not_crash(self, mock_dump_cmd):
        """A legal MySQL username containing an apostrophe must not raise
        ValueError while building/splitting the command."""
        connector = MysqlDumpConnector()
        connector.settings["NAME"] = "db"
        connector.settings["USER"] = "o'connor"
        connector.create_dump()

        args = split(mock_dump_cmd.call_args[0][0])  # must not raise
        assert "--user=o'connor" in args

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_quotes_name_and_user(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        connector.settings["NAME"] = "my db"
        connector.settings["USER"] = "admin --skip-ssl"
        connector.restore_dump(BytesIO(b"dump"))

        args = split(mock_restore_cmd.call_args[0][0])
        assert "my db" in args
        assert "--skip-ssl" not in args

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()
        connector.restore_dump(dump)
        # Test cmd
        assert mock_restore_cmd.called

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_host(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.settings.pop("HOST", None)
        connector.restore_dump(dump)
        assert " --host=foo" not in mock_restore_cmd.call_args[0][0]
        # With
        connector.settings["HOST"] = "foo"
        connector.restore_dump(dump)
        assert " --host=foo" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_unix_socket(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        connector.settings["HOST"] = "/var/run/mysql custom/mysql.sock"
        connector.settings["PORT"] = 3306
        connector.restore_dump(BytesIO())

        args = split(mock_restore_cmd.call_args.args[0])
        assert "--socket=/var/run/mysql custom/mysql.sock" in args
        assert not any(arg.startswith(("--host=", "--port=")) for arg in args)

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_port(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.settings.pop("PORT", None)
        connector.restore_dump(dump)
        assert " --port=" not in mock_restore_cmd.call_args[0][0]
        # With
        connector.settings["PORT"] = 42
        connector.restore_dump(dump)
        assert " --port=42" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_user(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.settings.pop("USER", None)
        connector.restore_dump(dump)
        assert " --user=" not in mock_restore_cmd.call_args[0][0]
        # With
        connector.settings["USER"] = "foo"
        connector.restore_dump(dump)
        assert " --user=foo" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_password(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.settings.pop("PASSWORD", None)
        connector.restore_dump(dump)
        assert " --password=" not in mock_restore_cmd.call_args[0][0]
        # With
        connector.settings["PASSWORD"] = "foo"
        connector.restore_dump(dump)
        assert " --password=foo" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_password_with_special_chars(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        dump = connector.create_dump()

        # Test password with spaces
        connector.settings["PASSWORD"] = "password with spaces"
        connector.restore_dump(dump)
        cmd = mock_restore_cmd.call_args[0][0]
        assert " --password='password with spaces'" in cmd

        # Test password with special characters
        connector.settings["PASSWORD"] = "pass!@#$%^&*()"
        connector.restore_dump(dump)
        cmd = mock_restore_cmd.call_args[0][0]
        # Should be properly escaped
        assert " --password='pass!@#$%^&*()'" in cmd

        # Test password with quotes
        connector.settings["PASSWORD"] = "pass'word\"test"
        connector.restore_dump(dump)
        cmd = mock_restore_cmd.call_args[0][0]
        # Should be properly escaped
        assert " --password='pass'\"'\"'word\"test'" in cmd

    def test_create_dump_options_placed_before_database_name(self, mock_dump_cmd):
        connector = MysqlDumpConnector()
        connector.settings["NAME"] = "mydb"

        connector.dump_options = "--single-transaction --no-tablespaces"
        connector.create_dump()
        args = split(mock_dump_cmd.call_args[0][0])
        assert args[-1] == "mydb"
        assert "--single-transaction" in args
        assert "--no-tablespaces" in args
        assert args.index("--single-transaction") < args.index("mydb")

        connector.dump_options = ["--routines", "--triggers"]
        connector.create_dump()
        args = split(mock_dump_cmd.call_args[0][0])
        assert args[-1] == "mydb"
        assert args.index("--routines") < args.index("mydb")
        assert args.index("--triggers") < args.index("mydb")

    @patch(
        "dbbackup.db.mysql.MysqlDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_options_placed_before_database_name(self, mock_dump_cmd, mock_restore_cmd):
        connector = MysqlDumpConnector()
        connector.settings["NAME"] = "mydb"

        connector.restore_options = "--skip-ssl --force"
        connector.restore_dump(BytesIO())
        args = split(mock_restore_cmd.call_args[0][0])
        assert args[-1] == "mydb"
        assert args.index("--skip-ssl") < args.index("mydb")
        assert args.index("--force") < args.index("mydb")

        connector.restore_options = ["--max_allowed_packet=64M"]
        connector.restore_dump(BytesIO())
        args = split(mock_restore_cmd.call_args[0][0])
        assert args[-1] == "mydb"
        assert args.index("--max_allowed_packet=64M") < args.index("mydb")
