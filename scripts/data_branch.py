#!/usr/bin/env python3
"""Move pipeline state between data/ and the `woogles-data` branch.

    python3 scripts/data_branch.py pull          # branch -> data/
    python3 scripts/data_branch.py push          # data/ -> branch, everything
    python3 scripts/data_branch.py push --only last-report-sent.txt

On the branch each analyzed game is its own file, data/games/<game_id>.json, and
the snapshot is an index of game ids. As two whole-archive files they passed
GitHub's 100 MB limit in December 2026: every push was rejected, the sent marker
was lost with it, and the daily email went out on every run. One file per game
also means a push carries only the games that changed.

Locally nothing is split: `pull` rebuilds data/analysis-cache.json and
data/woogles-snapshot.json in the shape every script reads.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

BRANCH = "woogles-data"
CACHE = "analysis-cache.json"
SNAPSHOT = "woogles-snapshot.json"
INDEX = "woogles-snapshot-index.json"
GAMES = "games"
# Which games the last pull brought down, so push can tell a game this run
# dropped from the cache apart from one another run has since added.
PULLED = "pulled-games.json"
# Copied as they are. Missing locally means leave the branch's copy alone.
PLAIN = ("rate-limited-until.txt", "failed-analysis.json", "analyzed-fingerprints.json",
         "league-collections.json", "league-bingo-cache.json", "last-report-sent.txt",
         "curley-enrich-marker.txt", "curley-enrich-terminal.txt")
# What the hourly snapshot job may write. The rest belongs to the report job, and
# that run's copies can be older than the report job's latest push.
QUOTA = ("rate-limited-until.txt", "failed-analysis.json", "analyzed-fingerprints.json")
REPORT_ONLY = ("last-report-sent.txt", "curley-enrich-marker.txt", "curley-enrich-terminal.txt")
MAX_FILE_BYTES = 50_000_000  # GitHub warns at 50 MB and rejects at 100 MB
PUSH_ATTEMPTS = 5


def git(*args, cwd=None, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, text=True,
                          stdout=subprocess.PIPE).stdout.strip()


def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, sort_keys=True)


def split(data, dest, with_snapshot=True):
    """Write data/'s cache and snapshot into `dest` in the branch's layout."""
    cache = read_json(os.path.join(data, CACHE), {})
    snapshot = read_json(os.path.join(data, SNAPSHOT)) if with_snapshot else None
    # Games this run dropped (their analysis is gone from Woogles). An empty
    # cache means it never loaded, not that every game went away.
    drop = read_json(os.path.join(data, PULLED), []) if cache and with_snapshot else []
    games = dict(cache)
    if snapshot is not None:
        index = dict(snapshot, collections=[])
        for col in snapshot.get("collections") or []:
            entries = []
            for g in col["games"]:
                games[g["meta"]["game_id"]] = {"analysis": g["analysis"], "history": g["history"]}
                entries.append({k: v for k, v in g.items() if k not in ("analysis", "history")})
            index["collections"].append(dict(col, games=entries))
        write_json(os.path.join(dest, INDEX), index)
    for gid, entry in games.items():
        write_json(os.path.join(dest, GAMES, f"{gid}.json"), entry)
    for gid in set(drop) - set(games):
        path = os.path.join(dest, GAMES, f"{gid}.json")
        if os.path.exists(path):
            os.remove(path)
    for old in (CACHE, SNAPSHOT):  # the pre-split layout
        if games and os.path.exists(os.path.join(dest, old)):
            os.remove(os.path.join(dest, old))


def join(src, data):
    """Rebuild data/'s cache and snapshot from the branch's layout in `src`."""
    os.makedirs(data, exist_ok=True)
    folder = os.path.join(src, GAMES)
    if not os.path.isdir(folder):  # pre-split layout
        for name in (CACHE, SNAPSHOT):
            if os.path.exists(os.path.join(src, name)):
                shutil.copyfile(os.path.join(src, name), os.path.join(data, name))
        write_json(os.path.join(data, PULLED), sorted(read_json(os.path.join(data, CACHE), {})))
        return
    cache = {name[:-5]: read_json(os.path.join(folder, name))
             for name in sorted(os.listdir(folder)) if name.endswith(".json")}
    write_json(os.path.join(data, CACHE), cache)
    write_json(os.path.join(data, PULLED), sorted(cache))
    index = read_json(os.path.join(src, INDEX))
    if index is not None:
        whole = []
        for col in index["collections"]:
            missing = [g for g in col["games"] if g["meta"]["game_id"] not in cache]
            if missing:  # dropped by another run since; the next fetch restores it
                print(f"data branch: {col['title']} left out of the snapshot, "
                      f"{len(missing)} game(s) missing", file=sys.stderr)
                continue
            col["games"] = [dict(g, **cache[g["meta"]["game_id"]]) for g in col["games"]]
            whole.append(col)
        index["collections"] = whole
        with open(os.path.join(data, SNAPSHOT), "w") as f:
            json.dump(index, f)


def fetch(repo):
    # Actions checks out a shallow clone; don't drag the branch's history into it.
    shallow = git("rev-parse", "--is-shallow-repository", cwd=repo) == "true"
    git("fetch", "-q", *(["--depth=1"] if shallow else []), "origin",
        f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}", cwd=repo)


class BranchTree:
    """A throwaway worktree of the branch, so the caller's checkout never moves."""

    def __init__(self, repo):
        self.repo = repo

    def __enter__(self):
        fetch(self.repo)
        self.root = tempfile.mkdtemp(prefix="woogles-data-")
        self.path = os.path.join(self.root, "tree")
        git("worktree", "add", "-q", "--detach", self.path, f"origin/{BRANCH}", cwd=self.repo)
        return self

    def __exit__(self, *exc):
        git("worktree", "remove", "--force", self.path, cwd=self.repo, check=False)
        shutil.rmtree(self.root, ignore_errors=True)

    def reset(self):
        fetch(self.repo)
        git("reset", "-q", "--hard", f"origin/{BRANCH}", cwd=self.path)
        git("clean", "-fdxq", cwd=self.path)


