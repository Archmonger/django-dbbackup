"""
Tests for dbbackup command.
"""

import os
import shutil
import warnings
from io import BytesIO
from unittest.mock import Mock, patch

GPG_AVAILABLE = shutil.which("gpg") is not None

import pytest
from django.core.management.base import CommandError
from django.test import TestCase

from dbbackup import settings as dbbackup_settings
from dbbackup import utils
from dbbackup.db.base import get_connector
from dbbackup.db.postgresql import PgDumpConnector
from dbbackup.db.sqlite import SqliteBackupConnector
from dbbackup.management.commands.dbbackup import Command as DbbackupCommand
from dbbackup.signals import pre_backup
from dbbackup.storage import get_storage
from tests.utils import (
    DEV_NULL,
    HANDLED_FILES,
    TEST_DATABASE,
    add_public_gpg,
    clean_gpg_keys,
)


@patch("dbbackup.settings.GPG_RECIPIENT", "test@test")
@patch("sys.stdout", DEV_NULL)
class DbbackupCommandSaveNewBackupTest(TestCase):
    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.servername = "foo-server"
        self.command.encrypt = False
        self.command.compress = False
        self.command.database = TEST_DATABASE["NAME"]
        self.command.storage = get_storage()
        self.command.connector = get_connector()
        self.command.stdout = DEV_NULL
        self.command.filename = None
        self.command.path = None
        self.command.schemas = []

    def tearDown(self):
        clean_gpg_keys()

    def test_func(self):
        self.command._save_new_backup(TEST_DATABASE)

    def test_compress(self):
        self.command.compress = True
        self.command._save_new_backup(TEST_DATABASE)
        assert len(HANDLED_FILES["written_files"]) == 2
        assert HANDLED_FILES["written_files"][0][0].endswith(".gz")
        assert HANDLED_FILES["written_files"][1][0].endswith(".gz.metadata")

    def test_encrypt(self):
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        add_public_gpg()
        self.command.encrypt = True
        self.command._save_new_backup(TEST_DATABASE)
        assert len(HANDLED_FILES["written_files"]) == 2
        assert HANDLED_FILES["written_files"][0][0].endswith(".gpg")
        assert HANDLED_FILES["written_files"][1][0].endswith(".gpg.metadata")

    def test_path(self):
        local_tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tmp")
        os.makedirs(local_tmp, exist_ok=True)
        self.command.path = os.path.join(local_tmp, "foo.bak")
        self.command._save_new_backup(TEST_DATABASE)
        assert os.path.exists(self.command.path)
        assert os.path.exists(f"{self.command.path}.metadata")
        # tearDown
        os.remove(self.command.path)
        os.remove(f"{self.command.path}.metadata")

    def test_schema(self):
        self.command.schemas = ["public"]
        result = self.command._save_new_backup(TEST_DATABASE)

        assert result is None

    def test_metadata_is_bytes(self):
        """Test that metadata content is passed as bytes to storage."""
        self.command._save_new_backup(TEST_DATABASE)

        # Find the metadata file in HANDLED_FILES
        # HANDLED_FILES["written_files"] contains tuples (name, file_object)
        metadata_file_entry = next((f for f in HANDLED_FILES["written_files"] if f[0].endswith(".metadata")), None)
        assert metadata_file_entry is not None

        metadata_file = metadata_file_entry[1]
        metadata_file.open()
        content = metadata_file.read()

        # Check if content is bytes
        assert isinstance(content, bytes), f"Metadata content should be bytes, but got {type(content)}"

    @patch("dbbackup.management.commands._base.BaseDbBackupCommand.write_to_storage")
    def test_path_s3_uri(self, mock_write_to_storage):
        """Test that S3 URIs in output path are handled by write_to_storage instead of write_local_file."""
        self.command.path = "s3://mybucket/backups/db.bak"
        self.command._save_new_backup(TEST_DATABASE)
        assert mock_write_to_storage.called
        # Verify the S3 path was passed correctly to write_to_storage
        # The first call should be the backup file
        args, _kwargs = mock_write_to_storage.call_args_list[0]
        assert args[1] == "s3://mybucket/backups/db.bak"

    @patch("dbbackup.management.commands._base.BaseDbBackupCommand.write_to_storage")
    def test_path_s3_uri_variants(self, mock_write_to_storage):
        """Test various S3 URI formats."""
        test_cases = [
            "s3://bucket/file.bak",
            "s3://bucket/folder/file.bak",
            "s3://bucket-with-dashes/nested/folders/file.bak",
            "s3://bucket/path/without/trailing/slash",
        ]

        for s3_uri in test_cases:
            with self.subTest(s3_uri=s3_uri):
                mock_write_to_storage.reset_mock()
                self.command.path = s3_uri
                self.command._save_new_backup(TEST_DATABASE)
                assert mock_write_to_storage.called
                # The first call should be the backup file
                args, _kwargs = mock_write_to_storage.call_args_list[0]
                assert args[1] == s3_uri

    def test_path_local_file_still_works(self):
        """Test that regular local file paths still use write_local_file."""
        local_tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tmp")
        os.makedirs(local_tmp, exist_ok=True)

        # Test with a real local path that should work
        local_path = os.path.join(local_tmp, "test_local.bak")
        self.command.path = local_path
        self.command._save_new_backup(TEST_DATABASE)

        # Verify the file was created (meaning write_local_file was used)
        assert os.path.exists(local_path)
        assert os.path.exists(f"{local_path}.metadata")

        # Cleanup
        os.remove(local_path)
        os.remove(f"{local_path}.metadata")

        # Test that paths containing 's3' but not starting with 's3://' are treated as local
        with patch("dbbackup.management.commands._base.BaseDbBackupCommand.write_local_file") as mock_write_local_file:
            mock_write_local_file.side_effect = FileNotFoundError("Mocked error")

            test_cases = [
                "/path/with/s3/in/name/backup.bak",
                "s3_backup.bak",  # starts with s3 but not s3://
                "bucket-s3-backup.bak",
            ]

            for local_path in test_cases:
                with self.subTest(local_path=local_path):
                    mock_write_local_file.reset_mock()
                    self.command.path = local_path
                    # This should call write_local_file (and raise our mocked error)
                    with pytest.raises(FileNotFoundError):
                        self.command._save_new_backup(TEST_DATABASE)
                    # Verify write_local_file was called
                    assert mock_write_local_file.called
                    args, _kwargs = mock_write_local_file.call_args
                    assert args[1] == local_path

    @patch("dbbackup.settings.DATABASES", ["db-from-settings"])
    def test_get_database_keys(self):
        with self.subTest("use --database from CLI"):
            self.command.database = "db-from-cli"
            assert self.command._get_database_keys() == ["db-from-cli"]

        with self.subTest("fallback to DBBACKUP_DATABASES"):
            self.command.database = ""
            assert self.command._get_database_keys() == ["db-from-settings"]

        with self.subTest("multiple databases"):
            self.command.database = "db1,db2"
            assert self.command._get_database_keys() == ["db1", "db2"]

        with self.subTest("multiple databases with whitespace"):
            self.command.database = " db1 , db2 "
            assert self.command._get_database_keys() == ["db1", "db2"]

        with self.subTest("filter out empty strings to prevent get_connector('') bug"):
            self.command.database = "db1,,db2"
            assert self.command._get_database_keys() == ["db1", "db2"]

        with self.subTest("just comma returns empty list"):
            self.command.database = ","
            assert self.command._get_database_keys() == []

        with self.subTest("just spaces returns empty list"):
            self.command.database = "  "
            assert self.command._get_database_keys() == []


