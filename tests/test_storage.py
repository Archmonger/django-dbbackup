import inspect
import json
import tempfile
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.test import TestCase, override_settings

from dbbackup import utils
from dbbackup.storage import Storage, get_storage, get_storage_class
from tests.utils import HANDLED_FILES, FakeStorage, LocationPrefixedFakeStorage

DEFAULT_STORAGE_PATH = "django.core.files.storage.FileSystemStorage"
STORAGE_OPTIONS = {"location": "tmp"}


class GetStorageTest(TestCase):
    @patch("dbbackup.settings.STORAGE", DEFAULT_STORAGE_PATH)
    @patch("dbbackup.settings.STORAGE_OPTIONS", STORAGE_OPTIONS)
    def test_func(self, *args):
        assert isinstance(get_storage(), Storage)

    def test_set_path(self):
        fake_storage_path = "tests.utils.FakeStorage"
        storage = get_storage(fake_storage_path)
        assert isinstance(storage.storage, FakeStorage)

    @patch("dbbackup.settings.STORAGE", DEFAULT_STORAGE_PATH)
    def test_set_options(self, *args):
        storage = get_storage(options=STORAGE_OPTIONS)
        assert storage.storage.__module__ in {"django.core.files.storage.filesystem"}

    def test_get_storage_class(self):
        storage_class = get_storage_class(DEFAULT_STORAGE_PATH)
        assert storage_class.__module__ in {"django.core.files.storage.filesystem"}
        assert storage_class.__name__ in ("FileSystemStorage", "DefaultStorage")

        storage_class = get_storage_class("tests.utils.FakeStorage")
        assert storage_class.__module__ == "tests.utils"
        assert storage_class.__name__ == "FakeStorage"

    def test_default_storage_class(self):
        storage_class = get_storage_class()
        assert storage_class.__module__ in {"django.core.files.storage"}
        assert storage_class.__name__ in ("FileSystemStorage", "DefaultStorage")

    def test_invalid_storage_class_path(self):
        with pytest.raises(ImportError):
            get_storage_class("invalid.path.to.StorageClass")

    def test_storages_settings(self):
        from .settings import STORAGES

        assert isinstance(STORAGES, dict)
        assert STORAGES["dbbackup"]["BACKEND"] == "tests.utils.FakeStorage"

        from dbbackup.settings import DJANGO_STORAGES, STORAGE

        assert isinstance(DJANGO_STORAGES, dict)
        assert DJANGO_STORAGES == STORAGES
        assert STORAGES["dbbackup"]["BACKEND"] == STORAGE

        storage = get_storage()
        assert storage.storage.__class__.__module__ == "tests.utils"
        assert storage.storage.__class__.__name__ == "FakeStorage"

    def test_storages_settings_options(self):
        from dbbackup.settings import STORAGE_OPTIONS

        from .settings import STORAGES

        assert STORAGES["dbbackup"]["OPTIONS"] == STORAGE_OPTIONS


class StorageTest(TestCase):
    def setUp(self):
        self.storageCls = Storage
        self.storageCls.name = "foo"
        self.storage = Storage()


