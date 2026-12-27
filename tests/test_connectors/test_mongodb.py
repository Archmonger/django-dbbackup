from io import BytesIO
from shlex import split as shlex_split
from unittest.mock import patch

from django.test import TestCase

from dbbackup.db.mongodb import MongoDumpConnector


@patch(
    "dbbackup.db.mongodb.MongoDumpConnector.run_command",
    return_value=(BytesIO(b"foo"), BytesIO()),
)
class MongoDumpConnectorTest(TestCase):
    def test_create_dump(self, mock_dump_cmd):
        connector = MongoDumpConnector()
        dump = connector.create_dump()
        # Test dump
        dump_content = dump.read()
        assert dump_content
        assert dump_content == b"foo"
        # Test cmd
        assert mock_dump_cmd.called

    def test_create_dump_user(self, mock_dump_cmd):
        connector = MongoDumpConnector()
        # Without
        connector.settings.pop("USER", None)
        connector.create_dump()
        assert " --user " not in mock_dump_cmd.call_args[0][0]
        # With
        connector.settings["USER"] = "foo"
        connector.create_dump()
        assert " --username foo" in mock_dump_cmd.call_args[0][0]

    def test_create_dump_password(self, mock_dump_cmd):
        connector = MongoDumpConnector()
        # Without
        connector.settings.pop("PASSWORD", None)
        connector.create_dump()
        assert " --password " not in mock_dump_cmd.call_args[0][0]
        # With
        connector.settings["PASSWORD"] = "foo"
        connector.create_dump()
        assert " --password foo" in mock_dump_cmd.call_args[0][0]

    @staticmethod
    def _token_after(argv, flag):
        return argv[argv.index(flag) + 1] if flag in argv else None

    def test_create_dump_seed_list_host_is_not_corrupted(self, mock_dump_cmd):
        """Appending the default port to a replica-set seed list whose members
        already carry ports produces an invalid seed list."""
        connector = MongoDumpConnector()
        connector.settings["HOST"] = "rs0/h1:27017,h2:27017"
        connector.create_dump()

        argv = shlex_split(mock_dump_cmd.call_args[0][0])
        host = self._token_after(argv, "--host")
        bad_members = [m for m in (host or "").split(",") if m.count(":") > 1]
        assert not bad_members, f"seed list corrupted: --host {host!r} (bad members: {bad_members})"

    def test_create_dump_bare_and_bracketed_ipv6_hosts(self, mock_dump_cmd):
        connector = MongoDumpConnector()
        connector.settings["HOST"] = "::1"
        connector.settings["PORT"] = 27018
        connector.create_dump()
        argv = shlex_split(mock_dump_cmd.call_args[0][0])
        assert self._token_after(argv, "--host") == "[::1]:27018"

        connector.settings["HOST"] = "2001:db8::1"
        connector.settings.pop("PORT", None)
        connector.create_dump()
        argv = shlex_split(mock_dump_cmd.call_args[0][0])
        assert self._token_after(argv, "--host") == "[2001:db8::1]:27017"

        connector.settings["HOST"] = "[::1]:27019"
        connector.settings["PORT"] = 27018
        connector.create_dump()
        argv = shlex_split(mock_dump_cmd.call_args[0][0])
        assert self._token_after(argv, "--host") == "[::1]:27019"

    def test_create_dump_quotes_name_user_auth_source_and_exclude(self, mock_dump_cmd):
        """NAME, USER, AUTH_SOURCE and excludeCollection values must each reach
        mongodump as a single argument."""
        connector = MongoDumpConnector()
        connector.settings["NAME"] = "my db"
        connector.settings["USER"] = "bob --eval"
        connector.settings["AUTH_SOURCE"] = "my auth"
        connector.exclude = ("my coll",)
        connector.create_dump()

        argv = shlex_split(mock_dump_cmd.call_args[0][0])
        assert self._token_after(argv, "--db") == "my db"
        assert "--eval" not in argv, f"USER injected option: {argv}"
        assert self._token_after(argv, "--authenticationDatabase") == "my auth"
        assert self._token_after(argv, "--excludeCollection") == "my coll"

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_quotes_user_and_seed_list(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        connector.settings["HOST"] = "rs0/h1:27017,h2:27017"
        connector.settings["USER"] = "bob --eval"
        connector.restore_dump(BytesIO(b"dump"))

        argv = shlex_split(mock_restore_cmd.call_args[0][0])
        host = self._token_after(argv, "--host")
        assert all(m.count(":") <= 1 for m in (host or "").split(",")), f"seed list corrupted: {host!r}"
        assert "--eval" not in argv

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        dump = connector.create_dump()
        connector.restore_dump(dump)
        # Test cmd
        assert mock_restore_cmd.called

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_user(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.settings.pop("USER", None)
        connector.restore_dump(dump)
        assert " --username " not in mock_restore_cmd.call_args[0][0]
        # With
        connector.settings["USER"] = "foo"
        connector.restore_dump(dump)
        assert " --username foo" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_password(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.settings.pop("PASSWORD", None)
        connector.restore_dump(dump)
        assert " --password " not in mock_restore_cmd.call_args[0][0]
        # With
        connector.settings["PASSWORD"] = "foo"
        connector.restore_dump(dump)
        assert " --password foo" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_object_check(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.object_check = False
        connector.restore_dump(dump)
        assert "--objcheck" not in mock_restore_cmd.call_args[0][0]
        # With
        connector.object_check = True
        connector.restore_dump(dump)
        assert " --objcheck" in mock_restore_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_drop(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        dump = connector.create_dump()
        # Without
        connector.drop = False
        connector.restore_dump(dump)
        assert "--drop" not in mock_restore_cmd.call_args[0][0]
        # With
        connector.drop = True
        connector.restore_dump(dump)
        assert " --drop" in mock_restore_cmd.call_args[0][0]

    def test_create_dump_options(self, mock_dump_cmd):
        connector = MongoDumpConnector()
        connector.dump_options = "--gzip --oplog"
        connector.create_dump()
        assert " --gzip --oplog" in mock_dump_cmd.call_args[0][0]

        connector.dump_options = ["--gzip", "--readPreference=secondary"]
        connector.create_dump()
        assert " --gzip --readPreference=secondary" in mock_dump_cmd.call_args[0][0]

    @patch(
        "dbbackup.db.mongodb.MongoDumpConnector.run_command",
        return_value=(BytesIO(), BytesIO()),
    )
    def test_restore_dump_options(self, mock_dump_cmd, mock_restore_cmd):
        connector = MongoDumpConnector()
        connector.restore_options = "--gzip --noIndexRestore"
        connector.restore_dump(BytesIO())
        assert " --gzip --noIndexRestore" in mock_restore_cmd.call_args[0][0]

        connector.restore_options = ["--gzip", "--numInsertionWorkersPerCollection=4"]
        connector.restore_dump(BytesIO())
        assert " --gzip --numInsertionWorkersPerCollection=4" in mock_restore_cmd.call_args[0][0]
