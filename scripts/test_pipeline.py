#!/usr/bin/env python3
"""Regression tests for the pipeline's state handling. No network, no data/.

    python3 scripts/test_pipeline.py
"""
import json
import os
import subprocess
import tempfile
import unittest

import requests

import data_branch as db
import woogles_league as wl


def game(gid, text="x"):
    return {"analysis": {"found": True, "text": text}, "history": {"history": {"id": gid}}}


def snapshot(*gids):
    return {"collections": [{"uuid": "u", "title": "T", "games": [
        {"meta": {"game_id": g}, "analysis_stale": False, **game(g)} for g in gids]}],
        "pending": [{"title": "P", "done": 1, "total": 2}], "stale_analyses": []}


class DataBranch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.origin = os.path.join(self.tmp.name, "origin.git")
        self.git("init", "-q", "--bare", self.origin)
        seed = self.clone("seed")
        self.git("commit", "-q", "--allow-empty", "-m", "start", cwd=seed)
        self.git("push", "-q", "origin", f"HEAD:refs/heads/{db.BRANCH}", "HEAD:refs/heads/master",
                 cwd=seed)
        self.repo, self.data = self.runner("a")

    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    def clone(self, name):
        path = os.path.join(self.tmp.name, name)
        self.git("clone", "-q", self.origin, path)
        self.git("config", "user.name", "t", cwd=path)
        self.git("config", "user.email", "t@example.com", cwd=path)
        return path

    def runner(self, name):
        repo = self.clone(name)
        return repo, os.path.join(repo, "data")

    def write(self, data, name, value):
        os.makedirs(data, exist_ok=True)
        with open(os.path.join(data, name), "w") as f:
            f.write(value if isinstance(value, str) else json.dumps(value))

    def read(self, data, name):
        with open(os.path.join(data, name)) as f:
            return f.read()

    def fresh(self, name):
        repo, data = self.runner(name)
        db.pull(repo, data)
        return repo, data

    def test_round_trip(self):
        self.write(self.data, db.CACHE, {"g1": game("g1"), "g2": game("g2")})
        self.write(self.data, db.SNAPSHOT, snapshot("g1", "g2"))
        self.write(self.data, "last-report-sent.txt", "2026-12-30")
        self.assertTrue(db.push(self.repo, self.data, "m"))
        _, data = self.fresh("b")
        self.assertEqual(json.loads(self.read(data, db.CACHE)), {"g1": game("g1"), "g2": game("g2")})
        self.assertEqual(json.loads(self.read(data, db.SNAPSHOT)), snapshot("g1", "g2"))
        self.assertEqual(self.read(data, "last-report-sent.txt"), "2026-12-30")
        self.assertFalse(db.push(self.repo, self.data, "m"), "an unchanged push commits nothing")

    def test_reads_and_replaces_the_old_layout(self):
        seed = self.clone("old")
        self.git("checkout", "-q", db.BRANCH, cwd=seed)
        self.write(os.path.join(seed, "data"), db.CACHE, {"g1": game("g1")})
        self.write(os.path.join(seed, "data"), db.SNAPSHOT, snapshot("g1"))
        self.git("add", "-A", cwd=seed)
        self.git("commit", "-q", "-m", "old", cwd=seed)
        self.git("push", "-q", "origin", db.BRANCH, cwd=seed)
        repo, data = self.fresh("b")
        self.assertEqual(json.loads(self.read(data, db.SNAPSHOT)), snapshot("g1"))
        db.push(repo, data, "m")
        with db.BranchTree(repo) as tree:
            self.assertEqual(sorted(os.listdir(os.path.join(tree.path, "data"))),
                             [db.GAMES, db.INDEX])

    def test_sent_marker_survives_a_failed_publish(self):
        self.write(self.data, "last-report-sent.txt", "2026-12-30")
        db.push(self.repo, self.data, "m", only=["last-report-sent.txt"])
        self.write(self.data, "failed-analysis.json", "x" * 100)
        limit, db.MAX_FILE_BYTES = db.MAX_FILE_BYTES, 50
        try:
            with self.assertRaises(SystemExit):
                db.push(self.repo, self.data, "m")
        finally:
            db.MAX_FILE_BYTES = limit
        _, data = self.fresh("b")
        self.assertEqual(self.read(data, "last-report-sent.txt"), "2026-12-30")

    def test_racing_push_keeps_both(self):
        real, raced = db.git, []

        def git(*args, **kw):
            if args[0] == "push" and not raced:
                raced.append(True)
                other, data = self.runner("other")
                self.write(data, db.CACHE, {"g2": game("g2")})
                db.push(other, data, "other")
            return real(*args, **kw)
        self.write(self.data, db.CACHE, {"g1": game("g1")})
        db.git = git
        try:
            db.push(self.repo, self.data, "m")
        finally:
            db.git = real
        _, data = self.fresh("b")
        self.assertEqual(sorted(json.loads(self.read(data, db.CACHE))), ["g1", "g2"])

    def test_dropped_game_is_removed_but_an_unloaded_cache_is_not(self):
        self.write(self.data, db.CACHE, {"g1": game("g1"), "g2": game("g2")})
        db.push(self.repo, self.data, "m")
        repo, data = self.fresh("b")
        self.write(data, db.CACHE, {"g1": game("g1")})
        db.push(repo, data, "m")
        repo, data = self.fresh("c")
        self.assertEqual(list(json.loads(self.read(data, db.CACHE))), ["g1"])
        self.write(data, db.CACHE, {})
        db.push(repo, data, "m")
        self.assertEqual(list(json.loads(self.read(self.fresh("d")[1], db.CACHE))), ["g1"])

    def test_one_off_and_quota_pushes_leave_the_daily_report_alone(self):
        for i, kw in enumerate(({"one_off": True}, {"quota_only": True})):
            self.write(self.data, "last-report-sent.txt", "2026-12-30")
            self.write(self.data, db.CACHE, {"g1": game("g1")})
            self.write(self.data, db.SNAPSHOT, snapshot("g1"))
            db.push(self.repo, self.data, "m")
            repo, data = self.fresh(f"r{i}")
            self.write(data, "last-report-sent.txt", "stale")
            self.write(data, db.CACHE, {"g1": game("g1"), "g9": game("g9")})
            if "one_off" in kw:
                self.write(data, db.SNAPSHOT, snapshot("g9"))
            db.push(repo, data, "m", **kw)
            _, data = self.fresh(f"s{i}")
            self.assertEqual(self.read(data, "last-report-sent.txt"), "2026-12-30")
            self.assertEqual(json.loads(self.read(data, db.SNAPSHOT)), snapshot("g1"))
            self.assertIn("g9", json.loads(self.read(data, db.CACHE)))


class BingoCounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.calls, self.games, self.status = [], ["g1", "g2"], {}
        real = (wl.post, wl.BINGO_CACHE_PATH)
        self.addCleanup(lambda: (setattr(wl, "post", real[0]),
                                 setattr(wl, "BINGO_CACHE_PATH", real[1])))
        wl.post, wl.BINGO_CACHE_PATH = self.post, os.path.join(tmp.name, "c.json")

    def post(self, endpoint, body):
        self.calls.append(endpoint.rsplit("/", 1)[-1])
        if "game_id" not in body:
            return {"games": [{"game_id": g, "result": "win"} for g in self.games]}
        code = self.status.get(body["game_id"])
        if code:
            resp = requests.Response()
            resp.status_code = code
            raise requests.exceptions.HTTPError(response=resp)
        return {"result": {"turns": [
            {"player_name": "Ann_B", "played_is_bingo": True},
            {"player_name": "Ann_B", "missed_bingo": True},
            {"player_name": "Bob", "missed_bingo": True}]}}

    def rates(self, analyzed=2):
        rows = [{"user_id": "a", "username": "ann-b", "games": analyzed},
                {"user_id": "b", "username": "bob", "games": analyzed}]
        self.calls.clear()
        return [(r["found"], r["missed"]) for r in wl.attach_bingo_rates(rows, "s", max_workers=1)]

    def test_counts_are_read_once(self):
        self.assertEqual(self.rates(), [(2, 2), (0, 2)])
        self.assertEqual(self.calls.count("GetAnalysisResult"), 2, "both players share the games")
        self.assertEqual(self.rates(), [(2, 2), (0, 2)])
        self.assertEqual(self.calls, [], "an unchanged season costs nothing")
        self.games.append("g3")
        self.assertEqual(self.rates(3), [(3, 3), (0, 3)])
        self.assertEqual(self.calls.count("GetAnalysisResult"), 1, "only the new game is read")

    def test_outage_is_not_stored_as_no_analysis(self):
        self.status["g2"] = 503
        self.assertEqual(self.rates(), [(0, 0), (0, 0)])
        self.status["g2"] = 404
        self.assertEqual(self.rates(), [(1, 1), (0, 1)])


if __name__ == "__main__":
    unittest.main()
