"""Steer a player who is not on NTW3 9.6.1 to install it.

9.6.1 is a rewrite of the mod's graphics packs that places the textures some
fifty units asked for and never had, the 23e and the 1799 combat generals
among them, so the battle no longer crashes on them. The ladder wants
everyone on it: a lobby plays best when every player has the same files,
and once a player has it the 23e repair in fix23e has nothing to do.

Whether a player has it is read from fix23e.status(): "superseded" means the
9.6.1 variants94b.pack is in place. "stock" and "fixed" are the 9.6 pack,
with or without our 23e repair, and those players are asked to upgrade.
"unknown" and "missing" are left alone: nothing can be said about a pack we
do not recognise, or an install we cannot find.

An install without 9.6.1 counts as not whole: declining closes Redcoatz the
way declining the other crash fixes does. Until 0.8.7 that was the server's
choice (GET /v1/client's "ntw3" object, "required"); it is now always so,
and ntw3setup.not_whole() holds the same line for an install this module
says nothing about. The server's "version" and "url" are still read.

"Yes" installs it, here, with nothing else for the player to run: install()
opens the installer window (setup_screen) on its 9.6.1 step, which downloads
the tool, checks it against the MD5 and SHA-256 in the install list read from
the public repository, deletes it unrun if either differs, and runs it.
Before 0.8.7 "Yes" opened the server's link in the browser and left the
player to find and run an unchecked exe; a player on 29 November 2026 went
round that three times in four minutes. The server's url is now only the
by-hand fallback named when the install does not finish.

Network: none of its own (the installer's is ntw3setup's). Writes nothing.
"""

NTW3_VERSION = "9.6.1"

#: What decide() returns in "action"
ADVISE, REQUIRE = "advise", "require"

#: What prompt() returns
GET, LATER, CLOSE = "get", "later", "close"


def decide(fix23e_state, info):
    """What to do about this install, or None when nothing.

    fix23e_state is fix23e.status()["state"]; info is the /v1/client answer
    (may be empty).
    """
    if fix23e_state not in ("stock", "fixed"):
        return None
    ntw3 = (info or {}).get("ntw3") or {}
    return {
        # Always required since 0.8.7 (the user's rule, 29 November 2026:
        # "have missing 9.6.1 count as broken"). The server's "required"
        # flag is no longer read; ADVISE is kept for the wording's sake.
        "action": REQUIRE,
        "version": ntw3.get("version") or NTW3_VERSION,
        "url": (ntw3.get("url") or "").strip(),
    }


#: The install list's id for the 9.6.1 step.
STEP = "ntw3_961"


def wording(d):
    """The dialog text for a decide() result."""
    v = d["version"]
    body = (
        "NTW3 %s is out, and your game is still on the earlier packs.\n\n"
        "%s rewrites the mod's graphics packs so that the units whose missing "
        "textures could crash a battle, the 23e and the 1799 combat generals "
        "among them, are repaired for good. The ladder is moving everyone to "
        "it so that every player in a lobby has the same files.\n\n"
        "Yes installs it now. Redcoatz downloads the %s installer (19 MB), "
        "checks it against the checksum in Redcoatz's open source, and runs "
        "it for you. It changes the packs in place (about 4 GB) and takes a "
        "few minutes; the way back is reinstalling NTW3.\n\n" % (v, v, v))
    if d["action"] == REQUIRE:
        body += "Redcoatz needs %s before it runs. No closes Redcoatz." % v
    else:
        body += ("No carries on with your current files for now; you will be "
                 "asked again next time.")
    return body


def prompt(d, parent=None, log=print):
    """Ask. Returns GET, LATER or CLOSE; GET means run install()."""
    from tkinter import messagebox
    if messagebox.askyesno("NTW3 Ladder", wording(d), parent=parent):
        return GET
    return CLOSE if d["action"] == REQUIRE else LATER


def install(parent, log=print, screen=None, auto=STEP):
    """Open the installer window and wait for it. True when every NTW3 step
    is installed afterwards. With auto (the 9.6.1 step, by default) the
    window starts that step by itself when it is all that is missing, and
    closes itself when it is in; otherwise, and with auto=None, it stays for
    the player (see SetupScreen's auto)."""
    if screen is None:
        import setup_screen
        screen = setup_screen.SetupScreen
    result = {"ready": False}

    def closed(ready):
        result["ready"] = bool(ready)

    win = screen(parent, on_close=closed, log=log, auto=auto)
    w = win.win
    try:
        w.geometry("+%d+%d" % (max(40, (w.winfo_screenwidth() - 680) // 2), 60))
        w.lift()
        w.focus_force()
    except Exception as e:                     # noqa: BLE001 - placement only
        log(f"ntw3check: could not place the installer window: {e!r}")
    w.wait_window(w)
    return result["ready"]


def failed_text(d):
    """What to say when the install did not finish."""
    text = ("NTW3 %s was not installed.\n\n"
            "You can try again from the Redcoatz menu: Install or repair NTW3."
            % d["version"])
    if d["url"]:
        text += "\n\nThe installer itself is at\n%s" % d["url"]
    return text
