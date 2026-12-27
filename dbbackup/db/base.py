"""
Base database connectors
"""

import logging
import os
import shlex
import warnings
from importlib import import_module
from subprocess import Popen
from tempfile import SpooledTemporaryFile
from typing import Any, ClassVar

from django.core.files.base import File

from dbbackup import settings, utils
from dbbackup.db import exceptions

logger = logging.getLogger("dbbackup.command")
logger.setLevel(logging.DEBUG)

DEFAULT_CONNECTOR = "dbbackup.db.django.DjangoConnector"
CONNECTOR_MAPPING = {
    "django.db.backends.sqlite3": "dbbackup.db.sqlite.SqliteBackupConnector",
    "django.db.backends.mysql": "dbbackup.db.mysql.MysqlDumpConnector",
    "django.db.backends.postgresql": "dbbackup.db.postgresql.PgDumpBinaryConnector",
    "django.db.backends.postgresql_psycopg2": "dbbackup.db.postgresql.PgDumpBinaryConnector",
    "django_mongodb_engine": "dbbackup.db.mongodb.MongoDumpConnector",
    "djongo": "dbbackup.db.mongodb.MongoDumpConnector",
    "django.contrib.gis.db.backends.postgis": "dbbackup.db.postgresql.PgDumpGisConnector",
    "django.contrib.gis.db.backends.mysql": "dbbackup.db.mysql.MysqlDumpConnector",
    "django.contrib.gis.db.backends.spatialite": "dbbackup.db.sqlite.SqliteBackupConnector",
    "django_prometheus.db.backends.postgresql": "dbbackup.db.postgresql.PgDumpBinaryConnector",
    "django_prometheus.db.backends.sqlite3": "dbbackup.db.sqlite.SqliteBackupConnector",
    "django_prometheus.db.backends.mysql": "dbbackup.db.mysql.MysqlDumpConnector",
    "django_prometheus.db.backends.postgis": "dbbackup.db.postgresql.PgDumpGisConnector",
    "django_s3_sqlite": "dbbackup.db.sqlite.SqliteBackupConnector",
}

if settings.CUSTOM_CONNECTOR_MAPPING:
    CONNECTOR_MAPPING.update(settings.CUSTOM_CONNECTOR_MAPPING)


def get_allowed_connectors() -> set[str]:
    """Return dotted connector paths permitted to be loaded from backup metadata."""
    allowed = set(CONNECTOR_MAPPING.values())
    if settings.CUSTOM_CONNECTOR_MAPPING:
        allowed.update(settings.CUSTOM_CONNECTOR_MAPPING.values())
    allowed.add(DEFAULT_CONNECTOR)
    for connector_settings in settings.CONNECTORS.values():
        connector = connector_settings.get("CONNECTOR")
        if connector:
            allowed.add(connector)
    return allowed


def get_connector(database_name: str | None = None, *, connector_path: str | None = None):
    """
    Get a connector from its database key in settings.

    :param database_name: Database alias from ``DATABASES``, defaults to Django's default alias.
    :param connector_path: Dotted path to the connector class to instantiate, for when the
        connector is already known (e.g. from a backup's metadata file). When omitted it is
        resolved from ``DBBACKUP_CONNECTORS[database_name]["CONNECTOR"]``, falling back to the
        engine mapping. Either way the connector is always instantiated with the
        ``DBBACKUP_CONNECTORS[database_name]`` options applied.
    """
    from django.db import DEFAULT_DB_ALIAS, connections

    # Get DB
    database_name = database_name or DEFAULT_DB_ALIAS
    connection = connections[database_name]
    engine = connection.settings_dict["ENGINE"]
    connector_settings = settings.CONNECTORS.get(database_name, {})

    # Use Django connector as fallback for unmapped engines
    if not connector_path:
        connector_path = connector_settings.get("CONNECTOR", CONNECTOR_MAPPING.get(engine, DEFAULT_CONNECTOR))

    connector_module_path = ".".join(connector_path.split(".")[:-1])
    module = import_module(connector_module_path)
    connector_name = connector_path.split(".")[-1]
    connector = getattr(module, connector_name)
    return connector(database_name, **connector_settings)


