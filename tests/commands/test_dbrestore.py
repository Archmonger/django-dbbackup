"""
Tests for dbrestore command.
"""

import io
import shutil
import warnings
from io import BytesIO
from shutil import copyfileobj
from tempfile import mktemp
from unittest.mock import Mock, patch

import pytest
from django.conf import settings
from django.core.files import File
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase, override_settings

from dbbackup import settings as dbbackup_settings
from dbbackup import utils
from dbbackup.db.base import get_connector
from dbbackup.db.exceptions import RestoreError
from dbbackup.db.mongodb import MongoDumpConnector
from dbbackup.db.postgresql import PgDumpBinaryConnector, PgDumpConnector
from dbbackup.db.sqlite import SqliteBackupConnector
from dbbackup.management.commands.dbbackup import Command as DbbackupCommand
from dbbackup.management.commands.dbrestore import Command as DbrestoreCommand
from dbbackup.settings import HOSTNAME
from dbbackup.storage import get_storage
from tests.utils import (
    DEV_NULL,
    HANDLED_FILES,
    TARED_FILE,
    TEST_DATABASE,
    TEST_MONGODB,
    LocationPrefixedFakeStorage,
    add_private_gpg,
    clean_gpg_keys,
    get_dump,
    get_dump_name,
)

GPG_AVAILABLE = shutil.which("gpg") is not None


@patch("dbbackup.management.commands._base.input", return_value="y")
class DbrestoreCommandWithLocationTest(TransactionTestCase):
    def setUp(self):
        self.dbbackup_command = DbbackupCommand()
        self.dbbackup_command.stdout = DEV_NULL
        self.dbrestore_command = DbrestoreCommand()
        self.dbrestore_command.stdout = DEV_NULL
        self.dbrestore_command.interactive = False
        HANDLED_FILES.clean()

    def tearDown(self):
        clean_gpg_keys()

    @override_settings(DBBACKUP_STORAGE="tests.utils.LocationPrefixedFakeStorage")
    def test_restore_with_storage_location(self, *args):
        """
        GIVEN a storage that lists files with its location prefix
        WHEN running dbrestore without --input-filename
        THEN dbrestore should still resolve the latest backup correctly
        """
        self.dbbackup_command.handle(verbosity=1)

        stored_names = [name for name, _file in HANDLED_FILES["written_files"]]
        assert stored_names
        assert all(not name.startswith(f"{LocationPrefixedFakeStorage.location}/") for name in stored_names)

        self.dbrestore_command.handle(verbosity=1)


