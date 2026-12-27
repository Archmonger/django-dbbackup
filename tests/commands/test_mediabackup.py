"""
Tests for mediabackup command.
"""

import contextlib
import gc
import os
import shutil
import tempfile
import warnings
from unittest import mock

GPG_AVAILABLE = shutil.which("gpg") is not None

from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.test import TestCase, override_settings

from dbbackup.management.commands.mediabackup import Command as DbbackupCommand
from dbbackup.signals import post_media_backup
from dbbackup.storage import get_storage, get_storage_class
from tests.utils import DEV_NULL, HANDLED_FILES, add_public_gpg


class MediabackupBackupMediafilesTest(TestCase):
    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.servername = "foo-server"
        self.command.storage = get_storage()
        self.command.stdout = DEV_NULL
        self.command.compress = False
        self.command.encrypt = False
        self.command.path = None
        self.command.media_storage = get_storage_class()()
        self.command.filename = None

    def tearDown(self):
        if self.command.path is not None:
            with contextlib.suppress(OSError):
                os.remove(self.command.path)

    def test_func(self):
        self.command.backup_mediafiles()
        assert len(HANDLED_FILES["written_files"]) == 1

    def test_compress(self):
        self.command.compress = True
        self.command.backup_mediafiles()
        assert len(HANDLED_FILES["written_files"]) == 1
        assert HANDLED_FILES["written_files"][0][0].endswith(".gz")

    def test_encrypt(self):
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        self.command.encrypt = True
        add_public_gpg()
        self.command.backup_mediafiles()
        assert len(HANDLED_FILES["written_files"]) == 1
        outputfile = HANDLED_FILES["written_files"][0][1]
        outputfile.seek(0)
        assert outputfile.read().startswith(b"-----BEGIN PGP MESSAGE-----")

    def test_compress_and_encrypt(self):
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        self.command.compress = True
        self.command.encrypt = True
        add_public_gpg()
        self.command.backup_mediafiles()
        assert len(HANDLED_FILES["written_files"]) == 1
        outputfile = HANDLED_FILES["written_files"][0][1]
        outputfile.seek(0)
        assert outputfile.read().startswith(b"-----BEGIN PGP MESSAGE-----")

    def test_write_local_file(self):
        self.command.path = tempfile.mktemp()
        self.command.backup_mediafiles()
        assert os.path.exists(self.command.path)
        assert len(HANDLED_FILES["written_files"]) == 0

    def test_output_filename(self):
        self.command.filename = "my_new_name.tar"
        self.command.backup_mediafiles()
        assert HANDLED_FILES["written_files"][0][0] == self.command.filename

    def test_s3_uri_output_path(self):
        """Test that S3 URIs in output path are handled correctly for mediabackup."""

        with mock.patch(
            "dbbackup.management.commands._base.BaseDbBackupCommand.write_to_storage"
        ) as mock_write_to_storage:
            self.command.path = "s3://mybucket/media/backup.tar"
            self.command.backup_mediafiles()

            # Verify write_to_storage was called with the S3 path
            assert mock_write_to_storage.called
            args, _kwargs = mock_write_to_storage.call_args
            assert args[1] == "s3://mybucket/media/backup.tar"

            # Verify no files were written to local storage
            assert len(HANDLED_FILES["written_files"]) == 0

    def test_post_media_backup_signal_uses_actual_saved_name(self):
        received = []

        def handler(sender, filename, **kwargs):
            received.append(filename)

        post_media_backup.connect(handler)
        try:
            with mock.patch.object(self.command, "write_to_storage", return_value="renamed.tar"):
                self.command.backup_mediafiles()
        finally:
            post_media_backup.disconnect(handler)
        assert received == ["renamed.tar"]


