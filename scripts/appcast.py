#!/usr/bin/env python3
"""The update feed appcast.xml and its items.

  /usr/bin/python3 scripts/appcast.py add v<version>
      Puts the item release.sh wrote into dist/ first in appcast.xml. Run it on main
      once the GitHub release serves the zip. It downloads the zip and compares it
      with the item, and changes nothing if anything is wrong. The same item again
      changes nothing and succeeds. It prints the git commands and runs none.

release.sh calls the other subcommands: `check` (is this version releasable),
`stamp` (CHANGELOG.md and __version__), `notes` (the release's changelog section)
and `item` (writes and signs the item).

Items are read, and their signatures checked, with the app's own code
(src/moneymoney_cospend/updater.py), so an item the app would refuse stops here.

Environment: MMC_DIST_DIR (default ./dist).
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from email.utils import formatdate
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from moneymoney_cospend import updater  # noqa: E402
from moneymoney_cospend.updater import FeedItem, UpdateError, is_newer  # noqa: E402

FEED = ROOT / "appcast.xml"
PUBLIC_KEY = ROOT / "assets" / updater.KEY_NAME
OPENSSL = "/usr/bin/openssl"
HEAD = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="{updater.SPARKLE_NS}" xmlns:mmc="{updater.MMC_NS}">
  <channel>
    <title>MoneyMoney Cospend</title>
"""
TAIL = "  </channel>\n</rss>\n"


class Refused(Exception):
    """The step cannot go on. Nothing was changed."""


def version_arg(text: str) -> str:
    if not re.fullmatch(r"(0|[1-9][0-9]{0,5})(\.(0|[1-9][0-9]{0,5})){2}", text):
        raise Refused(f"the version must be x.y.z, got {text!r}")
    return text


# changelog --------------------------------------------------------------

def section(changelog: str, name: str) -> str:
    """The text under `## [name]`, up to the next `## [` heading."""
    match = re.search(rf"^## \[{re.escape(name)}\][^\n]*\n(.*?)(?=^## \[|\Z)", changelog, re.M | re.S)
    if match is None:
        raise Refused(f"CHANGELOG.md has no '## [{name}]' section")
    text = match.group(1).strip()
    if not re.search(r"^\s*- \S", text, re.M):
        raise Refused(f"CHANGELOG.md has no entries under '## [{name}]'")
    return text


def section_html(text: str) -> str:
    """`### X` becomes <h3>, entries become one flat list, `code` becomes <code>; the rest is escaped."""
    def inline(raw: str) -> str:
        return re.sub(r"`([^`]+)`", r"<code>\1</code>", escape(raw))

    out, entries = [], []

    def flush() -> None:
        if entries:
            out.append("<ul>")
            out.extend(f"<li>{inline(entry)}</li>" for entry in entries)
            out.append("</ul>")
            entries.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if line.startswith("### "):
            flush()
            out.append(f"<h3>{inline(line[4:].strip())}</h3>")
        elif stripped.startswith("- "):
            entries.append(stripped[2:].strip())
        elif stripped and line[0].isspace() and entries:
            entries[-1] += " " + stripped  # a wrapped entry
        elif stripped:
            flush()
            out.append(f"<p>{inline(stripped)}</p>")
    flush()
    return "\n".join(out)


def stamp(root: Path, version: str, date: str) -> None:
    """Rename [Unreleased] to the version, open a new [Unreleased], and set __version__."""
    path = root / "CHANGELOG.md"
    text = path.read_text(encoding="utf-8")
    section(text, "Unreleased")
    if re.search(rf"^## \[{re.escape(version)}\]", text, re.M):
        raise Refused(f"CHANGELOG.md already has a '## [{version}]' section")
    init = root / "src" / "moneymoney_cospend" / "__init__.py"
    code, count = re.subn(r'^__version__ = ".*"$', f'__version__ = "{version}"', init.read_text(encoding="utf-8"),
                          flags=re.M)
    if count != 1:
        raise Refused(f"no __version__ line in {init}")
    path.write_text(re.sub(r"^## \[Unreleased\][^\n]*\n", f"## [Unreleased]\n\n## [{version}] - {date}\n", text,
                           count=1, flags=re.M), encoding="utf-8")
    init.write_text(code, encoding="utf-8")


# feed -------------------------------------------------------------------

def read_feed() -> str:
    return FEED.read_text(encoding="utf-8") if FEED.exists() else HEAD + TAIL


def check(version: str) -> None:
    """Refuse a version that is not higher than every release in the feed."""
    items = updater.parse_feed(read_feed().encode("utf-8"))
    if items:
        newest = updater.newest_item(items).version
        if not is_newer(version, newest):
            raise Refused(f"{version} is not higher than {newest}, the newest item in appcast.xml")


def item_xml(item: FeedItem, date: str) -> str:
    minimum = ""
    if item.minimum_macos:
        minimum = f"      <sparkle:minimumSystemVersion>{item.minimum_macos}</sparkle:minimumSystemVersion>\n"
    return (f"    <item>\n"
            f"      <title>Version {item.version}</title>\n"
            f"      <pubDate>{date}</pubDate>\n"
            f"      <sparkle:version>{item.version}</sparkle:version>\n{minimum}"
            f"      <description><![CDATA[\n{item.description}\n      ]]></description>\n"
            f"      <enclosure url={quoteattr(item.url)} length=\"{item.size}\" type=\"application/zip\"\n"
            f"                 mmc:sha256=\"{item.sha256}\"\n"
            f"                 mmc:ecdsaSignature=\"{item.signature}\"/>\n"
            f"    </item>\n")


