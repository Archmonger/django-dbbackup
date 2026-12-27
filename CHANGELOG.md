# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
Using the following categories, list your changes in this order:
[Added, Changed, Deprecated, Removed, Fixed, Security]

Don't forget to remove deprecated code on each major release!
-->

## [Unreleased]

### Added

- MySQL dumps now run with `mysqldump --single-transaction` by default, giving transactional (InnoDB) tables a consistent snapshot without locking the database. Disable per connector with `SINGLE_TRANSACTION: False` in `DBBACKUP_CONNECTORS`; an explicit `--single-transaction` or `--lock-tables` in `DUMP_OPTIONS` still wins.
- MySQL dumps bound the wait for table and metadata locks with `--init-command=SET SESSION lock_wait_timeout=...` (default 300 seconds, configurable with `LOCK_WAIT_TIMEOUT`, `None` disables) so a backup stalled behind a long-running writer fails fast instead of hanging. A user-provided `--init-command` in `DUMP_OPTIONS` takes precedence.
- MySQL dumps warn (logger `dbbackup.command`) about tables whose storage engine does not participate in the `--single-transaction` snapshot, e.g. MyISAM or MEMORY tables.

### Changed

- Setting `SINGLE_TRANSACTION` on a connector that does not use it (SQLite, MongoDB, the plain Django connector) now emits a `UserWarning`.

## [5.4.7] - 2026-12-26

### Added

- Added unified `DUMP_OPTIONS` and `RESTORE_OPTIONS` settings for command-line database connectors (accepting either a string or a list of strings, placed before positional database arguments on MySQL and PostgreSQL `psql`, and integrated with `PgDumpBinaryConnector` identity-column restores), along with `--dump-options` on `dbbackup` and `--restore-options` on `dbrestore`.
- Added `--dump-suffix` to `dbbackup` and `--restore-suffix` to `dbrestore` to override `DUMP_SUFFIX` and `RESTORE_SUFFIX` per invocation for command-line database connectors.

### Deprecated

- Deprecated the `DUMP_SUFFIX`, `RESTORE_SUFFIX`, and `PG_OPTIONS` connector settings as well as the `--dump-suffix`, `--restore-suffix`, and `--pg-options` CLI options in favor of `DUMP_OPTIONS` / `RESTORE_OPTIONS` and `--dump-options` / `--restore-options`. The deprecated settings and flags continue to work and emit a `DeprecationWarning`.

### Fixed