class StorageListBackupsTest(TestCase):
    def setUp(self):
        HANDLED_FILES.clean()
        self.storage = get_storage()
        # foodb files
        HANDLED_FILES["written_files"] += [
            (utils.filename_generate(ext, "foodb"), None) for ext in ("db", "db.gz", "db.gpg", "db.gz.gpg")
        ]
        HANDLED_FILES["written_files"] += [
            (utils.filename_generate(ext, "hamdb", "fooserver"), None) for ext in ("db", "db.gz", "db.gpg", "db.gz.gpg")
        ]
        # Media file
        HANDLED_FILES["written_files"] += [
            (utils.filename_generate(ext, None, None, "media"), None)
            for ext in ("tar", "tar.gz", "tar.gpg", "tar.gz.gpg")
        ]
        HANDLED_FILES["written_files"] += [
            (utils.filename_generate(ext, "bardb", "barserver"), None) for ext in ("db", "db.gz", "db.gpg", "db.gz.gpg")
        ]
        # barserver files
        HANDLED_FILES["written_files"] += [("file_without_date", None)]

    def test_nofilter(self):
        files = self.storage.list_backups()
        assert len(HANDLED_FILES["written_files"]) - 1 == len(files)
        for file in files:
            assert file != "file_without_date"

    def test_encrypted(self):
        files = self.storage.list_backups(encrypted=True)
        for file in files:
            assert ".gpg" in file

    def test_compressed(self):
        files = self.storage.list_backups(compressed=True)
        for file in files:
            assert ".gz" in file

    def test_not_encrypted(self):
        files = self.storage.list_backups(encrypted=False)
        for file in files:
            assert ".gpg" not in file

    def test_not_compressed(self):
        files = self.storage.list_backups(compressed=False)
        for file in files:
            assert ".gz" not in file

    def test_content_type_db(self):
        files = self.storage.list_backups(content_type="db")
        for file in files:
            assert ".db" in file

    def test_database(self):
        files = self.storage.list_backups(database="foodb")
        for file in files:
            assert "foodb" in file
            assert "bardb" not in file
            assert "hamdb" not in file

    def _list_databases(self, *databases, files, **kwargs):
        HANDLED_FILES["written_files"] = [(f, None) for f in files]
        with patch.dict("django.conf.settings.DATABASES", {key: {} for key in databases}, clear=True):
            return [self.storage.list_backups(database=database, **kwargs) for database in databases]

    def test_database_alias_in_other_alias(self):
        app = ["app-web-1-2015-02-06-042810.dump", "app-other-2015-02-07-042810.dump.gz.gpg"]
        archive = ["app_archive-web-1-2015-02-06-042811.dump", "app_archive-other-2015-02-07-042811.dump.gz.gpg"]
        assert self._list_databases("app", "app_archive", files=app + archive) == [app, archive]

    def test_database_alias_in_servername(self):
        app = ["app-web-app-2015-02-06-042810.dump"]
        default = ["default-web-app-2015-02-06-042811.dump"]
        assert self._list_databases("default", "app", files=default + app) == [default, app]

    @patch("dbbackup.settings.HOSTNAME", "web-1")
    def test_database_alias_with_hyphen(self):
        app = ["app-web-1-2015-02-06-042810.dump"]
        app_web = ["app-web-web-1-2015-02-06-042811.dump", "app-web-other-2015-02-06-042811.dump"]
        assert self._list_databases("app", "app-web", files=app + app_web) == [app, app_web]

    @patch("dbbackup.settings.HOSTNAME", "")
    def test_database_empty_hostname(self):
        app = ["app-2015-02-06-042810.dump"]
        archive = ["app_archive-2015-02-06-042811.dump"]
        assert self._list_databases("app", "app_archive", files=app + archive) == [app, archive]

        hyphen_archive = ["app-archive-2015-02-06-042811.dump"]
        assert self._list_databases("app", "app-archive", files=app + hyphen_archive) == [app, hyphen_archive]

    @patch("dbbackup.settings.HOSTNAME", "web-1")
    def test_database_alias_with_dot(self):
        app = ["app-web-1-2015-02-06-042810.dump"]
        HANDLED_FILES["written_files"] = [(f, None) for f in app]
        with patch.dict("django.conf.settings.DATABASES", {"app": {}, "app.replica": {}}, clear=True):
            assert self.storage.list_backups(database="app") == app

    def test_database_custom_template(self):
        files = ["2015-02-06-042810_web_app.dump", "2015-02-06-042810_web_app_archive.dump"]
        with patch("dbbackup.settings.FILENAME_TEMPLATE", "{datetime}_{servername}_{databasename}.{extension}"):
            assert self._list_databases("app", "app_archive", files=files) == [files[:1], files[1:]]
        # Format specifiers on {databasename} are recognized too
        with patch("dbbackup.settings.FILENAME_TEMPLATE", "{datetime}_{servername}_{databasename:s}.{extension}"):
            assert self._list_databases("app", "app_archive", files=files) == [files[:1], files[1:]]
        # Templates without {servername}
        no_server = ["app-2015-02-06-042810.dump", "app-archive-2015-02-06-042811.dump"]
        with patch("dbbackup.settings.FILENAME_TEMPLATE", "{databasename}-{datetime}.{extension}"):
            assert self._list_databases("app", "app-archive", files=no_server) == [no_server[:1], no_server[1:]]
        # The filenames of a function are not known
        with patch("dbbackup.settings.FILENAME_TEMPLATE", lambda **_: ""):
            assert self._list_databases("app", "app_archive", files=files) == [files, files[1:]]

    def test_database_unknown_filename(self):
        files = ["my-app-copy-2015-02-06-042810.dump"]
        assert self._list_databases("app", "app_archive", files=files) == [files, []]

    def test_database_part_of_alias(self):
        HANDLED_FILES["written_files"] = [("app_archive-web-1-2015-02-06-042810.dump", None)]
        with patch.dict("django.conf.settings.DATABASES", {"app": {}, "app_archive": {}}, clear=True):
            assert self.storage.list_backups(database="arch") == ["app_archive-web-1-2015-02-06-042810.dump"]

    def test_database_filename_regex_rejects_dateless_filename(self):
        rx = utils.database_filename_regex("app", "web-1")
        assert rx.fullmatch("app-web-1-2015-02-06-042810.dump") is not None
        assert rx.fullmatch("app-web-1-nodate.dump") is None

    def test_servername(self):
        files = self.storage.list_backups(servername="fooserver")
        for file in files:
            assert "fooserver" in file
            assert "barserver" not in file
        files = self.storage.list_backups(servername="barserver")
        for file in files:
            assert "barserver" in file
            assert "fooserver" not in file

    def test_content_type_media(self):
        files = self.storage.list_backups(content_type="media")
        for file in files:
            assert ".tar" in file

    @override_settings(DBBACKUP_STORAGE="tests.utils.LocationPrefixedFakeStorage")
    def test_location_prefixed_entries_are_normalized(self):
        storage = get_storage()

        HANDLED_FILES["written_files"] = [
            (utils.filename_generate("db", "foodb"), None),
        ]

        files = storage.list_backups()

        assert files == [HANDLED_FILES["written_files"][0][0]]
        assert not files[0].startswith(f"{LocationPrefixedFakeStorage.location}/")