@patch("dbbackup.settings.GPG_RECIPIENT", "test@test")
@patch("sys.stdout", DEV_NULL)
class DbbackupCommandHandleTest(TestCase):
    """handle()-level regressions for option plumbing."""

    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.servername = "foo-server"
        self.command.encrypt = False
        self.command.compress = False
        self.command.database = TEST_DATABASE["NAME"]
        self.command.storage = get_storage()
        self.command.connector = get_connector()
        self.command.stdout = DEV_NULL
        self.command.filename = None
        self.command.path = None
        self.command.schemas = []

    def tearDown(self):
        clean_gpg_keys()

    def test_clean_passes_servername(self, *args):
        """--clean must scope old-backup cleanup to --servername (regression #01)."""
        # handle() is wrapped by email_uncaught_exception, whose finally block
        # closes the shared DB connection. Patch that out so exercising handle()
        # here does not poison the connection for later tests in this process.
        with (
            patch.object(DbbackupCommand, "_save_new_backup"),
            patch.object(DbbackupCommand, "_cleanup_old_backups") as mock_cleanup,
            patch("dbbackup.utils.connection"),
        ):
            self.command.handle(verbosity=0, database="default", servername="web1", clean=True)

        mock_cleanup.assert_called_once_with(database="default", servername="web1")

    def test_multiple_databases_with_output_path_raises(self, *args):
        """Backing up multiple databases to a single --output-path must error
        instead of silently overwriting earlier backups (regression #10)."""
        with (
            patch.object(DbbackupCommand, "_save_new_backup"),
            patch("dbbackup.management.commands.dbbackup.get_connector"),
            # See test_clean_passes_servername: keep the decorator's
            # connection.close() from touching the shared test DB connection.
            patch("dbbackup.utils.connection"),
        ):
            for output_path in ("/tmp/should-not-be-used.bak", "s3://bucket/backup.bak"):
                with self.subTest(output_path=output_path), pytest.raises(CommandError):
                    self.command.handle(verbosity=0, database="default,secondary", output_path=output_path)

            # Control: a single database with --output-path is still allowed.
            self.command.handle(verbosity=0, database="default", output_path="/tmp/should-not-be-used.bak")

    def test_exclude_tables_ignores_empty_items(self, *args):
        """Trailing/double commas in --exclude-tables must not inject empty
        table names (regression #11, case A)."""
        cases = [
            ("auth_user, ,django_session,", ["auth_user", "django_session"]),
            (",auth_user,,django_session", ["auth_user", "django_session"]),
            ("auth_user,django_session", ["auth_user", "django_session"]),
        ]
        for raw, expected in cases:
            with self.subTest(exclude_tables=raw):
                connector = Mock(exclude=[], settings=TEST_DATABASE)
                with (
                    patch("dbbackup.management.commands.dbbackup.get_connector", return_value=connector),
                    patch.object(DbbackupCommand, "_save_new_backup"),
                    # See test_clean_passes_servername: keep the decorator's
                    # connection.close() from touching the shared test DB connection.
                    patch("dbbackup.utils.connection"),
                ):
                    self.command.handle(verbosity=0, database="default", exclude_tables=raw)
                assert connector.exclude == expected

    @patch("dbbackup.management.commands.dbbackup.post_backup.send")
    def test_post_backup_signal_uses_local_output_path(self, mock_post_send, *args):
        """post_backup must report the actual --output-path, not the
        auto-generated filename (regression #08)."""
        local_tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tmp")
        os.makedirs(local_tmp, exist_ok=True)
        local_path = os.path.join(local_tmp, "signal_test.bak")
        self.command.path = local_path
        try:
            self.command._save_new_backup(TEST_DATABASE)
            assert mock_post_send.call_args.kwargs["filename"] == local_path
        finally:
            os.remove(local_path)
            os.remove(f"{local_path}.metadata")

    @patch("dbbackup.management.commands.dbbackup.post_backup.send")
    @patch("dbbackup.management.commands._base.BaseDbBackupCommand.write_to_storage")
    def test_post_backup_signal_uses_s3_output_path(self, mock_write_to_storage, mock_post_send, *args):
        """post_backup must report the S3 --output-path, not the generated
        filename (regression #08)."""
        self.command.path = "s3://mybucket/backups/db.bak"
        self.command._save_new_backup(TEST_DATABASE)
        assert mock_post_send.call_args.kwargs["filename"] == "s3://mybucket/backups/db.bak"

    @patch("dbbackup.management.commands.dbbackup.post_backup.send")
    def test_post_backup_signal_storage_branch_keeps_generated_filename(self, mock_post_send, *args):
        """Without --output-path the signal keeps the generated filename."""
        self.command._save_new_backup(TEST_DATABASE)
        stored_name = HANDLED_FILES["written_files"][0][0]
        assert mock_post_send.call_args.kwargs["filename"] == stored_name

    @patch("dbbackup.management.commands.dbbackup.post_backup.send")
    @patch("dbbackup.management.commands._base.BaseDbBackupCommand.write_to_storage")
    def test_storage_renamed_backup_pairs_metadata_and_signal_with_saved_name(
        self, mock_write_to_storage, mock_post_send, *args
    ):
        mock_write_to_storage.side_effect = ["actual-backup.psql", "actual-backup.psql.metadata"]
        self.command._save_new_backup(TEST_DATABASE)

        assert mock_write_to_storage.call_args_list[1].args[1] == "actual-backup.psql.metadata"
        assert mock_post_send.call_args.kwargs["filename"] == "actual-backup.psql"

    @patch("dbbackup.management.commands.dbbackup.post_backup.send")
    @patch("dbbackup.management.commands._base.BaseDbBackupCommand.write_to_storage")
    def test_s3_renamed_backup_pairs_metadata_and_signal_with_saved_name(
        self, mock_write_to_storage, mock_post_send, *args
    ):
        self.command.path = "s3://mybucket/backups/db.bak"
        mock_write_to_storage.side_effect = [
            "s3://mybucket/backups/db-saved.bak",
            "s3://mybucket/backups/db-saved.bak.metadata",
        ]
        self.command._save_new_backup(TEST_DATABASE)

        assert mock_write_to_storage.call_args_list[1].args[1] == "s3://mybucket/backups/db-saved.bak.metadata"
        assert mock_post_send.call_args.kwargs["filename"] == "s3://mybucket/backups/db-saved.bak"


