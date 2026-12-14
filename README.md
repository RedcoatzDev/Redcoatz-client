# Redcoatz

[Redcoatz](https://redcoatz.com) is a community project for NTW3 multiplayer,
making it more stable, more capable, and easier to join.

NTW3 is the Lordz Modding Collective's remaking of Napoleon: Total War, and
more than a decade on it is still the best large-scale Napoleonic battle game
there is: historical rosters, real formations, and a community that fights
3v3 and 4v4 battles every evening. Redcoatz exists because we love it and
wanted it to stop crashing, to be easier for a newcomer to walk into, and to
analyze battles.

![The panel beside an NTW3 lobby](docs/panel-in-lobby.jpg)

## What Redcoatz gives you

* **No more sound crashes.** Redcoatz fixes a bug in the original game's sound
  engine.
* **No more 23e crashes.** Redcoatz fixes a bug in the NTW3 mod that caused
  crashes with the 23e army.
* **No more large artillery crashes.** Big battles used to crash to desktop
  when more than 100 units came within range of the heavy guns. Redcoatz
  found the cause and patches it while the game runs.
* **No more lobby crashes.** A lobby could crash the game as a player joined.
  The cause is in the game's own code: one wrong value passed from the
  lobby's script broke that script for good. Redcoatz patches it while the
  game runs.
* **See the map and your spawn from the lobby.** Layout, relief, movement
  speed and both deployment zones for the map the host has chosen, with
  your own zone marked. The game's lobby loses track of positions when
  people leave and rejoin; Redcoatz reads the seat you are actually in.

  ![The map cycling through its plain, relief and speed views with both deployment zones](docs/map-views.gif)

* **Know who you are up against.** Every player's rating and record before a
  shot is fired, and how often they stay to the end of a battle.

  ![The panel: two alliances, ratings, records, finish rate, the host lamp and a cheater skull](docs/panel.png)

* **Spot cheaters before the game starts.** A confirmed cheater carries a
  skull in the panel, so you can leave the lobby instead of losing an hour to
  a rigged battle.
* **Watch old replays through Redcoatz minimap reconstructions.**

  ![A 4v4 at Waterloo replayed on its minimap](docs/battle-replay.gif)

* **The Order of Merit.** A ladder of every officer's standing, drawn from the
  ratings after each logged battle.

  ![The top ten of the Order of Merit on 30 October 2026](docs/order-of-merit.png)

## What Redcoatz.exe does

The part that runs on your computer is `Redcoatz.exe`, and this repository
is its complete source.

In the order things happen:

* **Signs you in through Steam.** Steam's own login page proves which account
  is reporting. Redcoatz never sees your Steam password.
* **Uploads the replays you already have, once.** On the first run it sends
  the battles already in your replay folder, so your history counts from the
  start. Each file is hashed, so nothing is ever sent twice.
* **Repairs the four crashes.** Two by editing files in the game install, two
  by patching the running game in memory. Details below.
* **Shows the lobby and the map.** While you sit in a multiplayer lobby, a
  small panel lists everyone in it and names the map; a click opens the
  deployment-zone picture with your own zone marked.
* **Looks up everyone's record.** The lobby's names are sent to the server,
  which answers with each player's rating, won-lost record and finish rate.
* **Reports the battle while it runs.** When a battle starts it sends the
  lobby snapshot, then a heartbeat every five minutes, then how it ended. A
  battle whose heartbeats simply stop is one that died for everyone.
* **Uploads your replay.** When a battle ends, the replay file the game saved
  is sent to the server, which works out the result and rates it.

Redcoatz is unofficial and fan-made. It is not affiliated with or
endorsed by Creative Assembly, Sega, the Lordz Modding Collective, Valve or
Steam. Napoleon: Total War and Total War are trademarks of Sega and Creative
Assembly. NTW3 is a modification created by the Lordz Modding Collective.

## What it touches on your computer

This section is written for the reader who wants to know exactly what the
program does before running it. Every item here can be checked against the
module named.

### The game's memory

Redcoatz finds the `Napoleon.exe` process and opens it with read-only
rights (`PROCESS_QUERY_INFORMATION | PROCESS_VM_READ`). It reads the lobby's
seat list (names, Steam IDs, the raw seat records), the lobby browser's
entries, the map line, which screen the game is showing, and the end-of-battle
results table. During a battle it also reads the game's battle clock (a
step counter, about ten a second) and asks Windows how much memory the game
process holds. It never writes to the game's memory through these readers.
Modules: `lobby_memory.py`, `roster.py`, `live_seats.py`, `results.py`,
`gamestats.py`, `ladder_overlay.py`.