class StorageGetLatestTest(TestCase):
    def setUp(self):
        self.storage = get_storage()
        HANDLED_FILES["written_files"] = [
            (f, None)
            for f in [
                "2015-02-06-042810.bak",
                "2015-02-07-042810.bak",
                "2015-02-08-042810.bak",
            ]
        ]

    def tearDown(self):
        HANDLED_FILES.clean()

    def test_func(self):
        filename = self.storage.get_latest_backup()
        assert filename == "2015-02-08-042810.bak"


class StorageGetMostRecentTest(TestCase):
    def setUp(self):
        self.storage = get_storage()
        HANDLED_FILES["written_files"] = [
            (f, None)
            for f in [
                "2015-02-06-042810.bak",
                "2015-02-07-042810.bak",
                "2015-02-08-042810.bak",
            ]
        ]

    def tearDown(self):
        HANDLED_FILES.clean()

    def test_func(self):
        filename = self.storage.get_older_backup()
        assert filename == "2015-02-06-042810.bak"


def keep_only_even_files(filename):
    from dbbackup.utils import filename_to_date

    return filename_to_date(filename).day % 2 == 0


class StorageCleanOldBackupsTest(TestCase):
    def setUp(self):
        self.storage = get_storage()
        HANDLED_FILES.clean()
        HANDLED_FILES["written_files"] = [
            (f, None)
            for f in [
                "2015-02-06-042810.bak",
                "2015-02-07-042810.bak",
                "2015-02-08-042810.bak",
            ]
        ]

    def test_func(self):
        self.storage.clean_old_backups(keep_number=1)
        assert len(HANDLED_FILES["deleted_files"]) == 2

    @patch("dbbackup.settings.CLEANUP_KEEP_FILTER", keep_only_even_files)
    def test_keep_filter(self):
        self.storage.clean_old_backups(keep_number=1)
        assert HANDLED_FILES["deleted_files"] == ["2015-02-07-042810.bak"]

    def test_clean_keeps_other_database(self):
        HANDLED_FILES["written_files"] = [
            (f"{database}-web-1-2015-02-0{day}-042810.dump", None)
            for database, days in (("app", (6, 7, 8)), ("app_archive", (1, 2)))
            for day in days
        ]
        with patch.dict("django.conf.settings.DATABASES", {"app": {}, "app_archive": {}}, clear=True):
            self.storage.clean_old_backups(database="app", keep_number=2)
        assert HANDLED_FILES["deleted_files"] == ["app-web-1-2015-02-06-042810.dump"]

    def test_clean_includes_metadata(self):
        for f in [
            "2015-02-06-042810.bak.metadata",
            "2015-02-07-042810.bak.metadata",
            "2015-02-08-042810.bak.metadata",
        ]:
            HANDLED_FILES["written_files"].append((f, None))

        self.storage.clean_old_backups(keep_number=1)

        deleted_files = sorted(HANDLED_FILES["deleted_files"])
        expected_deleted = sorted([
            "2015-02-06-042810.bak",
            "2015-02-06-042810.bak.metadata",
            "2015-02-07-042810.bak",
            "2015-02-07-042810.bak.metadata",
        ])
        assert deleted_files == expected_deleted


