import logging

from django.utils.log import AdminEmailHandler


class DbbackupAdminEmailHandler(AdminEmailHandler):
    def send_mail(self, subject, message, *args, **kwargs):
        from dbbackup import utils

        connection = self._resolve_connection()
        if connection is None:
            # No connection resolved (Django 6.1+ mailers framework): let
            # mail_admins build a default connection and send silently.
            kwargs["fail_silently"] = True
        else:
            # The connection is built with fail_silently=True, so sending
            # stays silent. Django 6.1+ raises TypeError when fail_silently
            # is combined with a connection, so rely on the connection's own
            # fail-silent setting and don't pass fail_silently here.
            kwargs.setdefault("connection", connection)
        utils.mail_admins(subject, message, *args, **kwargs)

    def _resolve_connection(self):
        """Build the email connection, honoring ``email_backend``.

        Django <= 6.0 exposes ``AdminEmailHandler.connection()`` for this.
        Django 6.1 removed that method, so resolve the connection from the
        configured backend the same way the parent ``send_mail()`` does there.
        """
        connection = getattr(self, "connection", None)
        if callable(connection):
            return connection()
        # Django >= 6.1: ``connection()`` no longer exists. Mirror the parent's
        # resolution: when the mailers framework is not configured, build a
        # connection from ``email_backend``; otherwise there is no legacy
        # connection to build and ``mail_admins`` falls back to the default.
        from django.core import mail

        mailers = getattr(mail, "mailers", None)
        if mailers is not None and getattr(mailers, "_is_configured", False):
            return None
        return mail.get_connection(backend=self.email_backend, fail_silently=True)


class MailEnabledFilter(logging.Filter):
    def filter(self, record):
        from dbbackup.settings import SEND_EMAIL

        return SEND_EMAIL


def load():
    logger = logging.getLogger("dbbackup")
    if logger.handlers or logger.level != logging.NOTSET:
        # Respect an existing configuration: when the user configured this
        # logger (e.g. through settings.LOGGING, which Django applies before
        # apps are populated), do not override its handlers or level.
        return

    mail_admins_handler = DbbackupAdminEmailHandler(include_html=True)
    mail_admins_handler.setLevel(logging.ERROR)
    mail_admins_handler.addFilter(MailEnabledFilter())

    logger.setLevel(logging.INFO)
    logger.handlers = [mail_admins_handler]
