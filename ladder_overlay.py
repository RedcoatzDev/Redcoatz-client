"""NTW3 Ladder overlay: an always-on-top ranking panel that sits beside the game.

Run it, then start NTW3. The panel stays above the game window and shows the
standings of whoever is in the lobby.

    python ladder_overlay.py                     live, polls the server
    python ladder_overlay.py --demo              fake data, no server needed
    python ladder_overlay.py --server http://host:8080

It is a separate borderless tkinter window rather than an in-game overlay:
NTW3 runs windowed, so a topmost window draws over it without hooking the
renderer. Everything is the Python standard library; nothing is pip-installed.

What this module touches outside its own window:

  Game memory   The lobby roster, map and battle state are READ from the
                running Napoleon.exe through lobby_memory, live_seats and
                results (Poller, MapWatcher). Nothing here is done to any
                other process. The two WRITES to the game are
                artilleryfix.apply and luahelperfix.apply, called once per
                game process from Poller.run while the game is on a menu or
                in a lobby: each patches a known crash in the running
                game's code. The exe on disk is never changed.
  Files         %APPDATA%\\ntw3ladder: overlay.json (panel position, read and
                written), postbattle.json (read), maps\\ (downloaded map
                pictures), results\\ (written only with
                --save-battle-results). The game's replay folder is listed,
                and its .replay files are uploaded by the uploader module.
  Network       Only the ladder server given by --server, NTW3LADDER_SERVER
                or the built-in default: GET rankings and map pictures, POST
                battle start, progress and end reports (map, host, player
                names and Steam IDs, the result as read off the screen) and a
                game-closed notice. Steam sign-in goes through the player's
                browser (steamauth). Window titles are read to find the game
                window and are not sent anywhere.
"""

import argparse
import ctypes
import ctypes.wintypes as wintypes
import base64
import hashlib
import json
import math
import re
import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Imported before anything opens a connection: switches TLS verification to
# the OS certificate store, so the panel reaches the server on a machine
# whose antivirus intercepts HTTPS.
import nettrust  # noqa: E402,F401
import consent  # noqa: E402
import firstsync  # noqa: E402
from version import VERSION, USER_AGENT  # noqa: E402
import steamauth  # noqa: E402
# The function, not the module: Poller.run rebinds `roster` to a local list,
# which would shadow the module.

try:
    from lobby_memory import (read_roster_state, save_button_showing,
                              scan_battle_signals, count_lobby_widget,
                              in_lobby, in_battle, in_deployment,
                              map_from_status,
                              status_text,
                              read_map_widget, forget_map_widget,
                              find_roster_array,
                              status_text, STATUS_HOST_LEFT, STATUS_DROPPED,
                              STATUS_STEAM_LOST, STATUS_DESYNC,
                              read_results_screen, RESULT_WORDS, SAVE_TEXT,
                              is_verdict,
                              RESULTS_TEXT,
                              read_map, scan_records, results_regions,
                              region_set,
                              find_game, info_names_seen,
                              LOBBY_WIDGET_MIN,
                              STATE_LOBBY, STATE_BATTLE, STATE_UNKNOWN,
                              SAVE_NEW_MIN, HOST_LEFT_NEW, DROPPED_NEW,
                              count_verdicts, verdicts_risen)
except Exception:                      # pragma: no cover - platform fallback
    # No-op stand-ins for every memory reader, so the panel still runs (with
    # no lobby and no reports) where the game's memory cannot be read.
    STATE_LOBBY, STATE_BATTLE, STATE_UNKNOWN = "lobby", "battle", "unknown"
    LOBBY_WIDGET_MIN = 10
    # Mirrored from lobby_memory so the results watcher does not raise
    # NameError on a platform where nothing can be read anyway.
    SAVE_NEW_MIN, HOST_LEFT_NEW, DROPPED_NEW = 3, 3, 2
    def count_verdicts(pid, max_region=0):
        return None

    def verdicts_risen(base, now):
        return {}
    # Same for the status reader: None means "fall back to scanning".
    STATUS_HOST_LEFT = "The host has left the game"
    STATUS_DROPPED = "You dropped from the game"
    STATUS_STEAM_LOST = "Connection to Steam was lost"
    STATUS_DESYNC = "A synchronisation error has occurred"
    RESULT_WORDS = ("Victory", "Defeat", "Draw")

    def is_verdict(t):
        w = (t or "").split()
        return (1 <= len(w) <= 3 and w[-1] in RESULT_WORDS
                and all(x[:1].isupper() for x in w))
    SAVE_TEXT = "Save replay"
    RESULTS_TEXT = "Battle Results"

    def status_text(pid):
        return None

    def read_results_screen(pid, only=None):
        return None, None, []

    def read_roster_state():
        # Seven values, matching the real one; the call site unpacks them.
        return [], STATE_UNKNOWN, 0, set(), None, [], {}

    def read_map(pid=None, hints=None):
        return None, []

    def results_regions():
        return set()

    def region_set(pid=None):
        return set()

    def find_game():
        return None, ""

    def info_names_seen():
        return []

    def scan_records(pid=None):
        return []

    def save_button_showing(saves, baseline):
        return False

    def scan_battle_signals(pid, seen, tally=None, fresh=None):
        return ({"save": 0, "host_left": 0, "dropped": 0}, seen,
                dict(tally or {}), dict(fresh or {}))

    def in_lobby(pid, base=None):
        return None

    def in_battle(pid, base=None):
        return None

    def in_deployment(pid, base=None):
        return None

    def map_from_status(text):
        return ""

    def read_map_widget(pid=None, base=None):
        return ""

    def forget_map_widget(pid=None):
        return None

    def find_roster_array(pid=None, hints=None):
        return 0, set()

    def count_lobby_widget(pid, bases, seen):
        return 0, seen

# Seconds the panel shows "GAME STARTED" before collapsing. Not zero: a panel
# that vanishes the instant a battle loads looks like a crash.
BATTLE_HIDE_DELAY = 3

# The game keeps the lobby roster in a plain array of name pointers; live_seats
# reads that array directly, which beats inferring the roster from a scan.
try:
    import live_seats
except Exception:                      # pragma: no cover - platform fallback
    live_seats = None

try:
    from uploader import detect_player
except Exception:                      # pragma: no cover
    def detect_player(explicit=None):
        return None, None
try:
    import peers
except Exception:                      # pragma: no cover
    peers = None
try:
    import setup_screen
except Exception:                      # pragma: no cover
    setup_screen = None
try:
    import armies
except Exception:                      # pragma: no cover
    armies = None

# Colours sampled from the game's own lobby panels, so this reads as part of
# the game rather than a foreign app on top of it.
BODY = "#4A1410"     # panel interior, the game's Alliance boxes
HEADER = "#6B2318"   # the band behind "Alliance 1" / "Alliance 2"
# The game's seat lists alternate two tones behind their rows.
ROW_A = "#57210F"    # lighter band
ROW_B = "#43160E"    # darker band
GOLD = "#C9A961"     # the frame around every lobby panel
TITLE = "#FFFBF4"    # heading text, near-white
EDGE = "#2A0C08"     # outer line, a shade under the body
TEXT = "#E8DFC8"     # player names: off-white, not pure white
DIM = "#A89070"      # column headings and secondary text
WIN = "#93BF86"      # positive
LOSS = "#C08880"     # negative
COAT = "#9C3A2E"     # the Redcoatz badge beside a name: a madder-red coat
WARN = "#F0B43C"     # a warning that must read on the dark body: bright amber
COAT_LINE = "#C08880"  # the unfixed coat's outline
COAT_BUTTON = "#A89070"  # the fixed coat's edge and buttons
# The host lamp beside the host's name: how their lobbies tend to end.
# Not in use: the server sends the host's numbers and no mark, so the panel
# shows the word "host" and the numbers on hover. Kept for --demo.
HOST_GOOD = "#5DBA5A"    # green: battles reach the end
HOST_BAD = "#D2402E"     # red: lobbies that fall apart, host has left battles
HOST_WORST = "#141010"   # black: a pattern of leaving their own battles
HOST_RING = "#2A0C08"    # the lamp's rim, the panel's own edge colour
# How the FIN column shows a player's finished share. "pct" is what ships;
# the others are prototypes drawn by _draw_fin.
#   pct    "95%", green from 90%, red below, once there are 5 games
#   dot    one lamp: green / amber / red, hollow until 5 games
#   bars   four bars, lit by share, like signal strength
#   meter  a short bar filled to the share
#   pips   the last five battles, a filled pip for each one finished
FIN_STYLE = "pct"
FIN_AMBER = "#D9A648"
SKULL = "#CFC6B4"     # the over-budget skull: bone, muted like the coat
SKULL_HOLE = "#1E1A16"  # its eyes and nose
LINK = "#E3C77E"     # clickable text: a brighter gold than the frame

# The community site, offered when the game is not running.
SITE_URL = "https://redcoatz.com"
SITE_LABEL = "redcoatz.com"

# The live ladder, and the developer default. NTW3LADDER_SERVER overrides.
PRODUCTION_SERVER = "https://redcoatz.com"
LOCAL_SERVER = "http://localhost:8080"


def _default_server():
    """The server to talk to unless --server or NTW3LADDER_SERVER says otherwise.

    A packaged exe (sys.frozen, set by PyInstaller) is a player's copy and
    reaches the real ladder. A source run is a developer's and defaults to
    localhost, because this client POSTs reports and a debugging session aimed
    at production would write test data into real standings.
    """
    override = os.environ.get("NTW3LADDER_SERVER")
    if override:
        return override
    return PRODUCTION_SERVER if getattr(sys, "frozen", False) else LOCAL_SERVER


DEFAULT_SERVER = _default_server()

#: Marks the title-bar button drawn as a figure rather than a font glyph.
USER = "user"
#: The same for the saved-armies button: a pennant.
ARMY = "army"
#: How many saved armies the menu lists under the ready-made builds; the
#: rest are on the site. Four of each and the menu still fits the panel.
ARMY_ROWS = 4

#: Whether to print the battle-scan trace. Same test as _default_server: a
#: source run is a developer's. A packaged exe prints none of it.
DEV_TRACE = not getattr(sys, "frozen", False)

#: A battle-scan pass slower than this gets its own trace line, so a late
#: detection can be told from a slow loop.
SLOW_PASS_SECONDS = 1.5

# The game sets its UI in a wide old-style serif. These are the closest faces
# on a stock Windows install, in order of preference.
TITLE_FONTS = ("Book Antiqua", "Palatino Linotype", "Georgia",
               "Constantia", "serif")
# Opaque: over the game's dark backdrop any transparency only made the panel
# darker.
DEFAULT_OPACITY = 1.0

# Eight rows is a full 4v4, the largest lobby NTW3 allows.
SEATS = 8

# Sized for nine rows: the eight seats plus one reserved for the map line, so
# a full lobby never hides the map.
BASE_W, BASE_H = 371, 303
# One row more while the lobby's odds are shown: the lower side's line needs
# a row of its own, and a full lobby with its map line has none to spare.
ODDS_ROW = 23
# Extra height for the "Army selection" button under the roster, shown in a
# lobby when the armies hook is on. See _draw_army_button.
ARMY_BTN_ROW = 28

# Collapsed, the panel is a small square badge: it only needs to say "still
# running, still watching".
BASE_TAB_W, BASE_TAB_H = 38, 38
# Seconds between lobby passes. The lobby changes on a human timescale, so a
# slower poll showed a visibly wrong roster. The full memory scan competes for
# memory bandwidth, which is why it only runs in a lobby, where frame time
# does not matter; a battle is watched by RESULTS_POLL_SECONDS instead.
POLL_SECONDS = 5

# Seconds between checks during a battle. There is no full scan in a battle:
# the two questions (has the Save Replay button appeared, is the lobby back)
# are answered from a few megabytes of fresh or previously located regions.
# Half a second, so the results screen is caught while it is up.
RESULTS_POLL_SECONDS = 0.5

# How many structural (full-scan) reads of the end-of-battle screen one battle
# may spend, and the least time between two. These run only against a server
# on this machine (see _maybe_read_outcome). Each is a full scan of the game's
# memory and the trigger stays true for as long as the screen is up, so they
# are bounded and spaced; four passes ten seconds apart span the handover from
# the Save Replay offer to the Battle Results table.
OUTCOME_TRIES = 4
OUTCOME_RETRY_SECONDS = 10.0

# How often the status slot is sampled. The slot is one pointer holding
# whatever string the UI drew last, so it is cheap to read and easy to miss: a
# verdict drawn and painted over inside one poll is only seen if the slot is
# sampled in the gaps. It is also the only source that survives the results
# widgets being freed when a player clicks through quickly.
STATUS_SAMPLE_SECONDS = 0.05

# How often the lobby's map is looked up. A map changes when somebody joins a
# different lobby, so once a second is plenty; sampling faster forced the
# reading through a cache that kept naming the lobby just left.
MAP_SAMPLE_SECONDS = 1.0

# Passes in a row that must fail to see the lobby before the map is given up.
# The widget table's membership changes frame to frame, so a single miss is
# not evidence the player left.
LOBBY_GONE_CONFIRM = 2

# Distinct strings kept from the status slot, printed only when a battle ends
# without a verdict: the record of what the game was drawing instead.
STATUS_KEEP = 40

# Seconds after a battle ends before another start can be reported. As a
# battle ends the lobby is torn down and rebuilt, and a scan that catches it
# half-built reads as a battle. Nobody can re-ready and start again inside
# this window, and a late start report is still the same start.
START_SETTLE = 45.0

#: Scans in a row that must say "battle" before it is one. BATTLE is the
#: answer a scan falls back to when it found nothing, so one thin scan is a
#: guess and two running is the lobby being gone.
BATTLE_CONFIRM = 2

# Extra readings of the lobby marker before a pass decides the lobby is gone.
# It misses about one reading in eight.
LOBBY_RECHECKS = 3
LOBBY_RECHECK_SECONDS = 0.15

# Seconds between "battle still running" reports. Five minutes locates a
# client dying mid-battle closely enough and keeps eight players under a
# hundred requests an hour.
HEARTBEAT_SECONDS = 300
#: Developer machines only: how often _peer_scan reads the game during a
#: battle.
PEER_SCAN_SECONDS = 60
#: Who has left the battle (_peer_check): a quick look this often, a wider
#: one and a whole one at the longer intervals.
PEER_LOOK_SECONDS = 5
PEER_NEAR_SECONDS = 15
PEER_FULL_SECONDS = 30
#: How long the "X has left the game" notice stays up when the panel is
#: collapsed.
LEFT_NOTICE_SECONDS = 3

# How often, while waiting out POLL_SECONDS, to re-read just the regions that
# held lobby records last time. A few milliseconds against seconds for a full
# pass, so a map change shows in about a second.
MAP_RECHECK_SECONDS = 0.5
#: How long after a walk for the host's browser record before the next one,
#: while a lobby's map is still unknown: this long at first, doubling to the
#: maximum. Hosting our own game there is no record to find, so the walk must
#: not repeat every pass.
HOST_SCAN_SECONDS = 8
HOST_SCAN_MAX_SECONDS = 60

# AI seats are always "CPU <n>"; every other seat is a human with a Steam name.
AI_NAME = re.compile(r"^CPU \d+$", re.I)
GAME_CHECK_SECONDS = 3

# Consecutive misses before the game counts as gone. It drops its windows
# briefly between the menu and a battle load.
GAME_GONE_CHECKS = 2
# Retries of the game-closed report before quitting anyway, about half a
# minute at GAME_CHECK_SECONDS apart. An unreachable server must not strand an
# invisible process scanning a game that is no longer running.
CLOSE_REPORT_TRIES = 10
# Panel and map window positions. Read at startup, written when dragged.
STATE_FILE = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")), "ntw3ladder", "overlay.json"
)

# Where the script installed into the game writes the results table from the
# post-battle screen. Read here and attached to end-of-battle reports. See
# client/gamefiles and postbattle_hook.
POSTBATTLE_FILE = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")), "ntw3ladder",
    "postbattle.json")

# End-of-battle tables, one file per battle, written only with
# --save-battle-results and sent nowhere. The reading is half-finished, so
# these are research material rather than a feature.
RESULTS_DIR = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")), "ntw3ladder", "results"
)

# Downloaded battlefield pictures, kept between runs.
MAP_CACHE_DIR = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")), "ntw3ladder", "maps"
)

# Map window size in pixels: large enough to read a deployment line, small
# enough to sit over a lobby without burying it.
MAP_WINDOW_PX = 600

# The drawn frame around it: a title bar in the game's palette and a margin
# inside the gold edge.
MAP_WINDOW_HEADER = 26
MAP_WINDOW_PAD = 8

# How often the map window checks whether its download has finished.
MAP_POLL_MS = 120

# How often the map window re-asserts itself over other topmost windows.
# Windows has no band above topmost; the most recently raised peer wins, and a
# chat box that redraws on each message takes the top back.
MAP_TOP_MS = 400

# How often the panel checks whether a topmost window has been drawn over it.
# Checking is cheap; raising only when actually covered avoids a raise war
# with other topmost windows. See _covered.
PANEL_CHECK_MS = 120

# Readings in a row that must show the same broken lobby before it is named.
# A gap in an alliance's seats is also what a thin memory scan looks like; a
# real fault does not heal between polls and a bad scan does.
FAULT_READINGS = 3


def _win32_raise(win):
    """Put one of our own windows at the top of the topmost band without taking focus.

    SetWindowPos with SWP_NOACTIVATE, because this runs on a timer and stealing
    focus would make the game unplayable. The argtypes matter: without them
    ctypes passes HWND_TOPMOST (-1) as a 32-bit int, the call silently fails
    and the window stays wherever it was.
    """
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.windll.user32
        u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_uint]
        u32.SetWindowPos.restype = ctypes.c_bool
        hwnd = u32.GetParent(win.winfo_id()) or win.winfo_id()
        u32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            ctypes.c_void_p(-1),        # HWND_TOPMOST
            0, 0, 0, 0,
            0x0001 | 0x0002 | 0x0010)   # NOSIZE | NOMOVE | NOACTIVATE
    except Exception:                   # noqa: BLE001 - cosmetic, never fatal
        pass


def _covered(win):
    """True if a visible always-on-top window overlapping win sits above it.

    Walks the window z-order from the top down to win, checking only
    visibility, the topmost style and the window rectangle. Overlap is what
    keeps this from starting a raise war with a topmost window elsewhere on
    the screen, such as a chat box.
    """
    if sys.platform != "win32":
        return False
    try:
        u32 = ctypes.windll.user32
        hwnd = u32.GetParent(win.winfo_id()) or win.winfo_id()
        mine = wintypes.RECT()
        if not u32.GetWindowRect(hwnd, ctypes.byref(mine)):
            return False
        other, hit = wintypes.RECT(), wintypes.RECT()
        cur = u32.GetTopWindow(0)
        while cur and cur != hwnd:
            if (u32.IsWindowVisible(cur)
                    and u32.GetWindowLongW(cur, -20) & 0x8      # WS_EX_TOPMOST
                    and u32.GetWindowRect(cur, ctypes.byref(other))
                    and u32.IntersectRect(ctypes.byref(hit),
                                          ctypes.byref(mine),
                                          ctypes.byref(other))):
                return True
            cur = u32.GetWindow(cur, 2)                         # GW_HWNDNEXT
    except Exception:                   # noqa: BLE001 - cosmetic, never fatal
        return False
    return False


def _no_activate(win, on=True):
    """Set WS_EX_NOACTIVATE on one of our own windows, or clear it again (on=False).

    Clicks still reach buttons and the drag handle, but the window never
    becomes the active one, so clicking it cannot pull a fullscreen game out
    of fullscreen. Keyboard focus goes with it, which the panel needs only
    while a name is being typed (see _take_keyboard).
    """
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.windll.user32
        # Declared so a handle above 2 GB is not truncated to a C int.
        u32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u32.GetWindowLongW.restype = ctypes.c_long
        u32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                       ctypes.c_long]
        u32.SetWindowLongW.restype = ctypes.c_long
        hwnd = u32.GetParent(win.winfo_id()) or win.winfo_id()
        GWL_EXSTYLE, WS_EX_NOACTIVATE = -20, 0x08000000
        ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        u32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                           ex | WS_EX_NOACTIVATE if on else ex & ~WS_EX_NOACTIVATE)
    except Exception:                   # noqa: BLE001 - cosmetic, never fatal
        pass


def _take_keyboard(win, widget):
    """Give `widget` in our window the keyboard. Returns the window that had it, to hand back.

    The one time the panel does this is while a name is typed into it.
    """
    prev = None
    if sys.platform == "win32":
        try:
            u32 = ctypes.windll.user32
            u32.GetForegroundWindow.restype = ctypes.c_void_p
            prev = u32.GetForegroundWindow()
        except Exception:               # noqa: BLE001
            prev = None
    _no_activate(win, False)
    try:
        win.focus_force()
        widget.focus_set()
    except tk.TclError:
        pass
    return prev


def _give_keyboard(win, prev):
    """Undo _take_keyboard: the panel stops taking the keyboard and `prev` (the game) has it again."""
    _no_activate(win, True)
    if prev and sys.platform == "win32":
        try:
            u32 = ctypes.windll.user32
            u32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            u32.SetForegroundWindow(prev)
        except Exception:               # noqa: BLE001
            pass


# How long a cached battlefield picture is trusted, in seconds. Matches the
# server's Cache-Control on the same resource.
MAP_CACHE_MAX_AGE = 24 * 60 * 60


def map_label(key):
    """A one-line label for a map key.

    A name the lobby itself displays is left alone. A preset key such as
    ntw3_1805_austerlitz is turned into "Austerlitz (1805)" crudely on
    purpose: a copy of the server's naming table would drift.
    """
    if not key:
        return ""
    if not key.startswith("ntw3_"):
        return key
    slug = key.replace("ntw3_", "", 1).replace("hb_", "", 1)
    year = ""
    parts = slug.split("_")
    if parts and parts[0].isdigit() and len(parts[0]) == 4:
        year, parts = parts[0], parts[1:]
    name = " ".join(p.capitalize() for p in parts) or slug
    return f"{name} ({year})" if year else name

# Window-title words that mean "a battle is running, get out of the way". A
# fallback for when the game's memory cannot be read; if they are wrong the
# automatic hide simply never fires, and the panel can be collapsed by hand.
BATTLE_TITLE_HINTS = ("battle", "deployment")
LOBBY_TITLE_HINTS = ("lobby", "multiplayer")