class StorageEdgeCasesTest(TestCase):
    @patch("dbbackup.settings.STORAGE", "")
    def test_get_storage_empty_path(self):
        """Test get_storage with empty path raises ImproperlyConfigured"""
        from django.core.exceptions import ImproperlyConfigured

        with pytest.raises(ImproperlyConfigured):
            get_storage()

    def test_storage_str_method(self):
        """Test Storage.__str__ method"""
        storage = get_storage()
        str_repr = str(storage)
        assert str_repr.startswith("dbbackup-")

    @patch("django.core.files.storage.DefaultStorage", side_effect=ImportError())
    def test_get_storage_class_fallback(self, mock_default_storage):
        """Test get_storage_class fallback when DefaultStorage fails"""
        # This should test the except block in get_storage_class
        storage_class = get_storage_class()
        assert storage_class is not None

    def test_get_older_backup_file_not_found(self):
        """Test get_older_backup when no files are available"""
        from dbbackup.storage import StorageError

        storage = get_storage()
        HANDLED_FILES.clean()  # Ensure no backup files exist

        with pytest.raises(StorageError) as context:
            storage.get_older_backup()

        assert "There's no backup file available" in str(context)


class StorageExplicitOptionsTest(TestCase):
    """Explicit options take precedence over settings.STORAGE_OPTIONS instead of being overwritten."""

    @patch("dbbackup.settings.STORAGE", DEFAULT_STORAGE_PATH)
    @patch("dbbackup.settings.STORAGE_OPTIONS", {"location": "settings-dir"})
    def test_get_storage_explicit_options_win(self, *args):
        storage = get_storage(options={"location": "explicit-dir"})
        assert storage.storage.location == FileSystemStorage(location="explicit-dir").location

    @patch("dbbackup.settings.STORAGE", DEFAULT_STORAGE_PATH)
    @patch("dbbackup.settings.STORAGE_OPTIONS", {"location": "settings-dir"})
    def test_direct_options_win(self, *args):
        storage = Storage(location="explicit-dir")
        assert storage.storage.location == FileSystemStorage(location="explicit-dir").location

    @patch("dbbackup.settings.STORAGE", "tests.utils.FakeStorage")
    @patch("dbbackup.settings.STORAGE_OPTIONS", {"bucket_name": "prod-s3-bucket"})
    def test_settings_options_not_leaked_into_other_backend(self, *args):
        storage = get_storage(path=DEFAULT_STORAGE_PATH, options={"location": "explicit-dir"})
        assert isinstance(storage.storage, FileSystemStorage)

    @patch("dbbackup.settings.STORAGE", DEFAULT_STORAGE_PATH)
    @patch("dbbackup.settings.STORAGE_OPTIONS", {"location": "settings-dir"})
    def test_settings_options_still_used_without_explicit_options(self, *args):
        storage = get_storage()
        assert storage.storage.location == FileSystemStorage(location="settings-dir").location