Since 0.8.4 the client does not interpret the seat records or the browser
entries. It cuts the bytes and sends them to the ladder server (`POST
/v1/lobby`), which decodes which alliance and deployment box each seat is in
and which map the host chose, in whatever language the host's game runs. The
client finds the bytes; the server says what they mean. That keeps the
decoding adjustable without a new client build, and the only thing to audit
here is what is sent, which the table below lists.

There are two deliberate exceptions, both applied while the game is at the
menu or in a lobby. Nothing is written to disk, the game's program file is
untouched, and each patch is gone when the game exits. They are applied
automatically each launch and are named in the terms you accept on first run.

* `artilleryfix.py` patches a crash in large battles: the game scans up to
  100 targets for a gun and writes past the end of that buffer when there
  are more. Redcoatz allocates one 4 KB block in the game process and
  redirects nine short code sites to a check that skips the overflowing
  write.
* `luahelperfix.py` patches the lobby crash. When an interface script hands
  a game function a value of the wrong type, the game logs the error and
  then marks that script's link to the game as failed, for good: from then
  on every game function the script calls answers with nothing, and the next
  time the game calls into the script, its arguments are gone too. In the
  lobby that call is the one for a player joining, and the game crashes.
  Redcoatz replaces the five 4-byte instructions that set the mark with
  NOPs. The error is still logged and the wrong value is still not used.

### The game's files

Three files inside the game install can be changed. Each change is
reversible, keeps a backup, and is identified by hash before anything is
written.

| What | Module | Change | Backup | Asked? |
|---|---|---|---|---|
| `data/NTW3/Version94/Graphics/variants94b.pack` | `fix23e.py` | Four texture paths in each of six unit entries, 1,344 bytes rewritten in place, file size unchanged. Fixes the "23e flag bearer" battle crash. | `redcoatz_backup/` beside the file | Yes, a dialog every time it is needed |
| `mss32.dll` (the sound library) | `fixmiles.py` | Three bytes, fixing a crash when a sound ends at the wrong moment. | `redcoatz_backup/` in the game folder | Yes, same dialog |
| `data/ui/frontend ui/mp_battle3.main_panel.luac` and `mp_battle3.main_panel.redcoatz-original` beside it | `armyhook.py` | A loose Lua file of ours that the game reads in place of the lobby script in NTW3's pack, and a copy of that script taken from your own `ui.9601.pack`. Ours runs NTW3's script unchanged, then lets the panel's Armies menu read the army in the lobby and fill it from a list of unit names, through two text files in `%APPDATA%\ntw3ladder` (`army_cmd.txt`, `army_out.txt`). Each unit is added through the lobby's own `AddUnit`, the way a click on its card adds it, so the lobby's limits on gold, numbers and kinds apply. The lobby shows only a draw of an army list at a time (four corps of a large list and a handful of its generals), which NTW3 makes from the PC's date and hour. Since 0.8.9, before a load the script looks for a date and hour whose draw shows the army's cards, and has NTW3's three draw functions (`ToWFarmycorps`, `ToWFgenerals` and `ACgenerals` of `ui/ntw3ac.luac`) read that date and hour for that army list: `os.date` answers with it for the length of each of those calls and is put back. Windows' clock is not changed and no other script is shown another time. Only a unit with a card on screen is added, so an army that no draw offers whole loads in part. A new lobby, or the player's change to another army list, goes back to the PC's clock. Only installed on the NTW3 it was tried on (9.6 / 9.6.1); taken out again on any other. | A lobby script there that is not ours is left alone and nothing is installed. `--no-army-hook` removes both files | Covered by the first-run terms, applied each launch |
| `data/ui/battle ui/mp_postbattle_scripts/button_rematch.luac` | `postbattle_hook.py` | A loose Lua file that shadows the one in the game's pack. On the post-battle screen it writes the results table to `%APPDATA%\ntw3ladder\postbattle.json` and saves the replay. | Any foreign file found there is kept as `.redcoatz-backup` | Covered by the first-run terms, applied each launch |

