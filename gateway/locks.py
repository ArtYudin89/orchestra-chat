"""Exclusive Kimi and gateway-state leases backed by OS file locks."""
from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

STALE_SECONDS = 300
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
KIMI_PROVIDER = "kimi"


class ProviderBusy(Exception):
    pass


def pid_alive(pid):
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID absent
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # signalled means exited
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def read_lock(path):
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}


@contextmanager
def serialized(path):
    # Leave this inode in place. Removing it could give another process a
    # different inode with an independent advisory lock.
    with path.open("a+b") as guard:
        guard.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)


class ProviderLocks:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def path(self, provider):
        if not re.fullmatch(r"[a-z0-9_-]+", provider):
            raise ValueError("Invalid provider")
        return self.directory / (provider + ".lock")

    def busy(self, provider):
        path = self.path(provider)
        if not path.is_file():
            return False
        record = read_lock(path)
        if type(record.get("pid")) is int:
            return pid_alive(record["pid"])
        try:
            return time.time() - path.stat().st_mtime < STALE_SECONDS
        except FileNotFoundError:
            return False

    def acquire(self, provider, owner):
        path = self.path(provider)
        with serialized(path.with_suffix(".guard")):
            try:
                fd = self._create(path)
            except FileExistsError:
                if self.busy(provider):
                    raise ProviderBusy from None
                path.unlink(missing_ok=True)
                fd = self._create(path)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    json.dump({"pid": os.getpid(), "owner": owner, "provider": provider,
                               "created_at": time.time()}, output)
            except BaseException:
                path.unlink(missing_ok=True)
                raise

    @staticmethod
    def _create(path):
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)

    def release(self, provider, owner):
        path = self.path(provider)
        with serialized(path.with_suffix(".guard")):
            record = read_lock(path)
            if record.get("pid") == os.getpid() and record.get("owner") == owner:
                path.unlink(missing_ok=True)


def kimi_busy(directory):
    return any(pid_alive(read_lock(path).get("pid")) for path in directory.glob("*.lock"))


def clean_droid_settings(directory=None):
    if os.name != "nt":
        return
    folder = Path(directory or tempfile.gettempdir())
    candidates = []
    for pattern in ("peer-droid-settings-*.json", "peer-glm-settings-*.json"):
        for path in folder.glob(pattern):
            try:
                if time.time() - path.stat().st_mtime >= STALE_SECONDS:
                    candidates.append(path)
            except OSError:
                continue
    if not candidates:
        return
    from pathlib import PureWindowsPath
    windows = PureWindowsPath(os.environ.get("SystemRoot", r"C:\Windows"))
    try:
        listing = subprocess.run([str(windows / "System32" / "tasklist.exe"),
                                  "/FI", "IMAGENAME eq droid.exe", "/FO", "CSV", "/NH"],
                                 capture_output=True, timeout=5, creationflags=NO_WINDOW, check=True)
    except (OSError, subprocess.SubprocessError):
        return  # Unconfirmed ownership; retain the files.
    # A conservative check also handles localized informational messages.
    if b'"droid.exe"' in listing.stdout.lower():
        return
    for path in candidates:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
