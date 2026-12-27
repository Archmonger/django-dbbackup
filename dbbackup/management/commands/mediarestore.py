"""
Restore media files.
"""

import ntpath
import posixpath
import tarfile

from dbbackup import utils
from dbbackup.management.commands._base import BaseDbBackupCommand, make_option
from dbbackup.signals import post_media_restore, pre_media_restore
from dbbackup.storage import get_storage, get_storage_class


def normalize_media_path(name):
    """Normalize an archive member name to a POSIX-style relative path.

    Backslashes are converted to ``/`` and harmless leading ``./`` prefixes
    (from standard ``tar -C media .`` archives) are stripped while leaving
    bare ``.`` untouched so :func:`is_safe_media_path` rejects it.
    """
    normalized = str(name).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def is_safe_media_path(name):
    """
    Return ``True`` only if ``name`` is a safe relative path inside the
    media storage: not absolute, no Windows drive prefix, no ``.``, ``..``
    or empty components.

    Members failing this check must be rejected *before* any destructive
    operation (``exists()``/``delete()``) or write (``save()``) happens.
    """
    if not name or name in (".", ".."):
        return False
    if posixpath.isabs(name) or ntpath.isabs(name) or ntpath.splitdrive(name)[0]:
        return False
    return all(part not in ("", ".", "..") for part in name.split("/"))


class Command(BaseDbBackupCommand):
    help = """Restore a media backup from storage, encrypted and/or
    compressed."""
    content_type = "media"

    option_list = (
        make_option(
            "-i",
            "--input-filename",
            action="store",
            help="Specify filename to backup from",
        ),
        make_option("-I", "--input-path", help="Specify path on local filesystem to backup from"),
        make_option(
            "-s",
            "--servername",
            help="If backup file is not specified, filter the existing ones with the given servername",
        ),
        make_option(
            "-e",
            "--decrypt",
            default=False,
            action="store_true",
            help="Decrypt data before restoring",
        ),
        make_option("-p", "--passphrase", default=None, help="Passphrase for decrypt file"),
        make_option(
            "-z",
            "--uncompress",
            action="store_true",
            help="Uncompress gzip data before restoring",
        ),
        make_option("-r", "--replace", help="Replace existing files", action="store_true"),
    )

    def handle(self, *args, **options):
        """Django command handler."""
        self.verbosity = int(options.get("verbosity", "1"))
        self.quiet = options.get("quiet")
        self._set_logger_level()

        self.servername = options.get("servername")
        self.decrypt = options.get("decrypt")
        self.uncompress = options.get("uncompress")

        self.filename = options.get("input_filename")
        self.path = options.get("input_path")

        self.replace = options.get("replace")
        self.passphrase = options.get("passphrase")
        self.interactive = options.get("interactive")

        self.storage = get_storage()
        self.media_storage = get_storage_class()()
        self._restore_backup()

    def _upload_file(self, name, media_file):
        name = normalize_media_path(name)
        if not is_safe_media_path(name):
            # Reject unsafe member names BEFORE any destructive operation.
            self.logger.warning("Skipping unsafe archive member path: %s", name)
            return
        if self.media_storage.exists(name):
            if not self.replace:
                return
            self.media_storage.delete(name)
            self.logger.info("%s deleted", name)
        self.media_storage.save(name, media_file)
        self.logger.info("%s uploaded", name)

    def _restore_backup(self):
        self.logger.info("Restoring backup for media files")
        input_filename, input_file = self._get_backup_file(servername=self.servername)
        # Preserve the original backup filename across decrypt/uncompress so
        # pre_media_restore and post_media_restore report the same name
        # consistently with dbrestore.
        signal_filename = input_filename
        try:
            self.logger.info("Restoring: %s", input_filename)

            if self.decrypt:
                unencrypted_file, input_filename = utils.unencrypt_file(input_file, input_filename, self.passphrase)
                input_file.close()
                input_file = unencrypted_file
            if self.uncompress:
                uncompressed_file, input_filename = utils.uncompress_file(input_file, input_filename)
                input_file.close()
                input_file = uncompressed_file

            self.logger.debug("Backup size: %s", utils.handle_size(input_file))
            if self.interactive:
                self._ask_confirmation()

            # Send pre_media_restore signal only once the restore is actually
            # going to happen (i.e. after the confirmation prompt), so that
            # cancelled restores don't emit it.
            pre_media_restore.send(
                sender=self.__class__,
                filename=signal_filename,
                servername=self.servername,
                storage=self.storage,
            )

            input_file.seek(0)
            tar_file = tarfile.open(fileobj=input_file, mode="r:")
            try:
                # Restore file 1 by 1
                for media_file_info in tar_file:
                    if not media_file_info.isfile():
                        # Skip directories, symlinks, hardlinks, devices and
                        # other non-regular members instead of crashing on
                        # them (extractfile() on links may raise or recurse).
                        self.logger.debug("Skipping non-regular archive member: %s", media_file_info.path)
                        continue
                    media_file = tar_file.extractfile(media_file_info)
                    if media_file is None:
                        continue
                    with media_file:
                        self._upload_file(media_file_info.path, media_file)
            finally:
                tar_file.close()
        finally:
            input_file.close()

        # Send post_media_restore signal
        post_media_restore.send(
            sender=self.__class__,
            filename=signal_filename,
            servername=self.servername,
            storage=self.storage,
        )
