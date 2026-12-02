#!/usr/bin/env python3
"""Follow a live-annotated Woogles game and re-run MAGPIE on every new move.

Polls GetCGP (works on unfinished annotated games, unlike GetGCG) and, each
time the position changes, restarts MAGPIE on it with `gs` (generate +
simulate) for the rack on turn. If the annotator has not entered the rack on
turn, it just shows the board.

    python3 scripts/live_sim.py <woogles game id or URL> [--tlim 60] [--poll 5]
    python3 scripts/live_sim.py --follow [--player Curley]

--follow tracks the newest unfinished game annotated by --creator (default:
Qui-Gon_Jinn, who uploads one game per round) and switches to each new round's
game as soon as it is created. --player keeps only games whose player names
contain that text. --collection <uuid> adds each newly followed game to that
collection as the next "Rd N" (Summit Cup 2026: 994f2757-debe-4c83-b16f-14be15cabd9a).

Ctrl-C to quit. While a sim runs you can't type to MAGPIE; it prints its
results when -tlim expires.
"""
import argparse
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import woogles_http as fw  # noqa: E402

MAGPIE_DIR = os.path.expanduser("~/projects/magpie")
MAGPIE_BIN = os.path.join(MAGPIE_DIR, "bin", "magpie")


def game_id(arg):
    return arg.rstrip("/").split("/")[-1]


def fetch_cgp(gid):
    return fw.post("omgwords_service.GameEventService/GetCGP", {"game_id": gid})["cgp"]


# Qui-Gon_Jinn's user id (GetGamesForEditor wants the id, not the username).
DEFAULT_CREATOR = "bZSsZkFBzqKPK8jDdwBexr"


def newest_live_game(creator, player):
    """(game_id, 'A vs B') of the creator's newest unfinished annotated game, or None."""
    r = fw.post("omgwords_service.GameEventService/GetGamesForEditor",
                {"user_id": creator, "limit": 20, "offset": 0, "unfinished": True})
    games = sorted(r.get("games", []), key=lambda g: g["created_at"], reverse=True)
    for g in games:
        names = " vs ".join(p.get("full_name") or p.get("nickname", "") for p in g["players_info"])
        if not player or player.lower() in names.lower():
            return g["game_id"], names
    return None


def add_to_collection(uuid, gid, names):
    """Append the game to the collection as the next round, unless it is already there."""
    C = "collections_service.CollectionsService/"
    games = fw.post(C + "GetCollection", {"collection_uuid": uuid})["collection"].get("games") or []
    if any(g["game_id"] == gid for g in games):
        return
    title = f"Rd {len(games) + 1}: {names}"
    fw.post(C + "AddGameToCollection", {"collection_uuid": uuid, "game_id": gid,
                                         "chapter_title": title, "is_annotated": True})
    print(f"[live_sim] added to collection as {title!r}", flush=True)


def to_magpie(cgp, default_lex):
    """'<board> <racks> <scores> <zeros> lex X; ld y;' -> magpie cgp line, rack on turn."""
    parts = cgp.split()
    board, racks, scores, zeros = parts[:4]
    m = re.search(r"\blex (\S+?);", cgp)
    lex = m.group(1) if m else default_lex
    on_turn = racks.split("/")[0]
    return f"cgp {board} {racks} {scores} {zeros} -lex {lex}", on_turn


def start_magpie(cgp_cmd, rack, args):
    cmds = [cgp_cmd, "s"]
    if rack:
        cmds.append(f"gs -tlim {args.tlim} -threads {args.threads} -plies {args.plies}")
    else:
        print(">>> No rack on turn entered yet - showing board only.", flush=True)
    script = "\n".join(cmds) + "\n"
    p = subprocess.Popen([MAGPIE_BIN], cwd=MAGPIE_DIR,
                         stdin=subprocess.PIPE, text=True)
    p.stdin.write(script)
    p.stdin.flush()  # keep stdin open: closing it would make magpie quit mid-sim
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game", nargs="?")
    ap.add_argument("--follow", action="store_true", help="follow the creator's newest live game")
    ap.add_argument("--creator", default=DEFAULT_CREATOR, help="annotator user id for --follow")
    ap.add_argument("--player", help="with --follow: only games whose player names contain this")
    ap.add_argument("--collection", help="with --follow: add each new game to this collection uuid")
    ap.add_argument("--discover", type=float, default=30, help="seconds between new-game checks")
    ap.add_argument("--tlim", type=int, default=60, help="sim seconds per position")
    ap.add_argument("--poll", type=float, default=5, help="seconds between checks")
    ap.add_argument("--plies", type=int, default=2)
    ap.add_argument("--threads", type=int, default=os.cpu_count())
    ap.add_argument("--lex", default="CSW24", help="fallback if the CGP names none")
    args = ap.parse_args()
    if not args.game and not args.follow:
        ap.error("give a game id/URL or --follow")
    gid = game_id(args.game) if args.game else None

    last, proc, next_discover = None, None, 0
    try:
        while True:
            if args.follow and time.time() >= next_discover:
                next_discover = time.time() + args.discover
                try:
                    found = newest_live_game(args.creator, args.player)
                except Exception as e:
                    print(f"[live_sim] game list failed: {e}", flush=True)
                    found = None
                if found and found[0] != gid:
                    gid, last = found[0], None
                    print(f"\n[live_sim] following {found[1]}  https://woogles.io/anno/{gid}",
                          flush=True)
                    if args.collection:
                        try:
                            add_to_collection(args.collection, gid, found[1])
                        except Exception as e:
                            print(f"[live_sim] collection add failed: {e}", flush=True)
            if not gid:
                print("[live_sim] no live game yet, waiting...", flush=True)
                time.sleep(args.discover)
                continue
            try:
                cgp = fetch_cgp(gid)
            except Exception as e:  # network blip: keep the current sim running
                print(f"[live_sim] fetch failed: {e}", flush=True)
                time.sleep(args.poll)
                continue
            if cgp != last:
                last = cgp
                if proc:
                    proc.kill()
                    proc.wait()
                cmd, rack = to_magpie(cgp, args.lex)
                print("\n" + "=" * 70 + f"\n[live_sim] {time.strftime('%H:%M:%S')} "
                      f"new position, rack on turn: {rack or '(unknown)'}\n" + "=" * 70,
                      flush=True)
                proc = start_magpie(cmd, rack, args)
            time.sleep(args.poll)
    except KeyboardInterrupt:
        pass
    finally:
        if proc:
            proc.kill()


if __name__ == "__main__":
    main()
