# moneymoney-cospend

Sends transactions selected in the MoneyMoney banking app (macOS) to a Nextcloud Cospend project,
one bill per transaction. User-facing docs are in `README.md`; this file is for working on the code.

## Layout

```
exporter/MoneyMoney-Cospend.lua   MoneyMoney export extension, writes the JSON export
src/moneymoney_cospend/           Python package, standard library only
  cli.py         subcommands push, setup, set-password, init, members, handle
  config.py      INI settings, share link parsing, template, update_ini/save_settings
  keychain.py    share link password in the login keychain through the `security` tool
  wizard.py      the setup steps for the single setup window (all decisions)
  window.py      starts wizard.js, JSON-lines protocol to it
  wizard.js      the setup window (JXA, Cocoa), shows what wizard.py sends
  setupflow.py   fallback: the same setup as separate dialogs
  dialogs.py     thin osascript wrapper: text field, multi-line text area (JXA), list, message
  extension.py   installs the bundled Lua into MoneyMoney's Extensions folder
  exportfile.py  reads the exporter's JSON (Decimal amounts, invalid rows collected)
  mapping.py     transaction -> bill payload, payer and member resolution
  cospend.py     HTTP client for Cospend's public OCS API, secret masking
  push.py        skip rules, dedup, per-row create + record
  state.py       sent-state file, atomic writes
  handoff.py     log file and the notification lines the applet posts
  updater.py     update check (signed feed), download, checks, starts the helper
  update_helper.sh  detached: waits for the app to quit, swaps the apps, rolls back
  updateflow.py  the update screens in the setup window
bin/moneymoney-cospend            launcher: finds Python 3.9+, runs the package
scripts/build-app.sh              builds "MoneyMoney Cospend.app" with osacompile, bundles the Lua,
                                  uses assets/AppIcon.icns as icon if it exists (MMC_APP_ICON)
                                  and assets/update-public-key.pem as update key (MMC_UPDATE_KEY)
scripts/package.sh                build-app.sh + zip (ditto) + dmg (hdiutil) into dist/
scripts/release.sh                release: checks, tests, package.sh, signed feed item, commit, tag
scripts/appcast.py                writes the feed items; `add` puts one into appcast.xml
appcast.xml                       the update feed; installed apps read it from GitHub's main branch
CHANGELOG.md                      changes per release, the source of the "What's new" texts
install.sh                        developer install: copies extension, installs app, runs init
tests/                            unittest suite and the fakes (see "Tests")
```

## How the app works

- The exporter writes JSON into a file ending in `.mmcospend`. `build-app.sh` declares that
  extension as type `com.creativytool.moneymoney-cospend.export` (conforms to `public.json`) and
  claims it with `LSHandlerRank Owner`; a second document type takes any other file as
  `Alternate`. It then runs `lsregister -f` on the built app (`MMC_LSREGISTER` overrides the path,
  `MMC_SKIP_LSREGISTER=1` skips it, a failure only prints a note). `package.sh` and `install.sh`
  skip it for their temporary builds. It ends by printing the commands that move the build to
  `~/Applications` and register that copy. `push` and `handle` accept any file name.
