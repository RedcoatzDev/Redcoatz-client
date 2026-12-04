"""Install the army hook into the game's data folder: the lobby's half of the
Armies menu.

    python armyhook.py            report what is installed
    python armyhook.py --apply    install (or update) the hook
    python armyhook.py --restore  remove it

What is placed where: two files, both under

    <game>/data/ui/frontend ui/

  mp_battle3.main_panel.luac               ours: gamefiles/mp_battle3.main_panel.luac,
                                           shipped with this client
  mp_battle3.main_panel.redcoatz-original  NTW3's own lobby script, copied out of
                                           the player's own ui.9601.pack

The engine looks for loose files under data/ before it looks inside packs, so
ours is read in place of the lobby script in the pack. Ours runs NTW3's script
first, from the copy beside it, and then adds what the Armies menu needs (see
the comments in the file itself and armies.py). No pack is modified and
nothing of the mod is shipped with Redcoatz. --restore deletes both files and
the pack's script is read again.

It is only installed on the NTW3 it was tried on: the newest launcher is 9.6
and the lobby script in the pack is byte for byte the one in TESTED. On any
other NTW3 both files are taken out, so a new version of the mod never runs
behind an old copy of its own lobby script. A loose lobby script that is not
ours is left alone and nothing is installed.

How it is installed: like the results hook (postbattle_hook.py). The client
calls apply() before every launch without a separate prompt, never while the
game is running, and never fatally. The engine reads a script once for the
life of the process, so nothing is changed under a running game.

A loose script is not a pack, so it is not on the pack list players must
match to play together.
"""

import argparse
import hashlib
import os
import struct
import sys

import postbattle_hook

HERE = os.path.dirname(os.path.abspath(__file__))

#: Where the game looks for the lobby script, under data/, and the copy of
#: NTW3's own script that ours runs first.
REL = os.path.join("ui", "frontend ui", "mp_battle3.main_panel.luac")
ORIGINAL_REL = os.path.join("ui", "frontend ui", "mp_battle3.main_panel.redcoatz-original")

#: What we install. Inside the built exe the file travels as data beside the
#: modules (see build.py), so the same relative path works frozen or not.
SOURCE = os.path.join(getattr(sys, "_MEIPASS", HERE), "gamefiles",
                      "mp_battle3.main_panel.luac")

#: The pack NTW3 9.6 keeps its lobby script in, under data/, and the script's
#: name inside it.
PACK_REL = os.path.join("NTW3", "Version96", "Graphics", "ui.9601.pack")
PACK_ENTRY = "ui\\frontend ui\\mp_battle3.main_panel.luac"

#: The launcher of the NTW3 the hook was tried on.
LAUNCHER = "ntw3 v9.6.exe"

#: SHA-256 of every lobby script the hook has been run against in the game.
#: 9.6 and 9.6.1 share this one (ui.9601.pack, read on 3 December 2026).
TESTED = {
    "7d5f0059a3f65ce3491184040e126351d5aee8b9fa94f395559ed2610d798ff3",
}

#: Any file of ours at REL carries this, whichever build wrote it.
MARK = b"REDCOATZ ARMY"

INSTALLED, OUTDATED, FOREIGN, MISSING, UNSUPPORTED = (
    "installed", "outdated", "foreign", "missing", "unsupported")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def pack_entry(pack, name):
    """The bytes of one file inside an NTW .pack (PFH0 or PFH3), or None.

    Only the index is walked: a size and a zero-ended name per file, the
    files' bytes following in the same order.
    """
    try:
        with open(pack, "rb") as f:
            head = f.read(0x20)
            if head[:4] == b"PFH3":
                start = 0x20
            elif head[:4] == b"PFH0":
                start = 0x18
            else:
                return None
            count, index_size = struct.unpack_from("<II", head, 0x10)
            f.seek(start)
            index = f.read(index_size)
            at, data = 0, start + index_size
            for _ in range(count):
                size = struct.unpack_from("<I", index, at)[0]
                end = index.index(b"\0", at + 4)
                if index[at + 4:end].decode("latin-1").lower() == name.lower():
                    f.seek(data)
                    got = f.read(size)
                    return got if len(got) == size else None
                at, data = end + 1, data + size
    except (OSError, ValueError, struct.error):
        return None
    return None


