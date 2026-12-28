#!/bin/sh
# Builds "MoneyMoney Cospend.app", a small AppleScript applet that passes
# opened or dropped files to the bundled moneymoney-cospend CLI.
#
# Usage: scripts/build-app.sh [--log-handoff] [output-dir]
#   --log-handoff  the app always logs the first bytes of every received file
#   output-dir     where to put the app (default: ./build)
# Needs only tools that ship with macOS: osacompile, PlistBuddy, codesign.
# Uses assets/AppIcon.icns as the app icon if that file exists (MMC_APP_ICON
# overrides the path; a set but missing MMC_APP_ICON fails the build).
# Bundles assets/update-public-key.pem, the key the updater checks release
# feeds with (MMC_UPDATE_KEY overrides the path). Without it the app works but
# its updater is switched off.
# Registers the built app with Launch Services (lsregister -f) unless
# MMC_SKIP_LSREGISTER=1; MMC_LSREGISTER overrides the lsregister path.
set -eu

BUNDLE_ID="com.creativytool.moneymoney-cospend"
EXPORT_UTI="$BUNDLE_ID.export"  # files ending in .mmcospend
APP_NAME="MoneyMoney Cospend"
root=$(cd "$(dirname "$0")/.." && pwd)

extra=""
case "${1:-}" in
  --log-handoff) extra=" --log-handoff"; shift ;;
  -*) echo "build-app.sh: unknown option: $1" >&2; exit 2 ;;
esac
out_dir="${1:-$root/build}"
app="$out_dir/$APP_NAME.app"

command -v osacompile >/dev/null 2>&1 || { echo "build-app.sh: osacompile not found; this needs macOS." >&2; exit 1; }
mkdir -p "$out_dir"
rm -rf "$app"

script=$(mktemp -t moneymoney-cospend-applet)
trap 'rm -f "$script"' EXIT
cat > "$script" <<APPLESCRIPT
-- MoneyMoney opens the exported file with this app. "open" receives it;
-- "run" means the app was started without a file and starts the setup.
on open theItems
	set args to ""
	repeat with anItem in theItems
		set args to args & " " & quoted form of POSIX path of anItem
	end repeat
	runHelper("open", args)
end open

on run
	runHelper("run", "")
end run

on runHelper(eventName, args)
	set launcher to quoted form of (POSIX path of (path to me) & "Contents/Resources/moneymoney-cospend")
	try
		set output to do shell script launcher & " handle --event " & eventName & "$extra" & args
	on error errMsg
		display dialog "MoneyMoney Cospend could not run:" & return & return & errMsg buttons {"OK"} default button "OK" with icon caution
		return
	end try
	-- The app posts the notifications itself, so macOS shows them with this app's icon.
	repeat with request in notificationsFrom(output)
		display notification (item 2 of request) with title (item 1 of request)
	end repeat
end runHelper

-- The helper prints one line per notification: MMC-NOTIFY, tab, 1 or 0 (error),
-- tab, title, tab, message. Returns a list of {title, message}. Output that has
-- no such line becomes one notification with the raw text, so nothing is lost.
on notificationsFrom(output)
	set found to {}
	if output is "" then return found
	set savedDelimiters to AppleScript's text item delimiters
	set AppleScript's text item delimiters to tab
	repeat with aLine in paragraphs of output
		set parts to text items of (aLine as text)
		if (count of parts) is 4 and item 1 of parts is "MMC-NOTIFY" then
			set end of found to {item 3 of parts, item 4 of parts}
		end if
	end repeat
	set AppleScript's text item delimiters to savedDelimiters
	if found is {} then
		set raw to output
		if (length of raw) > 230 then set raw to (text 1 thru 229 of raw) & "..."
		set end of found to {"MoneyMoney Cospend", raw}
	end if
	return found
end notificationsFrom
APPLESCRIPT

osacompile -o "$app" "$script"

resources="$app/Contents/Resources"
cp "$root/bin/moneymoney-cospend" "$resources/moneymoney-cospend"
chmod 755 "$resources/moneymoney-cospend"
mkdir -p "$resources/python"
cp -R "$root/src/moneymoney_cospend" "$resources/python/"
# The setup flow installs this copy into MoneyMoney's Extensions folder.
cp "$root/exporter/MoneyMoney-Cospend.lua" "$resources/MoneyMoney-Cospend.lua"
find "$resources/python" -name '__pycache__' -type d -prune -exec rm -rf {} +
update_key="${MMC_UPDATE_KEY:-$root/assets/update-public-key.pem}"
if [ -n "${MMC_UPDATE_KEY:-}" ] && [ ! -f "$update_key" ]; then
  echo "build-app.sh: MMC_UPDATE_KEY points to a missing file: $update_key" >&2
  exit 1
fi
if [ -f "$update_key" ]; then
  cp "$update_key" "$resources/update-public-key.pem"
else
  echo "build-app.sh: note: no $update_key, so this build has the updater switched off." >&2
fi

plist="$app/Contents/Info.plist"
pb=/usr/libexec/PlistBuddy

