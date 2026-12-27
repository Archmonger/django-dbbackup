import logging
from typing import ClassVar
from unittest.mock import patch

from django.core import mail
from django.core.mail.backends.base import BaseEmailBackend
from django.test import TestCase
from testfixtures import log_capture

from dbbackup import log


class LoggerDefaultTestCase(TestCase):
    @log_capture()
    def test_root(self, captures):
        logger = logging.getLogger()
        logger.debug("a noise")
        logger.info("a message")
        logger.warning("a warning")
        logger.error("an error")
        logger.critical("a critical error")
        captures.check(
            ("root", "DEBUG", "a noise"),
            ("root", "INFO", "a message"),
            ("root", "WARNING", "a warning"),
            ("root", "ERROR", "an error"),
            ("root", "CRITICAL", "a critical error"),
        )

    @log_capture()
    def test_django(self, captures):
        logger = logging.getLogger("django")
        logger.debug("a noise")
        logger.info("a message")
        logger.warning("a warning")
        logger.error("an error")
        logger.critical("a critical error")
        # Django >= 1.9 behavior (since we support Django 4.2+)
        captures.check(
            ("django", "INFO", "a message"),
            ("django", "WARNING", "a warning"),
            ("django", "ERROR", "an error"),
            ("django", "CRITICAL", "a critical error"),
        )

    @log_capture()
    def test_dbbackup(self, captures):
        logger = logging.getLogger("dbbackup")
        logger.debug("a noise")
        logger.info("a message")
        logger.warning("a warning")
        logger.error("an error")
        logger.critical("a critical error")
        captures.check(
            ("dbbackup", "INFO", "a message"),
            ("dbbackup", "WARNING", "a warning"),
            ("dbbackup", "ERROR", "an error"),
            ("dbbackup", "CRITICAL", "a critical error"),
        )

    @log_capture()
    def test_dbbackup_storage(self, captures):
        logger = logging.getLogger("dbbackup.storage")
        logger.debug("a noise")
        logger.info("a message")
        logger.warning("a warning")
        logger.error("an error")
        logger.critical("a critical error")
        captures.check(
            ("dbbackup.storage", "INFO", "a message"),
            ("dbbackup.storage", "WARNING", "a warning"),
            ("dbbackup.storage", "ERROR", "an error"),
            ("dbbackup.storage", "CRITICAL", "a critical error"),
        )

    @log_capture()
    def test_other_module(self, captures):
        logger = logging.getLogger("os.path")
        logger.debug("a noise")
        logger.info("a message")
        logger.warning("a warning")
        logger.error("an error")
        logger.critical("a critical error")
        captures.check(
            ("os.path", "DEBUG", "a noise"),
            ("os.path", "INFO", "a message"),
            ("os.path", "WARNING", "a warning"),
            ("os.path", "ERROR", "an error"),
            ("os.path", "CRITICAL", "a critical error"),
        )


class DbbackupAdminEmailHandlerTest(TestCase):
    def setUp(self):
        self.logger = logging.getLogger("dbbackup")

    @patch("dbbackup.settings.SEND_EMAIL", True)
    def test_send_mail(self):
        # Test mail error
        msg = "Super msg"
        self.logger.error(msg)
        assert mail.outbox[0].subject == "[dbbackup] ERROR: Super msg"
        # Test don't mail below
        self.logger.warning(msg)
        assert len(mail.outbox) == 1

    @patch("dbbackup.settings.SEND_EMAIL", False)
    def test_send_mail_is_false(self):
        msg = "Super msg"
        self.logger.error(msg)
        assert len(mail.outbox) == 0


class MailEnabledFilterTest(TestCase):
    @patch("dbbackup.settings.SEND_EMAIL", True)
    def test_filter_is_true(self):
        filter_ = log.MailEnabledFilter()
        assert filter_.filter("foo")

    @patch("dbbackup.settings.SEND_EMAIL", False)
    def test_filter_is_false(self):
        filter_ = log.MailEnabledFilter()
        assert not filter_.filter("foo")


class LoggerCustomConfigTestCase(TestCase):
    """log.load() must not overwrite a user-configured 'dbbackup' logger.

    Django applies settings.LOGGING before apps are populated, so by the time
    DbbackupConfig.ready() calls log.load() the user's configuration is already
    in place and must be preserved.
    """

    def setUp(self):
        self.logger = logging.getLogger("dbbackup")
        self._saved_handlers = list(self.logger.handlers)
        self._saved_level = self.logger.level

    def tearDown(self):
        self.logger.handlers = self._saved_handlers
        self.logger.setLevel(self._saved_level)

    def test_load_preserves_user_handlers_and_level(self):
        user_handler = logging.NullHandler()
        self.logger.handlers = [user_handler]
        self.logger.setLevel(logging.DEBUG)

        log.load()

        assert self.logger.handlers == [user_handler]
        assert self.logger.level == logging.DEBUG

    def test_load_applies_default_when_logger_unconfigured(self):
        self.logger.handlers = []
        self.logger.setLevel(logging.NOTSET)

        log.load()

        assert self.logger.level == logging.INFO
        assert len(self.logger.handlers) == 1
        assert isinstance(self.logger.handlers[0], log.DbbackupAdminEmailHandler)


class RecordingEmailBackend(BaseEmailBackend):
    """Email backend that records messages instead of delivering them."""

    sent_messages: ClassVar[list] = []

    def send_messages(self, email_messages):
        type(self).sent_messages.extend(email_messages)
        return len(email_messages)


class DbbackupAdminEmailHandlerEmailBackendTest(TestCase):
    @patch("dbbackup.settings.SEND_EMAIL", True)
    @patch("dbbackup.settings.ADMINS", ["admin@example.com"])
    def test_custom_email_backend_receives_message(self):
        RecordingEmailBackend.sent_messages = []
        handler = log.DbbackupAdminEmailHandler(include_html=True, email_backend="tests.test_log.RecordingEmailBackend")
        record = logging.LogRecord(
            name="dbbackup",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Backup failed",
            args=(),
            exc_info=None,
        )
        handler.emit(record)
        assert len(RecordingEmailBackend.sent_messages) == 1
