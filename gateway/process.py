"""A child with bounded, interruptible stdio and process-tree cleanup."""
import ctypes
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_LINE = 8 * 1024 * 1024
_POLL = 0.1


class ClientError(Exception):
    pass


class Cancelled(Exception):
    pass


class WindowsJob:
    """Keep descendants under control even if the CLI exits before they do."""
    def __init__(self, pid):
        from ctypes import wintypes as w

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_processes", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_ulonglong * 6),
                        ("memory_limits", ctypes.c_size_t * 4)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, w.LPCWSTR)
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = (w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD)
        kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenProcess.restype = w.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        self.close_handle = kernel.CloseHandle
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            return
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        proc = kernel.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
        try:
            if (not proc or not kernel.SetInformationJobObject(
                    self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                    or not kernel.AssignProcessToJobObject(self.handle, proc)):
                self.close()
        finally:
            if proc:
                self.close_handle(proc)

    def close(self):
        if self.handle:
            self.close_handle(self.handle)
            self.handle = None


class Child:
    def __init__(self, command, cwd, env):
        options = {"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        self.proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **options)
        self.job = WindowsJob(self.proc.pid) if os.name == "nt" else None
        self.closed = threading.Event()
        self.lines = queue.Queue(maxsize=256)
        self.writes = queue.Queue(maxsize=128)
        self.reader = threading.Thread(target=self._read, name="gateway-cli-read", daemon=True)
        self.writer = threading.Thread(target=self._write, name="gateway-cli-write", daemon=True)
        self.reader.start()
        self.writer.start()

    @property
    def running(self):
        return not self.closed.is_set() and self.proc.poll() is None

    def _publish(self, line):
        while not self.closed.is_set():
            try:
                self.lines.put(line, timeout=_POLL)
                return
            except queue.Full:
                continue

    def _read(self):
        try:
            with self.proc.stdout as pipe:
                while not self.closed.is_set():
                    line = pipe.readline(MAX_LINE + 1)
                    if not line:
                        break
                    if len(line) > MAX_LINE:
                        self._publish(ClientError("Слишком длинная строка в stdout CLI."))
                        break
                    self._publish(line)
        except (OSError, ValueError):
            pass
        finally:
            self._publish(b"")

    def _write(self):
        try:
            with self.proc.stdin as pipe:
                while not self.closed.is_set():
                    try:
                        data = self.writes.get(timeout=_POLL)
                    except queue.Empty:
                        continue
                    if data is None:
                        return
                    pipe.write(data)
                    pipe.flush()
        except (OSError, ValueError):
            pass

    def send(self, data, eof=False):
        try:
            self.writes.put_nowait(data)
            if eof:
                self.writes.put_nowait(None)
        except queue.Full:
            raise ClientError("Переполнен буфер stdin CLI.") from None

    def read(self):
        try:
            value = self.lines.get(timeout=_POLL)
        except queue.Empty:
            if self.proc.poll() is None:
                return None
            # Reader may still be draining buffered stdout after exit.
            try:
                value = self.lines.get(timeout=0.3)
            except queue.Empty:
                return b""
        if isinstance(value, ClientError):
            raise value
        return value

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            if os.name == "nt":
                if self.proc.poll() is None:
                    windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
                    try:
                        subprocess.run([str(windows / "System32" / "taskkill.exe"),
                                        "/F", "/T", "/PID", str(self.proc.pid)], timeout=3,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=NO_WINDOW)
                    except (OSError, subprocess.SubprocessError):
                        pass
            else:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        finally:
            if self.job:
                self.job.close()
            if self.proc.poll() is None:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
            self.proc.wait(timeout=3)
            self.writer.join(timeout=0.3)
            self.reader.join(timeout=0.3)
