import importlib
import json
import os
import tempfile
from io import BytesIO
from unittest.mock import Mock, patch

import pytest
from django.conf import settings
from django.core.management.base import CommandError
from django.test import TestCase
from django.test.utils import override_settings

from dbbackup import settings as dbbackup_settings
from dbbackup.db.mysql import MysqlDumpConnector
from dbbackup.management.commands import dbbackup
from dbbackup.management.commands.dbrestore import Command as DbrestoreCommand


class DbrestoreMetadataTest(TestCase):
    def setUp(self):
        self.command = DbrestoreCommand()
        self.command.database_name = "default"
        self.command.logger = Mock()
        self.command.storage = Mock()
        self.command.path = None

    def test_metadata_match(self):
        # Setup metadata
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"]}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should not raise
        self.command._check_metadata("backup.dump")

    def test_metadata_untrusted_connector_rejected(self):
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "os.system"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        with (
            patch.dict(dbbackup_settings.CONNECTORS, {}, clear=True),
            patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {}, clear=True),
            pytest.raises(CommandError, match="is not allowed"),
        ):
            self.command._check_metadata("backup.dump")

    def test_metadata_non_string_connector_rejected(self):
        for connector in (None, "", ["dbbackup.db.django.DjangoConnector"], 123):
            with self.subTest(connector=connector):
                metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": connector}
                metadata_json = json.dumps(metadata)
                self.command.storage.read_file.return_value = Mock(read=lambda value=metadata_json: value)

                with (
                    patch.dict(dbbackup_settings.CONNECTORS, {}, clear=True),
                    patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {}, clear=True),
                    pytest.raises(CommandError, match="is not allowed"),
                ):
                    self.command._check_metadata("backup.dump")

    def test_metadata_mismatch(self):
        # Setup metadata with different engine
        metadata = {"engine": "django.db.backends.postgresql"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should raise
        with pytest.raises(CommandError) as cm:
            self.command._check_metadata("backup.dump")

        assert "Restoring to a different database engine is not supported" in str(cm.value)

    def test_no_metadata(self):
        # Setup storage to raise exception when reading metadata
        self.command.storage.read_file.side_effect = Exception("File not found")

        # Should not raise (backwards compatibility)
        self.command._check_metadata("backup.dump")

    def test_local_file_metadata_match(self):
        self.command.path = "local_backup.dump"
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"]}

        with patch("os.path.exists", return_value=True), patch("builtins.open", new_callable=Mock) as mock_open:
            # Configure the mock to behave like a file object
            file_mock = Mock()
            file_mock.read.return_value = json.dumps(metadata)
            # Set up the context manager
            mock_open.return_value.__enter__ = Mock(return_value=file_mock)
            mock_open.return_value.__exit__ = Mock(return_value=None)

            self.command._check_metadata("local_backup.dump")

    def test_local_file_metadata_mismatch(self):
        self.command.path = "local_backup.dump"
        metadata = {"engine": "django.db.backends.postgresql"}

        with patch("os.path.exists", return_value=True), patch("builtins.open", new_callable=Mock) as mock_open:
            # Configure the mock to behave like a file object
            file_mock = Mock()
            file_mock.read.return_value = json.dumps(metadata)
            # Set up the context manager
            mock_open.return_value.__enter__ = Mock(return_value=file_mock)
            mock_open.return_value.__exit__ = Mock(return_value=None)

            with pytest.raises(CommandError):
                self.command._check_metadata("local_backup.dump")

    def test_django_connector_mismatch_allowed(self):
        # Setup metadata with different engine but DjangoConnector
        metadata = {
            "engine": "django.db.backends.postgresql",
            "connector": "dbbackup.db.django.DjangoConnector",
        }
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should not raise
        self.command._check_metadata("backup.dump")

    @override_settings(DBBACKUP_RESTORE_METADATA_VALIDATOR="tests.test_user_metadata.dummy_validator")
    def test_metadata_match_custom(self):
        importlib.reload(dbbackup.settings)
        # Setup metadata
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "CSMT_VAL": "aabbcc-1122-3344_eu-west"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should not raise
        self.command._check_metadata("backup.dump")

    @override_settings(DBBACKUP_RESTORE_METADATA_VALIDATOR="tests.test_user_metadata.dummy_validator")
    def test_metadata_match_custom_fail(self):
        importlib.reload(dbbackup.settings)
        # Setup metadata
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "CSMT_VAL": "aabbcc-1122-3344_eu-ttt"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should raise CommandError due to validation failure
        with pytest.raises(CommandError):
            self.command._check_metadata("backup.dump")

    @override_settings(DBBACKUP_RESTORE_METADATA_VALIDATOR="tests.test_user_metadata.dummy_validator")
    def test_metadata_match_custom_failwithcustomerror(self):
        importlib.reload(dbbackup.settings)
        # Setup metadata
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "CSMT_VAL": "xx-1122-3344_eu-west"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should raise CommandError due to validation failure
        with pytest.raises(ValueError, match="CSMT_VAL must start with 'aabbcc'"):
            self.command._check_metadata("backup.dump")

    @override_settings(DBBACKUP_RESTORE_METADATA_VALIDATOR="tests.test_user_metadata.dummy_validator")
    def test_metadata_mismatch_custom_valid(self):
        """Test that built-in validation runs before custom validation."""
        importlib.reload(dbbackup.settings)
        # Setup metadata with different engine (primary fail) but valid custom data
        metadata = {"engine": "django.db.backends.postgresql", "CSMT_VAL": "aabbcc-1122-3344_eu-west"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Should raise CommandError due to engine mismatch (primary), not custom validation
        with pytest.raises(CommandError) as cm:
            self.command._check_metadata("backup.dump")

        assert "Restoring to a different database engine is not supported" in str(cm.value)

    def test_metadata_validator_returning_none_allows_restore(self, *args):
        """A metadata validator returning None means 'allow' per the docs; only
        an explicit False is a validation failure (regression #02)."""
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"]}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        with patch("dbbackup.utils.validate_user_metadata", return_value=None):
            # Must not raise.
            self.command._check_metadata("backup.dump")

        with (
            patch("dbbackup.utils.validate_user_metadata", return_value=False),
            pytest.raises(CommandError, match="Custom metadata validation failed"),
        ):
            self.command._check_metadata("backup.dump")

    def test_local_malformed_metadata_is_ignored(self, *args):
        """Malformed local metadata JSON must warn and be ignored instead of
        raising JSONDecodeError (regression #04)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dump_path = os.path.join(tmpdir, "backup.dump")
            with open(dump_path, "w") as fd:
                fd.write("dump")
            with open(dump_path + ".metadata", "w") as fd:
                fd.write("{not valid json")
            self.command.path = dump_path
            assert self.command._check_metadata(dump_path) is None

    def test_non_dict_metadata_is_ignored(self, *args):
        """Non-dict metadata JSON must be ignored instead of raising
        AttributeError, on both storage and local paths (regression #05)."""
        payloads = ('["a", "list"]', '"just a string"', "123", "true")
        for payload in payloads:
            with self.subTest(payload=payload):
                self.command.storage.read_file.return_value = Mock(read=lambda value=payload: value)
                assert self.command._check_metadata("backup.dump") is None

                with tempfile.TemporaryDirectory() as tmpdir:
                    dump_path = os.path.join(tmpdir, "backup.dump")
                    with open(dump_path, "w") as fd:
                        fd.write("dump")
                    with open(dump_path + ".metadata", "w") as fd:
                        fd.write(payload)
                    self.command.path = dump_path
                    assert self.command._check_metadata(dump_path) is None
                    self.command.path = None

    def test_empty_dict_metadata_does_not_bypass_validation(self, *args):
        """An empty {} metadata dict must not skip the engine/validator checks
        (regression #06)."""
        self.command.storage.read_file.return_value = Mock(read=lambda: "{}")
        with pytest.raises(CommandError):
            self.command._check_metadata("backup.dump")

        # Control: a matching non-empty dict passes.
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"]}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))
        self.command._check_metadata("backup.dump")

    def test_storage_metadata_handle_is_closed(self, *args):
        """The metadata sidecar handle read from storage must be released
        (regression #12)."""
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"]}
        metadata_file = BytesIO(json.dumps(metadata).encode())
        self.command.storage.read_file.return_value = metadata_file
        self.command._check_metadata("backup.dump")
        assert metadata_file.closed


class DbrestoreConnectorOverrideTest(TestCase):
    def setUp(self):
        self.command = DbrestoreCommand()
        self.command.database_name = "default"
        self.command.logger = Mock()
        self.command.storage = Mock()
        self.command.path = None
        self.command.interactive = False
        self.command.decrypt = False
        self.command.uncompress = False
        self.command.schemas = []
        self.command.no_drop = False
        self.command.pg_options = ""
        self.command.servername = "testserver"
        self.command.input_database_name = "default"
        self.command.database = settings.DATABASES["default"]

        # Mock _get_backup_file
        mock_file = Mock()
        mock_file.fileno.return_value = 1
        mock_file.size = 1024
        self.command._get_backup_file = Mock(return_value=("backup.dump", mock_file))

        # Mock _ask_confirmation
        self.command._ask_confirmation = Mock()

    @patch("dbbackup.db.base.import_module")
    def test_connector_override(self, mock_import_module):
        # Setup metadata with a specific connector
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "my.custom.Connector"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Mock the custom connector class
        mock_module = Mock()
        mock_connector_class = Mock()
        mock_connector_instance = Mock()
        mock_connector_class.return_value = mock_connector_instance

        mock_import_module.return_value = mock_module
        mock_module.Connector = mock_connector_class

        # Run restore
        with (
            patch.dict(dbbackup_settings.CONNECTORS, {}, clear=True),
            patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {"test.engine": "my.custom.Connector"}),
        ):
            self.command._restore_backup()

        # Verify import_module was called with "my.custom"
        mock_import_module.assert_called_with("my.custom")

        # Verify connector was instantiated
        mock_connector_class.assert_called_with("default")

        # Verify self.command.connector is the custom one
        assert self.command.connector == mock_connector_instance

    @patch("dbbackup.db.base.import_module")
    def test_connector_override_applies_connector_settings(self, mock_import_module):
        """A connector restored from metadata must still get its DBBACKUP_CONNECTORS settings (#677)."""
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "my.custom.Connector"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        mock_module = Mock()
        mock_connector_class = Mock()
        mock_connector_instance = Mock()
        mock_connector_class.return_value = mock_connector_instance

        mock_import_module.return_value = mock_module
        mock_module.Connector = mock_connector_class

        # clear=True keeps the assertion below exact whatever DBBACKUP_CONNECTORS the
        # environment (e.g. the CONNECTOR env var used by tests/settings.py) provides.
        with (
            patch.dict(dbbackup_settings.CONNECTORS, {"default": {"RESTORE_SUFFIX": " --skip-ssl"}}, clear=True),
            patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {"test.engine": "my.custom.Connector"}),
        ):
            self.command._restore_backup()

        mock_connector_class.assert_called_with("default", RESTORE_SUFFIX=" --skip-ssl")
        assert self.command.connector == mock_connector_instance

    @patch("dbbackup.db.base.import_module")
    def test_untrusted_metadata_connector_rejected(self, mock_import_module):
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "os.system"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        with (
            patch.dict(dbbackup_settings.CONNECTORS, {}, clear=True),
            patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {}, clear=True),
            pytest.raises(CommandError, match="is not allowed"),
        ):
            self.command._restore_backup()

        mock_import_module.assert_not_called()

    @patch("dbbackup.db.base.import_module")
    @patch("dbbackup.management.commands.dbrestore.utils.unencrypt_file")
    def test_untrusted_metadata_connector_rejected_before_decryption(self, mock_unencrypt_file, mock_import_module):
        self.command.decrypt = True
        self.command.passphrase = "secret"
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "os.system"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        with (
            patch.dict(dbbackup_settings.CONNECTORS, {}, clear=True),
            patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {}, clear=True),
            pytest.raises(CommandError, match="is not allowed"),
        ):
            self.command._restore_backup()

        mock_unencrypt_file.assert_not_called()
        mock_import_module.assert_not_called()

    def test_connector_from_metadata_gets_connector_settings(self):
        """
        End-to-end regression test for #677.

        Unlike the mocked variants above, this restores with a real connector class and
        checks the command line actually handed to the database tool, so a connector
        settings drop can no longer slip through unnoticed.
        """
        metadata = {
            "engine": settings.DATABASES["default"]["ENGINE"],
            "connector": "dbbackup.db.mysql.MysqlDumpConnector",
        }
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        with (
            patch.dict(
                dbbackup_settings.CONNECTORS,
                {"default": {"RESTORE_CMD": "/usr/local/bin/mysql", "RESTORE_SUFFIX": " --skip-ssl"}},
                clear=True,
            ),
            patch("dbbackup.db.mysql.MysqlDumpConnector.run_command") as mock_run_command,
        ):
            mock_run_command.return_value = (Mock(), Mock())
            self.command._restore_backup()

        connector = self.command.connector
        assert isinstance(connector, MysqlDumpConnector)
        assert connector.restore_cmd == "/usr/local/bin/mysql"
        assert connector.restore_suffix == " --skip-ssl"

        mock_run_command.assert_called_once()
        command = mock_run_command.call_args[0][0]
        assert "/usr/local/bin/mysql" in command, command
        assert command.endswith(" --skip-ssl"), command

    def _restore_real_connector(self, connector_path, connector_settings, **command_options):
        """Run a restore with a real connector class and capture the command line it builds."""
        for option, value in command_options.items():
            setattr(self.command, option, value)
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": connector_path}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        with (
            patch.dict(dbbackup_settings.CONNECTORS, {"default": connector_settings}, clear=True),
            patch(f"{connector_path}.run_command") as mock_run_command,
        ):
            mock_run_command.return_value = (Mock(), Mock())
            self.command._restore_backup()

        return mock_run_command.call_args[0][0]

    def test_connector_settings_are_not_clobbered_by_option_defaults(self):
        """Options configured in DBBACKUP_CONNECTORS must survive the restore."""
        command = self._restore_real_connector(
            "dbbackup.db.postgresql.PgDumpBinaryConnector",
            {"DROP": False, "PG_OPTIONS": "--no-owner"},
        )

        assert self.command.connector.drop is False
        assert self.command.connector.pg_options == "--no-owner"
        assert "--no-owner" in command, command
        assert "--clean" not in command, command

    def test_command_flags_still_override_connector_settings(self):
        """--no-drop and --pg-options must win over DBBACKUP_CONNECTORS."""
        command = self._restore_real_connector(
            "dbbackup.db.postgresql.PgDumpBinaryConnector",
            {"DROP": True, "PG_OPTIONS": "--no-owner"},
            no_drop=True,
            pg_options="--if-exists",
        )

        assert self.command.connector.drop is False
        assert self.command.connector.pg_options == "--if-exists"
        assert "--if-exists" in command, command
        assert "--no-owner" not in command, command

    def test_default_restore_still_drops(self):
        """Without any setting or flag the connector default (drop) is kept."""
        command = self._restore_real_connector("dbbackup.db.postgresql.PgDumpBinaryConnector", {})

        assert "--clean" in command, command

    @patch("dbbackup.management.commands.dbrestore.get_connector")
    def test_connector_fallback_on_import_error(self, mock_get_connector):
        # Setup metadata with a specific connector that fails to import
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "my.broken.Connector"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Mock default connector
        mock_default_connector = Mock()
        # First call (metadata connector) fails, second call (configured connector) succeeds.
        mock_get_connector.side_effect = [ImportError("No module named 'my.broken'"), mock_default_connector]

        with patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {"test.engine": "my.broken.Connector"}):
            self.command._restore_backup()

        # Verify the metadata connector was attempted first, then the configured one
        mock_get_connector.assert_any_call("default", connector_path="my.broken.Connector")
        mock_get_connector.assert_called_with("default")
        self.command.logger.warning.assert_called()

        # Verify self.command.connector is the default one
        assert self.command.connector == mock_default_connector

    @patch("dbbackup.management.commands.dbrestore.get_connector")
    @patch("builtins.input", return_value="y")
    def test_connector_fallback_interactive_yes(self, mock_input, mock_get_connector):
        self.command.interactive = True
        # Setup metadata with a specific connector that fails to import
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "my.broken.Connector"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Mock default connector
        mock_default_connector = Mock()
        mock_get_connector.side_effect = [ImportError("No module named 'my.broken'"), mock_default_connector]

        with patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {"test.engine": "my.broken.Connector"}):
            self.command._restore_backup()

        # Verify input was called
        mock_input.assert_called()
        # Verify get_connector WAS called
        mock_get_connector.assert_called_with("default")
        assert self.command.connector == mock_default_connector

    @patch("dbbackup.management.commands.dbrestore.get_connector")
    @patch("builtins.input", return_value="n")
    def test_connector_fallback_interactive_no(self, mock_input, mock_get_connector):
        self.command.interactive = True
        # Setup metadata with a specific connector that fails to import
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "my.broken.Connector"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        mock_get_connector.side_effect = [ImportError("No module named 'my.broken'")]

        with (
            patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {"test.engine": "my.broken.Connector"}),
            pytest.raises(SystemExit),
        ):
            self.command._restore_backup()

        # Verify input was called
        mock_input.assert_called()
        # Verify the configured connector was never built, we quit before restoring
        mock_get_connector.assert_called_once_with("default", connector_path="my.broken.Connector")

    @patch("dbbackup.management.commands.dbrestore.get_connector")
    @patch("builtins.input", return_value="")
    def test_connector_fallback_enter_accepts_default(self, mock_input, mock_get_connector):
        """A bare Enter at the connector fallback prompt accepts the default
        [Y/n] answer instead of aborting (regression #07)."""
        self.command.interactive = True
        # Setup metadata with a specific connector that fails to import
        metadata = {"engine": settings.DATABASES["default"]["ENGINE"], "connector": "my.broken.Connector"}
        self.command.storage.read_file.return_value = Mock(read=lambda: json.dumps(metadata))

        # Mock default connector
        mock_default_connector = Mock()
        mock_get_connector.side_effect = [ImportError("No module named 'my.broken'"), mock_default_connector]

        with patch.dict(dbbackup_settings.CUSTOM_CONNECTOR_MAPPING, {"test.engine": "my.broken.Connector"}):
            # Must not raise SystemExit on empty input.
            self.command._restore_backup()

        # Verify input was called and the default connector was used
        mock_input.assert_called()
        mock_get_connector.assert_called_with("default")
        assert self.command.connector == mock_default_connector
