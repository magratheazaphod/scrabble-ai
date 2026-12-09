"""Coach Woogles: Jesse's costliest BestBot mistakes as linkable Woogles positions.

    python3 coach/positions.py [--snapshot PATH] [--out coach/positions.json]

Woogles' /anno/ (uploads) or /game/ (played) ?turn=N opens examine mode on the position *before* turn N (1-based),
which is BestBot's turn_number, so the link lands on the decision itself.
"""
import argparse, importlib.util, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_scripts_module(name):
    """Import a module from scripts/ (coach/ depends on scripts/, never the reverse)."""
    sys.path.insert(0, str(ROOT / "scripts"))  # for that module's own sibling imports
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


is_jesse = _load_scripts_module("tournament_report").is_jesse

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default=str(ROOT / "data" / "woogles-snapshot.json"))
    ap.add_argument("--out", default=str(ROOT / "coach" / "positions.json"))
    a = ap.parse_args()
    snap = json.load(open(a.snapshot))
    out = []
    for coll in snap["collections"]:
        for g in coll["games"]:
            res = (g.get("analysis") or {}).get("result") or {}
            players = (g.get("history") or {}).get("history", {}).get("players", [])
            idx = [i for i, p in enumerate(players) if is_jesse(p)]
            if len(idx) != 1 or not res.get("turns"):
                continue
            gid = g["meta"]["game_id"]
            # Annotated uploads live at /anno/; games played on Woogles at /game/.
            route = "anno" if g["meta"].get("is_annotated") else "game"
            for t in res["turns"]:
                if t.get("player_index") != idx[0] or t.get("mistake_size") in (None, "NO_MISTAKE"):
                    continue
                out.append({
                    "game_id": gid,
                    "url": f"https://woogles.io/{route}/{gid}?turn={t['turn_number']}",
                    "collection": coll["title"],
                    "chapter": g["meta"].get("chapter_title", ""),
                    "turn": t["turn_number"],
                    "rack": t.get("rack", ""),
                    "phase": t.get("phase", ""),
                    "mistake_size": t["mistake_size"],
                    "win_prob_loss": t.get("win_prob_loss", 0),
                    "played": f"{t.get('played_move','')} {t.get('played_score','')}",
                    "best": f"{t.get('optimal_move','')} {t.get('optimal_score','')}",
                    "top": [{"move": m["move_description"], "score": m["score"],
                             "win": m["win_prob"], "mine": m.get("is_played_move", False)}
                            for m in t.get("top_sim_plays") or [] if not m.get("is_ignored")],
                })
    out.sort(key=lambda p: -p["win_prob_loss"])
    json.dump(out, open(a.out, "w"), indent=1)
    print(f"{len(out)} positions -> {a.out}")

if __name__ == "__main__":
    main()
