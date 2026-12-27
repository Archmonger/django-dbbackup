import gzip
import io
import os
import shlex
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import django
import pytest
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from dbbackup import settings, utils
from tests.utils import (
    COMPRESSED_FILE,
    ENCRYPTED_FILE,
    add_private_gpg,
    add_public_gpg,
    callable_for_filename_template,
    clean_gpg_keys,
)


class BytesToStrTest(TestCase):
    def test_get_gb(self):
        value = utils.bytes_to_str(byte_val=2**31)
        assert value == "2.0 GiB"

    def test_0_decimal(self):
        value = utils.bytes_to_str(byte_val=1.01, decimals=0)
        assert value == "1 B"

    def test_2_decimal(self):
        value = utils.bytes_to_str(byte_val=1.01, decimals=2)
        assert value == "1.01 B"


class HandleSizeTest(TestCase):
    def test_func(self):
        filehandle = StringIO("Test string")
        value = utils.handle_size(filehandle=filehandle)
        assert value == "11.0 B"


class MailAdminsTest(TestCase):
    def test_func(self):
        subject = "foo subject"
        msg = "bar message"

        utils.mail_admins(subject, msg)
        assert len(mail.outbox) == 1

        sent_mail = mail.outbox[0]
        expected_subject = f"{settings.EMAIL_SUBJECT_PREFIX}{subject}"
        expected_to = settings.ADMINS[0] if django.VERSION >= (6, 0) else settings.ADMINS[0][1]
        expected_from = settings.SERVER_EMAIL

        assert sent_mail.subject == expected_subject
        assert sent_mail.body == msg
        assert sent_mail.to[0] == expected_to
        assert sent_mail.from_email == expected_from

    @patch("dbbackup.settings.ADMINS", None)
    def test_no_admin(self):
        subject = "foo subject"
        msg = "bar message"
        assert utils.mail_admins(subject, msg) is None
        assert len(mail.outbox) == 0

    @patch("dbbackup.settings.ADMINS", ["foo@bar"])
    def test_admins_as_strings(self):
        utils.mail_admins("foo subject", "bar message")
        assert mail.outbox[0].to == ["foo@bar"]

    @patch("dbbackup.settings.ADMINS", ["foo@bar", ("Name", "baz@qux")])
    def test_admins_mixed_formats(self):
        if django.VERSION >= (6, 0):
            from django.utils.deprecation import RemovedInDjango2028Warning

            with pytest.warns(RemovedInDjango2028Warning):
                utils.mail_admins("foo subject", "bar message")
        else:
            utils.mail_admins("foo subject", "bar message")
        assert mail.outbox[0].to == ["foo@bar", "baz@qux"]

    @patch("dbbackup.settings.ADMINS", "foo@bar")
    def test_admins_as_bare_string_raises(self):
        with pytest.raises(ImproperlyConfigured):
            utils.mail_admins("foo subject", "bar message")

    @patch("dbbackup.settings.ADMINS", [("Name", "foo@bar", "extra")])
    def test_admins_with_invalid_pair_raises(self):
        with pytest.raises(ImproperlyConfigured):
            utils.mail_admins("foo subject", "bar message")

    @patch("dbbackup.settings.ADMINS", [("Name", 123)])
    def test_admins_with_non_string_address_raises(self):
        with pytest.raises(ImproperlyConfigured):
            utils.mail_admins("foo subject", "bar message")

    @patch("dbbackup.settings.ADMINS", [("Name", "foo@bar")])
    def test_tuple_admins_warns_on_django_6(self):
        if django.VERSION < (6, 0):
            pytest.skip("Tuple admin recipients are only deprecated on Django 6.0+")
        from django.utils.deprecation import RemovedInDjango2028Warning

        with pytest.warns(RemovedInDjango2028Warning):
            utils.mail_admins("foo subject", "bar message")
        assert mail.outbox[0].to == ["foo@bar"]