- The applet's `on run` (double-click) calls `handle --event run`, which starts the setup.
  `on open` (MoneyMoney's export, or a dropped file) calls `handle --event open <files>`.
- Notifications. macOS shows a notification with the icon of the process that posts it, so
  Python never posts one (a child `osascript` would show the script icon). `handoff.notify` logs
  `notification: ...` and prints one line per notification on stdout:
  `MMC-NOTIFY<TAB><1 error|0><TAB><title><TAB><message>`, tabs and line breaks turned into
  spaces, title cut to 60 and message to 230 characters with `…`. `handle` prints nothing else on
  stdout and exits 0. The applet's `runHelper` keeps the `do shell script` output and runs
  `display notification` for each line that `notificationsFrom` parses. Output that has no such
  line becomes one raw notification (cut to 229 characters plus `...`), empty output none. A
  failing `do shell script` still shows the error dialog. Nothing else in the code posts a
  notification; `dialogs.py` and `window.py` are the only `osascript` callers.
- The setup runs in one window (`cli._setup`). `wizard.run_wizard` holds the steps: 1 extension
  install, 2 share link, 3 password, 4 connection test and member pick, 5 done. Work (install,
  connection test, save) shows a busy screen with a spinner first. If the window cannot start,
  reports an error, or exits before anything is saved, `cli._setup` logs
  `setup window failed, using separate dialogs: ...` and runs `setupflow.run_setup` instead.
  If it exits after saving, the setup counts as done. The window's close button means Cancel
  at any step (nothing written, no fallback to dialogs), unless the settings are already saved.
- Window protocol (`window.py` and `wizard.js`). Python runs
  `osascript -l JavaScript wizard.js [--check]`, writes one JSON command per line to its stdin
  and reads one JSON event per line from its stdout. The window process has its own event loop
  and reads stdin with `readInBackgroundAndNotify`, so it keeps drawing while Python works.
  - Commands: `{"cmd":"show","step","total","title","text","input":"none|area|secure|popup",
    "value","items","buttons":[{"id","label"}],"cancel","error","busy"}` replaces the content
    (the last button is the default; no buttons and `cancel` false means a busy screen;
    `step` 0 hides "Step N of T" and shows only `title`, used by the update screens);
    `{"cmd":"status","text"}` replaces the busy screen's text without a new screen (download
    progress) and is answered with `shown`; `{"cmd":"quit"}`.
  - Commands only with `--check`: `{"cmd":"click","id","value"}` presses a button directly;
    `{"cmd":"mouse","id","value"}` posts a real mouse down and up on the button (id `@close` is
    the window's close button); `{"cmd":"key","key":"return|escape"}` posts a real key press.
    `mouse` and `key` go through the window's event loop like a user's input.
  - Events: `ready` once at start, `shown` after each `show`, `button` with `id` and the input's
    `value` (empty for cancel), `error` with `message` (bad command or a drawing failure),
    `closed` when the user clicks the close button (the process then exits), `bye` before exit.
    Return presses the last button, Escape presses Cancel. After a click the window disables its
    buttons until the next `show`.
  - Python waits up to 20 seconds for `ready` and 10 seconds for each `shown`, without limit for
    a button. It logs and skips malformed lines and button ids the screen does not have. An
    `error` event, a timeout or the process exiting raises `WindowError`/`WindowClosed`; a
    `closed` event raises `WindowDismissed`, which `run_wizard` turns into Cancel.
  - The event loop passes `-1` as the event mask. `$.NSEventMaskAny` arrives from the JXA bridge
    as a string that matches no event, so the window drew its screens but never saw a click or
    a key press. `tests/test_window.py` clicks through real events to catch this.
  - The password travels only on the window's stdout. No command contains it (the secure field
    is never prefilled), and the logged stderr of a crashed window is redacted.
  - `--check` builds and draws every screen in a fully transparent window that lets the user's
    clicks pass through and never activates the app, so tests run the real Cocoa code without
    anything visible. Before `ready` it waits up to 3 seconds for the window server to report
    the window, because mouse events posted earlier land at the wrong place.
- Python drives the separate dialogs of the fallback; `dialogs.py` runs one `osascript -` per
  dialog, with the script on stdin, prompts and defaults as arguments and the answer on stdout.
  The hidden password field never gets a default, so a password is never an osascript argument.
  No value is pasted into script source.
