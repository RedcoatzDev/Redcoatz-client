"""Saved armies: ask the lobby what is selected and fill it from a saved army.

The panel's Armies menu is built on this. Nothing here draws anything.

How it reaches the game: through the army hook, a copy of NTW3's own lobby
script with a short block at its end (see the hook's own comments). The hook
and this module talk through two text files in %APPDATA%/ntw3ladder:

    army_cmd.txt   written here: "<number> state", or "<number> load" and
                   then one unit key per line. Data only, never code; the
                   hook refuses anything else whole.
    army_out.txt   written by the hook: the faction, the army in order, the
                   recruit cards on offer, and what became of each unit.

A unit is added the way a click on its recruit card adds it, so every limit
of the mod applies (10,000 gold, 31 units, the caps) and a unit the lobby is
not offering is left out. On a TOW list with more than four corps the mod
offers four at a time, chosen by the PC's date and hour, so a saved army is
not always wholly on offer: `on_offer` says how much of one is.

This module installs nothing: armyhook.py puts the hook in the game folder
before the game starts. Without it `hook_installed` is False and the panel
shows no Armies button.

    python armies.py                 what the lobby answers: faction, gold, the army
    python armies.py load <file>     fill the lobby's army from a file of unit keys
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import steamauth
from version import USER_AGENT

DIR = steamauth.STATE_DIR
CMD = os.path.join(DIR, "army_cmd.txt")
OUT = os.path.join(DIR, "army_out.txt")

#: Where the hook sits under the game's data folder, and the line that marks
#: a file there as ours.
HOOK_REL = os.path.join("ui", "frontend ui", "mp_battle3.main_panel.luac")
HOOK_MARK = b"REDCOATZ ARMY HOOK 1"

#: What a unit key and a faction key may look like. The hook and the server
#: check the same thing.
KEY_RE = re.compile(r"^[A-Za-z0-9_]{3,96}$")
MAX_UNITS = 40

#: The hook looks for a command once a second, and adds one unit every 0.15 s.
STATE_WAIT = 3.0
LOAD_WAIT_BASE, LOAD_WAIT_PER_UNIT = 4.0, 0.3


def hook_installed(data=None):
    """Is the army hook in the game folder? Reads one file, changes nothing."""
    try:
        if data is None:
            import postbattle_hook
            data = postbattle_hook.data_dir()
        if not data:
            return False
        with open(os.path.join(data, HOOK_REL), "rb") as f:
            return HOOK_MARK in f.read(256 * 1024)
    except OSError:
        return False


def parse(text, want_id):
    """The hook's answer as a dict, or None unless it is whole and answers `want_id`.

    Keys: status, blocked, faction, funds, spent, limit, army (list of dicts
    in army order), offers (key -> dict), results (list of (key, outcome)),
    error.
    """
    lines = [l.split("\t") for l in text.splitlines() if l]
    if not lines or lines[0][0] != "redcoatz-army" or lines[-1] != ["end", str(want_id)]:
        return None
    doc = {"status": "", "blocked": "", "faction": "", "funds": 0, "spent": 0, "limit": 0,
           "army": [], "offers": {}, "results": [], "error": ""}

    def num(s):
        try:
            return int(float(s))
        except ValueError:
            return 0
    for f in lines[1:-1]:
        kind, rest = f[0], f[1:]
        if kind in ("status", "blocked", "faction", "error") and rest:
            doc[kind] = rest[0]
        elif kind in ("funds", "spent", "limit") and rest:
            doc[kind] = num(rest[0])
        elif kind == "army" and len(rest) >= 5:
            doc["army"].append({"key": rest[0], "cost": num(rest[1]), "men": num(rest[2]),
                                "class": rest[3], "name": rest[4]})
        elif kind == "offer" and len(rest) >= 7:
            doc["offers"][rest[0]] = {"cost": num(rest[1]), "men": num(rest[2]), "class": rest[3],
                                      "cap": num(rest[4]), "open": rest[5] == "1", "name": rest[6]}
        elif kind == "result" and len(rest) >= 2:
            doc["results"].append((rest[0], rest[1]))
    return doc


_last_id = 0


def _next_id():
    """A number the hook has not seen: it never answers the same command twice."""
    global _last_id
    _last_id = max(_last_id + 1, int(time.time() * 1000) % 10 ** 11)
    return _last_id


def ask(verb, keys=(), wait=None, sleep=time.sleep):
    """Send one command to the hook and wait for its answer. None when nothing answers.

    Nothing answering means no hook, or no multiplayer lobby on screen: the
    hook only runs while the lobby does. The command is withdrawn then, so
    it cannot be picked up later by a lobby the player opens afterwards.
    """
    keys = [k for k in keys]
    if verb not in ("state", "load") or any(not KEY_RE.match(k) for k in keys):
        raise ValueError("not a command the hook takes")
    if (verb == "load") != bool(keys) or len(keys) > MAX_UNITS:
        raise ValueError("load takes 1 to %d unit keys, state takes none" % MAX_UNITS)
    ident = _next_id()
    if wait is None:
        wait = STATE_WAIT if verb == "state" else LOAD_WAIT_BASE + LOAD_WAIT_PER_UNIT * len(keys)
    os.makedirs(DIR, exist_ok=True)
    for p in (OUT, CMD):
        try:
            os.remove(p)
        except OSError:
            pass
    tmp = CMD + ".tmp"
    with open(tmp, "w", encoding="ascii", newline="\n") as f:
        f.write("%d %s\n" % (ident, verb) + "".join(k + "\n" for k in keys))
    os.replace(tmp, CMD)
    end = time.time() + wait
    while time.time() < end:
        sleep(0.1)
        try:
            with open(OUT, "rb") as f:
                doc = parse(f.read().decode("utf-8", "replace"), ident)
        except OSError:
            doc = None
        if doc is not None:
            return doc
    try:
        os.remove(CMD)
    except OSError:
        pass
    return None


def on_offer(units, offers):
    """(how many of `units` the lobby offers now, their gold) for a saved army.

    A unit listed twice counts twice only if its cap allows two.
    """
    n = gold = 0
    taken = {}
    for k in units:
        o = offers.get(k)
        if o is None:
            continue
        taken[k] = taken.get(k, 0) + 1
        if o["cap"] and taken[k] > o["cap"]:
            continue
        n += 1
        gold += o["cost"]
    return n, gold


#: The mod's limits a built army must respect (ntw3.lua, army_box.lua): gold,
#: and how many of a kind. A unit's own cap comes with its card.
GOLD_CAP = 10000
HEAVY_CAV_CAP, FOOT_ART_CAP, HORSE_ART_CAP = 10, 2, 1
#: Never more copies of one regiment than this in a built army, for variety.
MAX_COPIES = 3

#: Which group a unit belongs to, by the tag in its key.
GROUP_OF = {
    "inf_line": "line", "inf_milit": "line", "inf_irreg": "line",
    "inf_elite": "elite", "inf_grena": "elite",
    "inf_light": "light", "inf_skirm": "light",
    "cav_heavy": "heavy", "cav_stand": "medium", "cav_lance": "medium",
    "cav_light": "lcav", "cav_missi": "lcav",
    "art_foot": "foot", "art_horse": "horse",
}
#: What stands in when a list has no more of a group, in order.
STAND_IN = {
    "line": ("line", "elite", "light"),
    "elite": ("elite", "line", "light"),
    "light": ("light", "line", "elite"),
    "heavy": ("heavy", "medium", "lcav", "line"),
    "medium": ("medium", "lcav", "heavy", "line"),
    "lcav": ("lcav", "medium", "line"),
    "foot": ("foot", "line", "elite", "light"),
    "horse": ("horse", "foot", "line", "elite", "light"),
}
#: The made-up builds: how many of each group, 30 in all beside the general
#: (the last has fewer). Filled from whatever the lobby offers at that moment,
#: so one always loads whole; see `suggest`. They only fill the menu up to
#: five where a faction has fewer default builds from real battles than that
#: (`prebuilt`), and are named like those so one name is never offered twice.
BUILDS = (
    ("Balanced army", (("line", 14), ("elite", 3), ("light", 4), ("heavy", 2), ("medium", 2),
                       ("lcav", 2), ("foot", 2), ("horse", 1))),
    ("Mass infantry", (("line", 20), ("elite", 2), ("light", 3), ("lcav", 3), ("foot", 2))),
    ("Heavy cavalry", (("line", 12), ("light", 3), ("heavy", 8), ("medium", 3), ("lcav", 2),
                       ("foot", 1), ("horse", 1))),
    ("Fast and mobile", (("line", 9), ("light", 10), ("medium", 4), ("lcav", 6), ("horse", 1))),
    # Fewer slots, so the same gold buys better regiments.
    ("Guard infantry", (("elite", 8), ("line", 6), ("light", 2), ("heavy", 3), ("foot", 2))),
)


def group_of(key, offer):
    """ "staff" for a staff general, "" for anything a build does not take, else the unit's group.

    A regiment under a named commander (a fighting general) is left out: the
    lobby allows few of them and counts them against their regiment.
    """
    if offer["class"] == "General":
        # The mod's own test for a staff general: 16 or 61 men at half size.
        return "staff" if offer["men"] in (32, 122) else ""
    k = key.lower()
    for tag, group in GROUP_OF.items():
        if "_" + tag in k:
            return group
    return ""


def _build(offers, faction, budget, limit, slots):
    """One army as a list of unit keys, the general first, and its gold.

    Every slot starts on the cheapest unit of its group; then, while gold is
    left, the cheapest possible step up is taken, one slot at a time. That
    fills all the slots, spreads the quality evenly and spends the budget.
    """
    pools, staff = {}, []
    for key, o in offers.items():
        g = group_of(key, o)
        if g == "staff":
            staff.append((o["cost"], key))
        elif g:
            pools.setdefault(g, []).append((o["cost"], key))
    for p in pools.values():
        p.sort()
    part = (faction.split("_") + [""] * 4)[3]
    kind_cap = {"heavy": HEAVY_CAV_CAP, "foot": FOOT_ART_CAP + ("p" in part),
                "horse": HORSE_ART_CAP + ("r" in part)}
    copies, in_group = {}, {}

    def room(group, key):
        return (copies.get(key, 0) < min(offers[key]["cap"] or MAX_COPIES, MAX_COPIES)
                and in_group.get(group, 0) < kind_cap.get(group, 99))

    def take(group, i, sign=1):
        key = pools[group][i][1]
        copies[key] = copies.get(key, 0) + sign
        in_group[group] = in_group.get(group, 0) + sign

    general = min(staff)[1] if staff else None
    total = offers[general]["cost"] if general else 0
    chosen = []                               # [group, index in its pool] per slot
    for want, count in slots:
        for _ in range(count):
            if len(chosen) + bool(general) >= limit:
                break
            for g in STAND_IN[want]:
                i = next((i for i, (_c, k) in enumerate(pools.get(g, ())) if room(g, k)), None)
                if i is not None:
                    take(g, i)
                    chosen.append([g, i])
                    total += pools[g][i][0]
                    break
    # Too dear even at the cheapest: the dearest slots go.
    while total > budget and chosen:
        j = max(range(len(chosen)), key=lambda j: pools[chosen[j][0]][chosen[j][1]][0])
        g, i = chosen.pop(j)
        take(g, i, -1)
        total -= pools[g][i][0]
    while True:
        best = None
        for j, (g, i) in enumerate(chosen):
            cost = pools[g][i][0]
            take(g, i, -1)                    # its own place does not count against it
            for n in range(i + 1, len(pools[g])):
                step = pools[g][n][0] - cost
                if step > budget - total or (best and step >= best[0]):
                    break
                if step > 0 and room(g, pools[g][n][1]):
                    best = (step, j, n)
                    break
            take(g, i)
        if best is None:
            break
        step, j, n = best
        g, i = chosen[j]
        take(g, i, -1)
        take(g, n)
        chosen[j][1] = n
        total += step
    order = ("elite", "line", "light", "heavy", "medium", "lcav", "foot", "horse")
    chosen.sort(key=lambda s: (order.index(s[0]), -pools[s[0]][s[1]][0]))
    return ([general] if general else []) + [pools[g][i][1] for g, i in chosen], total


def tag_group(key):
    """A unit's group from its key alone, for one the lobby is not offering: "staff", a group, or "".

    A regiment under a named commander counts as its regiment's kind, which
    is how the lobby's caps count it.
    """
    k = key.lower()
    if "_gen_staff_" in k:
        return "staff"
    for tag, group in GROUP_OF.items():
        if "_" + tag in k:
            return group
    return ""


def fighting(offer):
    """Is this card a combat general: a regiment under a named commander?

    The mod's own test: a general who is not a staff general (16 or 61 men at
    half size).
    """
    return offer["class"] == "General" and offer["men"] not in (32, 122)


def regiment(key):
    """The key of the regiment a combat general leads; a plain unit's own key."""
    return re.sub(r"_com_\d+$", "", key)


