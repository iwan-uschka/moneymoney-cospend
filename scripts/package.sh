#!/bin/sh
# Builds the app and packs it for sharing: dist/MoneyMoney-Cospend-<version>.zip,
# plus a .dmg when hdiutil works. The app is ad hoc signed only, not notarized.
#
# Environment: MMC_DIST_DIR (default ./dist), MMC_SKIP_DMG=1 to build the zip only.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
dist="${MMC_DIST_DIR:-$root/dist}"
app_name="MoneyMoney Cospend.app"
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$root/src/moneymoney_cospend/__init__.py")
if [ -z "$version" ]; then
  echo "package.sh: could not read __version__ from src/moneymoney_cospend/__init__.py" >&2
  exit 2
fi
base="MoneyMoney-Cospend-$version"

work=$(mktemp -d -t moneymoney-cospend-package)
trap 'rm -rf "$work"' EXIT
MMC_SKIP_LSREGISTER=1 sh "$root/scripts/build-app.sh" "$work/app" >/dev/null  # temp copy, removed by the EXIT trap
mkdir -p "$dist"

zip="$dist/$base.zip"
rm -f "$zip"
ditto -c -k --keepParent "$work/app/$app_name" "$zip"
echo "Built $zip"

if [ "${MMC_SKIP_DMG:-}" = "1" ]; then
  exit 0
fi
if ! command -v hdiutil >/dev/null 2>&1; then
  echo "package.sh: hdiutil not found, built the zip only." >&2
  exit 0
fi
dmg="$dist/$base.dmg"
rm -f "$dmg"
mkdir -p "$work/dmg"
cp -R "$work/app/$app_name" "$work/dmg/"
ln -s /Applications "$work/dmg/Applications"
if hdiutil create -quiet -volname "MoneyMoney Cospend" -srcfolder "$work/dmg" -format UDZO -ov "$dmg" >/dev/null; then
  echo "Built $dmg"
else
  rm -f "$dmg"
  echo "package.sh: hdiutil failed, built the zip only." >&2
fi