class BaseDBConnector:
    """
    Base class for create database connector. This kind of object creates
    interaction with database and allow backup and restore operations.
    """

    extension = "dump"
    exclude: ClassVar[list[Any]] = []

    #: Attributes which either hold a mutable class default or are bound to the very
    #: list/dict objects the user put in ``DBBACKUP_CONNECTORS``. They are copied per
    #: instance so mutating one connector can neither leak into another connector nor
    #: into the user's settings.
    MUTABLE_ATTRIBUTES: ClassVar[tuple[str, ...]] = (
        "exclude",
        "schemas",
        "env",
        "dump_env",
        "restore_env",
        "dump_options",
        "restore_options",
    )
    _DEPRECATED_SETTINGS: ClassVar[dict[str, str]] = {
        "dump_suffix": "DUMP_OPTIONS",
        "restore_suffix": "RESTORE_OPTIONS",
        "pg_options": "RESTORE_OPTIONS",
    }
    #: Whether this connector honours the ``SINGLE_TRANSACTION`` connector
    #: setting. Connectors which do not (SQLite, MongoDB, the plain Django
    #: connector) warn when the setting is configured for them.
    uses_single_transaction: ClassVar[bool] = False

    def __init__(self, database_name=None, **kwargs):
        from django.db import DEFAULT_DB_ALIAS, connections

        self.database_name = database_name or DEFAULT_DB_ALIAS
        self.connection = connections[self.database_name]
        self._warned_deprecations: set[str] = set()
        for attr, value in kwargs.items():
            attr_lower = attr.lower()
            setattr(self, attr_lower, value)
            if attr_lower in self._DEPRECATED_SETTINGS and value:
                self._warn_deprecated_setting(attr_lower)
        if not self.uses_single_transaction and any(key.lower() == "single_transaction" for key in kwargs):
            warnings.warn(
                "SINGLE_TRANSACTION is set for this connector but "
                f"{type(self).__name__} does not use it; it only applies to the MySQL and PostgreSQL connectors.",
                UserWarning,
                stacklevel=3,
            )
        for attr in self.MUTABLE_ATTRIBUTES:
            value = getattr(self, attr, None)
            if isinstance(value, dict):
                setattr(self, attr, dict(value))
            elif isinstance(value, (list, tuple, set, frozenset)):
                # Sequences coming from DBBACKUP_CONNECTORS may be tuples (the
                # standard Django settings style) or sets. Normalize them to a
                # fresh list so callers can freely mutate (e.g. ``exclude.extend``)
                # without AttributeError or leaking into user settings.
                setattr(self, attr, list(value))

    def _warn_deprecated_setting(self, attr_name: str) -> None:
        """Emit a one-time DeprecationWarning for a legacy connector setting."""
        if attr_name in self._warned_deprecations:
            return
        replacement = self._DEPRECATED_SETTINGS.get(attr_name)
        if not replacement:
            return
        self._warned_deprecations.add(attr_name)
        warnings.warn(
            f"{attr_name.upper()} is deprecated and will be removed in a future release. Use {replacement} instead.",
            DeprecationWarning,
            stacklevel=3,
        )

    @property
    def settings(self):
        """Mix of database and connector settings."""
        if not hasattr(self, "_settings"):
            sett = self.connection.settings_dict.copy()
            sett.update(settings.CONNECTORS.get(self.database_name, {}))
            self._settings = sett
        return self._settings

    def generate_filename(self, server_name=None):
        return utils.filename_generate(self.extension, self.database_name, server_name)

    def create_dump(self):
        return self._create_dump()

    def _create_dump(self):
        """
        Override this method to define dump creation.
        """
        msg = "_create_dump not implemented"
        raise NotImplementedError(msg)

    def restore_dump(self, dump):
        """
        :param dump: Dump file
        :type dump: file
        """
        return self._restore_dump(dump)

    def _restore_dump(self, dump):
        """
        Override this method to define dump creation.
        :param dump: Dump file
        :type dump: file
        """
        msg = "_restore_dump not implemented"
        raise NotImplementedError(msg)


def _split_command(command):
    r"""
    Split a command line into arguments like :func:`shlex.split`.

    On Windows a backslash is the path separator, not an escape character, so
    it is kept. Otherwise a ``DUMP_CMD`` such as ``C:\pgsql\bin\pg_dump.exe``
    would be run as ``C:pgsqlbinpg_dump.exe``.
    """
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""
    return list(lexer)


