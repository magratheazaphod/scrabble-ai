#!/usr/bin/env python3
"""Follow a live-annotated Woogles game and re-run MAGPIE on every new move.

Polls GetCGP (works on unfinished annotated games, unlike GetGCG) and, each
time the position changes, restarts MAGPIE on it with `gs` (generate +
simulate) for the rack on turn. If the annotator has not entered the rack on
turn, it just shows the board.

    python3 scripts/live_sim.py <woogles game id or URL> [--tlim 60] [--poll 5]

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
    ap.add_argument("game")
    ap.add_argument("--tlim", type=int, default=60, help="sim seconds per position")
    ap.add_argument("--poll", type=float, default=5, help="seconds between checks")
    ap.add_argument("--plies", type=int, default=2)
    ap.add_argument("--threads", type=int, default=os.cpu_count())
    ap.add_argument("--lex", default="CSW24", help="fallback if the CGP names none")
    args = ap.parse_args()
    gid = game_id(args.game)

    last, proc = None, None
    try:
        while True:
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