@patch("dbbackup.settings.GPG_RECIPIENT", "test@test")
@patch("sys.stdout", DEV_NULL)
class DbbackupCommandFileHandleTest(TestCase):
    """File handles opened by dbbackup must be released (regression #12)."""

    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.servername = "foo-server"
        self.command.encrypt = False
        self.command.compress = False
        self.command.database = TEST_DATABASE["NAME"]
        self.command.storage = get_storage()
        self.command.connector = get_connector()
        self.command.stdout = DEV_NULL
        self.command.filename = None
        self.command.path = None
        self.command.schemas = []

    def tearDown(self):
        clean_gpg_keys()

    def test_compress_closes_intermediate_dump(self, *args):
        """The dump handed to compress_file must be closed after conversion."""
        self.command.compress = True
        real_compress_file = utils.compress_file
        seen = {}

        def tracking_compress_file(filehandle, filename):
            seen["handle"] = filehandle
            return real_compress_file(filehandle, filename)

        with patch("dbbackup.utils.compress_file", side_effect=tracking_compress_file):
            self.command._save_new_backup(TEST_DATABASE)

        assert seen["handle"].closed

    def test_encrypt_closes_intermediate_dump(self, *args):
        """The dump handed to encrypt_file must be closed after conversion."""
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        add_public_gpg()
        self.command.encrypt = True
        real_encrypt_file = utils.encrypt_file
        seen = {}

        def tracking_encrypt_file(filehandle, filename):
            seen["handle"] = filehandle
            return real_encrypt_file(filehandle, filename)

        with patch("dbbackup.utils.encrypt_file", side_effect=tracking_encrypt_file):
            self.command._save_new_backup(TEST_DATABASE)

        assert seen["handle"].closed

    def test_local_backup_file_is_closed_after_write(self, *args):
        """The local backup file handle must be released after write_local_file."""
        local_tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tmp")
        os.makedirs(local_tmp, exist_ok=True)
        local_path = os.path.join(local_tmp, "close_test.bak")
        self.command.path = local_path
        seen = {}
        real_write_local_file = self.command.write_local_file

        def tracking_write_local_file(outputfile, path):
            seen["handle"] = outputfile
            return real_write_local_file(outputfile, path)

        with patch.object(self.command, "write_local_file", side_effect=tracking_write_local_file):
            self.command._save_new_backup(TEST_DATABASE)
        try:
            assert seen["handle"].closed
        finally:
            os.remove(local_path)
            os.remove(f"{local_path}.metadata")