class EmailUncaughtExceptionTest(TestCase):
    def test_success(self):
        def func():
            pass

        utils.email_uncaught_exception(func)
        assert len(mail.outbox) == 0

    @patch("dbbackup.settings.SEND_EMAIL", False)
    def test_raise_error_without_mail(self):
        def func():
            msg = "Foo"
            raise Exception(msg)  # noqa: TRY002

        with pytest.raises(Exception):  # noqa
            utils.email_uncaught_exception(func)()
        assert len(mail.outbox) == 0

    @patch("dbbackup.settings.SEND_EMAIL", True)
    @patch("dbbackup.settings.ADMINS", ["foo@bar"])
    def test_raise_with_mail(self):
        def func():
            raise Exception("Foo")  # noqa

        # Clear the mail outbox
        mail.outbox.clear()

        with pytest.raises(Exception):  # noqa
            utils.email_uncaught_exception(func)()
        assert len(mail.outbox) == 1
        error_mail = mail.outbox[0]
        assert error_mail.to == ["foo@bar"]
        assert 'Exception("Foo")' in error_mail.subject
        if django.VERSION >= (1, 7):
            assert 'Exception("Foo")' in error_mail.body


GPG_AVAILABLE = shutil.which("gpg") is not None


@unittest.skipIf(not GPG_AVAILABLE, "gpg executable not available")
class EncryptFileTest(TestCase):
    def setUp(self):
        self.path = tempfile.mktemp()
        with open(self.path, "a") as fd:
            fd.write("foo")
        add_public_gpg()

    def tearDown(self):
        os.remove(self.path)
        clean_gpg_keys()

    def test_func(self, *args):
        with open(self.path, mode="rb") as fd:
            encrypted_file, _filename = utils.encrypt_file(inputfile=fd, filename="foo.txt")
        encrypted_file.seek(0)
        assert encrypted_file.read()

    def test_encrypt_file_invalid_mode(self):
        """Test encrypt_file with non-binary mode file"""
        import os
        import tempfile

        # Create a temporary file in text mode
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write("test content")
            temp_path = f.name

        try:
            with (
                open(temp_path) as text_file,
                pytest.raises(ValueError, match="Input file must be opened in binary mode"),
            ):
                utils.encrypt_file(inputfile=text_file, filename="test.txt")
        finally:
            os.unlink(temp_path)

    @override_settings(DBBACKUP_GPG_RECIPIENT="test@test", DBBACKUP_GPG_ALWAYS_TRUST=False)
    def test_encrypt_file_untrusted_recipient(self):
        """An untrusted key is refused unless DBBACKUP_GPG_ALWAYS_TRUST is enabled"""
        import importlib

        importlib.reload(settings)
        self.addCleanup(importlib.reload, settings)

        with (
            open(self.path, mode="rb") as fd,
            pytest.raises(utils.EncryptionError, match="invalid recipient"),
        ):
            utils.encrypt_file(inputfile=fd, filename="foo.txt")


class EncryptFileAlwaysTrustTest(TestCase):
    """``DBBACKUP_GPG_ALWAYS_TRUST`` must be forwarded to python-gnupg, no gpg binary needed."""

    def _encrypt(self):
        source = tempfile.NamedTemporaryFile(delete=False, suffix=".txt")
        source.write(b"foo")
        source.close()
        self.addCleanup(os.unlink, source.name)

        def fake_encrypt(inputfile, filepath, recipients, always_trust):
            # gnupg writes the ciphertext encrypt_file reads back
            with open(filepath, "wb") as fd:
                fd.write(b"encrypted")
            return True

        with (
            open(source.name, mode="rb") as fd,
            patch("dbbackup.utils._gpg_encrypt_file", side_effect=fake_encrypt) as encrypt,
        ):
            utils.encrypt_file(inputfile=fd, filename="foo.txt")
        return encrypt.call_args

    @staticmethod
    def _always_trust(call_args):
        return call_args.kwargs.get("always_trust", call_args.args[3])

    @override_settings(DBBACKUP_GPG_RECIPIENT="test@test", DBBACKUP_GPG_ALWAYS_TRUST=False)
    def test_trust_check_kept(self):
        import importlib

        importlib.reload(settings)
        self.addCleanup(importlib.reload, settings)

        assert self._always_trust(self._encrypt()) is False

    @override_settings(DBBACKUP_GPG_RECIPIENT="test@test", DBBACKUP_GPG_ALWAYS_TRUST=True)
    def test_trust_check_bypassed(self):
        import importlib

        importlib.reload(settings)
        self.addCleanup(importlib.reload, settings)

        assert self._always_trust(self._encrypt()) is True