- `dbbackup --clean` and `dbrestore --database` no longer use the backups of another database when the database alias is part of its filenames, such as `app` and `app_archive`, or a server name which contains the alias.
- `dbbackup` system checks (W001-W008) are now registered when the app becomes ready, and callable `FILENAME_TEMPLATE`/`MEDIA_FILENAME_TEMPLATE` settings are called with the documented `**kwargs` convention.
- User-provided `LOGGING` configuration for the `dbbackup` logger is no longer clobbered by `dbbackup.log.load()`, and `DbbackupAdminEmailHandler` now respects its `email_backend` setting.
- `encrypt_file()` now keeps GPG output inside its temporary directory even for absolute, Windows drive/UNC, or `..`-prefixed filenames, preserves POSIX forward-slash storage keys for hierarchical filenames (creating subdirectories), accepts file-like objects without a `.mode` attribute, and cleans up its temporary directory.
- `unencrypt_file()` and `uncompress_file()` strip only a single trailing `.gpg`/`.gz` suffix, so filenames containing those parts (e.g. `app.gz.example.com-2026-01-01-120000.tar.gz`) are no longer mangled; decrypting a file named `.gpg` now raises `DecryptionError` instead of `IsADirectoryError`.
- `create_spooled_temporary_file()` can now read read-only input files and closes the input file handle.
- `handle_size()` preserves the input stream's position, and `email_uncaught_exception()` returns the wrapped function's return value instead of `None`.
- `filename_generate()` and `normalize_database_name()` accept `pathlib.Path` (and other `os.PathLike`) `database_name` values and normalize Windows-style path separators regardless of host OS.
- `filename_to_date()` returns `None` for date-shaped tokens that are not valid dates (e.g. `1234-56-78-901234`) and uses the rightmost valid match; `datefmt_to_regex()` handles the `%%` literal, escapes regex special characters in literal parts of the format, and supports the `%G`, `%p`, `%V`, and `%u` directives.
- `validate_user_metadata()` no longer swallows and wraps `CommandError` from custom validator callbacks, and metadata load errors are logged with the actual exception message instead of a raw `%s` placeholder.
- `get_storage()` and `Storage()` no longer overwrite explicit caller options with `settings.STORAGE_OPTIONS`; `Storage.list_backups()` now ignores files with invalid calendar dates, matches `servername` at its template position with whole component boundaries (including custom template placements), and classifies `.tar`/`.gz`/`.gpg` by extension tokens rather than partial matches anywhere in the filename.
- `Storage.clean_old_backups()` now uses `CLEANUP_KEEP` (instead of `CLEANUP_KEEP_MEDIA`) when `content_type=None`, `Storage._normalize_listed_name()` strips leading-slash `location` prefixes, and `Storage.write_file()` returns the actual saved filename (with defensive `allow_overwrite` on Django 6+ so `.metadata` sidecars stay paired); `BaseDbBackupCommand.write_to_storage()` propagates that name to backup metadata and signals.
- `DjangoConnector` now targets its configured `database_name` (instead of always `default`), decodes UTF-8 incrementally across 8 KiB chunk boundaries, and cleans up temporary fixture files on copy errors.
- `SqliteConnector` now strips SQL comments and flattens multi-line `CREATE TABLE` DDL without gluing tokens or altering string literals/quoted identifiers (and adds `IF NOT EXISTS` to `CREATE UNIQUE INDEX`), skips SQLite-reported virtual-table shadow tables (not ordinary tables sharing their prefix) while quoting virtual-table column lists and preserving `rowid` values, orders restored tables by foreign-key dependencies (case-insensitively) to avoid `ON DELETE CASCADE` data loss inside `transaction.atomic()`, and omits indexes/triggers/views belonging to excluded tables or triggers/views referencing them in table positions.
- `SqliteBackupConnector` now raises `RestoreError` on empty (0-byte) dumps instead of silently wiping the target database.
- `MysqlDumpConnector` and `MongoDumpConnector` now shell-quote `NAME`, `USER`, `AUTH_SOURCE`, and excluded table/collection arguments, and `MongoDumpConnector` handles bare IPv6 hosts with ports and no longer corrupts replica-set `--host` seed lists that already contain ports.
- `BaseCommandDBConnector.run_command()` now raises `CommandConnectorError` on non-UTF-8 `stderr` or empty commands, restricts the built-in `echo` test shim to exact `echo` invocations, and normalizes tuple/set mutable connector settings (such as `EXCLUDE`) to fresh lists.
- PostgreSQL connectors now emit `--if-exists` only when `--clean` (`drop=True`) is enabled, target `settings["NAME"]` via `--dbname` when enabling PostGIS, omit the redundant positional database name and invalid `-n <schema>` flag from `psql` restores, percent-encode `NAME` and `USER` (including `/`) in `libpq` URIs, handle bare and bracketed IPv6 hosts consistently, and shell-quote `schemas`, `exclude`, and list `pg_options`.
- `dbbackup`, `dbrestore`, `listbackups`, and base command handling: `--clean` now passes `--servername`, `post_backup` reports the actual `--output-path` or storage-returned saved filename, multi-database `--output-path` raises `CommandError`, `--exclude-tables` ignores empty comma-separated items, `dbrestore` allows `None` from metadata validator callbacks, closes the target `--database` connection, safely ignores malformed/non-dict local metadata while still validating `{}` metadata, accepts Enter on `[Y/n]` fallback prompts, keeps `post_restore` filenames consistent with `pre_restore`, closes intermediate/input/metadata file handles, `listbackups` validates `--content-type`, and `--verbosity` no longer mutates `logging.FileHandler` levels.
- `mediabackup` and `mediarestore`: restoring no longer skips regular files named `media`, normalizes backslashes and validates member paths before any delete/save (preventing `.` or `..` members from destroying `MEDIA_ROOT` or deleting outside it), skips non-regular/symbolic-link tar members, guards against symbolic link cycles and broken symbolic links during backup, avoids doubling `.gpg` on `--encrypt --output-filename`, reports the actual saved output location (including the full local `--output-path` or storage-returned name) in `post_media_backup`, defers `pre_media_restore` until after confirmation, and closes opened media/tar/member file handles.

## [5.4.6] - 2026-12-25

### Security