def fit(army, offers, faction, funds, limit=31):
    """A default army as the lobby can take it now: {"name", "units", "gold", "stand_ins"}.

    `army` has "units" and, beside them, what each costs ("costs"). Its units
    that are on offer are kept. One that is not is replaced by the nearest
    thing that is, because the mod rotates what it offers by the PC's date
    and hour (NTW3.Shuffle: a new draw about every three hours):

    - A combat general. A list has many (Prussia 1806 has 161) and the lobby
      offers four at a time, so the one a build was fielded with is almost
      never there. One of those on offer now takes his place: of the same
      kind of regiment if there is one, else any, nearest in price. Only
      with none on offer does his regiment stand in without him.
    - Any other unit (a big TOW list shows four of its corps at a time): the
      unit of the same kind closest in price.

    The order is kept, the general first, and the army never passes the
    lobby's funds or the mod's caps: so many of a kind, so many combat
    generals, and a commander counted against his own regiment.

    A corps is priced by the lobby with a discount for each complete brigade
    and division, which this side cannot work out. So a corps build is held
    to what it cost its own player before the discount, the lobby decides
    what fits (the hook tries a refused unit once more at the end), and
    "gold" is None.
    """
    budget = min(GOLD_CAP, funds)
    corps = "_ac_" in faction
    if corps:
        budget = max(budget, sum(army.get("costs") or []))
    part = (faction.split("_") + [""] * 4)[3]
    kind_cap = {"heavy": HEAVY_CAV_CAP, "foot": FOOT_ART_CAP + ("p" in part),
                "horse": HORSE_ART_CAP + ("r" in part), "staff": 1}
    # How many combat generals the lobby allows: nine less the number in the
    # faction key's fourth part, one on any other faction (NTW3AC.CapGenerals).
    digits = re.search(r"\d+$", part)
    generals_cap = 9 - int(digits.group()) if digits and ("_tow_" in faction or corps) else 1
    of_regiment, in_group = {}, {}
    state = {"gold": 0, "generals": 0}

    def room(key):
        o = offers[key]
        g = tag_group(key)
        return (of_regiment.get(regiment(key), 0) < (o["cap"] or 99)
                and in_group.get(g, 0) < kind_cap.get(g, 99)
                and (not fighting(o) or state["generals"] < generals_cap)
                and state["gold"] + o["cost"] <= budget)

    def take(key, sign=1):
        r = regiment(key)
        of_regiment[r] = of_regiment.get(r, 0) + sign
        g = tag_group(key)
        in_group[g] = in_group.get(g, 0) + sign
        state["generals"] += sign * fighting(offers[key])
        state["gold"] += sign * offers[key]["cost"]

    units = list(army.get("units") or [])[:limit or 31]
    costs = list(army.get("costs") or [])
    placed = [None] * len(units)
    # First the units that are there, so a stand-in never takes their place.
    for i, key in enumerate(units):
        if key in offers and room(key):
            take(key)
            placed[i] = key
    # The regiments still to be found a place: a general must not take one of them.
    wanted = {regiment(k) for k, got in zip(units, placed) if got is None and regiment(k) == k}
    stand_ins, stood = 0, []
    for i, key in enumerate(units):
        if placed[i] is not None:
            continue
        want = costs[i] if i < len(costs) else 0
        group = tag_group(key)

        def nearest(keys):
            return min(keys, key=lambda k: (abs(offers[k]["cost"] - want), offers[k]["cost"], k),
                       default=None)

        pick = None
        if regiment(key) != key:
            on_offer = [k for k in offers if fighting(offers[k]) and room(k)
                        and regiment(k) not in wanted]
            pick = nearest([k for k in on_offer if tag_group(k) == group]) or nearest(on_offer)
            if pick is None and regiment(key) in offers and room(regiment(key)):
                pick = regiment(key)
        if pick is None:
            pick = nearest([k for k in offers if tag_group(k) == group and room(k)
                            # A commander stands in only for a commander.
                            and (group == "staff" or not fighting(offers[k]))])
        if pick is not None:
            take(pick)
            placed[i] = pick
            stand_ins += 1
            if group != "staff" and not fighting(offers[pick]):
                stood.append(i)
    # What the stand-ins left unspent (a general on offer is often cheaper
    # than the one wanted) goes back into them: the cheapest step up among
    # the stand-in regiments, one at a time, never touching a unit the build
    # really had, and never past what the build itself cost.
    target = min(budget, sum(costs))
    by_group = {}
    for k, o in offers.items():
        if not fighting(o) and tag_group(k) not in ("staff", ""):
            by_group.setdefault(tag_group(k), []).append((o["cost"], k))
    for pool in by_group.values():
        pool.sort()
    while stood:
        best = None
        for i in stood:
            cur = placed[i]
            take(cur, -1)
            for cost, k in by_group.get(tag_group(cur), ()):
                step = cost - offers[cur]["cost"]
                if (step > 0 and (best is None or step < best[0])
                        and state["gold"] + cost <= target and room(k)):
                    best = (step, i, k)
                    break
                if best is not None and step >= best[0]:
                    break
            take(cur)
        if best is None:
            break
        _step, i, k = best
        take(placed[i], -1)
        take(k)
        placed[i] = k
    return {"name": army.get("name") or "", "units": [k for k in placed if k],
            "gold": None if corps else state["gold"], "stand_ins": stand_ins}


