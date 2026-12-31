"""telidrive: sync a Desktop folder to Telegram Saved Messages (Windows tray app)."""

import asyncio
import ctypes
import hashlib
import shutil
import uuid
import json
import logging
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from telethon import TelegramClient, errors, functions, types

APP_NAME = "telidrive"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = Path(BASE_DIR) / "config.json"
SYNCED_PATH = Path(BASE_DIR) / "synced.json"
SESSION_PATH = Path(BASE_DIR) / "telidrive.session"
CACHE_PATH = Path(BASE_DIR) / "channels_cache.json"
LOG_PATH = Path(BASE_DIR) / "telidrive.log"
if os.name == "nt":
    tcl_dir = Path(BASE_DIR) / "runtime" / "tcl"
    if (tcl_dir / "tcl8.6").is_dir():
        os.environ.setdefault("TCL_LIBRARY", str(tcl_dir / "tcl8.6"))
    if (tcl_dir / "tk8.6").is_dir():
        os.environ.setdefault("TK_LIBRARY", str(tcl_dir / "tk8.6"))

SUBFOLDERS = ("roblox", "3d-models", "ai-tools", "misc")
PARTIAL_SUFFIXES = (".crdownload", ".part", ".tmp", ".partial")
SYSTEM_FILES = ("desktop.ini", "thumbs.db")
STABLE_SECONDS = 2.0
RESCAN_SECONDS = 30.0
RETRY_SECONDS = 30.0
MAX_BYTES = 2000 * 1024 * 1024  # Telegram free limit
MAX_BYTES_PREMIUM = 4000 * 1024 * 1024
CHUNK = 1536 * 1024 * 1024
BLOCK = 8 * 1024 * 1024
TMP = ".telidrive_tmp"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

log = logging.getLogger(APP_NAME)


# ---------------------------------------------------------------- storage

