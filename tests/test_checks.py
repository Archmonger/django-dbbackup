import os
import subprocess
import sys
from unittest.mock import patch

from django.test import TestCase

try:
    from dbbackup import checks
    from dbbackup.apps import DbbackupConfig
except ImportError:
    checks = None


def foobar_func(*args, **kwargs):
    return "foo"


def documented_backup_filename(databasename, servername, datetime, extension, content_type):
    """Exact signature documented in docs/src/configuration.md."""
    return f"{databasename}-{servername}-{datetime}.{extension}"


class ChecksTest(TestCase):
    def setUp(self):
        if checks is None:
            self.skipTest("Test framework has been released in Django 1.7")

    def test_check(self):
        assert not checks.check_settings(DbbackupConfig)

    @patch("dbbackup.checks.settings.HOSTNAME", "")
    def test_hostname_invalid(self):
        expected_errors = [checks.W001]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.STORAGE", "")
    def test_hostname_storage(self):
        expected_errors = [checks.W002]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.FILENAME_TEMPLATE", foobar_func)
    def test_filename_template_is_callable(self):
        assert not checks.check_settings(DbbackupConfig)

    @patch("dbbackup.checks.settings.FILENAME_TEMPLATE", "{datetime}.bak")
    def test_filename_template_is_string(self):
        assert not checks.check_settings(DbbackupConfig)

    @patch("dbbackup.checks.settings.FILENAME_TEMPLATE", "foo.bak")
    def test_filename_template_no_date(self):
        expected_errors = [checks.W003]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.MEDIA_FILENAME_TEMPLATE", foobar_func)
    def test_media_filename_template_is_callable(self):
        assert not checks.check_settings(DbbackupConfig)

    @patch("dbbackup.checks.settings.MEDIA_FILENAME_TEMPLATE", "{datetime}.bak")
    def test_media_filename_template_is_string(self):
        assert not checks.check_settings(DbbackupConfig)

    @patch("dbbackup.checks.settings.MEDIA_FILENAME_TEMPLATE", "foo.bak")
    def test_media_filename_template_no_date(self):
        expected_errors = [checks.W004]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.DATE_FORMAT", "foo@net.pt")
    def test_date_format_warning(self):
        expected_errors = [checks.W005]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.FILENAME_TEMPLATE", "foo/bar-{datetime}.ext")
    def test_db_filename_template_with_slash(self):
        expected_errors = [checks.W007]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.FILENAME_TEMPLATE", lambda **kwargs: "foo/bar")
    def test_db_filename_template_callable_with_slash(self):
        expected_errors = [checks.W007]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.MEDIA_FILENAME_TEMPLATE", "foo/bar-{datetime}.ext")
    def test_media_filename_template_with_slash(self):
        expected_errors = [checks.W008]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors

    @patch("dbbackup.checks.settings.MEDIA_FILENAME_TEMPLATE", lambda **kwargs: "foo/bar")
    def test_media_filename_template_callable_with_slash(self):
        expected_errors = [checks.W008]
        errors = checks.check_settings(DbbackupConfig)
        assert expected_errors == errors


class ChecksCallableConventionTest(TestCase):
    def setUp(self):
        if checks is None:
            self.skipTest("Test framework has been released in Django 1.7")

    @patch("dbbackup.checks.settings.FILENAME_TEMPLATE", documented_backup_filename)
    def test_callable_template_receives_keyword_arguments(self):
        # Documented contract: the callable receives the parameters as keyword
        # arguments, the same convention as utils.filename_generate().
        assert not checks.check_settings(DbbackupConfig)

    @patch("dbbackup.checks.settings.MEDIA_FILENAME_TEMPLATE", documented_backup_filename)
    def test_media_callable_template_receives_keyword_arguments(self):
        assert not checks.check_settings(DbbackupConfig)


class ChecksRegistrationTest(TestCase):
    def test_dbbackup_checks_registered_after_app_ready(self):
        """DbbackupConfig.ready() must import dbbackup.checks so the W00x system
        checks are registered with Django's check framework and actually run.

        Executed in a subprocess because this test module imports dbbackup.checks
        at import time, which would register the checks in-process anyway.
        """
        code = (
            "import django; django.setup();"
            "from django.core.checks.registry import registry;"
            "registered = any("
            "getattr(check, '__module__', '').startswith('dbbackup')"
            "for check in registry.get_checks());"
            "import dbbackup.settings as dbs; dbs.HOSTNAME = '';"
            "w001 = 'dbbackup.W001' in {getattr(e, 'id', '') for e in registry.run_checks()};"
            "print(registered, w001)"
        )
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
            cwd=repo_root,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings"},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "True True"
