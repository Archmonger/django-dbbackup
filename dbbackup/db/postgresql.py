from __future__ import annotations

import logging
import os
import re
import shlex
import tempfile
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any, ClassVar
from urllib.parse import quote

from django.db import Error as DjangoDBError

from dbbackup import settings
from dbbackup.db.base import BaseCommandDBConnector
from dbbackup.db.exceptions import CommandConnectorError

logger = logging.getLogger("dbbackup.command")

# ``pg_dump`` emits a DROP DEFAULT statement in the clean section of a dump for
# every serial-backed column. When the target table now uses an identity column,
# PostgreSQL rejects that statement, so the identity property has to be removed
# first. The replacement is a no-op on columns which are not identity columns,
# which keeps serial-to-serial restores working.
_LOCAL_IDENTIFIER = rb'(?:"(?:[^"]|"")*"|[A-Za-z_\x80-\xff][A-Za-z0-9_$\x80-\xff]*)'
_QUALIFIED_IDENTIFIER = rb"(?:" + _LOCAL_IDENTIFIER + rb"\.)?" + _LOCAL_IDENTIFIER
_IDENTITY_STATEMENT_RE = re.compile(
    rb"(?P<prefix>ALTER[ \t]+TABLE(?:[ \t]+IF[ \t]+EXISTS)?(?:[ \t]+ONLY)?[ \t]+"
    + _QUALIFIED_IDENTIFIER
    + rb"[ \t]+ALTER[ \t]+COLUMN[ \t]+"
    + _LOCAL_IDENTIFIER
    + rb"[ \t]+)DROP[ \t]+DEFAULT[ \t]*;",
    re.IGNORECASE,
)
_STOP_STATEMENT_RE = re.compile(
    rb"^(?:CREATE|COPY|INSERT[ \t]+INTO)(?:[ \t]|$)", re.IGNORECASE
)
_DROP_IDENTITY_SUFFIX = b"DROP IDENTITY IF EXISTS;\n"


def _is_identifier_byte(value: int) -> bool:
    return (
        value == 0x24
        or 0x30 <= value <= 0x39
        or 0x41 <= value <= 0x5A
        or value == 0x5F
        or 0x61 <= value <= 0x7A
        or value >= 0x80
    )


def _is_dollar_tag_start(value: int) -> bool:
    return (
        0x41 <= value <= 0x5A
        or value == 0x5F
        or 0x61 <= value <= 0x7A
        or value >= 0x80
    )


def _is_dollar_tag_byte(value: int) -> bool:
    return (
        0x30 <= value <= 0x39
        or 0x41 <= value <= 0x5A
        or value == 0x5F
        or 0x61 <= value <= 0x7A
        or value >= 0x80
    )


def _dollar_quote_end(line: bytes, start: int) -> int | None:
    """Return the end of a PostgreSQL dollar-quote delimiter at *start*, if any."""
    index = start + 1
    if index < len(line) and line[index] == 0x24:
        return index + 1
    if index >= len(line) or not _is_dollar_tag_start(line[index]):
        return None
    index += 1
    while index < len(line) and _is_dollar_tag_byte(line[index]):
        index += 1
    if index < len(line) and line[index] == 0x24:
        return index + 1
    return None