def write_json(path, data):
    """Atomic write, so a crash never leaves a half-written file."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_config():
    """Return the saved config, or None if it is missing or unusable."""
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not validate(cfg.get("api_id"), cfg.get("api_hash"), cfg.get("phone")):
            return cfg
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        log.exception("Could not read config.json")
    return None


def validate(api_id, api_hash, phone):
    """Return an error message, or None if the values look right."""
    if not str(api_id).isdigit() or int(api_id) <= 0:
        return "API ID must be a number."
    if not re.fullmatch(r"[0-9a-fA-F]{32}", str(api_hash)):
        return "API Hash must be 32 characters (0-9, a-f)."
    if not re.fullmatch(r"\+\d{7,15}", str(phone)):
        return "Phone must be in international format, e.g. +14155550123."
    return None


class SyncedLog:
    """Remembers uploaded files by relative path, size and modified time."""

    def __init__(self, path):
        self.path = path
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.data = {}
        # A corrupt log raises on purpose: silently resetting it would re-upload everything.

    def seen(self, key, sig):
        return self.data.get(key) == list(sig)

    def record(self, key, sig):
        self.data[key] = list(sig)
        write_json(self.path, self.data)


# ---------------------------------------------------------------- Windows helpers

def desktop_dir():
    """The real Desktop, including when OneDrive has redirected it."""
    if os.name == "nt":
        import winreg
        try:
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                return Path(os.path.expandvars(winreg.QueryValueEx(key, "Desktop")[0]))
        except OSError:
            log.warning("Desktop location not found in registry; using default")
    return Path.home() / "Desktop"


def set_startup(enabled):
    if os.name != "nt":
        return
    import winreg
    bundled_pythonw = os.path.join(BASE_DIR, "runtime", "pythonw.exe")
    pythonw = bundled_pythonw if os.path.isfile(bundled_pythonw) else sys.executable
    command = f'"{pythonw}" "{os.path.join(BASE_DIR, "telidrive.py")}" --background'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def is_locked(path):
    """True while another program still has the file open for writing."""
    if os.name != "nt":
        return False
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_READ, share read only, OPEN_EXISTING: fails if a writer holds the file.
    handle = k32.CreateFileW(str(path), 0x80000000, 0x1, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        return True
    k32.CloseHandle(handle)
    return False


def acquire_single_instance():
    """Return a mutex handle, or None if telidrive is already running."""
    if os.name != "nt":
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    handle = k32.CreateMutexW(None, False, "Local\\telidrive-single-instance")
    return None if ctypes.get_last_error() == 183 else handle  # ERROR_ALREADY_EXISTS


def subst(*args):
    return subprocess.run(["subst", *args], capture_output=True, text=True, errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def map_drive(folder):
    """Map folder to T: (or the next free letter) and label it T2D."""
    if os.name != "nt":
        return None
    import winreg
    mapped = subst().stdout.lower().splitlines()
    ours = next((line[0].upper() for line in mapped
                 if line.endswith("=> " + str(folder).lower())), None)
    for letter in [ours] if ours else "TZYXWVU":
        if not ours and (os.path.exists(f"{letter}:\\") or subst(f"{letter}:", str(folder)).returncode):
            continue
        base = r"Software\Microsoft\Windows\CurrentVersion\Explorer\DriveIcons"
        for key in (base, r"Software\Classes\Applications\Explorer.exe\Drives"):
            winreg.SetValue(winreg.HKEY_CURRENT_USER, rf"{key}\{letter}\DefaultLabel",
                            winreg.REG_SZ, "T2D")
        return letter
    return None


def split_part(source, dest, index, digest):
    """Write chunk number index of source to dest, updating the whole-file hash."""
    with open(source, "rb") as src, open(dest, "wb") as out:
        src.seek(index * CHUNK)
        left = CHUNK
        while left and (block := src.read(min(BLOCK, left))):
            out.write(block)
            digest.update(block)
            left -= len(block)


def append_file(source, out, digest):
    with open(source, "rb") as src:
        while block := src.read(BLOCK):
            out.write(block)
            digest.update(block)


def safe_name(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ") or "file"


# ---------------------------------------------------------------- file rules

def is_ignored(path):
    name = path.name.lower()
    return (name.endswith(PARTIAL_SUFFIXES) or name in SYSTEM_FILES
            or name.startswith(("~$", ".")))


def signature(path):
    st = path.stat()
    return (st.st_size, st.st_mtime_ns)


def relative_key(root, path):
    return os.path.normcase(str(path.relative_to(root))).replace("\\", "/")


def caption_for(root, path):
    parts = path.relative_to(root).parts
    folder = parts[0] if len(parts) > 1 else "misc"
    # Telegram hashtags stop at "-" or spaces, so "3d-models" becomes #3d_models.
    tag = re.sub(r"\W+", "_", folder).strip("_") or "misc"
    suffix = f"\n#{tag}"
    return path.name[:1024 - len(suffix)] + suffix


def ensure_folders(root):
    for sub in SUBFOLDERS:
        (root / sub).mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- sync engine

class SignInAborted(Exception):
    pass


class Syncer:
    """Runs Telethon and the folder watcher on a background thread."""

    def __init__(self, config, root, synced, ask, status, notify):
        self.config, self.root, self.synced = config, root, synced
        self.ask, self.status, self.notify = ask, status, notify
        self.events = queue.Queue()
        self.pending = {}  # path -> [signature, unchanged_since, not_before]
        self.too_big = set()
        self.signed_in = False
        self._observer = None
        self._loop = None
        self._task = None
        self._stopping = False
        self.thread = threading.Thread(target=self._run, name="syncer", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self._stopping = True
        if self._loop and self._task:
            try:
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:
                pass  # loop already closed
        self.thread.join(timeout=15)

    def _run(self):
        try:
            asyncio.run(self._main())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.exception("Sync stopped")
            self.status("Error")
            self.notify(f"Sync stopped: {exc}")
        finally:
            self.signed_in = False
            if self._observer:
                self._observer.stop()

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        ensure_folders(self.root)
        while not self._stopping:
            client = TelegramClient(str(SESSION_PATH), int(self.config["api_id"]),
                                    self.config["api_hash"])
            delay = 1
            try:
                self.status("Connecting...")
                await client.connect()
                if not await self._sign_in(client):
                    continue  # logged out of a different account; start over
                self.signed_in = True
                self.status("Idle")
                await self._sync_loop(client)
            except SignInAborted as exc:
                self.status("Not signed in")
                self.notify(f"{exc} Open Settings and press Save & Connect to retry.")
                return
            except (errors.ApiIdInvalidError, errors.PhoneNumberInvalidError,
                    errors.PhoneNumberBannedError) as exc:
                self.status("Not signed in")
                self.notify(f"Telegram rejected your details: {exc}")
                return
            except errors.FloodWaitError as exc:
                delay = exc.seconds + 1
                self.status("Rate limited")
                self.notify(f"Telegram asked us to wait {exc.seconds} seconds.")
            except errors.AuthKeyDuplicatedError:
                log.warning("Session was used elsewhere; signing in again")
                await client.disconnect()
                SESSION_PATH.unlink(missing_ok=True)
            except errors.UnauthorizedError:
                log.warning("Session revoked; signing in again")
            except (ConnectionError, OSError, asyncio.TimeoutError):
                log.warning("Connection problem", exc_info=True)
                delay = 15
                self.status("Offline")
            finally:
                await client.disconnect()
            self.signed_in = False
            await asyncio.sleep(delay)

    async def _sign_in(self, client):
        phone = self.config["phone"]
        if await client.is_user_authorized():
            if self.config.get("session_phone", phone) == phone:
                return True
            await client.log_out()
            self.config.pop("session_phone", None)
            return False
        try:
            await self._enter_code(client, phone)
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            # Do not retry automatically: that would request code after code.
            raise SignInAborted("Connection lost during sign-in.") from exc
        self.config["session_phone"] = phone
        write_json(CONFIG_PATH, self.config)
        return True

    async def _enter_code(self, client, phone):
        sent = await client.send_code_request(phone)
        prompt = "Enter the login code from Telegram (app or SMS):"
        for _ in range(3):
            code = await self.ask(prompt, False)
            if not code:
                raise SignInAborted("Sign-in cancelled.")
            try:
                await client.sign_in(phone, code.strip(), phone_code_hash=sent.phone_code_hash)
                return
            except errors.SessionPasswordNeededError:
                await self._enter_password(client)
                return
            except errors.PhoneCodeInvalidError:
                prompt = "Wrong code. Try again:"
            except errors.PhoneCodeExpiredError:
                raise SignInAborted("The login code expired.")
            except errors.PhoneNumberUnoccupiedError:
                raise SignInAborted("No Telegram account uses this number.")
        raise SignInAborted("Too many wrong codes.")

    async def _enter_password(self, client):
        prompt = "Enter your two-step verification (2FA) password:"
        for _ in range(3):
            password = await self.ask(prompt, True)
            if not password:
                raise SignInAborted("Sign-in cancelled.")
            try:
                await client.sign_in(password=password)
                return
            except errors.PasswordHashInvalidError:
                prompt = "Wrong password. Try again:"
        raise SignInAborted("Too many wrong passwords.")

    # -------------------------------------------------- watching

    def _watch(self):
        if self._observer and self._observer.is_alive():
            return
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        events = self.events

        class Handler(FileSystemEventHandler):
            def on_created(self, event):
                if not event.is_directory:
                    events.put(Path(event.src_path))

            on_modified = on_created

            def on_moved(self, event):  # browser renames x.crdownload -> x
                if not event.is_directory:
                    events.put(Path(event.dest_path))

        self._observer = Observer()
        self._observer.schedule(Handler(), str(self.root), recursive=True)
        self._observer.start()

    def scan(self):
        """Catch files added while the app was closed, or missed events."""
        for folder, _, names in os.walk(self.root):
            for name in names:
                self.events.put(Path(folder) / name)

    def collect(self):
        while not self.events.empty():
            path = self.events.get()
            if (path not in self.pending and not is_ignored(path)
                    and TMP not in path.parts):
                self.pending[path] = [None, 0.0, 0.0]

    def next_ready(self, now):
        """Return one file that has been unchanged for STABLE_SECONDS, else None."""
        for path, entry in list(self.pending.items()):
            try:
                if path.is_symlink() or not path.is_file():
                    del self.pending[path]
                    continue
                sig = signature(path)
            except OSError:
                continue
            if self.synced.seen(relative_key(self.root, path), sig):
                del self.pending[path]
            elif sig != entry[0]:
                entry[0], entry[1] = sig, now
            elif (now - entry[1] >= STABLE_SECONDS and now >= entry[2] and sig[0] > 0
                  # Firefox keeps an empty/placeholder file beside "name.part".
                  and not path.with_name(path.name + ".part").exists()
                  and not is_locked(path)):
                return path
        return None

    async def _sync_loop(self, client):
        self.client = client
        me = await client.get_me()
        limit = MAX_BYTES_PREMIUM if getattr(me, "premium", False) else MAX_BYTES
        next_scan = 0.0
        stats = asyncio.create_task(self.refresh())
        while True:
            if not client.is_connected():
                raise ConnectionError("Disconnected from Telegram")
            now = time.monotonic()
            if now >= next_scan:
                ensure_folders(self.root)
                self._watch()
                self.scan()
                next_scan = now + RESCAN_SECONDS
            self.collect()
            path = self.next_ready(time.monotonic())
            if path is None:
                self.status("Idle")
                await asyncio.sleep(0.5)
            else:
                await self.upload(client, path, limit)

    async def refresh(self):
        """Load the channel list, then count files in each (incrementally)."""
        try:
            channels = []
            async for dialog in self.client.iter_dialogs():
                e = dialog.entity
                if not dialog.is_channel or getattr(e, "left", False):
                    continue
                rights = e.admin_rights
                channels.append({
                    "id": dialog.id, "title": dialog.name,
                    "public": bool(e.username or getattr(e, "usernames", None)),
                    "editable": bool(e.creator or (rights and rights.change_info))})
            self.on_channels(channels)
            for key in ["me"] + [c["id"] for c in channels]:
                await self.count(key)
        except Exception:
            log.exception("Could not refresh channels")

    async def count(self, key):
        old = self.cache.get(str(key))
        if not old or time.time() - old.get("full", 0) > 86400:  # catches deletions
            old = {"files": 0, "bytes": 0, "last": 0, "full": time.time()}
        new = dict(old)
        try:
            async for m in self.client.iter_messages(key, min_id=old["last"]):
                new["last"] = max(new["last"], m.id)
                if (m.document or m.photo) and not m.web_preview:
                    new["files"] += 1
                    new["bytes"] += m.file.size or 0
            self.on_stats(key, new)
        except errors.RPCError:
            log.warning("Could not count files in %s", key, exc_info=True)

    async def rename(self, key, title):
        await self.client(functions.channels.EditTitleRequest(
            await self.client.get_input_entity(key), title))
        await self.refresh()

    async def create(self, title):
        await self.client(functions.channels.CreateChannelRequest(
            title=title, about="telidrive sync", broadcast=True))
        await self.refresh()

    async def upload(self, client, path, limit):
        entry = self.pending[path]
        try:
            sig = signature(path)
            self.status("Uploading...")
            log.info("Uploading %s", path)
            target = self.config.get("target", "me")
            if sig[0] > CHUNK:
                message = await self.upload_parts(client, path, sig, target)
            else:
                message = await client.send_file(
                target, str(path), caption=caption_for(self.root, path),
                parse_mode=None, force_document=True)
            if not (message and message.id and message.media):
                raise RuntimeError("Telegram did not confirm the upload")
            if signature(path) != sig:
                log.info("%s changed during upload; will upload the new version", path)
                return
            self.synced.record(relative_key(self.root, path), sig)
            asyncio.create_task(self.count(target))
        except (errors.FloodWaitError, errors.UnauthorizedError,
                errors.AuthKeyDuplicatedError, ConnectionError):
            raise  # handled by _main
        except FileNotFoundError:
            self.pending.pop(path, None)
            return
        except Exception:
            log.exception("Upload failed: %s", path)
            entry[2] = time.monotonic() + RETRY_SECONDS
            return

        self.pending.pop(path, None)
        log.info("Uploaded %s", path)
        if self.config.get("auto_delete"):
            self._delete(path, sig, message)

    async def upload_parts(self, client, path, sig, target):
        key = relative_key(self.root, path)
        folder = caption_for(self.root, path).rsplit("#", 1)[1]
        state = self.synced.data.get("partial:" + key)
        if not state or state["sig"] != list(sig) or state["target"] != target:
            state = {"sig": list(sig), "target": target, "group": uuid.uuid4().hex[:12], "ids": []}
        total = -(-sig[0] // CHUNK)
        work = self.root / TMP / state["group"]
        work.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        try:
            for i in range(total):
                part = work / f"{path.name}.part{i + 1:03d}"
                await asyncio.to_thread(split_part, path, part, i, digest)
                if i >= len(state["ids"]):  # resume after an interrupted upload
                    sent = await client.send_file(
                        target, str(part), force_document=True, parse_mode=None,
                        caption=f"[Part {i + 1}/{total}] group_id:{state['group']}\n#{folder}")
                    state["ids"].append(sent.id)
                    self.synced.data["partial:" + key] = state
                    write_json(self.synced.path, self.synced.data)
                part.unlink()
            if signature(path) != sig:
                raise RuntimeError("File changed during upload")
            manifest = {"t2d": 1, "name": path.name, "size": sig[0], "sha256": digest.hexdigest(),
                        "group_id": state["group"], "message_ids": state["ids"]}
            info = work / f"{path.name}.t2d.json"
            write_json(info, manifest)
            message = await client.send_file(target, str(info), force_document=True,
                                             parse_mode=None, caption=f"#{folder}")
            self.synced.data["archive:" + key] = manifest
            self.synced.data.pop("partial:" + key, None)
            return message
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def list_files(self, key):
        found = []
        async for m in self.client.iter_messages(
                key, filter=types.InputMessagesFilterDocument):
            name = m.file.name or f"file_{m.id}{m.file.ext or ''}"
            if not re.search(r"\.part\d{3,}$", name):
                found.append((m.id, name, m.file.size))
        return found

    async def download(self, key, message_id):
        message = await self.client.get_messages(key, ids=message_id)
        if not message:
            raise RuntimeError("That file is no longer in the channel")
        work = self.root / TMP / uuid.uuid4().hex
        work.mkdir(parents=True)
        try:
            name = message.file.name or f"file_{message.id}{message.file.ext or ''}"
            output = work / "output"
            if name.endswith(".t2d.json") and message.file.size < 1_000_000:
                info = json.loads(await self.client.download_media(message, bytes))
                name, digest = info["name"], hashlib.sha256()
                parts = await self.client.get_messages(key, ids=info["message_ids"])
                if not all(parts):
                    raise RuntimeError("Some parts were deleted from the channel")
                with open(output, "wb") as out:
                    for part in parts:
                        piece = work / "piece"
                        await self.client.download_media(part, str(piece))
                        await asyncio.to_thread(append_file, piece, out, digest)
                        piece.unlink()
                if digest.hexdigest() != info["sha256"] or output.stat().st_size != info["size"]:
                    raise RuntimeError("Checksum mismatch; the download was discarded")
            else:
                await self.client.download_media(message, str(output))
            folder = self.root / "Downloads"
            folder.mkdir(exist_ok=True)
            dest, n = folder / safe_name(name), 1
            while dest.exists():
                dest = folder / f"{Path(safe_name(name)).stem} ({n}){Path(safe_name(name)).suffix}"
                n += 1
            # Record before the file appears, so the watcher never re-uploads it.
            self.synced.record(relative_key(self.root, dest), signature(output))
            os.replace(output, dest)
            self.notify(f"Downloaded {dest.name}")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _delete(self, path, sig, message):
        """Delete only if Telegram holds a document of exactly the same size."""
        document = getattr(message, "document", None)
        if document is None or (sig[0] <= CHUNK and document.size != sig[0]):
            log.warning("Kept %s: could not verify the uploaded size", path)
            return
        try:
            if signature(path) == sig:
                path.unlink()
                log.info("Deleted %s", path)
        except OSError:
            log.exception("Could not delete %s", path)


BG, CARD, LINE, BLUE = "#0D1117", "#161B22", "#2A323D", "#24A1DE"
GOLD, ORANGE, AMBER, MUTED, TEXT = "#FFB800", "#FF6B00", "#FF9A00", "#8B98A8", "#F2F5F8"


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def logo(size):
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (128, 128))
    d = ImageDraw.Draw(im)
    for box in ((12, 48, 68, 100), (34, 20, 100, 90), (68, 48, 122, 100)):
        d.ellipse(box, fill=AMBER)
    d.rectangle((40, 70, 96, 100), fill=AMBER)
    d.polygon([(4, 74), (100, 38), (78, 122), (54, 96), (40, 112), (38, 88)], fill=BLUE)
    return im.resize((size, size))


class App:
    """customtkinter owns the main thread; tray and syncer post to it via a queue."""

    def __init__(self):
        import customtkinter as ctk
        self.ctk = ctk
        ctk.set_appearance_mode("dark")
        self.window = ctk.CTk(fg_color=BG)
        self.window.title(APP_NAME)
        self.window.protocol("WM_DELETE_WINDOW", self.window.withdraw)
        self.window.withdraw()
        self.ui = queue.Queue()
        self.config = load_config()
        self.root_folder = Path.home() / APP_NAME
        self.drive = None
        self.synced = SyncedLog(SYNCED_PATH)
        try:
            self.cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.cache = {}
        self.syncer = self.icon = self.badge = self.live = self.save_button = None
        self.state, self.view, self.filter = "Idle", None, "All"
        self.channels, self.stat_labels = [], {}

    def run(self):
        ensure_folders(self.root_folder)
        shutil.rmtree(self.root_folder / TMP, ignore_errors=True)
        try:
            self.drive = map_drive(self.root_folder)
        except OSError:
            log.exception("Could not map a drive letter")
        self._start_tray()
        self.window.after(100, self._poll)
        if self.config:
            self._apply_startup()
            self._start_sync()
            self.show_home()
            if "--background" not in sys.argv:
                self.show()
        else:
            self.show_setup()
            self.show()
        try:
            self.window.mainloop()
        finally:
            if self.syncer:
                self.syncer.stop()
            self.icon.stop()
            if self.drive:
                subst(f"{self.drive}:", "/d")

    def _poll(self):
        self.window.after(100, self._poll)
        while not self.ui.empty():
            self.ui.get()()

    def show(self):
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    # widgets ------------------------------------------------------

    def label(self, parent, text, size=13, color=TEXT, bold=False, **kw):
        return self.ctk.CTkLabel(parent, text=text, text_color=color,
                                 font=("Segoe UI", size, "bold" if bold else "normal"), **kw)

    def button(self, parent, text, command, primary=False, **kw):
        style = dict(fg_color=AMBER if primary else "#212936", corner_radius=10,
                     hover_color=ORANGE if primary else LINE, height=36,
                     text_color="#221400" if primary else TEXT,
                     font=("Segoe UI", 13, "bold"))
        style.update(kw)
        return self.ctk.CTkButton(parent, text=text, command=command, **style)

    def card(self, parent, **kw):
        style = dict(fg_color=CARD, border_color=LINE, border_width=1, corner_radius=14)
        style.update(kw)
        return self.ctk.CTkFrame(parent, **style)

    def picture(self, parent, size):
        image = self.ctk.CTkImage(logo(128), size=(size, size))
        return self.ctk.CTkLabel(parent, text="", image=image)

    def prompt(self, title, text, secret=False, initial=""):
        """Modal input dialog; returns None if cancelled."""
        win = self.ctk.CTkToplevel(self.window, fg_color=BG)
        win.title(title)
        win.attributes("-topmost", True)
        result = [None]
        self.label(win, text, wraplength=300).pack(padx=24, pady=(20, 8))
        entry = self.ctk.CTkEntry(win, width=300, height=38, fg_color=CARD,
                                  border_color=LINE, show="*" if secret else "")
        entry.insert(0, initial)
        entry.pack(padx=24)

        def ok(*_):
            result[0] = entry.get().strip()
            win.destroy()

        self.button(win, "Continue", ok, True, width=300).pack(padx=24, pady=16)
        entry.bind("<Return>", ok)
        win.wait_visibility()
        win.grab_set()
        entry.focus_set()
        self.window.wait_window(win)
        return result[0]

    def _switch_view(self, name, size):
        if self.view:
            self.view.destroy()
        self.badge = self.live = self.save_button = None
        self.screen = name
        self.window.geometry(size)
        self.view = self.ctk.CTkFrame(self.window, fg_color=BG, corner_radius=0)
        self.view.pack(fill="both", expand=True)

    # setup --------------------------------------------------------

    def show_setup(self):
        self._switch_view("setup", "480x760")
        cfg = self.config or {}
        box = self.ctk.CTkScrollableFrame(self.view, fg_color=CARD, corner_radius=16)
        box.pack(fill="both", expand=True, padx=20, pady=20)
        self.picture(box, 84).pack(pady=(8, 0))
        self.label(box, APP_NAME, 30, bold=True).pack()
        self.label(box, "Instant PC to Telegram Cloud Sync", 14, MUTED).pack(pady=(0, 10))
        entries = {}
        for key, name, icon, hint in (
                ("api_id", "API ID", "🔑", "e.g. 12345678"),
                ("api_hash", "API Hash", "🔒", "32-character hash"),
                ("phone", "Phone Number", "📞", "+977 98XXXXXXXX")):
            self.label(box, f"{icon}  {name}", color=MUTED).pack(anchor="w", padx=16)
            entry = self.ctk.CTkEntry(box, height=40, corner_radius=8, fg_color="#1D2430",
                                      border_color=LINE, placeholder_text=hint)
            if cfg.get(key):
                entry.insert(0, str(cfg[key]))
            entry.pack(fill="x", padx=16, pady=(0, 8))
            entries[key] = entry
            if key == "api_hash":
                self.button(box, "🔗 Get credentials at my.telegram.org ↗",
                            lambda: webbrowser.open("https://my.telegram.org"),
                            fg_color="#33290F", hover_color="#473812", text_color=GOLD,
                            height=28, corner_radius=14).pack(anchor="w", padx=16, pady=(0, 8))
        switches = []
        for text, value in (
                ("Auto-delete local files after upload", cfg.get("auto_delete", False)),
                ("Launch on Windows startup", cfg.get("run_on_startup", True))):
            row = self.card(box, fg_color="#1D2430")
            row.pack(fill="x", padx=16, pady=4)
            switch = self.ctk.CTkSwitch(row, text=text, progress_color=AMBER)
            if value:
                switch.select()
            switch.pack(anchor="w", padx=12, pady=12)
            switches.append(switch)
        self.label(box, "Auto-delete is permanent (no Recycle Bin).", 11, MUTED).pack()

        def save():
            new = {k: e.get().strip() for k, e in entries.items()}
            new["phone"] = re.sub(r"[\s()\-]", "", new["phone"])
            problem = ("Please fill in all three fields." if not all(new.values())
                       else validate(**new))
            if problem:
                self.message(problem)
                return
            new["api_id"] = int(new["api_id"])
            if self.syncer:
                self.syncer.stop()
            self.config = self.config if self.config is not None else {}
            if self.config.get("phone") != new["phone"]:
                self.config.pop("target", None)  # channel IDs belong to one account
            self.config.update(new, auto_delete=bool(switches[0].get()),
                               run_on_startup=bool(switches[1].get()))
            try:
                write_json(CONFIG_PATH, self.config)
            except OSError as exc:
                self.message(f"Cannot save settings: {exc}")
                return
            self._apply_startup()
            self.save_button.configure(text="Connecting...", state="disabled")
            self._start_sync()

        self.save_button = self.button(box, "Save & Connect", save, True,
                                       height=48, corner_radius=24)
        self.save_button.pack(fill="x", padx=16, pady=12)
        if self.syncer and self.syncer.signed_in:
            self.button(box, "Back", self.show_home).pack(pady=(0, 8))

    def message(self, text):
        from tkinter import messagebox
        messagebox.showerror(APP_NAME, text, parent=self.window)

    # dashboard ----------------------------------------------------

    def show_home(self):
        self._switch_view("home", "1100x680")
        side = self.card(self.view, width=230, corner_radius=0)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        self.picture(side, 48).pack(pady=(20, 0))
        self.label(side, APP_NAME, 22, BLUE, True).pack()
        self.badge = self.label(side, "", 12, GOLD, fg_color="#2B2815", corner_radius=14, height=30)
        self.badge.pack(pady=14, padx=16, fill="x")
        for text, command in (("📢  Channels", self.show_home),
                              ("📁  Sync Folder", self.open_folder),
                              ("⚙  Settings", self.show_setup)):
            active = "Channels" in text
            self.button(side, text, command, anchor="w",
                        fg_color="#17334A" if active else CARD,
                        text_color=BLUE if active else MUTED).pack(fill="x", padx=14, pady=3)
        status = self.card(side, fg_color="#1D2430")
        status.pack(side="bottom", fill="x", padx=14, pady=14)
        self.label(status, f"Watching: {self.drive}:\\ (T2D)" if self.drive else "Watching: ~/telidrive", 12).pack(anchor="w", padx=10, pady=(8, 0))
        self.live = self.label(status, "", 11, MUTED)
        self.live.pack(anchor="w", padx=10, pady=(0, 8))

        main = self.ctk.CTkFrame(self.view, fg_color=BG)
        main.pack(side="left", fill="both", expand=True, padx=24, pady=20)
        head = self.ctk.CTkFrame(main, fg_color=BG)
        head.pack(fill="x")
        self.button(head, "+ Create Channel", self.create_channel, True).pack(side="right")
        self.search = self.ctk.CTkEntry(head, width=220, height=36, fg_color=CARD,
                                        border_color=LINE, placeholder_text="Search channels...")
        self.search.pack(side="right", padx=12)
        self.search.bind("<KeyRelease>", lambda e: self.render_cards())
        self.label(head, "Your Telegram Channels", 24, bold=True).pack(anchor="w")
        self.label(main, "Select or create a target channel to sync your local files",
                   color=MUTED).pack(anchor="w")

        def choose(value):
            self.filter = value
            self.render_cards()

        pills = self.ctk.CTkSegmentedButton(main, values=["All", "Private", "Public"],
                                            command=choose, selected_color="#17334A",
                                            unselected_color=CARD, fg_color=CARD)
        pills.set(self.filter)
        pills.pack(anchor="w", pady=14)
        self.grid = self.ctk.CTkScrollableFrame(main, fg_color=BG)
        self.grid.pack(fill="both", expand=True)
        self.grid.grid_columnconfigure((0, 1), weight=1, uniform="cards")
        self.render_cards()
        self.set_status(self.state)

    def render_cards(self):
        if self.screen != "home":
            return
        for child in self.grid.winfo_children():
            child.destroy()
        self.stat_labels = {}
        query = self.search.get().strip().lower()
        target = self.config.get("target", "me")
        saved = {"id": "me", "title": "Saved Messages ('me')", "public": False, "editable": False}
        shown = [c for c in [saved] + self.channels
                 if query in c["title"].lower()
                 and (self.filter == "All" or c["public"] == (self.filter == "Public"))]
        for i, ch in enumerate(shown):
            active = ch["id"] == target
            card = self.card(self.grid, border_color=GOLD if active else LINE,
                             border_width=2 if active else 1)
            card.grid(row=i // 2, column=i % 2, sticky="nsew", padx=8, pady=8)
            top = self.ctk.CTkFrame(card, fg_color="transparent")
            top.pack(fill="x", padx=16, pady=(16, 8))
            initials = "☁" if ch["id"] == "me" else "".join(
                w[0] for w in ch["title"].split()[:2]).upper()
            self.label(top, initials, 20, bold=True, width=58, height=58, corner_radius=29,
                       fg_color=("#1F6F9F", "#9A5B12", "#4A4FA8")[i % 3]).pack(
                side="left", anchor="n", padx=(0, 12))
            tags = self.ctk.CTkFrame(top, fg_color="transparent")
            tags.pack(anchor="w")
            kind = ("PUBLIC", BLUE) if ch["public"] else ("PRIVATE", ORANGE)
            for text, color in [kind] + ([("ACTIVE TARGET", GOLD)] if active else []):
                self.label(tags, text, 10, color, True, fg_color="#222A35",
                           corner_radius=10).pack(side="left", padx=(0, 6))
            line = self.ctk.CTkFrame(top, fg_color="transparent")
            line.pack(anchor="w")
            title = ch["title"] if len(ch["title"]) <= 28 else ch["title"][:27] + "…"
            self.label(line, title, 16, bold=True).pack(side="left")
            if ch["editable"]:
                self.button(line, "✎", lambda c=ch: self.rename(c), width=28, height=24,
                            fg_color="transparent", text_color=MUTED).pack(side="left")
            stats = self.label(top, self.stats_text(ch["id"]), 12, MUTED)
            stats.pack(anchor="w")
            self.stat_labels[ch["id"]] = stats
            card.bind("<Button-1>", lambda e, c=ch: self.browse(c))
            self.button(card, "Browse Channel Files", lambda c=ch: self.browse(c)).pack(
                fill="x", padx=16, pady=(0, 8))
            self.button(card, "Active Sync Target ✓" if active else "Set as Sync Target",
                        lambda c=ch: self.set_target(c["id"]), active).pack(
                fill="x", padx=16, pady=(0, 16))

    def browse(self, ch):
        win = self.ctk.CTkToplevel(self.window, fg_color=BG)
        win.title(f"Cloud Files: {ch['title']}")
        win.geometry("560x480")
        win.transient(self.window)
        body = self.ctk.CTkScrollableFrame(win, fg_color=CARD)
        body.pack(fill="both", expand=True, padx=12, pady=12)
        status = self.label(body, "Loading...", color=MUTED)
        status.pack(pady=8)

        def fill(files):
            if not win.winfo_exists():
                return
            status.configure(text="" if files else "No files here yet.")
            for mid, name, size in files[:200]:
                row = self.ctk.CTkFrame(body, fg_color="transparent")
                row.pack(fill="x", pady=2)
                self.button(row, "Download", lambda m=mid: self.run_remote(
                    self.syncer.download(ch["id"], m)), width=90).pack(side="right")
                split = name.endswith(".t2d.json")
                text = f"{name[:-9]}  (multi-part)" if split else f"{name}  ({human(size)})"
                self.label(row, text, wraplength=380, justify="left").pack(side="left")

        async def load():
            files = await self.syncer.list_files(ch["id"])
            self.ui.put(lambda: fill(files))

        self.run_remote(load())

    def stats_text(self, key):
        s = self.cache.get(str(key))
        return f"{s['files']} files • {human(s['bytes'])}" if s else "Counting files..."

    def set_target(self, key):
        self.config["target"] = key
        write_json(CONFIG_PATH, self.config)
        self.render_cards()

    def rename(self, ch):
        title = self.prompt("Rename channel", "New channel name:", initial=ch["title"])
        if title and title != ch["title"]:
            self.run_remote(self.syncer.rename(ch["id"], title[:128]))

    def create_channel(self):
        title = self.prompt("Create channel", "Name of the new private channel:")
        if title:
            self.run_remote(self.syncer.create(title[:128]))

    def run_remote(self, coro):
        if not (self.syncer and self.syncer.signed_in):
            coro.close()
            self.message("Not connected to Telegram yet.")
            return
        future = asyncio.run_coroutine_threadsafe(coro, self.syncer._loop)

        def done(f):
            if not f.cancelled() and f.exception():
                self.ui.put(lambda: self.message(f"Telegram refused: {f.exception()}"))

        future.add_done_callback(done)

    # called from the syncer thread
    def on_channels(self, channels):
        def apply():
            self.channels = channels
            self.render_cards()
        self.ui.put(apply)

    def on_stats(self, key, stats):
        def apply():
            self.cache[str(key)] = stats
            write_json(CACHE_PATH, self.cache)
            label = self.stat_labels.get(key)
            if label and label.winfo_exists():
                label.configure(text=self.stats_text(key))
        self.ui.put(apply)

    # tray and sync ------------------------------------------------

    def _start_tray(self):
        import pystray

        def post(func):
            return lambda icon, item: self.ui.put(func)

        menu = pystray.Menu(
            pystray.MenuItem("Open Dashboard", post(self.show), default=True),
            pystray.MenuItem("Open telidrive Folder", post(self.open_folder)),
            pystray.MenuItem("Quit", post(self.window.quit)))
        self.icon = pystray.Icon(APP_NAME, logo(64), "telidrive - Idle", menu)
        self.icon.run_detached()

    def set_status(self, state):
        def apply():
            self.state = state
            self.icon.title = f"telidrive - {state}"
            online = state in ("Idle", "Uploading...")
            if self.badge:
                self.badge.configure(text="● Connected • Live Sync" if online else f"● {state}")
                self.live.configure(text="Idle • Listening for changes"
                                    if state == "Idle" else state)
            if online and self.screen == "setup" and self.save_button \
                    and self.save_button.cget("state") == "disabled":
                self.show_home()
            elif state in ("Not signed in", "Offline", "Error") and self.save_button:
                self.save_button.configure(text="Save & Connect", state="normal")
        self.ui.put(apply)

    def notify(self, message):
        log.warning(message)
        try:
            self.icon.notify(message[:250], APP_NAME)
        except Exception:
            log.debug("Notification not shown", exc_info=True)

    def open_folder(self):
        ensure_folders(self.root_folder)
        if os.name == "nt":
            os.startfile(f"{self.drive}:\\" if self.drive else self.root_folder)
        else:
            subprocess.Popen(["xdg-open", str(self.root_folder)])

    async def ask(self, prompt, secret):
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def show():
            self.show()
            answer = self.prompt("telidrive sign-in", prompt, secret)
            try:
                loop.call_soon_threadsafe(
                    lambda: future.done() or future.set_result(answer))
            except RuntimeError:
                pass

        self.ui.put(show)
        return await future

    def _start_sync(self):
        if self.syncer:
            self.syncer.stop()
        self.channels = []
        self.syncer = Syncer(self.config, self.root_folder, self.synced,
                             self.ask, self.set_status, self.notify)
        self.syncer.on_channels, self.syncer.on_stats = self.on_channels, self.on_stats
        self.syncer.cache = self.cache
        self.syncer.start()

    def _apply_startup(self):
        try:
            set_startup(self.config.get("run_on_startup", True))
        except OSError as exc:
            self.notify(f"Could not update Windows startup: {exc}")


def main():
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    mutex = acquire_single_instance()
    if mutex is None:
        ctypes.windll.user32.MessageBoxW(
            None, "telidrive is already running. Look for it in the system tray.",
            APP_NAME, 0x40)
        return
    try:
        App().run()
    except Exception as exc:
        log.exception("Fatal error")
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(
                None, f"telidrive could not start:\n{exc}\n\nSee {LOG_PATH}", APP_NAME, 0x10)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
