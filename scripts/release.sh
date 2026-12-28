#!/bin/sh
# Cuts a release: runs the checks and tests, builds the zip, signs its item for
# the update feed, then stamps CHANGELOG.md and __version__, commits and tags.
# It works on a copy of the last commit and touches the repo only at the end,
# so a failed release leaves the repo as it was.
#
# Usage:
#   sh scripts/release.sh init-key      create the signing key (once, for all releases)
#   sh scripts/release.sh [--dry-run] [--allow-branch] <x.y.z>
#     --dry-run       build into dist/ and commit and tag nothing
#     --allow-branch  allow a branch other than main (only together with --dry-run)
#
# Environment:
#   MMC_RELEASE_KEY       private key (default ~/.config/moneymoney-cospend/release-key.pem)
#   MMC_RELEASE_BASE_URL  where the zips are downloaded from (default: this repo's GitHub releases)
#   MMC_RELEASE_TEST_CMD  the test command (default: /usr/bin/python3 -m unittest discover -s tests)
#   MMC_DIST_DIR          output folder (default ./dist)
# It pushes and publishes nothing. It prints those commands at the end.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
key="${MMC_RELEASE_KEY:-$HOME/.config/moneymoney-cospend/release-key.pem}"
pub="$root/assets/update-public-key.pem"
openssl=/usr/bin/openssl
python=/usr/bin/python3
base_url="${MMC_RELEASE_BASE_URL:-https://github.com/iwan-uschka/moneymoney-cospend/releases/download}"
base_url=${base_url%/}
test_cmd="${MMC_RELEASE_TEST_CMD:-/usr/bin/python3 -m unittest discover -s tests}"
dist="${MMC_DIST_DIR:-$root/dist}"

die() { echo "release.sh: $*" >&2; exit 1; }
note() { echo "release.sh: $*" >&2; }

init_key() {
  [ -e "$key" ] && die "a release key already exists at $key. Keep it: apps that are installed accept only releases signed with it."
  dir=$(dirname "$key")
  mkdir -p "$dir" && chmod 700 "$dir" || die "cannot create $dir"
  (umask 077 && "$openssl" ecparam -name prime256v1 -genkey -noout -out "$key") >/dev/null 2>&1 \
    || { rm -f "$key"; die "openssl could not create the key"; }
  chmod 600 "$key"
  mkdir -p "$(dirname "$pub")"
  "$openssl" ec -in "$key" -pubout -out "$pub" >/dev/null 2>&1 || die "openssl could not write the public key"
  echo "Created the private signing key $key (mode 600)."
  echo "Back it up somewhere safe. Never commit, share or upload it."
  echo "Wrote the public key $pub. Commit it: builds bundle it, and the updater checks releases with it."
}

if [ "${1:-}" = "init-key" ]; then
  init_key
  exit 0
fi

dry_run=0 allow_branch=0 version=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=1 ;;
    --allow-branch) allow_branch=1 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    -*) die "unknown option $arg (see --help)" ;;
    *) [ -z "$version" ] || die "give one version, got $version and $arg"; version=$arg ;;
  esac
done
[ -n "$version" ] || die "which version? Usage: sh scripts/release.sh [--dry-run] <x.y.z>"
[ "$allow_branch" = 1 ] && [ "$dry_run" = 0 ] && die "--allow-branch works only with --dry-run: releases come from main"

cd "$root"
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "$root is not a git repository"
tag="v$version"
base="MoneyMoney-Cospend-$version"

# Preconditions ---------------------------------------------------------
# `check` also refuses a version that is not x.y.z, before it is used in any path.
"$python" scripts/appcast.py check "$version" || die "$version cannot be released"
if [ -n "$(git status --porcelain)" ]; then
  [ "$dry_run" = 1 ] || die "the working tree has uncommitted changes. Commit or stash them first."
  note "warning: uncommitted changes are not in this dry run, which builds the last commit"
fi
branch=$(git symbolic-ref --short -q HEAD || echo "a detached HEAD")
if [ "$branch" != "main" ] && [ "$allow_branch" = 0 ]; then
  die "releases come from main, but this is $branch. (A dry run elsewhere: --dry-run --allow-branch)"
fi
if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
  die "$tag already exists. A published version is never replaced: choose a higher one."
fi
prev=$(git describe --tags --abbrev=0 --match 'v[0-9]*' 2>/dev/null || true)
if [ -n "$prev" ] && [ "$(printf '%s\n%s\n' "${prev#v}" "$version" | sort -V | tail -n 1)" != "$version" ]; then
  die "$version is lower than the last release $prev"
fi

lua=exporter/MoneyMoney-Cospend.lua
lua_version() { sed -n 's/^[[:space:]]*version[[:space:]]*=[[:space:]]*\([0-9][0-9.]*\).*/\1/p' | head -n 1; }
if [ -n "$prev" ] && ! git diff --quiet "$prev" HEAD -- "$lua"; then
  old_lua=$(git show "$prev:$lua" 2>/dev/null | lua_version)
  new_lua=$(git show "HEAD:$lua" 2>/dev/null | lua_version)
  if [ -n "$old_lua" ] && ! awk -v a="$new_lua" -v b="$old_lua" 'BEGIN { exit !(a + 0 > b + 0) }'; then
    die "$lua changed since $prev, but its version ($new_lua) is not higher than $old_lua. Raise it, or installed apps keep the old extension."
  fi
fi

sign=1
if [ ! -f "$key" ]; then
  [ "$dry_run" = 1 ] || die "no signing key at $key. Restore your backup. Only if there never was one, run: sh scripts/release.sh init-key"
  note "warning: no signing key at $key, so this dry run writes no feed item"
  sign=0
fi
if [ "$sign" = 1 ]; then
  mode=$(stat -f %Lp "$key")
  case "$mode" in 600|400) ;; *) die "$key is readable by others (mode $mode). Run: chmod 600 '$key'" ;; esac
  [ -f "$pub" ] || die "no $pub. Write it from your key: openssl ec -in '$key' -pubout -out '$pub', then commit it."
  "$openssl" ec -in "$key" -pubout 2>/dev/null | cmp -s - "$pub" \
    || die "$pub does not belong to $key. Apps built from this repo could not check this release."