- `dbrestore` now rejects connector paths from backup metadata unless they are listed in `CONNECTOR_MAPPING`, `DBBACKUP_CONNECTOR_MAPPING`, or `DBBACKUP_CONNECTORS`, or are the default connector. Previously, a tampered `.metadata` sidecar could make restore import and call an arbitrary dotted Python path; metadata is read before GPG decryption, so encrypted backups were affected too.
- PostgreSQL identity-column restores now only rewrite top-level, single-statement `ALTER TABLE ... ALTER COLUMN ... DROP DEFAULT;` lines from the dump's leading clean section. Dump content inside quoted strings or identifiers, comments, and dollar-quoted bodies is ignored, and extraction stops at the first top-level `CREATE`, `COPY`, or `INSERT INTO` statement, preventing crafted backup content from injecting SQL into the `psql` identity prelude.

## [5.4.5] - 2026-12-11

### Fixed

- MySQL backups and restores now use the Unix socket when Django's database `HOST` is an absolute socket path, instead of treating the path as a network host.

## [5.4.4] - 2026-12-09

### Fixed

- `SqliteConnector` now groups multi-line statements during restore with SQLite's own `complete_statement()` parser. An `INSERT` whose first line ends in `);` inside a text value (for example a code snippet) is no longer split and lost, dumps with CRLF line endings or an apostrophe in a double-quoted identifier restore correctly, and large restores no longer pay for a Python-level quote scan.
- `SqliteConnector` restores with foreign keys off, so rows of a table that sorts before the table it references (such as `auth_permission` before `django_content_type`) are no longer rejected with only a warning when restoring into a new database. Restores inside an open transaction defer the checks until commit instead of silently dropping those rows, an already-disabled foreign key setting is left untouched, and invalid references left by the dump are reported with a warning after the restore.

## [5.4.3] - 2026-12-01

### Fixed

- `SqliteBackupConnector` now restores through the SQLite backup API instead of writing over the database file. In WAL mode, SQLite replayed a leftover `-wal` file over the restored file, so the restore had no effect. Restores inside an open transaction now raise `RestoreError`, which `dbrestore` reports as a `CommandError`, instead of failing with a backend-specific error.

## [5.4.2] - 2026-11-24

### Added

- The `DBBACKUP_ADMIN` setting is now accepted as an alias for `DBBACKUP_ADMINS` due to previously conflicting spelling in the documentation versus the source code.

### Deprecated

- Admin recipients configured as `(name, address)` pairs now emit Django's `RemovedInDjango2028Warning` on Django 6.0 and later. Use a list of email address strings instead.

### Fixed

- Failure emails no longer go to the second character of each address when `ADMINS` lists plain email address strings, the format Django 6.0 documents.
- Invalid `ADMINS` or `DBBACKUP_ADMINS` values now raise `ImproperlyConfigured` instead of silently sending failure emails to mangled recipients.

## [5.4.1] - 2026-11-14

### Fixed

- PostgreSQL restores of a backup taken while a column used a serial default no longer fail with `column "…" of relation "…" is an identity column` when the target table now uses an identity column. The connectors drop the identity property before the dump's `DROP DEFAULT` statement, within a single transaction when `SINGLE_TRANSACTION` is enabled (the default) or `PG_OPTIONS` contains `--single-transaction`. The binary connector falls back to its previous behavior when `PG_OPTIONS` contains `--jobs`, `--dbname`, `--file`, or `--role` (or their short forms), which cannot be combined with SQL generation, and applies `--single-transaction` and section filters from `PG_OPTIONS`.
- Command line connectors no longer strip the backslashes from Windows paths, so `DUMP_CMD` and `RESTORE_CMD` can point to an executable such as `C:\pgsql\bin\pg_dump.exe`. It used to run as `C:pgsqlbinpg_dump.exe` and fail with "Database command not found".
- Failed `dbbackup` and `mediabackup` runs on Django 6.1 no longer end in `AttributeError: 'DbbackupAdminEmailHandler' object has no attribute 'connection'`, which hid the original error and stopped the failure email.

## [5.4.0] - 2026-10-24

### Added