def _extract_identity_prelude(lines: Iterable[bytes] | bytes) -> bytes:
    """Build safe DROP IDENTITY statements from the leading clean section."""
    if isinstance(lines, (bytes, bytearray)):
        lines = bytes(lines).splitlines(keepends=True)

    prelude = []
    state = "normal"
    block_comment_depth = 0
    dollar_tag = b""
    single_escape = False
    statement_start = True

    for line in lines:
        stripped = line.strip()
        if state == "normal" and statement_start and stripped:
            # The clean section precedes the objects it drops. Once the first
            # object is created (or data is copied), there is nothing left to fix.
            if _STOP_STATEMENT_RE.match(stripped):
                break
            match = _IDENTITY_STATEMENT_RE.fullmatch(stripped)
            if match:
                prelude.append(match.group("prefix") + _DROP_IDENTITY_SUFFIX)

        index = 0
        length = len(line)
        while index < length:
            if state == "normal":
                char = line[index]
                if char == 0x2D and index + 1 < length and line[index + 1] == 0x2D:
                    # A line comment ends at the newline; statement_start is
                    # unchanged by comments.
                    break
                if char == 0x2F and index + 1 < length and line[index + 1] == 0x2A:
                    state = "block_comment"
                    block_comment_depth = 1
                    index += 2
                    continue
                if char == 0x27:
                    single_escape = (
                        index > 0
                        and line[index - 1] in (0x45, 0x65)
                        and (index == 1 or not _is_identifier_byte(line[index - 2]))
                    )
                    state = "single"
                    index += 1
                    continue
                if char == 0x22:
                    state = "double"
                    index += 1
                    continue
                if char == 0x24:
                    if index == 0 or not _is_identifier_byte(line[index - 1]):
                        dollar_end = _dollar_quote_end(line, index)
                        if dollar_end is not None:
                            dollar_tag = line[index:dollar_end]
                            state = "dollar"
                            index = dollar_end
                            continue
                    statement_start = False
                    index += 1
                    continue
                if char == 0x3B:
                    statement_start = True
                    index += 1
                    continue
                if char in b" \t\r\n\f\v":
                    index += 1
                    continue
                statement_start = False
                index += 1
            elif state == "block_comment":
                if line.startswith(b"/*", index):
                    block_comment_depth += 1
                    index += 2
                elif line.startswith(b"*/", index):
                    block_comment_depth -= 1
                    index += 2
                    if block_comment_depth == 0:
                        state = "normal"
                else:
                    index += 1
            elif state == "single":
                char = line[index]
                if single_escape and char == 0x5C:
                    index += 2
                    continue
                if char == 0x27:
                    if index + 1 < length and line[index + 1] == 0x27:
                        index += 2
                        continue
                    state = "normal"
                    index += 1
                    continue
                index += 1
            elif state == "double":
                char = line[index]
                if char == 0x22:
                    if index + 1 < length and line[index + 1] == 0x22:
                        index += 2
                        continue
                    state = "normal"
                    index += 1
                    continue
                index += 1
            else:
                # state == "dollar": find the matching dollar-quote delimiter.
                if line.startswith(dollar_tag, index):
                    index += len(dollar_tag)
                    state = "normal"
                    dollar_tag = b""
                else:
                    index += 1

    return b"".join(prelude)


def _identity_prelude_from_sql(sql: bytes) -> bytes:
    """Build safe DROP IDENTITY statements for clean-section ALTER statements."""
    return _extract_identity_prelude(sql)


def _identity_prelude_from_text_dump(dump) -> bytes:
    """Build DROP IDENTITY statements from the clean section of a text dump."""
    return _extract_identity_prelude(dump)


@contextmanager
def _identity_prelude_file(prelude: bytes):
    """Write *prelude* to a temporary SQL file and yield its path."""
    fd, path = tempfile.mkstemp(
        prefix="dbbackup_identity_", suffix=".sql", dir=settings.TMP_DIR
    )
    try:
        with os.fdopen(fd, "wb") as prelude_file:
            prelude_file.write(prelude)
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            logger.debug(
                "Could not remove the identity prelude file %s", path, exc_info=True
            )

# Connection options understood by the PostgreSQL command line tools, mapped to
# the ``libpq`` environment variable carrying each one. It mirrors
# ``settings_to_cmd_args_env`` in ``django/db/backends/postgresql/client.py``,
# so that ``pg_dump``, ``psql`` and ``pg_restore`` connect with the same TLS,
# client certificate, password file and service settings as the ORM does.
PG_OPTIONS_ENV_VARS: dict[str, str] = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "passfile": "PGPASSFILE",
    "service": "PGSERVICE",
}


def _host_requires_uri_quoting(host: str) -> bool:
    # Match *nix paths (e.g. /run/postgres) and Windows paths (e.g. C:\path\to\socket)
    return host.startswith(("/", "@")) or (
        len(host) >= 3 and host[0].isalpha() and host[1] == ":" and host[2] in ("/", "\\")
    )


def _is_bare_ipv6_host(host: str) -> bool:
    """Return whether *host* is an unbracketed IPv6 literal.

    Django/psycopg carry IPv6 addresses without brackets (``::1``,
    ``2001:db8::1234``), but the URI hostspec requires brackets, so they are
    added here. Hosts which already carry brackets are left untouched.
    """
    if host.startswith("["):
        return False
    if ":" not in host:
        return False
    return all(char in "0123456789abcdefABCDEF:." for char in host)


