"""Fix the lobby crash in the running game, in memory only.

    python luahelperfix.py            show the state of the five sites
    python luahelperfix.py --apply    patch the running game
    python luahelperfix.py --undo     put the original code back

The bug (found and reproduced 8 December 2026): the game's interface scripts
are Lua, one Lua thread per piece of the interface. Every game function a
script calls finds a helper object for the calling thread and passes its
answer back through it. When a script hands a game function a value of the
wrong type (nil where a number belongs, say), the helper logs "Trying to
retrieve type X, found type Y" and then clears a "good" byte of its own
(helper+4). Nothing ever sets that byte again, and while it is clear the
helper drops every answer, though the game function still reports one. From
then on every game call from that script returns junk, and when the engine
next calls into the script it does so through the same helper, so the
script's handler runs with its arguments gone. In NTW3's lobby that handler
is OnPlayerJoined, ten arguments, and Lua crashes on the missing ones:
Napoleon.exe+0xBECED7, +0xBF1A0B or +0xBEEFD0. The error at line 90 of the
lobby script (a nil name, or no Steam id) is a symptom: by then the lobby's
game calls already return nothing.

The fix: the five places that clear the byte (one per type the helper reads:
number, string, userdata, boolean, table) become four NOPs each. The error is
still logged and the wrong value is still not read, so the game function
sees what it saw before; only the script's thread stays usable. Tested on
8 December 2026 against the reproduction: a lobby script that makes one
wrong call (PlayerIdFromSlot(nil)) froze and crashed the game within seconds
without the fix, and with the fix ran on with every helper good.

What is written, and where: into the memory of the running Napoleon.exe
process only, 20 bytes at five sites. Nothing is written to disk and no game
file is touched, so the patch is gone when the game exits and is applied
again at the next launch.

  1. Read 16 bytes around each site (8 before, the 4 to replace, 4 after) at
     this launch's load address and compare them with the stock bytes. Any
     difference and nothing is written.
  2. Suspend the game's threads, write four NOPs over each 4-byte instruction,
     resume. Each site is one whole instruction, so a thread stopped anywhere
     resumes on an instruction boundary either way.
  3. Read the sites back and report.

undo() writes the stock bytes back.

How it is applied: ladder_overlay.py calls apply() once per game process,
automatically, at the same moment as artilleryfix (the game on a menu or in a
lobby), before a lobby can have run. There is no prompt per launch; the terms
the player agrees to on first run (consent.py) state that the game's memory
is written in these two places.
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import sys

#: (offset of the replaced instruction, 8 stock bytes before it, the
#: instruction, 4 stock bytes after it). The 8 bytes before are the call to
#: the error report and the stack clean-up after it.
SITES = [
    (0xC55748, "e84bf9030083c40c", "c6460400", "5f8bc65e"),  # number:   mov byte [esi+4], 0
    (0xC557D2, "e8c1f8030083c414", "c6460400", "8bc65e83"),  # string:   mov byte [esi+4], 0
    (0xC55830, "e863f8030083c40c", "c6460400", "8bc65ec3"),  # userdata: mov byte [esi+4], 0
    (0xC5588D, "e806f8030083c40c", "c6460400", "5f8bc65e"),  # boolean:  mov byte [esi+4], 0
    (0xC558FC, "e897f7030083c414", "c6470400", "8b44240c"),  # table:    mov byte [edi+4], 0
]
NOPS = b"\x90" * 4

STOCK, PATCHED, UNKNOWN, NOT_RUNNING = "stock", "patched", "unknown", "not running"

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

#: VM_OPERATION | VM_READ | VM_WRITE | QUERY_INFORMATION | SUSPEND_RESUME
ACCESS = 0x0008 | 0x0010 | 0x0020 | 0x0400 | 0x0800
PAGE_EXECUTE_READWRITE = 0x40

k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.VirtualProtectEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, ctypes.POINTER(wt.DWORD)]
k32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.FlushInstructionCache.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t]
k32.CloseHandle.argtypes = [wt.HANDLE]
ntdll.NtSuspendProcess.argtypes = [wt.HANDLE]
ntdll.NtResumeProcess.argtypes = [wt.HANDLE]


def _read(h, addr, n):
    """Read n bytes of the game's memory, or b"" on failure."""
    buf = ctypes.create_string_buffer(n)
    got = ctypes.c_size_t(0)
    if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)):
        return b""
    return buf.raw[:got.value]