- PostgreSQL connectors now forward the `sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `passfile` and `service` keys of the Django database `OPTIONS` setting to `pg_dump`, `psql` and `pg_restore` as their matching `libpq` environment variable, the same way Django forwards them to its own command line tools. Backups and restores now use the TLS and client certificate configuration of the ORM, including the PostGIS activation step.

### Changed

- A value set in the PostgreSQL `OPTIONS` setting now takes precedence over the same variable configured through `ENV`, `DUMP_ENV` or `RESTORE_ENV`, where the environment used to win.

### Fixed

- `ADMIN_PASSWORD` is now passed to the PostGIS activation step, it had no effect until now.
- `PgDumpBinaryConnector` now applies `RESTORE_ENV` to `pg_restore`, which was receiving `DUMP_ENV` instead. `DUMP_ENV` no longer leaks into the restore phase, put in `RESTORE_ENV` the variables which were reaching `pg_restore` from it.
- `DBBACKUP_GPG_ALWAYS_TRUST` setting is now respected instead of being enabled whenever `DBBACKUP_GPG_RECIPIENT` is set. Encrypting to a public key that GPG does not trust will now fail, as documented, unless the key is trusted or `DBBACKUP_GPG_ALWAYS_TRUST = True` is set.
- Pass configured `DBBACKUP_CONNECTORS` settings when instantiating connector from backup metadata in `dbrestore`.
- `dbrestore` no longer discards the `DROP` and `PG_OPTIONS` values configured in `DBBACKUP_CONNECTORS`. `--no-drop` and `--pg-options` still take precedence when passed.
- Connector options holding a list or a dict (`EXCLUDE`, `SCHEMAS`, `ENV`, `DUMP_ENV`, `RESTORE_ENV`) are now copied per connector. `dbbackup --exclude-tables` used to append to the class default, silently excluding those tables from every other database of the same run and from connectors created afterwards.

## [5.3.1] - 2026-09-10

### Changed

- PostgreSQL `HOST` that are Unix/Windows socket paths will now be automatically URI-encoded to uphold `pg_restore` command line requirements.

### Fixed

- `--verbosity` parameter now correctly outputs log messages to the console instead of suppressing all output regardless of verbosity level.

## [5.3.0] - 2026-04-09

### Fixed

- Fix compression when using `DjangoConnector`.
- Fix an issue with paramiko `os.stat` sizes were larger on the target compared to the source.
- Fix issue with `dbrestore` not finding backups when `location` is set in storage options.

## [5.2.0] - 2026-02-10

### Added

- Added support for custom metadata writing and validation during operations via `DBBACKUP_BACKUP_METADATA_SETTER` and `DBBACKUP_RESTORE_METADATA_VALIDATOR` settings.

## [5.1.2] - 2026-01-14

### Fixed

- Fixed a bug where metadata files were not being removed during clean-up.

## [5.1.1] - 2026-01-07

### Fixed

- Ensure `dbbackup` metadata file is always written as bytes to support storage backends that enforce bytes content (e.g. Google Cloud Storage).

## [5.1.0] - 2025-12-17

### Fixed

- Prevent restoring a backup from a different database connector (e.g. Postgres backup to SQLite) by adding an additional metadata file to all new backups.
- Fixed compressed media backup restoration by using `gzip.GzipFile` instead of `tarfile`'s gzip decompression algorithm.

## [5.0.1] - 2025-11-07

### Security

- To prevent accidental media exports, this package will now generate an exception if utilizing the legacy `DBBACKUP_STORAGE` or `DBBACKUP_STORAGE_OPTIONS` settings. These settings have been removed in favor of using Django's built-in `STORAGES` setting. Please refer to the documentation for more information on how to migrate your configuration.

## [5.0.0] - 2025-08-30

!!! warning "Breaking Changes"

    This release contains several breaking changes. Prior to upgrading, follow this upgrade guide:

    1. **Migrate Storage Settings**: Remove `DBBACKUP_STORAGE` and `DBBACKUP_STORAGE_OPTIONS` from your settings. Instead, configure your storage backend using Django's `STORAGES` setting with the alias `'dbbackup'`. Refer to the [Django documentation](https://docs.djangoproject.com/en/stable/ref/settings/#storages) for guidance.
    2. **Update Admin Settings**: Replace any usage of the deprecated `DBBACKUP_FAILURE_RECIPIENTS` setting with `DBBACKUP_ADMINS` to specify email recipients for failure notifications.
    3. **Review Connector Changes**: The default SQLite connector has changed to `SqliteBackupConnector` to adhere to best practices. If you were previously using the default connector (`SqliteConnector`), either take this into account within your backup workflow or manually set the connector back to `SqliteConnector` in your settings.

### Added

- Implement new `SqliteBackupConnector` to backup SQLite3 databases using the `.backup` command (safe to execute on databases with active connections).
- Verified full Windows compatibility via new CI workflows.
- Add Django Signals support for backup and restore operations. New signals include `pre_backup`, `post_backup`, `pre_restore`, `post_restore`, `pre_media_backup`, `post_media_backup`, `pre_media_restore`, and `post_media_restore`.
- New `DjangoConnector` that provides database-agnostic backup and restore functionality using Django's built-in `dumpdata` and `loaddata` management commands.

### Changed

- This repository has been transferred out of Jazzband due to logistical concerns.
- Improve error message for missing database tools (`pg_dump`, `mysqldump`, etc.) to provide guidance instead of generic "No such file or directory" errors.
- Changed default SQLite connector from `SqliteConnector` to `SqliteBackupConnector` to adhere to best practices.
- Set default `IF_EXISTS` to `True` for PostgreSQL connectors (`PgDumpConnector` and `PgDumpBinaryConnector`) to reduce restore errors when objects are absent.
- If `PASSWORD` is set to `None` for PostgreSQL connectors, the `--no-password` flag is now automatically used.

### Removed

- Drop support for end-of-life Python 3.7 and 3.8.
- Drop support for end-of-life Django 3.2.
- Drop `pytz` dependency in favor of Python's standard library `zoneinfo` (following Django 4.0+ timezone implementation).
- Drop support for `DBBACKUP_STORAGE` AND `DBBACKUP_STORAGE_OPTIONS` settings, use Django's `STORAGES['dbbackup']` setting instead.
- Remove deprecated `DBBACKUP_FAILURE_RECIPIENTS` setting, use `DBBACKUP_ADMINS` instead.
- Remove deprecated code for legacy Django version compatibility.

### Fixed

- Fixed `-O` flag to properly handle S3 URIs. Now `python manage.py dbbackup -O s3://bucket/path/` and `python manage.py mediabackup -O s3://bucket/path/` correctly route S3 URIs to the storage backend instead of attempting to write to local filesystem.
- Fix issues with parsing excess whitespace within `dbbackup -d "<COMMA_SEPARATED_ARGS>"`
- Fix encryption support when using `gnupg==5.x`.
- Resolve SQLite backup temporary file locking issues on Windows.
- Fix MediaRestore path corruption for files containing "media" in their paths.
- Fix FTP storage restore issue where file objects without `fileno()` support caused `io.UnsupportedOperation` error during database restore operations.
- Fix SQLite restore failing when multi-line `TextField` content contains semicolons.
- Fix SQLite `no such table` errors.
- Fix SQLite `UNIQUE constraint` errors.
- Fix SQLite `index`/`trigger`/`view` `<NAME> already exists` errors.
- Fix PostgreSQL restore errors with identity columns by automatically enabling `--if-exists` when using `--clean` in `PgDumpBinaryConnector`.