@patch("dbbackup.management.commands._base.input", return_value="y")
class DbrestoreCommandRestoreBackupTest(TransactionTestCase):
    def setUp(self):
        self.command = DbrestoreCommand()
        self.command.stdout = DEV_NULL
        self.command.uncompress = False
        self.command.decrypt = False
        self.command.backup_extension = "bak"
        self.command.filename = "foofile"
        self.command.database = TEST_DATABASE
        self.command.passphrase = None
        self.command.interactive = True
        self.command.storage = get_storage()
        self.command.servername = HOSTNAME
        self.command.input_database_name = None
        self.command.database_name = "default"
        self.command.connector = get_connector("default")
        self.command.schemas = []
        HANDLED_FILES.clean()

    def tearDown(self):
        clean_gpg_keys()

    def test_no_filename(self, *args):
        # Prepare backup
        HANDLED_FILES["written_files"].append((utils.filename_generate("default"), File(get_dump())))
        # Check
        self.command.path = None
        self.command.filename = None
        self.command._restore_backup()

    def test_no_backup_found(self, *args):
        self.command.path = None
        self.command.filename = None
        with pytest.raises(CommandError):
            self.command._restore_backup()

    @patch(
        "dbbackup.db.sqlite.SqliteBackupConnector.restore_dump",
        side_effect=RestoreError("restore failed"),
    )
    def test_restore_error_is_reported_as_command_error(self, mock_restore_dump, *args):
        HANDLED_FILES["written_files"].append((utils.filename_generate("default"), File(get_dump())))
        with pytest.raises(CommandError):
            self.command.handle(verbosity=0)

    def test_uncompress(self, *args):
        self.command.path = None
        compressed_file, self.command.filename = utils.compress_file(get_dump(), get_dump_name())
        HANDLED_FILES["written_files"].append((self.command.filename, File(compressed_file)))
        self.command.uncompress = True
        self.command._restore_backup()

    @patch("dbbackup.utils.getpass", return_value=None)
    def test_decrypt(self, *args):
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        add_private_gpg()
        self.command.path = None
        self.command.decrypt = True
        encrypted_file, self.command.filename = utils.encrypt_file(get_dump(), get_dump_name())
        HANDLED_FILES["written_files"].append((self.command.filename, File(encrypted_file)))
        self.command._restore_backup()

    def test_path(self, *args):
        temp_dump = get_dump()
        dump_path = mktemp()
        with open(dump_path, "wb") as dump:
            copyfileobj(temp_dump, dump)
        self.command.path = dump.name
        self.command._restore_backup()
        self.command.decrypt = False
        self.command.filepath = get_dump_name()
        HANDLED_FILES["written_files"].append((self.command.filepath, get_dump()))
        self.command._restore_backup()

    @patch("dbbackup.management.commands.dbrestore.get_connector")
    @patch("dbbackup.db.base.BaseDBConnector.restore_dump")
    def test_schema(self, mock_restore_dump, mock_get_connector, *args):
        """Schema is only used for postgresql."""
        mock_get_connector.return_value = PgDumpConnector()
        mock_restore_dump.return_value = True

        # _restore_backup releases the backup file handle after restoring,
        # so seed a fresh file for every call.
        def seed_backup_file():
            fresh_file = File(get_dump())
            HANDLED_FILES["written_files"] = [(self.command.filename, fresh_file)]
            return fresh_file

        seed_backup_file()

        with self.assertLogs("dbbackup.command", "INFO") as cm:
            # Without
            self.command.path = None
            seed_backup_file()
            self.command._restore_backup()
            assert self.command.connector.schemas == []

            # With
            self.command.path = None
            self.command.schemas = ["public"]
            seed_backup_file()
            self.command._restore_backup()
            assert self.command.connector.schemas == ["public"]
            assert "INFO:dbbackup.command:Restoring schemas: ['public']" in cm.output

            # With multiple
            self.command.path = None
            self.command.schemas = ["public", "other"]
            last_file = seed_backup_file()
            self.command._restore_backup()
            assert self.command.connector.schemas == ["public", "other"]
            assert "INFO:dbbackup.command:Restoring schemas: ['public', 'other']" in cm.output

        mock_get_connector.assert_called_with("default")
        mock_restore_dump.assert_called_with(last_file)

    def test_local_restore_closes_input_handle(self, *args):
        """The local backup file handle must be released after restoring (regression #12)."""
        temp_dump = get_dump()
        dump_path = mktemp()
        with open(dump_path, "wb") as dump:
            copyfileobj(temp_dump, dump)
        self.command.path = dump_path

        opened_handles = []
        real_read_local_file = self.command.read_local_file

        def tracking_read_local_file(path):
            handle = real_read_local_file(path)
            opened_handles.append(handle)
            return handle

        with patch.object(self.command, "read_local_file", side_effect=tracking_read_local_file):
            self.command._restore_backup()

        assert opened_handles, "read_local_file was not called"
        assert all(handle.closed for handle in opened_handles)

    @patch("dbbackup.management.commands.dbrestore.post_restore.send")
    @patch("dbbackup.management.commands.dbrestore.get_connector")
    @patch("dbbackup.management.commands.dbrestore.utils.uncompress_file")
    def test_post_restore_filename_matches_pre_restore(
        self, mock_uncompress, mock_get_connector, mock_post_send, *args
    ):
        """post_restore must report the same filename as pre_restore even when
        uncompressing renames the file (regression #09)."""
        self.command.path = None
        self.command.uncompress = True
        self.command.filename = "dir/backup.gz"
        HANDLED_FILES["written_files"].append((self.command.filename, File(get_dump())))

        mock_uncompress.return_value = (BytesIO(b"restored"), "backup")
        mock_get_connector.return_value = Mock()

        self.command._restore_backup()

        post_kwargs = mock_post_send.call_args.kwargs
        assert post_kwargs["filename"] == "dir/backup.gz"


