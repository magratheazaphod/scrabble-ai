---
name: live-commentary
description: Run MAGPIE live alongside a Woogles broadcast while Jesse commentates - follow the annotator's live game, auto-run rgs (or peg at 1-3 in the bag) on every turn in a Terminal window, and keep a collection of the event's annotated games. Use whenever Jesse is commentating or watching a live event on woogles.io/broadcasts/<slug>, asks to "get the next game going", or wants live sims of a game someone else is annotating.
---

# Live commentary with MAGPIE

Everything is in `scripts/live_sim.py`; this skill is how to drive it.

## Setup (once per machine)

- MAGPIE: `~/projects/magpie`, built with `./setup.sh` (clone of
  `github.com/jvc56/MAGPIE`; downloads its lexicon data). The script runs
  `~/projects/magpie/bin/magpie`. Check it exists before an event.

## Before the event

1. **Broadcast slug**: the last part of `woogles.io/broadcasts/<slug>`.
2. **Annotator**: the Woogles user entering the games (Summit Cup 2026:
   `Qui-Gon_Jinn`, i.e. Flint from Thailand, the default). Their games are the
   source of truth; the broadcast supplies round numbers and full names. Ask
   Jesse if unsure.
3. **Collection** (if Jesse wants one): create it on his profile, public, named
   after the event. Pass its uuid as `--collection`; the script adds every one
   of the annotator's games since the broadcast opened, titled
   `Rd N: Surname, First vs Surname, First`, in round order.

## Launch

Open it in its own Terminal window so Jesse can watch it:

```bash
osascript -e 'tell application "Terminal"
activate
do script "cd ~/projects/scrabble-ai && set -a && . ./.env && set +a && python3 scripts/live_sim.py --broadcast <slug> --annotator <username> --collection <uuid>"
end tell'
```

Then read the window (`osascript -e 'tell application "Terminal" to get history
of front window'`) and confirm a `[live_sim] following Rd N: ...` line. A
single game without a broadcast: `live_sim.py <game id or URL>`.

**"Get the next game going"**: usually nothing to do - the watcher switches to
the annotator's newest live game by itself within `--discover` (2 min). Check
the window's last `following` line against the broadcast before restarting
anything. Restart only after a code change, and `pkill -f scripts/live_sim.py`
first so only one copy runs.

## What it does each turn

- Rack on turn fully entered -> `rgs <rack>` (60 s, `--tlim`).
- 1-3 tiles in the bag -> `peg` instead of a sim.
- Rack on turn not yet entered -> re-sims the move just played from the rack it
  was played from, so Jesse can judge it. Annotators like Flint enter the rack
  with the move, so between turns Woogles shows only the carried-over leave
  (e.g. `DZ`); a short rack while the bag has tiles is never simmed.
- Bag empty: plain sim (no endgame solve yet).

## Load on Woogles - keep it polite

Defaults: position every 10 s (`--poll`), broadcast + game list every 2 min
(`--discover`), collection read only when the annotator's games change. About
0.15 req/s, all through `woogles_http.py`. Don't lower these, and never leave
copies running: before finishing, `ps aux | grep live_sim` and make sure only
the window Jesse is using is left.

## Traps already hit

- **Background test runs need `kill`, not `kill -INT`** - a background process
  ignores SIGINT; two stray copies once polled all night. The script exits
  cleanly on SIGTERM/SIGHUP.
- **The broadcast's `current_round` lags** the round being played; the script
  reads one round past it.
- **The broadcast can hold stale claims by others** (the broadcast creator's
  test claim of a Round 1 game); only the annotator's games count.
- **`GetGamesForEditor` returns finished OR unfinished games**, never both.
- **`GetGCG` refuses unfinished games**; positions come from `GetCGP`.
- **Annotated players' ids are `internal-<nickname>`** - needed if you ever
  drive a scratch game with `SendGameEvent` for testing. Make it private and
  `DeleteAnnotatedGame` it afterwards (unfinished games are deletable).
- Load `.env` in the same shell command that runs the script, or every call 401s.
