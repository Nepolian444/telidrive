# telidrive

## Quick One-Line Install (Windows PowerShell)

Run this in Windows PowerShell to download the latest portable ZIP, extract it to your Desktop, and launch the app:

```powershell
irm https://github.com/Nepolian444/telidrive/releases/latest/download/telidrive-windows-portable.zip -OutFile "$env:USERPROFILE\Desktop\telidrive.zip"; Expand-Archive "$env:USERPROFILE\Desktop\telidrive.zip" -DestinationPath "$env:USERPROFILE\Desktop\telidrive" -Force; Remove-Item "$env:USERPROFILE\Desktop\telidrive.zip"; Start-Process "$env:USERPROFILE\Desktop\telidrive\start_telidrive.bat"
```

A Windows tray app that uploads files from a `telidrive` folder in your user profile to your Telegram **Saved Messages**.

It signs in to your own Telegram account, so **no bot token or channel is needed**.

It is one-way (PC to Telegram). Deleting or renaming a local file does not change what is already in Telegram.

## 1. Get your API ID and API Hash

1. Open <https://my.telegram.org> and log in with your phone number (the code arrives in your Telegram app).
2. Choose **API development tools**.
3. Create an application. Any title and short name will do; platform **Desktop**.
4. Copy the **api_id** (a number) and **api_hash** (32 characters). Keep them private.

## 2. Download the portable Windows ZIP

1. Open this repository on GitHub and go to the **Actions** tab.
2. Open the latest successful **Build Portable Windows ZIP** run.
3. Under **Artifacts**, download **telidrive-windows-portable** and extract the ZIP to a permanent folder where you can write, such as `C:\Users\<you>\Apps\telidrive\`. Avoid `Program Files` and the folder you sync.

Artifacts expire (90 days by default). Run the workflow again to get a new one.

## 3. Run it

1. Double-click `start_telidrive.bat`. The bundled Python runtime and app dependencies are included; no Python installation or `pip` commands are needed.
2. Enter API ID, API Hash and phone number (`+` and country code), choose your options and press **Save & Connect**. The window has a link to my.telegram.org.
3. Enter the Telegram login code and, if asked, your 2FA password.
4. Drop files into `T:\`.

The launcher starts the bundled `pythonw.exe` without a console window. The runtime comes from the official Python 3.11.9 Windows embeddable distribution; the build verifies that `python.exe` and `pythonw.exe` have valid Python Software Foundation signatures. This does not guarantee Smart App Control or other Windows security policies will allow every extracted app: those decisions can depend on device policy and file reputation, and the app's Python and batch files are not individually signed.

The tray icon (it may be under the `^` arrow) shows the status. Right-click it for **Open telidrive Folder**, **Settings** and **Quit**.

## Dashboard

Pick **Set as Sync Target** on Saved Messages or a channel you can post in. Files already uploaded are not re-sent when you switch. Closing the window keeps syncing in the tray.

## How it behaves

| Folder | Hashtag |
|---|---|
| `roblox` | `#roblox` |
| `3d-models` | `#3d_models` |
| `ai-tools` | `#ai_tools` |
| `misc` and the top level | `#misc` |

Telegram hashtags cannot contain `-`, hence the underscores.

- A file is uploaded after it has been unchanged for 2 seconds and no program is writing to it.
- Partial downloads (`.crdownload`, `.part`, `.tmp`, `.partial`), hidden dot files, empty files and Windows system files are skipped.
- A changed file is uploaded again. A renamed or moved file counts as new.
- Files over 1.5 GB are split into parts; use **Browse Channel Files** to rejoin them into `T:\Downloads`.
- **Auto-delete is permanent** (no Recycle Bin), and happens only after Telegram confirms a file of the same size.
- If the connection drops in the instant after Telegram receives a file but before it is logged, that file could be sent twice.

## Your data

These files are created inside the extracted app folder:

| File | Contents |
|---|---|
| `config.json` | API ID, API Hash, phone, options (plain text) |
| `telidrive.session` | Your Telegram login. **Anyone with this file can access your account.** |
| `synced.json` | What has been uploaded |
| `telidrive.log` | Log for troubleshooting |

Never share or commit these files. To revoke access: Telegram, **Settings**, **Devices**, end the session.

If Desktop is backed up by OneDrive, the `telidrive` folder lives there too.

## Uninstall

Untick **Run automatically on Windows startup** in Settings, press Save & Connect, Quit, then delete the extracted app folder and the files above.

## Run from source

For development only, install Python 3.11 and the dependencies:

```
py -3.11 -m pip install -r requirements.txt
py -3.11 telidrive.py
```