def parse_postgres_options_env(connector: PgDumpBinaryConnector | PgDumpConnector) -> dict[str, str]:
    """
    Translate the ``OPTIONS`` setting of a Postgres connection into the ``libpq``
    environment variables understood by the command line tools.

    The options are passed through the environment rather than appended to the
    connection URI because ``libpq`` expands ``%XX`` triplets only: a path
    encoded with ``quote_plus`` semantics would reach the tools with its spaces
    turned into ``+`` and would not be found.

    Args:
        connector: Database connector instance with settings

    Returns:
        dict: Environment variables to apply to the command
    """
    options = connector.settings.get("OPTIONS") or {}
    return {env_var: str(options[option]) for option, env_var in PG_OPTIONS_ENV_VARS.items() if options.get(option)}


def parse_postgres_settings(connector: PgDumpBinaryConnector | PgDumpConnector) -> tuple[str, dict[Any, Any]]:
    """
    Parse the common Postgres connectors settings and
    generate a portion of the command string and any
    relevant environment variables.

    Args:
        connector: Database connector instance with settings

    Returns:
        tuple: (cmd_part, environment_dict)
    """
    host = connector.settings.get("HOST")
    if host is None:
        host = "localhost"
    elif _host_requires_uri_quoting(host):
        host = quote(host, safe="")
    elif _is_bare_ipv6_host(host):
        host = f"[{host}]"
    # The database name and the user are percent-encoded with ``safe=""`` so
    # URI-reserved characters (spaces, ``/``, ``?``, ``#``, ``%``, quotes)
    # cannot corrupt the libpq URI nor split the shell command line.
    cmd_part = quote(str(connector.settings.get("NAME") or ""), safe="")
    user = quote(str(connector.settings.get("USER") or ""), safe="")
    password = connector.settings.get("PASSWORD", -1)
    if user:
        host = f"@{host}"
    port = f":{connector.settings.get('PORT')}" if connector.settings.get("PORT") else ""
    cmd_part = f"--dbname=postgresql://{user}{host}{port}/{cmd_part}"
    env = parse_postgres_options_env(connector)
    if password is None:
        cmd_part += " --no-password"
    elif password not in ("", -1):
        env["PGPASSWORD"] = password
    return cmd_part, env


class PgDumpConnector(BaseCommandDBConnector):
    """
    PostgreSQL connector, it uses `pg_dump` to create an SQL text file
    and `psql` for restore it.
    """

    extension = "psql"
    dump_cmd = "pg_dump"
    restore_cmd = "psql"
    single_transaction = True
    uses_single_transaction = True
    drop = True
    if_exists = True
    schemas: ClassVar[list[str] | None] = []

    def _create_dump(self):
        cmd_part, pg_env = parse_postgres_settings(self)
        cmd = f"{self.dump_cmd} {cmd_part}"

        for table in self.exclude:
            cmd += f" --exclude-table-data={shlex.quote(table)}"

        if self.drop:
            cmd += " --clean"

        # ``pg_dump`` rejects ``--if-exists`` without ``--clean`` (fatal:
        # "option --if-exists requires option -c/--clean").
        if self.drop and self.if_exists:
            cmd += " --if-exists"

        if self.schemas:
            # ``pg_dump -n`` selects a schema; quote it so names with spaces
            # or quotes survive the shell-style command splitting.
            for schema in self.schemas:
                cmd += f" -n {shlex.quote(schema)}"

        if dump_options := self._format_dump_options():
            cmd += f" {dump_options}"
        if self.dump_suffix:
            self._warn_deprecated_setting("dump_suffix")
        cmd = f"{self.dump_prefix} {cmd} {self.dump_suffix}"
        stdout, _stderr = self.run_command(cmd, env={**self.dump_env, **pg_env})
        return stdout

    def _target_has_identity_columns(self) -> bool:
        """
        Return whether the target database contains identity columns.

        A dump created from serial columns only fails when it is restored over a
        table which now uses an identity column, so the extra restore work is
        skipped for databases without identity columns.
        """
        if self.connection.vendor != "postgresql":
            return False

        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_catalog.pg_attribute "
                    "WHERE attidentity IN ('a', 'd') AND NOT attisdropped"
                    ")"
                )
                row = cursor.fetchone()
            return bool(row and row[0])
        except DjangoDBError:
            logger.warning(
                "Could not check the target database for identity columns; "
                "using the standard restore command.",
                exc_info=True,
            )
            return False

    def _restore_dump(self, dump):
        cmd_part, pg_env = parse_postgres_settings(self)
        cmd = f"{self.restore_cmd} {cmd_part}"

        # without this, psql terminates with an exit value of 0 regardless of errors
        cmd += " --set ON_ERROR_STOP=on"

        # ``psql`` has no schema filter: its ``-n`` is ``--no-readline`` and
        # takes no argument. The schema selection already happened at dump
        # time, so the restore runs against the dumped schema set as is.

        if self.single_transaction:
            cmd += " --single-transaction"

        if restore_options := self._format_restore_options():
            cmd += f" {restore_options}"
        if self.restore_suffix:
            self._warn_deprecated_setting("restore_suffix")

        prelude = b""
        if self._target_has_identity_columns():
            # Text dumps carry their clean statements inside the file, so they
            # must be handled even when the restore is told not to drop objects.
            prelude = _identity_prelude_from_text_dump(dump)
            dump.seek(0)

        if not prelude:
            # The database name is already carried by the ``--dbname=`` URI;
            # a leftover positional argument would be consumed by ``psql`` as
            # the login username whenever the URI has no user component.
            cmd = f"{self.restore_prefix} {cmd} {self.restore_suffix}"
            stdout, stderr = self.run_command(
                cmd, stdin=dump, env={**self.restore_env, **pg_env}
            )
            return stdout, stderr

        # Run the generated statements and the dump in a single psql session, so
        # the identity properties are dropped inside the same transaction as the
        # restore and rolled back if the restore fails.
        with _identity_prelude_file(prelude) as prelude_path:
            cmd += f" -f {shlex.quote(prelude_path)} -f -"
            cmd = f"{self.restore_prefix} {cmd} {self.restore_suffix}"
            stdout, stderr = self.run_command(
                cmd, stdin=dump, env={**self.restore_env, **pg_env}
            )
            return stdout, stderr