- The share link field is a multi-line text area: an NSAlert with an NSTextView accessory view,
  run through `osascript -l JavaScript` (`dialogs.text_area_script`). It sets the accessory
  activation policy (no Dock icon) and calls `activateIgnoringOtherApps`. It prints `OK:<text>`
  or `CANCEL`; an osascript error -128 also counts as cancel. Any other result (osascript error,
  unexpected output) logs
  `text area failed, using a single-line field: ...` and falls back to `display dialog`.
  `config.normalize_share_link` removes all whitespace and invisible characters before
  `parse_share_link` validates the link.
- `setupflow.run_setup` (fallback) order: install extension, share link, password, connection test (GET
  project), payer from the active members, then save. It writes the Keychain item first and the
  INI second, so a Keychain failure leaves the INI untouched. Cancel at any step writes nothing.

## Updates

- Feed. `appcast.xml` on `main`, read from
  `https://raw.githubusercontent.com/iwan-uschka/moneymoney-cospend/main/appcast.xml`. It has one
  `<item>` per release: `sparkle:version`, `sparkle:minimumSystemVersion` when the app declares one
  (osacompile applets do not, so it is absent), the CHANGELOG section as HTML in `<description>`,
  and an `<enclosure>` with the zip's GitHub release URL, `length`, `mmc:sha256` and
  `mmc:ecdsaSignature`. The app has its own updater and does not use Sparkle. The feed only
  borrows Sparkle's element names. The signature is not `sparkle:edSignature`, because it is
  ECDSA P-256, not EdDSA (the system LibreSSL has no Ed25519).
- Signature. ECDSA P-256 over SHA-256 (DER, base64 in the feed), made and checked with the system
  `/usr/bin/openssl` (LibreSSL 3.3.6). It covers `FeedItem.payload()`, a JSON text of the bundle
  id and every value the updater uses: version, URL, SHA-256, size, minimum macOS version and
  description. A new value the updater reads must go into the payload, or anyone who can change
  the feed can change it. `title` and `pubDate` are unsigned, and the app ignores them.
  `updater.verify_signature` writes payload, signature and key path to a temp dir or argv, never
  their contents to argv, and requires `Verified OK`.
- Reading the feed. `parse_feed` refuses a document type declaration (entity expansion) and any
  malformed item. `verified_release` takes the item with the highest version and checks its
  signature. If that fails, the check fails; it never falls back to an older item. Before the
  signature check the versions only decide which item is checked. Nothing from the feed is shown,
  stored or downloaded before it.
- Keys. The private key lives at `~/.config/moneymoney-cospend/release-key.pem` (mode 600,
  `MMC_RELEASE_KEY` overrides it), never in the repo, never printed or uploaded. The public key
  `assets/update-public-key.pem` is committed and bundled into the app as
  `Contents/Resources/update-public-key.pem`. A build without it works with the updater off:
  `build-app.sh` prints a note, the log says so and "Check for updates" says "Updates are
  switched off in this build: it contains no update key."
- Network. HTTPS only, with `ssl.create_default_context()`; certificate checks are never
  switched off. A redirect to anything other than https fails. Limits: 15 s timeout, 1 MB feed,
  50 MB zip (Content-Length and a running count). Plain http works only with
  `MONEYMONEY_COSPEND_TEST_ALLOW_HTTP=1`, which is for the local test servers only.
- Check. At most once per 24 hours (`update-check.json` in the state folder records the attempt
  before fetching, so failures count too), only from the setup (`handle --event run` and the
  `setup` subcommand), never on the export path. `[updates] check_automatically = false` stops
  automatic checks. The background check starts with the setup; after step 1 `UpdateFlow.offer`
  waits up to 5 s for it and shows the update screen (Update now / Later) if a newer version
  exists. A failed background check shows nothing. "Check for updates" on the step 1 success
  screen checks at once and shows every result, errors too. Versions compare numerically, padded
  to 4 parts; equal or lower versions are never offered. A found update is cached, so the export
  notification can add "Update X available" without network access.
