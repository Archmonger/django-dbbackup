"""
Utility functions for dbbackup.
"""

from __future__ import annotations

import copy
import gzip
import json
import logging
import ntpath
import os
import posixpath
import re
import sys
import tempfile
import traceback
import warnings
from datetime import datetime
from functools import wraps
from getpass import getpass
from importlib import import_module
from shutil import copyfileobj, rmtree

import django
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import CommandError
from django.db import connection
from django.http import HttpRequest
from django.utils import timezone
from django.utils.functional import Promise

from dbbackup import settings

try:
    from django.utils.deprecation import RemovedInDjango2028Warning
except ImportError:  # Django < 6.0
    RemovedInDjango2028Warning = None

FAKE_HTTP_REQUEST = HttpRequest()
FAKE_HTTP_REQUEST.META["SERVER_NAME"] = ""
FAKE_HTTP_REQUEST.META["SERVER_PORT"] = ""
FAKE_HTTP_REQUEST.META["HTTP_HOST"] = settings.HOSTNAME
FAKE_HTTP_REQUEST.path = "/DJANGO-DBBACKUP-EXCEPTION"

BYTES = (
    ("PiB", 1125899906842624.0),
    ("TiB", 1099511627776.0),
    ("GiB", 1073741824.0),
    ("MiB", 1048576.0),
    ("KiB", 1024.0),
    ("B", 1.0),
)

REG_FILENAME_CLEAN = re.compile(r"-+")


class EncryptionError(Exception):
    pass


class DecryptionError(Exception):
    pass


def bytes_to_str(byte_val, decimals=1):
    """
    Convert bytes to a human readable string.

    :param byteVal: Value to convert in bytes
    :type byteVal: int or float

    :param decimal: Number of decimal to display
    :type decimal: int

    :returns: Number of byte with the best unit of measure
    :rtype: str
    """
    for unit, byte in BYTES:
        if byte_val >= byte:
            if decimals == 0:
                return f"{int(round(byte_val / byte, 0))} {unit}"
            return f"{round(byte_val / byte, decimals)} {unit}"
    return f"{byte_val} B"


def handle_size(filehandle):
    """
    Get file's size to a human readable string.

    :param filehandle: File to handle
    :type filehandle: file

    :returns: File's size with the best unit of measure
    :rtype: str
    """
    if hasattr(filehandle, "size"):
        return bytes_to_str(filehandle.size)

    position = filehandle.tell()
    filehandle.seek(0, 2)
    size = filehandle.tell()
    filehandle.seek(position)
    return bytes_to_str(size)


def _get_admin_addresses(admins):
    """Return the email addresses from an ADMINS-style setting."""
    if not isinstance(admins, (list, tuple)):
        msg = "The admin recipients setting must be a list of email address strings or (name, address) pairs."
        raise ImproperlyConfigured(msg)

    addresses = []
    for admin in admins:
        if isinstance(admin, (list, tuple)):
            if len(admin) != 2:
                msg = "Each admin recipient must be an email address string or a (name, address) pair."
                raise ImproperlyConfigured(msg)
            address = admin[1]
        else:
            address = admin

        if not isinstance(address, (str, Promise)):
            msg = "Each admin recipient must be an email address string or a (name, address) pair."
            raise ImproperlyConfigured(msg)
        addresses.append(address)

    return addresses


def _warn_if_tuple_admins(admins):
    """Warn when admin recipients use the deprecated (name, address) format."""
    if RemovedInDjango2028Warning is None or django.VERSION < (6, 0):
        return
    if not isinstance(admins, (list, tuple)):
        return
    if any(isinstance(admin, (list, tuple)) and len(admin) == 2 for admin in admins):
        warnings.warn(
            "Using (name, address) pairs for admin email recipients is deprecated."
            " Replace with a list of email address strings.",
            RemovedInDjango2028Warning,
            stacklevel=2,
        )


