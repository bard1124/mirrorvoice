"""One-click update from GitHub Releases.

check()   -> Release | None     (newer version for this platform, or None)
download() -> Path               (installer, SHA256-verified against the release's SHA256SUMS.txt)
install()                        (hands over to a detached installer, then the app must quit)

macOS:   a helper shell script waits for this process to exit, replaces the .app bundle from the
         DMG, clears quarantine and relaunches.
Windows: runs the Inno Setup installer silently; the installer relaunches the app.
Models, voice sample, transcripts and settings live in the data folder and are untouched.
Release files come from the normal download link (github.com/…/releases/download/…); when that
fails (some networks get 504 there while api.github.com works) the API asset endpoint is used.
Downloaded installers are removed after a successful macOS swap, and on every start any installer
for this version or older (Windows cannot delete its running setup.exe) is cleaned up.

Code patches: a release also carries update.json (signed: update.json.sig, Ed25519) naming the
runtime each platform's installer was built on and a small patch zip with just the app layer
(mirrorvoice package + images, a few MB instead of a 230 MB installer). When this bundle has the
same runtime, check() offers the patch; install() unpacks it into the data folder
(mirrorvoice.patches) and relaunches — the bundle itself is not touched. Anything else (another
runtime, no or a bad signature, a patch that failed here before) gets the full installer.

The relaunch after a patch: macOS has a shell script wait for this process and `open` the app.
Windows starts the app's own exe at once and tells it this process's id (AFTER_ENV); the new
process waits for this one to exit before it opens (take_over). Until 0.8.46 a hidden PowerShell
did the waiting and starting; users reported that the app closed after every update and never
came back (2026-12-02) — nothing of ours ran in between and nothing was logged, and a hidden
PowerShell started by another program is what security software stops. Each step of the
hand-over is now written to updates/update.log.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import APP_NAME, __version__, ed25519, patches
from .config import FROZEN, HOME, IS_MAC, IS_WIN
from .net import urlopen

REPO = "bard1124/mirrorvoice"
DEFAULT_FEED = f"https://api.github.com/repos/{REPO}/releases/latest"
FEED = os.environ.get("MIRRORVOICE_UPDATE_FEED", DEFAULT_FEED)
# The newest release's files by a fixed address: no need to ask the API first which release that is
LATEST = f"https://github.com/{REPO}/releases/latest/download/"
DOWNLOAD = f"https://github.com/{REPO}/releases/download/"
UPDATES = HOME / "updates"
UA = {"User-Agent": f"MirrorVoice/{__version__} (updater)", "Accept": "application/vnd.github+json"}
MANIFEST = "update.json"
# Windows, patch relaunch: the process id of the app that hands over, given to the one it starts.
# An environment variable, not an argument: bundled code older than this (it runs when a patch
# fails to start) ignores a variable, but would stop at an argument it does not know.
AFTER_ENV = "MIRRORVOICE_AFTER_EXIT"
HANDOVER_WAIT_S = 20.0  # how long the new process waits for the old one before it ends it
# Ed25519 key that signs update.json in the release workflow (secret PATCH_SIGNING_KEY)
PUBLIC_KEY = bytes.fromhex("118f8a36e11b4dfe2aea177f85bc575b7d7b1632b8fe4016fbdd3dde50dfefa4")


@dataclass
class Release:
    version: str
    notes: str
    page: str
    asset_name: str
    asset_url: str
    size: int
    sha256: str  # "" if the release has no SHA256SUMS.txt
    asset_api_url: str = ""  # API asset endpoint: fallback when the download link fails
    kind: str = "full"  # "full" installer | "patch" (app layer only)
    runtime: str = ""  # patch: the runtime it was made for
    full_size: int = 0  # patch: the installer's size, to show what was saved


def _ver(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def _asset_pattern() -> re.Pattern:
    if IS_MAC:
        return re.compile(r"macos-arm64\.dmg$")
    if IS_WIN:
        return re.compile(r"windows-x64-setup\.exe$")
    return re.compile(r"$^")


def _get(url: str, timeout: float = 15) -> bytes:
    if url.startswith("file://"):
        return Path(url[7:]).read_bytes()
    with urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def _sources(url: str, api_url: str = "") -> list[tuple[str, dict]]:
    """Where to fetch a release file: the download link first, then the API asset endpoint."""
    out = [(url, {"User-Agent": UA["User-Agent"]})]
    if api_url:
        out.append((api_url, {"User-Agent": UA["User-Agent"], "Accept": "application/octet-stream"}))
    return out


def _open_first(sources: list[tuple[str, dict]], timeout: float):
    """Response of the first source that answers; the first source's error if none does."""
    first: Exception | None = None
    for url, headers in sources:
        try:
            return urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)
        except Exception as e:  # noqa: BLE001 — HTTP 5xx/4xx, timeout, refused: try the next source
            first = first or e
    assert first is not None
    raise first