- Install, only after a click on "Update now". `Updater.preflight` refuses: an app not running
  from a `.app` bundle, a disk image or App Translocation path (`/Volumes/`, `AppTranslocation`),
  an unwritable or read-only folder, less free space than 4 times the zip plus 20 MB. An
  `update.lock` (pid and time, stale after 15 min or after 3 min with a dead pid) stops a second
  concurrent update. Python downloads the zip into a stage folder `.<app name>.update-*` next to
  the app (same file system), checks size and SHA-256 against the signed feed, unpacks it with
  `ditto` and checks bundle id and version in its `Info.plist`. It copies `update_helper.sh`
  into the stage folder, starts it detached and the setup ends with "Updating to version X."
- Helper. Waits up to 120 s until the app's pid and every process running from
  `<app>/Contents/MacOS/` have exited, moves the installed app into the stage folder, moves the
  new one into place and, if that fails, moves the old one back. Then `lsregister -f`, removes
  the stage folder and the lock, writes `ok <version>` or `failed: <reason>` to
  `update-result.txt` and opens the app. The next start notifies the result once. A rollback
  that fails names the folder that holds the old app. ENOSPC during download or unpacking
  becomes "Not enough free disk space for the update."
- macOS ties privacy grants (Full Disk Access, notification permission) to the app's code
  signature. The app is ad hoc signed, so every update has a new signature and macOS may ask
  again.

## Releases

```sh
sh scripts/release.sh --dry-run 0.2.0        # builds into dist/, commits and tags nothing
sh scripts/release.sh 0.2.0                  # from a clean main; prints the next commands
git push origin main && git push origin v0.2.0
gh release create v0.2.0 ...                 # the script prints the whole line
/usr/bin/python3 scripts/appcast.py add v0.2.0   # then commit and push appcast.xml
```

- Agents never run a real release, `init-key` or `appcast.py add` in this repo and never read the
  signing key. The tests do all of it in throwaway repos with their own keys.
- Write CHANGELOG entries under `[Unreleased]` with the change, one short sentence each, for users.
  The update window shows them. The release script sets `__version__`; do not raise it by hand.
- `release.sh` checks first: version is x.y.z and higher than the last tag and the newest feed
  item, clean tree (a dry run only warns), branch `main` (`--allow-branch` only with `--dry-run`),
  tag `v<version>` absent, exporter `version` raised if `exporter/MoneyMoney-Cospend.lua` changed
  since the previous tag, key mode 600 or 400, public key matches the private key, entries under
  `[Unreleased]`. Then the tests run (`MMC_RELEASE_TEST_CMD`).
- It exports the last commit into a temp folder (`git archive`), stamps `CHANGELOG.md` and
  `__version__` there and builds there, so uncommitted and git-ignored files never reach the zip.
  It checks the built app's version and update key, signs the item and reads it back with the
  app's own code.
- Only then it changes the repo: it writes `dist/MoneyMoney-Cospend-<version>.zip`,
  `.zip.sha256`, `-notes.md` and `-appcast-item.xml`, commits the two stamped files as
  `chore: release <version>` and creates the annotated tag `v<version>`. If the commit or the tag
  fails, it removes both, restores the two files and deletes its files from `dist/`. It never
  pushes. To drop a finished but unpushed release, delete the tag and the commit by hand.
