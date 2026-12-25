"""Start the bridge and the observer outside the process tree of whoever asked for them.

A client ends a session by killing each process below it, found by parent ID, detached or not. On Windows the number
of a parent that exited also goes to a new process, so an orphan can turn up below another session later. A service
therefore never has the caller as its parent: on Windows it is born below the desktop shell, elsewhere below init."""

import os
import subprocess
import sys
import time

UNKNOWN = "unknown"  # the exit code of a process that is nobody's child here
OUTSIDE = False  # POSIX: the bridge has its own session already, and as the parent it can read an exit code
NO_WINDOW = 0x08000000
BREAKAWAY = 0x01000000
HANDOVER_SECONDS = 20
# Prints the PID and exits, so that init takes the service over at once.
_HANDOVER = ("import os,subprocess,sys\n"
             "p=subprocess.Popen(sys.argv[1:],stdin=0,stdout=2,stderr=2,start_new_session=True)\n"
             "sys.stdout.write(str(p.pid))\nsys.stdout.flush()\nos._exit(0)")


def start(command, *, log=subprocess.DEVNULL, cwd=None, env=None):
    """A handle with pid, poll and returncode. `log` takes the output of the service."""
    command = [str(part) for part in command]
    if os.name == "nt":
        return _below_shell(command, log, cwd, env) or _direct(command, log, cwd, env)
    return _direct(command, log, cwd, env) if OUTSIDE else _below_init(command, log, cwd, env)


def open_window(command, show):
    """Windows. Whether it started a program of the user, such as Studio, that must outlive the session that opened
    it. `show` is the first ShowWindow command."""
    return _below_shell(command, None, None, None, show) is not None


def _direct(command, log, cwd, env):
    options = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, cwd=cwd, env=env)
    if os.name != "nt":
        return subprocess.Popen(command, start_new_session=True, **options)
    from .mcp import windows_breakaway_allowed
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
    if windows_breakaway_allowed():
        try:
            return subprocess.Popen(command, creationflags=flags | BREAKAWAY, **options)
        except OSError as error:
            # An outer job may still refuse CREATE_BREAKAWAY_FROM_JOB.
            if getattr(error, "winerror", None) not in (5, 87, 1314):
                raise
    return subprocess.Popen(command, creationflags=flags, **options)


class Orphan:
    """A service below init. Only its parent could read an exit code."""

    def __init__(self, pid):
        self.pid, self.started, self.returncode = pid, time.time(), None

    def poll(self):
        if self.returncode is None:
            from .mcp import process_matches
            if not process_matches({"pid": self.pid, "started": self.started}):  # its PID can go to a later process
                self.returncode = UNKNOWN
        return self.returncode


