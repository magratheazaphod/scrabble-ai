#!/usr/bin/env python3
"""Follow a live-annotated Woogles game and re-run MAGPIE on every new move.

Polls GetCGP (works on unfinished annotated games, unlike GetGCG) and, each
time the position changes, restarts MAGPIE on it with `gs` (generate +
simulate) for the rack on turn. If the rack on turn is not entered yet, it
instead re-simulates the last tile play from the rack it was played from, so
the played move can be judged against the alternatives.

    python3 scripts/live_sim.py <woogles game id or URL> [--tlim 60] [--poll 5]
    python3 scripts/live_sim.py --broadcast sum [--player Sokol] [--collection <uuid>]

--broadcast follows the game --annotator (default Qui-Gon_Jinn) is annotating
for a Woogles broadcast, and switches to their next one as soon as it is created. --collection keeps every
claimed game of the broadcast in that collection, titled "Rd N: A vs B" in round
order (Summit Cup 2026: 994f2757-debe-4c83-b16f-14be15cabd9a).

Ctrl-C to quit. While a sim runs you can't type to MAGPIE; it prints its
results when -tlim expires.
"""
import argparse
import base64
import os
import re
import signal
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


B = "broadcast_service.BroadcastService/"
C = "collections_service.CollectionsService/"
E = "omgwords_service.GameEventService/"
# Known annotators: username -> user id (GetGamesForEditor wants the id).
KNOWN_ANNOTATORS = {"Qui-Gon_Jinn": "bZSsZkFBzqKPK8jDdwBexr"}  # Flint, Thailand


def annotator_id(username):
    """User id for an annotator, from the known list or their recent annotated games."""
    if username in KNOWN_ANNOTATORS:
        return KNOWN_ANNOTATORS[username]
    for unfinished in (True, False):
        r = fw.post(E + "GetRecentAnnotatedGames", {"limit": 50, "offset": 0, "unfinished": unfinished})
        for g in r.get("games", []):
            if g.get("creator_username", "").lower() == username.lower():
                return g["creator_id"]
    sys.exit(f"no recent annotated game by {username!r}: pass --annotator-id")


def _tokens(name):
    return {t for t in re.split(r"[,\s]+", name.lower()) if t}


class Broadcast:
    """A Woogles broadcast (woogles.io/broadcasts/<slug>) as seen through one annotator.

    The annotator's own games are the source of truth (the broadcast can hold
    stale claims by others, and its current_round lags the live round). Each
    game gets its round and full names from the broadcast pairing whose two
    players match its players. Rounds whose scores are all final are cached.
    """

    def __init__(self, slug, annotator):
        self.slug, (self.ann_name, self.ann_id) = slug, annotator
        self.rounds = {}  # final round -> pairings
        self.since = fw.post(B + "GetBroadcast", {"slug": slug})["broadcast"]["created_at"]

    def pairings(self):
        cur = fw.post(B + "GetBroadcast", {"slug": self.slug})["broadcast"]["current_round"]
        out = []
        for rnd in range(1, cur + 2):  # +1: current_round lags the round being played
            if rnd not in self.rounds:
                games = fw.post(B + "GetBroadcastGames",
                                {"slug": self.slug, "round": rnd}).get("games", [])
                if games and all(g.get("scores_finalized") for g in games):
                    self.rounds[rnd] = games
                out += games
            else:
                out += self.rounds[rnd]
        return out

    def games(self):
        """[(game, pairing or None)] for the annotator's games since the broadcast opened."""
        # the listing returns finished OR unfinished games, never both
        mine = [g for unfinished in (False, True)
                for g in fw.post(E + "GetGamesForEditor",
                                 {"user_id": self.ann_id, "limit": 50, "offset": 0,
                                  "unfinished": unfinished}).get("games", [])
                if g["created_at"] >= self.since]
        pairs = self.pairings()
        out = []
        for g in mine:
            a, b = (_tokens(p.get("full_name") or p.get("nickname", "")) for p in g["players_info"])
            match = [p for p in pairs
                     if (a & _tokens(p["player1_name"]) and b & _tokens(p["player2_name"]))
                     or (a & _tokens(p["player2_name"]) and b & _tokens(p["player1_name"]))]
            claimed = [p for p in match if p.get("game_uuid") == g["game_id"]]
            # a rematch can pair the same two players twice: prefer the claim, else latest round
            out.append((g, (claimed or sorted(match, key=lambda p: p["round"]))[-1] if match else None))
        return out


