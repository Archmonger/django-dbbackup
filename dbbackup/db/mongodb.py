import shlex

from dbbackup.db.base import BaseCommandDBConnector


class MongoDumpConnector(BaseCommandDBConnector):
    """
    MongoDB connector, creates dump with ``mongodump`` and restore with
    ``mongorestore``.
    """

    dump_cmd = "mongodump"
    restore_cmd = "mongorestore"
    object_check = True
    drop = True

    def _host_spec(self):
        """Build the --host value, quoting it and only appending the default
        port when the host carries none.

        Appending ":PORT" blindly corrupts replica-set seed lists whose
        members already carry ports (``rs0/h1:27017,h2:27017`` would become
        ``...,h2:27017:27017``, an invalid seed list).
        """
        host = self.settings.get("HOST") or "localhost"
        port = self.settings.get("PORT") or 27017
        if ":" in host:
            return shlex.quote(host)
        return shlex.quote(f"{host}:{port}")

    def _create_dump(self):
        cmd = f"{self.dump_cmd} --db {shlex.quote(self.settings['NAME'])}"
        cmd += f" --host {self._host_spec()}"
        if self.settings.get("USER"):
            cmd += f" --username {shlex.quote(self.settings['USER'])}"
        if self.settings.get("PASSWORD"):
            cmd += f" --password {shlex.quote(self.settings['PASSWORD'])}"

        if self.settings.get("AUTH_SOURCE"):
            cmd += f" --authenticationDatabase {shlex.quote(self.settings['AUTH_SOURCE'])}"
        for collection in self.exclude:
            cmd += f" --excludeCollection {shlex.quote(collection)}"
        cmd += " --archive"
        if dump_options := self._format_dump_options():
            cmd += f" {dump_options}"
        if self.dump_suffix:
            self._warn_deprecated_setting("dump_suffix")
        cmd = f"{self.dump_prefix} {cmd} {self.dump_suffix}"
        stdout, _stderr = self.run_command(cmd, env=self.dump_env)
        return stdout

    def _restore_dump(self, dump):
        cmd = self.restore_cmd
        cmd += f" --host {self._host_spec()}"
        if self.settings.get("USER"):
            cmd += f" --username {shlex.quote(self.settings['USER'])}"
        if self.settings.get("PASSWORD"):
            cmd += f" --password {shlex.quote(self.settings['PASSWORD'])}"

        if self.settings.get("AUTH_SOURCE"):
            cmd += f" --authenticationDatabase {shlex.quote(self.settings['AUTH_SOURCE'])}"
        if self.object_check:
            cmd += " --objcheck"
        if self.drop:
            cmd += " --drop"
        cmd += " --archive"
        if restore_options := self._format_restore_options():
            cmd += f" {restore_options}"
        if self.restore_suffix:
            self._warn_deprecated_setting("restore_suffix")
        cmd = f"{self.restore_prefix} {cmd} {self.restore_suffix}"
        return self.run_command(cmd, stdin=dump, env=self.restore_env)