def pull(repo, data):
    with BranchTree(repo) as tree:
        src = os.path.join(tree.path, "data")
        join(src, data)
        for name in PLAIN:
            if os.path.exists(os.path.join(src, name)):
                shutil.copyfile(os.path.join(src, name), os.path.join(data, name))


def push(repo, data, message, only=None, one_off=False, quota_only=False):
    """Publish data/ and return whether anything changed.

    A one-off run's snapshot and sent marker describe someone else's report, so
    they stay off the branch; its quota state and analyses are still kept.
    """
    names = only or (QUOTA if quota_only else
                     [n for n in PLAIN if not (one_off and n in REPORT_ONLY)])
    with BranchTree(repo) as tree:
        dest = os.path.join(tree.path, "data")
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            if only is None:
                split(data, dest, with_snapshot=not one_off)
            for name in names:
                if os.path.exists(os.path.join(data, name)):
                    os.makedirs(dest, exist_ok=True)
                    shutil.copyfile(os.path.join(data, name), os.path.join(dest, name))
            for folder, _, files in os.walk(dest):
                for name in files:
                    path = os.path.join(folder, name)
                    if os.path.getsize(path) > MAX_FILE_BYTES and not (
                            name in (CACHE, SNAPSHOT) and only is not None):
                        raise SystemExit(f"{path} is over {MAX_FILE_BYTES} bytes; split it "
                                         "before GitHub starts rejecting the push")
            git("add", "-A", "-f", "data", cwd=tree.path)
            if not git("status", "--porcelain", cwd=tree.path):
                print("data branch: nothing changed")
                return False
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            git("commit", "-q", "-m", f"{message} ({stamp})", cwd=tree.path)
            try:
                git("push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree.path)
                print("data branch: pushed")
                return True
            except subprocess.CalledProcessError:
                if attempt == PUSH_ATTEMPTS:
                    raise
                time.sleep(attempt * 2)
                tree.reset()  # another run pushed first: reapply on top of it


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("pull")
    p = sub.add_parser("push")
    p.add_argument("--message", default="Update pipeline state")
    p.add_argument("--only", nargs="+", choices=PLAIN, metavar="FILE")
    p.add_argument("--one-off", action="store_true")
    p.add_argument("--quota-only", action="store_true",
                   help="games, snapshot and quota state, not the report job's files")
    args = ap.parse_args()
    repo = git("rev-parse", "--show-toplevel")
    data = os.path.join(repo, "data")
    if args.command == "pull":
        pull(repo, data)
    else:
        push(repo, data, args.message, only=args.only, one_off=args.one_off,
             quota_only=args.quota_only)


if __name__ == "__main__":
    sys.exit(main())