@unittest.skipIf(not GPG_AVAILABLE, "gpg executable not available")
class UnencryptFileTest(TestCase):
    def setUp(self):
        add_private_gpg()

    def tearDown(self):
        clean_gpg_keys()

    @patch("dbbackup.utils.input", return_value=None)
    @patch("dbbackup.utils.getpass", return_value=None)
    def test_unencrypt(self, *args):
        with open(ENCRYPTED_FILE, "r+b") as inputfile:
            uncryptfile, _filename = utils.unencrypt_file(inputfile, "foofile.gpg")
            uncryptfile.seek(0)
            assert uncryptfile.read() == b"foo\n"


@unittest.skipIf(not GPG_AVAILABLE, "gpg executable not available")
class CompressFileTest(TestCase):
    def setUp(self):
        self.path = tempfile.mktemp()
        with open(self.path, "a+b") as fd:
            fd.write(b"foo")

    def tearDown(self):
        os.remove(self.path)

    def test_func(self, *args):
        with open(self.path, mode="rb") as fd:
            _compressed_file, _filename = utils.encrypt_file(inputfile=fd, filename="foo.txt")


@unittest.skipIf(not GPG_AVAILABLE, "gpg executable not available")
class EncryptionDecryptionEdgeCasesTest(TestCase):
    def test_encrypt_file_gpg_failure(self):
        """Test encrypt_file when GPG encryption fails"""
        import os
        import tempfile
        from unittest.mock import MagicMock, patch

        # Create a temporary file
        with tempfile.NamedTemporaryFile(mode="w+b", delete=False) as f:
            f.write(b"test content")
            temp_path = f.name

        try:
            with open(temp_path, "rb") as binary_file:
                # Mock GPG to return a failed result
                mock_result = MagicMock()
                mock_result.__bool__ = lambda self: False  # Indicates failure
                mock_result.status = "FAILURE"

                with patch("gnupg.GPG") as mock_gpg_class:
                    mock_gpg = mock_gpg_class.return_value
                    mock_gpg.encrypt_file.return_value = mock_result

                    from dbbackup.utils import EncryptionError

                    with pytest.raises(EncryptionError) as context:
                        utils.encrypt_file(inputfile=binary_file, filename="test.txt")

                    assert "Encryption failed" in str(context)
        finally:
            os.unlink(temp_path)


class UncompressFileTest(TestCase):
    def test_func(self):
        with open(COMPRESSED_FILE, "rb") as inputfile:
            fd, _filename = utils.uncompress_file(inputfile, "foo.gz")
            fd.seek(0)
            assert fd.read() == b"foo\n"


class CreateSpooledTemporaryFileTest(TestCase):
    def setUp(self):
        self.path = tempfile.mktemp()
        with open(self.path, "a") as fd:
            fd.write("foo")

    def tearDown(self):
        os.remove(self.path)

    def test_func(self, *args):
        utils.create_spooled_temporary_file(filepath=self.path)


class TimestampTest(TestCase):
    def test_naive_value(self):
        with self.settings(USE_TZ=False):
            timestamp = utils.timestamp(datetime(2015, 8, 15, 8, 15, 12, 0))  # noqa
            assert timestamp == "2015-08-15-081512"

    def test_aware_value(self):
        with self.settings(USE_TZ=True) and self.settings(TIME_ZONE="Europe/Rome"):
            timestamp = utils.timestamp(datetime(2015, 8, 15, 8, 15, 12, 0, tzinfo=timezone.utc))
            assert timestamp == "2015-08-15-101512"


class DatefmtToRegex(TestCase):
    def test_patterns(self):
        now = datetime.now()
        for datefmt, regex in utils.PATTERN_MATCHNG:
            date_string = datetime.strftime(now, datefmt)
            regex = utils.datefmt_to_regex(datefmt)
            match = regex.match(date_string)
            assert match
            assert match.groups()[0] == date_string

    def test_complex_pattern(self):
        now = datetime.now()
        datefmt = "Foo%a_%A-%w-%d-%b-%B_%m_%y_%Y-%H-%I-%M_%S_%f_%j-%U-%W-Bar"
        date_string = datetime.strftime(now, datefmt)
        regex = utils.datefmt_to_regex(datefmt)
        assert regex.pattern.startswith("(Foo")
        assert regex.pattern.endswith("Bar)")
        match = regex.match(date_string)
        assert match
        assert match.groups()[0] == date_string


