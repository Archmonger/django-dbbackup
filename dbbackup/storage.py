"""
Utils for handle files.
"""

import contextlib
import inspect
import logging
import string
from datetime import datetime, timezone

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured

from dbbackup import settings, utils


def get_storage(path=None, options=None):
    """
    Get the specified storage configured with options.

    :param path: Path in Python dot style to module containing the storage
                 class. If empty settings.STORAGES["dbbackup"] will be used.
    :type path: ``str``

    :param options: Parameters for configure the storage. If empty,
                    settings.STORAGES["dbbackup"]["OPTIONS"] will be used;
                    otherwise these options take precedence over it.
    :type options: ``dict``

    :return: Storage configured
    :rtype: :class:`.Storage`
    """
    path = path or settings.STORAGE
    if not path:
        msg = 'You must specify a storage class using settings.STORAGES["dbbackup"] settings.'
        raise ImproperlyConfigured(msg)
    return Storage(path, **(options or {}))


class StorageError(Exception):
    pass


class Storage:
    """
    This object make high-level storage operations for upload/download or
    list and filter files. It uses a Django storage object for low-level
    operations.
    """

    @property
    def logger(self):
        if not hasattr(self, "_logger"):
            self._logger = logging.getLogger("dbbackup.storage")
        return self._logger

    def __init__(self, storage_path=None, **options):
        """
        Initialize a Django Storage instance with given options.

        Explicit ``options`` take precedence over ``settings.STORAGE_OPTIONS``,
        which is only used when no options are given.

        :param storage_path: Path to a Django Storage class with dot style
                             If ``None``, ``settings.STORAGES["dbbackup"]`` will
                             be used.
        :type storage_path: str
        """
        self._storage_path = storage_path or settings.STORAGE
        if options:
            options = {key.lower(): value for key, value in options.items()}
        else:
            # Settings options are only a fallback: merging them on top of the
            # caller's options silently overrode explicit values and leaked
            # backend-specific kwargs (e.g. an S3 ``bucket_name``) into other
            # storage classes.
            options = {key.lower(): value for key, value in settings.STORAGE_OPTIONS.items()}
        self.storageCls = get_storage_class(self._storage_path)
        self.storage = self.storageCls(**self._backend_init_options(options))
        self.name = self.storageCls.__name__

    def _backend_init_options(self, options):
        """
        Return ``options`` for the backend constructor, requesting overwrite
        semantics from backends that support them.

        Django's ``FileSystemStorage`` since 6.0 renames a file instead of
        overwriting it when the target name already exists. Backup filenames
        are deterministic -- the same generated name means the same backup
        slot, keeping its ``<name>.metadata`` sidecar paired -- so overwrite
        is requested unless the caller configured it explicitly.
        """
        if "allow_overwrite" in options:
            return options
        try:
            # Inspect ``__init__`` directly: ``@deconstructible`` masks the
            # class-level signature as ``(*args, **kwargs)``.
            parameters = inspect.signature(self.storageCls.__init__).parameters
        except (TypeError, ValueError):  # pragma: no cover
            return options
        if "allow_overwrite" in parameters:
            return {**options, "allow_overwrite": True}
        return options

    def __str__(self):
        return f"dbbackup-{self.storage.__str__()}"

    def delete_file(self, filepath):
        self.logger.debug("Deleting file %s", filepath)
        self.storage.delete(name=filepath)

    def list_directory(self, path=""):
        return [self._normalize_listed_name(name) for name in self.storage.listdir(path)[1]]

    def write_file(self, filehandle, filename):
        """
        Write ``filehandle`` to ``filename``.

        :returns: The name the file was actually saved under, which a storage
                  backend may alter (e.g. to avoid collisions), so callers can
                  pair sidecar files such as ``<name>.metadata`` with the real
                  backup name.
        """
        self.logger.debug("Writing file %s", filename)
        return self.storage.save(name=filename, content=filehandle)

    def read_file(self, filepath):
        self.logger.debug("Reading file %s", filepath)
        file_ = self.storage.open(name=filepath, mode="rb")
        if not getattr(file_, "name", None):
            file_.name = filepath
        return file_

    def list_backups(
        self,
        encrypted=None,
        compressed=None,
        content_type=None,
        database=None,
        servername=None,
    ):
        """
        List stored files except given filter. If filter is None, it won't be
        used. ``content_type`` must be ``'db'`` for database backups or
        ``'media'`` for media backups.

        :param encrypted: Filter by encrypted or not
        :type encrypted: ``bool`` or ``None``

        :param compressed: Filter by compressed or not
        :type compressed: ``bool`` or ``None``

        :param content_type: Filter by media or database backup, must be
                             ``'db'`` or ``'media'``

        :type content_type: ``str`` or ``None``

        :param database: Filter by source database's name
        :type: ``str`` or ``None``

        :param servername: Filter by source server's name
        :type: ``str`` or ``None``

        :returns: List of files
        :rtype: ``list`` of ``str``
        """
        if content_type not in ("db", "media", None):
            msg = f"Bad content_type {content_type}, must be 'db', 'media', or None"
            raise TypeError(msg)
        # Only files whose name embeds a valid backup date are backups;
        # unrelated files in the same directory (including ones whose digits
        # only resemble the date format) are ignored.
        files = []
        servername_regex_cache = {}
        for name in self.list_directory():
            # Exclude metadata files
            if name.endswith(".metadata"):
                continue
            parts = self._backup_filename_parts(name)
            if parts is None:
                continue
            prefix, suffix = parts
            tokens = self._extension_tokens(suffix)
            if encrypted is not None and ("gpg" in tokens) != encrypted:
                continue
            if compressed is not None and ("gz" in tokens) != compressed:
                continue
            # Media backups use a "tar" extension token; checking tokens (not
            # plain substrings) keeps hostnames such as "web.target.internal"
            # from being misclassified.
            is_media = "tar" in tokens
            if content_type == "media" and not is_media:
                continue
            if content_type == "db" and is_media:
                continue
            if database and database not in name:
                continue
            if servername and not self._matches_servername_filter(
                name, prefix, servername, is_media, database, servername_regex_cache
            ):
                continue
            files.append(name)
        if database:
            files = self._exclude_other_databases(files, database, servername)
        return files

    def get_latest_backup(
        self,
        encrypted=None,
        compressed=None,
        content_type=None,
        database=None,
        servername=None,
    ):
        """
        Return the latest backup file name.

        :param encrypted: Filter by encrypted or not
        :type encrypted: ``bool`` or ``None``

        :param compressed: Filter by compressed or not
        :type compressed: ``bool`` or ``None``

        :param content_type: Filter by media or database backup, must be
                             ``'db'`` or ``'media'``

        :type content_type: ``str`` or ``None``

        :param database: Filter by source database's name
        :type: ``str`` or ``None``

        :param servername: Filter by source server's name
        :type: ``str`` or ``None``

        :returns: Most recent file
        :rtype: ``str``

        :raises: FileNotFound: If no backup file is found
        """
        files = self.list_backups(
            encrypted=encrypted,
            compressed=compressed,
            content_type=content_type,
            database=database,
            servername=servername,
        )
        if not files:
            msg = "There's no backup file available."
            raise StorageError(msg)
        return max(files, key=self._filename_to_date_or_min)

    def get_older_backup(
        self,
        encrypted=None,
        compressed=None,
        content_type=None,
        database=None,
        servername=None,
    ):
        """
        Return the older backup's file name.

        :param encrypted: Filter by encrypted or not
        :type encrypted: ``bool`` or ``None``

        :param compressed: Filter by compressed or not
        :type compressed: ``bool`` or ``None``

        :param content_type: Filter by media or database backup, must be
                             ``'db'`` or ``'media'``

        :type content_type: ``str`` or ``None``

        :param database: Filter by source database's name
        :type: ``str`` or ``None``

        :param servername: Filter by source server's name
        :type: ``str`` or ``None``

        :returns: Older file
        :rtype: ``str``

        :raises: FileNotFound: If no backup file is found
        """
        files = self.list_backups(
            encrypted=encrypted,
            compressed=compressed,
            content_type=content_type,
            database=database,
            servername=servername,
        )
        if not files:
            msg = "There's no backup file available."
            raise StorageError(msg)
        return min(files, key=self._filename_to_date_or_min)

    def clean_old_backups(
        self,
        encrypted=None,
        compressed=None,
        content_type=None,
        database=None,
        servername=None,
        keep_number=None,
    ):
        """
        Delete olders backups and hold the number defined.

        :param encrypted: Filter by encrypted or not
        :type encrypted: ``bool`` or ``None``

        :param compressed: Filter by compressed or not
        :type compressed: ``bool`` or ``None``

        :param content_type: Filter by media or database backup, must be
                             ``'db'`` or ``'media'``

        :type content_type: ``str`` or ``None``

        :param database: Filter by source database's name
        :type: ``str`` or ``None``

        :param servername: Filter by source server's name
        :type: ``str`` or ``None``

        :param keep_number: Number of files to keep, other will be deleted
        :type keep_number: ``int`` or ``None``
        """
        if keep_number is None:
            # ``content_type=None`` covers database and media backups alike:
            # use the general CLEANUP_KEEP limit instead of the (usually
            # smaller) media one, which would silently delete database backups.
            if content_type == "media":
                keep_number = settings.CLEANUP_KEEP_MEDIA
            else:
                keep_number = settings.CLEANUP_KEEP
        keep_filter = settings.CLEANUP_KEEP_FILTER
        files = self.list_backups(
            encrypted=encrypted,
            compressed=compressed,
            content_type=content_type,
            database=database,
            servername=servername,
        )
        files = sorted(files, key=self._filename_to_date_or_min, reverse=True)
        files_to_delete = [fi for i, fi in enumerate(files) if i >= keep_number]
        for filename in files_to_delete:
            if keep_filter(filename):
                continue
            self.delete_file(filename)

            metadata_filename = f"{filename}.metadata"
            if self.storage.exists(metadata_filename):
                self.delete_file(metadata_filename)

    @staticmethod
    def _exclude_other_databases(files: list[str], database: str, servername: str | None = None) -> list[str]:
        """
        Exclude files that belong to another configured database even though their name contains ``database``.
        For example, ``app`` is also in the filenames of a database ``app_archive`` or a server ``web-app``.
        """
        # ``listbackups --database`` also accepts a part of an alias
        if not files or database not in django_settings.DATABASES:
            return files
        # The filenames of a custom function or template without {databasename} can't be mapped to a database
        template = settings.FILENAME_TEMPLATE
        if callable(template):
            return files
        try:
            field_names = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError:
            return files
        if "databasename" not in field_names:
            return files

        def _rendered_alias_len(alias: str) -> int:
            return len(utils.REG_FILENAME_CLEAN.sub("-", utils.normalize_database_name(alias)).strip("-"))

        aliases = [(alias, _rendered_alias_len(alias)) for alias in django_settings.DATABASES]
        target_len = _rendered_alias_len(database)

        if "servername" in field_names:
            known_server = servername or settings.HOSTNAME
            servers = (known_server, None) if known_server is not None else (None,)
        else:
            servers = (None,)

        # A filename can fit more than one database, such as "app-web-1-..." for "app" and "app-web". A match with
        # the known server name is the best one, then the longest alias.
        passes = [
            [(alias, alias_len, utils.database_filename_regex(alias, server)) for alias, alias_len in aliases]
            for server in servers
        ]

        filtered = []
        for filename in files:
            excluded = False
            for compiled in passes:
                matches = [(alias, alias_len) for alias, alias_len, rx in compiled if rx.fullmatch(filename)]
                if matches:
                    matched_aliases = {alias for alias, _ in matches}
                    best_len = max(alias_len for _, alias_len in matches)
                    excluded = database not in matched_aliases or best_len > target_len
                    break
            if not excluded:
                filtered.append(filename)
        return filtered

    @staticmethod
    def _filename_template_fields(template):
        if callable(template):
            return set()
        try:
            return {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError:
            return set()

    @classmethod
    def _matches_servername_filter(cls, name, prefix, servername, is_media, database, regex_cache):
        template = settings.MEDIA_FILENAME_TEMPLATE if is_media else settings.FILENAME_TEMPLATE
        fields = cls._filename_template_fields(template)
        if callable(template) or "servername" not in fields:
            return cls._matches_name_component(prefix, servername) if prefix else servername in name
        database = database or None
        cache_key = (is_media, database)
        if cache_key not in regex_cache:
            try:
                regex_cache[cache_key] = utils.filename_template_regex(
                    template,
                    database_name=database,
                    servername=servername,
                    content_type="media" if is_media else "db",
                )
            except (KeyError, IndexError, ValueError):
                regex_cache[cache_key] = None
        regex = regex_cache[cache_key]
        if regex is None:
            return cls._matches_name_component(prefix, servername) if prefix else servername in name
        return bool(regex.fullmatch(name))

    @staticmethod
    def _backup_filename_parts(filename):
        """
        Split ``filename`` around the backup date embedded in its name.

        :param filename: A filename as listed by the storage backend.

        :returns: A ``(prefix, suffix)`` tuple where ``prefix`` is the part
                  before the date token (the database and server names,
                  without the hyphens separating them) and ``suffix`` is the
                  extension part after the date token (starting with ``.``),
                  or ``None`` when the filename does not embed a *valid*
                  date -- e.g. unrelated files whose digits only resemble the
                  configured date format.
        :rtype: ``tuple`` of ``str`` or ``None``
        """
        datestring = utils.filename_to_datestring(filename)
        if datestring is None:
            return None
        try:
            parsed_date = utils.filename_to_date(filename)
        except ValueError:
            # Older utils contract: raises when the digits match the date
            # format but are not a valid calendar date/time.
            return None
        if parsed_date is None:
            # The digits match the date format but are not a valid calendar
            # date/time (e.g. "2026-99-99-999999")
            return None
        # ``filename_to_datestring`` returns the leftmost regex match while
        # ``filename_to_date`` may parse a different (rightmost valid)
        # candidate; split around the token actually parsed so the
        # prefix/suffix stay consistent with the validity check.
        token = parsed_date.strftime(settings.DATE_FORMAT)
        start = filename.find(token)
        if start < 0:  # pragma: no cover - defensive: exotic DATE_FORMAT
            token, start = datestring, filename.find(datestring)
        if start < 0:  # pragma: no cover - defensive, datestring comes from filename
            return None
        return filename[:start].rstrip("-"), filename[start + len(token) :]

    @staticmethod
    def _extension_tokens(suffix):
        """
        Return the dot-separated extension tokens of ``suffix``.

        ``.db.gz.gpg`` becomes ``['db', 'gz', 'gpg']``; an empty suffix has
        no tokens.
        """
        extension = suffix.lstrip(".")
        return extension.split(".") if extension else []

    @staticmethod
    def _matches_name_component(prefix, value):
        """
        Whether ``value`` is a whole hyphen-separated component of ``prefix``.

        ``prefix`` is the part of a backup filename before its date token,
        e.g. ``foodb-web1`` for ``foodb-web1-2026-01-01-120000.db``. Whole
        component matching avoids conflating ``app`` with ``app_analytics``
        or ``web1`` with ``web10`` (plain substring matching did), while
        still supporting hyphenated database names and FQDN server names.
        """
        return (
            prefix == value or prefix.startswith(f"{value}-") or prefix.endswith(f"-{value}") or f"-{value}-" in prefix
        )

    @staticmethod
    def _filename_to_date_or_min(filename: str) -> datetime:
        file_date = utils.filename_to_date(filename)
        if file_date is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if file_date.tzinfo is None:
            return file_date.replace(tzinfo=timezone.utc)
        return file_date

    def _normalize_listed_name(self, name: str) -> str:
        location = getattr(self.storage, "location", "") or ""
        if not location:
            return name

        normalized_location = location.replace("\\", "/").strip("/")
        # Backends may list absolute paths: strip the leading slash from the
        # name too, so e.g. location "/dev" matches listed "/dev/file".
        normalized_name = name.replace("\\", "/").lstrip("/")
        prefix = f"{normalized_location}/"
        if normalized_location and normalized_name.startswith(prefix):
            return normalized_name[len(prefix) :]
        return name


def get_storage_class(path=None):
    """
    Return the configured storage class.

    :param path: Path in Python dot style to module containing the storage
                    class. If empty, the default storage class will be used.
    :type path: str or None

    :returns: Storage class
    :rtype: :class:`django.core.files.storage.Storage`
    """
    from django.utils.module_loading import import_string

    if path:
        # this is a workaround to keep compatibility with Django >= 5.1 (django.core.files.storage.get_storage_class is removed)
        return import_string(path)

    with contextlib.suppress(Exception):
        from django.core.files.storage import DefaultStorage

        return DefaultStorage

    from django.core.files.storage import get_storage_class

    return get_storage_class()