fi

work=$(mktemp -d -t moneymoney-cospend-release)
start=$(git rev-parse HEAD)
changed=0
finish() {
  status=$?
  trap - EXIT
  if [ "$status" -ne 0 ] && [ "$changed" = 1 ]; then
    git tag -d "$tag" >/dev/null 2>&1 || true
    git reset -q "$start" || true
    cp "$work/before/CHANGELOG.md" CHANGELOG.md
    cp "$work/before/__init__.py" src/moneymoney_cospend/__init__.py
    rm -f "$dist/$base.zip" "$dist/$base.zip.sha256" "$dist/$base-appcast-item.xml" "$dist/$base-notes.md"
    note "undone: no release commit, no tag, and CHANGELOG.md and __version__ are as before"
  fi
  rm -rf "$work"
  exit "$status"
}
trap finish EXIT
trap 'exit 130' HUP INT TERM

# The release is built from the committed files only, stamped in the copy.
mkdir "$work/tree" "$work/before" "$work/dist"
git archive HEAD > "$work/tree.tar" || die "cannot export the last commit"
tar -x -f "$work/tree.tar" -C "$work/tree" || die "cannot unpack the exported commit"
"$python" scripts/appcast.py stamp "$work/tree" "$version" "$(date +%Y-%m-%d)" || die "nothing was released"

echo "Running the tests: $test_cmd"
if ! sh -c "$test_cmd" > "$work/tests.log" 2>&1; then
  tail -n 25 "$work/tests.log" >&2
  die "the tests failed, nothing was released"
fi

# Build -----------------------------------------------------------------
MMC_DIST_DIR="$work/dist" MMC_SKIP_DMG=1 sh "$work/tree/scripts/package.sh" > "$work/build.log" 2>&1 \
  || { cat "$work/build.log" >&2; die "the build failed, nothing was released"; }
zip="$work/dist/$base.zip"
[ -f "$zip" ] || die "package.sh did not build $base.zip"

ditto -x -k "$zip" "$work/unzipped" || die "cannot unpack $zip"
contents="$work/unzipped/MoneyMoney Cospend.app/Contents"
pb=/usr/libexec/PlistBuddy
[ "$($pb -c 'Print :CFBundleShortVersionString' "$contents/Info.plist" 2>/dev/null)" = "$version" ] \
  || die "the built app does not report version $version"
if ! cmp -s "$contents/Resources/update-public-key.pem" "$pub"; then
  [ "$dry_run" = 1 ] || die "the built app does not contain $pub, so it could never update itself"
  note "warning: this build does not contain $pub, so it could not update itself"
fi
min_macos=$($pb -c 'Print :LSMinimumSystemVersion' "$contents/Info.plist" 2>/dev/null || true)

(cd "$work/dist" && shasum -a 256 "$base.zip" > "$base.zip.sha256")
"$python" scripts/appcast.py notes "$work/tree/CHANGELOG.md" "$version" > "$work/dist/$base-notes.md"
if [ "$sign" = 1 ]; then
  "$python" scripts/appcast.py item "$version" --zip "$zip" --url "$base_url/$tag/$base.zip" \
    --minimum-macos "$min_macos" --changelog "$work/tree/CHANGELOG.md" --key "$key" \
    --out "$work/dist/$base-appcast-item.xml" || die "cannot write the feed item, nothing was released"
fi

mkdir -p "$dist"
if [ "$dry_run" = 1 ]; then
  rm -f "$dist/$base-appcast-item.xml"  # an unsigned dry run must not leave an older item
  cp "$work/dist/"* "$dist/"
  echo "Dry run: wrote $base.zip and its files to $dist. Nothing was committed or tagged."
  exit 0
fi

# Commit and tag ----------------------------------------------------------
[ "$(git rev-parse HEAD)" = "$start" ] && [ -z "$(git status --porcelain)" ] \
  || die "the repo changed while the release was built, nothing was released"
cp CHANGELOG.md src/moneymoney_cospend/__init__.py "$work/before/"
changed=1
cp "$work/dist/"* "$dist/"
cp "$work/tree/CHANGELOG.md" CHANGELOG.md
cp "$work/tree/src/moneymoney_cospend/__init__.py" src/moneymoney_cospend/__init__.py
git add CHANGELOG.md src/moneymoney_cospend/__init__.py
git commit -q -m "chore: release $version" || die "git commit failed"
git tag -a "$tag" -m "MoneyMoney Cospend $version" || die "git tag failed"
changed=0

cat <<NEXT
Released $version locally (commit and tag $tag). SHA-256: $(cut -d' ' -f1 "$dist/$base.zip.sha256")

Next, from $root:

  1. Push the release commit and its tag:

     git push origin main && git push origin $tag

  2. Create the GitHub release:

     gh release create $tag '$dist/$base.zip' '$dist/$base.zip.sha256' --verify-tag --title 'MoneyMoney Cospend $version' --notes-file '$dist/$base-notes.md'

  3. Add it to the update feed, then run the git commands this prints:

     $python scripts/appcast.py add $tag
NEXT