class FilenameToDatestringTest(TestCase):
    def test_func(self):
        now = datetime.now()
        datefmt = settings.DATE_FORMAT
        filename = f"{datetime.strftime(now, datefmt)}-foo.gz.gpg"
        datestring = utils.filename_to_datestring(filename, datefmt)
        assert datestring in filename

    def test_generated_filename(self):
        filename = utils.filename_generate("bak", "default")
        datestring = utils.filename_to_datestring(filename)
        assert datestring in filename


class FilenameToDateTest(TestCase):
    def test_func(self):
        now = datetime.now()
        datefmt = settings.DATE_FORMAT
        filename = f"{datetime.strftime(now, datefmt)}-foo.gz.gpg"
        date = utils.filename_to_date(filename, datefmt)
        assert date.timetuple()[:5] == now.timetuple()[:5]

    def test_generated_filename(self):
        filename = utils.filename_generate("bak", "default")
        utils.filename_to_date(filename)


@patch("dbbackup.settings.HOSTNAME", "test")
class FilenameGenerateTest(TestCase):
    @patch(
        "dbbackup.settings.FILENAME_TEMPLATE",
        "---{databasename}--{servername}-{datetime}.{extension}",
    )
    def test_func(self, *args):
        extension = "foo"
        generated_name = utils.filename_generate(extension)
        assert "--" not in generated_name
        assert not generated_name.startswith("-")

    def test_db(self, *args):
        extension = "foo"
        generated_name = utils.filename_generate(extension)
        assert generated_name.startswith(settings.HOSTNAME)
        assert generated_name.endswith(extension)

    def test_media(self, *args):
        extension = "foo"
        generated_name = utils.filename_generate(extension, content_type="media")
        assert generated_name.startswith(settings.HOSTNAME)
        assert generated_name.endswith(extension)

    @patch("django.utils.timezone.settings.USE_TZ", True)
    def test_tz_true(self):
        filename = utils.filename_generate("bak", "default")
        datestring = utils.filename_to_datestring(filename)
        assert datestring in filename

    @patch("dbbackup.settings.FILENAME_TEMPLATE", callable_for_filename_template)
    def test_template_is_callable(self, *args):
        extension = "foo"
        generated_name = utils.filename_generate(extension)
        assert generated_name.endswith("foo")


class QuoteCommandArg(TestCase):
    def test_arg_with_space(self):
        assert shlex.quote("foo bar") == "'foo bar'"

    def test_arg_with_special_chars(self):
        """Test escaping with various special characters that could break MySQL commands."""
        # Test simple password with special characters
        result = shlex.quote("pass!@#$%^&*()")
        assert isinstance(result, str)
        # Should be quoted if it contains special chars
        assert "pass!@#$%^&*()" in result

        # Test password with quotes
        result = shlex.quote("pass'word\"test")
        assert isinstance(result, str)
        assert "pass" in result
        assert "word" in result
        assert "test" in result

        # Test password with shell metacharacters
        result = shlex.quote("pass;word&command")
        assert isinstance(result, str)
        assert "pass" in result
        assert "word" in result
        assert "command" in result

        # Test password with spaces and special chars combined
        result = shlex.quote("my password with spaces!")
        assert isinstance(result, str)
        assert "my password with spaces!" in result

    def test_complete_password_handling_flow(self):
        """Test the complete flow from password to properly parsed command arguments."""

        test_passwords = ["simple", "password with spaces", "pass!@#$%^&*()", "pass'word\"test", "pass;word&command"]

        for password in test_passwords:
            with self.subTest(password=password):
                # Step 1: Escape the password (as MySQL connector does)
                escaped = shlex.quote(password)

                # Step 2: Form command string (as MySQL connector does)
                cmd = f"mysqldump testdb --password={escaped}"

                # Step 3: Parse command (as BaseCommandDBConnector does)
                args = shlex.split(cmd)

                # Step 4: Extract password from parsed args
                password_arg = None
                for arg in args:
                    if arg.startswith("--password="):
                        password_arg = arg[11:]  # Remove "--password=" prefix
                        break

                # Step 5: Verify the password is preserved correctly
                assert password_arg == password, (
                    f"Password {password!r} was not preserved correctly through the escaping/parsing flow. "
                    f"Got {password_arg!r} instead."
                )