def prebuilt(defaults, offers, faction, funds, limit=31, want=5):
    """The ready-made armies of a faction for the menu, at most `want`.

    The faction's default builds, taken from battles between strong players
    and fitted to what the lobby offers now; then, where there are fewer
    than `want`, made-up builds under names not yet taken.
    """
    out, names = [], set()
    for d in defaults or []:
        a = fit(d, offers, faction, funds, limit)
        if len(a["units"]) >= 2 and a["name"].lower() not in names:
            names.add(a["name"].lower())
            out.append(a)
    for b in suggest(offers, faction, funds, limit):
        if len(out) >= want:
            break
        if b["name"].lower() not in names:
            names.add(b["name"].lower())
            # On a corps the lobby takes its discount off this sum.
            out.append(dict(b, gold=None) if "_ac_" in faction else b)
    return out[:want]


def suggest(offers, faction, funds, limit=31):
    """Ready-made armies from the cards on offer: [{"name", "units", "gold"}].

    Up to the lobby's funds and never past the mod's 10,000. Builds that come
    out the same on a small list are given once.
    """
    out, seen = [], set()
    budget = min(GOLD_CAP, funds)
    for name, slots in BUILDS:
        units, gold = _build(offers, faction, budget, limit or 31, slots)
        mark = tuple(sorted(units))
        if len(units) < 2 or mark in seen:
            continue
        seen.add(mark)
        out.append({"name": name, "units": units, "gold": gold})
    return out