def _write_code(h, addr, data):
    """Write code into the game: make the range writable, write, put the
    protection back, flush the instruction cache."""
    old = wt.DWORD(0)
    if not k32.VirtualProtectEx(h, ctypes.c_void_p(addr), len(data),
                                PAGE_EXECUTE_READWRITE, ctypes.byref(old)):
        raise OSError(f"VirtualProtectEx at {addr:#x}: error {ctypes.get_last_error()}")
    try:
        n = ctypes.c_size_t(0)
        if (not k32.WriteProcessMemory(h, ctypes.c_void_p(addr), data, len(data), ctypes.byref(n))
                or n.value != len(data)):
            raise OSError(f"WriteProcessMemory at {addr:#x}: error {ctypes.get_last_error()}")
    finally:
        tmp = wt.DWORD(0)
        k32.VirtualProtectEx(h, ctypes.c_void_p(addr), len(data), old.value, ctypes.byref(tmp))
    k32.FlushInstructionCache(h, ctypes.c_void_p(addr), len(data))


def site_state(now, before, instr, after):
    """Which code 16 bytes read around a site hold: stock, patched or unknown."""
    if now == before + instr + after:
        return STOCK
    if now == before + NOPS + after:
        return PATCHED
    return UNKNOWN


def _sites(h, base):
    """[(address of the instruction, its stock 4 bytes, state)]"""
    out = []
    for rva, before, instr, after in SITES:
        b, i, a = bytes.fromhex(before), bytes.fromhex(instr), bytes.fromhex(after)
        now = _read(h, base + rva - len(b), len(b) + len(i) + len(a))
        out.append((base + rva, i, site_state(now, b, i, a)))
    return out


def _open(pid):
    """(pid, module base, process handle) for the running game; None where unavailable."""
    from lobby_memory import find_game, module_base
    if pid is None:
        pid, _ = find_game()
    if not pid:
        return None, None, None
    base = module_base(pid)
    if not base:
        return pid, None, None
    h = k32.OpenProcess(ACCESS, False, pid)
    return pid, base, h


def state(pid=None):
    """One of stock, patched, unknown or not running."""
    pid, base, h = _open(pid)
    if not h:
        return NOT_RUNNING if not pid else UNKNOWN
    try:
        kinds = {st for _a, _i, st in _sites(h, base)}
    finally:
        k32.CloseHandle(h)
    return kinds.pop() if len(kinds) == 1 else UNKNOWN


def apply(pid=None):
    """Patch the running game. (ok, message). Never raises."""
    try:
        pid, base, h = _open(pid)
        if not pid:
            return False, "Napoleon is not running"
        if not h:
            return False, f"could not open the game for writing (error {ctypes.get_last_error()})"
        try:
            sites = _sites(h, base)
            kinds = {st for _a, _i, st in sites}
            if kinds == {PATCHED}:
                return True, "already patched in memory"
            if kinds != {STOCK}:
                return False, "not every site holds the stock code; left alone: %s" % [st for _a, _i, st in sites]
            ntdll.NtSuspendProcess(h)
            try:
                for addr, _i, _st in sites:
                    _write_code(h, addr, NOPS)
            finally:
                ntdll.NtResumeProcess(h)
            after = {st for _a, _i, st in _sites(h, base)}
            if after != {PATCHED}:
                return False, f"written, but the sites read back as {sorted(after)}"
            return True, f"patched in memory: {len(SITES)} sites"
        finally:
            k32.CloseHandle(h)
    except Exception as e:                     # noqa: BLE001
        return False, f"failed: {e!r}"


def undo(pid=None):
    """Put the original code back. (ok, message). Never raises."""
    try:
        pid, base, h = _open(pid)
        if not h:
            return False, "Napoleon is not running or cannot be opened"
        try:
            sites = _sites(h, base)
            ntdll.NtSuspendProcess(h)
            try:
                for addr, instr, st in sites:
                    if st == PATCHED:
                        _write_code(h, addr, instr)
            finally:
                ntdll.NtResumeProcess(h)
            after = {st for _a, _i, st in _sites(h, base)}
            return after == {STOCK}, f"sites now {sorted(after)}"
        finally:
            k32.CloseHandle(h)
    except Exception as e:                     # noqa: BLE001
        return False, f"failed: {e!r}"


def main():
    """Command-line entry point: report, --apply or --undo."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo", action="store_true")
    args = ap.parse_args()
    if args.apply:
        ok, msg = apply()
    elif args.undo:
        ok, msg = undo()
    else:
        ok, msg = True, state()
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