def _get_asset(asset: dict, timeout: float = 15) -> bytes:
    url = asset["browser_download_url"]
    if url.startswith("file://"):
        return _get(url)
    with _open_first(_sources(url, asset.get("url", "")), timeout) as r:
        return r.read()


def platform_tag() -> str:
    return "macos-arm64" if IS_MAC else "windows-x64" if IS_WIN else ""


def _both(get_body: Callable[[], bytes], get_sig: Callable[[], bytes]) -> dict | None:
    """update.json and its signature, fetched side by side; the manifest when the signature checks out."""
    with ThreadPoolExecutor(2) as pool:
        b, g = pool.submit(get_body), pool.submit(get_sig)
        body, sig = b.result(), g.result()
    try:
        signature = bytes.fromhex(sig.decode().strip())
    except ValueError:
        return None
    if not ed25519.verify(PUBLIC_KEY, body, signature):
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def manifest(assets: list[dict]) -> dict | None:
    """The release's update.json when its signature checks out, else None."""
    man = next((a for a in assets if a["name"] == MANIFEST), None)
    sig = next((a for a in assets if a["name"] == MANIFEST + ".sig"), None)
    if not man or not sig:
        return None
    return _both(lambda: _get_asset(man), lambda: _get_asset(sig))


def _latest_manifest() -> dict | None:
    """The newest release's signed update.json by its fixed address (None: not there, unsigned,
    offline — or the feed was pointed somewhere else, as the tests do)."""
    if FEED != DEFAULT_FEED:
        return None
    try:
        return _both(lambda: _get(LATEST + MANIFEST), lambda: _get(LATEST + MANIFEST + ".sig"))
    except Exception:  # noqa: BLE001 — the release list is asked as well
        return None


def _patch_offer(data: dict, version: str, full: dict, m: dict | None = None) -> Release | None:
    """The release's code patch when it fits this bundle's runtime. m = its manifest if already fetched."""
    runtime = patches.bundle_info().get("runtime", "")
    if not runtime or version in patches.bad_versions():
        return None
    assets = data.get("assets", [])
    if not m or m.get("version") != version:
        m = manifest(assets)
    if not m or m.get("version") != version:
        return None
    plat = (m.get("platforms") or {}).get(platform_tag()) or {}
    patch = m.get("patch") or {}
    if plat.get("runtime") != runtime or not patch.get("name") or len(patch.get("sha256", "")) != 64:
        return None
    a = next((x for x in assets if x["name"] == patch["name"]), None)
    if not a:
        return None
    return Release(version, data.get("body", "") or "", data.get("html_url", ""), a["name"],
                   a["browser_download_url"], int(patch.get("size") or a.get("size", 0)), patch["sha256"].lower(),
                   a.get("url", ""), kind="patch", runtime=runtime, full_size=int(full.get("size", 0)))


def _from_manifest(m: dict) -> Release | None:
    """The update a signed manifest describes, without the release list (api.github.com answers
    60 questions an hour per address, and not at all on some networks): the manifest names the
    files, their sizes and checksums; only the release notes are missing."""
    version = str(m.get("version", ""))
    plat = (m.get("platforms") or {}).get(platform_tag()) or {}
    inst = plat.get("installer") or {}
    if _ver(version) <= _ver(__version__):
        return None
    base, page = f"{DOWNLOAD}v{version}/", f"https://github.com/{REPO}/releases/tag/v{version}"
    patch = m.get("patch") or {}
    runtime = patches.bundle_info().get("runtime", "")
    if runtime and plat.get("runtime") == runtime and version not in patches.bad_versions() \
            and patch.get("name") and len(patch.get("sha256", "")) == 64:
        return Release(version, "", page, patch["name"], base + patch["name"], int(patch.get("size", 0)),
                       patch["sha256"].lower(), kind="patch", runtime=runtime, full_size=int(inst.get("size", 0)))
    if not inst.get("name"):
        return None
    return Release(version, "", page, inst["name"], base + inst["name"], int(inst.get("size", 0)),
                   str(inst.get("sha256", "")).lower())


