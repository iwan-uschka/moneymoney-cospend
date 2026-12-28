"""Installing the export extension into a temp Extensions folder."""

from __future__ import annotations

import errno
import os
import re
import unittest
from pathlib import Path
from unittest import mock

import support
from moneymoney_cospend import extension
from moneymoney_cospend.extension import (
    FILENAME, MISSING, NOT_A_FOLDER, NOT_PERMITTED, ExtensionError, bundled_extension_path, install_extension,
    read_version,
)


def lua(version: str, body: str = "") -> str:
    return f'Exporter{{\n  version = {version},\n  format = "Cospend (JSON)",\n}}\n{body}\n'


class ExtensionTest(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "bundled.lua"
        self.source.write_text(lua("1.10", "-- bundled"))
        self.target = self.extensions / FILENAME

    def install(self):
        return install_extension(self.source, self.extensions)

    def test_fresh_install(self):
        self.extensions.mkdir()
        self.assertEqual(self.install(), "installed")
        self.assertEqual(self.target.read_text(), self.source.read_text())
        self.assertEqual(os.listdir(self.extensions), [FILENAME])

    def test_rerun_is_current_and_leaves_file_alone(self):
        self.extensions.mkdir()
        self.install()
        mtime = self.target.stat().st_mtime_ns
        self.assertEqual(self.install(), "current")
        self.assertEqual(self.target.stat().st_mtime_ns, mtime)

    def test_newer_bundled_version_overwrites(self):
        self.extensions.mkdir()
        self.target.write_text(lua("1.00", "-- old"))
        self.assertEqual(self.install(), "updated")
        self.assertIn("-- bundled", self.target.read_text())

    # breaks-if: the version comparison is dropped and an older bundle overwrites a newer installed file
    def test_older_or_equal_bundled_version_keeps_installed(self):
        self.extensions.mkdir()
        for installed in ("1.10", "2.0"):
            self.target.write_text(lua(installed, "-- mine"))
            self.assertEqual(self.install(), "current")
            self.assertIn("-- mine", self.target.read_text())

    def test_installed_file_without_version_is_replaced(self):
        self.extensions.mkdir()
        self.target.write_text("-- garbage")
        self.assertEqual(self.install(), "updated")

    def test_default_dir_comes_from_env_and_bundled_from_source_tree(self):
        self.extensions.mkdir()
        self.assertEqual(install_extension(), "installed")
        self.assertEqual(bundled_extension_path(), support.ROOT / "exporter" / FILENAME)
        self.assertEqual(self.target.read_bytes(), (support.ROOT / "exporter" / FILENAME).read_bytes())

    def test_read_version(self):
        self.assertEqual(str(read_version(lua("1.00"))), "1.00")
        self.assertIsNone(read_version("version = 3"))
        self.assertEqual(str(read_version("Exporter{ version = 3 }")), "3")  # a whole number counts
        shipped = (support.ROOT / "exporter" / FILENAME).read_text()
        declared = re.search(r"\bversion\s*=\s*([0-9.]+)", shipped).group(1)
        self.assertEqual(str(read_version(shipped)), declared)

    # breaks-if: the exporter changes without a version bump, so installed 1.00 copies keep "json"
    def test_installed_1_00_exporter_is_replaced_by_bundled_one(self):
        self.extensions.mkdir()
        bundled = support.ROOT / "exporter" / FILENAME
        self.target.write_text(lua("1.00", 'fileExtension = "json"'))
        self.assertEqual(install_extension(bundled, self.extensions), "updated")
        self.assertEqual(self.target.read_bytes(), bundled.read_bytes())
        self.assertIn('fileExtension = "mmcospend"', self.target.read_text())
        self.assertEqual(install_extension(bundled, self.extensions), "current")

    # breaks-if: a missing Extensions folder is created instead of reported
    def test_folder_missing(self):
        with self.assertRaises(ExtensionError) as cm:
            self.install()
        self.assertEqual((cm.exception.reason, cm.exception.errno), (MISSING, errno.ENOENT))
        self.assertIn("does not exist yet", str(cm.exception))
        self.assertIn("Start MoneyMoney once", str(cm.exception))
        self.assertFalse(self.extensions.exists())
        self.assertIn(f"reason=missing errno=2 (ENOENT) path={self.extensions}", cm.exception.log_line())

    # breaks-if: the folder check goes back to Path.is_dir()/os.path.isdir, which return False for a denied stat
    def test_denied_stat_is_permission_not_missing(self):
        self.extensions.mkdir()
        real_stat = os.stat

        def denied(path, *a, **kw):
            if Path(path) == self.extensions:
                raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
            return real_stat(path, *a, **kw)

        with mock.patch.object(extension.os, "stat", denied):
            with self.assertRaises(ExtensionError) as cm:
                self.install()
        self.assertEqual((cm.exception.reason, cm.exception.errno), (NOT_PERMITTED, errno.EPERM))
        message = str(cm.exception)
        self.assertNotIn("does not exist", message)
        self.assertIn("Privacy & Security > Full Disk Access", message)
        self.assertIn('"Show files"', message)
        self.assertIn("errno=1 (EPERM)", cm.exception.log_line())

    # breaks-if: a denied parent directory (EACCES) is reported as a missing folder
    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_unreadable_parent_directory(self):
        parent = self.tmp / "Container"
        folder = parent / "Extensions"
        folder.mkdir(parents=True)
        parent.chmod(0)  # restored before TempEnv's cleanup removes the temp dir
        try:
            with self.assertRaises(ExtensionError) as cm:
                install_extension(self.source, folder)
        finally:
            parent.chmod(0o755)
        self.assertEqual((cm.exception.reason, cm.exception.errno), (NOT_PERMITTED, errno.EACCES))

    # breaks-if: a denied read of the installed file is taken as "not installed" (Path.exists() swallows it)
    def test_denied_read_of_installed_file(self):
        self.extensions.mkdir()
        self.target.write_text(lua("1.00"))
        real_open = open

        def denied_open(path, *a, **kw):
            if Path(path) == self.target:
                raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", denied_open):
            with self.assertRaises(ExtensionError) as cm:
                self.install()
        self.assertEqual(cm.exception.reason, NOT_PERMITTED)

    # breaks-if: a write failure in the Extensions folder (here: mkstemp in a read-only folder) escapes as PermissionError
    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_folder_not_writable(self):
        self.extensions.mkdir()
        self.extensions.chmod(0o555)
        try:
            with self.assertRaises(ExtensionError) as cm:
                self.install()
        finally:
            self.extensions.chmod(0o755)
        self.assertEqual(cm.exception.reason, NOT_PERMITTED)
        self.assertEqual(os.listdir(self.extensions), [])

    # breaks-if: the temp file is not unlinked when os.replace fails, or the OSError escapes unwrapped
    def test_replace_failure_cleans_up_temp_file(self):
        self.extensions.mkdir()
        with mock.patch.object(extension.os, "replace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(ExtensionError) as cm:
                self.install()
        self.assertEqual((cm.exception.reason, cm.exception.errno), (extension.OTHER, errno.ENOSPC))
        self.assertIn("No space left on device", str(cm.exception))
        self.assertEqual(os.listdir(self.extensions), [])

    # breaks-if: the generic OSError branch of the folder check is removed, so an unexpected stat error escapes raw
    def test_other_stat_error_is_other_reason(self):
        self.extensions.mkdir()
        real_stat = os.stat

        def failing(path, *a, **kw):
            if Path(path) == self.extensions:
                raise OSError(errno.EIO, "Input/output error", str(path))
            return real_stat(path, *a, **kw)

        with mock.patch.object(extension.os, "stat", failing):
            with self.assertRaises(ExtensionError) as cm:
                self.install()
        self.assertEqual((cm.exception.reason, cm.exception.errno), (extension.OTHER, errno.EIO))
        self.assertIn("Input/output error", str(cm.exception))

    # breaks-if: the `bundled_version is not None` guard is removed and a version-less bundle overwrites an installed copy
    def test_bundled_without_version_keeps_installed(self):
        self.extensions.mkdir()
        self.source.write_text("-- no version")
        self.target.write_text(lua("1.00", "-- mine"))
        self.assertEqual(self.install(), "current")
        self.assertIn("-- mine", self.target.read_text())

    # breaks-if: MMC_BUNDLED_EXTENSION stops overriding the bundled file's location
    def test_bundled_path_override_from_env(self):
        with mock.patch.dict(os.environ, {"MMC_BUNDLED_EXTENSION": str(self.source)}):
            self.assertEqual(bundled_extension_path(), self.source)

    # breaks-if: the lookup prefers exporter/ over the Resources copy inside an app bundle, or never finds it
    def test_bundled_copy_inside_an_app_bundle_is_preferred(self):
        resources = self.tmp / "App" / "Contents" / "Resources"
        module = resources / "python" / "moneymoney_cospend" / "extension.py"
        module.parent.mkdir(parents=True)
        (resources / FILENAME).write_text(lua("9.0"))
        with mock.patch.dict(os.environ):
            os.environ.pop("MMC_BUNDLED_EXTENSION", None)
            with mock.patch.object(extension, "__file__", str(module)):
                self.assertEqual(bundled_extension_path(), (resources / FILENAME).resolve())
                (resources / FILENAME).unlink()  # without the bundled copy it falls back to the source tree
                self.assertEqual(bundled_extension_path(), resources.resolve() / "exporter" / FILENAME)

    # breaks-if: a file in place of the folder is reported as missing or crashes
    def test_path_is_a_file(self):
        self.extensions.write_text("x")
        with self.assertRaises(ExtensionError) as cm:
            self.install()
        self.assertEqual(cm.exception.reason, NOT_A_FOLDER)
        self.assertIn("is a file", str(cm.exception))

    # breaks-if: a missing bundled copy raises FileNotFoundError
    def test_bundled_copy_missing(self):
        self.extensions.mkdir()
        with self.assertRaisesRegex(ExtensionError, "missing its copy"):
            install_extension(self.tmp / "nope.lua", self.extensions)


if __name__ == "__main__":
    unittest.main()