@patch("dbbackup.settings.GPG_RECIPIENT", "test@test")
@patch("sys.stdout", DEV_NULL)
@patch("dbbackup.db.sqlite.SqliteConnector.create_dump")
@patch("dbbackup.utils.handle_size", returned_value=4.2)
class DbbackupCommandSaveNewMongoBackupTest(TestCase):
    def setUp(self):
        self.command = DbbackupCommand()
        self.command.servername = "foo-server"
        self.command.encrypt = False
        self.command.compress = False
        self.command.storage = get_storage()
        self.command.stdout = DEV_NULL
        self.command.filename = None
        self.command.path = None
        self.command.connector = get_connector("default")
        self.command.schemas = []

    def tearDown(self):
        clean_gpg_keys()

    def test_func(self, mock_run_commands, mock_handle_size):
        self.command._save_new_backup(TEST_DATABASE)
        assert mock_run_commands.called


@patch("sys.stdout", DEV_NULL)
class DbbackupCommandDumpSuffixTest(TestCase):
    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.stdout = DEV_NULL

    def test_cli_parses_dump_suffix(self):
        parser = self.command.create_parser("manage.py", "dbbackup")
        options = parser.parse_args(["--dump-suffix=--no-owner"])
        assert options.dump_suffix == "--no-owner"

    def test_dump_suffix_overrides_connector_setting(self):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_SUFFIX": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, dump_suffix="--no-owner")

        assert self.command.connector.dump_suffix == "--no-owner"
        built_cmd = mock_run_command.call_args[0][0]
        assert built_cmd.endswith(" --no-owner"), built_cmd
        assert "--from-settings" not in built_cmd

    def test_omitted_dump_suffix_preserves_connector_setting(self):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_SUFFIX": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1)

        assert self.command.connector.dump_suffix == "--from-settings"
        built_cmd = mock_run_command.call_args[0][0]
        assert built_cmd.endswith(" --from-settings"), built_cmd

    def test_empty_dump_suffix_clears_connector_setting(self):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_SUFFIX": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, dump_suffix="")

        assert self.command.connector.dump_suffix == ""
        built_cmd = mock_run_command.call_args[0][0]
        assert "--from-settings" not in built_cmd

    def test_dump_suffix_set_before_pre_backup_signal(self):
        seen = []

        def receiver(sender, connector, **kwargs):
            seen.append(connector.dump_suffix)

        pre_backup.connect(receiver)
        try:
            connector = PgDumpConnector()
            connector.dump_suffix = "--from-settings"
            self.command.servername = "foo-server"
            self.command.encrypt = False
            self.command.compress = False
            self.command.storage = get_storage()
            self.command.filename = None
            self.command.path = None
            self.command.schemas = []
            self.command.connector = connector
            self.command.dump_suffix = "--no-owner"
            with patch.object(connector, "run_command", return_value=(BytesIO(b"sql"), BytesIO())):
                self.command._save_new_backup(TEST_DATABASE)
        finally:
            pre_backup.disconnect(receiver)

        assert seen == ["--no-owner"]

    def test_dump_suffix_warns_for_non_command_connector(self):
        with (
            patch(
                "dbbackup.db.sqlite.SqliteBackupConnector.create_dump",
                return_value=BytesIO(b"sqlite"),
            ) as mock_create_dump,
            self.assertLogs("dbbackup.command", level="WARNING") as logs,
        ):
            self.command.handle(verbosity=1, dump_suffix="--no-owner")

        assert isinstance(self.command.connector, SqliteBackupConnector)
        assert not hasattr(self.command.connector, "dump_suffix")
        mock_create_dump.assert_called_once()
        assert any("--dump-suffix is only supported by command-line connectors" in msg for msg in logs.output)


