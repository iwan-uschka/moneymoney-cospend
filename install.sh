#!/bin/sh
# Installs moneymoney-cospend for the current user. Safe to run again: it
# replaces the extension and the app, and keeps an existing config file.
#
# Targets (each can be overridden with an environment variable):
#   MMC_EXTENSIONS_DIR  MoneyMoney's Extensions folder
#   MMC_APP_DIR         where the app goes (default ~/Applications)
#   MONEYMONEY_COSPEND_CONFIG  config file (default ~/.config/moneymoney-cospend/config.ini)
#   MMC_SKIP_LSREGISTER=1      do not register the app with Launch Services
#   MMC_LSREGISTER             path of the lsregister tool (default: the system one)
set -eu

root=$(cd "$(dirname "$0")" && pwd)
ext_dir="${MMC_EXTENSIONS_DIR:-$HOME/Library/Containers/com.moneymoney-app.retail/Data/Library/Application Support/MoneyMoney/Extensions}"
app_dir="${MMC_APP_DIR:-$HOME/Applications}"
app_name="MoneyMoney Cospend.app"

if [ ! -d "$ext_dir" ]; then
  echo "install.sh: MoneyMoney's Extensions folder does not exist:" >&2
  echo "  $ext_dir" >&2
  echo "Install MoneyMoney and start it once, then run install.sh again." >&2
  exit 1
fi

echo "1/3 Copying the export extension to MoneyMoney"
cp "$root/exporter/MoneyMoney-Cospend.lua" "$ext_dir/MoneyMoney-Cospend.lua"

echo "2/3 Building and installing the helper app"
build_dir=$(mktemp -d -t moneymoney-cospend-build)
trap 'rm -rf "$build_dir"' EXIT
MMC_SKIP_LSREGISTER=1 sh "$root/scripts/build-app.sh" "$build_dir" >/dev/null  # registered below, after the copy
mkdir -p "$app_dir"
# Copy next to the old app first, so a failed copy leaves the installed app in place.
rm -rf "$app_dir/.$app_name.new"
cp -R "$build_dir/$app_name" "$app_dir/.$app_name.new"
rm -rf "$app_dir/$app_name"
mv "$app_dir/.$app_name.new" "$app_dir/$app_name"
lsregister=${MMC_LSREGISTER:-/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister}
if [ "${MMC_SKIP_LSREGISTER:-}" != "1" ] && [ -x "$lsregister" ]; then
  "$lsregister" -f "$app_dir/$app_name" || true
fi

echo "3/3 Creating the config file"
sh "$root/bin/moneymoney-cospend" init

echo
echo "Done. Next: open \"$app_dir/$app_name\" to run the setup window,"
echo "or fill in share_link and payer in the config file above and run:"
echo "  sh '$root/bin/moneymoney-cospend' set-password"
echo "then check the setup with: sh '$root/bin/moneymoney-cospend' members"