def supported(data, launcher=None):
    """NTW3's own lobby script when this is the NTW3 the hook was tried on, else None."""
    if launcher is None:
        try:
            import gamelaunch
            launcher = gamelaunch.find_launcher()
        except Exception:                            # noqa: BLE001
            launcher = None
    if not launcher or os.path.basename(launcher).lower() != LAUNCHER:
        return None
    script = pack_entry(os.path.join(data, PACK_REL), PACK_ENTRY)
    if script is None or _sha(script) not in TESTED:
        return None
    return script


def status(data=None, launcher=None):
    """(state, path of the hook). FOREIGN is a loose lobby script that is not ours;
    UNSUPPORTED an NTW3 the hook was not tried on."""
    data = data or postbattle_hook.data_dir()
    if not data:
        return MISSING, None
    target = os.path.join(data, REL)
    there = _read(target)
    if there is not None and MARK not in there:
        return FOREIGN, target
    script = supported(data, launcher)
    if script is None:
        return UNSUPPORTED, target
    if there is None:
        return MISSING, target
    whole = there == _read(SOURCE) and _read(os.path.join(data, ORIGINAL_REL)) == script
    return (INSTALLED if whole else OUTDATED), target


def _write(path, data):
    """Whole or not at all: written beside the place and moved onto it."""
    tmp = path + ".redcoatz-new"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _remove(data, log):
    """Take both files out, ours first: the copy is never left to stand in for it."""
    gone = False
    target = os.path.join(data, REL)
    there = _read(target)
    if there is not None and MARK in there:
        os.remove(target)
        gone = True
    copy = os.path.join(data, ORIGINAL_REL)
    if os.path.exists(copy):
        os.remove(copy)
        gone = True
    try:
        os.rmdir(os.path.dirname(target))            # only if nothing else is in it
    except OSError:
        pass
    if gone:
        log("removed the army hook (the pack's lobby script is used again)")
    return gone


def apply(data=None, log=print, launcher=None):
    """Install or update the hook. Returns True if it is in place."""
    data = data or postbattle_hook.data_dir()
    if not data:
        log("game data folder not found")
        return False
    st, target = status(data, launcher)
    if st == INSTALLED:
        log("already installed: %s" % target)
        return True
    if st == FOREIGN:
        log("another lobby script is already at %s; left alone, no army hook" % target)
        return False
    if postbattle_hook.game_running():
        log("the game is running; the army hook is seen to at the next launch")
        return False
    if st == UNSUPPORTED:
        _remove(data, log)
        log("this NTW3's lobby script is not one the Armies menu was tried on; not installed")
        return False
    source = _read(SOURCE)
    if source is None:
        log("army hook source missing from this build: %s" % SOURCE)
        return False
    os.makedirs(os.path.dirname(target), exist_ok=True)
    # The copy of NTW3's script first: ours must never be there without it.
    _write(os.path.join(data, ORIGINAL_REL), supported(data, launcher))
    _write(target, source)
    log("%s -> %s" % ("updated" if st == OUTDATED else "installed", target))
    return True


def restore(data=None, log=print):
    """Remove the hook and the copy beside it."""
    data = data or postbattle_hook.data_dir()
    if not data:
        log("game data folder not found")
        return False
    target = os.path.join(data, REL)
    there = _read(target)
    ours = there is not None and MARK in there
    if (ours or os.path.exists(os.path.join(data, ORIGINAL_REL))) and postbattle_hook.game_running():
        log("the game is running; restore after it closes")
        return False
    if not _remove(data, log):
        log("nothing of ours is installed")
    return True


def main():
    """Command-line entry point: report, --apply or --restore."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--data", help="the game's data folder, if not found")
    a = ap.parse_args()
    if a.apply:
        return 0 if apply(a.data) else 1
    if a.restore:
        return 0 if restore(a.data) else 1
    st, t = status(a.data)
    print("army hook  %s  %s" % (st, t or "(game not found)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
