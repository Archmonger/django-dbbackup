"""Apps for DBBackup"""

from django.apps import AppConfig
from django.utils.translation import gettext_lazy

from dbbackup import log


class DbbackupConfig(AppConfig):
    """
    Config for DBBackup application.
    """

    name = "dbbackup"
    label = "dbbackup"
    verbose_name = gettext_lazy("Backup and restore")
    default_auto_field = "django.db.models.AutoField"

    def ready(self):
        # Import the checks module so the dbbackup system checks (W001-W008)
        # are registered with Django's check framework.
        from dbbackup import checks  # noqa: F401

        log.load()