def sign(payload: bytes, key: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="mmc-sign-") as tmp:
        data, sig = Path(tmp) / "payload", Path(tmp) / "payload.sig"
        data.write_bytes(payload)
        proc = subprocess.run([OPENSSL, "dgst", "-sha256", "-sign", str(key), "-out", str(sig), str(data)],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        if proc.returncode != 0 or not sig.is_file():
            raise Refused("openssl could not sign the release")
        return base64.b64encode(sig.read_bytes()).decode("ascii")


def checked_item(xml: str) -> FeedItem:
    """The one item in `xml`, with a signature the app accepts."""
    items = updater.parse_feed((HEAD + xml + TAIL).encode("utf-8"))
    if len(items) != 1:
        raise Refused(f"expected one feed item, found {len(items)}")
    updater.verify_item(items[0], PUBLIC_KEY)
    return items[0]


def write_item(version: str, zip_path: Path, url: str, minimum: str, changelog: Path, key: Path, out: Path) -> None:
    data = zip_path.read_bytes()
    unsigned = FeedItem(version, url, hashlib.sha256(data).hexdigest(), len(data),
                        section_html(section(changelog.read_text(encoding="utf-8"), version)), minimum)
    signed = dataclasses.replace(unsigned, signature=sign(unsigned.payload(), key))
    xml = item_xml(signed, formatdate(localtime=True))
    if checked_item(xml) != signed:
        raise Refused("the written feed item does not read back as it was signed")
    out.write_text(xml, encoding="utf-8")


def add(tag: str) -> None:
    if not tag.startswith("v"):
        raise Refused(f"expected the release tag, as v0.2.0, got {tag!r}")
    version = version_arg(tag[1:])
    branch = subprocess.run(["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=ROOT, capture_output=True,
                            text=True).stdout.strip()
    if branch != "main":
        raise Refused(f"appcast.xml is only updated on main, but this is {branch or 'a detached HEAD'}")
    path = Path(os.environ.get("MMC_DIST_DIR") or ROOT / "dist") / f"MoneyMoney-Cospend-{version}-appcast-item.xml"
    if not path.is_file():
        raise Refused(f"no {path}. release.sh writes it")
    xml = path.read_text(encoding="utf-8")
    item = checked_item(xml)
    if item.version != version:
        raise Refused(f"{path} is for version {item.version}, not {version}")
    feed = read_feed()
    updater.parse_feed(feed.encode("utf-8"))  # a broken feed stops here, before the "already listed" answer
    if xml in feed:
        print(f"appcast.xml already lists {version}; nothing to do.")
        return
    check(version)

    # The feed must not announce a zip that users cannot download yet.
    served = updater.fetch(item.url, item.size)
    if hashlib.sha256(served).hexdigest() != item.sha256:
        raise Refused(f"{item.url} serves another file than the signed item describes")

    # Before the first item, or before the end of an empty channel.
    new, count = re.subn(r"^[ \t]*(?:<item>|</channel>)", lambda m: xml + m.group(0), feed, count=1, flags=re.M)
    if count != 1 or updater.newest_item(updater.parse_feed(new.encode("utf-8"))) != item:
        raise Refused("found no place for the item in appcast.xml")
    fd, tmp = tempfile.mkstemp(prefix=".appcast-", dir=str(ROOT))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new)
        os.chmod(tmp, 0o644)  # mkstemp creates it as 600
        os.replace(tmp, FEED)
    except BaseException:
        os.unlink(tmp)
        raise
    print(f"appcast.xml now lists {version} first. Installed apps see it once this is pushed:\n\n"
          f"  git add appcast.xml && git commit -m 'chore: add {version} to the update feed'\n"
          f"  git push origin main")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("add").add_argument("tag")
    sub.add_parser("check").add_argument("version")
    cmd = sub.add_parser("stamp")
    cmd.add_argument("root", type=Path)
    cmd.add_argument("version")
    cmd.add_argument("date")
    cmd = sub.add_parser("notes")
    cmd.add_argument("changelog", type=Path)
    cmd.add_argument("version")
    cmd = sub.add_parser("item")
    cmd.add_argument("version")
    for name in ("--zip", "--changelog", "--key", "--out"):
        cmd.add_argument(name, type=Path, required=True)
    cmd.add_argument("--url", required=True)
    cmd.add_argument("--minimum-macos", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "add":
            add(args.tag)
        elif args.command == "check":
            check(version_arg(args.version))
        elif args.command == "stamp":
            stamp(args.root, version_arg(args.version), args.date)
        elif args.command == "notes":
            print(section(args.changelog.read_text(encoding="utf-8"), args.version))
        else:
            write_item(version_arg(args.version), args.zip, args.url, args.minimum_macos, args.changelog, args.key,
                       args.out)
    except (Refused, UpdateError, OSError, UnicodeDecodeError) as exc:
        print(f"appcast.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