### Security

- Use environment variable for PostgreSQL password to prevent password leakage in logs/emails.

## [4.3.0] - 2025-05-09

### Added

- Add generic `--pg-options` to pass custom options to postgres.
- Add option `--if-exists` for `pg_dump` command.
- Support Python 3.13 and Django 5.2.

### Fixed

- Empty string as HOST for postgres unix domain socket connection is now supported.

## [4.2.1] - 2024-08-23

### Added

- Add `--no-drop` option to `dbrestore` command to prevent dropping tables before restoring data.

### Fixed

- Fix bug where sqlite `dbrestore` would fail if field data contains the line break character.

## [4.2.0] - 2024-08-22

### Added

- Add PostgreSQL Schema support.
- Add support for new `STORAGES` (Django 4.2+) setting under the 'dbbackup' alias.

### Changed

- Set postgres default database `HOST` to `"localhost"`.
- Add warning for filenames with slashes in them.

### Removed

- Remove usage of deprecated `get_storage_class` function in newer Django versions.

### Fixed

- Fix restore of database from S3 storage by reintroducing `inputfile.seek(0)` to `utils.uncompress_file`.
- Fix bug where dbbackup management commands would not respect `settings.py:DBBACKUP_DATABASES`.

## [4.1.0] - 2024-01-14

### Added

- Support Python 3.11 and 3.12.
- Support Django 4.1, 4.2, and 5.0.

### Changed