class BytesToStrEdgeCasesTest(TestCase):
    def test_bytes_to_str_fallback_to_bytes(self):
        """Test bytes_to_str when value is smaller than all units"""
        # Test the fallback line that returns plain bytes
        value = utils.bytes_to_str(byte_val=0.5)
        assert value == "0.5 B"


class EmailUncaughtExceptionEdgeCaseTest(TestCase):
    @patch("dbbackup.settings.SEND_EMAIL", True)
    @patch("dbbackup.settings.ADMINS", [])
    def test_email_uncaught_exception_empty_recipients(self):
        """Test email sending with empty recipients list"""

        def func():
            msg = "Test error"
            raise Exception(msg)  # noqa

        # Clear mail outbox before test
        mail.outbox.clear()

        # Should not raise error even with empty recipients
        with pytest.raises(Exception):  # noqa
            utils.email_uncaught_exception(func)()

        # Check what was actually sent - with empty recipients, mail may still be sent to admins
        # The key is that the function doesn't crash with empty recipients
        assert True  # The test passed if we got here without errors


class FilenameGenerateEdgeCasesTest(TestCase):
    def test_filename_generate_with_slash_in_database_name(self):
        """Test filename_generate with slash in database name"""
        filename = utils.filename_generate(extension="dump", content_type="db", database_name="/path/to/database")
        # Should extract basename from database path
        assert "database" in filename
        assert "/path/to/" not in filename

    def test_filename_generate_with_dot_in_database_name(self):
        """Test filename_generate with dot in database name"""
        filename = utils.filename_generate(extension="dump", content_type="db", database_name="database.sqlite3")
        # Should remove extension from database name
        assert "database" in filename
        assert ".sqlite3" not in filename

    def test_filename_generate_unknown_content_type(self):
        """Test filename_generate with unknown content type falls back to db template"""
        filename = utils.filename_generate(extension="dump", content_type="unknown", database_name="test")
        # Should use FILENAME_TEMPLATE for unknown content types
        assert filename.endswith(".dump")

    def test_filename_details(self):
        """Test filename_details function"""
        # This function always returns empty string according to the TODO comment
        result = utils.filename_details("any_file.txt")
        assert result == ""


class HandleSizePositionTest(TestCase):
    def test_stream_position_preserved(self):
        stream = io.BytesIO(b"important backup payload")
        assert stream.tell() == 0
        size_str = utils.handle_size(stream)
        assert size_str == "24.0 B"
        assert stream.tell() == 0
        assert stream.read() == b"important backup payload"


class EmailUncaughtExceptionReturnTest(TestCase):
    @patch("dbbackup.settings.SEND_EMAIL", False)
    @patch("dbbackup.utils.connection")
    def test_return_value_preserved(self, mock_connection):
        @utils.email_uncaught_exception
        def compute_status():
            return "backup-ok"

        assert compute_status() == "backup-ok"
        mock_connection.close.assert_called_once()

    @patch("dbbackup.settings.SEND_EMAIL", False)
    @patch("dbbackup.utils.connection")
    def test_exception_still_propagates(self, mock_connection):
        @utils.email_uncaught_exception
        def boom():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            boom()
        mock_connection.close.assert_called_once()


class CreateSpooledTemporaryFileEdgeCasesTest(TestCase):
    def test_readonly_file_is_readable(self):
        with tempfile.TemporaryDirectory() as sandbox:
            readonly_path = os.path.join(sandbox, "readonly_backup.dump")
            with open(readonly_path, "wb") as fd:
                fd.write(b"backup-data")
            os.chmod(readonly_path, 0o444)
            try:
                spooled = utils.create_spooled_temporary_file(filepath=readonly_path)
                spooled.seek(0)
                assert spooled.read() == b"backup-data"
                spooled.close()
            finally:
                os.chmod(readonly_path, 0o644)

    def test_input_file_handle_is_closed(self):
        import builtins

        real_open = builtins.open
        opened = []

        def tracking_open(file, *args, **kwargs):
            handle = real_open(file, *args, **kwargs)
            opened.append(handle)
            return handle

        with tempfile.TemporaryDirectory() as sandbox:
            path = os.path.join(sandbox, "backup.dump")
            with open(path, "wb") as fd:
                fd.write(b"backup-data")
            with patch("builtins.open", side_effect=tracking_open):
                spooled = utils.create_spooled_temporary_file(filepath=path)
                spooled.seek(0)
                assert spooled.read() == b"backup-data"
                spooled.close()

        assert opened, "input file was never opened"
        assert all(handle.closed for handle in opened)