class MockFTPFile(BytesIO):
    """Mock file object similar to what FTP storage returns without fileno() support."""

    def __init__(self, content: bytes):
        super().__init__(content)
        self.name = "test-backup.psql.bin"
        # Keep original payload so repeated open() calls return a fresh BytesIO
        # instance (mimics Django Storage behavior) and avoid dead-code warning.
        self._file_content = content

    def fileno(self):
        """Simulate FTP file object that doesn't support fileno()."""
        msg = "fileno"
        raise io.UnsupportedOperation(msg)

    def open(self, mode: str = "rb"):
        """Return a new readable stream each time open() is called."""
        return BytesIO(self._file_content)


@patch("dbbackup.management.commands._base.input", return_value="y")
class DbrestoreCommandFTPFileTest(TestCase):
    """Test restore functionality with FTP-like file objects that don't support fileno()."""

    def setUp(self):
        self.command = DbrestoreCommand()
        self.command.stdout = DEV_NULL
        self.command.uncompress = False
        self.command.decrypt = False
        self.command.backup_extension = "bak"
        self.command.filename = "foofile"
        self.command.database = TEST_DATABASE
        self.command.passphrase = None
        self.command.interactive = True
        self.command.storage = get_storage()
        self.command.servername = HOSTNAME
        self.command.input_database_name = None
        self.command.database_name = "default"
        self.command.schemas = []
        HANDLED_FILES.clean()

    @patch("dbbackup.management.commands.dbrestore.get_connector")
    def test_ftp_file_restore_with_postgresql(self, mock_get_connector, *args):
        """Test that restore works with FTP-like files that don't support fileno() using PostgreSQL."""
        # Create mock PgDumpBinaryConnector that would trigger the fileno() issue
        mock_connector = Mock(spec=PgDumpConnector)
        mock_connector.schemas = []
        mock_get_connector.return_value = mock_connector

        # Create mock FTP file with dump content
        dump_content = get_dump().read()
        ftp_file = MockFTPFile(dump_content)

        # Mock the storage to return our FTP-like file. Real storage returns a
        # fresh handle per read_file() call, and this backup has no metadata
        # sidecar, so the metadata read must not hand back the same object.
        def fake_read_file(name, *args, **kwargs):
            if name.endswith(".metadata"):
                raise FileNotFoundError(name)
            return ftp_file

        with patch.object(self.command.storage, "read_file", side_effect=fake_read_file):
            # Ensure the backup filename exists in storage
            HANDLED_FILES["written_files"].append((self.command.filename, File(BytesIO(dump_content))))

            # Set up command with PostgreSQL connector
            self.command.connector = mock_connector

            # The backup handle is closed after restore_dump returns, so
            # capture the content while the file is still open.
            captured_content = {}

            def capture_restore_dump(fileobj):
                fileobj.seek(0)
                captured_content["data"] = fileobj.read()

            mock_connector.restore_dump.side_effect = capture_restore_dump

            # This should not raise io.UnsupportedOperation: fileno when using external tools
            self.command.path = None
            self.command._restore_backup()

            # Verify the restore_dump was called with a file object
            mock_connector.restore_dump.assert_called_once()

            # Get the file object that was passed to restore_dump
            called_file = mock_connector.restore_dump.call_args[0][0]

            # The file should be converted to a SpooledTemporaryFile with content
            assert called_file is not None
            # Verify content is preserved
            assert captured_content["data"] == dump_content


class DbrestoreCommandConnectionCloseTest(TestCase):
    """dbrestore must close the connection of the database being restored."""

    @patch("dbbackup.management.commands.dbrestore.connections")
    @patch.object(DbrestoreCommand, "_restore_backup")
    @patch("dbbackup.management.commands.dbrestore.get_storage")
    def test_handle_closes_target_database_connection(
        self, mock_get_storage, mock_restore_backup, mock_connections, *args
    ):
        """handle() must close connections[database_name], not the hardcoded
        default connection (regression #03)."""
        command = DbrestoreCommand()
        command.stdout = DEV_NULL
        secondary = {
            **settings.DATABASES["default"],
            "NAME": "secondary-not-connected.sqlite3",
        }
        with override_settings(DATABASES={"default": settings.DATABASES["default"], "secondary": secondary}):
            command.handle(verbosity=0, database="secondary")

        mock_connections.__getitem__.assert_called_with("secondary")
        mock_connections.__getitem__.return_value.close.assert_called_once()


