# Database settings

The following databases are supported by this application:

- SQLite
- MySQL
- PostgreSQL
- MongoDB
- ... and any other Django-supported database (via `DjangoConnector`)

DBBackup uses “connector” classes to implement backend specific dump and
restore logic. Each connector may expose additional settings documented
below.

---

## Settings Overrides

By default DBBackup reuses connection details from `settings.DATABASES`.
Sometimes you want different credentials or a different host (e.g. read-only
replica) just for backups. Use `DBBACKUP_CONNECTORS` for that purpose; it
mirrors Django's `DATABASES` structure but only overrides the keys you supply.

```python
DBBACKUP_CONNECTORS = {
    'default': {
        'USER': 'backupuser',
        'PASSWORD': 'backuppassword',
        'HOST': 'replica-for-backup'
    }
}
```

This configuration will allow you to use a replica with a different host and user,
which is a great practice if you don't want to overload your main database.

---

## Common Settings

All connectors have the following parameters:

| Setting   | Description                                                                                                                                                 | Default                     |
| --------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- |
| CONNECTOR | Absolute path to connector class. For example: `dbbackup.db.django.DjangoConnector`. Prometheus wrappers are also supported mapping to the same connectors. | Auto-detected from `ENGINE` |
| EXCLUDE   | List of table names to exclude from dump (may be unsupported for raw file copy snapshot approaches). Example below.                                         | None                        |
| EXTENSION | File extension used for the generated dump archive.                                                                                                         | `dump`                      |

Example for `EXCLUDE` usage:

```python
DBBACKUP_CONNECTORS = {
    'default': {
        'EXCLUDE': ['django_session', 'temp_data'],
    }
}
```

Additionally, some connectors within this repository use a command line tool as a dump engine, (`MysqlDumpConnector` for example). These kinds of connectors have additional common attributes:

| Setting                      | Description                                                                                                                                                           | Default                                |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------- |
| DUMP_CMD                     | Path to command used to create a backup (e.g. `mysqldump`, `pg_dump`, `mongodump`). Applies only to command-line connectors (subclasses of `BaseCommandDBConnector`). | Tool name inferred / must be in `PATH` |
| RESTORE_CMD                  | Path to command used for restore (e.g. `mysql`, `psql`, `pg_restore`, `mongorestore`).                                                                                | Tool name inferred / must be in `PATH` |
| DUMP_PREFIX / RESTORE_PREFIX | String inserted (with a space) before the actual dump/restore command (e.g. to add `time` or `nice`).                                                                 | None                                   |
| DUMP_OPTIONS / RESTORE_OPTIONS | Extra arguments (string or list of strings) passed to the dump/restore command before positional arguments. Overridden by `dbbackup --dump-options` / `dbrestore --restore-options`. | None |
| DUMP_SUFFIX / RESTORE_SUFFIX | **Deprecated:** Use `DUMP_OPTIONS` / `RESTORE_OPTIONS` instead. Extra arguments appended (with a space) after the dump/restore command. Overridden by `dbbackup --dump-suffix` / `dbrestore --restore-suffix`. | None |
| ENV                          | Base environment variables applied to every external command.                                                                                                         | `{}`                                   |
| DUMP_ENV / RESTORE_ENV       | Environment overrides/extensions applied only to dump / restore phases.                                                                                               | `{}`                                   |
| USE_PARENT_ENV               | Whether to inherit parent process environment (e.g. to keep `PATH`).                                                                                                  | `True`                                 |

Example forcing a specific SSL mode for PostgreSQL dump:

```python
DBBACKUP_CONNECTORS = {
    'default': {
        'DUMP_ENV': {'PGSSLMODE': 'require'}
    }
}
```