def _below_init(command, log, cwd, env):
    handover = subprocess.run([sys.executable, "-I", "-S", "-c", _HANDOVER, *command], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=log, cwd=cwd, env=env, start_new_session=True,
                              timeout=HANDOVER_SECONDS)
    if handover.returncode or not handover.stdout.isdigit():
        return _direct(command, log, cwd, env)  # nothing was started, and this one raises the reason
    return Orphan(int(handover.stdout))


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _HANDLES = ctypes.POINTER(wintypes.HANDLE)

    class _StartupInfo(ctypes.Structure):  # STARTUPINFOEXW
        _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR), ("desktop", wintypes.LPWSTR),
                    ("title", wintypes.LPWSTR), ("x", wintypes.DWORD), ("y", wintypes.DWORD),
                    ("width", wintypes.DWORD), ("height", wintypes.DWORD), ("columns", wintypes.DWORD),
                    ("rows", wintypes.DWORD), ("fill", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("show", wintypes.WORD), ("reserved_size", wintypes.WORD), ("reserved_data", ctypes.c_void_p),
                    ("stdin", wintypes.HANDLE), ("stdout", wintypes.HANDLE), ("stderr", wintypes.HANDLE),
                    ("attributes", ctypes.c_void_p)]

    class _ProcessInformation(ctypes.Structure):
        _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                    ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]

    for _library, _name, _result, *_arguments in (
            (_kernel32, "GetCurrentProcess", wintypes.HANDLE),
            (_kernel32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD),
            (_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE),
            (_kernel32, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD),
            (_kernel32, "GetExitCodeProcess", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)),
            (_kernel32, "DuplicateHandle", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, _HANDLES,
             wintypes.DWORD, wintypes.BOOL, wintypes.DWORD),
            (_kernel32, "InitializeProcThreadAttributeList", wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD,
             wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)),
            (_kernel32, "UpdateProcThreadAttribute", wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
             ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p),
            (_kernel32, "DeleteProcThreadAttributeList", None, ctypes.c_void_p),
            (_kernel32, "CreateProcessW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
             ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
             ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInformation)),
            (_advapi32, "OpenProcessToken", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, _HANDLES),
            (_advapi32, "GetTokenInformation", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)),
            (_advapi32, "IsTokenRestricted", wintypes.BOOL, wintypes.HANDLE),
            (_user32, "GetShellWindow", wintypes.HWND),
            (_user32, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD))):
        _function = getattr(_library, _name)
        _function.restype, _function.argtypes = _result, _arguments

    class Service:
        """What a caller here reads of a subprocess.Popen. Nothing waits for a service or ends it by its handle."""

        def __init__(self, handle, pid):
            self._handle, self.pid, self.returncode = handle, pid, None

        def poll(self):
            if self.returncode is None and _kernel32.WaitForSingleObject(self._handle, 0) == 0:
                code = wintypes.DWORD()
                if _kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code)):
                    self.returncode = code.value
            return self.returncode

        def __del__(self, close=_kernel32.CloseHandle):
            close(self._handle)

    def _shell_pid():
        pid = wintypes.DWORD()
        window = _user32.GetShellWindow()
        if window:
            _user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
        return pid.value

    def _rights(process):
        """Logon session and integrity level. The two tokens of an administrator differ in both."""
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(process, 0x8, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        try:
            found = []
            for kind in (10, 25):  # TokenStatistics, TokenIntegrityLevel
                buffer, size = ctypes.create_string_buffer(256), wintypes.DWORD()
                if not _advapi32.GetTokenInformation(token, kind, buffer, 256, ctypes.byref(size)):
                    return None
                # AuthenticationId follows TokenId. The level is the last part of the SID at the end of the buffer.
                found.append(buffer.raw[8:16] if kind == 10 else buffer.raw[size.value - 4:size.value])
            return None if _advapi32.IsTokenRestricted(token) else tuple(found)
        finally:
            _kernel32.CloseHandle(token)

    def _below_shell(command, log, cwd, env, show=None):
        """None, with nothing started, when there is no shell here or the service would run with other rights.
        With `show` it is a window, not a service: it gets no log and its own console, if it uses one."""
        pid = _shell_pid()
        shell = pid and _kernel32.OpenProcess(0x10C0, False, pid)  # QUERY_LIMITED | CREATE_PROCESS | DUP_HANDLE
        if not shell:
            return None
        own, lent, attributes = _kernel32.GetCurrentProcess(), [], None
        try:
            rights = _rights(own)
            if rights is None or rights != _rights(shell):
                return None

            def lend(stream):
                # The child inherits from the parent it is given, so the shell holds a copy for a moment.
                copy = wintypes.HANDLE()
                if not _kernel32.DuplicateHandle(own, msvcrt.get_osfhandle(stream.fileno()), shell,
                                                 ctypes.byref(copy), 0, True, 2):  # DUPLICATE_SAME_ACCESS
                    raise ctypes.WinError(ctypes.get_last_error())
                lent.append(copy.value)
                return copy.value

            startup, given = _StartupInfo(cb=ctypes.sizeof(_StartupInfo), flags=1, show=show or 0), []
            flags = 0x80000 | 0x400  # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
            if show is None:
                with open(os.devnull, "r+b", buffering=0) as null:
                    startup.stdin = lend(null)
                    startup.stdout = startup.stderr = lend(null if log in (None, subprocess.DEVNULL) else log)
                startup.flags = 0x100  # STARTF_USESTDHANDLES
                flags |= subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                given.append((0x20002, (wintypes.HANDLE * 2)(*lent)))  # HANDLE_LIST
            size = ctypes.c_size_t()
            _kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
            buffer = ctypes.create_string_buffer(size.value)
            if not _kernel32.InitializeProcThreadAttributeList(buffer, 2, 0, ctypes.byref(size)):
                return None
            attributes = buffer
            given.append((0x20000, wintypes.HANDLE(shell)))  # PARENT_PROCESS
            for key, value in given:
                if not _kernel32.UpdateProcThreadAttribute(attributes, 0, key, ctypes.byref(value),
                                                           ctypes.sizeof(value), None, None):
                    return None
            startup.attributes = ctypes.cast(attributes, ctypes.c_void_p)
            block = ctypes.create_unicode_buffer("".join(
                f"{name}={value}\0" for name, value in sorted((os.environ if env is None else env).items(),
                                                              key=lambda item: item[0].upper())) + "\0")
            made = _ProcessInformation()
            if not _kernel32.CreateProcessW(None, ctypes.create_unicode_buffer(subprocess.list2cmdline(command)),
                                            None, None, show is None, flags, block, str(cwd or os.getcwd()),
                                            ctypes.byref(startup), ctypes.byref(made)):
                return None
            _kernel32.CloseHandle(made.thread)
            return Service(made.process, made.pid)
        except (OSError, ValueError):
            return None
        finally:
            if attributes is not None:
                _kernel32.DeleteProcThreadAttributeList(attributes)
            for handle in lent:
                _kernel32.DuplicateHandle(shell, handle, None, None, 0, False, 1)  # DUPLICATE_CLOSE_SOURCE
            _kernel32.CloseHandle(shell)