- `appcast.py add` runs on `main` after the GitHub release exists. It checks the item's signature,
  downloads the zip from the URL in the item and compares size and SHA-256, inserts the item
  first in `appcast.xml` and prints the commit and push commands. The same item again changes
  nothing. Any refusal leaves `appcast.xml` as it was. Installed apps see the release once the
  commit is on `main` (GitHub's raw file host may cache the old feed for some minutes).
- Never edit an item by hand: every value in it that the app uses is signed.
- `init-key` creates the key pair once. It refuses to replace a key, because installed apps
  accept only releases signed with it.

## Keychain

- Service `moneymoney-cospend`, account `host[:port]/<first 16 hex of sha256(server + "\n" + token)>`,
  so the token itself is not in the item's attributes.
- Write: `security -i` with `add-generic-password -U ... -w mmc1:<utf-8 hex>` on stdin. The hex
  form needs no quoting and keeps the password off argv and out of `ps`. `security -i` can exit
  0 when the add failed, so `Keychain.set` reads the item back and raises `KeychainError` if it
  differs.
- Read: `find-generic-password -s -a -w`; exit 44 means not found. A value without the `mmc1:`
  prefix (an item added by hand) is used as it is.
- `password_in_keychain = true` in the INI says an item should exist. A missing item then raises
  an error that names `set-password`, unless the deprecated INI `link_password` is still there,
  which is used as a fallback. `load_config` warns about `link_password`; the setup and
  `set-password` remove it.
- Never print, log or put the password in an exception message. Tests assert this.

Manual real-Keychain smoke check (agents: do not run it, it writes to the user's login keychain):

```sh
cfg=$(mktemp -d)/config.ini
printf '[cospend]\nshare_link = https://nextcloud.example.com/index.php/apps/cospend/s/SmokeTest123\npayer = x\n' > "$cfg"
printf 'smoke pw\n' | sh bin/moneymoney-cospend --config "$cfg" set-password
security find-generic-password -s moneymoney-cospend -l moneymoney-cospend:nextcloud.example.com -w   # prints mmc1:...
printf '' | sh bin/moneymoney-cospend --config "$cfg" set-password                                 # removes it
```

## Extension install

- Target `~/Library/Containers/com.moneymoney-app.retail/Data/Library/Application Support/MoneyMoney/Extensions`
  (`MMC_EXTENSIONS_DIR` overrides it, `MMC_BUNDLED_EXTENSION` the source file). It copies only
  when the file is missing or the bundled `Exporter{version}` is newer. It never creates the
  folder.
- The folder is inside MoneyMoney's app container, which macOS privacy protection (TCC) guards.
  A denied access arrives as `PermissionError` (EPERM or EACCES). Use `os.stat` and `open` and
  map the errno; never `Path.exists()`/`is_dir()`. From Python 3.14 those return False for a
  denied stat, which once showed "folder does not exist" for a folder that existed. Python 3.9
  raises instead.
- Reasons: `missing`, `not_permitted`, `not_a_folder`, `other`. `ExtensionError.log_line()` writes
  reason, errno and path to the log. For `not_permitted` the dialog names Full Disk Access and
  offers "Show files" (`open -R` on the bundled Lua, `open` on the folder).

## Conventions

- Python 3.9 is the minimum, because that is what Apple's Command Line Tools ship. Keep
  `from __future__ import annotations`, no `match`, no runtime `X | Y` types, no `tomllib`.
- Standard library only, in code and in tests. Friends install nothing.
- Money is `Decimal` from parsing to the HTTP body (`encode_json` writes it as a JSON number).
  Never convert an amount to `float`.
- Never let the share link token or the link password reach output or the log. Route messages
  that can contain them through `cospend.mask`. Tests assert their absence.
- Exit codes (`errors.py`): 0 done or nothing to do, 1 some rows failed, 2 bad input, config or
  Keychain, 3 server unreachable or share link rejected. `handle` always exits 0 and reports by
  dialog, notification and log.
- The scripts are run with `sh` (`sh install.sh`, `sh bin/moneymoney-cospend`), so they work even
  without the executable bit.
- Bundle id `com.creativytool.moneymoney-cospend` appears in `__init__.py`, the Lua `Exporter{}`
  and `build-app.sh`. Change all three together. Raise the Lua `version` when the exporter
  changes, or installed copies are not updated.
- `dist/` and `build/` are build output and git-ignored.

## Tests

```sh
python3 -m unittest discover -s tests
```

Run with the oldest supported Python too: `/usr/bin/python3 -m unittest discover -s tests`.

- `support.TempEnv` puts config, state, log and the Extensions folder in a temp dir and puts
  fakes first on PATH: `security` (`fake_security.py`, item store in JSON, modes `locked`,
  `denied`, `readonly`), `osascript` (`fake_osascript.py`, scripted answers, fails when none are
  left, so no test opens a real dialog) and `open` (logs its arguments). Tests never touch the
  real Keychain or Finder. Started with `wizard.js`, the fake `osascript` plays the setup
  window from `FAKE_WIZARD_ACTIONS` (`support.FakeSecurity.script_window`); without actions it
  fails to start, which sends the older dialog tests through the fallback.
- `test_window.py` also runs the real `wizard.js` in `/usr/bin/osascript --check`, headless.
  `MMC_SKIP_REAL_WINDOW=1` skips it, for example on a Mac without a login session.
- HTTP tests hit only the local fake server in `tests/support.py`. Never a real Nextcloud.
- `test_lua_exporter.py` runs the exporter in a stand-alone `lua` or `luajit` with a fake
  MoneyMoney host and skips when neither is on PATH.
- Update tests (`test_updater.py`) serve the feed from local http and https servers in the test
  (self-signed certificate, which must be rejected) and generate keys only in temp dirs.
  `support.TempEnv` points `MONEYMONEY_COSPEND_UPDATE_KEY` at a missing file and
  `MONEYMONEY_COSPEND_UPDATE_URL` at a closed local port, so no other test checks for updates.
  The helper runs in temp dirs with fake `MMC_OPEN` and `MMC_LSREGISTER`.
- `test_release.py` runs `release.sh` and `appcast.py` in a temp git repo with its own keys. A
  local http server stands in for the GitHub release. Nothing contacts a real host or pushes.
- `test_scripts.py` runs `install.sh`, `build-app.sh` and `package.sh` with `HOME` and every
  target directory in a temp dir (`MMC_EXTENSIONS_DIR`, `MMC_APP_DIR`, `MMC_DIST_DIR`,
  `MONEYMONEY_COSPEND_CONFIG`, `MMC_SKIP_LSREGISTER=1`). It skips without `osacompile`. Never run
  `install.sh` against the real folders from an agent session. It loads the built applet with
  `load script` and calls `notificationsFrom` directly, so no notification appears.
- New failure-path tests carry a `breaks-if:` comment naming the source change it catches.

Path overrides for tests and debugging: `MONEYMONEY_COSPEND_CONFIG`, `MONEYMONEY_COSPEND_STATE`,
`MONEYMONEY_COSPEND_LOG`, `MONEYMONEY_COSPEND_PYTHON`, `MONEYMONEY_COSPEND_UPDATE_URL`,
`MONEYMONEY_COSPEND_UPDATE_KEY`, `MONEYMONEY_COSPEND_APP_PATH`, `MONEYMONEY_COSPEND_OPENSSL`,
`MMC_EXTENSIONS_DIR`, `MMC_BUNDLED_EXTENSION`, `MMC_DIST_DIR`, `MMC_SKIP_DMG=1`,
`MMC_SKIP_LSREGISTER=1`, `MMC_LSREGISTER`, `MMC_APP_ICON`, `MMC_UPDATE_KEY`,
`MMC_SKIP_REAL_WINDOW=1`; for the helper `MMC_OPEN`, `MMC_UPDATE_WAIT`. Test only, never set
otherwise: `MONEYMONEY_COSPEND_TEST_ALLOW_HTTP=1` (plain http for the updater). `release.sh`:
`MMC_RELEASE_KEY`, `MMC_RELEASE_BASE_URL`, `MMC_RELEASE_TEST_CMD`.

## Cospend API facts (checked against cospend-nc source, main branch, app version 4.4.0)

- Public API, no Nextcloud login: `{server}/ocs/v2.php/apps/cospend/api/v1/public/projects/{token}/{password}`,
  header `OCS-APIRequest: true`. `token` is the share link token (`[a-zA-Z0-9]{4,64}`), `password`
  the link password or the placeholder `nopass` (Cospend's web page uses the same one) when the
  link has none. The server only compares the password if the link has one.
- `GET` on that URL returns the project in an OCS envelope (`ocs.data`) with `members`
  (`id`, `name`, `activated`, ...), `categories` and `paymentmodes`. Needs access level Viewer.
- `POST .../bills` with a JSON body: `what`, `amount`, `payer`, `payedFor` (comma-separated
  member ids), `timestamp`, `comment`, `repeat`, optional `categoryId`, `paymentModeId`.
  Returns the new bill id as `ocs.data`. Needs access level Participant. Errors: HTTP 400 with
  `ocs.data.error`. Cospend does not reject negative amounts.
- Unknown token, wrong link password and too low access level all return HTTP 401 with
  `{"message": ...}` and count towards Nextcloud's brute-force throttling.
- The project id + project password "guest access" was removed in Cospend 1.6.0; the OCS public
  API exists since 1.6.0.

## Unverified

- How MoneyMoney hands the export to the app. Its docs do not say. In the user's MoneyMoney version the entry
  appears as "Umsätze an Cospend (JSON) senden" in the context menu of selected rows. With
  `fileExtension = "json"` MoneyMoney wrote `~/Library/Containers/com.moneymoney-app.retail/Data/tmp/MoneyMoney-*.json`
  and the default JSON editor opened it, so MoneyMoney opens the temp file with the default app
  for its extension, apparently ignoring `bundleIdentifier`. That is why the exporter uses
  `mmcospend`, an extension the app declares (`UTExportedTypeDeclarations`, type
  `com.creativytool.moneymoney-cospend.export`, conforming to `public.json`) and owns
  (`LSHandlerRank Owner`). A real run with the new extension has not been observed yet. `handle` logs
  every start (event, argv, file paths, sizes) to `~/Library/Logs/moneymoney-cospend.log`;
  `--log-handoff`, `log_handoff = true` or an app built with `scripts/build-app.sh --log-handoff`
  add the first bytes of each file.
- Whether one export from several accounts calls `WriteHeader`/`WriteTail` once per account into
  one file. `exportfile.parse_export` accepts several concatenated JSON documents in case it does.
- Whether a Full Disk Access grant to the applet also covers the Python process it starts, and
  whether a TCC prompt names the applet or Python.
- Whether dialogs from the `osascript` child come to the front (each script calls `activate`).
- The setup window on screen: layout, text wrapping, focus in the input field, Cmd-V through its
  Edit menu, the spinner turning, and whether it comes to the front when started from the app.
  Tests drive it only with `--check`. There they post real clicks, close-button clicks and
  Return/Escape, but the posted keys reach it only when no text field has focus, because the
  window of an inactive app is not the key window. Return and Escape inside a focused field are
  untested.
- The text area's layout, focus and activation when it runs. Tests only compile it with
  `osacompile`. A manual check that builds the alert without showing it, run from the repo root:
  `python3 -c 'import sys; sys.path.insert(0, "src"); from moneymoney_cospend.dialogs import text_area_script; print(text_area_script())' > /tmp/area.js && osascript -l JavaScript /tmp/area.js prompt value title --check`
  prints `CHECKED`. Without `--check` the same command shows the dialog.
- The real `security -i` exit status on a failed add (the read-back check covers both cases).
- The update flow against GitHub: the feed lists no release yet, and no app has downloaded a zip
  from a GitHub release. A real swap of an app in `~/Applications` by the helper, `lsregister` and the
  reopen are tested only in temp dirs with fakes.
- Whether macOS asks again for Full Disk Access or notification permission after an update.
- Notifications on screen: that they show the app icon, the one-time permission prompt, and how
  `display notification` handles very long text. Tests only parse the lines in the built applet.

Update this section once a real run has shown the answer.
