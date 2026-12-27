"""
Tests for mediarestore command.
"""

import gzip
import os
import shutil
import tarfile
import tempfile
from io import BytesIO
from unittest.mock import Mock, patch

from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.test import TestCase, override_settings

from dbbackup.management.commands.mediarestore import Command, is_safe_media_path, normalize_media_path
from dbbackup.signals import post_media_restore, pre_media_restore


class MediarestoreCommandTest(TestCase):
    def setUp(self):
        self.command = Command()
        # Initialize required attributes
        self.command.servername = None
        self.command.replace = False
        self.command.media_storage = None
        self.command.logger = None

    @patch("dbbackup.management.commands.mediarestore.get_storage_class")
    def test_restore_backup_with_existing_file_no_replace(self, mock_get_storage_class):
        """Test restore when file exists and replace=False"""
        # Create a mock storage that indicates file exists
        mock_storage = mock_get_storage_class.return_value.return_value
        mock_storage.exists.return_value = True
        self.command.media_storage = mock_storage

        # Set replace to False
        self.command.replace = False

        # Create a mock file
        mock_file = BytesIO(b"test content")

        # Call _upload_file - should return early due to exists() and not replace
        result = self.command._upload_file("test.txt", mock_file)

        # Should not call save since file exists and replace=False
        assert result is None
        mock_storage.save.assert_not_called()

    @patch("dbbackup.management.commands.mediarestore.get_storage_class")
    def test_restore_backup_with_existing_file_with_replace(self, mock_get_storage_class):
        """Test restore when file exists and replace=True"""
        # Create a mock storage that indicates file exists
        mock_storage = mock_get_storage_class.return_value.return_value
        mock_storage.exists.return_value = True
        self.command.media_storage = mock_storage

        # Set replace to True
        self.command.replace = True

        # Create a mock logger
        self.command.logger = Mock()

        # Create a mock file
        mock_file = BytesIO(b"test content")

        # Call _upload_file - should delete existing file then save
        self.command._upload_file("test.txt", mock_file)

        # Should call delete then save
        mock_storage.delete.assert_called_once_with("test.txt")
        mock_storage.save.assert_called_once_with("test.txt", mock_file)

    def _create_tar_with_test_file(self):
        """Helper method to create a tar file with test content"""
        tar_buffer = BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w") as tar:
            # Add a test file to the tar
            test_content = b"test file content"
            test_file_info = tarfile.TarInfo(name="test.txt")
            test_file_info.size = len(test_content)
            tar.addfile(test_file_info, BytesIO(test_content))
        return tar_buffer

    def _setup_mocks_for_restore(self):
        """Helper method to set up common mocks for restore tests"""
        mock_storage = Mock()
        mock_media_storage = Mock()
        mock_media_storage.exists.return_value = False

        self.command.storage = mock_storage
        self.command.media_storage = mock_media_storage
        self.command.servername = "test-server"
        self.command.passphrase = None
        self.command.logger = Mock()

        return mock_media_storage

    def test_restore_compressed_backup(self):
        """Test restore of a compressed (gzipped) tar backup"""
        self.command.uncompress = True
        self.command.decrypt = False
        self.command.interactive = False
        self.command.replace = False

        # Create a compressed tar file with test content
        tar_buffer = self._create_tar_with_test_file()

        # Compress the tar file
        tar_buffer.seek(0)
        compressed_buffer = BytesIO()
        with gzip.GzipFile(fileobj=compressed_buffer, mode="wb") as gz:
            gz.write(tar_buffer.read())

        compressed_buffer.seek(0)

        # Set up mocks
        mock_media_storage = self._setup_mocks_for_restore()

        # Mock _get_backup_file to return our compressed file
        with patch.object(self.command, "_get_backup_file") as mock_get_backup:
            mock_get_backup.return_value = ("test-backup.tar.gz", compressed_buffer)

            # This should not raise an exception
            self.command._restore_backup()

            # Verify that the file was uploaded
            mock_media_storage.save.assert_called_once()

    def test_restore_uncompressed_backup(self):
        """Test restore of an uncompressed tar backup"""
        self.command.uncompress = False
        self.command.decrypt = False
        self.command.interactive = False
        self.command.replace = False

        # Create an uncompressed tar file with test content
        tar_buffer = self._create_tar_with_test_file()
        tar_buffer.seek(0)

        # Set up mocks
        mock_media_storage = self._setup_mocks_for_restore()

        # Mock _get_backup_file to return our uncompressed file
        with patch.object(self.command, "_get_backup_file") as mock_get_backup:
            mock_get_backup.return_value = ("test-backup.tar", tar_buffer)

            # This should not raise an exception
            self.command._restore_backup()

            # Verify that the file was uploaded
            mock_media_storage.save.assert_called_once()