class PgDumpGisConnector(PgDumpConnector):
    """
    PostgreGIS connector, same than :class:`PgDumpGisConnector` but enable
    postgis if not made.
    """

    psql_cmd = "psql"

    def _enable_postgis(self):
        cmd = f'{self.psql_cmd} -c "CREATE EXTENSION IF NOT EXISTS postgis;"'
        cmd += f" --username={shlex.quote(self.settings['ADMIN_USER'])}"
        cmd += " --no-password"

        # Without ``--dbname`` psql connects to the database named after the
        # ``--username`` role (e.g. 'postgres') instead of the database being
        # backed up, which would enable PostGIS in the wrong database.
        if self.settings.get("NAME"):
            cmd += f" --dbname={shlex.quote(str(self.settings['NAME']))}"

        if self.settings.get("HOST"):
            host = str(self.settings["HOST"])
            if host.startswith("[") and host.endswith("]"):
                # Brackets are URI-only syntax; ``psql --host`` wants the bare address.
                host = host[1:-1]
            cmd += f" --host={shlex.quote(host)}"

        if self.settings.get("PORT"):
            cmd += f" --port={shlex.quote(str(self.settings['PORT']))}"

        # This is a separate psql invocation: it needs the same TLS settings as
        # the restore it precedes, otherwise it cannot authenticate with a
        # client certificate and the PostGIS activation fails.
        env = {**self.restore_env, **parse_postgres_options_env(self)}
        # "--no-password" only forbids the interactive prompt, libpq still
        # reads PGPASSWORD, so the credentials of ADMIN_USER go there.
        admin_password = self.settings.get("ADMIN_PASSWORD")
        if admin_password:
            env["PGPASSWORD"] = str(admin_password)

        return self.run_command(cmd, env=env)

    def _restore_dump(self, dump):
        if self.settings.get("ADMIN_USER"):
            self._enable_postgis()
        return super()._restore_dump(dump)