def check() -> Release | None:
    """Newest release if it is newer than this build: its code patch when that fits this bundle,
    else its installer for this platform.

    The release list and the newest release's signed manifest are asked for at the same time
    (three requests side by side, ~1 s; one after the other they took ~3 s before the window
    appeared). If the list cannot be had, the manifest alone is enough."""
    with ThreadPoolExecutor(2) as pool:
        feed, early = pool.submit(lambda: json.loads(_get(FEED))), pool.submit(_latest_manifest)
        m = early.result()
        try:
            data = feed.result()
        except Exception:  # noqa: BLE001 — rate-limited or unreachable
            if m is None:
                raise
            return _from_manifest(m)
    tag = data.get("tag_name", "")
    if _ver(tag) <= _ver(__version__):
        return None
    pat = _asset_pattern()
    assets = data.get("assets", [])
    inst = next((a for a in assets if pat.search(a["name"])), None)
    if not inst:
        return None
    try:
        rel = _patch_offer(data, tag.lstrip("v"), inst, m)
    except Exception:  # noqa: BLE001 — any trouble with the patch: offer the installer
        rel = None
    if rel:
        return rel
    sha = ""
    sums = next((a for a in assets if a["name"] == "SHA256SUMS.txt"), None)
    if sums:
        for line in _get_asset(sums).decode().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].lstrip("*") == inst["name"]:
                sha = parts[0].lower()
    return Release(tag.lstrip("v"), data.get("body", "") or "", data.get("html_url", ""),
                   inst["name"], inst["browser_download_url"], int(inst.get("size", 0)), sha,
                   inst.get("url", ""))


def check_async(cb: Callable[[Release | None, str], None]) -> None:
    """cb(release, error) on a worker thread; offline / rate-limited -> (None, message)."""
    def work():
        try:
            cb(check(), "")
        except Exception as e:  # noqa: BLE001 — offline is normal for this app
            cb(None, str(e))
    threading.Thread(target=work, daemon=True, name="update-check").start()


class UpdateBusy(RuntimeError):
    """Another MirrorVoice process is downloading the update right now."""


@contextlib.contextmanager
def _download_lock():
    """One download at a time across processes. Two (the app opened again during a slow command-line
    update) wrote the same .part file; the loser failed with "No such file … .part -> .dmg"."""
    UPDATES.mkdir(parents=True, exist_ok=True)
    f = open(UPDATES / "download.lock", "a+")
    try:
        if IS_WIN:
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise UpdateBusy("另一个翻了么窗口正在下载这个更新，下载完会自动安装并重新打开翻了么，请稍候。") from None
    try:
        yield
    finally:
        try:
            if IS_WIN:
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()  # closing releases flock on macOS


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def download(rel: Release, progress: Callable[[int, int], None], cancel: threading.Event | None = None) -> Path:
    with _download_lock():
        dest = UPDATES / rel.asset_name
        if dest.exists() and rel.sha256 and _sha256(dest) == rel.sha256:
            progress(dest.stat().st_size, dest.stat().st_size)  # finished by an earlier run
            return dest
        return _download(rel, dest, progress, cancel)


def _download(rel: Release, dest: Path, progress: Callable[[int, int], None], cancel: threading.Event | None) -> Path:
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    if rel.asset_url.startswith("file://"):
        src = Path(rel.asset_url[7:])
        total = src.stat().st_size
        with open(src, "rb") as fi, open(part, "wb") as fo:
            done = 0
            while chunk := fi.read(1 << 20):
                fo.write(chunk)
                h.update(chunk)
                done += len(chunk)
                progress(done, total)
    else:
        with _open_first(_sources(rel.asset_url, rel.asset_api_url), 60) as r, open(part, "wb") as fo:
            total = int(r.headers.get("Content-Length") or rel.size or 0)
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise RuntimeError("已取消")
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fo.write(chunk)
                h.update(chunk)
                done += len(chunk)
                progress(done, total)
    if rel.sha256 and h.hexdigest() != rel.sha256:
        part.unlink(missing_ok=True)
        raise RuntimeError("下载的安装包校验失败（SHA256 不一致），已删除，请重试")
    part.replace(dest)
    return dest