def _make_tar(path, members):
    """Create a tar archive; members is a list of (name, type, data, linkname)."""
    with tarfile.open(path, "w") as tf:
        for name, mtype, data, linkname in members:
            ti = tarfile.TarInfo(name)
            ti.type = mtype
            if data is not None:
                ti.size = len(data)
            if linkname is not None:
                ti.linkname = linkname
            tf.addfile(ti, BytesIO(data) if data is not None else None)


class UnsafePathFileSystemStorage(FileSystemStorage):
    """Mimics a custom backend that resolves names without safe_join."""

    def path(self, name):
        return os.path.join(self.location, name)


class MediarestoreMemberSafetyTest(TestCase):
    """End-to-end regression tests for malformed/unsafe archive members."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test-mediarestore-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.media_root = os.path.join(self.tmp, "media_root")
        os.makedirs(self.media_root)

    def _restore(self, tar_path, *extra_args):
        with override_settings(MEDIA_ROOT=self.media_root):
            call_command("mediarestore", "-I", tar_path, "--noinput", *extra_args, verbosity=0)

    def test_file_named_media_is_restored(self):
        """A regular archive member named "media" must be restored; only
        directories/non-regular members may be skipped."""
        tar_path = os.path.join(self.tmp, "backup.tar")
        _make_tar(tar_path, [("media", tarfile.REGTYPE, b"IMPORTANT DATA", None)])
        self._restore(tar_path)
        target = os.path.join(self.media_root, "media")
        self.assertTrue(os.path.exists(target))
        with open(target) as fd:
            self.assertEqual(fd.read(), "IMPORTANT DATA")

    def test_dot_member_does_not_destroy_media_root(self):
        """A malformed "." member must not delete/destroy the media root,
        neither when empty (rmdir) nor when non-empty (unhandled OSError)."""
        # Scenario A: empty media root.
        tar_path = os.path.join(self.tmp, "dot.tar")
        _make_tar(tar_path, [(".", tarfile.REGTYPE, b"", None)])
        self._restore(tar_path, "--replace")
        self.assertTrue(os.path.isdir(self.media_root))

        # Scenario B: non-empty media root.
        with open(os.path.join(self.media_root, "keep.txt"), "w") as fd:
            fd.write("keep me")
        self._restore(tar_path, "--replace")
        self.assertTrue(os.path.isdir(self.media_root))
        self.assertTrue(os.path.exists(os.path.join(self.media_root, "keep.txt")))

    def test_symlink_members_are_skipped(self):
        """Symlink members (external or self-referential linknames) must be
        skipped instead of crashing the restore."""
        tar_path = os.path.join(self.tmp, "links.tar")
        _make_tar(
            tar_path,
            [
                ("some_link", tarfile.SYMTYPE, None, "/etc/passwd"),
                ("normal.txt", tarfile.REGTYPE, b"normal file content", None),
            ],
        )
        self._restore(tar_path)
        with open(os.path.join(self.media_root, "normal.txt")) as fd:
            self.assertEqual(fd.read(), "normal file content")
        self.assertFalse(os.path.lexists(os.path.join(self.media_root, "some_link")))

    def test_unsafe_member_rejected_before_any_deletion(self):
        """A member escaping the media root ("../secret.txt") must be
        rejected BEFORE exists()/delete()/save(), even on a storage backend
        that resolves unsafe names."""
        secret = os.path.join(self.tmp, "secret.txt")
        with open(secret, "w") as fd:
            fd.write("ORIGINAL SECRET")
        tar_path = os.path.join(self.tmp, "evil.tar")
        _make_tar(tar_path, [("../secret.txt", tarfile.REGTYPE, b"ATTACKER CONTENT", None)])

        with patch("dbbackup.management.commands.mediarestore.get_storage_class") as mock_gsc:
            mock_gsc.return_value = UnsafePathFileSystemStorage
            self._restore(tar_path, "--replace")

        self.assertTrue(os.path.exists(secret))
        with open(secret) as fd:
            self.assertEqual(fd.read(), "ORIGINAL SECRET")

    def test_backslash_member_replaces_existing_file(self):
        """With --replace, a member named "uploads\\img.jpg" must replace
        the existing "uploads/img.jpg" instead of being stored under a
        random collision-suffix name."""
        uploads = os.path.join(self.media_root, "uploads")
        os.makedirs(uploads)
        target = os.path.join(uploads, "img.jpg")
        with open(target, "w") as fd:
            fd.write("ORIGINAL")
        tar_path = os.path.join(self.tmp, "backslash.tar")
        _make_tar(tar_path, [("uploads\\img.jpg", tarfile.REGTYPE, b"RESTORED", None)])
        self._restore(tar_path, "--replace")
        with open(target) as fd:
            self.assertEqual(fd.read(), "RESTORED")
        self.assertEqual(os.listdir(uploads), ["img.jpg"])

    def test_pre_restore_signal_not_sent_when_user_cancels(self):
        """pre_media_restore must not fire when the user cancels at the
        confirmation prompt."""
        tar_path = os.path.join(self.tmp, "empty.tar")
        with tarfile.open(tar_path, "w"):
            pass
        events = []

        def on_pre(sender, **kwargs):
            events.append("pre")

        pre_media_restore.connect(on_pre)
        self.addCleanup(pre_media_restore.disconnect, on_pre)
        with (
            patch("builtins.input", return_value="n"),
            override_settings(MEDIA_ROOT=self.media_root),
            self.assertRaises(SystemExit) as ctx,
        ):
            call_command("mediarestore", "-I", tar_path, verbosity=0)
        self.assertEqual(ctx.exception.code, 0)
        self.assertNotIn("pre", events)

    def test_dot_slash_prefixed_members_are_restored_and_drive_paths_rejected(self):
        self.assertEqual(normalize_media_path("./sub/file.txt"), "sub/file.txt")
        self.assertTrue(is_safe_media_path(normalize_media_path("./sub/file.txt")))
        for unsafe in (".", "./", "./.", "./../secret.txt", "C:evil.txt", "D:sub/evil.txt", r"C:\evil.txt"):
            self.assertFalse(is_safe_media_path(normalize_media_path(unsafe)), unsafe)

        tar_path = os.path.join(self.tmp, "dot_slash.tar")
        _make_tar(
            tar_path,
            [
                ("./nested/hello.txt", tarfile.REGTYPE, b"HELLO", None),
                ("C:evil.txt", tarfile.REGTYPE, b"EVIL", None),
            ],
        )
        self._restore(tar_path)
        restored = os.path.join(self.media_root, "nested", "hello.txt")
        self.assertTrue(os.path.exists(restored))
        with open(restored) as fd:
            self.assertEqual(fd.read(), "HELLO")
        self.assertFalse(os.path.exists(os.path.join(self.media_root, "C:evil.txt")))

    def test_pre_and_post_signals_preserve_original_filename_when_uncompressing(self):
        tar_buf = BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tf:
            ti = tarfile.TarInfo("doc.txt")
            ti.size = 2
            tf.addfile(ti, BytesIO(b"ok"))
        gz_path = os.path.join(self.tmp, "host-2026-01-01-120000.tar.gz")
        with gzip.open(gz_path, "wb") as gz:
            gz.write(tar_buf.getvalue())

        events = []

        def on_pre(sender, filename, **kwargs):
            events.append(("pre", filename))

        def on_post(sender, filename, **kwargs):
            events.append(("post", filename))

        pre_media_restore.connect(on_pre)
        post_media_restore.connect(on_post)
        self.addCleanup(pre_media_restore.disconnect, on_pre)
        self.addCleanup(post_media_restore.disconnect, on_post)

        self._restore(gz_path, "--uncompress")
        self.assertEqual(events, [("pre", gz_path), ("post", gz_path)])