- Update documentation for backup directory consistency and update links.

### Removed

- Drop python 3.6.

### Fixed

- Fix restore fail after editing filename.
- `RESTORE_PREFIX` for `RESTORE_SUFFIX`.

## [4.0.2] - 2022-09-27

### Added

- Support for prometheus wrapped databases.

### Fixed

- Backup of SQLite fail if there are Virtual Tables (e.g. FTS tables).
- Fix broken `unencrypt_file` function in `python-gnupg`.

## [4.0.1] - 2022-07-09

### Added

- Add authentication database support for MongoDB.
- Explicitly support Python 3.6+.
- Add support for exclude tables data in the command interface.
- Enable functional tests in CI.

### Changed

- Replace `ugettext_lazy` with `gettext_lazy`.
- Changed logging settings from `settings.py` to late init.
- Use `exclude-table-data` instead of `exclude-table`.
- Move author and version information into `setup.py` to allow building package in isolated environment (e.g. with the `build` package).
- As of this version, dbbackup is now within Jazzband! This version tests our Jazzband release CI, and adds miscellaneous refactoring/cleanup.
- Update `settings.py` comment.
- Jazzband transfer tasks.
- Refactoring and tooling.

### Removed

- Remove six dependency.
- Drop support for end of life Django versions. Currently support 2.2, 3.2, 4.0.

### Fixed

- Fix `RemovedInDjango41Warning` related to `default_app_config`.
- Fix authentication error when postgres is password protected.
- Documentation fixes.
- Fix GitHub Actions configuration.

## [3.3.0] - 2020-04-14

### Added

- `"output-filename"` in `mediabackup` command.
- Updates to include SFTP storage.

### Fixed

- Fixes for test infrastructure and mongodb support.
- sqlite3: don't throw warnings if table already exists.
- Fixes for django v3 and update travis.
- Restoring from FTP.
- Fix management commands when using Postgres on non-latin Windows.
- Fix improper database name selection when performing a restore.

## [3.2.0] - 2017-09-18

### Added

- `PgDumpBinaryConnector` (binary `pg_dump` integration) with related functional tests.
- Option to keep specific old backups (custom clean old backups logic).

### Changed

- Updated PostgreSQL documentation and help text for clarity.

### Fixed

- SFTP storage file attribute error ("SFTPStorageFile object has no attribute name").
- Escaping of passwords passed to commands.
- Corrected management command help text after flag logic change.

## [3.1.3] - 2016-11-25

### Fixed

- Reverted a regression in `pg_dump` database name handling introduced shortly before.

## [3.1.2] - 2016-11-25

### Fixed

- Correct `pg_dump` invocation: proper username and database argument handling.

## [3.1.1] - 2016-11-16

### Fixed

- Unicode handling issues with SQLite backups.

## [3.1.0] - 2016-11-15

### Added

- Support for inheriting parent environment variables in command connectors (`USE_PARENT_ENV`).

### Changed

- Complete revamp of logging and error email notification system (more structured logging & tests).

## [3.0.4] - 2016-11-14

### Added

- Ability to link / register custom connectors.

### Changed

- Use naïve (timezone-unaware) `datetime` in backup filenames for broader compatibility.

### Fixed

- `mediabackup` timeout issue.
- Improved PostgreSQL `dbrestore` error recognition.

## [3.0.3] - 2016-09-15

### Added

- Server name filter for database and media backup/restore.
- Ability to select multiple databases for backup.

### Changed

- Improved filename generation logic.

### Fixed

- Database filter logic and clean backup behavior.

## [3.0.2] - 2016-08-06

### Fixed

- Disabled Django loggers inadvertently affecting application logging.

## [3.0.1] - 2016-08-04

### Added

- New connector architecture with dedicated connectors for PostgreSQL, MySQL, SQLite (copy) and MongoDB.
- Media backup & restore system overhaul (per-file processing, media restore command & tests).
- Exclude table/data options, prefix & suffix options for connector commands.
- Environment variable control for command execution.
- GIS database engine mapping support.
- Functional, integration and upgrade test suites; app & system checks integration.

### Changed

- Refactored and unified code between database & media backup/restore commands.
- Renamed `mediabackup` option (`--no-compress` replaced by explicit `--compress`).

### Removed

- Legacy `DBCommand` code in favor of new connector system.

## [2.5.0] - 2016-03-29

### Added

