"""Who waits for the processor. Each process of this package runs for a few milliseconds and somebody waits for it."""

import os


def _kernel():
    import ctypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = kernel.GetCurrentThread.restype = ctypes.c_void_p
    kernel.GetPriorityClass.argtypes = (ctypes.c_void_p,)
    kernel.SetPriorityClass.argtypes = ctypes.c_void_p, ctypes.c_uint32
    kernel.SetThreadPriority.argtypes = ctypes.c_void_p, ctypes.c_int
    return kernel


def ask_for_turns():
    """Windows only: a little above normal. On a PC with every core busy, a normal process can wait more than two
    seconds for its next turn, and a saved script or a call waits with it. One started below normal stays there.
    Programs that this process starts are normal again."""
    if os.name == "nt":
        kernel = _kernel()
        process = kernel.GetCurrentProcess()
        if kernel.GetPriorityClass(process) == 0x20:  # NORMAL_PRIORITY_CLASS
            kernel.SetPriorityClass(process, 0x8000)  # ABOVE_NORMAL_PRIORITY_CLASS


def yield_turns():
    """Takes this thread back to what it would have without ask_for_turns: nobody waits for what it does."""
    if os.name == "nt":
        kernel = _kernel()
        kernel.SetThreadPriority(kernel.GetCurrentThread(), -2)  # THREAD_PRIORITY_LOWEST
