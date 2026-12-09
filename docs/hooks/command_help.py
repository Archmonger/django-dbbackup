"""
MkDocs hook that injects live ``--help`` output for dbbackup management commands.

The hook replaces ``{{ command_help("command_name") }}`` placeholders in the
Commands page with the output of the command's argument parser. This keeps the
documented options in sync with the command definitions.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PLACEHOLDER_RE = re.compile(r"\{\{\s*command_help\(\s*[\"']([\w-]+)[\"']\s*\)\s*\}\}")
REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS_PAGE = "commands.md"
_django_ready = False


def _setup_django() -> None:
    global _django_ready
    if _django_ready:
        return

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            DEBUG=False,
            SECRET_KEY="docs",
            INSTALLED_APPS=["dbbackup"],
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": ":memory:",
                }
            },
            DEFAULT_AUTO_FIELD="django.db.models.AutoField",
            MEDIA_ROOT="",
            STORAGES={},
        )

    django.setup()
    _django_ready = True


def _command_help(command_name: str) -> str:
    _setup_django()

    from django.core.management import get_commands, load_command_class

    app_name = get_commands().get(command_name)
    if app_name is None:
        msg = f"Unknown management command: {command_name}"
        raise ValueError(msg)

    command = load_command_class(app_name, command_name)
    parser = command.create_parser("manage.py", command_name)
    return parser.format_help().rstrip()


def on_page_markdown(markdown, page, config, files):
    if page.file.src_path != COMMANDS_PAGE:
        return markdown

    def replace(match):
        command_name = match.group(1)
        help_text = _command_help(command_name)
        return f"```console\n$ python manage.py {command_name} --help\n{help_text}\n```"

    return PLACEHOLDER_RE.sub(replace, markdown)
