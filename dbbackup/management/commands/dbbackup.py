"""
Command for backup database.
"""

import json
import warnings

from django.core.files.base import ContentFile
from django.core.management.base import CommandError

from dbbackup import settings, utils
from dbbackup.db.base import BaseCommandDBConnector, get_connector
from dbbackup.management.commands._base import BaseDbBackupCommand, make_option
from dbbackup.signals import post_backup, pre_backup
from dbbackup.storage import StorageError, get_storage


class Command(BaseDbBackupCommand):
    help = "Backup a database, encrypt and/or compress."
    content_type = "db"
    dump_options = None
    dump_suffix = None

    option_list = (
        *BaseDbBackupCommand.option_list,
        make_option(
            "-c", "--clean", dest="clean", action="store_true", default=False, help="Clean up old backup files"
        ),
        make_option(
            "-d", "--database", help="Database(s) to backup specified by key separated by commas(default: all)"
        ),
        make_option("-s", "--servername", help="Specify server name to include in backup filename"),
        make_option("-z", "--compress", action="store_true", default=False, help="Compress the backup files"),
        make_option("-e", "--encrypt", action="store_true", default=False, help="Encrypt the backup files"),
        make_option("-o", "--output-filename", default=None, help="Specify filename on storage"),
        make_option(
            "-O",
            "--output-path",
            default=None,
            help="Specify where to store backup (local filesystem path or S3 URI like s3://bucket/path/)",
        ),
        make_option("-x", "--exclude-tables", default=None, help="Exclude tables from backup"),
        make_option(
            "-n",
            "--schema",
            action="append",
            default=[],
            help="Specify schema(s) to backup. Can be used multiple times.",
        ),
        make_option(
            "--dump-options",
            default=None,
            help=(
                "Additional options passed to the database dump command "
                "(command-line connectors only; overrides DBBACKUP_CONNECTORS DUMP_OPTIONS). "
                "Use '=' for values starting with '-', e.g. --dump-options='--no-owner'."
            ),
        ),
        make_option(
            "--dump-suffix",
            default=None,
            help=(
                "Deprecated: use --dump-options instead. "
                "Additional suffix arguments appended to the database dump command."
            ),
        ),
    )

    @utils.email_uncaught_exception
    def handle(self, **options):
        self.verbosity = options.get("verbosity")
        self.quiet = options.get("quiet")
        self._set_logger_level()

        self.clean = options.get("clean")

        self.servername = options.get("servername")
        self.compress = options.get("compress")
        self.encrypt = options.get("encrypt")

        self.filename = options.get("output_filename")
        self.path = options.get("output_path")
        self.exclude_tables = options.get("exclude_tables")
        self.storage = get_storage()
        self.schemas = options.get("schema")
        self.dump_options = options.get("dump_options")
        self.dump_suffix = options.get("dump_suffix")
        if self.dump_options is not None and self.dump_suffix is not None:
            msg = "Cannot combine --dump-options with deprecated --dump-suffix. Use --dump-options only."
            raise CommandError(msg)
        self._warned_cli_dump_suffix = False
        if self.dump_suffix is not None:
            warnings.warn(
                "--dump-suffix is deprecated and will be removed in a future release. Use --dump-options instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            self._warned_cli_dump_suffix = True

        self.database = options.get("database") or ""

        database_keys = self._get_database_keys()
        if self.path and len(database_keys) > 1:
            # A single --output-path target would be silently overwritten by
            # every database's backup (regression: multi-DB + --output-path).
            msg = (
                "The --output-path option cannot be used with multiple databases "
                "because each backup would overwrite the previous one. "
                "Back up the databases separately or omit --output-path."
            )
            raise CommandError(msg)

        for database_key in database_keys:
            self.connector = get_connector(database_key)
            if self.connector and self.exclude_tables:
                # Filter out empty items so trailing/double commas don't
                # inject an empty table name into the exclude list.
                excluded = [t for t in self.exclude_tables.replace(" ", "").split(",") if t]
                self.connector.exclude.extend(excluded)
            database = self.connector.settings
            try:
                self._save_new_backup(database)
                if self.clean:
                    self._cleanup_old_backups(database=database_key, servername=self.servername)
            except StorageError as err:
                raise CommandError(err) from err

    def _get_database_keys(self):
        """
        Get the list of database keys to backup.

        Returns the databases specified by the -d/--database option,
        or falls back to the DBBACKUP_DATABASES setting if no option is provided.
        """
        if self.database:
            # Split by comma and filter out empty strings to prevent
            # get_connector('') from being called, which would fall back
            # to the 'default' database and ignore DBBACKUP_DATABASES
            return [key.strip() for key in self.database.split(",") if key.strip()]
        return settings.DATABASES

    def _save_metadata(self, filename, local=False):
        """
        Save metadata file for the backup.
        """
        metadata = {
            "engine": self.connector.connection.settings_dict["ENGINE"],
            "connector": f"{self.connector.__module__}.{self.connector.__class__.__name__}",
        }
        metadata_filename = f"{filename}.metadata"

        # Load custom metadata if configured
        user_metadata = utils.get_user_metadata(metadata)
        metadata.update(user_metadata)

        metadata_content = json.dumps(metadata)

        if local:
            self.logger.info("Writing metadata file to %s", metadata_filename)
            with open(metadata_filename, "w") as fd:
                fd.write(metadata_content)
        else:
            metadata_file = ContentFile(metadata_content.encode("utf-8"))
            self.write_to_storage(metadata_file, metadata_filename)

    def _save_new_backup(self, database):
        """
        Save a new backup file.
        """
        self.logger.info("Backing Up Database: %s", database["NAME"])

        if self.dump_options is not None:
            if isinstance(self.connector, BaseCommandDBConnector):
                self.connector.dump_options = self.dump_options
                self.connector.dump_suffix = ""
            else:
                self.logger.warning(
                    "--dump-options is only supported by command-line connectors; ignoring for %s.",
                    self.connector.__class__.__name__,
                )
        elif self.dump_suffix is not None:
            if isinstance(self.connector, BaseCommandDBConnector):
                self.connector.dump_suffix = self.dump_suffix
                if getattr(self, "_warned_cli_dump_suffix", False):
                    self.connector._warned_deprecations.add("dump_suffix")
            else:
                self.logger.warning(
                    "--dump-suffix is only supported by command-line connectors; ignoring for %s.",
                    self.connector.__class__.__name__,
                )

        # Send pre_backup signal
        pre_backup.send(
            sender=self.__class__,
            database=database,
            connector=self.connector,
            servername=self.servername,
        )

        # Get backup, schema and name
        filename = self.connector.generate_filename(self.servername)

        if self.schemas:
            self.connector.schemas = self.schemas

        outputfile = self.connector.create_dump()

        # Apply trans
        if self.compress:
            compressed_file, filename = utils.compress_file(outputfile, filename)
            # The dump has been fully consumed by compression; release it.
            outputfile.close()
            outputfile = compressed_file

        if self.encrypt:
            encrypted_file, filename = utils.encrypt_file(outputfile, filename)
            # The intermediate file has been fully consumed by encryption; release it.
            outputfile.close()
            outputfile = encrypted_file

        # Set file name
        filename = self.filename or filename
        self.logger.debug("Backup size: %s", utils.handle_size(outputfile))

        # Store backup
        outputfile.seek(0)

        if self.path is None:
            # Storage backends may retain the given file object, so the
            # backup file is intentionally not closed here.  Closing it
            # would break storage that re-reads the saved content (and the
            # in-memory test storage double); real backends consume the
            # content synchronously but may keep a reference to it.
            saved_filename = self.write_to_storage(outputfile, filename)
            if isinstance(saved_filename, str) and saved_filename:
                filename = saved_filename
            signal_filename = filename
            self._save_metadata(filename)
        elif self.path.startswith("s3://"):
            # Handle S3 URIs through storage backend
            saved_filename = self.write_to_storage(outputfile, self.path)
            if isinstance(saved_filename, str) and saved_filename:
                signal_filename = saved_filename
            else:
                signal_filename = self.path
            self._save_metadata(signal_filename)
        else:
            signal_filename = self.path
            self.write_local_file(outputfile, self.path)
            self._save_metadata(self.path, local=True)
            # write_local_file has fully consumed the file; release it.
            outputfile.close()

        # Send post_backup signal
        post_backup.send(
            sender=self.__class__,
            database=database,
            connector=self.connector,
            servername=self.servername,
            filename=signal_filename,
            storage=self.storage,
        )
