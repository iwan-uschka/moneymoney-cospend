"""scripts/release.sh and scripts/appcast.py in a temp copy of the repo.

Keys exist only in the temp dir. The zip is "published" on a local HTTP server.
Nothing contacts a real host, and nothing is pushed.
"""

from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import support
from moneymoney_cospend import updater as upd
from moneymoney_cospend.updater import parse_feed, verified_release
from test_updater import FeedServer

ROOT = support.ROOT
sys.path.insert(0, str(ROOT / "scripts"))
import appcast  # noqa: E402

HAS_TOOLS = all(shutil.which(t) for t in ("osacompile", "git", "ditto")) and Path("/usr/bin/openssl").exists()
NEXT = "90.1.0"
BASE = f"MoneyMoney-Cospend-{NEXT}"
CHANGELOG = """# Changelog

## [Unreleased]

### Added
- One `thing` & more.

### Fixed
- Two, wrapped
  over lines.

## [0.0.9] - 2026-01-01

- First.
"""


class ChangelogTest(unittest.TestCase):
    def test_section_and_html(self):
        text = appcast.section(CHANGELOG, "Unreleased")
        self.assertNotIn("First", text)
        self.assertEqual(appcast.section_html(text),
                         "<h3>Added</h3>\n<ul>\n<li>One <code>thing</code> &amp; more.</li>\n</ul>\n"
                         "<h3>Fixed</h3>\n<ul>\n<li>Two, wrapped over lines.</li>\n</ul>")
        self.assertEqual(appcast.section(CHANGELOG, "0.0.9"), "- First.")

    # breaks-if: changelog text reaches the feed unescaped, so it can end the CDATA block or add markup
    def test_html_is_escaped(self):
        html = appcast.section_html("- a ]]> <script>\nplain <b>\n- lone ` backtick")
        self.assertEqual(html, "<ul>\n<li>a ]]&gt; &lt;script&gt;</li>\n</ul>\n<p>plain &lt;b&gt;</p>\n"
                               "<ul>\n<li>lone ` backtick</li>\n</ul>")

    # breaks-if: headings alone count as entries, or a missing section is taken for an empty one
    def test_missing_or_empty_section(self):
        for text, message in (("# Changelog\n", "has no '## [Unreleased]' section"),
                              ("## [Unreleased]\n\n### Added\n\n## [0.0.9]\n- x\n", "has no entries")):
            with self.subTest(text=text), self.assertRaisesRegex(appcast.Refused, re.escape(message)):
                appcast.section(text, "Unreleased")

    # breaks-if: the dots in a version match any character, so 0.0.9 finds the section 0a0b9
    def test_version_is_matched_literally(self):
        with self.assertRaises(appcast.Refused):
            appcast.section("## [0a0b9]\n- x\n", "0.0.9")

    # breaks-if: version_arg accepts text that is not x.y.z (it goes into paths, URLs and tags)
    def test_version_argument(self):
        for good in ("0.2.0", "10.0.12"):
            self.assertEqual(appcast.version_arg(good), good)
        for bad in ("", "1.2", "1.2.3.4", "v1.2.3", "01.2.3", "1.2.3\n", "1.2.x", "../1.2.3", "1234567.0.0"):
            with self.subTest(bad=bad), self.assertRaisesRegex(appcast.Refused, "must be x.y.z"):
                appcast.version_arg(bad)

    def test_committed_feed_and_changelog_are_usable(self):
        parse_feed((ROOT / "appcast.xml").read_bytes())
        self.assertIn("## [Unreleased]", (ROOT / "CHANGELOG.md").read_text())
        # breaks-if: the header appcast.py writes for a new feed differs from the committed feed
        self.assertTrue((ROOT / "appcast.xml").read_text().startswith(appcast.HEAD))
        self.assertTrue((ROOT / "appcast.xml").read_text().endswith(appcast.TAIL))


