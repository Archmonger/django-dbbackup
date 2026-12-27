"""
List backups.
"""

from django.core.management.base import CommandError

from dbbackup import utils
from dbbackup.management.commands._base import BaseDbBackupCommand, make_option
from dbbackup.storage import get_storage

ROW_TEMPLATE = "{name:40} {datetime:20}"
FILTER_KEYS = ("encrypted", "compressed", "content_type", "database")


class Command(BaseDbBackupCommand):
    option_list = (
        make_option("-d", "--database", help="Filter by database name"),
        make_option(
            "-z",
            "--compressed",
            help="Exclude non-compressed",
            action="store_true",
            default=None,
            dest="compressed",
        ),
        make_option(
            "-Z",
            "--not-compressed",
            help="Exclude compressed",
            action="store_false",
            default=None,
            dest="compressed",
        ),
        make_option(
            "-e",
            "--encrypted",
            help="Exclude non-encrypted",
            action="store_true",
            default=None,
            dest="encrypted",
        ),
        make_option(
            "-E",
            "--not-encrypted",
            help="Exclude encrypted",
            action="store_false",
            default=None,
            dest="encrypted",
        ),
        make_option(
            "-c",
            "--content-type",
            help="Filter by content type 'db' or 'media'",
            choices=("db", "media"),
        ),
    )

    def handle(self, **options):
        self.quiet = options.get("quiet")
        content_type = options.get("content_type")
        if content_type is not None and content_type not in ("db", "media"):
            # argparse `choices` rejects CLI input, but call_command() can
            # bypass it; raise a proper CommandError instead of letting the
            # storage layer raise a bare TypeError (regression).
            raise CommandError(f"Invalid content type '{content_type}'; must be 'db' or 'media'.")
        self.storage = get_storage()
        files_attr = self.get_backup_attrs(options)
        if not self.quiet:
            title = ROW_TEMPLATE.format(name="Name", datetime="Datetime")
            self.stdout.write(title)
        for file_attr in files_attr:
            row = ROW_TEMPLATE.format(**file_attr)
            self.stdout.write(row)

    def get_backup_attrs(self, options):
        filters = {k: v for k, v in options.items() if k in FILTER_KEYS}
        filenames = self.storage.list_backups(**filters)
        backups = []
        for filename in filenames:
            file_date = utils.filename_to_date(filename)
            backups.append({
                "datetime": file_date.strftime("%x %X") if file_date is not None else "Unknown",
                "name": filename,
            })
        return backups