class DbrestoreCommandGetDatabaseTest(TestCase):
    def setUp(self):
        self.command = DbrestoreCommand()

    def test_give_db_name(self):
        name, db = self.command._get_database("default")
        assert name == "default"
        assert db == settings.DATABASES["default"]

    def test_no_given_db(self):
        name, db = self.command._get_database(None)
        assert name == "default"
        assert db == settings.DATABASES["default"]

    @patch("django.conf.settings.DATABASES", {"db1": {}, "db2": {}})
    def test_no_given_db_multidb(self):
        with pytest.raises(CommandError):
            self.command._get_database({})


@patch("dbbackup.management.commands._base.input", return_value="y")
@patch(
    "dbbackup.management.commands.dbrestore.get_connector",
    return_value=MongoDumpConnector(),
)
@patch("dbbackup.db.mongodb.MongoDumpConnector.restore_dump")
class DbMongoRestoreCommandRestoreBackupTest(TestCase):
    def setUp(self):
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        self.command = DbrestoreCommand()
        self.command.stdout = DEV_NULL
        self.command.uncompress = False
        self.command.decrypt = False
        self.command.backup_extension = "bak"
        self.command.path = None
        self.command.filename = "foofile"
        self.command.database = TEST_MONGODB
        self.command.passphrase = None
        self.command.interactive = True
        self.command.storage = get_storage()
        self.command.connector = MongoDumpConnector()
        self.command.database_name = "mongo"
        self.command.input_database_name = None
        self.command.servername = HOSTNAME
        self.command.schemas = []
        HANDLED_FILES.clean()
        add_private_gpg()

    def test_mongo_settings_backup_command(self, mock_runcommands, *args):
        self.command.storage.file_read = TARED_FILE
        self.command.filename = TARED_FILE
        with open(TARED_FILE, "rb") as f:
            HANDLED_FILES["written_files"].append((TARED_FILE, f))
            self.command._restore_backup()
            assert mock_runcommands.called


@patch("dbbackup.management.commands._base.input", return_value="y")
class DbrestoreCommandRestoreSuffixTest(TransactionTestCase):
    def setUp(self):
        self.command = DbrestoreCommand()
        self.command.stdout = DEV_NULL
        HANDLED_FILES.clean()
        HANDLED_FILES["written_files"].append((utils.filename_generate("default"), File(get_dump())))

    def tearDown(self):
        clean_gpg_keys()

    def test_cli_parses_restore_suffix(self, *args):
        parser = self.command.create_parser("manage.py", "dbrestore")
        options = parser.parse_args(["--restore-suffix=--no-privileges"])
        assert options.restore_suffix == "--no-privileges"

    def test_restore_suffix_overrides_connector_setting(self, *args):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_SUFFIX": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, interactive=False, restore_suffix="--no-privileges")

        assert isinstance(self.command.connector, PgDumpBinaryConnector)
        assert self.command.connector.restore_suffix == "--no-privileges"
        built_cmd = mock_run_command.call_args[0][0]
        assert built_cmd.endswith(" --no-privileges"), built_cmd
        assert "--from-settings" not in built_cmd

    def test_omitted_restore_suffix_preserves_connector_setting(self, *args):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_SUFFIX": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, interactive=False)

        assert self.command.connector.restore_suffix == "--from-settings"
        built_cmd = mock_run_command.call_args[0][0]
        assert built_cmd.endswith(" --from-settings"), built_cmd

    def test_empty_restore_suffix_clears_connector_setting(self, *args):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_SUFFIX": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, interactive=False, restore_suffix="")

        assert self.command.connector.restore_suffix == ""
        built_cmd = mock_run_command.call_args[0][0]
        assert "--from-settings" not in built_cmd

    def test_restore_suffix_warns_for_non_command_connector(self, *args):
        with (
            patch("dbbackup.db.sqlite.SqliteBackupConnector.restore_dump") as mock_restore_dump,
            self.assertLogs("dbbackup.command", level="WARNING") as logs,
        ):
            self.command.handle(verbosity=1, interactive=False, restore_suffix="--no-privileges")

        assert isinstance(self.command.connector, SqliteBackupConnector)
        assert not hasattr(self.command.connector, "restore_suffix")
        mock_restore_dump.assert_called_once()
        assert any("--restore-suffix is only supported by command-line connectors" in msg for msg in logs.output)