def label(g, pairing):
    if pairing:
        return f"Rd {pairing['round']}: {pairing['player1_name']} vs {pairing['player2_name']}"
    return " vs ".join(p.get("full_name") or p.get("nickname", "") for p in g["players_info"])


def live_game(games, player, ann_name):
    live = [(g, p) for g, p in games if not g["finished"]
            and (not player or player.lower() in label(g, p).lower())]
    if not live:
        return None
    g, p = max(live, key=lambda gp: gp[0]["created_at"])
    if not p or p.get("game_uuid") != g["game_id"] or p.get("annotator_username") != ann_name:
        print(f"[live_sim] note: {label(g, p)} is not claimed by {ann_name} on the broadcast",
              flush=True)
    return g, p


def sync_collection(uuid, games):
    """The annotator's broadcast games in the collection, titled 'Rd N: A vs B', in round order.

    Games already in the collection that are not the annotator's are left alone.
    """
    have = {g["game_id"]: g.get("chapter_title")
            for g in fw.post(C + "GetCollection", {"collection_uuid": uuid})["collection"].get("games") or []}
    want = sorted(games, key=lambda gp: (gp[1]["round"] if gp[1] else 999, gp[0]["created_at"]))
    changed = False
    for g, p in want:
        gid, title = g["game_id"], label(g, p)
        if gid not in have:
            fw.post(C + "AddGameToCollection", {"collection_uuid": uuid, "game_id": gid,
                                                 "chapter_title": title, "is_annotated": True})
            print(f"[live_sim] added to collection: {title}", flush=True)
            changed = True
        elif have[gid] != title:
            fw.post(C + "UpdateChapterTitle", {"collection_uuid": uuid, "game_id": gid,
                                                "chapter_title": title})
            changed = True
    ids = [g["game_id"] for g, _ in want]
    ids += [gid for gid in have if gid not in ids]
    if changed or ids != list(have):
        fw.post(C + "ReorderGames", {"collection_uuid": uuid, "game_ids": ids})


def to_magpie(cgp, default_lex):
    """'<board> <racks> <scores> <zeros> lex X; ld y;' -> magpie cgp line, rack on turn."""
    parts = cgp.split()
    board, racks, scores, zeros = parts[:4]
    m = re.search(r"\blex (\S+?);", cgp)
    lex = m.group(1) if m else default_lex
    on_turn = racks.split("/")[0]
    return f"cgp {board} {racks} {scores} {zeros} -lex {lex}", on_turn


def _letters(b64):
    """Machine letters -> text: 1-26 A-Z, 0 blank/played-through, high bit = designated blank."""
    out = ""
    for v in base64.b64decode(b64 or ""):
        out += chr(64 + (v & 0x7F)).lower() if v & 0x80 else ("." if v == 0 else chr(64 + v))
    return out


def _rows(board):
    return [list(re.sub(r"\d+", lambda m: "." * int(m.group()), row)) for row in board.split("/")]


def last_move_position(gid, cgp, default_lex):
    """When the rack on turn is unknown: the position before the last tile play, with the
    rack it was played from. Returns (cgp command, rack, played move, description) or None."""
    doc = fw.post(E + "GetGameDocument", {"game_id": gid})
    doc = doc.get("document", doc)
    events = doc.get("events") or []
    if not events or events[-1].get("type") != "TILE_PLACEMENT_MOVE":
        return None
    ev = events[-1]
    rack = _letters(ev.get("rack_known_before_move") or ev.get("rack"))
    if not rack:
        return None
    board, _, _, _ = cgp.split()[:4]
    rows = _rows(board)
    tiles = _letters(ev["played_tiles"])
    dr, dc = (1, 0) if ev["direction"] == "VERTICAL" else (0, 1)
    for i, t in enumerate(tiles):
        if t != ".":
            rows[ev["row"] + dr * i][ev["column"] + dc * i] = "."
    prev_board = "/".join(re.sub(r"\.+", lambda m: str(len(m.group())), "".join(r)) for r in rows)
    mover = ev["player_index"]
    opp = max((e["cumulative"] for e in events[:-1] if e["player_index"] != mover), default=0)
    mine = ev["cumulative"] - ev["score"]
    m = re.search(r"\blex (\S+?);", cgp)
    lex = m.group(1) if m else default_lex
    cmd = f"cgp {prev_board} {rack}/ {mine}/{opp} 0 -lex {lex}"
    move = f"{ev['position']} {tiles}"
    name = doc["players"][mover].get("real_name") or doc["players"][mover].get("nickname", "")
    desc = f"{name} played {move} ({'/'.join(ev.get('words_formed_friendly') or [])}) for {ev['score']}"
    return cmd, rack, move, desc