def summary(doc, wanted):
    """One line on how a load went, for the menu."""
    if doc is None:
        return "The lobby did not answer"
    added = sum(1 for _k, r in doc["results"] if r == "added")
    stopped = next((r for k, r in doc["results"] if k == "stopped"), "")
    if stopped:
        return "Stopped: %s (%d of %d units in)" % (stopped, added, wanted)
    if doc["status"] == "failed":
        return "The lobby reported an error; nothing more was added"
    text = "Loaded %d of %d units, %s gold" % (added, wanted, format(doc["spent"], ","))
    missing = sum(1 for _k, r in doc["results"] if r == "not on offer")
    refused = wanted - added - missing
    if missing:
        text += ", %d not on offer today" % missing
    if refused > 0:
        text += ", %d refused by the lobby" % refused
    return text


def _call(server, path, body=None, timeout=10):
    """GET, or POST `body` as JSON, with the Steam key. Returns (status, dict)."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        server.rstrip("/") + path, data=data,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                 "Content-Type": "application/json", **steamauth.headers()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except ValueError:
            return e.code, {}


def fetch(server, faction):
    """A faction's armies: {"mine": [...], "public": [...], "defaults": [...], "label": str}."""
    if not KEY_RE.match(faction or ""):
        return {"mine": [], "public": [], "defaults": [], "label": ""}
    code, doc = _call(server, "/v1/armies?faction=" + urllib.parse.quote(faction))
    if code != 200:
        raise OSError("the server answered %s" % code)
    return {"mine": doc.get("mine") or [], "public": doc.get("public") or [],
            "defaults": doc.get("defaults") or [], "label": doc.get("label") or ""}