class TrackingFileSystemStorage(FileSystemStorage):
    """FileSystemStorage that records every file object it opens."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened_files = []

    def open(self, name, mode="rb"):
        fileobj = super().open(name, mode)
        self.opened_files.append(fileobj)
        return fileobj


class MediabackupSymlinkTest(TestCase):
    """Regression tests for symlink handling during media backup."""

    def test_symlink_cycle_and_broken_symlink_do_not_crash(self):
        """mediabackup must complete despite symlink cycles and broken
        symlinks in the media root (previously unhandled OSError /
        FileNotFoundError aborted the whole backup)."""
        if os.name == "nt":
            self.skipTest("Symlink creation requires elevated privileges on Windows")
        tmp = tempfile.mkdtemp(prefix="test-mediabackup-symlink-")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_root = os.path.join(tmp, "media_root")
        os.makedirs(os.path.join(media_root, "sub"))
        with open(os.path.join(media_root, "real.txt"), "w") as fd:
            fd.write("real")
        # Symlink cycle: sub/loop -> .. (points at an ancestor).
        os.symlink("..", os.path.join(media_root, "sub", "loop"))
        # Broken symlink.
        os.symlink("/nonexistent/target/xyz", os.path.join(media_root, "dangling"))

        out_path = os.path.join(tmp, "backup.tar")
        with override_settings(MEDIA_ROOT=media_root):
            call_command("mediabackup", "-O", out_path, "--noinput", verbosity=0)

        self.assertTrue(os.path.exists(out_path))
        # The real file made it into the archive.
        import tarfile

        with tarfile.open(out_path) as tf:
            self.assertIn("real.txt", tf.getnames())

    def test_diamond_symlink_is_not_falsely_skipped_as_cycle(self):
        if os.name == "nt":
            self.skipTest("Symlink creation requires elevated privileges on Windows")
        tmp = tempfile.mkdtemp(prefix="test-mediabackup-diamond-")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_root = os.path.join(tmp, "media_root")
        os.makedirs(os.path.join(media_root, "common"))
        os.makedirs(os.path.join(media_root, "dir_a"))
        with open(os.path.join(media_root, "common", "shared.txt"), "w") as fd:
            fd.write("shared")
        os.symlink(os.path.join("..", "common"), os.path.join(media_root, "dir_a", "link"))

        out_path = os.path.join(tmp, "backup.tar")
        with override_settings(MEDIA_ROOT=media_root):
            call_command("mediabackup", "-O", out_path, "--noinput", verbosity=0)

        import tarfile

        with tarfile.open(out_path) as tf:
            names = set(tf.getnames())
            self.assertIn(os.path.join("common", "shared.txt"), names)
            self.assertIn(os.path.join("dir_a", "link", "shared.txt"), names)

    def test_explore_storage_handles_non_local_storage_without_realpath(self):
        class RemoteLikeStorage:
            location = "nonexistent-remote-prefix"

            def listdir(self, path):
                if path == "":
                    return (["sub"], ["a.txt"])
                if path == "sub":
                    return ([], ["b.txt"])
                return ([], [])

        command = DbbackupCommand()
        command.media_storage = RemoteLikeStorage()
        with mock.patch("os.path.realpath", side_effect=AssertionError("realpath must not run for remote storage")):
            found = list(command._explore_storage())
        self.assertEqual(sorted(found), ["a.txt", os.path.join("sub", "b.txt")])


class MediabackupEncryptFilenameTest(TestCase):
    def setUp(self):
        HANDLED_FILES.clean()
        self.command = DbbackupCommand()
        self.command.servername = "foo-server"
        self.command.storage = get_storage()
        self.command.stdout = DEV_NULL
        self.command.compress = False
        self.command.encrypt = False
        self.command.path = None
        self.command.media_storage = get_storage_class()()
        self.command.filename = None

    def test_encrypt_explicit_gpg_output_filename_not_doubled(self):
        """--encrypt with an explicit --output-filename already ending in
        .gpg must store exactly that name (previously stored
        "custom.tar.gpg.gpg")."""
        if not GPG_AVAILABLE:
            self.skipTest("gpg executable not available")
        add_public_gpg()
        self.command.encrypt = True
        self.command.filename = "custom.tar.gpg"
        self.command.backup_mediafiles()
        written = [name for name, _ in HANDLED_FILES["written_files"]]
        assert written == ["custom.tar.gpg"]


class MediabackupSignalFilenameTest(TestCase):
    def test_post_backup_signal_reports_local_output_path(self):
        """post_media_backup must report the actual output location when
        --output-path is used, not the auto-generated storage filename."""
        tmp = tempfile.mkdtemp(prefix="test-mediabackup-signal-")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_root = os.path.join(tmp, "media_root")
        os.makedirs(media_root)
        with open(os.path.join(media_root, "f.txt"), "w") as fd:
            fd.write("data")
        out_path = os.path.join(tmp, "my_exact_backup.tar")
        received = []

        def handler(sender, filename, **kwargs):
            received.append(filename)

        post_media_backup.connect(handler)
        try:
            with override_settings(MEDIA_ROOT=media_root):
                call_command("mediabackup", "-O", out_path, "--noinput", verbosity=0)
        finally:
            post_media_backup.disconnect(handler)

        self.assertTrue(os.path.exists(out_path))
        self.assertEqual(received, [out_path])


class MediabackupFileHandleTest(TestCase):
    @staticmethod
    def _collect_leaks(fn, path_prefix):
        gc.collect()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fn()
            gc.collect()
        return [
            str(w.message)
            for w in caught
            if issubclass(w.category, ResourceWarning)
            and "unclosed" in str(w.message)
            and path_prefix in str(w.message)
        ]

    def test_backup_closes_every_media_file_handle(self):
        """Every media file opened while building the tarball must be
        closed afterwards (no file-descriptor leak)."""
        tmp = tempfile.mkdtemp(prefix="test-mediabackup-handles-")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_root = os.path.join(tmp, "media_root")
        os.makedirs(media_root)
        for i in range(3):
            with open(os.path.join(media_root, f"f{i}.txt"), "w") as fd:
                fd.write(f"content {i}")

        media_storage = TrackingFileSystemStorage(location=media_root)
        command = DbbackupCommand()
        command.servername = None
        command.storage = get_storage()
        command.stdout = DEV_NULL
        command.compress = False
        command.encrypt = False
        command.path = None
        command.filename = None
        command.media_storage = media_storage
        command.backup_mediafiles()

        self.assertTrue(media_storage.opened_files)
        for fileobj in media_storage.opened_files:
            self.assertTrue(fileobj.closed, f"media file handle leaked: {fileobj}")

    def test_backup_and_restore_emit_no_unclosed_file_warnings(self):
        """End-to-end backup+restore must not leak unclosed file handles
        (media files, tarball and input file)."""
        tmp = tempfile.mkdtemp(prefix="test-mediabackup-leaks-")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_root = os.path.join(tmp, "media_root")
        os.makedirs(media_root)
        for i in range(3):
            with open(os.path.join(media_root, f"f{i}.txt"), "w") as fd:
                fd.write(f"content {i}" * 20)
        backup = os.path.join(tmp, "backup.tar")

        with override_settings(MEDIA_ROOT=media_root):
            backup_leaks = self._collect_leaks(
                lambda: call_command("mediabackup", "-O", backup, "--noinput", verbosity=0),
                tmp,
            )
            self.assertTrue(os.path.exists(backup))
            restore_leaks = self._collect_leaks(
                lambda: call_command("mediarestore", "-I", backup, "--noinput", verbosity=0),
                tmp,
            )

        self.assertEqual(backup_leaks, [])
        self.assertEqual(restore_leaks, [])

    def test_backup_closes_tarball_after_encrypt_and_local_write(self):
        tmp = tempfile.mkdtemp(prefix="test-mediabackup-tarball-close-")
        self.addCleanup(shutil.rmtree, tmp, True)
        media_root = os.path.join(tmp, "media_root")
        os.makedirs(media_root)
        with open(os.path.join(media_root, "f.txt"), "w") as fd:
            fd.write("payload")
        out_path = os.path.join(tmp, "out.tar.gpg")

        command = DbbackupCommand()
        command.servername = None
        command.storage = get_storage()
        command.stdout = DEV_NULL
        command.compress = False
        command.encrypt = True
        command.path = out_path
        command.filename = None
        command.media_storage = FileSystemStorage(location=media_root)

        captured = {}
        real_create_tar = command._create_tar

        def spy_create_tar(name):
            tarball = real_create_tar(name)
            captured["raw"] = tarball
            return tarball

        def fake_encrypt(inputfile, name):
            enc = tempfile.SpooledTemporaryFile()
            enc.write(b"ENCRYPTED")
            enc.seek(0)
            captured["enc"] = enc
            return enc, f"{name}.gpg"

        with (
            mock.patch.object(command, "_create_tar", side_effect=spy_create_tar),
            mock.patch("dbbackup.utils.encrypt_file", side_effect=fake_encrypt),
        ):
            command.backup_mediafiles()

        self.assertTrue(captured["raw"].closed)
        self.assertTrue(captured["enc"].closed)