For PostgreSQL, a variable set this way is overridden by the matching key of the `OPTIONS` setting of your Django database, see [PostgreSQL](#postgresql).

---

## Database Connectors

These connectors are provided by default and are designed to work with specific database engines. They provide optimized backup and restore functionality.

### SQLite

#### Settings

SQLite connectors do not define any configurable settings beyond the common settings documented above.

However, note that only the `SqliteConnector` supports the common `EXCLUDE` setting.

#### SqliteBackupConnector

The `dbbackup.db.sqlite.SqliteBackupConnector` makes a copy of the SQLite database file using the `.backup` command, which is safe to execute while the database has ongoing/active connections.

Restores also go through the backup API, so SQLite takes the database locks and replays or resets the write-ahead log itself. Because SQLite cannot write into a connection that has an open transaction, a restore raises `RestoreError` when it runs inside `transaction.atomic()` or when the database is configured with `ATOMIC_REQUESTS`. Run `dbrestore` outside of a transaction.

This is the default connector for SQLite databases.

#### SqliteConnector

It is in pure Python and is similar to the Sqlite `.dump` command for creating a SQL dump.

This connector can be used to restore a backup to an existing (dirty) database due to it's generation of raw SQL statements. However, that is generally not recommended and can lead to unexpected results depending on your schema.

#### SqliteCPConnector

The `dbbackup.db.sqlite.SqliteCPConnector` connector can be used to make a simple raw copy of your database file, like a snapshot.

In-memory databases are **not** dumpable with it. Since it works by copying the database file directly, it is not suitable for databases that have ongoing connections.

### MySQL

#### Settings

| Setting             | Description                                                                                                                                                                                                                                              | Default |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| `SINGLE_TRANSACTION` | Dump with `mysqldump --single-transaction`, giving transactional (InnoDB) tables a consistent snapshot without locking the database. Set to `False` to restore the old locking behaviour.                                                                | `True`  |
| `LOCK_WAIT_TIMEOUT`  | Seconds `mysqldump` may wait for a table or metadata lock before failing, applied as `--init-command=SET SESSION lock_wait_timeout=...` so a backup stalled behind a long-running writer fails fast instead of hanging. Set to `None` to disable. | `300`   |

Both settings are configured per connector in `DBBACKUP_CONNECTORS`, for example:

```python
DBBACKUP_CONNECTORS = {
    "default": {
        "SINGLE_TRANSACTION": True,
        "LOCK_WAIT_TIMEOUT": 60,
    },
}
```

Notes on the interaction with `DUMP_OPTIONS`:

- An explicit `--single-transaction` or `--skip-single-transaction` in `DUMP_OPTIONS` wins over the default; the flag is never added twice.
- `--single-transaction` is mutually exclusive with `--lock-tables` and `--lock-all-tables`, so an explicit locking option disables it.
- A user-provided `--init-command` (or `--init-command-add`) in `DUMP_OPTIONS` replaces the `lock_wait_timeout` bound, because `mysqldump`'s `--init-command` resets any previously defined init command.
- `SINGLE_TRANSACTION` and `LOCK_WAIT_TIMEOUT` only apply to the MySQL and PostgreSQL connectors; setting them on another connector emits a `UserWarning`.

When `SINGLE_TRANSACTION` is active, the connector inspects `information_schema.TABLES` before dumping and logs a warning (logger `dbbackup.command`) listing tables whose storage engine does not participate in the snapshot (e.g. MyISAM or MEMORY), since those tables may be dumped inconsistently.

However, note that when the common `EXCLUDE` setting is configured in your Django database, each table name is passed to `mysqldump` as `--ignore-table=<database>.<table>`, so the values should be plain table
names from the target database.

#### MysqlDumpConnector

The `dbbackup.db.mysql.MysqlDumpConnector` creates a SQL dump with `mysqldump` and restores it by piping the dump into `mysql`.

To connect via a Unix socket, set the Django database's `HOST` to the absolute socket path (for example, `/run/mysqld/mysqld.sock`). Both commands use that socket instead of a TCP host and port.

This is the default connector for MySQL databases.

### PostgreSQL

#### Settings

| Setting            | Description                                                                                                                             | Default                |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------------- | ---------------------- |
| SINGLE_TRANSACTION | Wrap restore in a single transaction so errors cause full rollback (`--single-transaction` for `psql` / `pg_restore`).                  | `True`                 |
| DROP               | Include / execute drop statements when restoring (`--clean` with `pg_dump` / `pg_restore`). In binary mode drops happen during restore. Overridden by `dbrestore --no-drop`. | `True`                 |
| IF_EXISTS          | Add `IF EXISTS` to destructive statements in clean mode. Enabled by default, and when `DROP=True`.                                      | `True`                 |
| PSQL_CMD           | Path to `psql` used for administrative tasks and the identity-column restore.                                                           | `psql`                 |
| PASSWORD           | Sets `PGPASSWORD` if provided (prefer `.pgpass`). Set to `None` for `--no-password`                                                     | `""`                   |
| ADMIN_USER         | Privileged user for administrative actions like enabling PostGIS.                                                                       | None                   |
| ADMIN_PASSWORD     | Password for `ADMIN_USER` when needed.                                                                                                  | None                   |
| SCHEMAS            | Limit dump to specific schemas (PostgreSQL connectors only). Overridden by `dbrestore --schema`.                                        | All non-system schemas |
| PG_OPTIONS         | **Deprecated:** Use `RESTORE_OPTIONS` instead. Extra `pg_restore` options (binary connector only). Overridden by `dbrestore --restore-options` (or deprecated `--pg-options`). | None |

The connection options of the `OPTIONS` setting of your Django database are forwarded to `pg_dump`, `psql` and `pg_restore` as the `libpq` environment variables Django itself uses for its command line tools: `sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `passfile` and `service`. Backups and restores then connect with the same TLS and client certificate configuration as the ORM, without any additional setting:

```python
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        # ...
        'OPTIONS': {
            'sslmode': 'verify-full',
            'sslrootcert': '/etc/ssl/certs/ca.pem',
            'sslcert': '/etc/ssl/certs/client.crt',
            'sslkey': '/etc/ssl/certs/client.key',
        },
    }
}
```

A value coming from `OPTIONS` takes precedence over the same variable set with `ENV`, `DUMP_ENV` or `RESTORE_ENV`, the same way `PASSWORD` takes precedence over a `PGPASSWORD` set there.

A backup taken while a column used a sequence-backed (`serial`) default can be restored over a table where that column is now an identity column. When the restore runs the dump's drop statements and the target database contains identity columns, the connectors drop the identity property before running the dump's `DROP DEFAULT` statement. Only top-level, single-statement `ALTER TABLE ... ALTER COLUMN ... DROP DEFAULT;` lines in the leading clean section are rewritten; lines inside quoted strings or identifiers, comments, and dollar-quoted bodies are ignored, and scanning stops at the first top-level `CREATE`, `COPY`, or `INSERT INTO` statement. The prelude and the dump share one transaction when `SINGLE_TRANSACTION` is enabled (the default) or `RESTORE_OPTIONS` (or deprecated `PG_OPTIONS` / `RESTORE_SUFFIX`) contains `--single-transaction`; otherwise a failed restore may leave the identity property dropped. The binary connector generates the dump's SQL with `pg_restore` to do this. It skips the workaround when `RESTORE_OPTIONS` (or deprecated `PG_OPTIONS` / `RESTORE_SUFFIX`) contains `--jobs`, `--dbname`, `--file`, or `--role` (or their short forms), which cannot be combined with writing SQL to standard output, or selects only the data or post-data section, where no serial defaults are dropped.

#### PgDumpBinaryConnector

The `dbbackup.db.postgresql.PgDumpBinaryConnector` is similar to PgDumpConnector, but it uses `pg_dump` in binary mode and restores using `pg_restore`.

This is the default connector for PostgreSQL databases, and it allows for faster and parallel-capable restores. This connector may invoke `psql` for administrative tasks.

#### PgDumpConnector

The `dbbackup.db.postgresql.PgDumpConnector` uses `pg_dump` to create RAW SQL files and `psql` to restore them.

It is recommended to use the binary connector for better performance.

#### PgDumpGisConnector

Set in `dbbackup.db.postgresql.PgDumpGisConnector`, it does the same as
PostgreSQL but launches `CREATE EXTENSION IF NOT EXISTS postgis;` before
restoring the database.

That administrative statement is run as `ADMIN_USER`, with the `RESTORE_ENV` variables and the TLS settings of `OPTIONS` applied, and with `ADMIN_PASSWORD` as its password when one is set.

### MongoDB

#### Settings

| Setting      | Description                                         | Default |
| ------------ | --------------------------------------------------- | ------- |
| OBJECT_CHECK | Validate documents before inserting (`--objcheck`). | `True`  |
| DROP         | Replace existing objects during restore (`--drop`). Overridden by `dbrestore --no-drop`. | `True`  |

#### MongoDumpConnector

MongoDB uses by default `dbbackup.db.mongodb.MongoDumpConnector`. It
uses `mongodump` and `mongorestore` for its job.

For authentication enabled MongoDB deployments add the `AUTH_SOURCE` option to
indicate the database used to verify credentials.

```python
DBBACKUP_CONNECTORS = {
    'default': {
        ...
        'AUTH_SOURCE': 'admin',
    }
}
```

... or in `DATABASES`:

```python
DATABASES = {
    'default': {
        ...
        'AUTH_SOURCE': 'admin',
    }
}
```

### All Databases (Universal)

The Django connector (`dbbackup.db.django.DjangoConnector`) provides database-agnostic backup and restore functionality using Django's built-in `dumpdata` and `loaddata` management commands. This connector works with any Django-supported database backend.

Key features include:

- **Universal compatibility**: Works with any database backend supported by Django
- **No external dependencies**: Uses Django's serialization system
- **Model-level backups**: Preserves foreign key relationships and data integrity
- **JSON format**: Creates human-readable backups in JSON format

The Django connector is ideal for:

- Oracle databases (used by default)
- Custom or third-party database backends not explicitly supported
- Development environments where simplicity is preferred
- Cases where external database tools are not available

#### DjangoConnector

This connector is automatically used for any unmapped database engines. If needed, you can explicitly configure it:

```python
DBBACKUP_CONNECTORS = {
    'default': {
        'CONNECTOR': 'dbbackup.db.django.DjangoConnector',
    }
}
```

#### Limitations

- **Performance**: Slower than native database tools for large datasets
- **Database structure**: Only provides backups of data; not database schema, indices, or procedures

### Django Prometheus (External)

All supported built-in connectors are described in more detail below. Following database wrappers from `django-prometheus` are supported:

- `django_prometheus.db.backends.postgresql`
- `django_prometheus.db.backends.sqlite3`
- `django_prometheus.db.backends.mysql`
- `django_prometheus.db.backends.postgis`

---

## Custom Connectors

To implement a custom connector, subclass `dbbackup.db.base.BaseDBConnector`
and implement `_create_dump` / `_restore_dump`. If you need to run external
commands, subclass `dbbackup.db.base.BaseCommandDBConnector` to inherit
argument assembly helpers and environment handling.

Here is an example, on how to easily use a custom connector that you have created or even that you simply want to reuse:

```python
DBBACKUP_CONNECTOR_MAPPING = {
    'transaction_hooks.backends.postgis': 'dbbackup.db.postgresql.PgDumpGisConnector',
}
```

Swap in any custom connector path you created. The left hand side engine name
should match the `ENGINE` value Django reports for that database alias.