icon="${MMC_APP_ICON:-$root/assets/AppIcon.icns}"
if [ -n "${MMC_APP_ICON:-}" ] && [ ! -f "$icon" ]; then
  echo "build-app.sh: MMC_APP_ICON points to a missing file: $icon" >&2
  exit 1
fi
if [ -f "$icon" ]; then
  cp "$icon" "$resources/AppIcon.icns"
  # CFBundleIconName (the asset catalog icon) wins over CFBundleIconFile, so drop it.
  $pb -c "Delete :CFBundleIconName" "$plist" 2>/dev/null || true
  $pb -c "Set :CFBundleIconFile AppIcon" "$plist" 2>/dev/null || $pb -c "Add :CFBundleIconFile string AppIcon" "$plist"
fi
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$root/src/moneymoney_cospend/__init__.py")
if [ -z "$version" ]; then
  echo "build-app.sh: could not read __version__ from src/moneymoney_cospend/__init__.py" >&2
  exit 1
fi
$pb -c "Set :CFBundleIdentifier $BUNDLE_ID" "$plist" 2>/dev/null || $pb -c "Add :CFBundleIdentifier string $BUNDLE_ID" "$plist"
$pb -c "Set :CFBundleName $APP_NAME" "$plist" 2>/dev/null || $pb -c "Add :CFBundleName string $APP_NAME" "$plist"
$pb -c "Delete :CFBundleShortVersionString" "$plist" 2>/dev/null || true
$pb -c "Add :CFBundleShortVersionString string $version" "$plist"
# No Dock icon: the app only shows notifications.
$pb -c "Delete :LSUIElement" "$plist" 2>/dev/null || true
$pb -c "Add :LSUIElement bool true" "$plist"
# The exporter writes JSON into a file ending in .mmcospend. The app declares
# that type and owns it, so MoneyMoney's temp file opens here, not in the
# default JSON editor.
$pb -c "Delete :UTExportedTypeDeclarations" "$plist" 2>/dev/null || true
$pb -c "Add :UTExportedTypeDeclarations array" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0 dict" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeIdentifier string $EXPORT_UTI" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeDescription string MoneyMoney Cospend export" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeConformsTo array" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeConformsTo:0 string public.json" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeConformsTo:1 string public.data" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeTagSpecification dict" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeTagSpecification:public.filename-extension array" "$plist"
$pb -c "Add :UTExportedTypeDeclarations:0:UTTypeTagSpecification:public.filename-extension:0 string mmcospend" "$plist"
# Document types: 0 is the export type (Owner), 1 accepts any other file
# dropped on the app (Alternate, so it never becomes the default for JSON).
$pb -c "Delete :CFBundleDocumentTypes" "$plist" 2>/dev/null || true
$pb -c "Add :CFBundleDocumentTypes array" "$plist"
$pb -c "Add :CFBundleDocumentTypes:0 dict" "$plist"
$pb -c "Add :CFBundleDocumentTypes:0:CFBundleTypeName string MoneyMoney Cospend export" "$plist"
$pb -c "Add :CFBundleDocumentTypes:0:CFBundleTypeRole string Viewer" "$plist"
$pb -c "Add :CFBundleDocumentTypes:0:LSHandlerRank string Owner" "$plist"
$pb -c "Add :CFBundleDocumentTypes:0:LSItemContentTypes array" "$plist"
$pb -c "Add :CFBundleDocumentTypes:0:LSItemContentTypes:0 string $EXPORT_UTI" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1 dict" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:CFBundleTypeName string Transactions" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:CFBundleTypeRole string Viewer" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:LSHandlerRank string Alternate" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:LSItemContentTypes array" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:LSItemContentTypes:0 string public.json" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:LSItemContentTypes:1 string public.data" "$plist"
$pb -c "Add :CFBundleDocumentTypes:1:LSItemContentTypes:2 string public.item" "$plist"

# Editing Info.plist breaks the applet's signature; sign it again ad hoc.
if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "$app" >/dev/null 2>&1 || echo "build-app.sh: warning: ad hoc signing failed" >&2
fi

# Tell Launch Services about the (new) document types. A failure only means
# macOS learns about them later, so it never fails the build.
lsregister="${MMC_LSREGISTER:-/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister}"
if [ "${MMC_SKIP_LSREGISTER:-}" != "1" ]; then
  if [ ! -x "$lsregister" ]; then
    echo "build-app.sh: note: lsregister not found, the app is registered when it is first opened." >&2
  elif ! "$lsregister" -f "$app" >/dev/null 2>&1; then
    echo "build-app.sh: note: lsregister failed, the app is registered when it is first opened." >&2
  fi
fi

echo "Built $app ($BUNDLE_ID)"
cat <<HINT

To use this build (keep only one app with this bundle id, so macOS cannot pick a stale one):
  1. Quit MoneyMoney.
  2. rm -rf ~/Applications/"$APP_NAME.app" && ditto "$app" ~/Applications/"$APP_NAME.app"
  3. Delete this build and any unzipped copy from dist/: rm -rf "$app"
  4. "$lsregister" -f ~/Applications/"$APP_NAME.app"
  5. Open ~/Applications/"$APP_NAME.app" once (setup, extension update), then start MoneyMoney.
HINT