The two repairs are required: Redcoatz does not run on an install without
them, and if you decline it closes without changing anything. Steam's "Verify
integrity of game files" undoes all of the above.

Redcoatz also sets two lines in the game's own
`%APPDATA%\The Creative Assembly\Napoleon\scripts\preferences.script.txt`
(`gameprefs.py`): it turns off the game's network sync logging, which fills
the disk in long battles, after copying the file once to a `.redcoatz-backup`
beside it. A settings dialog behind the panel's gear button lets you change
this.

`Napoleon.exe` is never modified. Version 0.6.7 shipped an on-disk patch for
the artillery crash, which turned out to hide public lobbies from patched
games; 0.6.8 withdrew it. `fixbuffer.py` remains only so Redcoatz can
recognise such an exe and put the stock one back from its backup.

### Your own files

* **Replays.** `%APPDATA%\The Creative Assembly\Napoleon\replays` is listed
  for new `.replay` files, which are hashed and uploaded. Nothing else from
  that folder or any other is uploaded. (`uploader.py`)
* **Desync log.** When a battle desynchronises the game writes
  `logs\mp_battle_desync.txt`. Redcoatz sends it so the ladder knows the
  battle collapsed. (`desync.py`)
* **Steam.** The registry keys naming the Steam folder are read, and
  `config\loginusers.vdf` is read for your account name and Steam ID. Nothing
  else from Steam is read, and nothing is written. (`gamelaunch.py`,
  `uploader.py`)
* **ChatValentin.** The mod's own chat tool writes the lobby to a few text
  files under `data\NTW3\ChatValentin`; Redcoatz reads them for your display
  name. (`lobby.py`)
* **Its own state.** `%APPDATA%\ntw3ladder` holds the sign-in key, the list
  of uploaded replays, consent, settings and a log. Delete the folder to
  reset. (`steamauth.py`, `consent.py`, `gameprefs.py`)

### The network

Everything goes to one host, `redcoatz.com`, over HTTPS. Each request names
the program version in its User-Agent.

| Sent | Endpoint | Module |
|---|---|---|
| Replay file, your name and Steam ID | `POST /v1/replays` | `uploader.py` |
| Lobby snapshot when a battle starts: map, host, each seat's name, Steam ID, alliance, box and army, as the server decoded them from the reading below | `POST /v1/gameStart` | `ladder_overlay.py` |
| End-of-battle report: the same snapshot plus how it ended, the game's verdict and results table | `POST /v1/gameStart` with a `kind` | `ladder_overlay.py` |
| During a battle, when the game stops counting a player: the same snapshot with kind `player_left` and a `left` list (name, Steam ID, how long ago). The list rides on the later reports of that battle too | `POST /v1/gameStart` | `ladder_overlay.py`, `peers.py` |
| On every battle report: how far the game's own battle clock has run (`tick`) and how much memory the game process holds (`mem_mb`), so the server can tell how fast a battle ran | `POST /v1/gameStart` | `ladder_overlay.py`, `gamestats.py` |
| Notice that the game closed | `POST /v1/gameClosed` | `ladder_overlay.py` |
| An army you save from the Armies menu: its army list, unit names and the name you give it. The menu also asks for your saved armies, the shared ones and the list's ready-made builds | `POST` and `GET /v1/armies` | `armies.py` |
| Desync log | `POST /v1/desyncs` | `desync.py` |
| Steam ID and terms version accepted | `POST /v1/consent` | `consent.py` |
| Which of the three fixes are applied | `POST /v1/clientStatus` | `clientstatus.py` |
| Steam sign-in: the browser is sent to `/auth/steam`, Steam redirects back to a listener on `127.0.0.1` with a key | `/auth/steam`, `/v1/whoami`, `/v1/signout` | `steamauth.py` |
| The lobby as read: each seat record's 96 bytes with the name and army its pointers led to, the bytes around each lobby-browser entry (about 1.3 KB each), the map line the lobby draws and the Info line's map names. Sent when it changes. The server decodes who sits where and which map it is, and answers with the ratings the panel shows and, since 0.8.11, each side's chance of winning and what a win or a loss would do to each player's rating, which the panel shows between the two sides | `POST /v1/lobby` | `ladder_overlay.py` |
| The global ladder, before the first lobby reading | `GET /v1/rankings` | `ladder_overlay.py` |
| Fetched: map pictures, version check, ban check | `GET /v1/maps/...`, `/v1/client`, `/v1/banned` | `ladder_overlay.py`, `update.py` |
| Fetched for the NTW3 installer, when you open it: the install list with every file's size and checksums. (The look at every start, which compares the sizes of your NTW3 files with the list, uses the copy built into the program and needs no network) | `raw.githubusercontent.com/RedcoatzDev/Redcoatz-client/main/install_manifest.json` | `ntw3setup.py`, `setup_screen.py` |
| Downloaded and run by the NTW3 installer, only after you click Install and agree (or, for the 9.6.1 tool alone, after you answer Yes to the 9.6.1 question at start-up): the official NTW3 9.4, 9.5 and 9.6 installers and the 9.6.1 tool, each checked against the list above first | the `base` address in `install_manifest.json` (a Cloudflare R2 bucket) | `ntw3setup.py` |
| Fetched from GitHub, only after you agree: the latest release of this repository and its `Redcoatz.exe` | `api.github.com/repos/RedcoatzDev/Redcoatz-client/releases/latest`, the release's download | `selfupdate.py` |