INSTALLER_SUFFIXES = (".dmg", ".exe", ".zip")


def cleanup_downloads(stale_part_hours: float = 24) -> list[str]:
    """Delete installers for this version or older, and abandoned partial downloads."""
    removed: list[str] = []
    if not UPDATES.is_dir():
        return removed
    now = time.time()
    for f in UPDATES.iterdir():
        try:
            if f.suffix.lower() in INSTALLER_SUFFIXES and _ver(f.name) <= _ver(__version__):
                f.unlink()
            elif f.name.endswith(".part") and now - f.stat().st_mtime > stale_part_hours * 3600:
                f.unlink()
            else:
                continue
            removed.append(f.name)
        except OSError:  # still open (e.g. the Windows installer is finishing): next start
            pass
    return removed


# after a patch: wait for this process, stop any other window of the app still running the old code
# (asking it to quit is refused while it lives in the menu bar; `open` would only bring it forward),
# then start the app again
RELAUNCH_MAC = r"""
while kill -0 "$1" 2>/dev/null; do sleep 0.3; done
BIN="$2/Contents/MacOS/"
if pgrep -f "$BIN" >/dev/null; then
  pkill -TERM -f "$BIN"
  for i in $(seq 1 20); do pgrep -f "$BIN" >/dev/null || break; sleep 0.5; done
  pkill -KILL -f "$BIN"
  sleep 0.5
fi
open "$2"
"""