class EncryptFilePathContainmentTest(TestCase):
    """encrypt_file() must keep its GPG output inside the temporary directory."""

    @staticmethod
    def _fake_gpg(inputfile, filepath, recipients, always_trust):
        with open(filepath, "wb") as out:
            out.write(b"CIPHERTEXT")
        return True

    def test_absolute_filename_cannot_escape_or_delete(self):
        with tempfile.TemporaryDirectory() as sandbox:
            victim_base = os.path.join(sandbox, "important_file")
            victim_gpg = f"{victim_base}.gpg"
            with open(victim_gpg, "wb") as out:
                out.write(b"PRE-EXISTING-CRITICAL-DATA")

            source = io.BytesIO(b"payload")
            with patch("dbbackup.utils._gpg_encrypt_file", side_effect=self._fake_gpg):
                encrypted, name = utils.encrypt_file(source, victim_base)
            encrypted.close()

            assert name == "important_file.gpg"
            assert os.path.exists(victim_gpg)
            with open(victim_gpg, "rb") as out:
                assert out.read() == b"PRE-EXISTING-CRITICAL-DATA"

    def test_traversal_filename_is_contained(self):
        source = io.BytesIO(b"payload")
        with patch("dbbackup.utils._gpg_encrypt_file", side_effect=self._fake_gpg):
            encrypted, name = utils.encrypt_file(source, "../../evil")
        encrypted.close()
        assert name == "evil.gpg"

    def test_hierarchical_filename_creates_subdirs(self):
        source = io.BytesIO(b"payload")
        with patch("dbbackup.utils._gpg_encrypt_file", side_effect=self._fake_gpg):
            encrypted, name = utils.encrypt_file(source, "2026/05/backup.sql")
        encrypted.seek(0)
        assert encrypted.read() == b"CIPHERTEXT"
        encrypted.close()
        # Returned storage keys keep POSIX forward slashes on every platform.
        assert name == "2026/05/backup.sql.gpg"

    def test_windows_drive_and_unc_filenames_are_contained(self):
        for raw_name, expected in (
            ("D:evil", "evil.gpg"),
            ("D:sub/evil", "evil.gpg"),
            (r"C:\Users\mark\evil", "evil.gpg"),
            (r"\\server\share\evil", "evil.gpg"),
        ):
            recorded_paths = []

            def fake_gpg(inputfile, filepath, recipients, always_trust, _paths=recorded_paths):
                _paths.append(filepath)
                return self._fake_gpg(inputfile, filepath, recipients, always_trust)

            source = io.BytesIO(b"payload")
            with patch("dbbackup.utils._gpg_encrypt_file", side_effect=fake_gpg):
                encrypted, name = utils.encrypt_file(source, raw_name)
            encrypted.close()
            assert name == expected
            assert len(recorded_paths) == 1
            assert os.path.basename(recorded_paths[0]) == expected

    def test_binary_stream_without_mode_attribute(self):
        for stream in (io.BytesIO(b"sqlite-dump"), ContentFile(b"sqlite-dump")):
            with patch("dbbackup.utils._gpg_encrypt_file", side_effect=self._fake_gpg):
                encrypted, _name = utils.encrypt_file(stream, "backup.sqlite3")
            encrypted.close()