@unittest.skipUnless(HAS_TOOLS, "needs osacompile, git, ditto and /usr/bin/openssl")
class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for name in ("bin", "scripts", "src", "exporter"):
            shutil.copytree(ROOT / name, self.repo / name, ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "assets").mkdir()
        shutil.copy(ROOT / "assets" / "AppIcon.icns", self.repo / "assets")
        (self.repo / "appcast.xml").write_text(appcast.HEAD + appcast.TAIL)
        self.changelog = self.repo / "CHANGELOG.md"
        self.changelog.write_text(CHANGELOG)
        self.init_py = self.repo / "src" / "moneymoney_cospend" / "__init__.py"
        (self.repo / ".gitignore").write_text("__pycache__/\nbuild/\ndist/\n")
        self.dist = self.repo / "dist"
        self.server = FeedServer()
        self.addCleanup(self.server.close)
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        self.key = self.tmp / "keys" / "release-key.pem"
        gitconfig = self.tmp / "gitconfig"
        gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n"
                             "[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n")
        self.env = {
            "PATH": f"{self.fakebin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.tmp / "home"),
            "TMPDIR": str(self.tmp),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "MMC_RELEASE_KEY": str(self.key),
            "MMC_RELEASE_BASE_URL": self.server.url("/download/"),
            "MMC_RELEASE_TEST_CMD": "true",
            upd.ALLOW_HTTP_ENV: "1",
        }
        self.git("init", "-q", "-b", "main")
        self.commit("first release")
        self.git("tag", "-a", "v0.0.9", "-m", "0.0.9")

    def git(self, *args):
        proc = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject)

    def release(self, *args, **env):
        return subprocess.run(["sh", str(self.repo / "scripts" / "release.sh"), *args], cwd=self.repo,
                              env=dict(self.env, **env), capture_output=True, text=True, timeout=180)

    def add(self, tag=f"v{NEXT}", **env):
        return subprocess.run(["/usr/bin/python3", str(self.repo / "scripts" / "appcast.py"), "add", tag],
                              cwd=self.repo, env=dict(self.env, **env), capture_output=True, text=True, timeout=60)

    def init_key(self):
        proc = self.release("init-key")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.commit("feat: update key")

    def snapshot(self):
        return (self.git("rev-parse", "HEAD"), self.git("tag"), self.git("status", "--porcelain"),
                self.changelog.read_text(), self.init_py.read_text(), (self.repo / "appcast.xml").read_text())

    def assert_refused(self, message, *args, **env):
        """The release fails with `message` and leaves the repo and dist/ as they were."""
        before = self.snapshot()
        files = sorted(self.dist.iterdir()) if self.dist.exists() else []
        proc = self.release(*(args or (NEXT,)), **env)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(message, proc.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(self.dist.iterdir()) if self.dist.exists() else [], files)
        self.assertEqual(list(self.tmp.glob("moneymoney-cospend-release*")), [], "the work folder is removed")
        return proc

    # init-key -----------------------------------------------------------------

    def test_init_key_writes_private_key_600_and_public_key(self):
        proc = self.release("init-key")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.key.parent.stat().st_mode), 0o700)
        pub = (self.repo / "assets" / "update-public-key.pem").read_text()
        self.assertIn("BEGIN PUBLIC KEY", pub)
        self.assertNotIn("PRIVATE", proc.stdout + proc.stderr)

    # breaks-if: a second init-key overwrites the key that installed apps trust
    def test_init_key_refuses_an_existing_key(self):
        self.assertEqual(self.release("init-key").returncode, 0)
        before = self.key.read_bytes()
        proc = self.release("init-key")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("already exists", proc.stderr)
        self.assertEqual(self.key.read_bytes(), before)

    def test_help_prints_the_header_comment_only(self):
        proc = self.release("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.rstrip().endswith("It prints those commands at the end."), proc.stdout)
        self.assertNotIn("set -eu", proc.stdout)

    # Preconditions -----------------------------------------------------------

    # breaks-if: the argument checks in release.sh are removed
    def test_bad_arguments(self):
        for args, message in (((), "which version?"), (("--dry-run",), "which version?"),
                              ((NEXT, "90.2.0"), "give one version"), (("--bogus", NEXT), "unknown option --bogus"),
                              (("--allow-branch", NEXT), "only with --dry-run"), (("1.2",), "must be x.y.z"),
                              (("v1.2.3",), "must be x.y.z"), (("../1.2.3",), "must be x.y.z")):
            with self.subTest(args=args):
                proc = self.release(*args)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(message, proc.stderr)

    # breaks-if: uncommitted changes end up in a release
    def test_dirty_tree_is_refused(self):
        self.init_key()
        (self.repo / "scratch.txt").write_text("x")
        self.assert_refused("uncommitted changes")

    # breaks-if: a release is cut from a feature branch
    def test_wrong_branch_is_refused(self):
        self.init_key()
        self.git("checkout", "-q", "-b", "feature/x")
        self.assert_refused("releases come from main, but this is feature/x")

    # breaks-if: a released version is built a second time
    def test_already_tagged_is_refused(self):
        self.init_key()
        self.git("tag", "-a", f"v{NEXT}", "-m", NEXT)
        self.assert_refused(f"v{NEXT} already exists")

    # breaks-if: a version below the last tag is released (0.0.10 must count as higher than 0.0.9)
    def test_version_must_be_higher_than_the_last_tag(self):
        self.init_key()
        self.assert_refused("0.0.8 is lower than the last release v0.0.9", "0.0.8")
        self.assertEqual(self.release("--dry-run", "0.0.10").returncode, 0)

    # breaks-if: the `check` call is removed, so a version the installed apps would never offer is released
    def test_version_must_be_higher_than_the_feed(self):
        self.init_key()
        self.assertEqual(self.release(NEXT).returncode, 0)
        shutil.copy(self.dist / f"{BASE}-appcast-item.xml", self.tmp / "item.xml")
        (self.repo / "appcast.xml").write_text(appcast.HEAD + (self.tmp / "item.xml").read_text() + appcast.TAIL)
        self.commit("chore: feed")
        for version in ("90.0.9", NEXT):
            with self.subTest(version=version):
                self.assert_refused(f"{version} is not higher than {NEXT}", version)
        (self.repo / "appcast.xml").write_text("<rss>")
        self.commit("chore: broken feed")
        self.assert_refused("not valid XML", "90.2.0")

    # breaks-if: a release goes out without changelog entries
    def test_empty_changelog_is_refused(self):
        self.init_key()
        self.changelog.write_text("# Changelog\n\n## [Unreleased]\n\n## [0.0.9]\n- First.\n")
        self.commit("docs: empty")
        self.assert_refused("no entries under '## [Unreleased]'")

    # breaks-if: the duplicate-heading check in stamp is removed
    def test_version_already_in_the_changelog_is_refused(self):
        self.init_key()
        self.changelog.write_text(CHANGELOG + f"\n## [{NEXT}]\n- x\n")
        self.commit("docs: early heading")
        self.assert_refused(f"already has a '## [{NEXT}]' section")

    # breaks-if: stamp ignores a __version__ line it cannot find and the app is built with the old version
    def test_missing_version_line_is_refused(self):
        self.init_key()
        self.init_py.write_text(self.init_py.read_text().replace("__version__ = ", "__version__: str = "))
        self.commit("refactor: version")
        self.assert_refused("no __version__ line")

    # breaks-if: a changed exporter ships with its old version, so installed copies never update it
    def test_changed_exporter_without_version_bump_is_refused(self):
        self.init_key()
        lua = self.repo / "exporter" / "MoneyMoney-Cospend.lua"
        declared = re.search(r"^\s*version\s*=\s*([0-9.]+)", lua.read_text(), re.M)
        old = declared.group(1)
        lua.write_text(lua.read_text() + "\n-- changed\n")
        self.commit("fix: exporter")
        proc = self.release(NEXT)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"is not higher than {old}", proc.stderr)
        bumped = f"{float(old) + 0.01:.2f}"
        lua.write_text(lua.read_text().replace(declared.group(0), declared.group(0).replace(old, bumped), 1))
        self.commit("chore: bump exporter")
        self.assertEqual(self.release("--dry-run", NEXT).returncode, 0)

    # breaks-if: a release goes out although the tests fail
    def test_failing_tests_stop_the_release(self):
        self.init_key()
        proc = self.assert_refused("the tests failed", MMC_RELEASE_TEST_CMD="echo boom; false")
        self.assertIn("boom", proc.stderr)

    # breaks-if: a real release runs without a key and publishes an unsigned item
    def test_missing_key_is_refused_outside_dry_run(self):
        self.assert_refused("no signing key")

    # breaks-if: a private key readable by others is used
    def test_key_readable_by_others_is_refused(self):
        self.init_key()
        self.key.chmod(0o644)
        proc = self.release(NEXT)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("readable by others (mode 644)", proc.stderr)

    # breaks-if: a release is signed with a key the committed public key cannot check
    def test_public_key_from_another_key_is_refused(self):
        self.init_key()
        other = self.tmp / "other.pem"
        subprocess.run(["/usr/bin/openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(other)],
                       check=True, capture_output=True)
        subprocess.run(["/usr/bin/openssl", "ec", "-in", str(other), "-pubout", "-out",
                        str(self.repo / "assets" / "update-public-key.pem")], check=True, capture_output=True)
        self.commit("chore: other key")
        proc = self.release(NEXT)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not belong to", proc.stderr)

    # Dry run -------------------------------------------------------------------

    def test_dry_run_builds_and_signs_but_commits_nothing(self):
        self.init_key()
        before = self.snapshot()
        proc = self.release("--dry-run", NEXT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(p.name for p in self.dist.iterdir()),
                         [f"{BASE}-appcast-item.xml", f"{BASE}-notes.md", f"{BASE}.zip", f"{BASE}.zip.sha256"])

    # breaks-if: an unsigned dry run leaves the signed item of an earlier build next to the new zip
    def test_dry_run_without_key_on_a_dirty_branch(self):
        self.git("checkout", "-q", "-b", "feature/x")
        (self.repo / "scratch.txt").write_text("x")
        self.dist.mkdir()
        (self.dist / f"{BASE}-appcast-item.xml").write_text("older")
        proc = self.release("--dry-run", "--allow-branch", NEXT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for message in ("writes no feed item", "builds the last commit", "could not update itself"):
            self.assertIn(message, proc.stderr)
        self.assertTrue((self.dist / f"{BASE}.zip").exists())
        self.assertFalse((self.dist / f"{BASE}-appcast-item.xml").exists())

    # Real release -------------------------------------------------------------

    def test_release_commits_tags_and_writes_a_signed_item(self):
        self.init_key()
        proc = self.release(NEXT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), f"chore: release {NEXT}")
        self.assertEqual(self.git("diff", "--name-only", "HEAD~1").split(),
                         ["CHANGELOG.md", "src/moneymoney_cospend/__init__.py"])
        self.assertEqual(self.git("cat-file", "-t", f"v{NEXT}").strip(), "tag")
        self.assertEqual(self.git("rev-parse", f"v{NEXT}^{{commit}}"), self.git("rev-parse", "HEAD"))
        self.assertRegex(self.changelog.read_text(),
                         rf"## \[Unreleased\]\n\n## \[{NEXT}\] - \d{{4}}-\d\d-\d\d\n\n### Added\n- One")
        self.assertIn(f'__version__ = "{NEXT}"', self.init_py.read_text())

        zip_data = (self.dist / f"{BASE}.zip").read_bytes()
        sha = hashlib.sha256(zip_data).hexdigest()
        self.assertEqual((self.dist / f"{BASE}.zip.sha256").read_text(), f"{sha}  {BASE}.zip\n")
        self.assertIn("Two, wrapped", (self.dist / f"{BASE}-notes.md").read_text())
        self.assertNotIn("First.", (self.dist / f"{BASE}-notes.md").read_text())
        subprocess.run(["ditto", "-x", "-k", str(self.dist / f"{BASE}.zip"), str(self.tmp / "out")], check=True)
        contents = self.tmp / "out" / "MoneyMoney Cospend.app" / "Contents"
        self.assertEqual(plistlib.loads((contents / "Info.plist").read_bytes())["CFBundleShortVersionString"], NEXT)
        public = self.repo / "assets" / "update-public-key.pem"
        self.assertEqual((contents / "Resources" / "update-public-key.pem").read_bytes(), public.read_bytes())

        xml = appcast.HEAD + (self.dist / f"{BASE}-appcast-item.xml").read_text() + appcast.TAIL
        self.assertNotIn("edSignature", xml)
        with unittest.mock.patch.dict(os.environ, {upd.ALLOW_HTTP_ENV: "1"}):
            release = verified_release(xml.encode(), public)
        self.assertEqual((release.version, release.sha256, release.size), (NEXT, sha, len(zip_data)))
        self.assertEqual(release.url, self.server.url(f"/download/v{NEXT}/{BASE}.zip"))
        self.assertEqual(release.notes, ("One thing & more.", "Two, wrapped over lines."))
        for command in (f"git push origin main && git push origin v{NEXT}", f"gh release create v{NEXT} ",
                        "--verify-tag", f"scripts/appcast.py add v{NEXT}"):
            self.assertIn(command, proc.stdout)

    # breaks-if: MMC_RELEASE_BASE_URL defaults to anything but this repo's GitHub releases
    def test_default_download_url(self):
        self.init_key()
        env = {k: v for k, v in self.env.items() if k != "MMC_RELEASE_BASE_URL"}
        self.env = env
        self.assertEqual(self.release("--dry-run", NEXT).returncode, 0)
        self.assertIn(f'url="https://github.com/iwan-uschka/moneymoney-cospend/releases/download/v{NEXT}/{BASE}.zip"',
                      (self.dist / f"{BASE}-appcast-item.xml").read_text())

    # breaks-if: the release is built from the working folder, so git-ignored files get into the app
    def test_ignored_files_are_not_released(self):
        self.init_key()
        (self.repo / ".gitignore").write_text("__pycache__/\nbuild/\ndist/\nprivate.py\n")
        self.commit("chore: ignore")
        (self.repo / "src" / "moneymoney_cospend" / "private.py").write_text("x = 1\n")
        self.assertEqual(self.release("--dry-run", NEXT).returncode, 0)
        listing = subprocess.run(["unzip", "-l", str(self.dist / f"{BASE}.zip")], capture_output=True, text=True).stdout
        self.assertIn("updater.py", listing)
        self.assertNotIn("private.py", listing)

    # breaks-if: a failed build is ignored
    def test_failed_build_changes_nothing(self):
        self.init_key()
        (self.repo / "scripts" / "build-app.sh").write_text("echo no applet today >&2\nexit 1\n")
        self.commit("chore: broken build")
        self.assertIn("no applet today", self.assert_refused("the build failed").stderr)

    # breaks-if: a build without the update key, which can never update itself, is released
    def test_app_without_the_update_key_is_refused(self):
        self.init_key()
        build = self.repo / "scripts" / "build-app.sh"
        build.write_text(build.read_text().replace("set -eu\n", "set -eu\nroot_key=$(cd \"$(dirname \"$0\")/..\" && pwd)"
                                                   "/assets/update-public-key.pem\nrm -f \"$root_key\"\n", 1))
        self.commit("chore: key lost in the build")
        self.assert_refused("could never update itself")

    # breaks-if: the rollback in finish() does not restore the stamped files or the index after a failed commit
    def test_failed_commit_is_undone(self):
        self.init_key()
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("undone: no release commit", self.assert_refused("git commit failed").stderr)

    # breaks-if: a failed tag leaves the release commit or the tag behind
    def test_failed_tag_is_undone_and_the_next_run_succeeds(self):
        self.init_key()
        real = shutil.which("git")
        fake = self.fakebin / "git"
        # Fails after it has created the tag, so the rollback has both to remove.
        fake.write_text(f'#!/bin/sh\n"{real}" "$@" || exit\n[ "$1 $2" != "tag -a" ]\n')
        fake.chmod(0o755)
        self.assert_refused("git tag failed")
        fake.write_text(f'#!/bin/sh\nexec "{real}" "$@"\n')
        self.assertEqual(self.release(NEXT).returncode, 0)

    # breaks-if: the check that HEAD and the tree are unchanged after the build is removed
    def test_repo_changed_during_the_build(self):
        self.init_key()
        proc = self.release(NEXT, MMC_RELEASE_TEST_CMD="echo x > scratch.txt")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("the repo changed while", proc.stderr)
        self.assertNotIn(f"v{NEXT}", self.git("tag").split())
        self.assertEqual(self.changelog.read_text(), CHANGELOG)

    # breaks-if: running the release twice replaces a release
    def test_second_run_is_refused(self):
        self.init_key()
        self.assertEqual(self.release(NEXT).returncode, 0)
        self.assert_refused(f"v{NEXT} already exists")

    # appcast.py add ----------------------------------------------------------

    def released(self):
        """A finished release whose zip the local server offers."""
        self.init_key()
        proc = self.release(NEXT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.item = self.dist / f"{BASE}-appcast-item.xml"
        self.zip_path = f"/download/v{NEXT}/{BASE}.zip"
        self.server.put(self.zip_path, (self.dist / f"{BASE}.zip").read_bytes())

    def assert_add_refused(self, message, tag=f"v{NEXT}"):
        before = self.snapshot()
        proc = self.add(tag)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(message, proc.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.repo.glob(".appcast-*")), [])

    def test_add_puts_the_item_first_and_twice_changes_nothing(self):
        self.released()
        feed = self.repo / "appcast.xml"
        proc = self.add()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("git push origin main", proc.stdout)
        self.assertEqual(feed.read_text(), appcast.HEAD + self.item.read_text() + appcast.TAIL)
        self.assertEqual(stat.S_IMODE(feed.stat().st_mode), 0o644)
        self.assertEqual(self.git("status", "--porcelain").strip(), "M appcast.xml", "committing is left to the user")
        once = feed.read_text()
        proc = self.add()
        self.assertEqual((proc.returncode, feed.read_text()), (0, once))
        self.assertIn("nothing to do", proc.stdout)

        # A second release goes above the first.
        self.commit("chore: feed")
        self.changelog.write_text(self.changelog.read_text().replace("## [Unreleased]\n", "## [Unreleased]\n\n- New.\n", 1))
        self.commit("feat: new")
        self.assertEqual(self.release("90.2.0").returncode, 0)
        name = "MoneyMoney-Cospend-90.2.0.zip"
        self.server.put(f"/download/v90.2.0/{name}", (self.dist / name).read_bytes())
        proc = self.add("v90.2.0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with unittest.mock.patch.dict(os.environ, {upd.ALLOW_HTTP_ENV: "1"}):
            self.assertEqual([item.version for item in parse_feed(feed.read_bytes())], ["90.2.0", NEXT])

    # breaks-if: the download check in add is removed, so the feed announces a zip that is missing or different
    def test_add_needs_the_published_zip(self):
        self.released()
        good = (self.dist / f"{BASE}.zip").read_bytes()
        for body, status, message in ((b"", 404, "HTTP 404"), (good[:-1], 200, "serves another file"),
                                      (b"x" * len(good), 200, "serves another file"),
                                      (good + b"x", 200, "larger than expected")):
            with self.subTest(message=message):
                self.server.put(self.zip_path, body, status=status)
                self.assert_add_refused(message)

    # breaks-if: an item changed after signing gets into the feed
    def test_add_refuses_a_tampered_item(self):
        self.released()
        text = self.item.read_text()
        for changed, message in ((text.replace("Two, wrapped", "Three"), "signature is not valid"),
                                 (text[:-12], "not valid XML"), (text * 2, "expected one feed item"),
                                 ("", "expected one feed item, found 0")):
            with self.subTest(message=message):
                self.item.write_text(changed)
                self.assert_add_refused(message)

    # breaks-if: one of the argument, item or branch checks in add is removed
    def test_add_refuses_a_wrong_tag_missing_item_or_branch(self):
        self.released()
        self.assert_add_refused("expected the release tag", NEXT)
        self.assert_add_refused("must be x.y.z", "v1.2")
        self.assert_add_refused("release.sh writes it", "v90.3.0")
        shutil.copy(self.item, self.dist / "MoneyMoney-Cospend-90.3.0-appcast-item.xml")
        self.assert_add_refused(f"is for version {NEXT}, not 90.3.0", "v90.3.0")
        self.git("checkout", "-q", "-b", "feature/x")
        self.assert_add_refused("only updated on main, but this is feature/x")

    # breaks-if: add overwrites a broken feed, or reports success without having inserted the item
    def test_add_refuses_an_unusable_feed(self):
        self.released()
        feed = self.repo / "appcast.xml"
        for text, message in (("<rss>", "not valid XML"),
                              ("<rss><channel><title>x</title></channel></rss>", "found no place")):
            with self.subTest(message=message):
                feed.write_text(text)
                self.assert_add_refused(message)

    # breaks-if: a second item for a version that is already in the feed is added
    def test_add_refuses_another_item_of_a_listed_version(self):
        self.released()
        self.assertEqual(self.add().returncode, 0)
        feed = self.repo / "appcast.xml"
        feed.write_text(feed.read_text().replace(f"Version {NEXT}", "Version x"))
        self.assert_add_refused(f"{NEXT} is not higher than {NEXT}")


if __name__ == "__main__":
    unittest.main()