@patch("dbbackup.management.commands._base.input", return_value="y")
class DbrestoreCommandRestoreOptionsTest(TransactionTestCase):
    def setUp(self):
        self.command = DbrestoreCommand()
        self.command.stdout = DEV_NULL
        HANDLED_FILES.clean()
        HANDLED_FILES["written_files"].append((utils.filename_generate("default"), File(get_dump())))

    def tearDown(self):
        clean_gpg_keys()

    def test_cli_parses_restore_options(self, *args):
        parser = self.command.create_parser("manage.py", "dbrestore")
        options = parser.parse_args(["--restore-options=--no-owner --no-privileges"])
        assert options.restore_options == "--no-owner --no-privileges"

    def test_restore_options_overrides_connector_setting_without_warnings(self, *args):
        with (
            warnings.catch_warnings(record=True) as caught,
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_OPTIONS": ["--from-settings"],
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            warnings.simplefilter("always")
            self.command.handle(verbosity=1, interactive=False, restore_options="--no-privileges")

        assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
        assert isinstance(self.command.connector, PgDumpBinaryConnector)
        assert self.command.connector.restore_options == "--no-privileges"
        built_cmd = mock_run_command.call_args[0][0]
        assert "--no-privileges" in built_cmd
        assert "--from-settings" not in built_cmd

    def test_restore_options_clears_legacy_restore_suffix_and_pg_options(self, *args):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_SUFFIX": "--legacy-suffix",
                        "PG_OPTIONS": "--legacy-pg",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, interactive=False, restore_options="--no-owner")

        built_cmd = mock_run_command.call_args[0][0]
        assert "--no-owner" in built_cmd
        assert "--legacy-suffix" not in built_cmd
        assert "--legacy-pg" not in built_cmd

    def test_omitted_restore_options_preserves_connector_setting(self, *args):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_OPTIONS": ["--no-owner", "--no-privileges"],
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, interactive=False)

        built_cmd = mock_run_command.call_args[0][0]
        assert "--no-owner --no-privileges" in built_cmd

    def test_empty_restore_options_clears_connector_setting(self, *args):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector",
                        "RESTORE_OPTIONS": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                return_value=(BytesIO(), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, interactive=False, restore_options="")

        built_cmd = mock_run_command.call_args[0][0]
        assert "--from-settings" not in built_cmd

    def test_restore_options_warns_for_non_command_connector(self, *args):
        with (
            patch("dbbackup.db.sqlite.SqliteBackupConnector.restore_dump") as mock_restore_dump,
            self.assertLogs("dbbackup.command", level="WARNING") as logs,
        ):
            self.command.handle(verbosity=1, interactive=False, restore_options="--no-privileges")

        assert isinstance(self.command.connector, SqliteBackupConnector)
        assert not hasattr(self.command.connector, "restore_options")
        mock_restore_dump.assert_called_once()
        assert any("--restore-options is only supported by command-line connectors" in msg for msg in logs.output)

    def test_combining_restore_options_with_deprecated_flags_raises(self, *args):
        with pytest.raises(CommandError, match="Cannot combine --restore-options"):
            self.command.handle(verbosity=1, interactive=False, restore_options="--no-owner", restore_suffix="--quiet")
        with pytest.raises(CommandError, match="Cannot combine --restore-options"):
            self.command.handle(verbosity=1, interactive=False, restore_options="--no-owner", pg_options="--quiet")

    def test_deprecated_cli_flags_emit_single_deprecation_warning(self, *args):
        for kwargs, flag_name in (
            ({"restore_suffix": "--no-privileges"}, "--restore-suffix"),
            ({"pg_options": "--no-owner"}, "--pg-options"),
        ):
            HANDLED_FILES["written_files"] = [(utils.filename_generate("default"), File(get_dump()))]
            with (
                warnings.catch_warnings(record=True) as caught,
                patch.dict(
                    dbbackup_settings.CONNECTORS,
                    {"default": {"CONNECTOR": "dbbackup.db.postgresql.PgDumpBinaryConnector"}},
                    clear=True,
                ),
                patch(
                    "dbbackup.db.postgresql.PgDumpBinaryConnector.run_command",
                    return_value=(BytesIO(), BytesIO()),
                ),
            ):
                warnings.simplefilter("always")
                self.command.handle(verbosity=1, interactive=False, **kwargs)

            dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
            assert len(dep_warnings) == 1
            assert flag_name in str(dep_warnings[0].message)
            assert "--restore-options" in str(dep_warnings[0].message)
