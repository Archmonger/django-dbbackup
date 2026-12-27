import logging

from django.utils.log import AdminEmailHandler


class DbbackupAdminEmailHandler(AdminEmailHandler):
    def send_mail(self, subject, message, *args, **kwargs):
        from dbbackup import utils

        kwargs["fail_silently"] = True
        kwargs.setdefault("connection", self.connection())
        utils.mail_admins(subject, message, *args, **kwargs)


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