Updates are never automatic. When a newer version exists the panel offers it;
on a click the new exe is downloaded next to the old one, its size and
SHA-256 are checked against the published values, and only then is it swapped
in and restarted (`selfupdate.py`).

## Layout

| File | Role |
|---|---|
| `ntw3ladder.py` | Entry point: update check, sign-in, terms, repairs, then the panel and the game |
| `ladder_overlay.py` | The panel, the lobby and battle watchers, the reports to the server |
| `lobby_memory.py`, `roster.py`, `live_seats.py`, `results.py`, `gamestats.py` | Read-only readers of the game's memory |
| `uploader.py`, `firstsync.py`, `desync.py` | Replay watching and upload |
| `steamauth.py`, `consent.py`, `update.py`, `selfupdate.py` | Sign-in, terms, version checks, updating |
| `fix23e.py`, `fixmiles.py`, `artilleryfix.py`, `luahelperfix.py`, `fixbuffer.py` | The crash repairs |
| `postbattle_hook.py`, `gamefiles/button_rematch.luac` | The post-battle Lua hook |
| `armyhook.py`, `gamefiles/mp_battle3.main_panel.luac`, `armies.py` | The Armies menu: the lobby script, installing it, and talking to it |
| `gamelaunch.py`, `gameprefs.py`, `lobby.py` | Finding the game, its settings, its chat files |
| `nettrust.py`, `singleton.py`, `clientstatus.py`, `version.py` | Small utilities |
| `build.py` | Builds the exe |

## Verifying a download

**1. Does this source build the `Redcoatz.exe` on the website?** Two ways to
know. Build it yourself: the build is deterministic, so the same source with
the same toolchain gives the same bytes. On the release's tag, with the
Python version recorded in `https://redcoatz.com/client-version.json`, run

    python build.py --verify <built date>

and it installs its pinned PyInstaller into a venv of its own, builds, and
prints the SHA-256 of what it built. Or rely on GitHub: the workflow
in `.github/workflows/verify.yml` does the same build on GitHub's own
Windows machines for every release, attaches its exe to the
release, and compares its hash with the one the website
serves. The result is under the Actions tab, with both hashes in the job
summary. The exe on the release page depends on nothing but this source and
GitHub's runner, so it is also a place to download from.

**2. Where do updates come from?** Only from this repository's releases.
When you click to update, the program asks first, naming the version and
this repository. It then downloads the `Redcoatz.exe` attached to the
latest release, and only if GitHub's own build uploaded it
(`github-actions[bot]`): an exe attached to a release by hand is refused.
The download is checked against the SHA-256 GitHub publishes for that file
before it runs. Nothing is fetched from redcoatz.com for an update, so a
takeover of the website or the ladder server cannot push code to your
machine.

**3. Is the file you downloaded the one the website serves?** The website
publishes the SHA-256 of the current exe in `client-version.json`, the
same value the GitHub release shows. To check a file yourself, open a
Command Prompt in the folder you saved it to and run

    certutil -hashfile Redcoatz.exe SHA256

or give the full path, for example
`certutil -hashfile "%USERPROFILE%\Downloads\Redcoatz.exe" SHA256`.

## Licence

MIT. See `LICENSE`.
