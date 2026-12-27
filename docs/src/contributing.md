# Contributing guide

django-dbbackup is free licensed software and community contributions are
welcome. This guide explains how to develop, test, and propose changes.

## Creating a development environment

If you plan to make code changes to this repository, you will need to install the following dependencies first:

- [Git](https://git-scm.com/downloads)
- [Python 3.9+](https://www.python.org/downloads/)
- [Hatch](https://hatch.pypa.io/latest/)

Once you finish installing these dependencies, you can clone this repository:

```shell
git clone https://github.com/Archmonger/django-dbbackup.git
cd django-dbbackup
```

## Executing test environment commands

`hatch` manages isolated environments; the commands below cover common tasks.

### Tests

| Command                               | Description                                                     |
| ------------------------------------- | --------------------------------------------------------------- |
| `hatch test`                          | Run Python tests using the current environment's Python version |
| `hatch test --all`                    | Run tests using all compatible Python and Django versions       |
| `hatch test --python 3.9`             | Run tests using a specific Python version                       |
| `hatch test --include "django=5.1"`   | Run tests using a specific Django version                       |
| `hatch test -k test_backup_filter`    | Run only a specific test                                        |
| `hatch run functional:sqlite --all`   | Run end-to-end SQLite backup and restore tests                  |
| `hatch run functional:postgres --all` | Run end-to-end PostgreSQL tests using all compatible connectors |
| `hatch run functional:mysql --all`    | Run end-to-end MySQL tests using all compatible connectors      |
| `hatch run functional:mongo --all`    | Run end-to-end MongoDB tests using all compatible connectors    |

!!! note

    The MySQL functional tests require a running MySQL server. If no server is available, they are skipped locally. On Linux, `mysqlclient` also requires MySQL client development headers (for example, `default-libmysqlclient-dev` on Debian/Ubuntu) so the functional environment can be created.

    The MongoDB functional tests require a running MongoDB server and the MongoDB database tools (`mongodump`, `mongorestore`) in `PATH`. If no server is available, they are skipped locally.

??? question "What other arguments are available to me?"

    The `hatch test` command is a wrapper for `pytest`. Hatch "intercepts" a handful of arguments, which can be previewed by typing `hatch test --help`.

    Any additional arguments in the `test` command are directly passed on to pytest. See the [pytest documentation](https://docs.pytest.org/en/stable/reference/reference.html#command-line-flags) for what additional arguments are available.

### Linting and Formatting

| Command                      | Description                                                                                |
| ---------------------------- | ------------------------------------------------------------------------------------------ |
| `hatch fmt`                  | Run formatters to fix code style                                                           |
| `hatch fmt --check`          | Check code formatting without making changes                                               |
| `hatch run precommit:check`  | Run all [`pre-commit`](https://pre-commit.com/) checks configured within this repository   |
| `hatch run precommit:update` | Update the [`pre-commit`](https://pre-commit.com/) hooks configured within this repository |

??? tip "Configure your IDE for linting"

    This repository uses `ruff` for linting and formatting.

    You can install `ruff` as a plugin to your preferred code editor to create a similar environment.

### Documentation

| Command                | Description                                                                        |
| ---------------------- | ---------------------------------------------------------------------------------- |
| `hatch run docs:serve` | Start the [`mkdocs`](https://www.mkdocs.org/) server to view documentation locally |
| `hatch run docs:build` | Build the documentation                                                            |

### Environment Management

| Command                     | Description                                        |
| --------------------------- | -------------------------------------------------- |
| `hatch build --clean`       | Build the package from source                      |
| `hatch env prune`           | Delete all virtual environments created by `hatch` |
| `hatch python install 3.12` | Install a specific Python version to your system   |

??? tip "Check out Hatch for all available commands!"

    This documentation only covers commonly used commands.

    You can type `hatch --help` to see all available commands.

## Submit a bug, issue or enhancement

Track bugs, feature proposals, and questions via
[GitHub Issues](https://github.com/Archmonger/django-dbbackup/issues). Open an
issue if:

- You have an improvement idea
- You found a bug
- You've got a question
- More generally something seems wrong for you

## Make a patch

We use [pull requests](https://github.com/Archmonger/django-dbbackup/pulls) for
all code changes. To streamline review:

1. Fork the project and make a new branch
2. Make your changes with tests if possible and documentation if needed
3. Run `hatch test` and `hatch run functional:all` to verify your changes
4. Run `hatch fmt` to ensure code quality
5. Push changes to your fork repository and test it with GitHub Actions
6. If it succeeds, open a pull request
7. Follow up politely if there's no feedback after a few days

!!! note

    We recommend testing with multiple Python and Django versions using
    `hatch test --all` before pushing. DBBackup uses a lot of file operations,
    so breaks between versions are possible.

## Test environment configuration

The test suite uses a self contained Django project (`dbbackup.tests`). These
environment variables adjust its behavior:

**`DB_ENGINE`** - Default: `django.db.backends.sqlite3`

Database engine to use. See `django.db.backends` for default backends.

**`DB_NAME`** - Default: `tmp/test_db.sqlite3`

Database name. Adjust for non-SQLite backends.

**`DB_USER`** - Default: `None`

Database username

**`DB_PASSWORD`** - Default: `None`

Database password

**`DB_HOST`** - Default: `None`

Database host

**`MEDIA_ROOT`** - Default: `tmp/media/`

Django `MEDIA_ROOT`; override to test media backup from a custom path.

**`STORAGE`** - Default: `dbbackup.tests.utils.FakeStorage`

Storage class used for backups.

**`STORAGE_OPTIONS`**

Comma separated `key=value` pairs parsed into a dict passed to the storage
constructor.