def _relaunch_after_exit() -> None:
    """Start the app again once this process has quit (a patch takes effect on the next start)."""
    pid = os.getpid()
    env = {k: v for k, v in os.environ.items() if k != patches.ENV}  # the new start decides for itself
    if IS_MAC:
        target = current_app_bundle()
        if target is None:
            return
        subprocess.Popen(["/bin/sh", "-c", RELAUNCH_MAC, "relaunch", str(pid), str(target)], env=env,
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    elif IS_WIN:
        _start_successor(pid, env)


def _start_successor(pid: int, env: dict) -> None:
    """Windows: start the app's exe now; it waits for process `pid` (this one) to exit (take_over)."""
    gui = Path(sys.executable).with_name("MirrorVoice.exe")  # not the CLI twin
    env = dict(env)
    env[AFTER_ENV] = str(pid)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # an instance of its own, not a worker process of this one
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen([str(gui)], cwd=str(gui.parent), creationflags=flags, env=env, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _note(f"relaunch: started {gui.name}; it waits for pid {pid} to exit")
    except OSError as e:
        _note(f"relaunch: could not start {gui}: {e}")


def _note(msg: str) -> None:
    """A line in updates/update.log (the 诊断包 carries it): how far a hand-over got."""
    try:
        UPDATES.mkdir(parents=True, exist_ok=True)
        with open(UPDATES / "update.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%c')} {msg}\n")
    except OSError:
        pass


def take_over() -> None:
    """Called first thing at every start. Started by the app that just unpacked a patch (Windows):
    wait for it to exit — ending it if it will not go — and stop any other window still running
    the old code, then go on to open as usual. Never raises: a start is not held up by this."""
    raw = os.environ.pop(AFTER_ENV, "")
    if not raw:
        return
    os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)  # (not for what this process starts itself)
    if not IS_WIN or not raw.isdigit():
        return
    try:
        t0 = time.time()
        how = wait_for_exit(int(raw), HANDOVER_WAIT_S)
        stopped = []
        if FROZEN:  # (from source the "app" is python.exe: other Pythons are none of our business)
            for other in instances_of(Path(sys.executable).with_name("MirrorVoice.exe")):
                if other != int(raw) and wait_for_exit(other, 0) == "stopped":
                    stopped.append(other)
        _note(f"handover: pid {raw} {how} after {time.time() - t0:.1f}s; other windows stopped: {stopped}; opening")
    except Exception as e:  # noqa: BLE001
        _note(f"handover: failed while waiting for pid {raw}: {e!r}; opening anyway")


_SYNCHRONIZE, _TERMINATE, _QUERY_LIMITED = 0x00100000, 0x0001, 0x1000


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.TerminateProcess.restype = wintypes.BOOL
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def wait_for_exit(pid: int, timeout: float) -> str:
    """Windows: 'gone' — the process has exited (or does within timeout seconds, or never was);
    'stopped' — still running after that, and ended; 'left' — still running and not ours to end."""
    k = _kernel32()
    h = k.OpenProcess(_SYNCHRONIZE | _TERMINATE, False, pid)
    if not h:
        return "gone"
    try:
        if k.WaitForSingleObject(h, int(timeout * 1000)) == 0:  # WAIT_OBJECT_0
            return "gone"
        if k.TerminateProcess(h, 1):
            k.WaitForSingleObject(h, 5000)
            return "stopped"
        return "left"
    finally:
        k.CloseHandle(h)


def instances_of(exe: Path) -> list[int]:
    """Windows: the ids of the processes running this very executable, this process aside."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    k = _kernel32()
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for walk in (k.Process32FirstW, k.Process32NextW):
        walk.restype = wintypes.BOOL
        walk.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    def same(path: str) -> str:  # (one spelling for both: case, slashes, links)
        return os.path.normcase(os.path.realpath(path))

    want, name, me, found = same(str(exe)), exe.name.lower(), os.getpid(), []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = k.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            pid = entry.th32ProcessID
            if pid != me and entry.szExeFile.lower() == name:
                h = k.OpenProcess(_QUERY_LIMITED, False, pid)
                if h:
                    buf, n = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
                    if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) and same(buf.value) == want:
                        found.append(pid)
                    k.CloseHandle(h)
            more = k.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k.CloseHandle(snap)
    return found


def can_self_install() -> bool:
    return FROZEN and (IS_MAC or IS_WIN)


def current_app_bundle() -> Path | None:
    """…/翻了么.app when running from the macOS bundle."""
    p = Path(sys.executable).resolve()
    for parent in p.parents:
        if parent.suffix == ".app":
            return parent
    return None



# What the bundle was called before the app got its present name. A full update puts the new app
# inside the folder it finds, so an older install keeps the old name in Finder and the Dock.
OLD_BUNDLE_NAMES = ("镜声.app",)

# args: pid of the app, the bundle now, the bundle after, "norelaunch" to leave it closed
RENAME_MAC = r"""
for i in $(seq 1 60); do kill -0 "$1" 2>/dev/null || break; sleep 0.25; done
if [ ! -e "$3" ] && mv "$2" "$3"; then NOW="$3"; else NOW="$2"; fi
[ "$4" = "norelaunch" ] || open "$NOW"
"""


def renamed_bundle(bundle: Path | None, marker: Path) -> Path | None:
    """Where a bundle still carrying an old name should move to, or None to leave it alone: it has
    another name (the user's choice), the new name is taken, the folder is read-only (run from the
    disk image), another window of the app is open, or it was tried before."""
    if bundle is None or bundle.name not in OLD_BUNDLE_NAMES or marker.exists():
        return None
    new = bundle.with_name(f"{APP_NAME}.app")
    if new.exists() or not os.access(bundle.parent, os.W_OK):
        return None
    others = subprocess.run(["pgrep", "-f", f"{bundle}/Contents/MacOS/"], capture_output=True, text=True).stdout
    if any(int(pid) != os.getpid() for pid in others.split()):
        return None
    return new


def adopt_new_name() -> bool:
    """Rename a bundle installed under the app's old name, once. True: the app is being started
    again from its new place and this process must exit now."""
    if not (FROZEN and IS_MAC):
        return False
    marker = HOME / "bundle-renamed"
    try:
        bundle = current_app_bundle()
        new = renamed_bundle(bundle, marker)
        if new is None:
            return False
        marker.write_text(f"{bundle} -> {new}\n", encoding="utf-8")  # a failed try is not repeated at every start
        subprocess.Popen(["/bin/sh", "-c", RENAME_MAC, "rename", str(os.getpid()), str(bundle), str(new)],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 — a name is not worth a failed start
        return False
    return True


MAC_SCRIPT = r"""#!/bin/bash
# MirrorVoice updater: wait for the app to quit, swap the bundle from the DMG, relaunch.
PID="$1"; DMG="$2"; TARGET="$3"; LOG="$4"
exec >>"$LOG" 2>&1
echo "$(date) update start pid=$PID target=$TARGET"
for i in $(seq 1 120); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
# Any other window of the app still running would keep the old code in memory after the swap
# (and `open` would only bring it to the front): ask it to quit, then stop it.
BIN="$TARGET/Contents/MacOS/"
if pgrep -f "$BIN" >/dev/null; then
  echo "$(date) other instances running: asking them to quit"
  [ -z "$MIRRORVOICE_TEST_NO_OSASCRIPT" ] && osascript -e 'tell application id "io.github.mirrorvoice" to quit' >/dev/null 2>&1
  for i in $(seq 1 40); do pgrep -f "$BIN" >/dev/null || break; sleep 0.5; done
  if pgrep -f "$BIN" >/dev/null; then echo "still running (a dialog open?): stopping"; pkill -TERM -f "$BIN"; sleep 2; pkill -KILL -f "$BIN"; fi
fi
MNT=$(hdiutil attach -nobrowse -readonly "$DMG" | awk -F'\t' '/\/Volumes\//{print $NF}' | tail -1)
SRC=$(ls -d "$MNT"/*.app | head -1)
if [ -z "$SRC" ]; then echo "no .app in dmg"; hdiutil detach "$MNT" -quiet; exit 1; fi
STAGE="$TARGET.new"
rm -rf "$STAGE" && ditto "$SRC" "$STAGE" || { echo "copy failed"; hdiutil detach "$MNT" -quiet; exit 1; }
hdiutil detach "$MNT" -quiet
xattr -dr com.apple.quarantine "$STAGE" 2>/dev/null
rm -rf "$TARGET.old" && mv "$TARGET" "$TARGET.old" && mv "$STAGE" "$TARGET" && rm -rf "$TARGET.old" || { echo "swap failed"; exit 1; }
rm -f "$DMG"   # installed: the 200 MB installer is no longer needed
rm -rf "$(dirname "$0")"
if [ "$5" = "norelaunch" ]; then echo "$(date) replaced (no relaunch)"; exit 0; fi
echo "$(date) replaced; relaunching"
open "$TARGET"
"""


def install(installer: Path, rel: Release | None = None) -> None:
    """Start the hand-over; the caller must quit the app right after this returns."""
    if not can_self_install():
        raise RuntimeError("从源码运行时不能自动安装，请用 git pull 更新")
    log = UPDATES / "update.log"
    if installer.suffix.lower() == ".zip":  # code patch: unpack it, start again (the bundle stays)
        version = rel.version if rel else ".".join(map(str, _ver(installer.name)))
        runtime = rel.runtime if rel and rel.runtime else patches.bundle_info().get("runtime", "")
        patches.install(installer, version, runtime)
        installer.unlink(missing_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%c')} patch {version} unpacked for runtime {runtime}\n")
        if not os.environ.get("MIRRORVOICE_UPDATE_NO_RELAUNCH"):
            _relaunch_after_exit()
        return
    if IS_MAC:
        target = current_app_bundle()
        if target is None:
            raise RuntimeError("找不到当前应用位置")
        script = Path(tempfile.mkdtemp(prefix="tc-update-")) / "update.sh"
        script.write_text(MAC_SCRIPT)
        script.chmod(0o755)
        relaunch = "norelaunch" if os.environ.get("MIRRORVOICE_UPDATE_NO_RELAUNCH") else "relaunch"
        subprocess.Popen(["/bin/bash", str(script), str(os.getpid()), str(installer), str(target), str(log),
                          relaunch],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    elif IS_WIN:
        # /SILENT shows a small progress window; the installer closes us and relaunches the app
        subprocess.Popen([str(installer), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                          "/CLOSEAPPLICATIONS", f"/LOG={log}"],
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
