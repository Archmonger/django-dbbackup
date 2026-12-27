import logging
import shlex

from django.db import Error as DjangoDBError

from dbbackup.db.base import BaseCommandDBConnector

logger = logging.getLogger("dbbackup.command")

#: Storage engines whose tables take part in transactions and therefore get a
#: consistent snapshot from ``mysqldump --single-transaction``. Every other
#: engine (MyISAM, MEMORY, ARCHIVE, CSV, ...) is dumped without snapshot
#: guarantees and is reported by
#: :meth:`MysqlDumpConnector._warn_non_transactional_tables`.
_TRANSACTIONAL_ENGINES = ("InnoDB", "NDB", "NDBCLUSTER")


class MysqlDumpConnector(BaseCommandDBConnector):
    """
    MySQL connector, creates dump with ``mysqldump`` and restore with
    ``mysql``.
    """

    dump_cmd = "mysqldump"
    restore_cmd = "mysql"

    #: Dump with ``mysqldump --single-transaction`` so transactional (InnoDB)
    #: tables get a consistent snapshot without locking the database. Set
    #: ``SINGLE_TRANSACTION: False`` in ``DBBACKUP_CONNECTORS`` to go back to
    #: the locking behaviour.
    single_transaction = True

    #: Whether this connector honours the ``SINGLE_TRANSACTION`` setting. Used
    #: by :class:`~dbbackup.db.base.BaseDBConnector` to warn when the setting
    #: is configured on a connector that ignores it.
    uses_single_transaction = True

    #: Seconds ``mysqldump`` may wait for a table or metadata lock before
    #: failing. ``--single-transaction`` only produces a consistent snapshot
    #: when the dump is not stuck behind a long-running writer, so the wait is
    #: bounded (``SET SESSION lock_wait_timeout``) and a blocked backup fails
    #: fast instead of hanging. ``None`` disables the bound.
    lock_wait_timeout: int | None = 300

    def _connection_target(self):
        host = self.settings.get("HOST")
        if host and host.startswith("/"):
            return f" --socket={shlex.quote(host)}"

        options = f" --host={shlex.quote(host)}" if host else ""
        if port := self.settings.get("PORT"):
            options += f" --port={port}"
        return options

    @staticmethod
    def _has_option(tokens, *names):
        """Whether any of ``names`` appears among the normalized option tokens."""
        return any(token in names for token in tokens)

    def _uses_single_transaction(self, tokens) -> bool:
        """Whether the effective dump runs with ``--single-transaction``."""
        if not self.single_transaction:
            return False
        if self._has_option(tokens, "--single-transaction"):
            return True
        # --single-transaction is mutually exclusive with the table-locking
        # options, so an explicit --lock-tables / --lock-all-tables disables it.
        return not self._has_option(tokens, "--skip-single-transaction", "--lock-tables", "--lock-all-tables")

    def _wants_lock_wait_timeout(self, tokens) -> bool:
        """Whether the bounded ``lock_wait_timeout`` should be applied."""
        if self.lock_wait_timeout is None:
            return False
        # --init-command replaces any init command already defined (option
        # files included), so a user-provided one wins.
        return not any(token == "--init-command" or token.startswith("--init-command") for token in tokens)

    def _warn_non_transactional_tables(self) -> None:
        """
        Warn about tables whose storage engine ignores the ``--single-transaction``
        snapshot. Best effort: any failure to introspect is logged and skipped.
        """
        if self.connection.vendor != "mysql":
            return
        name = self.settings["NAME"]
        placeholders = ", ".join(["%s"] * len(_TRANSACTIONAL_ENGINES))
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES"
                    " WHERE TABLE_SCHEMA = %s AND ENGINE IS NOT NULL"
                    f" AND ENGINE NOT IN ({placeholders})",
                    [name, *_TRANSACTIONAL_ENGINES],
                )
                offenders = cursor.fetchall()
        except DjangoDBError:
            logger.warning(
                "Could not inspect storage engines of database %r; skipping the non-transactional table check.",
                name,
                exc_info=True,
            )
            return
        if offenders:
            listing = ", ".join(f"{table} ({engine})" for table, engine in offenders)
            logger.warning(
                "mysqldump --single-transaction only gives a consistent snapshot of transactional tables."
                " These tables of database %r use a non-transactional engine and may be dumped inconsistently:"
                " %s. Convert them to InnoDB, or disable SINGLE_TRANSACTION for this connector.",
                name,
                listing,
            )

    def _create_dump(self):
        tokens = self._get_dump_option_tokens()
        single_transaction = self._uses_single_transaction(tokens)
        if single_transaction:
            self._warn_non_transactional_tables()
        cmd = f"{self.dump_cmd} --quick"
        if single_transaction and not self._has_option(tokens, "--single-transaction"):
            cmd += " --single-transaction"
        if self._wants_lock_wait_timeout(tokens):
            cmd += f" --init-command={shlex.quote(f'SET SESSION lock_wait_timeout={self.lock_wait_timeout}')}"
        cmd += self._connection_target()
        if self.settings.get("USER"):
            cmd += f" --user={shlex.quote(self.settings['USER'])}"
        if self.settings.get("PASSWORD"):
            cmd += f" --password={shlex.quote(self.settings['PASSWORD'])}"

        name = self.settings["NAME"]
        for table in self.exclude:
            cmd += f" --ignore-table={shlex.quote(name + '.' + table)}"
        if dump_options := self._format_dump_options():
            cmd += f" {dump_options}"
        cmd += f" {shlex.quote(name)}"
        if self.dump_suffix:
            self._warn_deprecated_setting("dump_suffix")
        cmd = f"{self.dump_prefix} {cmd} {self.dump_suffix}"
        stdout, _stderr = self.run_command(cmd, env=self.dump_env)
        return stdout

    def _restore_dump(self, dump):
        cmd = f"{self.restore_cmd}"
        cmd += self._connection_target()
        if self.settings.get("USER"):
            cmd += f" --user={shlex.quote(self.settings['USER'])}"
        if self.settings.get("PASSWORD"):
            cmd += f" --password={shlex.quote(self.settings['PASSWORD'])}"

        if restore_options := self._format_restore_options():
            cmd += f" {restore_options}"
        cmd += f" {shlex.quote(self.settings['NAME'])}"
        if self.restore_suffix:
            self._warn_deprecated_setting("restore_suffix")
        cmd = f"{self.restore_prefix} {cmd} {self.restore_suffix}"
        stdout, stderr = self.run_command(cmd, stdin=dump, env=self.restore_env)
        return stdout, stderr
