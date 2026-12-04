"""Two numbers about the running game, for the battle reports: how far its own
clock has run, and how much memory it holds.

    python gamestats.py        print both for the running game

What is read, and how. The game process is opened read-only
(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ). Nothing is written to it.

  tick    The game counts its own steps through a battle, about ten a second.
          The counter is a 4-byte number the game keeps behind one fixed
          pointer. Three small reads: six bytes of the game's code, to check
          this is the build the pointer is known for; the pointer; the number.
  mem_mb  The process's committed memory, from GetProcessMemoryInfo. No read
          of the game's memory at all.

Why: two reports of one battle give its speed (steps gained over seconds
passed), which says whether a battle lagged without guessing how long loading
took. The memory figure is to see whether slow battles are ones where the
game has grown large.

Either number is left out when it cannot be read; nothing here raises.
"""

import ctypes
import ctypes.wintypes as wt
import struct
import sys

from lobby_memory import (k32, _read, module_base, PROCESS_QUERY_INFORMATION,
                          PROCESS_VM_READ)

#: Where the game stores the pointer to its clock record, from the start of
#: Napoleon.exe, and where in that record the step counter sits.
CLOCK_POINTER = 0x11F8BC0
CLOCK_TICK = 0x14
#: The instruction that stores that pointer (mov [pointer], esi), and where it
#: is. If these six bytes are not this, it is another build and the pointer
#: means nothing there.
CLOCK_STORE = 0x1EE1A4
#: A battle of a week, at ten steps a second: anything above is not a reading.
TICK_MAX = 7 * 24 * 3600 * 10


class _Counters(ctypes.Structure):
    """PROCESS_MEMORY_COUNTERS_EX."""
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


def _u32(h, addr):
    b = _read(h, addr, 4)
    return struct.unpack("<I", b)[0] if len(b) == 4 else None


def _tick(h, base):
    """The game's step counter, or None."""
    store = _read(h, base + CLOCK_STORE, 6)
    want = b"\x89\x35" + struct.pack("<I", (base + CLOCK_POINTER) & 0xFFFFFFFF)
    if store != want:
        return None
    record = _u32(h, base + CLOCK_POINTER)
    if not record:
        return None
    tick = _u32(h, record + CLOCK_TICK)
    if tick is None or tick > TICK_MAX:
        return None
    return tick


def _mem_mb(h):
    """Committed memory of the process in megabytes, or None."""
    c = _Counters()
    c.cb = ctypes.sizeof(c)
    try:
        ok = k32.K32GetProcessMemoryInfo(h, ctypes.byref(c), c.cb)
    except Exception:                            # noqa: BLE001 - never fatal
        return None
    if not ok:
        return None
    return int(c.PrivateUsage // (1 << 20))


def read(pid):
    """{"tick": n, "mem_mb": n} for the game process, each only when read.

    Empty when there is no game, off Windows, or nothing could be read.
    """
    out = {}
    if sys.platform != "win32" or not pid:
        return out
    try:
        k32.K32GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD]
        k32.K32GetProcessMemoryInfo.restype = wt.BOOL
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            return out
        try:
            mem = _mem_mb(h)
            if mem:
                out["mem_mb"] = mem
            base = module_base(pid)
            if base:
                tick = _tick(h, base)
                if tick:
                    out["tick"] = tick
        finally:
            k32.CloseHandle(h)
    except Exception:                            # noqa: BLE001 - never fatal
        return {}
    return out


if __name__ == "__main__":
    from ladder_overlay import game_pid
    pid = game_pid()
    print("game pid:", pid)
    print(read(pid))