class StorageInvalidDateFileTest(TestCase):
    """Files whose names only resemble a date are not backups and must not break storage operations."""

    def test_invalid_date_file_ignored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = Storage(DEFAULT_STORAGE_PATH, location=tmpdir)
            storage.write_file(ContentFile(b"valid1"), "default-host-2026-01-01-120000.psql")
            storage.write_file(ContentFile(b"valid2"), "default-host-2026-01-02-120000.psql")
            storage.write_file(ContentFile(b"log"), "export-2026-99-99-999999.log")

            assert sorted(storage.list_backups()) == [
                "default-host-2026-01-01-120000.psql",
                "default-host-2026-01-02-120000.psql",
            ]
            assert storage.get_latest_backup() == "default-host-2026-01-02-120000.psql"
            assert storage.get_older_backup() == "default-host-2026-01-01-120000.psql"

            storage.clean_old_backups(keep_number=1)
            assert sorted(storage.list_directory()) == [
                "default-host-2026-01-02-120000.psql",
                "export-2026-99-99-999999.log",
            ]


class StorageNameComponentFilterTest(TestCase):
    """database/servername filters match whole filename components, not substrings."""

    def setUp(self):
        HANDLED_FILES.clean()
        self.storage = get_storage()
        HANDLED_FILES["written_files"] = [
            (name, None)
            for name in [
                "app-host-2026-01-03-120000.psql",
                "app_analytics-host-2026-01-01-120000.psql",
                "app_analytics-host-2026-01-04-120000.psql",
                "billing-web1-2026-01-03-120000.psql",
                "billing-web10-2026-01-01-120000.psql",
            ]
        ]

    def tearDown(self):
        HANDLED_FILES.clean()

    def test_database_filter_is_component_exact(self):
        with patch.dict("django.conf.settings.DATABASES", {"app": {}, "app_analytics": {}}, clear=True):
            assert self.storage.list_backups(content_type="db", database="app") == ["app-host-2026-01-03-120000.psql"]

    def test_servername_filter_is_component_exact(self):
        assert self.storage.list_backups(content_type="db", servername="web1") == [
            "billing-web1-2026-01-03-120000.psql"
        ]

    def test_servername_filter_supports_custom_template_positions(self):
        HANDLED_FILES["written_files"] = [
            ("app-2026-01-01-120000-web1.psql", None),
            ("app-2026-01-01-120000-web10.psql", None),
            ("app-2026-01-01-120000-other.psql", None),
        ]
        with (
            patch("dbbackup.settings.FILENAME_TEMPLATE", "{databasename}-{datetime}-{servername}.{extension}"),
            patch.dict("django.conf.settings.DATABASES", {"app": {}}, clear=True),
        ):
            assert self.storage.list_backups(content_type="db", database="app", servername="web1") == [
                "app-2026-01-01-120000-web1.psql"
            ]

    def test_media_servername_filter_supports_custom_template_positions(self):
        HANDLED_FILES["written_files"] = [
            ("2026-01-01-120000-web1.tar", None),
            ("2026-01-01-120000-web10.tar", None),
            ("2026-01-01-120000-other.tar", None),
        ]
        with patch("dbbackup.settings.MEDIA_FILENAME_TEMPLATE", "{datetime}-{servername}.{extension}"):
            assert self.storage.list_backups(content_type="media", servername="web1") == ["2026-01-01-120000-web1.tar"]

    def test_servername_filter_custom_template_without_database_filter(self):
        HANDLED_FILES["written_files"] = [
            ("app-2026-01-01-120000-web1.psql", None),
            ("app-2026-01-01-120000-web10.psql", None),
            ("billing-2026-01-01-120000-web1.psql", None),
        ]
        with patch("dbbackup.settings.FILENAME_TEMPLATE", "{databasename}-{datetime}-{servername}.{extension}"):
            assert self.storage.list_backups(content_type="db", servername="web1") == [
                "app-2026-01-01-120000-web1.psql",
                "billing-2026-01-01-120000-web1.psql",
            ]

    def test_partial_database_filter_works_with_servername(self):
        HANDLED_FILES["written_files"] = [
            ("app_prod-web1-2026-01-01-120000.psql", None),
            ("app_prod-web2-2026-01-01-120000.psql", None),
            ("app_prod-web10-2026-01-01-120000.psql", None),
        ]
        with patch.dict("django.conf.settings.DATABASES", {"app_prod": {}}, clear=True):
            assert self.storage.list_backups(database="app", servername="web1") == [
                "app_prod-web1-2026-01-01-120000.psql"
            ]

    def test_backup_filename_parts_splits_around_rightmost_valid_date(self):
        assert Storage._backup_filename_parts("snap-2026-01-01-120000-web1-2026-01-01-120000.psql") == (
            "snap-2026-01-01-120000-web1",
            ".psql",
        )
        with patch("dbbackup.settings.DATE_FORMAT", "%Y-%m-%d-%I%M%S%p"):
            assert Storage._backup_filename_parts("bad-9999-99-99-999999am-web1-2026-01-01-093000am.psql") == (
                "bad-9999-99-99-999999am-web1",
                ".psql",
            )

    def test_custom_template_post_date_dotted_servername_not_misclassified(self):
        HANDLED_FILES["written_files"] = [
            ("default-2026-01-01-120000-web.tar.internal.psql", None),
            ("default-2026-01-01-120000-web.gpg.internal.psql", None),
            ("default-2026-01-01-120000-web.gz.internal.psql.gpg", None),
            ("2026-01-01-120000-web.gpg.internal.tar.gz", None),
        ]
        with patch("dbbackup.settings.FILENAME_TEMPLATE", "{databasename}-{datetime}-{servername}.{extension}"):
            assert self.storage.list_backups(content_type="db") == [
                "default-2026-01-01-120000-web.tar.internal.psql",
                "default-2026-01-01-120000-web.gpg.internal.psql",
                "default-2026-01-01-120000-web.gz.internal.psql.gpg",
            ]
            assert self.storage.list_backups(content_type="media") == ["2026-01-01-120000-web.gpg.internal.tar.gz"]
            assert self.storage.list_backups(encrypted=True) == ["default-2026-01-01-120000-web.gz.internal.psql.gpg"]
            assert self.storage.list_backups(compressed=True) == ["2026-01-01-120000-web.gpg.internal.tar.gz"]
        assert Storage._extension_tokens("-no-dots") == []

    def test_clean_does_not_delete_other_database_backup(self):
        with patch.dict("django.conf.settings.DATABASES", {"app": {}, "app_analytics": {}}, clear=True):
            self.storage.clean_old_backups(content_type="db", database="app", keep_number=1)
        assert HANDLED_FILES["deleted_files"] == []

    def test_clean_does_not_delete_other_server_backup(self):
        self.storage.clean_old_backups(content_type="db", servername="web1", keep_number=1)
        assert HANDLED_FILES["deleted_files"] == []