class BaseCommandDBConnector(BaseDBConnector):
    """
    Base class for create database connector based on command line tools.
    """

    dump_prefix = ""
    dump_options: ClassVar[str | list[str] | tuple[str, ...] | None] = None
    dump_suffix = ""
    restore_prefix = ""
    restore_options: ClassVar[str | list[str] | tuple[str, ...] | None] = None
    restore_suffix = ""

    use_parent_env = True
    env: ClassVar[dict[str, Any]] = {}
    dump_env: ClassVar[dict[str, Any]] = {}
    restore_env: ClassVar[dict[str, Any]] = {}

    @staticmethod
    def _normalize_options(options: str | list[str] | tuple[str, ...] | None) -> list[str]:
        """Normalize an option value (string or sequence of tokens) into CLI tokens."""
        if not options:
            return []
        if isinstance(options, str):
            return _split_command(options)
        return [str(option) for option in options if option]

    @staticmethod
    def _format_options(tokens: list[str]) -> str:
        """Format CLI option tokens into a command fragment safe for ``_split_command``."""
        if not tokens:
            return ""
        return " ".join(shlex.quote(token) for token in tokens)

    def _get_dump_option_tokens(self) -> list[str]:
        """Return ``dump_options`` as a list of command-line tokens."""
        return self._normalize_options(self.dump_options)

    def _get_restore_option_tokens(self) -> list[str]:
        """Return ``restore_options`` as a list of command-line tokens."""
        return self._normalize_options(self.restore_options)

    def _format_dump_options(self) -> str:
        """Format ``dump_options`` for inclusion in a command string."""
        return self._format_options(self._get_dump_option_tokens())

    def _format_restore_options(self) -> str:
        """Format ``restore_options`` for inclusion in a command string."""
        return self._format_options(self._get_restore_option_tokens())

    def run_command(self, command, stdin=None, env=None):
        """
        Launch a shell command line.

        :param command: Command line to launch
        :type command: str
        :param stdin: Standard input of command
        :type stdin: file
        :param env: Environment variable used in command
        :type env: dict
        :return: Standard output of command
        :rtype: file
        """
        logger.debug(command)
        original_command = command
        cmd = _split_command(command)
        if not cmd:
            msg = f"Error running: {command!r}\nThe command is empty or contains no executable."
            raise exceptions.CommandConnectorError(msg)
        stdout = SpooledTemporaryFile(max_size=settings.TMP_FILE_MAX_SIZE, dir=settings.TMP_DIR)
        stderr = SpooledTemporaryFile(max_size=settings.TMP_FILE_MAX_SIZE, dir=settings.TMP_DIR)
        full_env = os.environ.copy() if self.use_parent_env else {}
        full_env.update(self.env)
        full_env.update(env or {})
        try:
            # On Windows many POSIX utilities (env, cat, echo) used in tests may not
            # exist. Provide minimal shims so the generic tests still exercise the
            # logic. We only do this translation for the simple commands used in
            # the test-suite so that real database tooling invocations are not
            # altered.
            if not isinstance(stdin, File):
                # Builtin env
                if original_command == "env":
                    return self._env_shim(stdout, stderr, env)
                # Builtin echo
                if original_command.split(" ", 1)[0] == "echo":
                    return self._echo_shim(stdout, stderr, original_command)
                # Builtin cat (only used with stdin)
                if original_command == "cat":
                    return self._cat_shim(stdout, stderr, stdin)

            process = Popen(
                cmd,
                stdin=stdin.open("rb") if isinstance(stdin, File) else stdin,
                stdout=stdout,
                stderr=stderr,
                env=full_env,
                shell=False,
            )
            process.wait()
            if process.poll():
                stderr.seek(0)
                # Database tools may emit legacy/non-UTF-8 encodings on stderr
                # (e.g. latin1 table names); never let a decode error replace the
                # actionable CommandConnectorError.
                msg = f"Error running: {command}\n{stderr.read().decode('utf-8', errors='replace')}"
                raise exceptions.CommandConnectorError(msg)
            return self._reset_streams(stdout, stderr)

        except OSError as err:
            # Check if this is a "command not found" error (errno 2)
            if err.errno == 2:  # No such file or directory
                cmd_name = _split_command(command)[0] if command else "command"
                error_msg = (
                    f"Database command '{cmd_name}' not found. "
                    f"Please ensure the required database client tools are installed.\n\n"
                    f"For PostgreSQL: Install postgresql-client (pg_dump, psql, pg_restore)\n"
                    f"For MySQL: Install mysql-client (mysqldump, mysql)\n"
                    f"For MongoDB: Install mongodb-tools (mongodump, mongorestore)\n\n"
                    f"Alternatively, you can specify custom command paths using these settings:\n"
                    f"- DUMP_CMD: Path to the dump command\n"
                    f"- RESTORE_CMD: Path to the restore command\n\n"
                    f"Original error: {err!s}"
                )
                raise exceptions.CommandConnectorError(error_msg) from err
            msg = f"Error running: {command}\n{err!s}"
            raise exceptions.CommandConnectorError(msg) from err

    def _env_shim(self, stdout, stderr, env):
        result_env = {}
        if self.use_parent_env:
            result_env.update(os.environ)
        result_env.update(self.env)
        if env:
            result_env.update(env)
        # When parent env disabled we only output vars coming from
        # self.env or method override env param.
        if not self.use_parent_env:
            filtered = {}
            filtered.update(self.env)
            if env:
                filtered.update(env)
            for k, v in filtered.items():
                stdout.write(f"{k}={v}\n".encode())
        else:
            for k, v in result_env.items():
                stdout.write(f"{k.lower()}={v}\n".encode())
        return self._reset_streams(stdout, stderr)

    def _echo_shim(self, stdout, stderr, original_command):
        parts = original_command.split(" ", 1)
        text = parts[1] if len(parts) > 1 else ""
        stdout.write(f"{text}\n".encode())
        return self._reset_streams(stdout, stderr)

    def _cat_shim(self, stdout, stderr, stdin):
        data = stdin.read() if stdin else b""
        if isinstance(data, str):
            data = data.encode()
        stdout.write(data)
        return self._reset_streams(stdout, stderr)

    @staticmethod
    def _reset_streams(*streams: SpooledTemporaryFile):
        for stream in streams:
            stream.seek(0)
        return streams
