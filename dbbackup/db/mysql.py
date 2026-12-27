import shlex

from dbbackup.db.base import BaseCommandDBConnector


class MysqlDumpConnector(BaseCommandDBConnector):
    """
    MySQL connector, creates dump with ``mysqldump`` and restore with
    ``mysql``.
    """

    dump_cmd = "mysqldump"
    restore_cmd = "mysql"

    def _connection_target(self):
        host = self.settings.get("HOST")
        if host and host.startswith("/"):
            return f" --socket={shlex.quote(host)}"

        options = f" --host={shlex.quote(host)}" if host else ""
        if port := self.settings.get("PORT"):
            options += f" --port={port}"
        return options

    def _create_dump(self):
        cmd = f"{self.dump_cmd} --quick"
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