def save(server, name, faction, units, gold):
    """Save an army under `name`; the same name and faction replaces. Returns the saved army."""
    code, doc = _call(server, "/v1/armies", {"name": name, "faction": faction,
                                              "units": list(units), "gold": int(gold)})
    if code != 200:
        raise OSError(doc.get("error") or "the server answered %s" % code)
    return doc.get("army") or {}


def main():
    args = sys.argv[1:]
    if args[:1] == ["load"] and len(args) == 2:
        with open(args[1], encoding="ascii") as f:
            keys = f.read().split()
        doc = ask("load", keys)
        print(summary(doc, len(keys)))
        for key, outcome in (doc or {}).get("results", []):
            if outcome != "added":
                print("  %-60s %s" % (key, outcome))
        return 0 if doc else 1
    doc = ask("state")
    if doc is None:
        print("no answer: the hook is %s, and it only answers with a multiplayer lobby on screen"
              % ("installed" if hook_installed() else "not installed"))
        return 1
    out = "faction %s, %d of %d gold, %d units, %d cards on offer%s" % (
        doc["faction"], doc["spent"], doc["funds"], len(doc["army"]), len(doc["offers"]),
        ", blocked: " + doc["blocked"] if doc["blocked"] else "")
    lines = [out] + ["  %5d  %s  %s" % (u["cost"], u["key"], u["name"]) for u in doc["army"]]
    # The game's names are not always printable on this console.
    sys.stdout.buffer.write(os.linesep.join(lines).encode("utf-8", "replace") + os.linesep.encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