class StorageExtensionFilterTest(TestCase):
    """Compression/encryption/content-type filters look at the real extension, not substrings."""

    def setUp(self):
        HANDLED_FILES.clean()
        self.storage = get_storage()
        self.tar_host = utils.filename_generate("psql", database_name="default", servername="web.target.internal")
        self.gz_host = utils.filename_generate("psql", database_name="default", servername="db.gz.example.com")
        self.gpg_host = utils.filename_generate("psql", database_name="default", servername="node.gpg.internal")
        HANDLED_FILES["written_files"] = [(name, None) for name in (self.tar_host, self.gz_host, self.gpg_host)]

    def tearDown(self):
        HANDLED_FILES.clean()

    def test_tar_in_hostname_is_not_media(self):
        assert self.storage.list_backups(content_type="db", servername="web.target.internal") == [self.tar_host]
        assert self.storage.list_backups(content_type="media", servername="web.target.internal") == []
        assert self.storage.get_latest_backup(content_type="db", servername="web.target.internal") == self.tar_host

    def test_gz_in_hostname_is_not_compressed(self):
        assert self.storage.list_backups(compressed=False, servername="db.gz.example.com") == [self.gz_host]
        assert self.storage.list_backups(compressed=True, servername="db.gz.example.com") == []

    def test_gpg_in_hostname_is_not_encrypted(self):
        assert self.storage.list_backups(encrypted=False, servername="node.gpg.internal") == [self.gpg_host]
        assert self.storage.list_backups(encrypted=True, servername="node.gpg.internal") == []

    def test_media_cleanup_keeps_db_backups(self):
        self.storage.clean_old_backups(content_type="media", keep_number=0)
        assert HANDLED_FILES["deleted_files"] == []

    def test_multi_extension_file_still_classifies(self):
        name = utils.filename_generate("db.gz.gpg", "foodb", "fooserver")
        HANDLED_FILES["written_files"].append((name, None))
        assert self.storage.list_backups(encrypted=True, compressed=True) == [name]
        assert self.storage.list_backups(encrypted=True, compressed=False) == []
        assert self.storage.list_backups(content_type="db") == [self.tar_host, self.gz_host, self.gpg_host, name]