class PgDumpBinaryConnector(PgDumpConnector):
    """
    PostgreSQL connector, it uses `pg_dump` to create an SQL text file
    and `pg_restore` for restore it.
    """

    extension = "psql.bin"
    dump_cmd = "pg_dump"
    restore_cmd = "pg_restore"
    psql_cmd = "psql"
    single_transaction = True
    drop = True
    if_exists = True
    pg_options = None

    def _create_dump(self):
        cmd_part, pg_env = parse_postgres_settings(self)
        cmd = f"{self.dump_cmd} {cmd_part}"

        cmd += " --format=custom"
        for table in self.exclude:
            cmd += f" --exclude-table-data={shlex.quote(table)}"

        if self.schemas:
            # Quote each schema so names with spaces or quotes survive the
            # shell-style command splitting.
            for schema in self.schemas:
                cmd += f" -n {shlex.quote(schema)}"

        if dump_options := self._format_dump_options():
            cmd += f" {dump_options}"
        if self.dump_suffix:
            self._warn_deprecated_setting("dump_suffix")
        cmd = f"{self.dump_prefix} {cmd} {self.dump_suffix}"
        stdout, _ = self.run_command(cmd, env={**self.dump_env, **pg_env})
        return stdout

    def _pg_options_allow_sql_generation(self) -> bool:
        """
        Return whether restore options can be combined with ``pg_restore -f``.

        ``--jobs``, ``--dbname``, ``--file`` and ``--role`` are incompatible with
        writing the archive to standard output, which the identity-column restore
        requires.  ``--role`` would be silently ignored by ``pg_restore -f``.
        """
        for option in self._restore_option_tokens():
            if option in (
                "-j",
                "--jobs",
                "-d",
                "--dbname",
                "-f",
                "--file",
                "--role",
            ):
                return False
            if option.startswith(("--jobs=", "--dbname=", "--file=", "--role=")):
                return False
            if option.startswith("-j") and not option.startswith("--"):
                return False
            if option.startswith("-d") and not option.startswith("--"):
                return False
            if option.startswith("-f") and not option.startswith("--"):
                return False

        return True

    def _pg_options_tokens(self) -> list[str]:
        """Return ``pg_options`` as a list of command line arguments."""
        return self._normalize_options(self.pg_options)

    def _restore_suffix_tokens(self) -> list[str]:
        """Return ``restore_suffix`` as a list of command line arguments."""
        return self._normalize_options(self.restore_suffix)

    def _restore_option_tokens(self) -> list[str]:
        """Return combined ``restore_options``, ``pg_options``, and ``restore_suffix`` arguments."""
        return [*self._get_restore_option_tokens(), *self._pg_options_tokens(), *self._restore_suffix_tokens()]

    def _pg_options_select_pre_data(self) -> bool:
        """
        Return whether restore options include the pre-data section.

        Only the pre-data section contains the clean statements which drop
        serial defaults, so the identity-column workaround is unnecessary when
        the caller restores data or post-data only.
        """
        options = self._restore_option_tokens()
        if "-a" in options or "--data-only" in options:
            return False

        sections = []
        for index, option in enumerate(options):
            if option == "--section":
                if index + 1 < len(options):
                    sections.append(options[index + 1])
            elif option.startswith("--section="):
                sections.append(option.split("=", 1)[1])

        return not sections or "pre-data" in sections

    def _pg_options_single_transaction(self) -> bool:
        """Return whether restore options ask for a single transaction."""
        return any(
            option in ("-1", "--single-transaction")
            for option in self._restore_option_tokens()
        )

    def _build_pg_restore_sql_cmd(self, pre_data: bool = False) -> str:
        """Build a ``pg_restore`` command which writes SQL to standard output."""
        cmd = []
        if self.restore_prefix:
            cmd.extend(
                self.restore_prefix
                if isinstance(self.restore_prefix, list)
                else [self.restore_prefix]
            )
        if self.restore_cmd:
            cmd.extend(
                self.restore_cmd
                if isinstance(self.restore_cmd, list)
                else [self.restore_cmd]
            )
        if self.restore_options:
            options = [
                option
                for option in self._get_restore_option_tokens()
                if option not in ("-1", "--single-transaction")
            ]
            if options:
                cmd.append(self._format_options(options))
        if self.pg_options:
            self._warn_deprecated_setting("pg_options")
            # ``--single-transaction`` only wraps the generated SQL in
            # BEGIN/COMMIT. The prelude has to run in the same transaction as
            # the dump, so the psql invocation owns transaction handling.
            options = [
                option
                for option in self._pg_options_tokens()
                if option not in ("-1", "--single-transaction")
            ]
            if options:
                cmd.append(self._format_options(options))

        cmd.extend(["-f", "-"])

        if self.drop:
            cmd.append("--clean")

        if self.schemas:
            for schema in self.schemas:
                cmd.extend(["-n", shlex.quote(schema)])

        # ``pg_restore`` rejects ``--if-exists`` without ``--clean`` (fatal:
        # "option --if-exists requires option -c/--clean").
        if self.drop and self.if_exists:
            cmd.append("--if-exists")

        if pre_data:
            cmd.append("--section=pre-data")

        if self.restore_suffix:
            self._warn_deprecated_setting("restore_suffix")
            suffix_options = [
                option for option in self._restore_suffix_tokens() if option not in ("-1", "--single-transaction")
            ]
            if suffix_options:
                cmd.append(self._format_options(suffix_options))

        return " ".join(cmd)

    def _identity_prelude_from_archive(self, dump, pg_env) -> bytes:
        """Return the DROP IDENTITY statements needed by the archive in *dump*."""
        cmd = self._build_pg_restore_sql_cmd(pre_data=True)
        stdout, _ = self.run_command(cmd, stdin=dump, env={**self.restore_env, **pg_env})
        dump.seek(0)
        return _identity_prelude_from_sql(stdout.read())

    def _restore_dump_with_identity_prelude(self, prelude, full_sql, cmd_part, pg_env):
        """Restore the generated SQL together with the identity prelude."""
        with _identity_prelude_file(prelude) as prelude_path:
            cmd = []
            if self.restore_prefix:
                cmd.extend(
                    self.restore_prefix
                    if isinstance(self.restore_prefix, list)
                    else [self.restore_prefix]
                )
            cmd.append(self.psql_cmd)
            cmd.append(cmd_part)
            cmd.extend(["--set", "ON_ERROR_STOP=on"])
            if self.single_transaction or self._pg_options_single_transaction():
                cmd.append("--single-transaction")
            else:
                logger.warning(
                    "Restoring a serial-backed dump over identity columns without "
                    "a single transaction; a failed restore may leave the identity "
                    "property dropped."
                )
            cmd.extend(["-f", shlex.quote(prelude_path), "-f", "-"])

            stdout, _ = self.run_command(
                " ".join(cmd), stdin=full_sql, env={**self.restore_env, **pg_env}
            )
            return stdout

    def _restore_dump(self, dump: str):
        """
        Restore a PostgreSQL dump using subprocess with argument list.

        Assumes that restore_prefix, restore_cmd, pg_options, and restore_suffix
        are either None, strings (single args), or lists of strings.

        Builds the command as a list.
        """

        cmd_part, pg_env = parse_postgres_settings(self)

        if (
            self.drop
            and self._target_has_identity_columns()
            and self._pg_options_allow_sql_generation()
            and self._pg_options_select_pre_data()
        ):
            try:
                prelude = self._identity_prelude_from_archive(dump, pg_env)
            except CommandConnectorError:
                logger.warning(
                    "Could not generate SQL from the dump to prepare the "
                    "identity-column restore; using the standard restore command.",
                    exc_info=True,
                )
                dump.seek(0)
            else:
                if prelude:
                    try:
                        full_sql, _ = self.run_command(
                            self._build_pg_restore_sql_cmd(),
                            stdin=dump,
                            env={**self.restore_env, **pg_env},
                        )
                    except CommandConnectorError:
                        logger.warning(
                            "Could not generate the dump's SQL for the "
                            "identity-column restore; using the standard restore "
                            "command.",
                            exc_info=True,
                        )
                        dump.seek(0)
                    else:
                        return self._restore_dump_with_identity_prelude(
                            prelude, full_sql, cmd_part, pg_env
                        )

        cmd = []

        # Flatten optional values
        if self.restore_prefix:
            cmd.extend(self.restore_prefix if isinstance(self.restore_prefix, list) else [self.restore_prefix])

        if self.restore_cmd:
            cmd.extend(self.restore_cmd if isinstance(self.restore_cmd, list) else [self.restore_cmd])

        if restore_options := self._format_restore_options():
            cmd.append(restore_options)

        if self.pg_options:
            self._warn_deprecated_setting("pg_options")
            if isinstance(self.pg_options, list):
                # Quote each option so values with spaces or quotes survive
                # the shell-style command splitting.
                cmd.extend(shlex.quote(option) for option in self.pg_options)
            else:
                cmd.append(self.pg_options)

        cmd.extend([cmd_part])

        if self.single_transaction:
            cmd.extend(["--single-transaction"])

        if self.drop:
            cmd.extend(["--clean"])

        if self.schemas:
            for schema in self.schemas:
                cmd.extend(["-n", shlex.quote(schema)])

        # ``pg_restore`` rejects ``--if-exists`` without ``--clean``.
        if self.drop and self.if_exists:
            cmd.extend(["--if-exists"])

        if self.restore_suffix:
            self._warn_deprecated_setting("restore_suffix")
            cmd.extend(self.restore_suffix if isinstance(self.restore_suffix, list) else [self.restore_suffix])

        cmd_str = " ".join(cmd)
        stdout, _ = self.run_command(cmd_str, stdin=dump, env={**self.restore_env, **pg_env})

        return stdout