def game_windows(pid=None):
    """Titles of visible top-level windows that look like Napoleon's.

    Enumerates every visible window and reads its title text (EnumWindows,
    GetWindowTextW); nothing else about any window is read, and the titles
    stay on this machine. With a pid, only windows owned by that process
    count. Without one the match is on the title alone, which is loose enough
    that a browser tab about NTW3 reads as the game.
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        found = []

        def cb(hwnd, _):
            """EnumWindows callback: keep the title if visible, owned by pid, and game-like."""
            if not user32.IsWindowVisible(hwnd):
                return True
            if pid is not None:
                owner = wt.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value != pid:
                    return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                t = buf.value.strip()
                if t and any(k in t.lower() for k in ("napoleon", "ntw", "total war")):
                    found.append(t)
            return True

        user32.EnumWindows(proc(cb), 0)
        return found
    except Exception:
        return []


def _link(c, x, y, text, font, s, action, colour=None):
    """Underlined clickable text, centred on (x, y)."""
    colour = colour or LINK
    item = c.create_text(x, y, text=text, fill=colour, font=font)
    bb = c.bbox(item)
    if bb:
        c.create_line(bb[0], bb[3] - int(2 * s), bb[2], bb[3] - int(2 * s),
                      fill=colour)

    def click(_e):
        action()
        return "break"

    c.tag_bind(item, "<Button-1>", click)
    c.tag_bind(item, "<Enter>", lambda e: c.config(cursor="hand2"))
    c.tag_bind(item, "<Leave>", lambda e: c.config(cursor=""))
    return item


def _draw_signin_body(c, w, h, hdr, s, font, waiting, start=None,
                      reopen=None, cancel=None, quit_=None):
    """The signed-out body, shared by the panel and the start-up screen.

    Waiting: the browser is on Steam's page, so say so and offer the page
    again and a way out. Otherwise: a link to begin, and on the start-up
    screen a way to quit.
    """
    mid = w // 2
    y = hdr + (h - hdr) // 2 - int(22 * s)
    if waiting:
        c.create_text(mid, y, text="SIGN IN THROUGH STEAM", fill=TITLE,
                      font=font)
        c.create_text(mid, y + int(20 * s),
                      text="Finish signing in using your browser.",
                      fill=DIM, font=font)
        _link(c, mid, y + int(46 * s), "Browser did not open? Open it again",
              font, s, reopen, colour=DIM)
        _link(c, mid, y + int(70 * s), "Cancel", font, s, cancel)
    else:
        c.create_text(mid, y, text="SIGNED OUT", fill=LOSS, font=font)
        c.create_text(mid, y + int(20 * s),
                      text="Battles are not counted until you sign in.",
                      fill=DIM, font=font)
        _link(c, mid, y + int(46 * s), "Sign in through Steam", font, s, start)
        if quit_ is not None:
            _link(c, mid, y + int(70 * s), "Quit", font, s, quit_, colour=DIM)


def sign_in_screen(root, server, steam_id=None, log=print, scale=None):
    """The start-up Steam sign-in, drawn in the panel's own window.

    Returns the Steam ID the key proves, or None if the player quit. Shows
    nothing when a good key is already on file. The sign-in itself is
    steamauth.sign_in: it opens the player's browser on Steam's page and
    waits for the server to hand back a key. Cancel or a timeout returns to
    "signed out" with a link to try again; only Quit gives up. The window is
    withdrawn and emptied on return, ready for Overlay.
    """
    have = steamauth.key_for(steam_id, log=log)
    if have:
        return have
    if scale is None:
        try:
            scale = root.winfo_fpixels("1i") / 96.0
        except tk.TclError:
            scale = 1.0
    s = max(0.8, min(scale, 3.0))
    w, h = int(BASE_W * s), int(BASE_H * s)
    hdr = int(30 * s)
    x, y = _saved_position(root, w)

    have_fonts = {f.lower() for f in tkfont.families(root)}
    face = next((f for f in TITLE_FONTS if f.lower() in have_fonts),
                TITLE_FONTS[-1])
    px = max(9, int(11 * s))
    f_title = tkfont.Font(family=face, size=int((px + 2) * 1.2))
    f_small = tkfont.Font(family=face, size=max(9, px + 1))

    root.title("NTW3 Ladder")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=EDGE)
    root.geometry(f"{w}x{h}+{x}+{y}")
    c = tk.Canvas(root, width=w, height=h, highlightthickness=0, bd=0, bg=BODY)
    c.pack(fill="both", expand=True)

    st = {"url": "", "cancel": None, "busy": False, "result": None,
          "quit": False}
    finished = tk.BooleanVar(root, value=False)

    def draw():
        c.delete("all")
        c.create_rectangle(0, 0, w, h, fill=EDGE, outline="")
        c.create_rectangle(2, 2, w - 3, h - 3, fill=GOLD, outline="")
        c.create_rectangle(int(4 * s), int(4 * s), w - int(4 * s) - 1,
                           h - int(4 * s) - 1, fill=BODY, outline="")
        c.create_rectangle(int(4 * s), int(4 * s), w - int(4 * s) - 1, hdr,
                           fill=HEADER, outline="")
        c.create_line(int(4 * s), hdr, w - int(4 * s) - 1, hdr, fill=GOLD)
        c.create_text(w // 2, hdr // 2 + int(2 * s), text="NTW3 Ladder",
                      fill=TITLE, font=f_title)
        c.create_text(int(14 * s), hdr // 2 + int(2 * s), anchor="w",
                      text=f"v{VERSION}", fill=DIM, font=f_small)
        _draw_signin_body(c, w, h, hdr, s, f_small, waiting=st["busy"],
                          start=begin, reopen=reopen, cancel=cancel,
                          quit_=quit_)

    def reopen():
        if st["url"]:
            webbrowser.open(st["url"])

    def cancel():
        if st["cancel"] is not None:
            st["cancel"].set()

    def quit_():
        st["quit"] = True
        cancel()
        finished.set(True)

    def started(url, ev):
        st["url"], st["cancel"] = url, ev

    def begin():
        if st["busy"]:
            return
        st.update(busy=True, url="", cancel=None)
        draw()

        def go():
            try:
                st["result"] = steamauth.sign_in(server, log=log,
                                                 on_start=started)
            except Exception as e:           # noqa: BLE001
                log(f"steam sign-in failed: {e!r}")
            st["busy"] = False
        # Polled rather than called back from the thread: Tk is inside
        # wait_variable, not mainloop, and refuses calls from other threads.
        threading.Thread(target=go, daemon=True).start()
        root.after(200, landed)

    def landed():
        if st["busy"]:
            root.after(200, landed)
        elif st["result"] or st["quit"]:
            finished.set(True)
        else:
            draw()                           # back to "signed out", try again

    # Draggable like the panel; the position carries over to it.
    drag = {"x": 0, "y": 0}

    def press(e):
        drag["x"], drag["y"] = e.x, e.y

    def move(e):
        root.geometry(f"+{root.winfo_x() + e.x - drag['x']}"
                      f"+{root.winfo_y() + e.y - drag['y']}")
    c.bind("<Button-1>", press)
    c.bind("<B1-Motion>", move)
    root.bind("<Escape>", lambda e: quit_())

    draw()
    root.deiconify()
    begin()
    root.wait_variable(finished)

    root.unbind("<Escape>")
    c.destroy()
    root.withdraw()
    return None if st["quit"] else st["result"]


def _saved_position(root, w):
    """The panel's saved position, read from STATE_FILE, or the top right.

    A saved position that is off every screen is refused: monitors change.
    """
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        x, y = int(d["x"]), int(d["y"])
        if -50 <= x <= root.winfo_screenwidth() - 100 and \
           -50 <= y <= root.winfo_screenheight() - 100:
            return x, y
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return root.winfo_screenwidth() - w - 40, 80


def shown_name(name):
    """A name the panel can draw.

    A name with no printable character (some players use Unicode TAG
    characters) would draw as an empty row; the placeholder says a player is
    in that seat. Reports still carry the real string.
    """
    name = name or ""
    if any(ch.isprintable() and not ch.isspace() for ch in name):
        return name
    return "(hidden name)"


def signed_in():
    """Is a Steam key on file (steamauth's local key file)?

    Nothing is scanned, reported or uploaded without one, so a signed-out
    player cannot be playing rated games by accident.
    """
    return bool(steamauth.load().get("key"))


def game_pid():
    """The Napoleon process id (lobby_memory.find_game), or None."""
    try:
        from lobby_memory import find_game
        return find_game()[0] or None
    except Exception:
        return None


def game_is_running():
    """True/False if the Napoleon process is up, None if we cannot tell.

    "Cannot tell" (a failed import or an unsupported platform) is kept apart
    from "not running" so the panel never tells a player their running game
    is not running. Callers decide how to resolve None.
    """
    try:
        from lobby_memory import find_game
        return bool(find_game()[0])
    except Exception:
        return None


def post_lobby(server, payload, me="", timeout=10):
    """POST /v1/lobby: the lobby as read, for the server to interpret.

    The seat records and browser-record windows go as base64; the server
    decodes who sits where and which map the lobby is on (internal/lobby in
    the ladder), and answers with the standings the panel draws. Raises on
    any failure, like _fetch.
    """
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    req = urllib.request.Request(
        f"{server}/v1/lobby", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": USER_AGENT,
                 "X-Player": me or "",
                 **steamauth.headers()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


#: Displayed map name -> preset key, as the server answered. A name that
#: could not be asked about is not cached, so it is asked again.
_KEY_CACHE = {}


def resolve_map_name(server, shown):
    """The preset key for a map name the lobby displays, or "" when unknown.

    Asked of the server (which holds the name table for every language it
    knows) once per name; a key passes straight through. "" when the server
    does not know the name or cannot be reached.
    """
    shown = (shown or "").strip()
    if not shown:
        return ""
    if shown in _KEY_CACHE:
        return _KEY_CACHE[shown]
    if not signed_in():
        return ""
    try:
        key = post_lobby(server, {"shown": shown, "in_lobby": True}).get("map") or ""
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return ""
    _KEY_CACHE[shown] = key
    return key


class MapWatcher(threading.Thread):
    """Name the lobby's map on its own clock, by reading the game's memory.

    Its own thread, so a newly hosted lobby does not wait for the Poller's
    slow full pass to show its map. Reads only: the seat array (to tell one
    lobby from the next), the lobby widget and the map line the lobby is
    drawing now, through lobby_memory. Region hints are kept between passes
    because they say where to look, not what the answer is.
    """

    def __init__(self, out, interval=MAP_SAMPLE_SECONDS, server=""):
        """out is the queue to the panel; interval the seconds between passes;
        server resolves the drawn name to a key (resolve_map_name)."""
        super().__init__(daemon=True)
        self.out = out
        self.interval = interval
        self.server = server
        self._stop = threading.Event()
        self._last = None
        self._map = ""
        # Which lobby the reading belongs to (the seat array's address), and
        # the regions it was found in last time.
        self._sig = 0
        self._hints = None
        # Consecutive passes with no lobby widget. See run().
        self._gone = 0

    def stop(self):
        """Ask the thread to finish."""
        self._stop.set()

    def run(self):
        """Once a second: which lobby is this, is it still open, what map is drawn."""
        while not self._stop.is_set():
            try:
                pid = find_game()[0]
                if not pid:
                    self._map, self._last = "", None
                    self._stop.wait(1.0)
                    continue
                # The seat array is the lobby: a different allocation is a
                # different lobby, and a reading must not outlive its lobby.
                # The map line survives the army setup and lobby browser
                # screens (the label is drawn empty), so it cannot be used
                # to tell lobbies apart itself.
                arr, bases = find_roster_array(pid, hints=self._hints)
                if bases:
                    self._hints = bases
                # Zero is "not found this pass", not "a different lobby":
                # the hinted lookup misses occasionally on an untouched lobby.
                if arr and arr != self._sig:
                    self._sig, self._map = arr, ""
                    forget_map_widget(pid)
                # The lobby widget flickers the same way, so two misses in a
                # row before believing the lobby is gone.
                if in_lobby(pid):
                    self._gone = 0
                else:
                    self._gone += 1
                if self._gone >= LOBBY_GONE_CONFIRM:
                    self._map = ""
                    forget_map_widget(pid)
                else:
                    # Swept fresh every pass, never from a cache, so it names
                    # the lobby open now. Several looks per pass while there
                    # is no answer (the line is only in the widget tree when
                    # the lobby's own panel is drawn, and the table turns
                    # over frame to frame), one look once the map is known.
                    named = (read_map_widget(pid, fresh=True,
                                             tries=1 if self._map else None)
                             or map_from_status(status_text(pid) or ""))
                    if named:
                        self._map = named
                key = resolve_map_name(self.server, self._map) if self._map else None
                if key and key != self._last:
                    self._last = key
                    self.out.put(("map", key))
            except Exception:                        # noqa: BLE001
                pass
            self._stop.wait(self.interval)


class Poller(threading.Thread):
    """Reads the lobby out of the game's memory and reports it to the server.

    Off the UI thread, because a memory scan takes seconds. Each pass: work
    out which screen the game is on, read the roster, seats and map (all
    through lobby_memory and live_seats, read only), GET the standings of the
    players present, and POST a report when a battle starts, is still running,
    or ends. During a battle _watch_for_results takes over with cheap reads.

    Network errors go to the UI as a status rather than being raised: stale
    numbers with a warning beat a panel that vanishes.
    """

    def __init__(self, server, out, interval=POLL_SECONDS,
                 save_battle_results=False):
        """server is the ladder base URL; out the queue to the panel."""
        # Off unless --save-battle-results is given; see _maybe_save_results.
        self.save_battle_results = save_battle_results
        # Whether the multiplayer UI has been seen loaded at any point. Until
        # it has, a low widget count means "not playing multiplayer", not "in
        # a battle". See run().
        self._seen_lobby = False
        # The map line the lobby last drew, "" when none has been read.
        self._status_map = ""
        # Whether a lobby has been read properly since the last battle
        # started. A start is only reported off the back of one.
        self._lobby_confirmed = False
        # When the last battle stopped being watched. None until one has.
        self._battle_ended_at = None
        # Regions already accounted for, so the quick results check reads only
        # what is new. Empty means the next check reads everything once.
        self._known_regions = set()
        # Regions that held the lobby widget when the lobby was last open.
        # Re-read during a battle to notice the lobby coming back.
        self._lobby_bases = set()
        # Where everybody sat on the last reading, so a swap is noticed even
        # when the roster is identical.
        self._last_seats = None
        # The lobby as last read, from which a start report is built once the
        # game is in a battle and the lobby is gone from memory.
        self._lobby_snapshot = None
        # Every change of seating seen in the lobby, for the start report.
        # See the "seats:" log line in the poll loop.
        self._seat_log = []
        # The lobby as last read (seats, records, map signals), the
        # fingerprint of the last reading the server answered, and the
        # faults its last answer named. See _post_reading.
        self._reading = None
        self._lobby_sent = None
        self._faults_seen = []
        # The battle now being fought. An ending has to name the same battle:
        # the server keys a battle on its map and roster.
        self._battle = None
        # Latched, so one battle reports one ending.
        self._end_reported = False
        # Separate from _end_reported: reaching the save screen and how the
        # battle ended are different claims, and a battle can make both.
        self._save_screen_reported = False
        # {text: count} as the end-of-battle screen showed it, and whether
        # the screen's own widget was found. Both per battle.
        self._outcomes = {}
        self._results_widget = False
        # Structural passes spent on this battle's result, and when the last
        # ran. See OUTCOME_TRIES.
        self._outcome_tries = 0
        self._outcome_at = 0.0
        # The verdict as the status slot showed it: quick and unreliable, kept
        # for the battles where the better reading is missed.
        self._status_outcome = None
        # What the status slot has held this battle, distinct and bounded.
        self._status_seen = []
        self._status_seen_last = None
        self._lobby_reported = False
        # When the last "still running" went out. None until a battle starts.
        self._last_beat = None
        self._last_state = STATE_UNKNOWN
        # Consecutive scans reading as a battle; see BATTLE_CONFIRM.
        self._battle_streak = 0
        # Last counts traced, and when. Reset at the start of every battle.
        self._trace_prev = None
        self._trace_at = 0.0
        # A broken lobby, and how many readings have agreed about it.
        self._last_faults = []
        self._fault_runs = 0
        # The map last sent to the panel, so an unchanged one is not resent.
        # Declared here because run() reads it on its first pass.
        self._last_map = None
        # Regions that held the lobby's map line, for the fast recheck.
        self._map_line_bases = set()
        # The local player's name (uploader.detect_player): the seat-array
        # search starts from it.
        self.local = (detect_player() or (None, None))[0]
        super().__init__(daemon=True)
        self.server = server.rstrip("/")
        # "dev" means a server on this machine. The address decides it, so
        # there is no flag to leave switched on by accident.
        self._dev = any(h in self.server
                        for h in ("localhost", "127.0.0.1", "[::1]"))
        self.out = out
        self.interval = interval
        self._stop = threading.Event()

    def stop(self):
        """Ask the thread to finish."""
        self._stop.set()

    def _peer_scan(self, pid):
        """Developer machines only: log who the game still counts as a player.

        Research, 15 November 2026: which of the game's own tables shows a
        player leaving mid-battle. Runs test/peerwatch.py's scan once a
        minute on a thread of its own, writing test/peerwatch.log. The script
        is not part of a built client (client/test is never packaged and the
        import is by path), so this does nothing outside a source checkout.
        """
        if not DEV_TRACE or not pid:
            return
        names = getattr(self, "_peer_names", None)
        now = time.monotonic()
        if not names or now - getattr(self, "_peer_at", 0.0) < PEER_SCAN_SECONDS:
            return
        busy = getattr(self, "_peer_thread", None)
        if busy is not None and busy.is_alive():
            return
        self._peer_at = now
        try:
            if getattr(self, "_peer_mod", None) is None:
                import importlib.util
                path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "test", "peerwatch.py")
                spec = importlib.util.spec_from_file_location("peerwatch", path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                self._peer_mod = mod
            watch = getattr(self, "_peer_watch", None)
            if watch is None or watch.names != names:
                watch = self._peer_watch = self._peer_mod.Watch(names)

            def run():
                try:
                    watch.tick(pid, "battle (from the client)")
                except Exception as e:
                    print("peer scan failed: %r" % (e,))
            self._peer_thread = threading.Thread(target=run, daemon=True)
            self._peer_thread.start()
        except Exception as e:
            print("peer scan unavailable: %r" % (e,))
            self._peer_names = None

    def _peer_check(self, pid):
        """Tell the panel when a player has left the battle (peers.Battle).

        A quick look every few seconds, a wider one now and then, each on a
        thread of its own so the battle loop never waits for it. A player is
        announced only when two looks in a row agree, and never once the
        battle is over: people leaving the results screen are not leavers.
        """
        names = getattr(self, "_peer_names", None)
        if (not pid or not names or len(names) < 2 or peers is None
                or self._end_reported or self._save_screen_reported):
            return
        now = time.monotonic()
        if now - getattr(self, "_peer_look_at", 0.0) < PEER_LOOK_SECONDS:
            return
        busy = getattr(self, "_peer_look", None)
        if busy is not None and busy.is_alive():
            return
        self._peer_look_at = now
        battle = getattr(self, "_peer_battle", None)
        if battle is None:
            me = (detect_player() or (None, None))[1]
            battle = self._peer_battle = peers.Battle(list(names), me)
            # {steam id: when it was seen}, for the reports. See _report_end.
            self._peer_suspect, self._peer_left = set(), {}
            self._peer_near_at = self._peer_full_at = 0.0
        if now - self._peer_full_at >= PEER_FULL_SECONDS:
            depth, self._peer_full_at, self._peer_near_at = "full", now, now
        elif now - self._peer_near_at >= PEER_NEAR_SECONDS:
            depth, self._peer_near_at = "near", now
        else:
            depth = "spots"

        def run():
            try:
                gone = battle.gone(pid, depth)
            except Exception as e:
                self.out.put(("note", "peer check failed: %r" % (e,)))
                return
            if gone is None or battle is not getattr(self, "_peer_battle", None):
                return
            new = sorted(gone & self._peer_suspect - set(self._peer_left))
            for sid in new:
                self._peer_left[sid] = time.monotonic()
                self.out.put(("note", "left the battle: %s (%d)" % (names[sid], sid)))
                self.out.put(("left", (sid, names[sid])))
            self._peer_suspect = gone
            # A battle status like the others: who has gone, to the server.
            if new and self._battle and not self._end_reported:
                self._report_end("player_left")
        self._peer_look = threading.Thread(target=run, daemon=True)
        self._peer_look.start()

    def _watch_for_results(self):
        """Sit out a battle with cheap memory reads, until it ends or the game goes.

        Nobody joins a lobby that is not open, so a battle needs no roster. The
        two questions, has the Save Replay button appeared and is the lobby
        back, are answered from a few megabytes: the button lands in freshly
        committed regions, the lobby in the regions that held its widget last
        time. The status slot is sampled throughout for the game's dialogs and
        verdict. Reports go out as each is seen (see _report_end).

        Returns when the lobby is back or the game process is gone.
        """
        # "New" means new since this battle began; one set for the life of the
        # client made the save-screen detector fail on long battles.
        seen = region_set(self._pid()) or self._known_regions
        bases = self._lobby_bases
        # Per-battle counts, so a count is a count of this battle.
        tally = {}
        fresh = {}
        # Every traced elapsed time is measured from here.
        began = time.monotonic()
        # Baseline for the verdict count, taken while the results screen does
        # not exist yet. Developer machines only.
        self._verdict_base = None
        self._baseline_verdicts(self._pid())
        self._trace_prev = None
        self._trace_at = 0.0
        last_pass = began
        while not self._stop.is_set():
            # Sampled through the wait, not once at the end of it.
            self._sample_status(getattr(self, "_last_pid", None),
                                RESULTS_POLL_SECONDS)
            pid = self._pid()
            self._last_pid = pid
            if not pid:
                # The game process went away mid-battle. Reported as what was
                # seen, not a diagnosis: a crash, an alt-F4 and a power cut
                # look the same from here.
                if self._battle and not self._end_reported:
                    self._end_reported = True
                    self._report_end("game_gone")
                break
            # The heartbeat, from inside this loop because this is where the
            # client spends a battle.
            now = time.monotonic()
            if self._battle and (self._last_beat is None or
                                 now - self._last_beat >= HEARTBEAT_SECONDS):
                self._last_beat = now
                self._report_end("in_progress")
            self._peer_scan(pid)
            self._peer_check(pid)
            self._deployment_check(pid)
            try:
                started = time.monotonic()
                # Whether this pass thinks the battle is finishing. Gates the
                # structural read below.
                ending = False
                # The status slot: one pointer read that says what the UI drew
                # last. None means the pointer led nowhere (an offset that does
                # not match this build), and the scan below is all there is.
                st = status_text(pid)
                if st is not None:
                    self._battle_status(st)
                    if DEV_TRACE and st != getattr(self, "_last_status", None):
                        self._last_status = st
                        print("battle status: +%.1fs %r"
                              % (time.monotonic() - began, st[:60]))
                    # The slot is used for timing, the widgets for truth: the
                    # byte count below is slow to rise, and by then a quick
                    # player has clicked through and the widgets are freed. A
                    # false alarm here costs one wasted pass and reports
                    # nothing.
                    if (SAVE_TEXT in st or RESULTS_TEXT in st
                            or any(w in st for w in RESULT_WORDS)):
                        ending = True

                # Not an else: the status slot has gone null for the rest of
                # a battle before, so the scan always runs as well.
                sig, seen, tally, fresh = scan_battle_signals(
                    pid, seen, tally, fresh)
                if DEV_TRACE:
                    done = time.monotonic()
                    self._trace_scan(sig, tally, began,
                                     took=done - started,
                                     gap=started - last_pass,
                                     fresh=len(fresh))
                    last_pass = done
                if sig["save"] >= SAVE_NEW_MIN:
                    self.out.put(("results", sig["save"]))
                    # The trigger that does not depend on the status slot,
                    # which in production has often held no verdict at all.
                    # Stays true for the rest of the battle, because the
                    # verdict arrives on the screen that replaces this one.
                    ending = True
                    # The battle finished: the Save Replay offer was built.
                    # Reported so a battle nobody saved can be told from a
                    # battle that fell over.
                    if not self._save_screen_reported:
                        self._save_screen_reported = True
                        self._report_end("save_screen_seen")
                # The game's own dialogs. Host leaving first, because it is
                # the answer about the battle, where a drop is about this
                # machine alone. Latched to one report per battle.
                if not self._end_reported:
                    if sig["host_left"] >= HOST_LEFT_NEW:
                        self._end_reported = True
                        self._report_end("host_left")
                    elif sig["dropped"] >= DROPPED_NEW:
                        self._end_reported = True
                        self._report_end("dropped")
                # Last, because it is the slow one and the results screen
                # sits there until somebody clicks it away.
                if ending:
                    self._maybe_read_outcome(pid)
                # Is the lobby back? in_lobby confirms and never denies: its
                # False also covers the menu and the battle browser. The
                # widget count stays as the fallback for a build the pointer
                # walk cannot read.
                back, seen = count_lobby_widget(pid, bases, seen)
                if in_lobby(pid):
                    back = LOBBY_WIDGET_MIN
            except Exception:
                break
            if back >= LOBBY_WIDGET_MIN:
                # Back to the full pass, which refreshes the roster.
                self._report_lobby_back()
                break
        self._known_regions = seen
        # On a battle with no verdict, say what the slot held instead: it tells
        # a verdict that never appeared from one that was not recognised.
        if not self._outcomes and not self._status_outcome:
            kept = getattr(self, "_status_seen", [])
            print("battle ended with no verdict; the status slot held %d "
                  "distinct string(s)%s"
                  % (len(kept),
                     (": " + " | ".join(repr(x[:40]) for x in kept[-12:]))
                     if kept else ""))
        # So the next start waits for the lobby to settle.
        self._battle_ended_at = time.monotonic()

    def _too_soon_after_a_battle(self):
        """Is the lobby still being rebuilt from the battle that just ended? See START_SETTLE."""
        was = getattr(self, "_battle_ended_at", None)
        return was is not None and time.monotonic() - was < START_SETTLE

    def _sample_map(self, pid=None):
        """Latch the lobby's map off the widget drawing it, with the status slot as fallback.

        The widget is what is on screen now; the slot only holds the map line
        after the lobby happens to redraw it.
        """
        try:
            if pid is None:
                pid = self._pid()
            if not pid:
                return
            named = read_map_widget(pid) or map_from_status(status_text(pid) or "")
            if named:
                self._status_map = named
        except Exception:                            # noqa: BLE001
            pass

    def _sample_status(self, pid, seconds):
        """Sleep for `seconds`, reading the status slot every STATUS_SAMPLE_SECONDS.

        A string the game drew and painted over inside one poll is still seen.
        Distinct strings go in the bounded _status_seen list; _battle_status
        does the deciding.
        """
        end = time.monotonic() + seconds
        while not self._stop.is_set():
            if pid:
                try:
                    st = status_text(pid)
                except Exception:
                    st = None
                if st is not None:
                    if st and st != self._status_seen_last:
                        self._status_seen_last = st
                        self._status_seen.append(st)
                        if len(self._status_seen) > STATUS_KEEP:
                            self._status_seen.pop(0)
                    self._battle_status(st)
            if time.monotonic() >= end:
                return
            self._stop.wait(STATUS_SAMPLE_SECONDS)

    def _maybe_read_outcome(self, pid):
        """Read the end-of-battle screen structurally, if it is worth reading again.

        Skipped once answered, once OUTCOME_TRIES is spent, or within
        OUTCOME_RETRY_SECONDS of the last try. Also skipped unless the server
        is on this machine: both readers below are full scans of the game's
        memory, which is not done to a player mid-battle. On a player's
        machine the verdict comes from the status slot alone.
        """
        if self._outcomes or self._outcome_tries >= OUTCOME_TRIES:
            return
        if not self._dev:
            return
        now = time.monotonic()
        if now - self._outcome_at < OUTCOME_RETRY_SECONDS:
            return
        self._outcome_at = now
        self._outcome_tries += 1
        # The verdict count first: the only reader validated against a capture
        # of a real results screen.
        self._read_verdict_rise(pid)
        # The widget sweep once, as a diagnostic: it has never produced a
        # reading in production.
        if self._outcome_tries == 1:
            self._read_outcome(pid)

    def _baseline_verdicts(self, pid):
        """Count the result phrases resident in memory while the battle is still on.

        Only the rise from this baseline means anything: every phrase is
        resident from startup. Taken once, early. A full scan, so developer
        machines only; without it _read_verdict_rise does nothing.
        """
        if not self._dev:
            return
        self._verdict_base = count_verdicts(pid)
        if self._verdict_base is not None:
            print("verdict baseline: %d phrase(s) resident during the battle"
                  % len(self._verdict_base))

    def _read_verdict_rise(self, pid):
        """Which result phrases rose in memory since the baseline (a full scan).

        Every phrase that rose is kept with its rise, not one answer: a team
        screen shows two and nothing here knows which is this player's.
        """
        base = getattr(self, "_verdict_base", None)
        if not base:
            return
        try:
            now = count_verdicts(pid)
        except Exception as e:                   # noqa: BLE001 - diagnostic
            print("verdict scan: FAILED (%s: %s)" % (e.__class__.__name__, e))
            return
        risen = verdicts_risen(base, now)
        if not risen:
            return
        had = bool(self._outcomes)
        for text, n in risen.items():
            if n > self._outcomes.get(text, 0):
                self._outcomes[text] = n
        if not had:
            print("battle result: %r (Method C -- counts that rose)" % risen)

    def _read_outcome(self, pid):
        """The result as the end-of-battle widget tree names it (a full scan).

        Every outcome on screen is kept with a count rather than one picked: a
        team battle shows Victory and Defeat and nothing here knows which row
        is this player's. The raw text carries the margin ("Close Defeat"),
        which the ladder's unit-count rule cannot produce. Failure reports
        nothing and changes nothing.
        """
        had = bool(self._outcomes)
        try:
            ok, outcomes, named = read_results_screen(pid)
        except Exception as e:                   # noqa: BLE001 - diagnostic
            print("results read: FAILED (%s: %s)" % (e.__class__.__name__, e))
            return
        if ok is None:
            print("results read: the game could not be read")
            return
        self._log_results_read(ok, outcomes, named)
        # Merged, never replaced: the Save Replay offer and the Battle Results
        # table are two screens, and a pass on one sees nothing of the other.
        self._results_widget = self._results_widget or bool(ok)
        for text, n in (outcomes or {}).items():
            if n > self._outcomes.get(text, 0):
                self._outcomes[text] = n
        # Logged outside DEV_TRACE: this line is the evidence that the
        # structural read works on another machine.
        if self._outcomes and not had:
            print("battle result: %r (widget=%s, %d pass(es))"
                  % (self._outcomes, ok, self._outcome_tries))

    def _log_results_read(self, ok, outcomes, named):
        """Log what the end-of-battle read saw, every pass, including nothing.

        A silent failure is indistinguishable from a read that never ran.
        Three figures fail in different places: named widgets found at all
        (zero means the sweep is wrong), whether a wanted one was among them
        (no means the names are wrong), and the verdict text hits. Interesting
        names are listed so a renamed button can be found.
        """
        want = ("result", "dismiss", "save", "victor", "defeat", "draw")
        hits = sorted({n for _, n, _ in named
                       if any(w in n.lower() for w in want)})
        print("results read: %d named widget(s), wanted=%s, verdicts=%r%s"
              % (len(named), ok, outcomes or {},
                 (", interesting: " + ", ".join(hits[:12])) if hits else ""))

    def _battle_status(self, st):
        """Act on a status-slot string: latch a verdict, report a dialog, once each per battle.

        The slot churns as names and tooltips are drawn, but what matters
        recurs: a results screen redraws its verdict every second or two and a
        modal dialog stops anything else being drawn. Each report is latched.
        """
        # The verdict, by the game's own shape (is_verdict: "Victory Tickets"
        # is on screen all battle and is not one). First one wins: what the
        # screen said when the battle ended, not what it showed by the time
        # somebody clicked away. Kept under its own name, status_outcome, so
        # it is never confused with the widget reading.
        if not self._status_outcome and is_verdict(st):
            self._status_outcome = st
            # Also promoted into outcomes: the server treats a report with
            # exactly one outcome as the reporter's own claim, which is what
            # names the winning side.
            if not self._outcomes:
                self._outcomes = {st: 1}
            print("battle result: %r (status slot)" % st)
            # Sent now, on its own: the verdict appears after the ending has
            # often gone out already, and nothing would post it otherwise.
            self._report_end("outcome")
        if self._end_reported:
            return
        # Host leaving first: it is the answer about the battle, where a drop
        # is about this machine alone. startswith, because the game renders
        # these with a trailing full stop that the memory strings lack.
        if st.startswith(STATUS_HOST_LEFT):
            self._end_reported = True
            self._report_end("host_left")
        elif st.startswith(STATUS_DROPPED):
            self._end_reported = True
            self._report_end("dropped")
        elif st.startswith(STATUS_STEAM_LOST):
            # From outside this looks like a client that was switched off.
            self._end_reported = True
            self._report_end("steam_lost")
        elif st.startswith(STATUS_DESYNC):
            # Reported even though the desync log is uploaded separately: the
            # log is one file the game overwrites, the dialog cannot be missed.
            self._end_reported = True
            self._report_end("desync")

    def _report_lobby_back(self):
        """Report the ordinary ending: back in the lobby. Latched.

        Without it the archive cannot tell a finished battle from a client
        that stopped reporting; with it, silence means something went wrong.
        """
        if getattr(self, "_lobby_reported", False):
            return
        self._lobby_reported = True
        self._report_end("back_in_lobby")

    def _pid(self):
        """The Napoleon process id, or None."""
        try:
            from lobby_memory import find_game
            return find_game()[0]
        except Exception:
            return None

    def _fetch(self, url):
        """GET a JSON document from the ladder server."""
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT}
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))

    def _prime(self):
        """GET the global ladder so the panel has something before the first scan finishes.

        The lobby-filtered answer replaces it a moment later. Failure is not
        reported; the loop is seconds behind with a real answer.
        """
        try:
            data = self._fetch(f"{self.server}/v1/rankings")
            data["scope"] = "global"
            self.out.put(("ok", data))
        except (urllib.error.URLError, OSError, ValueError, TimeoutError):
            pass

    def run(self):
        """The lobby loop: read the game, fetch standings, report state changes."""
        self._prime()
        while not self._stop.is_set():
            if not signed_in():
                # Locked: no memory reads, no roster, no reports until the
                # sign-in has put a key on file.
                self._last_state = STATE_UNKNOWN
                self._lobby_confirmed = False
                self.out.put(("state", (STATE_UNKNOWN, 0)))
                self.out.put(("map", None))
                self._stop.wait(2.0)
                continue
            blank = ([], STATE_UNKNOWN, 0, set(), None, [], {})
            roster, state, saves, bases, map_key, records, signals = blank
            # Set inside the try, read well after it.
            by_pointer = False
            pid, fighting = None, None
            # True when the game is on neither the lobby nor a battle. The
            # last lobby's roster and map stay in memory after the player
            # leaves it, so every lobby reader would describe a lobby that is
            # gone.
            stale_lobby = False
            try:
                # Which screen is up, as a positive sighting of a lobby widget
                # or a battle widget, never the absence of one. The full scan
                # decides a battle by a low widget count, and a lobby halfway
                # through being rebuilt reads the same way, which is where
                # phantom battle starts came from.
                #
                # The full scan is skipped while the lobby is on screen: it
                # takes seconds, and in a lobby everything it answers is known
                # more cheaply (in_lobby, the seat array, the drawn map line).
                # It still runs elsewhere, because telling a battle from the
                # main menu is the one thing no pointer yet answers.
                pid = self._pid()
                fighting = in_battle(pid)
                by_pointer = in_lobby(pid)
                if fighting:
                    state = STATE_BATTLE
                elif by_pointer:
                    state = STATE_LOBBY
                else:
                    # The lobby marker misses about one reading in eight and
                    # costs milliseconds, so ask again before concluding.
                    if by_pointer is False:
                        for _ in range(LOBBY_RECHECKS):
                            time.sleep(LOBBY_RECHECK_SECONDS)
                            if in_lobby(pid):
                                by_pointer = True
                                break
                if by_pointer and not fighting:
                    state = STATE_LOBBY
                elif fighting is False and by_pointer is False:
                    # Both markers read, both absent: the menus, the lobby
                    # browser, or the loading screen into a battle. No lobby
                    # reader runs. The state is carried over rather than
                    # reset, because the loading screen reads like this too
                    # and a start is only reported from a lobby.
                    stale_lobby = True
                    state = self._last_state or STATE_UNKNOWN
                elif not fighting:
                    # Neither marker, and at least one could not be read. The
                    # scan runs for the roster, hosts and map.
                    (roster, state, saves, bases, map_key, records,
                     signals) = read_roster_state()
                    # False means the widget table was read and held no battle
                    # widget, which overrules the scan's count. None means it
                    # could not be read, and the scan stands.
                    if state == STATE_BATTLE and fighting is False:
                        state = self._last_state or STATE_UNKNOWN
            except Exception:
                # The game closing mid-scan, antivirus interference, a missing
                # privilege: none of them should take the panel down.
                roster, state, saves, bases, map_key, records, signals = blank
            # THE TWO WRITES TO THE GAME'S MEMORY, both patching a known crash
            # in the running game's code, once per game process, and only when
            # the widget table was read and held no battle widget (fighting is
            # False, not None). artilleryfix (a target buffer overrun) must
            # not rewrite code a thread is executing, which a battle would
            # be. luahelperfix (the lobby crash) is safe at any moment but
            # must come before the first lobby, and the menu comes first.
            # Napoleon.exe on disk is never touched; see the two modules.
            if pid and fighting is False and pid != getattr(self, "_patched_pid", None):
                self._patched_pid = pid
                try:
                    import artilleryfix
                    ok, msg = artilleryfix.apply(pid)
                    print(f"artillery fix: ok={ok} {msg}")
                except Exception as e:          # noqa: BLE001
                    print(f"artillery fix skipped: {e!r}")
                try:
                    import luahelperfix
                    ok, msg = luahelperfix.apply(pid)
                    print(f"lobby crash fix: ok={ok} {msg}")
                except Exception as e:          # noqa: BLE001
                    print(f"lobby crash fix skipped: {e!r}")

            if bases:
                # Where the lobby widget lives, so a battle can be sat out by
                # re-reading a few megabytes rather than the whole process.
                self._lobby_bases = bases

            # A low widget count is also what a single-player session that
            # never touched multiplayer looks like, so a battle is only a
            # battle if the multiplayer UI was there to be torn down.
            if state == STATE_LOBBY:
                self._seen_lobby = True
                # Armed by a roster or by the lobby pointer (the scan is
                # skipped in a lobby, so `roster` is empty on those passes).
                # One occupant is enough: a lobby against the CPU has one.
                if roster or by_pointer:
                    self._lobby_confirmed = True
            elif state == STATE_BATTLE and not self._seen_lobby:
                state = STATE_UNKNOWN

            # One thin scan is not a battle: the pass after a battle ends,
            # while the lobby is rebuilt, reads the same way. Wait for a
            # second reading and drop this pass.
            if state == STATE_BATTLE:
                self._battle_streak += 1
                if self._battle_streak < BATTLE_CONFIRM:
                    continue
            else:
                self._battle_streak = 0

            self.out.put(("state", (state, saves)))

            # A battle beginning is the one event nothing else records: a
            # replay is written when a battle ends, so a battle that collapses
            # leaves nothing. Reported from the last lobby reading, because
            # the lobby is gone from memory once the game is in a battle, and
            # only once a real lobby has been seen since the last battle, so
            # a rebuilding lobby cannot produce a phantom start.
            if (state == STATE_BATTLE and self._last_state == STATE_LOBBY
                    and self._lobby_confirmed
                    and not self._too_soon_after_a_battle()):
                self._report_start()
                # Spent. The next start needs its own lobby.
                self._lobby_confirmed = False
            elif (DEV_TRACE and state == STATE_BATTLE
                    and self._last_state == STATE_LOBBY):
                # With the reason: a suppressed start and an undetected one
                # look identical in a log otherwise.
                print("start suppressed: %s (roster had %d)"
                      % ("still settling after the last battle"
                         if self._too_soon_after_a_battle()
                         else "no confirmed lobby since the last battle",
                         len(roster)))
            self._last_state = state

            if state == STATE_BATTLE:
                # No map line during a battle: the lobby it refers to is over.
                self.out.put(("map", None))
                self._watch_for_results()
                continue

            humans = [(n, s) for n, s in roster if s]
            ai = [n for n, s in roster if not s]

            # The seat array (live_seats) is exact and carries SteamIDs, so
            # when it returns anything it replaces the scanned humans. Each
            # record goes to the server as read (roster.seat_records_raw),
            # which says who sits where. Not after leaving a lobby: the seat
            # array keeps its last occupants too.
            raw_seats = []
            # For _wait_watching_map, which runs between passes.
            self._stale_lobby = stale_lobby
            if live_seats is not None and not stale_lobby:
                try:
                    raw_seats = live_seats.read_seats_raw()
                    if raw_seats:
                        # The AI seats are not cleared: this reader finds
                        # seats by SteamID and a CPU has none. A stale CPU
                        # from the scan only misdescribes a lobby; AI seats
                        # are kept out of the battle key and every rating.
                        humans = [(n, sid) for _i, sid, n, _a, _r in raw_seats]
                except Exception:
                    raw_seats = []

            # The end-of-battle table, while it is still on screen and the
            # scan above has just located it. Opt-in; see _maybe_save_results.
            self._maybe_save_results(roster, map_key)

            # The map signals, gathered here and weighed on the server: the
            # line the lobby itself is drawing, the Info line, the browser
            # records, and the thumbnail count (map_key). The full scan is
            # skipped in a lobby, so there the records come from the regions
            # last known to hold them (see scan_records, which the map
            # watcher runs when those are not known yet).
            if state == STATE_LOBBY and not records and not stale_lobby:
                try:
                    records = read_map()[1]
                except Exception:
                    records = []
            # The drawn line is read each pass rather than remembered: every
            # map line the game has ever shown is still in memory, and only
            # the live lobby draws. Cleared the moment the lobby is off
            # screen, so one lobby's map can never name the next.
            if state == STATE_LOBBY:
                self._sample_map()
            if state != STATE_LOBBY:
                self._status_map = ""
                forget_map_widget()
            named = getattr(self, "_status_map", "")
            self._lobby_sids = ({sid for _, sid in humans if sid}
                                if state == STATE_LOBBY else set())
            # The last lobby's players, kept through the battle to say who
            # has left it (see _peer_check). A new lobby is a new battle.
            if state == STATE_LOBBY and humans:
                self._peer_names = {int(sid): n for n, sid in humans if sid}
                self._peer_battle = None
                self._peer_left = {}

            # The reading, kept for the watcher between passes, which re-reads
            # only the map signals. Sent when it differs from what the server
            # last answered; see _post_reading.
            self._reading = {
                "state": state, "stale": stale_lobby, "seats": raw_seats,
                "ai": ai, "records": [] if stale_lobby else records,
                "named": "" if stale_lobby else named,
                "info": [] if stale_lobby else info_names_seen(),
                "listed": map_key or "",
            }
            if DEV_TRACE:
                print("lobby: %d human(s) %r, %d ai %r, %d record window(s), line %r"
                      % (len(humans), [n for n, _ in humans], len(ai), ai,
                         len(self._reading["records"]), named))
            self._post_reading()

            # A lobby the game may refuse to start from (a gap in an
            # alliance's seats), as the server's last answer named it.
            # Reported only once it has survived several readings; see
            # FAULT_READINGS. Counted per pass, not per answer, since an
            # unchanged lobby is not re-sent.
            faults = [] if stale_lobby else list(self._faults_seen)
            if faults and faults == self._last_faults:
                self._fault_runs += 1
            else:
                self._fault_runs = 1 if faults else 0
            self._last_faults = faults
            self.out.put(("fault", faults if self._fault_runs >= FAULT_READINGS
                          else []))
            self._wait_watching_map()

    def _lobby_payload(self, reading):
        """The body for POST /v1/lobby from a reading: bytes as base64.

        One copy of each record window: the same browser record sits in
        several regions. Capped, because this is self-reported bulk and the
        server caps it too.
        """
        seats = [{"index": i, "steam_id": str(sid), "name": n, "army": a,
                  "raw": base64.b64encode(bytes(raw)).decode("ascii")}
                 for i, sid, n, a, raw in reading["seats"]]
        windows = sorted({bytes(w) for w in reading["records"]})[:400]
        return {
            "me": self.local or "",
            "in_lobby": reading["state"] == STATE_LOBBY,
            "seats": seats,
            "ai": list(reading["ai"]),
            "records": [base64.b64encode(w).decode("ascii") for w in windows],
            "shown": reading["named"],
            "info": list(reading["info"])[:64],
            "listed_key": reading["listed"],
        }

    def _post_reading(self):
        """Send the current reading when it has changed since the server last
        answered one, and apply the answer. Failures go to the panel as an
        error and the reading is tried again next time."""
        reading = self._reading
        if reading is None:
            return
        payload = self._lobby_payload(reading)
        fp = hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        if fp == self._lobby_sent:
            return
        try:
            doc = post_lobby(self.server, payload, me=self.local)
        except urllib.error.HTTPError as e:
            # 401: the server holds no good key for us. The reading is fine;
            # the sign-in is not. Tell the panel so it can say so, and leave
            # the reading unsent, so it goes again once a key is accepted.
            if e.code == 401:
                self.out.put(("auth", False))
            self.out.put(("error", str(e)))
            return
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as e:
            self.out.put(("error", str(e)))
            return
        # The server accepted the key: clear any earlier "signed out" notice.
        self.out.put(("auth", True))
        self._lobby_sent = fp
        self._apply_lobby_doc(doc, reading)

    def _apply_lobby_doc(self, doc, reading):
        """What the server made of a reading: the panel's standings and
        seats, the map, the faults, the seating log and the start snapshot."""
        stale = reading["stale"]
        report = doc.get("report") or {}
        players = report.get("players") or []
        seats = {str(n): tuple(v) for n, v in (doc.get("seats") or {}).items()
                 if isinstance(v, (list, tuple)) and len(v) == 2}
        raw_of = {p.get("name"): (p.get("seat_raw"), p.get("seat_index"))
                  for p in players if not p.get("is_ai")}
        key = None if stale else (doc.get("map") or "")
        try:
            self._lobby_host = int(doc["host"]) if doc.get("host") else None
        except (TypeError, ValueError):
            self._lobby_host = None
        self._faults_seen = [f for f in (doc.get("faults") or []) if isinstance(f, int)]

        # One line per CHANGE of seating, in every build: the record of
        # what the panel showed and when. On 1 November 2026 a player
        # was shown in seat 1 and deployed in seat 2, and the release
        # log held nothing to say when, or whether, the seats had
        # moved. The raw byte and the (one-based) array index go with each
        # seat so a wrong decode can be seen without reproducing the lobby.
        arrangement = tuple(sorted(
            (n, t, ps, raw_of.get(n, (None, None))) for n, (t, ps) in seats.items()))
        if not stale and arrangement != getattr(self, "_seats_logged", None):
            self._seats_logged = arrangement
            print("seats: " + ", ".join(
                "%s a%d s%d raw=%s i=%s" % (n, t + 1, ps + 1, r[0], r[1])
                for n, t, ps, r in arrangement) if arrangement else "seats: none read")
            # The same change, kept for the start report, so the server
            # holds how the lobby got to its final seating and not only
            # the final seating. Bounded: a long lobby session is a few
            # dozen changes.
            self._seat_log.append({
                "t": time.time(),
                "seats": [{"name": n, "team": t + 1, "slot": ps + 1,
                           "raw": r[0], "index": r[1]}
                          for n, t, ps, r in arrangement]})
            del self._seat_log[:-20]      # the start body is read to 32 KB
        # Kept from the last real lobby while stale: the loading screen
        # into a battle reads as stale, and the start is built from this.
        # The players are as the server decoded them: name and SteamID,
        # one-based team and slot, the byte and index behind them, army.
        if not stale:
            self._lobby_snapshot = {
                "map": key or "",
                "host": report.get("host") or "",
                "host_name": report.get("host_name") or "",
                "players": players,
            }
        if key != self._last_map:
            self._last_map = key
            # In every build: which map the server named and from which
            # signal, so a blank map label can be traced from the log.
            print("map: %s (%s%s)" % (key or "none", doc.get("map_from") or "no signal",
                                       (", shown " + repr(doc["map_shown"]))
                                       if doc.get("map_shown") else ""))
            self.out.put(("map", key))
        data = dict(doc)
        data.pop("report", None)
        self.out.put(("ok", data))

    def _report_start(self):
        """POST /v1/gameStart: a battle began, from the last lobby reading.

        The body is the lobby snapshot: map, host, and each player's name,
        Steam ID, seat and army. Best effort on screen, but logged either way,
        with the reason when nothing is sent: this is the one event nothing
        else records.
        """
        if not signed_in():
            print("start not reported: not signed in")
            return
        snap = self._lobby_snapshot
        if not snap or not snap.get("players"):
            print("game start: nothing reported -- no lobby reading was held")
            return
        # One player means one human against the CPU: a test game that earns
        # no rating and would spoil the finish-rate. Reported anyway against a
        # local server, which is how the chain is tested without eight people.
        if len(snap["players"]) < 2 and not self._dev:
            print("game start: not reported -- one human, so a battle "
                  "against the CPU (reported when the server is local)")
            return
        self._lobby_snapshot = None
        # How the lobby's seating got here, as seconds before this report.
        # Cleared for the next lobby.
        now = time.time()
        snap["seat_log"] = [{"t": round(now - e["t"], 1), "seats": e["seats"]}
                            for e in self._seat_log]
        self._seat_log = []
        # Held for the ending, which must name the same battle.
        self._battle = snap
        # So a postbattle file can be told to be this battle's.
        self._battle_began = time.time()
        # Per-battle state; see __init__ for what each is.
        self._end_reported = False
        self._save_screen_reported = False
        self._outcomes = {}
        self._results_widget = False
        self._outcome_tries = 0
        self._outcome_at = 0.0
        self._status_outcome = None
        self._status_seen = []
        self._status_seen_last = None
        self._lobby_reported = False
        self._last_beat = None
        # Deployment: whether its panel has been seen this battle, how many
        # readings in a row it has then been missing, and when the fighting
        # was taken to have begun (time.monotonic(), or None). See
        # _deployment_check.
        self._deploy_seen = False
        self._deploy_missing = 0
        self._fight_began = None
        try:
            body = json.dumps(snap).encode("utf-8")
            req = urllib.request.Request(
                f"{self.server}/v1/gameStart", data=body, method="POST",
                headers={"Content-Type": "application/json",
                         "User-Agent": USER_AGENT,
                         "X-Player": self.local or "",
                         **steamauth.headers()})
            with urllib.request.urlopen(req, timeout=10) as r:
                print("game start: reported %s, %d player(s), server said %s"
                      % (snap.get("map") or "?", len(snap["players"]),
                         r.getcode()))
        except Exception as e:                   # noqa: BLE001 - never fatal
            print("game start: report FAILED (%s: %s)"
                  % (e.__class__.__name__, e))

    def _trace_scan(self, sig, tally, began, took, gap, fresh=0):
        """Print what the battle scan is seeing. Developer builds only (DEV_TRACE).

        A line when the counts change, when a pass was slow, and once a minute
        regardless, so a quiet log still proves the loop is alive. Elapsed
        time is from the start of the battle.
        """
        now = time.monotonic()
        counts = (sig["save"], sig["host_left"], sig["dropped"])
        slow = took >= SLOW_PASS_SECONDS or gap >= SLOW_PASS_SECONDS
        if not (counts != self._trace_prev or slow
                or now - self._trace_at >= 60):
            return
        self._trace_prev = counts
        self._trace_at = now
        print("battle scan: +%.1fs save=%d host_left=%d dropped=%d "
              "regions=%d fresh=%d pass=%dms gap=%.2fs%s"
              % (now - began, counts[0], counts[1], counts[2], len(tally),
                 fresh, took * 1000, gap, "  SLOW" if slow else ""))

    def _deployment_check(self, pid):
        """Note the moment deployment ends and the fighting begins.

        The game puts the battle's widgets up at the start of deployment, so
        "battle started" is really "deployment started". The fighting begins
        when the deployment panel leaves the screen while the battle's own
        widgets stay. Two readings in a row without the panel are needed, so
        one bad reading does not end deployment early. Nothing is sent from
        here: every report from then on says how long ago it was (fight_ago
        in _report_end), so a lost report does not lose it.

        Never noted when this client did not see the panel at all, such as
        one started after deployment was over: no guess is made.
        """
        if not self._battle or getattr(self, "_fight_began", None) is not None:
            return
        try:
            placing = in_deployment(pid)
            if placing is None:
                return
            if placing:
                self._deploy_seen = True
                self._deploy_missing = 0
                return
            if not getattr(self, "_deploy_seen", False):
                return
            self._deploy_missing = getattr(self, "_deploy_missing", 0) + 1
            if self._deploy_missing >= 2 and in_battle(pid):
                # Counted from the first reading without the panel.
                self._fight_began = time.monotonic() - RESULTS_POLL_SECONDS
                print("deployment over: fighting began")
        except Exception as e:                   # noqa: BLE001 - never fatal
            print(f"deployment check skipped: {e!r}")

    def _report_end(self, kind):
        """POST /v1/gameStart with a kind: how a battle ended, or that it is still running.

        The same body as the start (the server keys a battle on its map and
        roster) plus kind, the outcomes read off the screen, and the game's
        own results table if the post-battle script wrote one. Best effort,
        logged either way. For a host leaving this is the only trace: no
        replay is written and no desync file.
        """
        if not signed_in():
            return
        snap = self._battle
        if not snap:
            return
        body = dict(snap)
        body["kind"] = kind
        # Every outcome on screen with its count, not one answer: a team
        # battle shows both. results_widget says the screen's own button was
        # found, so a reading from the wrong screen is recognisable later.
        if getattr(self, "_outcomes", None):
            body["outcomes"] = self._outcomes
        if getattr(self, "_results_widget", False):
            body["results_widget"] = True
        # The status-slot reading under its own name, never merged: one is a
        # fact about the widget tree, the other about what was last drawn.
        if getattr(self, "_status_outcome", None):
            body["status_outcome"] = self._status_outcome
        # The game's results table from POSTBATTLE_FILE, if written since this
        # battle began. Attached to every report from then on, so whichever
        # report goes out last carries it.
        post = self._postbattle_since(getattr(self, "_battle_began", 0))
        if post is not None:
            body["postbattle"] = post
        # Who has left the battle so far and how long ago, oldest first. On
        # the report that says so and on every one after it.
        gone = dict(getattr(self, "_peer_left", None) or {})
        if gone:
            now = time.monotonic()
            names = getattr(self, "_peer_names", None) or {}
            body["left"] = [{"steam_id": str(sid), "name": names.get(sid, ""),
                             "ago": round(now - at, 1)}
                            for sid, at in sorted(gone.items(), key=lambda kv: kv[1])]
        # How long ago the fighting began, once deployment has been seen to
        # end. See _deployment_check.
        if getattr(self, "_fight_began", None) is not None:
            body["fight_ago"] = round(time.monotonic() - self._fight_began, 1)
        # How far the game's own clock has run and how much memory it holds
        # (gamestats.py), so the server can tell how fast the battle ran.
        # Either is left out when it cannot be read.
        try:
            import gamestats
            body.update(gamestats.read(game_pid()))
        except Exception:                        # noqa: BLE001 - never fatal
            pass
        try:
            req = urllib.request.Request(
                f"{self.server}/v1/gameStart",
                data=json.dumps(body).encode("utf-8"), method="POST",
                headers={"Content-Type": "application/json",
                         "User-Agent": USER_AGENT,
                         "X-Player": self.local or "",
                         **steamauth.headers()})
            with urllib.request.urlopen(req, timeout=10) as r:
                # The verdict is named in the log, so a verdict never read can
                # be told from one read and dropped on the way out.
                print("battle end: reported %s, outcome %r, server said %s"
                      % (kind, body.get("status_outcome") or
                         body.get("outcomes") or None, r.getcode()))
        except Exception as e:                   # noqa: BLE001 - never fatal
            print("battle end: report FAILED (%s: %s)"
                  % (e.__class__.__name__, e))

    def _postbattle_since(self, began):
        """Read POSTBATTLE_FILE if it was written after `began` and parses. Else None.

        Parsed here so a half-written file is dropped on this side rather
        than sent as junk.
        """
        try:
            st = os.stat(POSTBATTLE_FILE)
            if st.st_mtime < began or st.st_size > (64 << 10):
                return None
            with open(POSTBATTLE_FILE, "r", encoding="utf-8") as f:
                doc = json.load(f)
            return doc if isinstance(doc, dict) and "info" in doc else None
        except (OSError, ValueError):
            return None

    def _maybe_save_results(self, roster, map_key):
        """Write the end-of-battle table to a file in RESULTS_DIR, once per battle.

        Off unless --save-battle-results. Reads the results screen out of the
        game's memory (results.read_now, a few megabytes in regions the scan
        has already found) and writes it locally; nothing reads RESULTS_DIR
        and it is sent nowhere. Research material: the kills and losses
        columns are still wrong, so the file keeps every string in address
        order under the parsed table.
        """
        if not self.save_battle_results:
            return
        try:
            regions = results_regions()
            if not regions:
                # No results screen. Arm for the next one.
                self._saved_results = None
                return
            if getattr(self, "_saved_results", None) == frozenset(regions):
                return  # Same screen as last poll; already written.

            pid, _name = find_game()
            if not pid:
                return
            import results as results_reader

            text, rows = results_reader.read_now(
                pid, regions,
                {"map": map_key or "unknown",
                 "roster": ", ".join(n for n, _s in roster) or "unknown"},
            )
            if not text:
                return

            os.makedirs(RESULTS_DIR, exist_ok=True)
            path = os.path.join(
                RESULTS_DIR, time.strftime("battle_%Y%m%d_%H%M%S.txt"))
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            self._saved_results = frozenset(regions)
            self.out.put(("note", f"battle results saved: {len(rows)} rows"))
        except Exception as e:
            # Never take the panel down for a bonus reading, but say so once:
            # a bare pass hid a missing hidden import for a whole release.
            if not getattr(self, "_results_warned", False):
                self._results_warned = True
                self.out.put(("note", f"battle results unavailable: "
                                      f"{type(e).__name__}: {e}"))

    def _wait_watching_map(self):
        """Sleep out the poll interval, re-reading the map signals cheaply every MAP_RECHECK_SECONDS.

        Re-reads only the drawn map line and the regions that held the browser
        records last time, so a map that appears or changes just after a full
        pass shows in about a second. A changed signal is sent to the server
        (the reading's fingerprint decides), which answers with the map.
        Never clears one: silence means the regions moved, and the next full
        pass re-finds them.
        """
        deadline = time.monotonic() + self.interval
        while not self._stop.is_set() and time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            self._stop.wait(min(MAP_RECHECK_SECONDS, max(remaining, 0)))
            if self._stop.is_set():
                return
            reading = self._reading
            if reading is None or reading["stale"]:
                # Out of the lobby: these records are the last lobby's. The
                # next lobby gets a prompt walk for its host's record.
                self._host_scan_at, self._host_scan_gap = 0.0, 0.0
                continue
            try:
                self._sample_map()
                # getattr: the attribute is only created by a map line being
                # read or a non-lobby screen being seen, so a client started
                # inside a lobby had none, and reading it raised into the
                # except below on every tick, silently, for the whole lobby.
                named = getattr(self, "_status_map", "")
                changed = named != reading["named"]
                reading["named"] = named
                if not self._last_map:
                    # No map yet: the cheap regions first, then, paced, a
                    # walk of the whole process. The walk is not only for a
                    # client started with the lobby already up: the regions
                    # remembered can be full of other hosts' records and still
                    # miss this lobby's, as when the lobby was reached by an
                    # invitation and its Info line is the only trace of the
                    # map (11 November 2026).
                    _guess, records = read_map()
                    if time.monotonic() >= getattr(self, "_host_scan_at", 0.0):
                        gap = min(max(getattr(self, "_host_scan_gap", 0.0) * 2,
                                      HOST_SCAN_SECONDS), HOST_SCAN_MAX_SECONDS)
                        self._host_scan_gap = gap
                        self._host_scan_at = time.monotonic() + gap
                        records = scan_records() or records
                    if records:
                        fresh = {bytes(w) for w in records}
                        if fresh != {bytes(w) for w in reading["records"]}:
                            reading["records"] = list(fresh)
                            changed = True
                    info = info_names_seen()
                    if info and info != reading["info"]:
                        reading["info"] = info
                        changed = True
                if changed:
                    self._post_reading()
            except Exception:
                continue


class Overlay:
    """The panel itself: a borderless topmost tkinter window drawn on one canvas.

    Owns the Poller and MapWatcher threads and drains their queue on the Tk
    thread. Besides drawing, it saves its position to STATE_FILE, lists the
    game's replay folder to confirm a replay was saved, runs the uploader
    while collapsed, downloads map pictures into MAP_CACHE_DIR, and POSTs a
    game-closed notice before quitting.
    """

    def __init__(self, root, server, demo=False, scale=None, watch_game=True,
                 opacity=DEFAULT_OPACITY, update_to=None,
                 save_battle_results=False):
        """Build the window and start the threads (none in --demo)."""
        self.root = root
        self.server = server.rstrip("/")
        self.demo = demo
        # The newest version the server advertises, if newer than this one.
        self.update_to = update_to
        self.queue = queue.Queue()
        self.players = []
        # The lobby's map, as read from memory, and the window showing it.
        self.map_key = None
        self._map_win = None
        # (map, shape, my seat) the open map window was drawn for.
        self._map_drawn_for = None
        # Alliances whose seats have a hole in them, once several readings
        # have agreed. Empty in a healthy lobby.
        self.lobby_fault = []
        # {name: (alliance, position)} for the lobby on screen, empty when the
        # seats could not be read.
        self.seats = {}
        # What the ladder expects of the battle this lobby would be, and what
        # it would do to each rating, as the server worked it out (lobby_odds):
        # two sides, or None when it sent none. A line under each side.
        self.odds = None
        # The local player's name, as the game knows it. Sent by the Poller.
        self.me = ""
        self.ai = []
        self.scope = "global"
        self.status = "starting"
        self.last_ok = None

        # Scaled from the OS DPI so the panel is the same physical size on
        # any monitor.
        if scale is None:
            try:
                scale = root.winfo_fpixels("1i") / 96.0
            except tk.TclError:
                scale = 1.0
        self.s = max(0.8, min(scale, 3.0))

        self.w = int(BASE_W * self.s)
        self.h = int(BASE_H * self.s)
        self.tab_w = int(BASE_TAB_W * self.s)
        self.tab_h = int(BASE_TAB_H * self.s)
        self.collapsed = False
        # Players who have left the battle being fought: {steam id: name}.
        # Taken off the drawn roster until the next lobby. And the notices
        # now showing over the collapsed badge: [(name, shown until)].
        self.left = {}
        self._notices = []
        # The last lobby the server described: (players, seats, ai, odds).
        # Shown for the length of the battle that follows it.
        self._battle_roster = None
        self.watcher = None
        self._stopping = False
        self.auto_hidden = False
        # Whether the server accepts our Steam key. None until a POST has been
        # answered: True on a 200, False on a 401. A key on file that the
        # server rejects (expired, revoked, or for another server) reads as
        # signed in everywhere local, so this is the only sign of it.
        self.auth_ok = None
        # None until the first check: "unknown" and "not running" differ, and
        # only the second earns the footer notice.
        self.game_running = None
        # Which screen the game is on, from its memory. See _on_state.
        self.game_state = STATE_UNKNOWN
        # When the panel has announced it is about to collapse and has not
        # yet. Drives the footer only.
        self._hiding_at = None
        # What the launcher is doing before the game is up ("Steam is
        # starting..."), shown in the footer instead of "no live game" while
        # the launch is still in hand. Empty once the game has been started.
        self.launch_note = ""
        # The save-widget count while the battle was running, so a rise above
        # it is the results screen. None until sampled.
        self._save_base = None
        # Whether the save-the-replay message has been shown for this battle.
        self._asked_to_save = False
        # The .replay files that existed when this battle started, so a new
        # one can be recognised. None means the folder could not be read.
        self._replays_before = None
        # Whether a new replay has appeared since: turns the warning into a
        # confirmation.
        self._saved_seen = False
        # Life cycle: wait for a game, sit beside it, report its exit and go.
        # Auto-close is armed by _game_seen, so it cannot fire while waiting.
        self._game_seen = False
        self._game_gone = 0
        self._closing = False
        self._close_tries = 0

        root.title("NTW3 Ladder")
        root.overrideredirect(True)      # no OS title bar; we draw our own
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", opacity)
        except tk.TclError:
            pass
        # After -alpha, which replaces the extended style word rather than
        # adding to it; NOACTIVATE set before it is lost.
        root.update_idletasks()
        _no_activate(root)
        root.configure(bg=EDGE)

        x, y = self._restore_position()
        root.geometry(f"{self.w}x{self.h}+{x}+{y}")

        self.canvas = tk.Canvas(
            root, width=self.w, height=self.h,
            highlightthickness=0, bd=0, bg=BODY,
        )
        self.canvas.pack(fill="both", expand=True)

        px = max(9, int(11 * self.s))
        self.f_title = tkfont.Font(family=self._pick_font(TITLE_FONTS),
                                   size=int((px + 2) * 1.2))
        self.f_row = tkfont.Font(family=self._pick_font(TITLE_FONTS), size=px + 1)
        self.f_small = tkfont.Font(family=self._pick_font(TITLE_FONTS),
                                   size=max(9, px + 1))

        self._make_draggable()
        self.root.bind("<Escape>", lambda e: self.quit())
        # Double-click anywhere toggles, so the panel can always be dismissed
        # even if the automatic hide never fires.
        self.canvas.bind("<Double-Button-1>", lambda e: self.toggle())
        # The hover text: the window showing it, the timer that opens it,
        # and the regions drawn on this pass as [(x0, y0, x1, y1, text)].
        self._tip = None
        self._tip_after = None
        self._tip_regions = []
        # The account menu: open or not, whether disconnect is waiting for its
        # second click, and whether a sign-in or sign-out is in flight.
        self._menu_open = False
        self._menu_confirm = False
        self._menu_busy = ""
        self._menu_consumed = False
        # A sign-in waiting on the browser: (url to reopen, cancel event), or
        # None. Drawn by _draw_locked.
        self._signin = None
        # The saved-armies menu (armies.py). The button is there only when the
        # army hook is in the game folder; nothing here installs it. `lobby`
        # is the hook's last answer, None when no lobby answered.
        self._armies_open = False
        # The name being typed for "Save the army in the lobby", or None:
        # {"var", "entry", "default", "prev"}. See _name_open.
        self._naming = None
        self._armies_hook = bool(armies) and armies.hook_installed()
        self._armies = {"busy": "", "note": "", "lobby": None, "mine": [],
                        "public": [], "label": "", "builds": []}
        # The army row whose X has been clicked once and is waiting for the
        # second click to confirm removal; None when nothing is armed.
        self._army_confirm = None

        self.draw()
        if demo:
            self.players = DEMO_PLAYERS
            self.players[0]["host"] = dict(DEMO_HOST[DEMO_HOST_MARK], mark=DEMO_HOST_MARK)
            self.players[1]["redcoatz"]["version"] = VERSION
            self.players[0]["redcoatz"]["version"] = VERSION
            self.seats = DEMO_SEATS
            self.odds = lobby_odds(DEMO_ODDS)
            self.status = "demo data"
            self.draw()
        else:
            self.poller = Poller(self.server, self.queue,
                                 save_battle_results=save_battle_results)
            self.poller.start()
            self.mapwatch = MapWatcher(self.queue, server=self.server)
            self.mapwatch.start()
            self.root.after(200, self._drain)
        self.root.after(PANEL_CHECK_MS, self._hold_on_top)
        if watch_game:
            self.root.after(1000, self._check_game)
        else:
            # --no-auto-hide turns off collapsing and the follow-the-game-out
            # exit, not the footer's game-running report.
            self.root.after(1000, self._poll_game_presence)

    def _hold_on_top(self):
        """Every PANEL_CHECK_MS, re-raise the panel if a topmost window covers it.

        Raising only when covered keeps the common case to a walk of a few
        window handles and avoids a raise war. Skipped while the map window
        is open (it holds itself on top) or a hover tip is showing. The map's
        liveness is checked against the window, not the reference: a dead
        Toplevel left here once switched the re-raise off for good.
        """
        win = self._map_win
        if win is not None and not win.winfo_exists():
            self._map_win = win = None

        if not win and self._tip is None and _covered(self.root):
            _win32_raise(self.root)
        self.root.after(PANEL_CHECK_MS, self._hold_on_top)

    def _pick_font(self, candidates):
        """First candidate the system has, so a missing font degrades to the next serif."""
        try:
            have = {f.lower() for f in tkfont.families(self.root)}
        except tk.TclError:
            return candidates[-1]
        for f in candidates:
            if f.lower() in have:
                return f
        return candidates[-1]

    # ---- window behaviour --------------------------------------------------

    def _make_draggable(self):
        """Drag by the body (there is no title bar); the position is saved on release."""
        self._drag = {"x": 0, "y": 0}

        def press(e):
            self._drag["x"], self._drag["y"] = e.x, e.y
            # Canvas item bindings fire before this one: a click the menu
            # handled says so, and any other click closes it.
            if self._menu_consumed:
                self._menu_consumed = False
            elif self._menu_open or self._armies_open:
                self._menu_open = False
                self._armies_open = False
                self._menu_confirm = False
                self._name_close()
                self.draw()

        def drag(e):
            x = self.root.winfo_x() + e.x - self._drag["x"]
            y = self.root.winfo_y() + e.y - self._drag["y"]
            self.root.geometry(f"+{x}+{y}")

        self.canvas.bind("<Button-1>", press)
        self.canvas.bind("<B1-Motion>", drag)
        self.canvas.bind("<ButtonRelease-1>", lambda e: self._save_position())

    def _restore_position(self):
        """The panel's saved position from STATE_FILE, or a default."""
        return _saved_position(self.root, self.w)

    def _save_position(self):
        """Write the panel's position to STATE_FILE."""
        self._state_write(x=self.root.winfo_x(), y=self.root.winfo_y())

    @staticmethod
    def _state_read():
        """Read STATE_FILE as a dict; empty if missing or unreadable."""
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _state_write(self, **kw):
        """Merge keys into STATE_FILE rather than replacing it.

        The panel's position and the map window's share this file.
        """
        d = self._state_read()
        d.update(kw)
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(d, f)
        except OSError:
            pass  # a panel that cannot save its position still works

    def _map_position(self, w, h):
        """Where the map window opens: where the player last dragged it, else centred.

        A saved position off every screen is refused: monitors change.
        """
        d = self._state_read()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        try:
            x, y = int(d["map_x"]), int(d["map_y"])
            if -50 <= x <= sw - 100 and -50 <= y <= sh - 100:
                return x, y
        except (KeyError, ValueError, TypeError):
            pass
        return max(0, (sw - w) // 2), max(0, (sh - h) // 2)

    def quit(self):
        """Save the position and destroy the window once the current event has unwound.

        Destroying Tk from inside one of its own event handlers corrupts
        Tcl's heap and kills the process with no traceback.
        """
        self._save_position()
        self.root.after_idle(self.root.destroy)

    def _shutdown(self, notify=True):
        """Report the exit to the server (unless already done), then exit the process.

        os._exit, because the poller and uploader are daemon threads and one
        blocked in a socket read or a memory read can keep a headless process
        alive after the window has gone.
        """
        try:
            self._stopping = True
            self._save_position()
            if notify:
                self._notify_closed()
            if getattr(self, "poller", None):
                self.poller.stop()
            if getattr(self, "mapwatch", None):
                self.mapwatch.stop()
            self.root.destroy()
        except Exception:
            pass
        finally:
            os._exit(0)

    # ---- collapse ----------------------------------------------------------

    def _watch_replays(self, on):
        """Run the replay uploader on a thread while the panel is collapsed.

        Collapsed is the normal state during a battle, which is when a replay
        gets written. The uploader (uploader.Uploader) scans the game's replay
        folder, REPLAY_DIR, every 20 seconds and uploads new .replay files to
        the ladder server.
        """
        if on and self.watcher is None:
            try:
                from uploader import Uploader, REPLAY_DIR, detect_player
                name, _sid = detect_player() or (None, None)
                up = Uploader(self.server, name, REPLAY_DIR)

                def loop():
                    """Scan REPLAY_DIR and upload new replays every 20 s while collapsed."""
                    while self.collapsed and not self._stopping:
                        try:
                            for path in up.scan():
                                up.upload(path)
                            up.drain_queue()
                        except Exception:
                            pass          # a failed pass must not kill the panel
                        time.sleep(20)
                    self.watcher = None

                self.watcher = threading.Thread(target=loop, daemon=True)
                self.watcher.start()
            except Exception:
                self.watcher = None

    def toggle(self, collapsed=None):
        """Shrink to the small badge, or restore.

        Collapsing rather than hiding: a window that disappears leaves the
        player no way to get it back without a hotkey.
        """
        want = (not self.collapsed) if collapsed is None else collapsed
        if want == self.collapsed:
            return
        self.collapsed = want
        self._notices = []
        self._watch_replays(want)
        if want:
            self.canvas.config(width=self.tab_w, height=self.tab_h)
            self.root.geometry(f"{self.tab_w}x{self.tab_h}")
        else:
            self.canvas.config(width=self.w, height=self.h)
            self.root.geometry(f"{self.w}x{self.h}")

        # Make Windows apply the resize now. A borderless topmost window over
        # a fullscreen game otherwise waits for input before redrawing, which
        # is no good when the message is "save the replay now". Safe because
        # every caller is on the Tk thread.
        try:
            self.root.update_idletasks()
            self.root.lift()
            self.root.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.draw()

    def _on_state(self, payload):
        """React to the game moving between the lobby and a battle (from the Poller).

        Read from the game's memory rather than window titles: a title says a
        window exists, not which screen it shows.
        """
        state, saves = payload

        # The results screen reads as STATE_BATTLE, so it is found by the Save
        # Replay button appearing. Coming back out for it is the point: the
        # button is the last moment the replay can be saved.
        if state == STATE_BATTLE:
            if self._save_base is None:
                self._save_base = saves
            elif save_button_showing(saves, self._save_base):
                self._on_results_screen()
        else:
            self._save_base = None

        if state == self.game_state:
            return
        was, self.game_state = self.game_state, state

        # The lobby empties while the battle loads, and the panel has by then
        # been handed the top of the ladder in its place. Put back the lobby
        # that started this battle: those are the players in it.
        if state == STATE_BATTLE and self._battle_roster:
            self.players, self.seats, self.ai = (
                list(self._battle_roster[0]), dict(self._battle_roster[1]),
                list(self._battle_roster[2]))
            self.odds = self._battle_roster[3]
            self.scope = "lobby"

        # Into a battle: say so, then get out of the way. A panel that
        # vanishes without a word reads as a crash.
        if state == STATE_BATTLE and was == STATE_LOBBY:
            # Snapshot the replay folder now: a file appearing after this is
            # this battle's replay, even from a player quick to save.
            self._replays_before = self._replay_names()
            self._saved_seen = False
            self.left = {}
            # The map goes with the lobby it describes.
            self._close_map()
            if not self.collapsed:
                self._hiding_at = time.time() + BATTLE_HIDE_DELAY
                self.root.after(int(BATTLE_HIDE_DELAY * 1000),
                                self._hide_for_battle)
                self._tick_hide()

        # Back to the lobby: undo only a collapse the panel made itself.
        if state == STATE_LOBBY:
            self._asked_to_save = False
            self.left = {}
            self._clear_notices()
            if self.collapsed and self.auto_hidden:
                self._hiding_at = None
                self.auto_hidden = False
                self.toggle(False)

    # ---- players leaving a battle -----------------------------------------

    def _on_left(self, sid, name):
        """A player has left the battle: off the list, and say so.

        Collapsed, the badge grows into a one-line notice for a few seconds
        and shrinks back. Open, the name simply goes from the roster. Not
        after the battle is over: leaving the results screen is not leaving.
        """
        if self._asked_to_save or sid in self.left:
            return
        self.left[sid] = name
        # In the log, so "did it show" has an answer after the battle.
        print("left the battle: %s; %s" % (name, "notice shown" if self.collapsed
                                           else "panel open, taken off the list"))
        if self.collapsed:
            self._notices.append((name, time.time() + LEFT_NOTICE_SECONDS))
            self._size_notice()
            self.root.after(int(LEFT_NOTICE_SECONDS * 1000) + 50,
                            self._expire_notices)
        self.draw()

    def _notice_size(self):
        n = max(1, len(self._notices))
        return self.w, int((14 + 20 * n) * self.s)

    def _size_notice(self):
        """Fit the collapsed window to the notices showing, or back to the badge."""
        if not self.collapsed:
            return
        w, h = self._notice_size() if self._notices else (self.tab_w, self.tab_h)
        self.canvas.config(width=w, height=h)
        self.root.geometry(f"{w}x{h}")
        try:
            self.root.update_idletasks()
            self.root.lift()
            self.root.attributes("-topmost", True)
        except tk.TclError:
            pass

    def _expire_notices(self):
        now = time.time()
        keep = [n for n in self._notices if n[1] > now]
        if len(keep) != len(self._notices):
            self._notices = keep
            self._size_notice()
            self.draw()

    def _clear_notices(self):
        if self._notices:
            self._notices = []
            self._size_notice()

    def _has_left(self, p):
        """Has this player of the roster left the battle being fought?"""
        if not self.left:
            return False
        return (str(p.get("name")) in self.left.values()
                or str(p.get("steam_id") or "-") in {str(k) for k in self.left})

    def _draw_notice(self):
        """The collapsed badge, grown to say who has left."""
        c = self.canvas
        c.delete("all")
        s = self.s
        w, h = self._notice_size()
        c.create_rectangle(0, 0, w, h, fill=EDGE, outline="")
        c.create_rectangle(1, 1, w - 2, h - 2, fill=GOLD, outline="")
        c.create_rectangle(int(3 * s), int(3 * s), w - int(3 * s) - 1,
                           h - int(3 * s) - 1, fill=HEADER, outline="")
        y = int(7 * s) + int(10 * s)
        for name, _until in self._notices:
            if len(name) > 22:
                name = name[:21] + "…"
            c.create_text(w // 2, y, text=f"{name} has left the game",
                          fill=TITLE, font=self.f_row)
            y += int(20 * s)

    def _replay_names(self):
        """List the .replay file names in the game's replay folder (uploader.REPLAY_DIR).

        A listing only; nothing is opened. None if the folder cannot be read,
        kept apart from empty so the reminder never claims a replay was saved
        because a listing failed.
        """
        try:
            from uploader import REPLAY_DIR
            return {n for n in os.listdir(REPLAY_DIR)
                    if n.lower().endswith(".replay")}
        except Exception:                  # noqa: BLE001 - missing, denied...
            return None

    def _on_results_screen(self):
        """Come back out and ask for the replay to be saved. Once per battle."""
        if self._asked_to_save:
            return
        self._asked_to_save = True
        self._hiding_at = None
        if self.collapsed and self.auto_hidden:
            self.auto_hidden = False
            self.toggle(False)
        self._watch_for_save()
        self.draw()

    def _watch_for_save(self):
        """List the replay folder every half second while the reminder is up.

        A new .replay file is the one certain sign the replay was saved.
        """
        if not self._asked_to_save or self._saved_seen:
            return
        now = self._replay_names()
        if now is not None and self._replays_before is not None:
            if now - self._replays_before:
                self._saved_seen = True
                self.draw()
                return
        self.root.after(500, self._watch_for_save)

    def _tick_hide(self):
        """Redraw while the collapse countdown runs, so the counter moves."""
        if not self._hiding_at:
            return
        self.draw()
        self.root.after(400, self._tick_hide)

    def _hide_for_battle(self):
        """Collapse after the countdown, unless the player has already acted by hand."""
        self._hiding_at = None
        if self.game_state == STATE_BATTLE and not self.collapsed:
            self.auto_hidden = True
            self.toggle(True)
        self.draw()

    def _check_game(self):
        """Every GAME_CHECK_SECONDS: is the game still running, and should the panel collapse.

        Only ever overrides a collapse the panel made itself; a collapse by
        hand stays. Follows the game out: once Napoleon has been seen and is
        gone for GAME_GONE_CHECKS checks, report and exit, so no headless
        memory-scanning process is left behind.
        """
        # Only the game's own windows: with no game process there is no
        # battle, whatever a browser tab is called.
        pid = game_pid()
        titles = " | ".join(game_windows(pid)).lower() if pid else ""
        in_battle = bool(titles) and any(h in titles for h in BATTLE_TITLE_HINTS)

        # The process, not window titles: this panel's own title contains
        # "NTW3" and would match.
        present = game_is_running()
        self._set_game_running(present)
        running = True if present is None else present   # cannot tell: stay open

        if running:
            self._game_seen = True
            self._game_gone = 0
            self._close_tries = 0
        elif not self._game_seen:
            # Waiting for the game to be launched. The panel never stands
            # itself down here, however long that takes.
            self._game_gone = 0
        else:
            self._game_gone += 1
            if self._game_gone >= GAME_GONE_CHECKS and self._report_and_close():
                return

        # Window-title fallback, only when memory has not answered. _on_state
        # does this properly; this collapses without the announcement because
        # a title gives no reliable moment to announce.
        if self.game_state == STATE_UNKNOWN:
            if in_battle and not self.collapsed:
                self.auto_hidden = True
                self.toggle(True)
            elif not in_battle and self.collapsed and self.auto_hidden:
                self.auto_hidden = False
                self.toggle(False)
        self.root.after(int(GAME_CHECK_SECONDS * 1000), self._check_game)

    def _poll_game_presence(self):
        """Game-presence check for --no-auto-hide: the footer only, no collapse or exit."""
        self._set_game_running(game_is_running())
        self.root.after(int(GAME_CHECK_SECONDS * 1000), self._poll_game_presence)

    def set_launch_note(self, text):
        """Footer line from the launcher (Tk thread), empty when the launch is over."""
        self.launch_note = text or ""
        self.draw()

    def _set_game_running(self, present):
        """Record whether the game is running, redrawing only on a change."""
        if present:
            # Latched here too, so the quit button also disappears on the
            # --no-auto-hide path.
            self._game_seen = True
        if present != self.game_running:
            self.game_running = present
            self.draw()

    # ---- the lobby's map ---------------------------------------------------

    def _show_map(self):
        """Open the map window: the battlefield and deployment boxes, drawn by the server.

        A download (_map_png, cached in MAP_CACHE_DIR) and a blit: Tk reads
        PNG on its own, so there is no image library in the client and no
        second copy of the zone geometry.
        """
        if not self.map_key:
            return
        if self._map_win is not None and self._map_win.winfo_exists():
            self._raise_map(self._map_win)
            return

        key = self.map_key
        px = MAP_WINDOW_PX
        pad = MAP_WINDOW_PAD
        hdr = MAP_WINDOW_HEADER
        w, h = px + 2 * pad, px + hdr + 2 * pad

        win = tk.Toplevel(self.root)
        self._map_win = win
        # What this picture is of, so a later swap can notice it is stale.
        self._map_drawn_for = (key, self._battle_shape(), self._my_seat())
        # Borderless like the panel, with the frame drawn in the game's
        # palette instead of the system title bar.
        win.overrideredirect(True)
        win.configure(bg=EDGE)
        # Above the game, or it opens behind a fullscreen battle.
        win.attributes("-topmost", True)
        mx, my = self._map_position(w, h)
        win.geometry(f"{w}x{h}+{mx}+{my}")

        c = tk.Canvas(win, width=w, height=h, bg=BODY,
                      highlightthickness=0, bd=0)
        c.pack()

        # Frame and title bar, drawn rather than borrowed.
        c.create_rectangle(0, 0, w - 1, h - 1, outline=GOLD, width=2)
        c.create_rectangle(1, 1, w - 2, hdr, fill=HEADER, outline=HEADER)
        c.create_text(pad + 2, hdr // 2 + 1, anchor="w", text=map_label(key),
                      fill=TITLE, font=self.f_title)
        # The close button: a filled plate with the glyph on top, both tagged.
        # A canvas text item is only clickable where its ink is, so the plate
        # gives it an area; the multiplication sign is in every Windows font.
        bx, by = w - pad - 11, hdr // 2
        c.create_rectangle(bx - 10, by - 9, bx + 10, by + 9,
                           fill=HEADER, outline=HEADER, tags="shut")
        c.create_text(bx, by + 1, text="×", fill=TITLE,
                      font=self.f_title, tags="shut")

        # The topographic toggle, beside the close button and drawn the same
        # way: a plate to aim at, with the label on top.
        tx = w - pad - 34 - 46
        c.create_rectangle(tx - 44, by - 9, tx + 44, by + 9,
                           fill=HEADER, outline=HEADER, tags="topo")
        topo_label = c.create_text(tx, by + 1, text="Map",
                                   fill=TITLE, font=self.f_small, tags="topo")
        # The label names what is on screen, not what the next click gives.
        VIEWS = (("", "Map"), ("relief", "Topographic"), ("speed", "Speed"))

        holder = c.create_text(w // 2, hdr + pad + px // 2,
                               text="fetching the map...", fill=DIM,
                               font=self.f_small)
        view = {"i": 0, "holder": holder, "img": None}

        # Draggable from anywhere; the position is saved to STATE_FILE.
        drag = {"x": 0, "y": 0}

        def press(e):
            drag["x"], drag["y"] = e.x, e.y

        def move(e):
            win.geometry(f"+{win.winfo_x() + e.x - drag['x']}"
                         f"+{win.winfo_y() + e.y - drag['y']}")

        c.bind("<Button-1>", press)
        c.bind("<B1-Motion>", move)
        c.bind("<ButtonRelease-1>",
               lambda e: self._state_write(map_x=win.winfo_x(),
                                           map_y=win.winfo_y()))

        def shut(_e=None):
            # Through _close_map so the reference is cleared too; a dead
            # window left in self._map_win switches off the panel's re-raise.
            self._close_map()
            # Stop the canvas-wide press handler running on a destroyed widget.
            return "break"

        win.bind("<Escape>", shut)
        c.tag_bind("shut", "<Button-1>", shut)
        c.tag_bind("shut", "<Enter>", lambda e: c.config(cursor="hand2"))
        c.tag_bind("shut", "<Leave>", lambda e: c.config(cursor=""))

        def done(path, err):
            """Show the downloaded picture, or the reason there is none."""
            if not win.winfo_exists():
                return
            if err:
                # Some maps have no readable heightmap and so no topographic
                # view: a gap in the catalogue, not a failure to load.
                if VIEWS[view["i"]][0]:
                    c.itemconfig(view["holder"], fill=DIM,
                                 text="no %s view for this map"
                                      % VIEWS[view["i"]][0])
                    return
                c.itemconfig(view["holder"], text=f"could not load the map\n{err}",
                             fill=LOSS)
                return
            try:
                img = tk.PhotoImage(file=path)
            except tk.TclError as exc:
                c.itemconfig(view["holder"], text=f"could not read the image\n{exc}",
                             fill=LOSS)
                return
            c.delete("holder")
            # Held on the canvas: PhotoImage is collected the moment the last
            # Python reference goes, and Tk then silently draws nothing.
            c.image = img
            view["img"] = c.create_image(pad, hdr + pad, anchor="nw",
                                         image=img)
            # Again once the picture is in, over anything raised meanwhile.
            self._raise_map(win)

        # The worker fills a plain dict and the Tk thread polls it. Calling
        # root.after() from another thread is not safe.
        result = {}

        def fetch():
            """Worker thread: fetch the picture (from cache or the server) into result."""
            try:
                result["path"] = self._map_png(key, px, VIEWS[view["i"]][0])
            except Exception as exc:                     # noqa: BLE001
                result["err"] = str(exc)

        def poll():
            if not win.winfo_exists():
                return
            if "path" in result:
                done(result["path"], None)
            elif "err" in result:
                done(None, result["err"])
            else:
                win.after(MAP_POLL_MS, poll)

        def load():
            """(Re)fetch whichever view is selected, into the same window."""
            if view["img"] is not None:
                c.delete(view["img"])
                view["img"] = None
            c.delete("holder")
            view["holder"] = c.create_text(
                w // 2, hdr + pad + px // 2, tags="holder",
                text="fetching the %s..." % (VIEWS[view["i"]][0] or "map"),
                fill=DIM, font=self.f_small)
            result.clear()
            threading.Thread(target=fetch, daemon=True).start()
            win.after(MAP_POLL_MS, poll)

        def toggle(_e=None):
            view["i"] = (view["i"] + 1) % len(VIEWS)
            c.itemconfig(topo_label, text=VIEWS[view["i"]][1])
            load()
            return "break"

        c.tag_bind("topo", "<Button-1>", toggle)
        c.tag_bind("topo", "<Enter>", lambda e: c.config(cursor="hand2"))
        c.tag_bind("topo", "<Leave>", lambda e: c.config(cursor=""))
        c.addtag_withtag("holder", holder)

        threading.Thread(target=fetch, daemon=True).start()
        win.after(MAP_POLL_MS, poll)
        # As for the panel: a click here must not take activation off the
        # game, which gives up fullscreen when it loses it.
        win.update_idletasks()
        _no_activate(win)
        self._raise_map(win)
        self._hold_map_on_top(win)

    @staticmethod
    def _hold_map_on_top(win):
        """Re-raise the map window every MAP_TOP_MS until it closes.

        There is no z-order above topmost, only the most recent claim on it,
        and a chat box that redraws on each message takes it back.
        """
        if not win.winfo_exists():
            return                     # closed; stop the timer with it
        _win32_raise(win)
        win.after(MAP_TOP_MS, lambda: Overlay._hold_map_on_top(win))

    @staticmethod
    def _raise_map(win):
        """Put the map window above the other topmost windows, without taking focus.

        Dropping and re-setting -topmost re-raises inside the band, which
        lift() alone does not. Focus is never taken: with the game fullscreen
        that minimised it and it did not come back. So Escape only works when
        the window happens to hold focus; the x button is the reliable way out.
        """
        if not win.winfo_exists():
            return
        try:
            win.update_idletasks()
            win.lift()
            win.attributes("-topmost", False)
            win.attributes("-topmost", True)
            _win32_raise(win)
        except tk.TclError:
            pass                       # closed underneath us; nothing to raise

    def _close_map(self):
        """Close the map window and clear the reference. Also called when a battle starts."""
        win, self._map_win = self._map_win, None
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except tk.TclError:
            pass

    def _my_seat(self):
        """(alliance, position) for the local player, zero-based, or None."""
        if not self.me:
            return None
        return self.seats.get(str(self.me))

    def _battle_shape(self):
        """The lobby as "AvB", or None if the seats could not be read."""
        if not self.seats:
            return None
        n = [0, 0]
        for team, _pos in self.seats.values():
            if team in (0, 1):
                n[team] += 1
        if not n[0] or not n[1]:
            return None
        return f"{n[0]}v{n[1]}"

    def _map_png(self, key, px, view=""):
        """Path to the map picture in MAP_CACHE_DIR, downloading it from the server if needed.

        GET /v1/maps/<key>/preview.png with the lobby shape and the viewer's
        seat, so the server draws the boxes this battle uses and marks ours.
        view picks the picture: "" the photograph with deployment boxes,
        "relief" coloured by height, "speed" by infantry movement cost. Each
        has its own cache entry, and the cache ages out at MAP_CACHE_MAX_AGE
        so a corrected drawing reaches every client.
        """
        os.makedirs(MAP_CACHE_DIR, exist_ok=True)
        # A display name carries spaces and brackets; squashed for the
        # filename only.
        safe = "".join(c if c.isalnum() else "_" for c in key)

        # The shape and the marked seat are part of the picture, so they are
        # part of its name; a six-box picture must not serve an eight-player
        # lobby for a day.
        shape = self._battle_shape()
        mine = self._my_seat()
        tag = f"_{shape}" if shape else ""
        tag += f"_{mine[0]}{mine[1]}" if mine else ""
        if view:
            tag += "_" + view
        path = os.path.join(MAP_CACHE_DIR, f"{safe}_{px}{tag}.png")
        if os.path.exists(path) and os.path.getsize(path) > 0:
            if time.time() - os.path.getmtime(path) < MAP_CACHE_MAX_AGE:
                return path
        # The server takes either a preset key or the name the lobby displays;
        # the client cannot turn one into the other.
        seg = urllib.parse.quote(key, safe="")
        url = f"{self.server}/v1/maps/{seg}/preview.png?px={px}"
        if view:
            # No deployment boxes on these: they are pictures of the ground.
            url += "&view=" + view
        # The shape, so the picture shows the boxes this battle uses; some
        # maps re-space their line as the battle grows.
        if shape:
            url += f"&seats={shape}"
        # Which box is ours, marked, because the seat number is an identifier
        # and not a position along the line.
        if mine:
            url += f"&you={mine[0]}.{mine[1]}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
        except urllib.error.HTTPError as exc:
            # Name the map and the server: a map with no terrain and a server
            # without the endpoint want opposite responses.
            if exc.code == 404:
                raise RuntimeError(
                    f"{map_label(key)} is not available from {self.server}"
                ) from exc
            raise RuntimeError(f"{self.server} said {exc.code}") from exc
        # Via a temporary name, so an interrupted download cannot leave a
        # truncated PNG in the cache.
        tmp = path + ".part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return path

    def _update_now(self):
        """The version link: update in place (selfupdate) from the built exe, else open the site.

        One update window at a time.
        """
        try:
            import selfupdate
        except Exception:                  # noqa: BLE001
            selfupdate = None
        if selfupdate is None or not selfupdate.can_self_update():
            self._open_site()
            return
        win = getattr(self, "_update_win", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    return
            except tk.TclError:
                pass
        # Shut down the way the close button does, so the server hears the
        # session end and the process is gone before the new one takes over.
        self._update_win = selfupdate.run_gui(
            self.root, on_restart=lambda: self._shutdown(notify=True))

    def _open_site(self):
        """Open SITE_URL in the player's browser. A failed launch must not take the panel down."""
        try:
            webbrowser.open_new_tab(SITE_URL)
        except Exception:
            pass

    def _notify_closed(self):
        """POST /v1/gameClosed: the game has gone. True if the server acknowledged.

        The body is only {"event": "game_closed"} plus the Steam key header.
        The result decides whether the panel may close.
        """
        try:
            req = urllib.request.Request(
                f"{self.server}/v1/gameClosed",
                data=json.dumps({"event": "game_closed"}).encode("utf-8"),
                # The key, like every other POST; without it the server
                # answers 401.
                headers={"Content-Type": "application/json",
                         "User-Agent": USER_AGENT,
                         **steamauth.headers()})
            with urllib.request.urlopen(req, timeout=3) as r:
                code = getattr(r, "status", None) or r.getcode()
                return 200 <= code < 300
        except Exception:
            return False  # the server may be down, or not have the endpoint yet

    def _report_and_close(self):
        """Report the game's exit and stand down once that lands, or after CLOSE_REPORT_TRIES.

        Returns True when the process is on its way out. A report that did
        not land leaves the panel up so the next check retries it.
        """
        self._closing = True
        if self._notify_closed():
            self._shutdown(notify=False)
            return True
        self._close_tries += 1
        if self._close_tries >= CLOSE_REPORT_TRIES:
            self._shutdown(notify=False)
            return True
        self.draw()               # show the attempt count while it retries
        return False

    # ---- data --------------------------------------------------------------

    def _seat_players(self, rows, seats):
        """Order the roster by alliance then seat if the seats are known, else by rating.

        With no seats, no seat numbers are drawn either: a number invented
        from list order would look exactly like a real one.
        """
        placed = {n: tuple(v) for n, v in seats.items()}
        if placed and all(str(p.get("name", "")) in placed for p in rows):
            self.players = sorted(rows,
                                  key=lambda p: placed[str(p["name"])])
            self.seats = placed
        else:
            self.players = sorted(
                rows, key=lambda p: (-(p.get("rating") or 0),
                                     str(p.get("name", "")).lower()))
            self.seats = {}

    def _refresh_map_if_moved(self):
        """Reopen the map window when the lobby shape or the viewer's seat has changed."""
        win = self._map_win
        if win is None or not win.winfo_exists():
            return
        now = (self.map_key, self._battle_shape(), self._my_seat())
        if now == getattr(self, "_map_drawn_for", None):
            return
        self._close_map()
        self._show_map()

    def _drain(self):
        """Apply queued messages from the Poller and MapWatcher, then redraw. Every 500 ms."""
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "ok":
                    # A fresh answer from the server.
                    self.me = payload.get("me") or self.me
                    self.status = "connected"
                    self.last_ok = time.time()
                    lobby = (payload.get("scope") == "lobby"
                             and payload.get("players"))
                    # In a battle the roster is the lobby that started it:
                    # the lobby is gone from the game by then, and the
                    # ladder's top ten is not who is on the field.
                    if (self.game_state == STATE_BATTLE and not lobby
                            and self._battle_roster):
                        self.draw()
                        continue
                    self._seat_players(payload.get("players", []),
                                       payload.get("seats") or {})
                    self.ai = payload.get("ai") or []
                    self.scope = payload.get("scope", "global")
                    self.odds = lobby_odds(payload.get("odds")) if lobby else None
                    if lobby:
                        self._battle_roster = (list(self.players),
                                               dict(self.seats), list(self.ai),
                                               self.odds)
                elif kind == "fault":
                    self.lobby_fault = payload
                elif kind == "seats":
                    # A swap with no new ratings: reorder and move the map
                    # mark, and leave scope and AI list alone.
                    self.me = payload.get("me") or self.me
                    self._seat_players(self.players,
                                       payload.get("seats") or {})
                    self._refresh_map_if_moved()
                elif kind == "note":
                    # A log line from the poller thread, not a status.
                    print(payload)
                    continue
                elif kind == "auth":
                    # Whether the server accepted our key on the last POST.
                    self.auth_ok = payload
                elif kind == "map":
                    self.map_key = payload
                elif kind == "state":
                    self._on_state(payload)
                elif kind == "left":
                    self._on_left(*payload)
                    continue
                elif kind == "results":
                    # The quick check found the Save Replay button. It only
                    # runs during a battle, so no state guard is needed.
                    self._on_results_screen()
                else:
                    self.status = "offline"
                self.draw()
        except queue.Empty:
            pass
        self.root.after(500, self._drain)

    # ---- drawing -----------------------------------------------------------

    def _gap_at(self):
        """(row, alliance): the row at which the second alliance begins and
        the alliance drawn first, or (None, None) when the seats are not known
        or everybody is on one side."""
        players = self.players
        if not self.seats or not players:
            return None, None
        first = self.seats.get(str(players[0].get("name")), (0, 0))[0]
        gap_at = next((i for i, p in enumerate(players)
                       if self.seats.get(str(p.get("name")), (first, 0))[0] != first), None)
        return gap_at, (first if gap_at is not None else None)

    def _odds_sides(self):
        """The odds to draw, upper side then lower, or None: there are odds
        and two sides on the panel to put them under."""
        gap_at, first = self._gap_at()
        if gap_at is None or not self.odds:
            return None
        sides = {o["team"]: o for o in self.odds}
        if first not in sides or 1 - first not in sides:
            return None
        return sides[first], sides[1 - first]

    def _show_army_button(self):
        """Whether the "Army selection" button belongs under the roster: the
        armies hook is on and a lobby is on screen (where a build is chosen)."""
        return bool(self._armies_hook) and self.game_state == STATE_LOBBY

    def _fit_height(self):
        """A row taller while the lobby's odds are shown, or the army button
        is under the roster, and back after."""
        want = int((BASE_H + (ODDS_ROW if self._odds_sides() else 0)
                    + (ARMY_BTN_ROW if self._show_army_button() else 0)) * self.s)
        if want == self.h:
            return
        self.h = want
        if self.collapsed:
            return
        self.canvas.config(width=self.w, height=self.h)
        self.root.geometry(f"{self.w}x{self.h}")
        # Applied now, as when the panel unfolds (see toggle).
        try:
            self.root.update_idletasks()
            self.root.lift()
            self.root.attributes("-topmost", True)
        except tk.TclError:
            pass

    def draw(self):
        """Redraw the whole canvas."""
        self._fit_height()
        self._draw_panel()
        # A name field with no menu to sit in (the panel folded away, the
        # menu closed) is dropped, and the keyboard goes back to the game.
        if self._naming and (self.collapsed or not self._armies_open):
            self._name_close()
        # The menu last, over everything, whichever early return _draw_panel
        # took.
        if self._menu_open and not self.collapsed:
            self._draw_menu(self.canvas, self.w, int(30 * self.s), self.s)
        elif self._armies_open and not self.collapsed:
            self._draw_armies_menu(self.canvas, self.w, int(30 * self.s), self.s)

    def _draw_panel(self):
        """Draw the frame, title bar, roster, map line and status line."""
        if self.collapsed:
            if self._notices:
                self._draw_notice()
            else:
                self._draw_tab()
            return
        players = self.players
        c = self.canvas
        c.delete("all")
        self._tip_hide()
        self._tip_regions = []
        s = self.s
        w, h = self.w, self.h
        pad = int(6 * s)
        hdr = int(30 * s)

        c.create_rectangle(0, 0, w, h, fill=EDGE, outline="")
        c.create_rectangle(2, 2, w - 3, h - 3, fill=GOLD, outline="")
        c.create_rectangle(int(4 * s), int(4 * s), w - int(4 * s) - 1,
                           h - int(4 * s) - 1, fill=BODY, outline="")
        c.create_rectangle(int(4 * s), int(4 * s), w - int(4 * s) - 1, hdr,
                           fill=HEADER, outline="")
        c.create_line(int(4 * s), hdr, w - int(4 * s) - 1, hdr, fill=GOLD)

        title = "NTW3 Ladder"
        c.create_text(w // 2, hdr // 2 + int(2 * s), text=title,
                      fill=TITLE, font=self.f_title)
        self._draw_version(c, w, hdr, s, title)

        cx = w - int(16 * s)
        cy = hdr // 2 + int(2 * s)
        r = int(5 * s)
        # The title bar's buttons, laid out from the right by a loop, because
        # the quit button comes and goes.
        buttons = []

        # A quit button only until a game has been seen: a topmost window
        # with no way out must not be left on a screen where the game never
        # started. Once a game is running the panel leaves when the game
        # does, and quitting by accident would stop the replay uploads.
        if not self._game_seen:
            buttons.append(("×", self.quit, LOSS))

        # Minimise.
        buttons.append(("–", lambda: self.toggle(True), TITLE))

        # The account menu, drawn on this canvas (no window, no focus change):
        # where the Steam connection is made and broken. (Saved armies used to
        # sit beside it as a small pennant; it is a full-width button under the
        # roster now, _draw_army_button, which is far easier to hit.)
        buttons.append((USER, self._toggle_menu, TITLE))

        for i, (glyph, action, hot) in enumerate(buttons):
            bx = cx - i * int(19 * s)
            rest = TITLE if glyph == "–" else DIM
            tag = f"btn{i}"
            # Filled with the bar's colour so the whole circle takes the click,
            # not just the strokes of what is drawn in it.
            hit = c.create_oval(bx - r - 2, cy - r - 2, bx + r + 2, cy + r + 2,
                                fill=HEADER, outline="")
            if glyph == USER:
                # Filled only when the key is on file AND the server accepts
                # it: a rejected key draws the hollow "signed out" silhouette.
                marks = self._draw_user_icon(
                    c, bx, cy, r, rest, tag,
                    filled=bool(steamauth.load().get("key")) and self.auth_ok is not False)
            else:
                marks = [c.create_text(bx, cy, text=glyph, fill=rest,
                                       font=self.f_small, tags=tag)]

            def paint(col, t=tag):
                # Filled marks recolour their fill, hollow ones their stroke.
                c.itemconfig(t, fill=col)
                c.itemconfig(t + "o", outline=col)

            for it in [hit] + marks:
                c.tag_bind(it, "<Button-1>", lambda e, f=action: f())
                c.tag_bind(it, "<Enter>", lambda e, p=paint, col=hot: p(col))
                c.tag_bind(it, "<Leave>", lambda e, p=paint, col=rest: p(col))
            c.create_oval(bx - r, cy - r, bx + r, cy + r, outline=DIM)

        if not self.demo and not signed_in():
            self._draw_locked(c, w, h, hdr, s)
            return

        y = hdr + int(10 * s)
        left = int(14 * s)
        right = w - int(14 * s)


        c.create_text(left, y, anchor="w", text="PLAYER",
                      fill=DIM, font=self.f_small)
        c.create_text(right - int(112 * s), y, anchor="e", text="RATING",
                      fill=DIM, font=self.f_small)
        c.create_text(right - int(52 * s), y, anchor="e", text="W-L-D",
                      fill=DIM, font=self.f_small)
        # Percentage of battles this player was still commanding at the end.
        c.create_text(right, y, anchor="e", text="FIN",
                      fill=DIM, font=self.f_small)
        y += int(6 * s)
        c.create_line(left, y, right, y, fill="#6B3A20")
        y += int(12 * s)

        row_h = int(23 * s)
        # Exactly SEATS rows, so a full lobby is never silently clipped.
        reserve = int((30 + (ARMY_BTN_ROW if self._show_army_button() else 0)) * s)
        max_rows = min(SEATS, max(1, (h - y - reserve) // row_h))

        # Where the two alliances part, if the seats were readable: one side,
        # a gap, the other side, as the lobby shows it.
        gap_at, _first = self._gap_at()
        # The lobby's odds, a line under each side: the upper side's in the
        # gap, the lower side's in a row of its own after its last player.
        odds = self._odds_sides()

        # Every row's baseline. The gap is a whole row, so the stripes below
        # it keep their rhythm.
        rows_y, yy = [], y
        for k in range(SEATS + (1 if gap_at is not None else 0) + (1 if odds else 0)):
            rows_y.append(yy)
            yy += row_h
        gap_y = low_y = None
        if odds:
            at = len(players[:max_rows]) + 1
            low_y = rows_y[at]
            rows_y = rows_y[:at] + rows_y[at + 1:]
        if gap_at is not None:
            gap_y = rows_y[gap_at]
            rows_y = rows_y[:gap_at] + rows_y[gap_at + 1:]

        # Stripe the whole field, as the game's seat lists do.
        for k, by in enumerate(rows_y):
            c.create_rectangle(int(6 * s), by - int(9 * s), w - int(6 * s),
                               by + int(9 * s),
                               fill=(ROW_A if k % 2 == 0 else ROW_B),
                               outline="")

        # What the ladder expects of this battle, under each side.
        if odds:
            self._draw_odds(c, left + int(14 * s), gap_y, odds[0], s)
            self._draw_odds(c, left + int(14 * s), low_y, odds[1], s)

        if not players and not self.ai:
            c.create_text(w // 2, y + int(30 * s),
                          text="waiting for the server..." if not self.demo else "no players yet",
                          fill=DIM, font=self.f_small)
        for i, p in enumerate(players[:max_rows]):
            y = rows_y[i] if i < len(rows_y) else y + row_h
            rank = p.get("rank", i + 1)
            # Cut below to the room the row has, never by a count of letters.
            name = str(p.get("name", "?"))
            wins, losses = p.get("wins", 0), p.get("losses", 0)
            draws = p.get("draws", 0)

            # The seat number, where this player deploys, as the server read
            # it. Only when read.
            nx = left
            seat = self.seats.get(str(p.get("name")))
            if seat is not None:
                c.create_text(left, y, anchor="w", text=f"{seat[1] + 1}",
                              fill=DIM, font=self.f_row)
                nx = left + int(14 * s)

            # Gone from the battle: the row keeps its place, so the sides
            # still read as they were, and says so in place of the record.
            if self._has_left(p):
                # The words first, where the eye lands, and the name after
                # them: set in from the others by that much.
                c.create_text(nx, y, anchor="w", text="left game",
                              fill=LOSS, font=self.f_row)
                gx = nx + self.f_row.measure("left game") + int(8 * s)
                self._draw_name(c, gx, y, s, shown_name(name), right - gx, DIM,
                                ROW_A if i % 2 == 0 else ROW_B, tip=player_text(p))
                continue

            # The red coat: this player runs Redcoatz, filled when every crash
            # fix is on, an outline when not (see redcoatzBadge on the
            # server). A skull outranks it: the server caught this player
            # fielding an army far over the lobby's gold limit (overbudget.go).
            badge = p.get("redcoatz")
            band = ROW_A if i % 2 == 0 else ROW_B
            if p.get("skull"):
                self._tip_region(c, nx + int(7 * s), y, s, band,
                                 lambda: self._draw_skull(c, nx + int(7 * s), y, s),
                                 skull_text(p["skull"]))
                nx += int(21 * s)
            elif badge:
                self._tip_region(c, nx + int(7 * s), y, s, band,
                                 lambda: self._draw_coat(c, nx + int(7 * s), y, s,
                                                         bool(badge.get("protected"))),
                                 coat_text(badge))
                nx += int(21 * s)

            # The name, in the room between the badge and the rating, less
            # what the host's word needs after it. On 7 December 2026 a host
            # with a long name had the word pushed under the rating, where
            # the pointer could not reach it and the host's record could not
            # be read. A name that is cut shows whole on hover.
            host = p.get("host")
            hosting = isinstance(host, dict) and not self._has_left(p)
            rating_left = (right - int(112 * s)
                           - self.f_row.measure(str(p.get("rating", "-"))))
            room = rating_left - int(8 * s) - nx
            if hosting:
                room -= int(10 * s) + (int(38 * s) if host.get("mark")
                                       else self.f_small.measure("host") + int(4 * s))
            full = shown_name(name)
            label = self._draw_name(c, nx, y, s, full, room,
                                    TEXT if full == name else DIM, band,
                                    tip=player_text(p))
            # The host: the word, and on hover what became of the battles
            # they hosted. A lamp too if the server ever sends a mark.
            if hosting:
                lx = nx + self.f_row.measure(label) + int(10 * s)
                if host.get("mark"):
                    def lamp(lx=lx, y=y, mark=host["mark"]):
                        self._draw_host_lamp(c, lx, y, s, mark)
                        c.create_text(lx + int(11 * s), y, anchor="w", text="host",
                                      fill=DIM, font=self.f_small)
                    self._tip_region(c, lx + int(16 * s), y, s, band, lamp,
                                     host_text(host), half_w=22)
                else:
                    half = self.f_small.measure("host") // 2 + int(3 * s)

                    def word(lx=lx, y=y):
                        c.create_text(lx, y, anchor="w", text="host",
                                      fill=DIM, font=self.f_small)
                    self._tip_region(c, lx + half - int(3 * s), y, s, band, word,
                                     host_text(host), half_w=half / s)
            c.create_text(right - int(112 * s), y, anchor="e",
                          text=str(p.get("rating", "-")), fill=GOLD, font=self.f_row)
            rec = f"{wins}-{losses}-{draws}"
            col = WIN if wins > losses else (LOSS if losses > wins else DIM)
            # A player the server has never scored gets no fake record.
            new = not p.get("known", True) and p.get("games", 0) == 0
            if new:
                rec, col = "new", DIM
            c.create_text(right - int(52 * s), y, anchor="e", text=rec,
                          fill=col, font=self.f_row)

            # Battles seen through to the end, as a percentage. A dash with no
            # games, and no colour until there are five: one early leave is
            # not a pattern.
            games = p.get("games", 0)
            if new or not games:
                fin, fcol = "-", DIM
            else:
                done = p.get("finished", 0)
                fin = f"{round(100 * done / games)}%"
                fcol = DIM
                if games >= 5:
                    fcol = WIN if done >= 0.9 * games else LOSS
            if FIN_STYLE == "pct" or fin == "-":
                c.create_text(right, y, anchor="e", text=fin, fill=fcol,
                              font=self.f_row)
            else:
                self._draw_fin(c, right, y, s, p.get("finished", 0), games,
                               p.get("recent"))

        # Carry on below the last row drawn, whether or not a gap was inserted.
        y = (rows_y[min(len(players[:max_rows]), len(rows_y) - 1)]
             if rows_y else y)
        y += row_h
        # Never on the lower side's odds.
        if low_y is not None and y <= low_y:
            y = low_y + row_h

        # AI seats last, dimmed and unranked.
        for name in self.ai[:max(0, max_rows - len(players))]:
            c.create_text(left, y, anchor="w", text=name,
                          fill=DIM, font=self.f_row)
            c.create_text(right, y, anchor="e", text="AI", fill=DIM,
                          font=self.f_row)
            y += row_h

        # The lobby's map, in the reserved ninth row, with a link to view it.

        if self.map_key:
            my = y + int(4 * s)
            c.create_text(left, my, anchor="w", text=map_label(self.map_key),
                          fill=DIM, font=self.f_small)
            item = c.create_text(right, my, anchor="e", text="view map",
                                 fill=LINK, font=self.f_small)
            bb = c.bbox(item)
            if bb:
                c.create_line(bb[0], bb[3] - int(2 * s), bb[2],
                              bb[3] - int(2 * s), fill=LINK)

            def open_map(_e):
                self._show_map()
                # Stop the click reaching the canvas, whose double-click
                # binding would collapse the panel out from under the cursor.
                return "break"

            c.tag_bind(item, "<Button-1>", open_map)
            c.tag_bind(item, "<Enter>", lambda e: c.config(cursor="hand2"))
            c.tag_bind(item, "<Leave>", lambda e: c.config(cursor=""))

        # The saved-armies button, a wide target under the roster.
        if self._show_army_button():
            self._draw_army_button(c, w, h, s)

        # Status line, in priority order. A player must never mistake old
        # standings for live ones.
        c.create_line(int(10 * s), h - int(24 * s), w - int(10 * s),
                      h - int(24 * s), fill="#6B3A20")
        if self._closing:
            # Why the panel is still here after the game went.
            self._draw_status_link(
                c, w, h, s,
                f"GAME CLOSED - reporting "
                f"({self._close_tries}/{CLOSE_REPORT_TRIES})", LOSS)
            return
        # The one message worth interrupting for: a battle nobody saved is a
        # battle the ladder never sees, and this screen is the last chance.
        if self._asked_to_save and self.game_state == STATE_BATTLE:
            if self._saved_seen:
                msg, col = "REPLAY SAVED  -  uploading", WIN
            else:
                msg, col = ("SAVE THE REPLAY  -  or this battle will not count",
                            LOSS)
            c.create_text(w // 2, h - int(13 * s), text=msg, fill=col,
                          font=self.f_small)
            return
        if self._hiding_at:
            left = max(0, int(round(self._hiding_at - time.time())))
            c.create_text(w // 2, h - int(13 * s),
                          text=f"GAME STARTED - minimising to ★ in {left}s",
                          fill=WIN, font=self.f_small)
            return
        if self.launch_note and not self.game_running:
            # Launching: the footer is the one place this is reported, so
            # the wait for Steam is never a silent pause.
            c.create_text(w // 2, h - int(13 * s), text=self.launch_note.upper(),
                          fill=DIM, font=self.f_small)
            return
        if self.game_running is False:
            # No game outranks every other status; the one useful thing left
            # to offer is the site. Demo keeps its label.
            self._draw_status_link(
                c, w, h, s,
                "DEMO - NO LIVE GAME" if self.demo else "NO LIVE GAME DETECTED",
                LOSS)
            return
        if not self.demo and not steamauth.headers():
            # The server records nothing from a client without a key, so a
            # signed-out player is told their battles are not counted. Amber,
            # not the dim LOSS red, which barely reads on the body; and short
            # enough to sit on one line (measured in test_signin_panel).
            msg, col = "NOT SIGNED IN - battles not counted, sign in", WARN
        elif not self.demo and self.auth_ok is False:
            # A key is on file but the server refused it (a 401): signed in as
            # far as this machine knows, but nothing is being recorded. The
            # account icon (the person, top right) has gone hollow; signing in
            # there puts it right. No "⚙": there is no settings button.
            msg, col = "SIGN-IN EXPIRED - battles not counted, sign in", WARN
        elif self.status == "connected" and self.last_ok:
            age = int(time.time() - self.last_ok)
            when = f"{age}s ago" if age > 2 else "just now"
            # Which list this is: the top of the ladder and the lobby look
            # identical otherwise.
            where = "IN LOBBY" if self.scope == "lobby" else "TOP RANKED"
            if self.scope == "lobby" and self.game_state == STATE_BATTLE:
                where = "IN BATTLE"
                if self.left:
                    where += f", {len(self.left)} LEFT"
            msg = f"{where} - {when}"
            col = DIM
        elif self.demo:
            msg, col = "DEMO DATA - not connected to a server", DIM
        else:
            msg, col = f"offline - showing last known ({self.status})", LOSS
        c.create_text(w // 2, h - int(13 * s), text=msg, fill=col, font=self.f_small)

    # ---- the settings menu ------------------------------------------------

    def _draw_user_icon(self, c, x, y, r, colour, tag, filled=True):
        """The account silhouette inside a button of radius r: filled when signed in, an outline when not.

        Returns the canvas items. Filled ones carry `tag` and outline ones
        `tag + "o"`, so a hover knows which property to recolour.
        """
        k = r / 10.0
        if filled:
            look = dict(fill=colour, outline="", tags=tag)
        else:
            look = dict(fill="", outline=colour, width=max(1, round(1.3 * k)),
                        tags=tag + "o")
        edge = [(8.6 * math.cos(math.radians(d)), 8.6 * math.sin(math.radians(d)))
                for d in range(35, 146, 10)]
        shoulders = [(-7.0, 4.9), (-6.0, 2.6), (-3.4, 1.3), (3.4, 1.3),
                     (6.0, 2.6), (7.0, 4.9)] + edge
        return [
            c.create_polygon(*[v for px_, py_ in shoulders
                               for v in (x + px_ * k, y + py_ * k)],
                             smooth=True, **look),
            c.create_oval(x - 3.6 * k, y - 7.0 * k, x + 3.6 * k, y + 0.2 * k,
                          **look),
        ]

    def _toggle_menu(self):
        """Open or close the account menu."""
        self._menu_consumed = True
        self._menu_open = not self._menu_open
        self._armies_open = False
        self._name_close()
        self._menu_confirm = False
        self.draw()

    def _menu_items(self):
        """(label, action or None, colour) per menu row. None is not clickable."""
        items = []
        if self._menu_busy:
            items.append((self._menu_busy, None, DIM))
        elif steamauth.load().get("key"):
            if self.auth_ok is False:
                # A key is on file but the server refuses it. The cure is a
                # fresh key, so offer that above the usual disconnect.
                items.append(("Sign in through Steam again", self._connect, WARN))
            if self._menu_confirm:
                items.append(("Disconnect?  Click again to confirm", self._disconnect, LOSS))
            else:
                items.append(("Disconnect Steam account", self._disconnect, TEXT))
        else:
            items.append(("Sign in through Steam", self._connect, TEXT))
        if setup_screen is not None:
            items.append(("Install or repair NTW3", self.open_setup, TEXT))
        return items

    def open_setup(self):
        """Open the NTW3 installer window, or bring the open one forward.

        The window only looks until the player clicks Install and says yes
        to its question; see setup_screen.
        """
        if setup_screen is None:
            return
        self._menu_open = False
        self.draw()
        win = getattr(self, "_setup", None)
        try:
            if win is not None and win.win.winfo_exists():
                win.win.deiconify()
                win.win.lift()
                return
        except tk.TclError:
            pass

        def closed(ready):
            self._setup = None
            print(f"setup screen closed; everything installed: {ready}")
            # Set by the launcher when this run could not start the game for
            # want of NTW3: with everything now installed, carry on.
            done = getattr(self, "setup_done", None)
            if ready and done:
                self.setup_done = None
                done()
        try:
            print("opening the setup screen")
            self._setup = setup_screen.SetupScreen(self.root, on_close=closed, log=print)
            # In front once, and clear of the panel, which stays on top of
            # everything; then an ordinary window again.
            w = self._setup.win
            w.geometry("+%d+%d" % (max(40, (w.winfo_screenwidth() - 680) // 2), 60))
            w.attributes("-topmost", True)
            w.lift()
            w.focus_force()
            w.after(400, lambda: w.winfo_exists() and w.attributes("-topmost", False))
        except Exception as e:               # noqa: BLE001 - never takes the panel down
            self._setup = None
            print(f"setup screen failed to open: {e!r}")

    def _draw_menu(self, c, w, hdr, s):
        """The account menu, drawn on the canvas so clicks never take focus from the game.

        Redrawn with everything else, so its state lives on self.
        """
        items = self._menu_items()
        doc = steamauth.load()
        # The player's name if known for this key, the Steam ID otherwise.
        who = (doc.get("name") or doc.get("steam_id")) if doc.get("key") else ""
        if who and self.auth_ok is False:
            # A key on file that the server refuses: not "connected", whatever
            # the local file says.
            head = f"Steam: {who} - sign-in expired"
        elif who:
            head = f"Steam: connected as {who}"
        else:
            head = "Steam: not connected"
        self._draw_rows(c, w, hdr, s, head, items)

    def _draw_rows(self, c, w, hdr, s, head, items, row=21):
        """A drop-down under the title bar: a heading, then rows of
        (label, action or None, colour) and an optional 4th element
        (key, on_delete) that draws a red X to remove the row.

        A label that is a widget and not text is placed in its row as it is:
        the name field of the armies menu.
        """
        f = self.f_small
        row_h = int(row * s)
        pad = int(10 * s)
        xw = int(20 * s) if any(len(it) > 3 for it in items) else 0
        width = max(f.measure(it[0]) if isinstance(it[0], str) else int(250 * s)
                    for it in items + [(head, None, None)]) + 2 * pad + xw
        right = w - int(6 * s)
        # Never past the panel's own frame: the menu hangs from the right.
        left = max(int(6 * s), right - width)
        top = hdr + int(2 * s)
        bottom = top + row_h * (len(items) + 1) + int(6 * s)
        c.create_rectangle(left, top, right, bottom, fill=GOLD, outline="")
        c.create_rectangle(left + 1, top + 1, right - 1, bottom - 1, fill=BODY, outline="")
        y = top + int(3 * s) + row_h // 2
        c.create_text(left + pad, y, anchor="w", text=head, fill=DIM, font=f)
        y += row_h
        c.create_line(left + pad, y - row_h // 2, right - pad, y - row_h // 2, fill=HOST_RING)
        for it in items:
            label, action, col = it[0], it[1], it[2]
            delinfo = it[3] if len(it) > 3 else None
            # An armed X takes over the whole row as a confirm, so its prompt
            # never overlaps the army's own text.
            if delinfo is not None and self._army_confirm == delinfo[0]:
                self._draw_row_confirm(c, left, right, y, s, row_h, delinfo)
                y += row_h
                continue
            if not isinstance(label, str):
                c.create_window(left + pad, y, anchor="w", window=label,
                                width=right - left - 2 * pad, height=row_h - 2)
                y += row_h
                continue
            item = c.create_text(left + pad, y, anchor="w", text=label, fill=col, font=f)
            if action is not None:
                band = c.create_rectangle(left + 1, y - row_h // 2, right - 1,
                                          y + row_h // 2, fill=BODY, outline="")
                c.tag_lower(band, item)
                for jt in (item, band):
                    c.tag_bind(jt, "<Button-1>", lambda e, a=action: self._menu_click(a))
                    c.tag_bind(jt, "<Enter>", lambda e, t=item, b=band:
                               (c.itemconfig(t, fill=LINK), c.itemconfig(b, fill=ROW_A)))
                    c.tag_bind(jt, "<Leave>", lambda e, t=item, b=band, k=col:
                               (c.itemconfig(t, fill=k), c.itemconfig(b, fill=BODY)))
            if delinfo is not None:
                self._draw_row_x(c, right, y, s, row_h, *delinfo)
            y += row_h

    def _draw_row_x(self, c, right, y, s, row_h, key, on_delete):
        """A red X at the right of a removable row. First click arms it (the
        row becomes a confirm, see _draw_row_confirm), the second removes it."""
        cx = right - int(12 * s)
        r = int(4 * s)
        wdt = max(1, round(1.6 * s))
        hit = c.create_rectangle(cx - r - int(4 * s), y - row_h // 2, right - 1,
                                 y + row_h // 2, fill=BODY, outline="")
        marks = [hit,
                 c.create_line(cx - r, y - r, cx + r, y + r, fill=LOSS, width=wdt),
                 c.create_line(cx - r, y + r, cx + r, y - r, fill=LOSS, width=wdt)]
        for it in marks:
            c.tag_bind(it, "<Button-1>", lambda e: self._army_x_click(key, on_delete))
            c.tag_bind(it, "<Enter>", lambda e: c.config(cursor="hand2"))
            c.tag_bind(it, "<Leave>", lambda e: c.config(cursor=""))

    def _draw_row_confirm(self, c, left, right, y, s, row_h, delinfo):
        """The armed row: its army text is replaced by a confirm prompt across
        the whole row, so nothing overlaps. Clicking it removes the army;
        clicking anything else cancels (it resets _army_confirm)."""
        key, on_delete = delinfo
        band = c.create_rectangle(left + 1, y - row_h // 2, right - 1,
                                  y + row_h // 2, fill=HEADER, outline="")
        txt = c.create_text(left + int(10 * s), y, anchor="w",
                            text="Remove this army?  click to confirm",
                            fill=LOSS, font=self.f_small)
        for it in (band, txt):
            c.tag_bind(it, "<Button-1>", lambda e: self._army_x_click(key, on_delete))
            c.tag_bind(it, "<Enter>", lambda e: c.config(cursor="hand2"))
            c.tag_bind(it, "<Leave>", lambda e: c.config(cursor=""))

    def _army_x_click(self, key, on_delete):
        """First click on a row's X arms it; the second removes it."""
        # Tell the canvas press handler the menu handled this click, so it does
        # not close the menu out from under the X (as _menu_click does).
        self._menu_consumed = True
        if self._army_confirm == key:
            self._army_confirm = None
            on_delete()
        else:
            self._army_confirm = key
            self.draw()

    # ---- the saved-armies menu ----------------------------------------------

    def _toggle_armies(self):
        """Open or close the saved-armies menu; opening asks the lobby what is selected."""
        self._menu_consumed = True
        self._armies_open = not self._armies_open
        self._menu_open = False
        self._army_confirm = None        # a pending X does not survive the menu
        self._name_close()
        if self._armies_open:
            self._armies["note"] = ""
            self._armies_work("Asking the lobby…", lambda: None)
        self.draw()

    def _armies_work(self, busy, job):
        """Run `job` off the UI thread, then ask the lobby and the server again and redraw.

        `job` returns a note for the menu's last row, or None. One at a time:
        a click while one runs is ignored.
        """
        st = self._armies
        if st["busy"]:
            return
        st["busy"] = busy
        self.draw()

        def go():
            note = None
            try:
                note = job()
            except Exception as e:           # noqa: BLE001 - never takes the panel down
                note = str(e) or "That did not work"
                print(f"armies: {e!r}")
            lobby, builds = None, []
            lists = {"mine": [], "public": [], "defaults": [], "label": ""}
            try:
                lobby = armies.ask("state")
                if lobby and lobby["faction"]:
                    try:
                        lists = armies.fetch(self.server, lobby["faction"])
                    finally:
                        # Five ready-made armies: the faction's defaults from
                        # real battles as they were fielded, then made-up
                        # ones. Without the server, the made-up ones alone.
                        builds = armies.prebuilt(lists["defaults"], lobby["offers"],
                                                 lobby["faction"], lobby["funds"], lobby["limit"])
            except Exception as e:           # noqa: BLE001
                print(f"armies: {e!r}")
                note = note or "The server did not answer"
            st.update(lists, lobby=lobby, builds=builds, busy="")
            if note is not None:
                st["note"] = note
            self.root.after(0, self.draw)
        threading.Thread(target=go, daemon=True).start()

    def _army_load(self, army):
        """Fill the lobby's army from a saved one: the hook adds each unit as a click would."""
        units = [str(k) for k in army.get("units") or []]
        name = str(army.get("name") or "army")

        def job():
            return armies.summary(armies.ask("load", units), len(units))
        self._armies_work(f"Loading {name[:24]}…", job)

    def _army_save(self):
        """Save the army now in the lobby under a name the player types, in this menu.

        The field comes filled with a name made from the faction and the
        time, so Enter (or a click on Save) alone is enough. The army is kept
        on the server, where the site lists it and can rename or delete it.
        """
        lobby = self._armies.get("lobby") or {}
        label = (self._armies.get("label") or lobby.get("faction") or "Army")[:26].strip()
        self._name_open(f"{label} {time.strftime('%d %b %H:%M')}")

    def _name_open(self, default):
        """Put a name field in the armies menu and give it the keyboard.

        No window of its own: the field is a row of the menu. While it is
        there the panel holds the keyboard, the one time it does, because a
        name has to be typed; _name_close hands it back to the game.
        """
        self._name_close()
        var = tk.StringVar(value=default)
        entry = tk.Entry(self.canvas, textvariable=var, bg=ROW_B, fg=TEXT,
                         insertbackground=TEXT, relief="flat", font=self.f_small,
                         highlightthickness=1, highlightbackground=GOLD, highlightcolor=LINK)

        def key(keep):
            self._name_done(keep)
            # Not on to the window's own Escape, which closes the panel.
            return "break"

        entry.bind("<Return>", lambda e: key(True))
        entry.bind("<KP_Enter>", lambda e: key(True))
        entry.bind("<Escape>", lambda e: key(False))
        entry.select_range(0, "end")
        entry.icursor("end")
        self._naming = {"var": var, "entry": entry, "default": default, "prev": None}
        self._naming["prev"] = _take_keyboard(self.root, entry)
        self.draw()

    def _name_done(self, keep):
        """Enter or Save (keep) saves under the typed name; Esc or Cancel drops it."""
        n = self._naming
        if not n:
            return
        # Spaces single, at most what the server keeps; empty falls back.
        name = " ".join(n["var"].get().split())[:40].strip() or n["default"]
        self._name_close()
        if keep:
            self._army_save_as(name)
        else:
            self.draw()

    def _name_close(self):
        """Take the name field away, if there is one, and give the keyboard back."""
        n, self._naming = self._naming, None
        if not n:
            return
        try:
            n["entry"].destroy()
        except tk.TclError:
            pass
        _give_keyboard(self.root, n["prev"])

    def _army_save_as(self, name):
        """Save the lobby's army as `name`; the same name for the faction replaces."""
        def job():
            doc = armies.ask("state")
            if not doc or not doc["army"]:
                return "There is no army in the lobby to save"
            if not steamauth.headers():
                return "Sign in through Steam to save armies"
            armies.save(self.server, name, doc["faction"],
                        [u["key"] for u in doc["army"]], doc["spent"])
            return f"Saved as {name}"
        self._armies_work("Saving…", job)

    def _army_site(self):
        """Open the site's army builder: the server this client talks to, in the browser.

        The browser opens behind a full-screen game, so the menu says it did.
        """
        webbrowser.open(self.server + "/#armies")
        self._armies["note"] = "Opened in your browser (Alt+Tab)"
        self.draw()

    def _army_delete_saved(self, a):
        """Delete one of the player's own saved armies (its X, confirmed)."""
        self._army_confirm = None
        name = str(a.get("name") or "army")
        self._armies_work(
            f"Deleting {name}…",
            lambda: (armies.delete(self.server, a["id"]), f"Removed {name}")[1])

    def _army_hide_default(self, faction, name):
        """Remove a ready-made army from this player's menu (its X, confirmed).

        Kept on this machine for now (armies.hide_default); the per-faction
        custom list the server will hold is the next step.
        """
        self._army_confirm = None
        try:
            armies.hide_default(faction, name)
        except Exception as e:                       # noqa: BLE001 - never fatal
            print(f"army hide failed: {e!r}")
        self._armies["note"] = f"Removed {name}"
        self.draw()

    def _armies_rows(self):
        """(heading, [(label, action or None, colour)]) for the saved-armies menu.

        Ready-made builds first, then the saved armies. Each can be loaded
        at any hour: the hook has the lobby make the draw that shows the
        army's cards.
        """
        st = self._armies
        if self._naming:
            return "Name this army", [
                (self._naming["entry"], None, None),
                ("Save   (Enter)", lambda: self._name_done(True), TEXT),
                ("Cancel   (Esc)", lambda: self._name_done(False), TEXT)]
        if st["busy"]:
            return "Armies", [(st["busy"], None, DIM)]
        lobby = st["lobby"]
        if lobby is None:
            return "Armies", [("Open a multiplayer lobby first", None, DIM),
                              ("Build armies on the website", self._army_site, TEXT)]
        rows = []
        blocked = lobby.get("blocked") or ""
        if blocked:
            rows.append((f"Cannot load now: {blocked}", None, LOSS))
        else:
            hidden = armies.hidden_defaults()
            faction = str(lobby.get("faction") or "")
            for b in st.get("builds") or []:
                name = str(b.get("name") or "")
                # Removed from the ready-made list by its X: see _army_hide_default.
                if (faction, name) in hidden:
                    continue
                # No price on a corps list: the lobby's discount decides it.
                gold = "" if b.get("gold") is None else f"{b['gold']:,} gold   "
                rows.append((f"{b['name']}   {gold}{len(b['units'])} units",
                             lambda b=b: self._army_load(b), TEXT,
                             (("default", faction, name),
                              lambda f=faction, n=name: self._army_hide_default(f, n))))
        shown = 0
        for group, mine in ((st["mine"], True), (st["public"], False)):
            for a in group:
                if shown >= ARMY_ROWS:
                    break
                units = a.get("units") or []
                gold = a.get("gold")
                who = " (" + str(a["owner"])[:12] + ")" if not mine and a.get("owner") else ""
                price = f"{gold:,} gold   " if isinstance(gold, int) and gold > 0 else ""
                label = self._army_label(str(a.get("name") or ""), f"{who}   {price}{len(units)} units")
                usable = bool(units) and not blocked
                r = [label, (lambda a=a: self._army_load(a)) if usable else None,
                     TEXT if usable else DIM]
                # Only the player's own armies carry an X: it deletes them.
                if mine and a.get("id"):
                    r.append((("saved", a["id"]), lambda a=a: self._army_delete_saved(a)))
                rows.append(tuple(r))
                shown += 1
        more = len(st["mine"]) + len(st["public"]) - shown
        if not rows:
            rows.append(("Nothing to load for this faction yet", None, DIM))
        if lobby["army"]:
            rows.append(("Save the army in the lobby", self._army_save, TEXT))
        rows.append(("Build armies on the website" + (f" ({more} more there)" if more > 0 else ""),
                     self._army_site, TEXT))
        if st["note"]:
            # Kept to the panel's width: a server's refusal can run long.
            rows.append((self._army_label(st["note"], "", most=200), None, WIN))
        return st["label"] or lobby["faction"] or "Armies", rows

    def _army_label(self, name, tail, most=22):
        """A row of the armies menu cut to the panel's width: `name` gives way, `tail` stays.

        The menu is as wide as its widest row and hangs from the panel's
        right edge, so one row too long pushed every row off the left edge:
        on 5 December 2026 a saved army named "8. Desaix / Nil test2", with
        its owner, price and size, did exactly that.
        """
        room = self.w - int(48 * self.s)       # 48, not 32: leave room for the X
        f = self.f_small
        if len(name) > most:
            name = name[:most - 1] + "…"
        while len(name) > 4 and f.measure(name + tail) > room:
            name = name[:-2].rstrip("… ") + "…"
        return name + tail

    def _draw_armies_menu(self, c, w, hdr, s):
        """The saved-armies menu, on the canvas like the account menu."""
        head, rows = self._armies_rows()
        # Tighter rows than the account menu: five builds, four saved armies
        # and the three lines under them have to fit the panel.
        self._draw_rows(c, w, hdr, s, head, rows, row=19)

    def _menu_click(self, action):
        """Run a menu item's action and mark the click as handled."""
        self._menu_consumed = True
        self._army_confirm = None        # loading or saving cancels a pending X
        action()

    def _disconnect(self):
        """Sign out of Steam, on the second click.

        steamauth.sign_out revokes the key on the server and deletes it here,
        on a thread so the panel never stalls.
        """
        if not self._menu_confirm:
            self._menu_confirm = True
            self.draw()
            return
        self._menu_confirm = False
        self._menu_busy = "Disconnecting…"
        self.draw()

        def go():
            try:
                steamauth.sign_out(self.server, log=print)
            except Exception as e:           # noqa: BLE001
                print(f"steam sign-out failed: {e!r}")
            self._menu_busy = ""
            self.root.after(0, self.draw)
        threading.Thread(target=go, daemon=True).start()

    def _connect(self):
        """Sign in to Steam from the menu: steamauth.sign_in opens the browser, a thread waits for the key.

        No wait window; the menu row says what is happening.
        """
        if self._signin:
            return
        self._menu_busy = "Signing in… finish in your browser"
        self._signin = ("", None)
        self.draw()

        def started(url, cancel):
            self._signin = (url, cancel)
            self.root.after(0, self.draw)

        def go():
            res = None
            try:
                res = steamauth.sign_in(self.server, log=print, on_start=started)
            except Exception as e:           # noqa: BLE001
                print(f"steam sign-in failed: {e!r}")
            if res:
                # A fresh key is on file: drop the stale "refused" state so the
                # warning clears at once; the next POST confirms the new key.
                self.auth_ok = None
            self._menu_busy = ""
            self._signin = None
            self.root.after(0, self.draw)
        threading.Thread(target=go, daemon=True).start()

    def _draw_version(self, c, w, hdr, s, title):
        """The version in the title bar's left corner; a link to update when the server has a newer build.

        The corner shares the line with a centred title, so each form is
        measured longest-first and the first that fits is drawn. Not a
        dialog: an optional update must not stand between a player and the
        game.
        """
        y = hdr // 2 + int(2 * s)
        x = int(10 * s)
        # Half the title, plus a gap, is what the centre claims.
        room = (w // 2) - (self.f_title.measure(title) // 2) - x - int(8 * s)

        if self.update_to:
            options = (f"v{VERSION} → v{self.update_to}",
                       f"v{VERSION} ↑", f"v{VERSION}")
        else:
            options = (f"v{VERSION}",)

        label = next((o for o in options
                      if self.f_small.measure(o) <= room), None)
        if label is None:
            # Not even the bare version fits; say nothing.
            return

        if not self.update_to:
            c.create_text(x, y, anchor="w", text=label, fill=DIM,
                          font=self.f_small)
            return

        item = c.create_text(x, y, anchor="w", text=label, fill=LINK,
                             font=self.f_small)
        bb = c.bbox(item)
        if bb:
            c.create_line(bb[0], bb[3] - int(2 * s), bb[2], bb[3] - int(2 * s),
                          fill=LINK)

        def click(_e):
            self._update_now()
            # Stop the click reaching the canvas's double-click and drag
            # bindings.
            return "break"

        c.tag_bind(item, "<Button-1>", click)
        c.tag_bind(item, "<Enter>", lambda e: c.config(cursor="hand2"))
        c.tag_bind(item, "<Leave>", lambda e: c.config(cursor=""))

    def _draw_locked(self, c, w, h, hdr, s):
        """The body while signed out: no standings, no lobby, one way in.

        The whole panel stands down, so a signed-out client never looks as if
        it were reporting a rated battle.
        """
        if self._signin:
            url, cancel = self._signin

            def reopen():
                if url:
                    webbrowser.open(url)

            def give_up():
                if cancel is not None:
                    cancel.set()
            _draw_signin_body(c, w, h, hdr, s, self.f_small, waiting=True,
                              reopen=reopen, cancel=give_up)
        else:
            _draw_signin_body(c, w, h, hdr, s, self.f_small, waiting=False,
                              start=self._connect)

    def _draw_army_button(self, c, w, h, s):
        """A wide "Army selection" button under the roster that opens the
        saved-armies menu. It replaced the small title-bar pennant, which was
        hard to hit."""
        f = self.f_small
        left, right = int(10 * s), w - int(10 * s)
        bot = h - int(27 * s)
        top = bot - int(22 * s)
        cy = (top + bot) // 2
        band = c.create_rectangle(left, top, right, bot, fill=HEADER, outline=GOLD)
        item = c.create_text((left + right) // 2, cy, text="Army selection",
                             fill=TITLE, font=f)

        def click(_e):
            self._menu_click(self._toggle_armies)
            return "break"       # not the canvas drag/double-click bindings

        def enter(_e):
            c.itemconfig(band, fill=ROW_A)
            c.config(cursor="hand2")

        def leave(_e):
            c.itemconfig(band, fill=HEADER)
            c.config(cursor="")

        for it in (band, item):
            c.tag_bind(it, "<Button-1>", click)
            c.tag_bind(it, "<Enter>", enter)
            c.tag_bind(it, "<Leave>", leave)

    def _draw_status_link(self, c, w, h, s, msg, col):
        """Status text followed by the site link, measured and centred as one unit."""
        sep = "  -  "
        tw = self.f_small.measure(msg + sep)
        lw = self.f_small.measure(SITE_LABEL)
        x0 = max(int(6 * s), (w - (tw + lw)) // 2)
        y = h - int(13 * s)

        c.create_text(x0, y, anchor="w", text=msg + sep, fill=col,
                      font=self.f_small)
        item = c.create_text(x0 + tw, y, anchor="w", text=SITE_LABEL,
                             fill=LINK, font=self.f_small)
        # Underlined: colour alone does not read as clickable beside gold
        # ratings.
        bb = c.bbox(item)
        if bb:
            c.create_line(bb[0], bb[3] - int(2 * s), bb[2], bb[3] - int(2 * s),
                          fill=LINK)

        def click(_e):
            self._open_site()
            # Stop the click reaching the canvas's double-click and drag
            # bindings.
            return "break"

        c.tag_bind(item, "<Button-1>", click)
        c.tag_bind(item, "<Enter>", lambda e: c.config(cursor="hand2"))
        c.tag_bind(item, "<Leave>", lambda e: c.config(cursor=""))

    def _draw_skull(self, c, cx, cy, s):
        """A skull about 14px tall centred on (cx, cy), the size of the coat."""
        c.create_oval(cx - 6 * s, cy - 7 * s, cx + 6 * s, cy + 3 * s,
                      fill=SKULL, outline="")
        c.create_rectangle(cx - 3.5 * s, cy + 1 * s, cx + 3.5 * s, cy + 6 * s,
                           fill=SKULL, outline="")
        for ex in (-2.6, 2.6):
            c.create_oval(cx + (ex - 1.8) * s, cy - 3.5 * s,
                          cx + (ex + 1.8) * s, cy + 0.2 * s,
                          fill=SKULL_HOLE, outline="")
        c.create_polygon(cx, cy + 0.8 * s, cx - 1 * s, cy + 2.6 * s,
                         cx + 1 * s, cy + 2.6 * s, fill=SKULL_HOLE, outline="")
        for tx in (-1.8, 0, 1.8):
            c.create_line(cx + tx * s, cy + 4 * s, cx + tx * s, cy + 6 * s,
                          fill=SKULL_HOLE, width=max(1, 0.6 * s))

    def _fit_text(self, text, room, font):
        """`text`, or its beginning and an ellipsis, in at most `room` pixels."""
        if font.measure(text) <= room:
            return text
        cut = text
        while len(cut) > 1 and font.measure(cut.rstrip() + "…") > room:
            cut = cut[:-1]
        return cut.rstrip() + "…"

    def _draw_name(self, c, x, y, s, name, room, colour, band, tip=None):
        """A player's name at (x, y) in at most `room` pixels. Returns what
        was drawn: the name, or its beginning and an ellipsis.

        `tip`, when given, is the hover text for the name (the player's
        record); it also carries the whole name, so a cut name still reads in
        full on hover. Without a tip the hover is the whole name, and only
        when the name had to be cut."""
        label = self._fit_text(name, room, self.f_row)

        def draw():
            c.create_text(x, y, anchor="w", text=label, fill=colour, font=self.f_row)
        if tip is None and label == name:
            draw()
        else:
            width = self.f_row.measure(label)
            self._tip_region(c, x + width // 2, y, s, band, draw, tip or name,
                             half_w=width / 2 / s + 1)
        return label

    def _draw_odds(self, c, x0, y, side, s):
        """One side's stake, in the row under it: "Coalition odds: 64%   win
        +9   lose \u221215".

        Its chance of winning, then what a win and a loss would do to a
        player's rating. Everybody on a side with the same K moves alike; a
        player in their first battles moves further, so the figures are the
        viewer's own on the viewer's side and the side's most common pair
        elsewhere, and the hover text names whoever differs.
        """
        me = str(self.me) if self.me else None
        win, loss = side["win"], side["loss"]
        for p in side["players"]:
            if me is not None and p["name"] == me:
                win, loss = p["win"], p["loss"]
        parts = [(f"{side['side']} odds: ", DIM), (side["pct"], TEXT), ("   win ", DIM),
                 (signed(win), WIN), ("   lose ", DIM), (signed(loss), LOSS)]
        width = sum(self.f_small.measure(t) for t, _ in parts)

        def draw():
            x = x0
            for text, colour in parts:
                c.create_text(x, y, anchor="w", text=text, fill=colour, font=self.f_small)
                x += self.f_small.measure(text)
        self._tip_region(c, x0 + width // 2, y, s, BODY, draw, odds_text(side),
                         half_w=width / 2 / s + 3)

    def _tip_region(self, c, cx, cy, s, band, draw, text, half_w=9):
        """Draw an icon with hover text.

        A rectangle in the row's band colour goes under the icon so the
        pointer counts anywhere in its box, not only on its lines. The region
        is recorded for anything that opens a tip without a mouse.
        """
        x0, y0 = cx - int(half_w * s), cy - int(9 * s)
        x1, y1 = cx + int(half_w * s), cy + int(9 * s)
        before = c.find_all()
        last = before[-1] if before else 0
        c.create_rectangle(x0, y0, x1, y1, fill=band, outline="")
        draw()
        for item in c.find_all():
            if item > last:
                c.tag_bind(item, "<Enter>", lambda e, t=text: self._tip_soon(t, e))
                c.tag_bind(item, "<Leave>", lambda e: self._tip_hide())
        self._tip_regions.append((x0, y0, x1, y1, text))

    def _tip_soon(self, text, event):
        """Open the hover text after a short pause."""
        self._tip_hide()
        self._tip_after = self.root.after(
            350, lambda: self._tip_show(text, event.x, event.y + int(14 * self.s)))

    def _tip_show(self, text, x, y):
        """A small framed box at canvas (x, y), topmost like the panel and never taking focus."""
        self._tip_hide()
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=GOLD)
        lab = tk.Label(win, text=text, justify="left", bg=BODY, fg=TEXT,
                       font=self.f_small, padx=int(8 * self.s), pady=int(5 * self.s))
        lab.pack(padx=1, pady=1)
        win.update_idletasks()
        sx = self.root.winfo_rootx() + x
        sy = self.root.winfo_rooty() + y
        # Inside the panel's width where it fits, so it reads as part of
        # the panel and not as a stray window over the game; on screen always.
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        panel_right = self.root.winfo_rootx() + self.root.winfo_width()
        sx = min(sx, panel_right - win.winfo_reqwidth() - int(6 * self.s))
        sx = max(0, min(sx, sw - win.winfo_reqwidth()))
        sy = max(0, min(sy, sh - win.winfo_reqheight()))
        win.geometry(f"+{sx}+{sy}")
        win.lift()
        self._tip = win

    def _tip_hide(self):
        """Cancel a pending tip and close an open one."""
        if self._tip_after is not None:
            try:
                self.root.after_cancel(self._tip_after)
            except Exception:                   # noqa: BLE001
                pass
            self._tip_after = None
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:                   # noqa: BLE001
                pass
            self._tip = None

    def _draw_fin(self, c, right, cy, s, done, games, recent):
        """The FIN column in one of the prototype styles. See FIN_STYLE."""
        share = done / games if games else 0
        enough = games >= 5
        col = DIM if not enough else (WIN if share >= 0.9 else
                                      FIN_AMBER if share >= 0.75 else LOSS)
        if FIN_STYLE == "dot":
            r = 4.5 * s
            cx = right - int(8 * s)
            if enough:
                c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col,
                              outline=HOST_RING, width=max(1, s))
            else:
                c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="",
                              outline=DIM, width=max(1, s))
        elif FIN_STYLE == "bars":
            lit = 4 if share >= 0.9 else 3 if share >= 0.8 else 2 if share >= 0.7 else 1
            if not enough:
                lit = 0
            bw, gap = 3 * s, 2 * s
            x = right - 4 * (bw + gap)
            for k in range(4):
                hgt = (4 + 3 * k) * s
                x0, x1 = x + k * (bw + gap), x + k * (bw + gap) + bw
                if k < lit:
                    c.create_rectangle(x0, cy + 6 * s - hgt, x1, cy + 6 * s,
                                       fill=col, outline="")
                else:
                    c.create_rectangle(x0, cy + 6 * s - hgt, x1, cy + 6 * s,
                                       fill="", outline=DIM, width=max(1, 0.7 * s))
        elif FIN_STYLE == "meter":
            w_, h_ = 30 * s, 6 * s
            x0, y0 = right - w_, cy - h_ / 2
            c.create_rectangle(x0, y0, right, y0 + h_, fill="", outline=DIM,
                               width=max(1, 0.8 * s))
            if games:
                c.create_rectangle(x0, y0, x0 + w_ * share, y0 + h_,
                                   fill=col if enough else DIM, outline="")
        elif FIN_STYLE == "pips":
            r = 2.6 * s
            step = 7 * s
            hist = list(recent or [])[-5:]
            if not hist and games:
                # Nothing recent known: the share, spread over five pips.
                n = round(5 * share)
                hist = [True] * n + [False] * (5 - n)
            x = right - 5 * step + step / 2
            for k, ok in enumerate(hist):
                cx = x + k * step
                if ok:
                    c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col,
                                  outline="")
                else:
                    c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="",
                                  outline=LOSS, width=max(1, 0.8 * s))

    def _draw_host_lamp(self, c, cx, cy, s, mark):
        """The host lamp, about 9px across at (cx, cy): green, red or black by `mark`. See HOST_GOOD."""
        col = {"good": HOST_GOOD, "bad": HOST_BAD, "worst": HOST_WORST}.get(mark)
        if not col:
            return
        r = 4.5 * s
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col,
                      outline=COAT_BUTTON if mark == "worst" else HOST_RING,
                      width=max(1, s))
        if mark != "worst":
            hr = max(1, 1.3 * s)
            c.create_oval(cx - 1.6 * s - hr, cy - 1.6 * s - hr,
                          cx - 1.6 * s + hr, cy - 1.6 * s + hr,
                          fill="#FFFBF4", outline="")

    def _draw_coat(self, c, cx, cy, s, full):
        """A red coat about 14px tall at (cx, cy): filled with gold buttons when `full`, an outline otherwise."""
        pts = [(-5, -6), (-2, -7), (0, -5), (2, -7), (5, -6), (7, -2), (5, -1),
               (4, 7), (-4, 7), (-5, -1), (-7, -2)]
        flat = []
        for x, yy in pts:
            flat += [cx + x * s, cy + yy * s]
        if full:
            c.create_polygon(flat, fill=COAT, outline=COAT_BUTTON,
                             width=max(1, s))
            r = max(1, s)
            for by in (-2, 1, 4):
                c.create_oval(cx - r, cy + by * s - r, cx + r, cy + by * s + r,
                              fill=COAT_BUTTON, outline="")
        else:
            c.create_polygon(flat, fill="", outline=COAT_LINE,
                             width=max(1.5, 1.5 * s))

    def _draw_tab(self):
        """The collapsed badge: a framed star."""
        c = self.canvas
        c.delete("all")
        s = self.s
        w, h = self.tab_w, self.tab_h
        c.create_rectangle(0, 0, w, h, fill=EDGE, outline="")
        c.create_rectangle(1, 1, w - 2, h - 2, fill=GOLD, outline="")
        c.create_rectangle(int(3 * s), int(3 * s), w - int(3 * s) - 1,
                           h - int(3 * s) - 1, fill=HEADER, outline="")
        star = tkfont.Font(family=self._pick_font(TITLE_FONTS),
                           size=max(11, int(15 * s)))
        # Red when the sign-in is not good (no key, or one the server refused):
        # the one warning that still shows while the panel is collapsed.
        bad = not self.demo and (not steamauth.headers() or self.auth_ok is False)
        c.create_text(w // 2, h // 2, text="★", fill=LOSS if bad else GOLD, font=star)


def lobby_odds(doc):
    """The server's odds for a lobby, checked: two sides, or None.

    [{"team", "side", "rating", "chance", "win", "loss",
      "players": [{"name", "win", "loss"}]}]: each side's name (the lobby's
    first alliance is the Coalition, its second the Imperial side), its team
    rating and chance of winning in percent, what a win and a loss would do
    to a player's rating (the pair most of the side shares), and every
    player's own pair. Anything not shaped like that is dropped whole: a
    figure the panel cannot stand behind is not drawn.
    """
    try:
        sides = [{"team": int(o["team"]),
                  "side": str(o.get("side") or ("Coalition", "Imperial")[int(o["team"]) % 2])[:12],
                  "rating": int(o["rating"]), "chance": float(o["chance"]),
                  "win": int(o["win"]), "loss": int(o["loss"]),
                  "players": [{"name": str(p["name"]), "win": int(p["win"]), "loss": int(p["loss"])}
                              for p in o.get("players") or []]}
                 for o in doc]
    except (TypeError, KeyError, ValueError, AttributeError):
        return None
    if len(sides) != 2 or {o["team"] for o in sides} != {0, 1}:
        return None
    # The chances as shown, "pct": whole percents that make a hundred between
    # them (62.5 and 37.5 are 63% and 37%, not 63% and 38%), and never 0% or
    # 100%, because either side can win.
    first = sides[0]
    n = int(first["chance"] + 0.5)
    for o in sides:
        m = n if o is first else 100 - n
        o["pct"] = "<1%" if m <= 0 else ">99%" if m >= 100 else "%d%%" % m
    return sides


def signed(n):
    """+9, or 15 with a real minus sign before it."""
    return ("+%d" % n) if n >= 0 else ("\u2212%d" % -n)


def odds_text(side):
    """The hover text for one side's odds: the figures in words, and the
    players whose own figures differ from the side's."""
    lines = ["%s: %s to win. Team rating %d." % (side["side"], side["pct"], side["rating"]),
             "Rating: %s for a win, %s for a loss." % (signed(side["win"]), signed(side["loss"]))]
    for p in side["players"]:
        if (p["win"], p["loss"]) != (side["win"], side["loss"]):
            lines.append("%s: %s / %s" % (shown_name(p["name"]), signed(p["win"]), signed(p["loss"])))
    return "\n".join(lines)


def skull_text(skull):
    """What the skull means, from the server's badge: battles and worst army."""
    lines = ["Confirmed cheater."]
    n = skull.get("battles") or 0
    gold = skull.get("max_gold") or skull.get("gold") or 0
    limit = skull.get("limit") or 10000
    if gold:
        lines.append(f"Fielded {gold:,} gold in a {limit:,} lobby"
                     + (f", in {n} battles." if n > 1 else "."))
    return "\n".join(lines)


def coat_text(badge):
    """What the coat means: running Redcoatz, fixes on or not."""
    if badge.get("protected"):
        return "Running updated Redcoatz"
    # Hollow is mostly an old client that never reports its crash fixes; a
    # newer one with a fix declined reads the same here.
    return "Running an older version of Redcoatz"


def player_text(p):
    """A player's stickiness, for the hover on their name: how much of a game
    they typically stay for, split by whether they won or lost. Rating and
    W-L-D are on the row already, so they are not repeated here.

    play_won / play_lost are medians the server works out from the battle
    telemetry: a game is scored as the share of its length this player was
    still in, where finishing is 100% and a crash or host-quit counts as
    leaving at that point of an hour. Until the server sends them, the hover
    falls back to the overall share of battles the client can tell by itself,
    from games and finished.
    """
    name = str(p.get("name", "?"))
    games = p.get("games", 0) or 0
    if not p.get("known", True) and games == 0:
        return f"{name}\nNew player: no games on record yet"
    # Always both lines, so the two are read together; "not enough data yet"
    # where the server has too little telemetry for a median (its own bar).
    pw, pl = p.get("play_won"), p.get("play_lost")
    won = f"Plays {pw}% of winning games" if isinstance(pw, int) else "Winning games: not enough data yet"
    lost = f"Plays {pl}% of losing games" if isinstance(pl, int) else "Losing games: not enough data yet"
    return f"{name}\n{won}\n{lost}"


def host_text(host):
    """The host's whole record, as the lamp summarises it."""
    if "hosted" not in host:
        return "Hosting this lobby"
    hosted = host.get("hosted") or 0
    if not hosted:
        return "Hosting this lobby\nNo hosted games on record yet"
    fin = host.get("finished") or 0
    # A share of three games is not a habit: counts only until there are five.
    pct = f" ({round(100 * fin / hosted)}%)" if hosted >= 5 else ""
    head = {"good": "Reliable host: battles reach the end.",
            "bad": "Unreliable host: lobbies often fall apart.",
            "worst": "Has left their own battles."}.get(host.get("mark"), "Host record")
    lines = [head,
             f"{hosted} game{'s' if hosted != 1 else ''} hosted",
             f"{fin} reached the end{pct}",
             f"{host.get('replays') or 0} replays uploaded",
             f"{host.get('host_left') or 0} ended by the host leaving",
             f"{host.get('early') or 0} over in the opening minutes",
             f"{host.get('broken') or 0} broken by a crash or drop"]
    return "\n".join(lines)


# The --demo lobby: a 4v4 with one of everything the panel can show (coat,
# skull, host lamp). DEMO_SEATS is {name: (alliance, position)}.
DEMO_HOST_MARK = ""      # "" is what ships: the word and the numbers, no lamp
DEMO_HOST = {
    "": {"hosted": 35, "finished": 30, "replays": 25, "host_left": 1, "early": 2, "broken": 2},
    "good": {"hosted": 41, "finished": 38, "replays": 33, "host_left": 0, "broken": 3},
    "bad": {"hosted": 26, "finished": 17, "replays": 14, "host_left": 1, "broken": 8},
    "worst": {"hosted": 16, "finished": 10, "replays": 7, "host_left": 4, "broken": 2},
}
DEMO_PLAYERS = [
    {"rank": 1, "name": "jojo_mcbean", "rating": 1341, "wins": 26, "losses": 13, "draws": 2,
     "games": 41, "finished": 39, "play_won": 100, "play_lost": 88,
     "redcoatz": {"protected": True}, "host": {"mark": "good"}},
    {"rank": 2, "name": "The Shizzle", "rating": 1298, "wins": 21, "losses": 15, "draws": 1,
     "games": 37, "finished": 34, "redcoatz": {"protected": True}},
    {"rank": 3, "name": "CombatWombat", "rating": 1265, "wins": 18, "losses": 14, "draws": 3,
     "games": 35, "finished": 30, "play_won": 100, "play_lost": 40,
     "redcoatz": {"protected": False}},
    {"rank": 4, "name": "Imperator", "rating": 1240, "wins": 15, "losses": 15, "draws": 0,
     "games": 30, "finished": 28},
    {"rank": 5, "name": "Phantom", "rating": 1233, "wins": 14, "losses": 14, "draws": 2,
     "games": 30, "finished": 20, "play_won": 100, "play_lost": 24, "skull": {"gold": 13200}},
    {"rank": 6, "name": "[BNR] My Clanker", "rating": 1210, "wins": 12, "losses": 13, "draws": 1,
     "games": 26, "finished": 19},
    {"rank": 7, "name": "Rommel", "rating": 1188, "wins": 10, "losses": 14, "draws": 0,
     "games": 24, "finished": 22},
    {"rank": 8, "name": "Lord Farquaad", "rating": 1160, "wins": 8, "losses": 16, "draws": 1,
     "games": 25, "finished": 15},
]
DEMO_SEATS = {p["name"]: (0 if i < 4 else 1, i % 4) for i, p in enumerate(DEMO_PLAYERS)}
# What the server's rule makes of that lobby with eight seasoned players:
# 35 points change hands if the Coalition wins, 61 if the Imperial side does,
# shared in whole points, so what one side gains the other loses.
DEMO_ODDS = [
    {"team": 0, "side": "Coalition", "rating": 1314, "chance": 63.8, "win": 9, "loss": -15, "players": [
        {"name": "jojo_mcbean", "win": 9, "loss": -16}, {"name": "The Shizzle", "win": 9, "loss": -15},
        {"name": "CombatWombat", "win": 9, "loss": -15}, {"name": "Imperator", "win": 8, "loss": -15}]},
    {"team": 1, "side": "Imperial", "rating": 1215, "chance": 36.2, "win": 15, "loss": -9, "players": [
        {"name": "Phantom", "win": 16, "loss": -9}, {"name": "[BNR] My Clanker", "win": 15, "loss": -9},
        {"name": "Rommel", "win": 15, "loss": -9}, {"name": "Lord Farquaad", "win": 15, "loss": -8}]},
]
DEMO_RECENT = {
    "jojo_mcbean": [1, 1, 1, 1, 1], "The Shizzle": [1, 1, 0, 1, 1],
    "CombatWombat": [1, 0, 1, 1, 1], "Imperator": [1, 1, 1, 1, 0],
    "Phantom": [0, 1, 0, 1, 1], "[BNR] My Clanker": [1, 0, 0, 1, 1],
    "Rommel": [1, 1, 1, 1, 1], "Lord Farquaad": [0, 1, 0, 0, 1],
}
for _p in DEMO_PLAYERS:
    _p["recent"] = [bool(x) for x in DEMO_RECENT[_p["name"]]]


def main():
    """Parse arguments, get consent and the first sync done, then run the panel."""
    ap = argparse.ArgumentParser(description="NTW3 Ladder overlay")
    ap.add_argument("--server", default=DEFAULT_SERVER,
                    help="ladder server base URL")
    ap.add_argument("--demo", action="store_true",
                    help="show fake standings, for checking the overlay against the game")
    ap.add_argument("--scale", type=float, default=None,
                    help="override DPI scale, e.g. 1.5")
    ap.add_argument("--no-auto-hide", action="store_true",
                    help="stay open during battles instead of collapsing")
    ap.add_argument("--save-battle-results", action="store_true",
                    help="after each battle, write the end-of-battle table to "
                         "%%APPDATA%%\\ntw3ladder\\results. Off by default: "
                         "the kills and losses columns are still wrong, so "
                         "these files are material for fixing that, not a "
                         "feature. Written locally and uploaded nowhere.")
    args = ap.parse_args()

    # Ask Windows for real pixels rather than a blurry upscaled window.
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    # Consent first, in a window, before anything reads the game or reaches
    # the server. --demo talks to no server and reads no game, so it is not
    # gated.
    if not args.demo:
        name, sid = detect_player()
        if not consent.require_consent_gui(args.server, player=name,
                                           steam_id=sid):
            return 1
        # Once, straight after agreeing: upload the replays already on disk
        # so a new player's history counts. Its own window, because it takes
        # a while.
        if name and firstsync.pending():
            firstsync.run_gui(args.server, name)

    root = tk.Tk()
    Overlay(root, args.server, demo=args.demo, scale=args.scale,
            watch_game=not args.no_auto_hide,
            save_battle_results=args.save_battle_results)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())