@patch("sys.stdout", DEV_NULL)
class DbbackupCommandDumpOptionsTest(TestCase):
    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.stdout = DEV_NULL

    def test_cli_parses_dump_options(self):
        parser = self.command.create_parser("manage.py", "dbbackup")
        options = parser.parse_args(["--dump-options=--no-owner --no-privileges"])
        assert options.dump_options == "--no-owner --no-privileges"

    def test_dump_options_overrides_connector_setting_without_warnings(self):
        with (
            warnings.catch_warnings(record=True) as caught,
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_OPTIONS": ["--from-settings"],
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            warnings.simplefilter("always")
            self.command.handle(verbosity=1, dump_options="--no-owner")

        assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
        assert self.command.connector.dump_options == "--no-owner"
        built_cmd = mock_run_command.call_args[0][0]
        assert " --no-owner" in built_cmd
        assert "--from-settings" not in built_cmd

    def test_dump_options_clears_legacy_dump_suffix_setting(self):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_SUFFIX": "--legacy-suffix",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, dump_options="--no-owner")

        built_cmd = mock_run_command.call_args[0][0]
        assert " --no-owner" in built_cmd
        assert "--legacy-suffix" not in built_cmd

    def test_omitted_dump_options_preserves_connector_setting(self):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_OPTIONS": ["--from-settings", "--inserts"],
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1)

        built_cmd = mock_run_command.call_args[0][0]
        assert " --from-settings --inserts" in built_cmd

    def test_empty_dump_options_clears_connector_setting(self):
        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {
                    "default": {
                        "CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector",
                        "DUMP_OPTIONS": "--from-settings",
                    }
                },
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ) as mock_run_command,
        ):
            self.command.handle(verbosity=1, dump_options="")

        built_cmd = mock_run_command.call_args[0][0]
        assert "--from-settings" not in built_cmd

    def test_dump_options_set_before_pre_backup_signal(self):
        seen = []

        def receiver(sender, connector, **kwargs):
            seen.append(connector.dump_options)

        pre_backup.connect(receiver)
        try:
            connector = PgDumpConnector()
            connector.dump_options = "--from-settings"
            self.command.servername = "foo-server"
            self.command.encrypt = False
            self.command.compress = False
            self.command.storage = get_storage()
            self.command.filename = None
            self.command.path = None
            self.command.schemas = []
            self.command.connector = connector
            self.command.dump_options = "--no-owner"
            with patch.object(connector, "run_command", return_value=(BytesIO(b"sql"), BytesIO())):
                self.command._save_new_backup(TEST_DATABASE)
        finally:
            pre_backup.disconnect(receiver)

        assert seen == ["--no-owner"]

    def test_dump_options_warns_for_non_command_connector(self):
        with (
            patch(
                "dbbackup.db.sqlite.SqliteBackupConnector.create_dump",
                return_value=BytesIO(b"sqlite"),
            ) as mock_create_dump,
            self.assertLogs("dbbackup.command", level="WARNING") as logs,
        ):
            self.command.handle(verbosity=1, dump_options="--no-owner")

        assert isinstance(self.command.connector, SqliteBackupConnector)
        assert not hasattr(self.command.connector, "dump_options")
        mock_create_dump.assert_called_once()
        assert any("--dump-options is only supported by command-line connectors" in msg for msg in logs.output)

    def test_combining_dump_options_and_dump_suffix_raises(self):
        with pytest.raises(CommandError, match="Cannot combine --dump-options with deprecated --dump-suffix"):
            self.command.handle(verbosity=1, dump_options="--no-owner", dump_suffix="--inserts")

    def test_deprecated_dump_suffix_emits_single_deprecation_warning(self):
        with (
            warnings.catch_warnings(record=True) as caught,
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {"default": {"CONNECTOR": "dbbackup.db.postgresql.PgDumpConnector"}},
                clear=True,
            ),
            patch(
                "dbbackup.db.postgresql.PgDumpConnector.run_command",
                return_value=(BytesIO(b"sql"), BytesIO()),
            ),
        ):
            warnings.simplefilter("always")
            self.command.handle(verbosity=1, dump_suffix="--no-owner")

        dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        assert len(dep_warnings) == 1
        assert "--dump-suffix" in str(dep_warnings[0].message)
        assert "--dump-options" in str(dep_warnings[0].message)
