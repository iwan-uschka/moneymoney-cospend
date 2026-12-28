"""install.sh, scripts/build-app.sh, scripts/package.sh and the bin/moneymoney-cospend launcher.

Every run points HOME and all targets into a temp dir, so nothing touches the
real MoneyMoney folder or ~/Applications.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import support

ROOT = support.ROOT
HAS_OSACOMPILE = shutil.which("osacompile") is not None and Path("/usr/libexec/PlistBuddy").exists()
APP = "MoneyMoney Cospend.app"


class ScriptTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "MONEYMONEY_COSPEND_PYTHON": sys.executable,
            "MONEYMONEY_COSPEND_CONFIG": str(self.tmp / "cfg" / "config.ini"),
            "MMC_SKIP_LSREGISTER": "1",
        }

    def sh(self, *args, env=None):
        return subprocess.run(["sh", *map(str, args)], env=env or self.env, capture_output=True, text=True, timeout=120)


class LauncherTest(ScriptTestCase):
    def test_runs_cli_from_source_tree(self):
        proc = self.sh(ROOT / "bin" / "moneymoney-cospend", "--version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"^moneymoney-cospend \d+\.\d+\.\d+")

    # breaks-if: the launcher stops checking for Python 3.9+ or exits 0 without one
    def test_no_usable_python(self):
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        old_py = fake_bin / "python3"
        old_py.write_text("#!/bin/sh\nexit 1\n")  # behaves like a Python older than 3.9
        old_py.chmod(0o755)
        env = dict(self.env, MONEYMONEY_COSPEND_PYTHON=str(old_py))
        # Copy the launcher next to a fake package so the real system Pythons are the only other candidates.
        launcher = self.tmp / "bin" / "moneymoney-cospend"
        launcher.parent.mkdir()
        shutil.copy(ROOT / "bin" / "moneymoney-cospend", launcher)
        original = launcher.read_text()
        text = original.replace("/opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3",
                                str(self.tmp / "missing-python"))
        self.assertNotEqual(text, original, "the candidate list in the launcher changed, update this replacement")
        launcher.write_text(text)
        proc = self.sh(launcher, "--version", env=env)
        self.assertEqual(proc.returncode, 127)
        self.assertIn("needs Python 3.9 or newer", proc.stderr)

    # breaks-if: the launcher ignores ./python next to it (the helper app layout) and runs ../src instead
    def test_prefers_the_python_folder_next_to_it(self):
        launcher = self.tmp / "bin" / "moneymoney-cospend"
        package = launcher.parent / "python" / "moneymoney_cospend"
        package.mkdir(parents=True)
        shutil.copy(ROOT / "bin" / "moneymoney-cospend", launcher)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text("print('from the python folder')\n")
        proc = self.sh(launcher, "--version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "from the python folder")

    # breaks-if: the launcher stops trying the remaining candidates after an unusable override
    def test_unusable_override_falls_through_to_next_python(self):
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        old_py = fake_bin / "python3"
        old_py.write_text("#!/bin/sh\nexit 1\n")  # behaves like a Python older than 3.9
        old_py.chmod(0o755)
        not_executable = fake_bin / "python3-noexec"
        not_executable.write_text("#!/bin/sh\nexit 1\n")
        not_executable.chmod(0o644)
        # The copied launcher finds the real package through tmp/src; the running Python is the
        # only other candidate.
        (self.tmp / "src").symlink_to(ROOT / "src")
        launcher = self.tmp / "bin" / "moneymoney-cospend"
        launcher.parent.mkdir()
        text = (ROOT / "bin" / "moneymoney-cospend").read_text()
        text = text.replace("/opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3", sys.executable)
        launcher.write_text(text)
        for override in (old_py, not_executable, self.tmp / "missing-python"):
            with self.subTest(override=override.name):
                env = dict(self.env, MONEYMONEY_COSPEND_PYTHON=str(override))
                proc = self.sh(launcher, "--version", env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertRegex(proc.stdout, r"^moneymoney-cospend \d+\.\d+\.\d+")


@unittest.skipUnless(HAS_OSACOMPILE, "osacompile/PlistBuddy not available (needs macOS)")
class BuildAppTest(ScriptTestCase):
    def test_app_has_bundle_id_document_types_and_bundled_cli(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        app = self.tmp / "out" / APP
        info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"], "com.creativytool.moneymoney-cospend")
        self.assertTrue(info["LSUIElement"])
        self.assertEqual(len(info["CFBundleDocumentTypes"]), 2)
        launcher = app / "Contents" / "Resources" / "moneymoney-cospend"
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertFalse(list((app / "Contents" / "Resources" / "python").rglob("__pycache__")))
        # breaks-if: the build stops bundling the setup window script
        self.assertTrue((app / "Contents" / "Resources" / "python" / "moneymoney_cospend" / "wizard.js").exists())
        # breaks-if: the app stops bundling the export extension it installs on first launch
        self.assertEqual((app / "Contents" / "Resources" / "MoneyMoney-Cospend.lua").read_bytes(),
                         (ROOT / "exporter" / "MoneyMoney-Cospend.lua").read_bytes())
        run = subprocess.run([str(launcher), "--version"], env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        # the compiled applet passes the open event and the file paths to "handle"
        source = subprocess.run(["osadecompile", str(app / "Contents" / "Resources" / "Scripts" / "main.scpt")],
                                capture_output=True, text=True).stdout
        self.assertIn('runHelper("open", args)', source)
        self.assertIn('" handle --event " & eventName & "" & args', source)

    def info(self, app):
        """Info.plist as plutil reads it, the same parser Launch Services' tools use."""
        xml = subprocess.run(["plutil", "-convert", "xml1", "-o", "-", str(app / "Contents" / "Info.plist")],
                             capture_output=True, check=True).stdout
        return plistlib.loads(xml)

    # breaks-if: the app stops owning .mmcospend, so MoneyMoney's temp file opens in another app
    def test_declares_and_owns_the_export_type(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = self.info(self.tmp / "out" / APP)
        self.assertEqual(info["CFBundleIdentifier"], "com.creativytool.moneymoney-cospend")
        (uti,) = info["UTExportedTypeDeclarations"]
        self.assertEqual(uti["UTTypeIdentifier"], "com.creativytool.moneymoney-cospend.export")
        self.assertEqual(uti["UTTypeConformsTo"], ["public.json", "public.data"])
        self.assertEqual(uti["UTTypeTagSpecification"]["public.filename-extension"], ["mmcospend"])
        self.assertTrue(uti["UTTypeDescription"])
        own, generic = info["CFBundleDocumentTypes"]
        self.assertEqual((own["LSHandlerRank"], own["CFBundleTypeRole"]), ("Owner", "Viewer"))
        self.assertEqual(own["LSItemContentTypes"], ["com.creativytool.moneymoney-cospend.export"])
        # breaks-if: the generic type becomes Owner/Default and takes over every .json file
        self.assertEqual(generic["LSHandlerRank"], "Alternate")
        self.assertIn("public.json", generic["LSItemContentTypes"])

    def test_custom_icon_from_env_path(self):
        icon = self.tmp / "dummy.icns"
        icon.write_bytes(b"icns\x00\x00\x00\x08")  # a header only; the build copies it, it does not parse it
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=dict(self.env, MMC_APP_ICON=str(icon)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        app = self.tmp / "out" / APP
        self.assertEqual((app / "Contents" / "Resources" / "AppIcon.icns").read_bytes(), icon.read_bytes())
        info = self.info(app)
        self.assertEqual(info["CFBundleIconFile"], "AppIcon")
        # breaks-if: CFBundleIconName stays, and macOS keeps showing the default applet icon
        self.assertNotIn("CFBundleIconName", info)
        self.assertEqual(info["CFBundleIdentifier"], "com.creativytool.moneymoney-cospend")

    def test_without_icon_keeps_default(self):
        # A copy of the repo without assets/, so a real assets/AppIcon.icns in the repo does not count.
        root = self.tmp / "repo"
        for part in ("bin", "scripts", "src", "exporter"):
            shutil.copytree(ROOT / part, root / part, ignore=shutil.ignore_patterns("__pycache__"))
        proc = self.sh(root / "scripts" / "build-app.sh", self.tmp / "out")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        app = self.tmp / "out" / APP
        self.assertFalse((app / "Contents" / "Resources" / "AppIcon.icns").exists())
        self.assertNotEqual(self.info(app).get("CFBundleIconFile"), "AppIcon")
        # breaks-if: a build without the update key fails, or hides that its updater is off
        self.assertFalse((app / "Contents" / "Resources" / "update-public-key.pem").exists())
        self.assertIn("updater switched off", proc.stderr)

    def test_update_key_is_bundled(self):
        key = self.tmp / "pub.pem"
        key.write_text("-----BEGIN PUBLIC KEY-----\nx\n-----END PUBLIC KEY-----\n")
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=dict(self.env, MMC_UPDATE_KEY=str(key)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        resources = self.tmp / "out" / APP / "Contents" / "Resources"
        self.assertEqual((resources / "update-public-key.pem").read_text(), key.read_text())
        self.assertTrue((resources / "python" / "moneymoney_cospend" / "update_helper.sh").exists())

    # breaks-if: a mistyped MMC_UPDATE_KEY silently builds an app with the updater off
    def test_missing_update_key_override_fails(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out",
                       env=dict(self.env, MMC_UPDATE_KEY=str(self.tmp / "nope.pem")))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("MMC_UPDATE_KEY points to a missing file", proc.stderr)

    def applet_notifications(self, output: str) -> list:
        """Run the built applet's notificationsFrom handler through `load script`: no notification is shown."""
        if not hasattr(self, "_applet"):
            proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self._applet = self.tmp / "out" / APP / "Contents" / "Resources" / "Scripts" / "main.scpt"
        probe = self.tmp / "probe.applescript"
        probe.write_text("on run argv\n\tset s to load script POSIX file (item 1 of argv)\n\tset out to \"\"\n"
                         "\trepeat with r in s's notificationsFrom(item 2 of argv)\n"
                         "\t\tset out to out & item 1 of r & (ASCII character 31) & item 2 of r & (ASCII character 30)\n"
                         "\tend repeat\n\treturn out\nend run\n")
        proc = subprocess.run(["osascript", str(probe), str(self._applet), output], capture_output=True, text=True,
                              timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = proc.stdout.rstrip("\n").split("\x1e")
        return [tuple(r.split("\x1f")) for r in records if r]

    def test_applet_posts_the_helper_notifications(self):
        text = 'Fehler: "Bäckerei" \\ C:\\x 💶'
        out = f"MMC-NOTIFY\t1\tMoneyMoney Cospend\t{text}\nMMC-NOTIFY\t0\tT\tsecond"
        self.assertEqual(self.applet_notifications(out), [("MoneyMoney Cospend", text), ("T", "second")])
        # do shell script turns line feeds into returns
        self.assertEqual(self.applet_notifications("MMC-NOTIFY\t0\tT\ta\rMMC-NOTIFY\t0\tT\tb"), [("T", "a"), ("T", "b")])
        source = (ROOT / "scripts" / "build-app.sh").read_text()
        self.assertIn("display notification (item 2 of request) with title (item 1 of request)", source)

    # breaks-if: output the applet cannot parse is dropped instead of shown raw
    def test_applet_shows_unparsable_output_raw_and_empty_output_not_at_all(self):
        self.assertEqual(self.applet_notifications("Traceback: boom"), [("MoneyMoney Cospend", "Traceback: boom")])
        long = "x" * 300
        (title, message), = self.applet_notifications(long)
        self.assertEqual(message, "x" * 229 + "...")
        self.assertEqual(self.applet_notifications(""), [])

    # breaks-if: a mistyped MMC_APP_ICON silently builds with the default icon
    def test_missing_icon_override_fails(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out",
                       env=dict(self.env, MMC_APP_ICON=str(self.tmp / "nope.icns")))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("MMC_APP_ICON points to a missing file", proc.stderr)

    def fake_lsregister(self, exit_code):
        tool = self.tmp / "lsregister"
        tool.write_text(f'#!/bin/sh\necho "$@" >> "{self.tmp / "lsregister.log"}"\nexit {exit_code}\n')
        tool.chmod(0o755)
        env = dict(self.env, MMC_LSREGISTER=str(tool))
        env.pop("MMC_SKIP_LSREGISTER")
        return env

    # breaks-if: build-app.sh installs into ~/Applications itself instead of printing the steps
    def test_prints_install_steps_for_developers(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f'ditto "{self.tmp / "out" / APP}" ~/Applications/', proc.stdout)
        self.assertIn("LaunchServices.framework/Support/lsregister\" -f ~/Applications/", proc.stdout)
        self.assertFalse((self.home / "Applications").exists(), "the build must only print the steps")

    def test_registers_built_app_with_launch_services(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=self.fake_lsregister(0))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.tmp / "lsregister.log").read_text(), f"-f {self.tmp / 'out' / APP}\n")
        self.assertNotIn("lsregister", proc.stderr)

    # breaks-if: a failing lsregister fails the build
    def test_failing_lsregister_only_prints_a_note(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=self.fake_lsregister(1))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("note: lsregister failed", proc.stderr)
        self.assertTrue((self.tmp / "out" / APP / "Contents" / "Info.plist").exists())

    # breaks-if: a missing lsregister fails the build
    def test_missing_lsregister_only_prints_a_note(self):
        env = dict(self.env, MMC_LSREGISTER=str(self.tmp / "no-lsregister"))
        env.pop("MMC_SKIP_LSREGISTER")
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("note: lsregister not found", proc.stderr)

    # breaks-if: MMC_SKIP_LSREGISTER=1 stops being honoured and build-app.sh calls lsregister anyway
    def test_skip_flag_does_not_call_lsregister(self):
        env = self.fake_lsregister(0)
        env["MMC_SKIP_LSREGISTER"] = "1"
        self.assertEqual(self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=env).returncode, 0)
        self.assertFalse((self.tmp / "lsregister.log").exists())

    def test_log_handoff_variant_passes_flag(self):
        proc = self.sh(ROOT / "scripts" / "build-app.sh", "--log-handoff", self.tmp / "out")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        source = subprocess.run(["osadecompile", str(self.tmp / "out" / APP / "Contents" / "Resources" / "Scripts" / "main.scpt")],
                                capture_output=True, text=True).stdout
        self.assertIn('eventName & " --log-handoff" & args', source)

    # breaks-if: build-app.sh takes an unknown option as the output directory
    def test_unknown_option_fails_without_building(self):
        proc = subprocess.run(["sh", str(ROOT / "scripts" / "build-app.sh"), "--log-handoff=1"],
                              env=self.env, cwd=self.tmp, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unknown option: --log-handoff=1", proc.stderr)
        self.assertFalse((self.tmp / "--log-handoff=1").exists())

    # breaks-if: build-app.sh builds the app with an empty version when __version__ cannot be read
    def test_unreadable_version_fails_the_build(self):
        tree = self.tmp / "tree"
        (tree / "scripts").mkdir(parents=True)
        shutil.copy(ROOT / "scripts" / "build-app.sh", tree / "scripts" / "build-app.sh")
        for name in ("bin", "exporter", "assets"):
            (tree / name).symlink_to(ROOT / name)
        shutil.copytree(ROOT / "src", tree / "src", ignore=shutil.ignore_patterns("__pycache__"))
        init = tree / "src" / "moneymoney_cospend" / "__init__.py"
        init.write_text(init.read_text().replace("__version__ = ", "__version__: str = ", 1))
        proc = self.sh(tree / "scripts" / "build-app.sh", self.tmp / "out")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not read __version__", proc.stderr)

    # breaks-if: a failing codesign fails the build or the warning is dropped
    def test_codesign_failure_only_warns(self):
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        codesign = fake_bin / "codesign"
        codesign.write_text("#!/bin/sh\nexit 1\n")
        codesign.chmod(0o755)
        env = dict(self.env, PATH=f"{fake_bin}:{self.env['PATH']}")
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("warning: ad hoc signing failed", proc.stderr)
        self.assertTrue((self.tmp / "out" / APP / "Contents" / "Info.plist").exists())

    def test_rebuild_replaces_previous_app(self):
        self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out")
        marker = self.tmp / "out" / APP / "stale"
        marker.write_text("x")
        proc = self.sh(ROOT / "scripts" / "build-app.sh", self.tmp / "out")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(marker.exists())


@unittest.skipUnless(HAS_OSACOMPILE and shutil.which("ditto"), "osacompile/PlistBuddy/ditto not available (needs macOS)")
class PackageTest(ScriptTestCase):
    def setUp(self):
        super().setUp()
        self.dist = self.tmp / "dist"
        self.env["MMC_DIST_DIR"] = str(self.dist)

    def zip_entries(self):
        zips = list(self.dist.glob("MoneyMoney-Cospend-*.zip"))
        self.assertEqual(len(zips), 1)
        with zipfile.ZipFile(zips[0]) as zf:
            return {i.filename: i for i in zf.infolist()}

    # breaks-if: package.sh registers its temporary build with LaunchServices, or the zip loses the launcher's executable bit
    def test_zip_contains_app_with_executable_launcher(self):
        tool = self.tmp / "lsregister"
        tool.write_text(f'#!/bin/sh\necho "$@" >> "{self.tmp / "lsregister.log"}"\n')
        tool.chmod(0o755)
        env = dict(self.env, MMC_SKIP_DMG="1", MMC_LSREGISTER=str(tool))
        env.pop("MMC_SKIP_LSREGISTER")
        proc = self.sh(ROOT / "scripts" / "package.sh", env=env)
        self.assertFalse((self.tmp / "lsregister.log").exists())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entries = self.zip_entries()
        launcher = entries[f"{APP}/Contents/Resources/moneymoney-cospend"]
        self.assertTrue((launcher.external_attr >> 16) & 0o111, "launcher lost its executable bit")
        self.assertIn(f"{APP}/Contents/Resources/MoneyMoney-Cospend.lua", entries)
        self.assertEqual(list(self.dist.glob("*.dmg")), [])

    # breaks-if: a failing hdiutil makes package.sh fail, delete the zip or hide hdiutil's error output
    def test_failing_hdiutil_still_gives_zip(self):
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        hdiutil = fake_bin / "hdiutil"
        hdiutil.write_text("#!/bin/sh\necho 'hdiutil: create failed - No space left on device' >&2\nexit 1\n")
        hdiutil.chmod(0o755)
        env = dict(self.env, PATH=f"{fake_bin}{os.pathsep}{self.env['PATH']}")
        proc = self.sh(ROOT / "scripts" / "package.sh", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("hdiutil failed, built the zip only", proc.stderr)
        self.assertIn("No space left on device", proc.stderr)
        self.zip_entries()
        self.assertEqual(list(self.dist.glob("*.dmg")), [])

    # breaks-if: the Applications symlink or the app copy leaves the dmg's source folder, or a successful hdiutil is
    # not reported, or a second run into the same dist folder fails on the files of the first
    def test_successful_hdiutil_gets_app_and_applications_link_and_rebuilds(self):
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        listing = self.tmp / "dmg-source.txt"
        hdiutil = fake_bin / "hdiutil"
        hdiutil.write_text(
            '#!/bin/sh\nfor a in "$@"; do last="$a"; done\n'
            f'src=""; prev=""; for a in "$@"; do [ "$prev" = "-srcfolder" ] && src="$a"; prev="$a"; done\n'
            f'ls -A "$src" > "{listing}"\n[ -L "$src/Applications" ] && echo link >> "{listing}"\n'
            'echo dmg > "$last"\n')
        hdiutil.chmod(0o755)
        env = dict(self.env, PATH=f"{fake_bin}{os.pathsep}{self.env['PATH']}")
        for _ in range(2):
            proc = self.sh(ROOT / "scripts" / "package.sh", env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(".dmg", proc.stdout)
            self.assertEqual(len(list(self.dist.glob("*.dmg"))), 1)
            self.zip_entries()
        self.assertEqual(sorted(listing.read_text().split("\n")), ["", "Applications", "MoneyMoney Cospend.app", "link"])

    # breaks-if: package.sh ignores a failing build-app.sh and still publishes a zip
    def test_failing_build_aborts_without_zip(self):
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        osacompile = fake_bin / "osacompile"
        osacompile.write_text("#!/bin/sh\necho 'osacompile: boom' >&2\nexit 1\n")
        osacompile.chmod(0o755)
        env = dict(self.env, PATH=f"{fake_bin}{os.pathsep}{self.env['PATH']}")
        proc = self.sh(ROOT / "scripts" / "package.sh", env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(self.dist.glob("*")), [])

    # breaks-if: package.sh drops the empty-version guard and builds MoneyMoney-Cospend-.zip
    def test_unreadable_version_fails_without_zip(self):
        scripts = self.tmp / "tree" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy(ROOT / "scripts" / "package.sh", scripts / "package.sh")
        package = self.tmp / "tree" / "src" / "moneymoney_cospend"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("__version__ = '1.2.3'\n")  # single quotes, not matched
        proc = self.sh(scripts / "package.sh")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("could not read __version__", proc.stderr)
        self.assertFalse(self.dist.exists())


@unittest.skipUnless(HAS_OSACOMPILE, "osacompile/PlistBuddy not available (needs macOS)")
class InstallTest(ScriptTestCase):
    def setUp(self):
        super().setUp()
        self.ext = self.tmp / "Extensions"
        self.apps = self.tmp / "Applications"
        self.ext.mkdir()
        self.env.update(MMC_EXTENSIONS_DIR=str(self.ext), MMC_APP_DIR=str(self.apps))
        self.config = Path(self.env["MONEYMONEY_COSPEND_CONFIG"])

    def test_install_into_overridden_targets_and_rerun(self):
        proc = self.sh(ROOT / "install.sh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.ext / "MoneyMoney-Cospend.lua").read_bytes(),
                         (ROOT / "exporter" / "MoneyMoney-Cospend.lua").read_bytes())
        self.assertTrue((self.apps / APP / "Contents" / "Resources" / "moneymoney-cospend").exists())
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertIn(str(self.config), proc.stdout)
        # nothing written to the default locations under HOME (Apple's Python may add Library/Caches)
        for default in ("Applications", ".config", "Library/Containers"):
            self.assertFalse((self.home / default).exists(), default)

        # breaks-if: install.sh overwrites an existing config on a second run
        self.config.write_text("[cospend]\nshare_link = mine\n")
        again = self.sh(ROOT / "install.sh")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.config.read_text(), "[cospend]\nshare_link = mine\n")
        self.assertIn("already exists", again.stdout)

    def fake_lsregister(self, exit_code):
        tool = self.tmp / "lsregister"
        log = self.tmp / "lsregister.log"
        tool.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit {exit_code}\n')
        tool.chmod(0o755)
        self.env.update(MMC_LSREGISTER=str(tool))
        self.env.pop("MMC_SKIP_LSREGISTER")
        return log

    # breaks-if: install.sh registers the temporary build instead of the installed app, or skips registering
    def test_registers_the_installed_app(self):
        log = self.fake_lsregister(0)
        proc = self.sh(ROOT / "install.sh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log.read_text().strip(), f"-f {self.apps / APP}")

    # breaks-if: install.sh stops tolerating an lsregister failure
    def test_lsregister_failure_does_not_fail_the_install(self):
        log = self.fake_lsregister(1)
        proc = self.sh(ROOT / "install.sh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(log.exists())
        self.assertTrue((self.apps / APP / "Contents" / "Resources" / "moneymoney-cospend").exists())

    # breaks-if: install.sh creates the MoneyMoney Extensions folder itself or exits 0 without it
    def test_missing_extensions_folder(self):
        self.ext.rmdir()
        proc = self.sh(ROOT / "install.sh")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Extensions folder does not exist", proc.stderr)
        self.assertFalse(self.ext.exists())
        self.assertFalse(self.apps.exists())


if __name__ == "__main__":
    unittest.main()