class StorageCleanupKeepNumberTest(TestCase):
    """clean_old_backups default keep number must not use the media limit for database backups."""

    def setUp(self):
        HANDLED_FILES.clean()
        self.storage = get_storage()

    def tearDown(self):
        HANDLED_FILES.clean()

    @patch("dbbackup.settings.CLEANUP_KEEP", 5)
    @patch("dbbackup.settings.CLEANUP_KEEP_MEDIA", 1)
    def test_default_content_type_uses_cleanup_keep(self):
        HANDLED_FILES["written_files"] = [(f"foodb-host-2026-01-0{day}-120000.psql", None) for day in range(1, 6)]
        self.storage.clean_old_backups(database="foodb")
        assert HANDLED_FILES["deleted_files"] == []

    @patch("dbbackup.settings.CLEANUP_KEEP", 10)
    @patch("dbbackup.settings.CLEANUP_KEEP_MEDIA", 1)
    def test_media_content_type_uses_cleanup_keep_media(self):
        HANDLED_FILES["written_files"] = [(f"host-2026-01-0{day}-120000.tar", None) for day in range(1, 6)]
        self.storage.clean_old_backups(content_type="media")
        assert len(HANDLED_FILES["deleted_files"]) == 4


class LeadingSlashLocationFakeStorage(FakeStorage):
    """A backend whose location and listdir entries carry a leading slash (e.g. FTP/SFTP-style)."""

    location = "/dev"

    def listdir(self, path):
        return ([], [f"{self.location}/{f[0]}" for f in HANDLED_FILES["written_files"]])


class StorageLeadingSlashLocationTest(TestCase):
    def test_leading_slash_location_prefix_is_stripped(self):
        HANDLED_FILES.clean()
        backup_name = utils.filename_generate("db", "foodb")
        HANDLED_FILES["written_files"] = [(backup_name, None)]
        storage = Storage("tests.utils.FakeStorage")
        storage.storage = LeadingSlashLocationFakeStorage()

        assert storage.list_directory() == [backup_name]
        assert storage.list_backups() == [backup_name]


class StorageWriteFileTest(TestCase):
    @staticmethod
    def _backend_supports_overwrite(storage):
        """Whether the backend was constructed with overwrite semantics.

        Mirrors ``Storage._backend_init_options``: ``allow_overwrite`` is only
        injected when the storage class accepts it (Django's FileSystemStorage
        since 6.0).
        """
        try:
            parameters = inspect.signature(type(storage.storage).__init__).parameters
        except (TypeError, ValueError):  # pragma: no cover
            return False
        return "allow_overwrite" in parameters

    def test_write_file_returns_saved_name_and_keeps_metadata_paired(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = Storage(DEFAULT_STORAGE_PATH, location=tmpdir)
            target_name = "default-host-2026-01-01-120000.psql"

            def meta():
                return ContentFile(json.dumps({"engine": "sqlite3"}).encode())

            first = storage.write_file(ContentFile(b"dump1"), target_name)
            storage.write_file(meta(), f"{first}.metadata")
            second = storage.write_file(ContentFile(b"dump2"), target_name)
            storage.write_file(meta(), f"{second}.metadata")

            # write_file returns the name the file was actually saved under so
            # callers can pair "<name>.metadata" sidecars with the real backup
            # (regression: it used to discard the name entirely).
            assert first == target_name
            assert second in storage.list_directory()
            assert f"{second}.metadata" in storage.list_directory()

            if self._backend_supports_overwrite(storage):
                # Backends with overwrite semantics keep the deterministic
                # name on a same-name re-backup instead of renaming it, so the
                # sidecar stays paired and cleanup removes both files.
                assert second == target_name
                assert sorted(storage.list_directory()) == [target_name, f"{target_name}.metadata"]
                assert storage.list_backups() == [target_name]

                storage.clean_old_backups(keep_number=0)
                assert storage.list_directory() == []
            else:
                # Older Django renames the colliding save instead; the
                # returned name still reflects what was actually written.
                assert second != target_name