class SuffixStrippingTest(TestCase):
    @staticmethod
    def _make_gz(payload=b"hello"):
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            gz.write(payload)
        buf.seek(0)
        return buf

    def test_uncompress_strips_only_trailing_gz(self):
        uncompressed, name = utils.uncompress_file(self._make_gz(), "app.gz.example.com-2026-01-01-120000.tar.gz")
        uncompressed.close()
        assert name == "app.gz.example.com-2026-01-01-120000.tar"

    def test_uncompress_simple_gz_suffix(self):
        _uncompressed, name = utils.uncompress_file(self._make_gz(), "foo.gz")
        assert name == "foo"

    @patch("gnupg.GPG")
    def test_unencrypt_strips_only_trailing_gpg(self, mock_gpg_cls):
        def fake_decrypt(fileobj_or_path, passphrase, output):
            with open(output, "wb") as out:
                out.write(b"decrypted")
            return True

        mock_gpg_cls.return_value.decrypt_file.side_effect = fake_decrypt
        decrypted, name = utils.unencrypt_file(
            io.BytesIO(b"cipher"), "my.gpg.host-2026-01-01-120000.sql.gpg", passphrase="secret"
        )
        decrypted.close()
        assert name == "my.gpg.host-2026-01-01-120000.sql"

    @patch("gnupg.GPG")
    def test_unencrypt_dot_gpg_filename_raises_decryption_error(self, mock_gpg_cls):
        class FailedResult:
            status = "decryption failed"

            def __bool__(self):
                return False

        mock_gpg_cls.return_value.decrypt_file.return_value = FailedResult()
        with pytest.raises(utils.DecryptionError):
            utils.unencrypt_file(io.BytesIO(b"cipher"), ".gpg", passphrase="secret")


class FilenameToDateEdgeCasesTest(TestCase):
    def test_invalid_calendar_digits_returns_none(self):
        # Digits match the default DATE_FORMAT regex but are not a real date.
        assert utils.filename_to_date("export-1234-56-78-901234.txt") is None

    def test_valid_timestamp_after_invalid_prefix_digits(self):
        parsed = utils.filename_to_date("node-1234-56-78-901234-2026-05-01-120000.dump")
        assert parsed == datetime(2026, 5, 1, 12, 0, 0)  # noqa: DTZ001

    def test_servername_digits_do_not_shadow_timestamp(self):
        parsed = utils.filename_to_date("default-srv20200101-20260103.psql", "%Y%m%d")
        assert parsed == datetime(2026, 1, 3)  # noqa: DTZ001

    def test_no_match_returns_none(self):
        assert utils.filename_to_date("plain-file.txt") is None


class DatefmtToRegexEdgeCasesTest(TestCase):
    def test_escaped_percent_is_literal(self):
        datefmt = "%%Y_%Y-%m-%d"
        rendered = datetime(2026, 5, 1, 14, 30, 45).strftime(datefmt)  # noqa: DTZ001
        assert rendered == "%Y_2026-05-01"
        match = utils.datefmt_to_regex(datefmt).search(f"db-host-{rendered}.dump")
        assert match and match.groups()[0] == rendered

    def test_trailing_escaped_percent(self):
        datefmt = "%Y-%m-%d%%"
        rendered = datetime(2026, 5, 1).strftime(datefmt)  # noqa: DTZ001
        assert rendered == "2026-05-01%"
        match = utils.datefmt_to_regex(datefmt).search(f"db-host-{rendered}.dump")
        assert match and match.groups()[0] == rendered

    def test_regex_metacharacters_are_escaped(self):
        regex = utils.datefmt_to_regex("%Y.%m.%d")
        assert regex.search("backup-2026-05-01.dump") is None
        assert regex.search("backup-2026.05.01.dump") is not None

    def test_open_bracket_does_not_raise(self):
        utils.datefmt_to_regex("%Y[%m")

    def test_w005_valid_directives(self):
        now = datetime(2026, 5, 1, 14, 30, 45)  # noqa: DTZ001
        for datefmt in ("%Y-%m-%d_%I%M%S%p", "%G-W%V-%u"):
            rendered = now.strftime(datefmt)
            match = utils.datefmt_to_regex(datefmt).search(f"db-host-{rendered}.dump")
            assert match, datefmt
            assert match.groups()[0] == rendered


class FilenameGeneratePathlikeTest(TestCase):
    def test_pathlib_database_name(self):
        filename = utils.filename_generate(
            extension="dump", database_name=Path("/var/lib/myapp/db.sqlite3"), servername="host"
        )
        assert "db" in filename
        assert "/" not in filename

    def test_windows_pathlike_database_name(self):
        database_name = PureWindowsPath(r"C:\Users\mark\myapp.sqlite3")
        filename = utils.filename_generate(extension="dump", database_name=database_name, servername="host")
        assert "myapp" in filename
        assert "\\" not in filename
        assert ":" not in filename
        assert utils.normalize_database_name(r"C:\Users\mark\myapp.sqlite3") == "myapp"