def mail_admins(subject, message, fail_silently=False, connection=None, html_message=None):
    """Sends a message to the admins, as defined by the DBBACKUP_ADMINS setting."""
    if not settings.ADMINS:
        return
    addresses = _get_admin_addresses(settings.ADMINS)
    _warn_if_tuple_admins(settings.ADMINS)
    mail = EmailMultiAlternatives(
        f"{settings.EMAIL_SUBJECT_PREFIX}{subject}",
        message,
        settings.SERVER_EMAIL,
        addresses,
        connection=connection,
    )

    if html_message:
        mail.attach_alternative(html_message, "text/html")
    mail.send(fail_silently=fail_silently)


def email_uncaught_exception(func):
    """
    Function decorator for send email with uncaught exceptions to admins.
    Email is sent to ``settings.DBBACKUP_ADMINS``. The legacy
    ``settings.DBBACKUP_ADMIN`` spelling is also accepted, and
    ``settings.ADMINS`` is used if neither is defined. The message contains a
    traceback of error.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            logger = logging.getLogger("dbbackup")
            exc_type, exc_value, tb = sys.exc_info()
            tb_str = "".join(traceback.format_tb(tb))
            msg = f"{getattr(exc_type, '__name__', str(exc_type) or 'Exception')}: {exc_value}\n{tb_str}"
            logger.exception(msg)
            raise
        finally:
            connection.close()

    return wrapper


def create_spooled_temporary_file(filepath=None, fileobj=None):
    """
    Create a spooled temporary file. if ``filepath`` or ``fileobj`` is
    defined its content will be copied into temporary file.

    :param filepath: Path of input file
    :type filepath: str

    :param fileobj: Input file object
    :type fileobj: file

    :returns: Spooled temporary file
    :rtype: :class:`tempfile.SpooledTemporaryFile`
    """
    spooled_file = tempfile.SpooledTemporaryFile(max_size=settings.TMP_FILE_MAX_SIZE, dir=settings.TMP_DIR)
    if filepath:
        with open(filepath, "rb") as fd:
            copyfileobj(fd, spooled_file, settings.TMP_FILE_READ_SIZE)
    elif fileobj is not None:
        fileobj.seek(0)
        copyfileobj(fileobj, spooled_file, settings.TMP_FILE_READ_SIZE)
    return spooled_file


def _gpg_encrypt_file(inputfile, filepath, recipients, always_trust):
    import gnupg

    g = gnupg.GPG()
    return g.encrypt_file(
        inputfile,
        output=filepath,
        recipients=recipients,
        always_trust=always_trust,
    )


def encrypt_file(inputfile, filename):  # sourcery skip: extract-method
    """
    Encrypt input file using GPG and remove .gpg extension to its name.

    :param inputfile: File to encrypt
    :type inputfile: ``file`` like object

    :param filename: File's name
    :type filename: ``str``

    :returns: Tuple with file and new file's name
    :rtype: :class:`tempfile.SpooledTemporaryFile`, ``str``
    """
    tempdir = tempfile.mkdtemp(dir=settings.TMP_DIR)
    try:
        filename = f"{filename}.gpg"
        # Contain the GPG output inside the temporary directory: strip absolute
        # paths, Windows drive/UNC prefixes (including drive-relative paths
        # like ``D:file``), and ``..`` traversal, and create documented
        # hierarchical subdirectories (e.g. '2026/05/') when missing. Return
        # POSIX-style forward slashes so object-storage keys stay consistent
        # across platforms.
        drive, tail = ntpath.splitdrive(filename)
        posix_tail = posixpath.normpath(tail.replace("\\", "/"))
        if drive or posixpath.isabs(posix_tail) or posix_tail in (".", "..") or posix_tail.split("/")[0] == "..":
            storage_name = posixpath.basename(posix_tail)
        else:
            storage_name = posix_tail
        filepath = os.path.join(tempdir, *storage_name.split("/"))
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        mode = getattr(inputfile, "mode", "rb")
        if "b" not in mode:
            msg = "Input file must be opened in binary mode."
            raise ValueError(msg)
        try:
            inputfile.seek(0)
            always_trust = bool(settings.GPG_ALWAYS_TRUST)
            result = _gpg_encrypt_file(inputfile, filepath, settings.GPG_RECIPIENT, always_trust)
            inputfile.close()
            if not result:
                msg = f"Encryption failed; status: {result.status}"
                raise EncryptionError(msg)
            return create_spooled_temporary_file(filepath), storage_name
        finally:
            if os.path.isfile(filepath):
                os.remove(filepath)
    finally:
        rmtree(tempdir, ignore_errors=True)


def unencrypt_file(inputfile, filename, passphrase=None):
    """
    Unencrypt input file using GPG and remove .gpg extension to its name.

    :param inputfile: File to encrypt
    :type inputfile: ``file`` like object

    :param filename: File's name
    :type filename: ``str``

    :param passphrase: Passphrase of GPG key, if equivalent to False, it will
                       be asked to user. If user answer an empty pass, no
                       passphrase will be used.
    :type passphrase: ``str`` or ``None``

    :returns: Tuple with file and new file's name
    :rtype: :class:`tempfile.SpooledTemporaryFile`, ``str``
    """
    import gnupg

    def get_passphrase(passphrase=passphrase):
        return passphrase or getpass("Input Passphrase: ") or None

    temp_dir = tempfile.mkdtemp(dir=settings.TMP_DIR)
    try:
        new_basename = os.path.basename(filename)
        new_basename = new_basename.removesuffix(".gpg")
        temp_filename = os.path.join(temp_dir, new_basename)
        try:
            inputfile.seek(0)
            g = gnupg.GPG()
            result = g.decrypt_file(
                fileobj_or_path=inputfile,
                passphrase=get_passphrase(),
                output=temp_filename,
            )
            if not result:
                msg = f"Decryption failed; status: {result.status}"
                raise DecryptionError(msg)
            outputfile = create_spooled_temporary_file(temp_filename)
        finally:
            if os.path.isfile(temp_filename):
                os.remove(temp_filename)
    finally:
        os.rmdir(temp_dir)
    return outputfile, new_basename


def compress_file(inputfile, filename):
    """
    Compress input file using gzip and change its name.

    :param inputfile: File to compress
    :type inputfile: ``file`` like object

    :param filename: File's name
    :type filename: ``str``

    :returns: Tuple with compressed file and new file's name
    :rtype: :class:`tempfile.SpooledTemporaryFile`, ``str``
    """
    outputfile = create_spooled_temporary_file()
    new_filename = f"{filename}.gz"
    zipfile = gzip.GzipFile(filename=filename, fileobj=outputfile, mode="wb")
    try:
        inputfile.seek(0)
        copyfileobj(inputfile, zipfile, settings.TMP_FILE_READ_SIZE)
    finally:
        zipfile.close()
    return outputfile, new_filename


def uncompress_file(inputfile, filename):
    """
    Uncompress this file using gzip and change its name.

    :param inputfile: File to compress
    :type inputfile: ``file`` like object

    :param filename: File's name
    :type filename: ``str``

    :returns: Tuple with file and new file's name
    :rtype: :class:`tempfile.SpooledTemporaryFile`, ``str``
    """
    zipfile = gzip.GzipFile(fileobj=inputfile, mode="rb")
    try:
        inputfile.seek(0)
        outputfile = create_spooled_temporary_file(fileobj=zipfile)
    finally:
        zipfile.close()
    new_basename = os.path.basename(filename)
    new_basename = new_basename.removesuffix(".gz")
    return outputfile, new_basename


def timestamp(value):
    """
    Return the timestamp of a datetime.datetime object.

    :param value: a datetime object
    :type value: datetime.datetime

    :return: the timestamp
    :rtype: str
    """
    value = value if timezone.is_naive(value) else timezone.localtime(value)
    return value.strftime(settings.DATE_FORMAT)


def filename_details(filepath):
    # TODO: What was this function made for ?
    return ""


PATTERN_MATCHNG = (
    ("%a", r"[A-Z][a-z]+"),
    ("%A", r"[A-Z][a-z]+"),
    ("%w", r"\d"),
    ("%d", r"\d{2}"),
    ("%b", r"[A-Z][a-z]+"),
    ("%B", r"[A-Z][a-z]+"),
    ("%m", r"\d{2}"),
    ("%y", r"\d{2}"),
    ("%Y", r"\d{4}"),
    ("%G", r"\d{4}"),
    ("%H", r"\d{2}"),
    ("%I", r"\d{2}"),
    ("%p", r"(?:AM|PM|am|pm)"),
    ("%M", r"\d{2}"),
    ("%S", r"\d{2}"),
    ("%f", r"\d{6}"),
    # ('%z', r'\+\d{4}'),
    # ('%Z', r'(?|UTC|EST|CST)'),
    ("%j", r"\d{3}"),
    ("%U", r"\d{2}"),
    ("%W", r"\d{2}"),
    ("%V", r"\d{2}"),
    ("%u", r"\d"),
    # ('%c', r'[A-Z][a-z]+ [A-Z][a-z]{2} \d{2} \d{2}:\d{2}:\d{2} \d{4}'),
    # ('%x', r'd{2}/d{2}/d{4}'),
    # ('%X', r'd{2}:d{2}:d{2}'),
    # ('%%', ...) is handled natively by datefmt_to_regex() as a literal '%'
)


def datefmt_to_regex(datefmt):
    """
    Convert a strftime format string to a regex.

    Literal text is escaped so regex metacharacters in the format (e.g. ``.``
    or ``[``) match themselves, ``%%`` becomes a literal percent sign, known
    directives are replaced by their matching pattern, and unknown directives
    are kept literal for backwards compatibility.

    :param datefmt: strftime format string
    :type datefmt: ``str``

    :returns: Equivalent regex
    :rtype: ``re.compite``
    """
    patterns = dict(PATTERN_MATCHNG)
    parts = []
    index = 0
    length = len(datefmt)
    while index < length:
        if datefmt[index] != "%":
            end = datefmt.find("%", index)
            end = length if end == -1 else end
            parts.append(re.escape(datefmt[index:end]))
            index = end
            continue
        directive = datefmt[index : index + 2]
        if directive == "%%":
            parts.append("%")
        elif directive in patterns:
            parts.append(patterns[directive])
        else:
            # Unknown directive (or a trailing '%'): match it literally.
            parts.append(re.escape(directive))
        index += len(directive)
    joined = "".join(parts)
    return re.compile(f"({joined})")


def filename_to_datestring(filename, datefmt=None):
    """
    Return the date part of a file name.

    :param datefmt: strftime format string, ``settings.DATE_FORMAT`` is used
                    if is ``None``
    :type datefmt: ``str`` or ``None``

    :returns: Date part or nothing if not found
    :rtype: ``str`` or ``NoneType``
    """
    datefmt = datefmt or settings.DATE_FORMAT
    regex = datefmt_to_regex(datefmt)
    search = regex.search(filename)
    return search.groups()[0] if search else None


def _find_date_match(filename, datefmt=None):
    """Return ``(datetime, match)`` for the rightmost valid date token in ``filename``."""
    datefmt = datefmt or settings.DATE_FORMAT
    regex = datefmt_to_regex(datefmt)
    matches = list(regex.finditer(filename))
    for match in reversed(matches):
        try:
            return datetime.strptime(match.group(1), datefmt), match
        except ValueError:
            continue
    return None


def filename_to_date(filename, datefmt=None):
    """
    Return a datetime from a file name.

    :param datefmt: strftime format string, ``settings.DATE_FORMAT`` is used
                    if is ``None``
    :type datefmt: ``str`` or ``NoneType``

    :returns: Date guessed or nothing if no valid date found
    :rtype: ``datetime.datetime`` or ``NoneType``
    """
    found = _find_date_match(filename, datefmt)
    return None if found is None else found[0]


def normalize_database_name(database_name: str | os.PathLike[str]) -> str:
    """Normalize a database name the same way :func:`filename_generate` does."""
    if database_name:
        # Accept pathlib.Path (Django 3.1+ uses it for SQLite database NAME).
        database_name = os.fspath(database_name)
    # Treat both POSIX and Windows separators as path separators regardless
    # of the host OS (e.g. a Windows path in settings on a Linux host, or
    # PureWindowsPath).
    database_name = database_name.replace("\\", "/")
    if "/" in database_name:
        database_name = database_name.rsplit("/", 1)[-1]
    if "." in database_name:
        database_name = database_name.split(".")[0]
    return database_name


def filename_generate(extension, database_name="", servername=None, content_type="db", wildcard=None):
    """
    Create a new backup filename.

    :param extension: Extension of backup file
    :type extension: ``str``

    :param database_name: If it is database backup specify its name
    :type database_name: ``str``

    :param servername: Specify server name or by default ``settings.DBBACKUP_HOSTNAME``
    :type servername: ``str``

    :param content_type: Content type to backup, ``'media'`` or ``'db'``
    :type content_type: ``str``

    :param wildcard: Replace datetime with this wilecard regex
    :type content_type: ``str``

    :returns: Computed file name
    :rtype: ``str`
    """
    if content_type == "db":
        database_name = normalize_database_name(database_name)
        template = settings.FILENAME_TEMPLATE
    elif content_type == "media":
        template = settings.MEDIA_FILENAME_TEMPLATE
    else:
        template = settings.FILENAME_TEMPLATE

    params = {
        "servername": servername or settings.HOSTNAME,
        "datetime": wildcard or datetime.now().strftime(settings.DATE_FORMAT),
        "databasename": database_name,
        "extension": extension,
        "content_type": content_type,
    }
    if callable(template):
        filename = template(**params)
    else:
        filename = template.format(**params)
        filename = REG_FILENAME_CLEAN.sub("-", filename)
        filename = filename.removeprefix("-")
    return filename


def database_filename_regex(database_name: str, servername: str | None = None) -> re.Pattern[str]:
    """
    Compile a regex matching filenames generated from ``FILENAME_TEMPLATE`` for the given database.

    :param database_name: Database alias from ``DATABASES``
    :param servername: Name of the server that created the backup (empty string matches an empty
                       hostname; ``None`` matches any non-empty server name)
    """
    return filename_template_regex(
        settings.FILENAME_TEMPLATE,
        database_name=database_name,
        servername=servername,
        content_type="db",
    )


def filename_template_regex(
    template: str,
    database_name: str | None = None,
    servername: str | None = None,
    content_type: str = "db",
) -> re.Pattern[str]:
    """
    Compile a regex matching filenames generated from a filename template.

    ``None`` parameters are wildcards for the corresponding template field.
    ``database_name`` is normalized symmetrically with :func:`filename_generate`.
    """
    date_pattern = REG_FILENAME_CLEAN.sub("-", datefmt_to_regex(settings.DATE_FORMAT).pattern)
    params = {
        "servername": "\0" if servername is None else servername,
        "datetime": "\x01",
        "databasename": "\0" if database_name is None else normalize_database_name(database_name),
        "extension": "\0",
        "content_type": content_type,
    }
    rendered = template.format(**params)
    rendered = REG_FILENAME_CLEAN.sub("-", rendered).removeprefix("-")

    def chunk_regex(chunk, at_start):
        pieces = chunk.split("\0")
        adjusted = list(pieces)
        wildcards = []
        for index in range(len(pieces) - 1):
            left = adjusted[index]
            right = adjusted[index + 1]
            if left.endswith("-") and right.startswith("-"):
                # An empty wildcard between two hyphens is collapsed to one
                # hyphen by filename_generate(); accept both forms while
                # keeping the component boundaries intact.
                adjusted[index + 1] = right[1:]
                wildcards.append("(?:.*-)?")
            elif at_start and index == 0 and not left and right.startswith("-"):
                # An empty leading field causes the leading separator to be
                # stripped by removeprefix("-") in filename_generate().
                adjusted[index + 1] = right[1:]
                wildcards.append("(?:.*-)?")
            else:
                wildcards.append(".*")
        parts = []
        for index, piece in enumerate(adjusted):
            parts.append(re.escape(piece))
            if index < len(wildcards):
                parts.append(wildcards[index])
        return "".join(parts)

    parts = [chunk_regex(chunk, index == 0) for index, chunk in enumerate(rendered.split("\x01"))]
    return re.compile(date_pattern.join(parts))


def _get_function_from_path(func_or_path):
    """
    Load a callable from a dotted path or return the callable itself.

    :param func_or_path: Dotted path to callable or callable itself
    :type func_or_path: str | callable

    :returns: Callable object
    :rtype: callable
    """
    if callable(func_or_path):
        return func_or_path

    path = func_or_path
    module_path, func_name = path.rsplit(".", 1)
    try:
        module = import_module(module_path)
    except ImportError as e:
        msg = f"Could not import module '{module_path}': {e}"
        raise ImportError(msg) from e
    func = getattr(module, func_name)
    if not callable(func):
        msg = f"The object at '{path}' is not callable."
        raise TypeError(msg)
    return func


def get_user_metadata(metadata: dict | None = None) -> dict:
    """
    Get user generated metadata from the user's custom metadata setter.

    :returns: Custom metadata dictionary
    :rtype: dict
    """
    user_metadata = {}
    setter_setting = settings.BACKUP_METADATA_SETTER
    if setter_setting:
        setter_function = _get_function_from_path(setter_setting)
        try:
            # We pass a copy to avoid side effects
            user_metadata = setter_function(copy.deepcopy(metadata))
        except Exception:
            logger = logging.getLogger("dbbackup")
            logger.exception("Error loading custom metadata")

        if user_metadata is None:
            user_metadata = {}

        if not isinstance(user_metadata, dict):
            msg = "DBBACKUP_BACKUP_METADATA_SETTER must return a dictionary."
            raise ValueError(msg)

        # Validate that we can serialize the provided data
        try:
            json.dumps(user_metadata)
        except Exception as e:
            msg = f"Custom metadata is not JSON serializable: {e}"
            raise ValueError(msg) from e
    return user_metadata


def validate_user_metadata(metadata) -> bool | None:
    """
    Validate custom metadata using a callable defined in `settings.py`.
    Raise a CommandError to provide custom feedback if validation fails.

    :param metadata: Metadata dictionary to validate
    :type metadata: dict

    :returns: True if validation passes (or None), False otherwise
    :rtype: Optional[bool]
    """
    validator_setting = settings.RESTORE_METADATA_VALIDATOR
    if validator_setting:
        validator_function = _get_function_from_path(validator_setting)
        try:
            # We pass a copy to avoid side effects
            user_metadata = validator_function(copy.deepcopy(metadata))
        except CommandError:
            # Custom validators raise CommandError for user-facing feedback
            # (see docs); propagate it untouched instead of masking it.
            raise
        except Exception as e:
            msg = f"Error during custom metadata validation: {e}"
            raise ValueError(msg) from e
        if user_metadata is None:
            return None
        if not isinstance(user_metadata, bool):
            msg = "DBBACKUP_RESTORE_METADATA_VALIDATOR must return a boolean or None."
            raise TypeError(msg)
        return user_metadata
    return True