- `--filename` and `--path` options for `dbbackup` / `dbrestore` commands.
- Binary size unit prefixes in output.

### Changed

- Dropbox storage updated to OAuth2 & Python 3 compatibility.

### Removed

- `DBBACKUP_DROPBOX_ACCESS_TYPE` setting (deprecated by OAuth2 changes).

### Fixed

- NameError for missing `warnings` import.
- Wildcard handling in generated filenames; proper server name derivation for SQLite paths.

## [2.3.3] - 2015-10-05

### Changed

- Initial copy from BitBucket to GitHub.

### Fixed

- Miscellaneous maintenance and minor bug fixes.

[Unreleased]: https://github.com/Archmonger/django-dbbackup/compare/5.4.7...HEAD
[5.4.7]: https://github.com/Archmonger/django-dbbackup/compare/5.4.6...5.4.7
[5.4.6]: https://github.com/Archmonger/django-dbbackup/compare/5.4.5...5.4.6
[5.4.5]: https://github.com/Archmonger/django-dbbackup/compare/5.4.4...5.4.5
[5.4.4]: https://github.com/Archmonger/django-dbbackup/compare/5.4.3...5.4.4
[5.4.3]: https://github.com/Archmonger/django-dbbackup/compare/5.4.2...5.4.3
[5.4.2]: https://github.com/Archmonger/django-dbbackup/compare/5.4.1...5.4.2
[5.4.1]: https://github.com/Archmonger/django-dbbackup/compare/5.4.0...5.4.1
[5.4.0]: https://github.com/Archmonger/django-dbbackup/compare/5.3.1...5.4.0
[5.3.1]: https://github.com/Archmonger/django-dbbackup/compare/5.3.0...5.3.1
[5.3.0]: https://github.com/Archmonger/django-dbbackup/compare/5.2.0...5.3.0
[5.2.0]: https://github.com/Archmonger/django-dbbackup/compare/5.1.2...5.2.0
[5.1.2]: https://github.com/Archmonger/django-dbbackup/compare/5.1.1...5.1.2
[5.1.1]: https://github.com/Archmonger/django-dbbackup/compare/5.1.0...5.1.1
[5.1.0]: https://github.com/Archmonger/django-dbbackup/compare/5.0.1...5.1.0
[5.0.1]: https://github.com/Archmonger/django-dbbackup/compare/5.0.0...5.0.1
[5.0.0]: https://github.com/Archmonger/django-dbbackup/compare/4.3.0...5.0.0
[4.3.0]: https://github.com/Archmonger/django-dbbackup/compare/4.2.1...4.3.0
[4.2.1]: https://github.com/Archmonger/django-dbbackup/compare/4.2.0...4.2.1
[4.2.0]: https://github.com/Archmonger/django-dbbackup/compare/4.1.0...4.2.0
[4.1.0]: https://github.com/Archmonger/django-dbbackup/compare/4.0.2...4.1.0
[4.0.2]: https://github.com/Archmonger/django-dbbackup/compare/4.0.1...4.0.2
[4.0.1]: https://github.com/Archmonger/django-dbbackup/compare/3.3.0...4.0.1
[3.3.0]: https://github.com/Archmonger/django-dbbackup/compare/3.2.0...3.3.0
[3.2.0]: https://github.com/Archmonger/django-dbbackup/compare/3.1.3...3.2.0
[3.1.3]: https://github.com/Archmonger/django-dbbackup/compare/3.1.2...3.1.3
[3.1.2]: https://github.com/Archmonger/django-dbbackup/compare/3.1.1...3.1.2
[3.1.1]: https://github.com/Archmonger/django-dbbackup/compare/3.1.0...3.1.1
[3.1.0]: https://github.com/Archmonger/django-dbbackup/compare/3.0.4...3.1.0
[3.0.4]: https://github.com/Archmonger/django-dbbackup/compare/3.0.3...3.0.4
[3.0.3]: https://github.com/Archmonger/django-dbbackup/compare/3.0.2...3.0.3
[3.0.2]: https://github.com/Archmonger/django-dbbackup/compare/3.0.1...3.0.2
[3.0.1]: https://github.com/Archmonger/django-dbbackup/compare/2.5.0...3.0.1
[2.5.0]: https://github.com/Archmonger/django-dbbackup/compare/2.3.3...2.5.0
[2.3.3]: https://github.com/Archmonger/django-dbbackup/releases/tag/2.3.3
