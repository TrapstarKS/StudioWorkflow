"""Studio windows on macOS through the Accessibility C API, and one graceful quit through NSRunningApplication.

No osascript, so no Automation prompt and no process per look. Reading windows needs Accessibility for the program
that runs StudioWorkflow. Asking whether it was granted never opens a prompt."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from functools import lru_cache

FRAMEWORKS = "/System/Library/Frameworks/"
BUNDLE = "com.Roblox.RobloxStudio"
UTF8 = 0x08000100
MESSAGE_SECONDS = 1.0
MAX_ITEMS = 1024
DIALOGS = ("AXDialog", "AXSystemDialog")


class NotTrusted(OSError):
    """macOS has not granted Accessibility to this program."""

    def __init__(self):
        super().__init__("macOS has not granted Accessibility to the program that runs StudioWorkflow. Allow it in "
                         "System Settings > Privacy & Security > Accessibility.")


@dataclass(frozen=True)
class Window:
    title: str
    blocked: bool  # a dialog, a window under a modal one, or one with a sheet


@lru_cache(maxsize=1)
def core_foundation():
    lib = ctypes.CDLL(FRAMEWORKS + "CoreFoundation.framework/CoreFoundation")
    ref, index = ctypes.c_void_p, ctypes.c_long
    for name, arguments, result in (
            ("CFRelease", [ref], None),
            ("CFGetTypeID", [ref], ctypes.c_ulong),
            ("CFStringGetTypeID", [], ctypes.c_ulong),
            ("CFArrayGetTypeID", [], ctypes.c_ulong),
            ("CFBooleanGetTypeID", [], ctypes.c_ulong),
            ("CFBooleanGetValue", [ref], ctypes.c_ubyte),
            ("CFArrayGetCount", [ref], index),
            ("CFArrayGetValueAtIndex", [ref, index], ref),
            ("CFArrayCreate", [ref, ctypes.POINTER(ref), index, ref], ref),
            ("CFStringCreateWithCString", [ref, ctypes.c_char_p, ctypes.c_uint32], ref),
            ("CFStringGetLength", [ref], index),
            ("CFStringGetMaximumSizeForEncoding", [index, ctypes.c_uint32], index),
            ("CFStringGetCString", [ref, ctypes.c_char_p, index, ctypes.c_uint32], ctypes.c_ubyte)):
        function = getattr(lib, name)
        function.argtypes, function.restype = arguments, result
    return lib


def cf_string(text):
    """The caller releases it."""
    value = core_foundation().CFStringCreateWithCString(None, text.encode("utf-8"), UTF8)
    if not value:
        raise OSError("Could not create a CoreFoundation string")
    return value


@lru_cache(maxsize=1)
def _accessibility():
    lib = ctypes.CDLL(FRAMEWORKS + "ApplicationServices.framework/ApplicationServices")
    ref = ctypes.c_void_p
    lib.AXIsProcessTrusted.argtypes, lib.AXIsProcessTrusted.restype = [], ctypes.c_ubyte
    lib.AXUIElementCreateApplication.argtypes = [ctypes.c_int]
    lib.AXUIElementCreateApplication.restype = ref
    lib.AXUIElementCreateSystemWide.argtypes, lib.AXUIElementCreateSystemWide.restype = [], ref
    lib.AXUIElementSetMessagingTimeout.argtypes = [ref, ctypes.c_float]
    lib.AXUIElementSetMessagingTimeout.restype = ctypes.c_int
    lib.AXUIElementCopyAttributeValue.argtypes = [ref, ref, ctypes.POINTER(ref)]
    lib.AXUIElementCopyAttributeValue.restype = ctypes.c_int
    return lib


def trusted():
    try:
        return bool(_accessibility().AXIsProcessTrusted())
    except (OSError, AttributeError):
        return False


# kAXErrorNoValue and kAXErrorAttributeUnsupported: the element answered that it has none.
_ABSENT = (-25212, -25205)


def _copy(element, name):
    """An attribute the caller releases, or None when the element has none."""
    key = cf_string(name)
    try:
        value = ctypes.c_void_p()
        status = _accessibility().AXUIElementCopyAttributeValue(element, key, ctypes.byref(value))
    finally:
        core_foundation().CFRelease(key)
    if status in _ABSENT:
        return None
    if status:
        raise OSError(f"Studio did not answer an Accessibility request ({name}, {status})")
    return value.value


def _text(element, name):
    value = _copy(element, name)
    if not value:
        return ""
    lib = core_foundation()
    try:
        if lib.CFGetTypeID(value) != lib.CFStringGetTypeID():
            return ""
        size = lib.CFStringGetMaximumSizeForEncoding(lib.CFStringGetLength(value), UTF8) + 1
        buffer = ctypes.create_string_buffer(size)
        if not lib.CFStringGetCString(value, buffer, size, UTF8):
            raise OSError(f"Unreadable Accessibility text ({name})")
        return buffer.value.decode("utf-8")
    finally:
        lib.CFRelease(value)


def _flag(element, name):
    value = _copy(element, name)
    if not value:
        return False
    lib = core_foundation()
    try:
        return lib.CFGetTypeID(value) == lib.CFBooleanGetTypeID() and bool(lib.CFBooleanGetValue(value))
    finally:
        lib.CFRelease(value)


def _each(element, name, read):
    """`read` of every item. The items belong to the array, so nothing keeps one after this returns."""
    value = _copy(element, name)
    if not value:
        return []
    lib = core_foundation()
    try:
        if lib.CFGetTypeID(value) != lib.CFArrayGetTypeID():
            raise OSError(f"Unexpected Accessibility value ({name})")
        count = lib.CFArrayGetCount(value)
        if not 0 <= count <= MAX_ITEMS:
            raise OSError(f"Too many Accessibility items ({name})")
        return [read(lib.CFArrayGetValueAtIndex(value, position)) for position in range(count)]
    finally:
        lib.CFRelease(value)


def _limit_waits(lib):
    # A limit on any other element covers that element only, and a stuck Studio would hold each window for 6 s.
    everything = lib.AXUIElementCreateSystemWide()
    if everything:
        try:
            lib.AXUIElementSetMessagingTimeout(everything, MESSAGE_SECONDS)
        finally:
            core_foundation().CFRelease(everything)


def _window(element):
    blocked = (_text(element, "AXSubrole") in DIALOGS or _flag(element, "AXModal")
               or "AXSheet" in _each(element, "AXChildren", lambda child: _text(child, "AXRole")))
    return Window(_text(element, "AXTitle"), blocked)


def windows(pid):
    """Windows of one process. A fullscreen window on another Space is not listed, so none proves nothing."""
    if not trusted():
        raise NotTrusted()
    lib = _accessibility()
    _limit_waits(lib)
    application = lib.AXUIElementCreateApplication(pid)
    if not application:
        raise OSError("Cannot inspect the Studio windows")
    try:
        found = _each(application, "AXWindows", _window)
    finally:
        core_foundation().CFRelease(application)
    if any(window.blocked for window in found):
        # One modal window holds every other window of the application.
        return [Window(window.title, True) for window in found]
    return found


@lru_cache(maxsize=1)
def _objc():
    ctypes.CDLL(FRAMEWORKS + "AppKit.framework/AppKit")
    lib = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    lib.objc_getClass.argtypes, lib.objc_getClass.restype = [ctypes.c_char_p], ctypes.c_void_p
    lib.sel_registerName.argtypes, lib.sel_registerName.restype = [ctypes.c_char_p], ctypes.c_void_p
    lib.objc_autoreleasePoolPush.argtypes, lib.objc_autoreleasePoolPush.restype = [], ctypes.c_void_p
    lib.objc_autoreleasePoolPop.argtypes, lib.objc_autoreleasePoolPop.restype = [ctypes.c_void_p], None
    return lib


def _send(lib, target, selector, result, *arguments):
    # objc_msgSend must be called through the exact signature of the method.
    kinds = [kind for kind, _ in arguments]
    call = ctypes.CFUNCTYPE(result, ctypes.c_void_p, ctypes.c_void_p, *kinds)(("objc_msgSend", lib))
    return call(target, lib.sel_registerName(selector), *(value for _, value in arguments))


def quit_application(pid):
    """Ask the Studio with this PID to quit, as Command+Q does. True when macOS sent the request."""
    lib = _objc()
    pool = lib.objc_autoreleasePoolPush()
    try:
        application = _send(lib, lib.objc_getClass(b"NSRunningApplication"),
                            b"runningApplicationWithProcessIdentifier:", ctypes.c_void_p, (ctypes.c_int, pid))
        if not application:
            return False
        bundle = _send(lib, application, b"bundleIdentifier", ctypes.c_void_p)
        name = _send(lib, bundle, b"UTF8String", ctypes.c_char_p) if bundle else None
        if name != BUNDLE.encode():
            raise OSError("The process to close is not Roblox Studio")
        return bool(_send(lib, application, b"terminate", ctypes.c_bool))
    finally:
        lib.objc_autoreleasePoolPop(pool)