def start_magpie(cgp_cmd, rack, args, played=None, bag=None):
    cmds = [cgp_cmd, "s"]
    sim = f"-tlim {args.tlim} -threads {args.threads} -plies {args.plies}"
    if rack and bag is not None and 1 <= bag <= 3:  # pre-endgame: solve, don't sim
        print(f">>> {bag} in the bag - running peg", flush=True)
        cmds.append(f"peg -pegtlim {args.tlim} -threads {args.threads}")
    elif played:  # re-sim the last move from the rack it was played from
        cmds += ["g", f"a {played}", f"sim {sim}"]
    elif rack:
        cmds.append(f"rgs {rack} {sim}")
    else:
        print(">>> No rack known yet - showing board only.", flush=True)
    script = "\n".join(cmds) + "\n"
    p = subprocess.Popen([MAGPIE_BIN], cwd=MAGPIE_DIR,
                         stdin=subprocess.PIPE, text=True)
    p.stdin.write(script)
    p.stdin.flush()  # keep stdin open: closing it would make magpie quit mid-sim
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game", nargs="?")
    ap.add_argument("--broadcast", help="broadcast slug (woogles.io/broadcasts/<slug>): follow its live game")
    ap.add_argument("--annotator", default="Qui-Gon_Jinn",
                    help="with --broadcast: the Woogles username whose games to follow")
    ap.add_argument("--annotator-id", help="their user id, if the username lookup fails")
    ap.add_argument("--player", help="with --broadcast: only games with this player")
    ap.add_argument("--collection", help="with --broadcast: keep every claimed game in this collection uuid")
    ap.add_argument("--discover", type=float, default=120, help="seconds between broadcast checks")
    ap.add_argument("--tlim", type=int, default=60, help="sim seconds per position")
    ap.add_argument("--poll", type=float, default=10, help="seconds between position checks")
    ap.add_argument("--plies", type=int, default=2)
    ap.add_argument("--threads", type=int, default=os.cpu_count())
    ap.add_argument("--lex", default="CSW24", help="fallback if the CGP names none")
    args = ap.parse_args()
    if not args.game and not args.broadcast:
        ap.error("give a game id/URL or --broadcast")
    bc = (Broadcast(args.broadcast, (args.annotator,
                                     args.annotator_id or annotator_id(args.annotator)))
          if args.broadcast else None)
    gid = game_id(args.game) if args.game else None
    # a plain kill (or a closed terminal) stops the sims too, not only Ctrl-C
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)

    last, proc, next_discover, synced = None, None, 0, None
    try:
        while True:
            if bc and time.time() >= next_discover:
                next_discover = time.time() + args.discover
                try:
                    games = bc.games()
                    key = sorted((g["game_id"], p and p["round"]) for g, p in games)
                    if args.collection and key != synced:  # only when his games change
                        sync_collection(args.collection, games)
                        synced = key
                    found = live_game(games, args.player, bc.ann_name)
                except Exception as e:
                    print(f"[live_sim] broadcast read failed: {e}", flush=True)
                    found = None
                if found and found[0]["game_id"] != gid:
                    gid, last = found[0]["game_id"], None
                    print(f"\n[live_sim] following {label(*found)}  https://woogles.io/anno/{gid}",
                          flush=True)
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
                played, what = None, f"rack on turn: {rack}"
                # A short rack while the bag still has tiles is only the leave the
                # annotator carried over, not the real rack: don't sim it.
                on_board = sum(ch.isalpha() for ch in cgp.split()[0])
                bag = 100 - on_board - 14
                if rack and len(rack) < 7 and bag > 0:
                    rack = ""
                if not rack:
                    try:
                        prev = last_move_position(gid, cgp, args.lex)
                    except Exception as e:
                        print(f"[live_sim] game document read failed: {e}", flush=True)
                        prev = None
                    if prev:
                        cmd, rack, played, desc = prev
                        # bag before that move: the tiles it drew came out of it
                        bag = bag + sum(ch != "." for ch in played.split()[1])
                        what = f"rack on turn unknown - re-simming the last move: {desc}, rack {rack}"
                    else:
                        what = "rack on turn unknown"
                print("\n" + "=" * 70 + f"\n[live_sim] {time.strftime('%H:%M:%S')} {what}\n"
                      + "=" * 70, flush=True)
                proc = start_magpie(cmd, rack, args, played, bag)
            time.sleep(args.poll)
    except KeyboardInterrupt:
        pass
    finally:
        if proc:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    main()
