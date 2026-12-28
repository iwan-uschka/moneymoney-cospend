# MoneyMoney Cospend

Select transactions in [MoneyMoney](https://moneymoney.app) on your Mac and send them to a
[Cospend](https://github.com/julien-nc/cospend-nc) project on Nextcloud. Each transaction becomes
one bill. You pay the bill, and it is split between all active members of the project.

You need no Nextcloud account and no app password. The app uses a Cospend share link, and it
needs nothing besides macOS and the Python that comes with Apple's Command Line Tools.

## Prerequisites

- macOS with MoneyMoney. Start MoneyMoney once before you install, so that its `Extensions`
  folder exists.
- Python 3.9 or newer, which Apple's Command Line Tools include. If it is missing, the app says
  so. Then run `xcode-select --install` in Terminal, or accept when macOS offers to install the
  "Command Line Tools".
- A Cospend project on a Nextcloud server with Cospend 1.6 or newer, and a share link for it
  (see below).

## Installation

1. Download `MoneyMoney-Cospend-<version>.zip` from the
   [latest release](https://github.com/iwan-uschka/moneymoney-cospend/releases/latest), unpack it
   and drag `MoneyMoney Cospend.app` into `Applications`. The `.sha256` file next to it holds the
   zip's checksum (`shasum -a 256 -c MoneyMoney-Cospend-<version>.zip.sha256`).
2. Open the app the first time. It is not signed with an Apple Developer ID, so macOS blocks a
   plain double-click.
   - macOS 14 and older: right-click the app, choose Open, then Open again in the warning.
   - macOS 15 and newer: double-click it and close the warning. Then open System Settings >
     Privacy & Security, scroll down to the message about MoneyMoney Cospend and click Open
     Anyway.
3. The setup window opens. It shows one step at a time, with "Step N of 5" at the top, and a
   spinner whenever the app is working:
   1. The app installs its export extension into MoneyMoney. If macOS does not allow that, the
      window explains the fix (see "Troubleshooting").
   2. Paste the Cospend share link into the text box. A long link may wrap over several lines;
      the app removes the line breaks and spaces before it checks the link.
   3. Type the share link's password, or leave the field empty if the link has none.
   4. The app tests the connection, then you pick your own name from the list and click Save.
   5. The last step says "Setup complete" and how to send transactions. Click Done.

   Back returns to the previous step. Cancel, the Escape key or the window's close button
   closes the window and changes nothing. Return clicks the button on the right. If the
   setup window cannot open, the app asks the same questions in separate dialogs instead.
4. Restart MoneyMoney. Then select transactions, right-click them and choose
   "Umsätze an Cospend (JSON) senden".

To change the share link, the password or your name later, open the app again. It shows the
same steps with your current link and name filled in. Leave the password field empty to keep
the stored password.

## Get the share link from Cospend

1. Open the project in Cospend in your browser.
2. Open the project's sharing settings and add a share link.
3. Set the link's access level to **Participant** or higher. With "Viewer" the app can read the
   project but Cospend refuses to create bills.
4. Optionally set a password for the link. The setup asks for it.
5. Copy the link. It looks like `https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456`.

Older Cospend versions also had a "guest access" with a project id and project password. Cospend
removed it in version 1.6.0 (January 2024), so this app uses share links only.

## Use

In MoneyMoney:

1. Select the transactions you want to share (Cmd-click or Shift-click).
2. Right-click them and choose "Umsätze an Cospend (JSON) senden".
3. A notification shows the result, for example "Created 3, skipped 1."

The first time, macOS asks whether "MoneyMoney Cospend" may send notifications. Choose Allow.
System Settings > Notifications > MoneyMoney Cospend sets the style (banners or alerts). If the
notifications still show an old icon after an update, macOS has cached it: run
`killall NotificationCenter` in Terminal, or restart the Mac.

MoneyMoney writes the selection to a temporary file ending in `.mmcospend` (the content is
JSON) and opens it with the app that owns that extension, which is MoneyMoney Cospend.

Sending the same transactions again creates no new bills: the app remembers which MoneyMoney
transactions it already sent to which project.

### Without the menu entry

If the menu entry does not work, export to a file and send it from Terminal. The commands below
run in a copy of this source folder. Inside the app the same program is
`"/Applications/MoneyMoney Cospend.app/Contents/Resources/moneymoney-cospend"`.

1. In MoneyMoney choose Konto > Umsätze exportieren, pick the format "Cospend (JSON)" and save the
   file, for example to `~/Downloads/umsaetze.mmcospend`. `push` accepts any file name, so a
   file renamed to `.json` works too.
2. Preview the bills without creating them:

   ```sh
   sh bin/moneymoney-cospend push --dry-run ~/Downloads/umsaetze.mmcospend
   ```

3. Create them:

   ```sh
   sh bin/moneymoney-cospend push ~/Downloads/umsaetze.mmcospend
   ```

`sh bin/moneymoney-cospend members` lists the project members and the category and payment mode
ids for the optional `category_id` and `payment_mode_id` settings.

## How a transaction becomes a bill

| Bill field | Value |
|---|---|
| What | Counterparty name, then " - " and the first non-empty line of the purpose. The purpose line is left out if it is empty or already part of the name. Cut to 100 characters. "MoneyMoney transaction" if both are empty. |
| Amount | The MoneyMoney amount with the sign flipped. A payment of -12.34 EUR becomes a bill of 12.34. Incoming money, such as a shop refunding 20 EUR for a shared purchase, becomes a bill of -20, which Cospend books as money the payer received for the group. |
| Paid by | The member you picked in the setup (`payer` in the settings file). |
| Paid for | All active members of the project. |
| Date | The booking date. |
| Comment | `moneymoney-id:<id>` (MoneyMoney's own id of the transaction), then your MoneyMoney note on the next line, if any. |
| Category, payment mode | `category_id` and `payment_mode_id` from the settings file, if set. |

The app skips these transactions and lists how many it skipped and why:

- already sent to this project,
- pending (not booked yet), unless `include_pending = true`,
- amount 0,
- incoming money, if `expenses_only = true`,
- the same transaction listed twice in one export.

A friend paying you back is incoming money too, but it is not shared by the group. Leave such
transactions out of the selection, or set `expenses_only = true`; settle debts in Cospend itself.

The amount uses MoneyMoney's currency as a plain number. Cospend does not get the currency, so use
a project whose main currency matches your account.

## Updates

When you open the app, it checks once a day whether a new version exists. If one does, the
setup window shows what is new, with the buttons "Update now" and "Later". Nothing is installed
without your click. "Check for updates" (shown after step 1) checks at once. After "Update now"
the app downloads the new version, checks its signature, quits, replaces itself and opens again.
A notification after a send also says when an update is waiting.

The update works only when the app is in a folder you can write to, such as `Applications`. It
cannot update a copy that runs from a disk image, or a downloaded copy that macOS runs from a hidden
temporary location because it was never moved. Move the app into `Applications` first.

After an update macOS may ask again for Full Disk Access or for notifications, or MoneyMoney
Cospend may disappear from the Full Disk Access list. The app has no Apple Developer ID, so macOS
sees each version as a new app. Turn the permission on again as described in "Troubleshooting".

To switch the daily check off, set `check_automatically = false` under `[updates]` in the
settings file.

## Settings file

The setup writes `~/.config/moneymoney-cospend/config.ini` with permissions that let only
your user account read it (mode 600). It holds the share link, your member name and the optional
settings `category_id`, `payment_mode_id`, `expenses_only`, `include_pending`, `timeout`,
`check_automatically` and `log_handoff`. To change an optional setting, open the file in TextEdit:

```sh
open -e ~/.config/moneymoney-cospend/config.ini
```

The password is not in this file. Older versions kept it there as `link_password`. The app still
reads that key, warns about it, and moves the password to the Keychain the next time you run the
setup.

## Troubleshooting

- **"macOS did not let MoneyMoney Cospend into MoneyMoney's Extensions folder".** MoneyMoney keeps
  the folder in its protected app container. Open System Settings > Privacy & Security > Full Disk
  Access, turn on MoneyMoney Cospend (add it with the + button if it is not listed), then open the
  app again. Or install the extension by hand: click "Show files" in the setup window. One Finder
  window shows `MoneyMoney-Cospend.lua` inside the app, a second one MoneyMoney's `Extensions`
  folder. Drag the file into the folder and restart MoneyMoney.
- **"MoneyMoney's Extensions folder does not exist yet".** Start MoneyMoney once, quit it, then
  open MoneyMoney Cospend again.
- **Nothing happens after "Umsätze an Cospend (JSON) senden", or another app opens the file.**
  Look into `~/Library/Logs/moneymoney-cospend.log`. Every start of the app adds a line containing
  `handoff event=`. No such line means the app did not start. If a text editor opened a file
  ending in `.json`, MoneyMoney still uses an old copy of the export extension: open MoneyMoney
  Cospend once so it installs the new one, then restart MoneyMoney. If a file ending in
  `.mmcospend` opened elsewhere, select any `.mmcospend` file in Finder, choose File > Get Info,
  pick MoneyMoney Cospend under "Open with" and click "Change All". MoneyMoney's Fenster >
  Protokollfenster shows errors of the export extension.
- **The menu entry "Umsätze an Cospend (JSON) senden" is missing.** Open the app once so it
  installs the extension, then restart MoneyMoney.
- **"rejected the share link".** The share link or its password is wrong, or the link was deleted.
  Cospend answers all of these the same way. Open the app to run the setup again.
- **"refused to create bills".** The share link's access level is "Viewer". Set it to
  "Participant".
- **"payer 'X' is not a member".** Open the app and pick your name again.
- **"did not answer within 30 seconds".** The server is slow or unreachable. After several wrong
  passwords Nextcloud also delays answers on purpose for a while. Raise `timeout` in the settings
  file if needed.
- **"The Keychain refused to read the share link password".** Unlock the login keychain, choose
  Allow if macOS asks, and try again.
- **Some bills failed.** The other bills were created. Fix the cause and send the same
  transactions again; only the failed ones are sent. If a message says the bill "may or may not
  exist", check Cospend for a bill with that `moneymoney-id` first.
- **"Setup needed" notification.** The settings are missing or incomplete. Open the app to run
  the setup.

## Privacy

- Your bank data goes only to the Nextcloud server in your share link, and only the fields listed
  above.
- The automatic update check downloads `appcast.xml` from `raw.githubusercontent.com` (GitHub) at
  most once a day and sends nothing besides a normal web request. An update itself comes from this
  project's GitHub releases. `check_automatically = false` stops the automatic check.
- The share link password is stored in your login keychain, as an item named
  "moneymoney-cospend". You can see and delete it in the Keychain Access app.
- Anyone with the share link can work with the Cospend project, so keep it private. The settings
  file holding it is readable by your user account only.
- The app never shows or logs the share link token or the password; error messages show `***`
  instead.
- `~/.local/state/moneymoney-cospend/sent.json` stores the MoneyMoney ids already sent and the
  ids of the created bills, no amounts or names.
- `~/Library/Logs/moneymoney-cospend.log` stores file names, sizes and results. Only with
  `log_handoff = true` does it also store the first 200 bytes of each export, which contain bank
  data.

## Known limitations

- **Not notarized.** The app has no Apple Developer ID, which needs a paid account. macOS warns at
  the first start and may ask for permissions again after an update.
- **No currency.** Bills carry plain numbers without a currency.
- **Equal split only.** Every bill is split between all active members of the project. Change the
  split of a single bill in Cospend.

## Uninstall

Delete `MoneyMoney Cospend.app`, `MoneyMoney-Cospend.lua` from MoneyMoney's `Extensions` folder,
`~/.config/moneymoney-cospend`, `~/.local/state/moneymoney-cospend` and
`~/Library/Logs/moneymoney-cospend.log`. In Keychain Access, search for "moneymoney-cospend" and
delete the items it finds.

## Technical reference

| Component | Detail |
|---|---|
| App | AppleScript applet that starts a Python 3.9+ program, standard library only |
| Export | MoneyMoney export extension in Lua, writes JSON into a `.mmcospend` file |
| Cospend | Public OCS API of the share link (`/ocs/v2.php/apps/cospend/api/v1/public/projects/...`) |
| Password | Login keychain, through the `security` tool |
| Updates | `appcast.xml` on `main`, items signed with ECDSA P-256, zips from GitHub releases |

## Development

Build and install from this source folder instead of the zip:

```sh
sh install.sh
```

It copies the export extension into MoneyMoney's `Extensions` folder, builds the app into
`~/Applications` and creates the settings file template. Then open the app for the setup
window, or fill in the file and store the password from Terminal:

```sh
sh bin/moneymoney-cospend set-password
```

It asks for the password without showing it, or reads it from stdin. An empty password removes
the stored one.

To build a zip and a dmg without a release:

```sh
sh scripts/package.sh
```

It writes `dist/MoneyMoney-Cospend-<version>.zip` and, when `hdiutil` works,
`dist/MoneyMoney-Cospend-<version>.dmg`. `sh scripts/build-app.sh` builds only the app, into
`build/`, and prints the commands that install it into `~/Applications`. To give the app its own
icon, put it at `assets/AppIcon.icns` before building. Working on the code: see `AGENTS.md`.

### Publishing a release

Write the changes under `[Unreleased]` in `CHANGELOG.md` and commit them on `main`. Then:

```sh
sh scripts/release.sh --dry-run 0.2.0   # builds into dist/, commits and tags nothing
sh scripts/release.sh 0.2.0
```

The script runs the checks and tests, builds and signs the zip, stamps `CHANGELOG.md` and
`__version__`, commits `chore: release 0.2.0` and tags `v0.2.0`. It pushes nothing. If a step
fails, the repo is as before. At the end it prints the next commands: push the commit and the tag,
create the GitHub release with `gh release create`, and add the release to the update feed:

```sh
/usr/bin/python3 scripts/appcast.py add v0.2.0
```

This checks that GitHub serves the signed zip, puts the release first in `appcast.xml` and prints
the `git commit` and `git push` to run. Installed apps see the release once that commit is on
`main`.

The private signing key is `~/.config/moneymoney-cospend/release-key.pem`. Keep a backup. Without
it no installed app accepts a new release. A project that starts its own releases creates a key
pair once with `sh scripts/release.sh init-key` and commits `assets/update-public-key.pem`.
Details: `AGENTS.md`, "Releases".

## License

MIT, see [LICENSE](LICENSE).
