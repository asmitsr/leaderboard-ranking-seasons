import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from app import Store, make_handler


class LeaderboardTest(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(Store(self.db_path)))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.db_path + suffix):
                os.remove(self.db_path + suffix)

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def score(self, board, user, delta, event_id=None):
        body = {"user_id": user, "delta": delta}
        if event_id is not None:
            body["event_id"] = event_id
        return self.call("POST", f"/boards/{board}/scores", body)

    def test_health(self):
        status, body = self.call("GET", "/health")
        self.assertEqual((status, body), (200, {"status": "ok"}))

    def test_first_score_creates_board_and_player(self):
        status, body = self.score("arena", "alice", 50)
        self.assertEqual(status, 201)
        self.assertEqual(body["score"], 50)
        self.assertEqual(body["season"], 1)
        self.assertFalse(body["duplicate"])
        status, info = self.call("GET", "/boards/arena")
        self.assertEqual((status, info["total_players"]), (200, 1))

    def test_deltas_accumulate_and_negative_delta_is_a_penalty(self):
        self.score("arena", "alice", 50)
        status, body = self.score("arena", "alice", 20)
        self.assertEqual((status, body["score"]), (200, 70))
        status, body = self.score("arena", "alice", -15)
        self.assertEqual((status, body["score"]), (200, 55))

    def test_boards_are_isolated(self):
        self.score("arena", "alice", 50)
        self.score("puzzle", "alice", 5)
        _, top = self.call("GET", "/boards/puzzle/top")
        self.assertEqual(top["total_players"], 1)
        self.assertEqual(top["entries"][0]["score"], 5)

    def test_event_id_replay_does_not_double_count(self):
        self.score("arena", "alice", 30, event_id="evt-1")
        status, body = self.score("arena", "alice", 30, event_id="evt-1")
        self.assertEqual(status, 200)
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["score"], 30)
        _, top = self.call("GET", "/boards/arena/top")
        self.assertEqual(top["entries"][0]["score"], 30)

    def test_event_id_reused_with_other_data_conflicts(self):
        self.score("arena", "alice", 30, event_id="evt-1")
        status, body = self.score("arena", "bob", 30, event_id="evt-1")
        self.assertEqual(status, 409)
        self.assertIn("error", body)

    def test_ties_competition_ranking_and_first_reached_first(self):
        self.score("arena", "alice", 100)   # reaches 100 first
        self.score("arena", "bob", 60)
        self.score("arena", "bob", 40)      # reaches 100 later
        self.score("arena", "carol", 40)
        _, top = self.call("GET", "/boards/arena/top")
        self.assertEqual(
            [(e["user_id"], e["rank"]) for e in top["entries"]],
            [("alice", 1), ("bob", 1), ("carol", 3)])

    def test_competition_ranking_skips_after_tie(self):
        for user, pts in [("a", 30), ("b", 20), ("c", 20), ("d", 10)]:
            self.score("arena", user, pts)
        _, top = self.call("GET", "/boards/arena/top")
        self.assertEqual([e["rank"] for e in top["entries"]], [1, 2, 2, 4])

    def test_top_pagination_and_total(self):
        for i in range(5):
            self.score("arena", f"u{i}", 50 - i * 10)
        _, page = self.call("GET", "/boards/arena/top?limit=2&offset=2")
        self.assertEqual(page["total_players"], 5)
        self.assertEqual([e["user_id"] for e in page["entries"]], ["u2", "u3"])
        _, empty = self.call("GET", "/boards/arena/top?limit=2&offset=99")
        self.assertEqual(empty["entries"], [])

    def test_around_me_rank_percentile_and_window(self):
        for user, pts in [("a", 30), ("b", 20), ("c", 10)]:
            self.score("arena", user, pts)
        status, me = self.call("GET", "/boards/arena/users/b?radius=1")
        self.assertEqual(status, 200)
        self.assertEqual((me["rank"], me["position"], me["score"]), (2, 2, 20))
        self.assertEqual(me["percentile"], 50.0)
        self.assertEqual([n["user_id"] for n in me["neighbours"]],
                         ["a", "b", "c"])
        self.assertEqual([n["is_self"] for n in me["neighbours"]],
                         [False, True, False])

    def test_around_me_at_edges_clips_window(self):
        for user, pts in [("a", 30), ("b", 20), ("c", 10)]:
            self.score("arena", user, pts)
        _, top_user = self.call("GET", "/boards/arena/users/a?radius=5")
        self.assertEqual(top_user["percentile"], 100.0)
        self.assertEqual(len(top_user["neighbours"]), 3)
        _, bottom = self.call("GET", "/boards/arena/users/c?radius=0")
        self.assertEqual(bottom["percentile"], 0.0)
        self.assertEqual([n["user_id"] for n in bottom["neighbours"]], ["c"])

    def test_reset_archives_season_and_starts_empty(self):
        self.score("arena", "alice", 100)
        self.score("arena", "bob", 100)
        self.score("arena", "carol", 10)
        status, reset = self.call("POST", "/boards/arena/reset")
        self.assertEqual(status, 200)
        self.assertEqual((reset["archived_season"], reset["season"]), (1, 2))
        _, top = self.call("GET", "/boards/arena/top")
        self.assertEqual((top["season"], top["total_players"]), (2, 0))
        status, archived = self.call("GET", "/boards/arena/seasons/1")
        self.assertEqual(status, 200)
        self.assertEqual(archived["total_players"], 3)
        self.assertEqual(
            [(e["user_id"], e["rank"]) for e in archived["entries"]],
            [("alice", 1), ("bob", 1), ("carol", 3)])
        # New season scores do not disturb the archive.
        self.score("arena", "carol", 999)
        _, archived = self.call("GET", "/boards/arena/seasons/1")
        self.assertEqual(archived["entries"][0]["user_id"], "alice")

    def test_second_reset_increments_season_again(self):
        self.score("arena", "alice", 10)
        self.call("POST", "/boards/arena/reset")
        self.score("arena", "bob", 20)
        _, reset = self.call("POST", "/boards/arena/reset")
        self.assertEqual((reset["archived_season"], reset["season"]), (2, 3))
        _, s2 = self.call("GET", "/boards/arena/seasons/2")
        self.assertEqual(s2["entries"][0]["user_id"], "bob")

    def test_unknown_board_user_and_season_are_404(self):
        self.assertEqual(self.call("GET", "/boards/nope/top")[0], 404)
        self.assertEqual(self.call("POST", "/boards/nope/reset")[0], 404)
        self.score("arena", "alice", 10)
        self.assertEqual(
            self.call("GET", "/boards/arena/users/ghost")[0], 404)
        self.assertEqual(self.call("GET", "/boards/arena/seasons/9")[0], 404)

    def test_validation_errors_are_400(self):
        cases = [
            ("POST", "/boards/arena/scores", {"user_id": "alice", "delta": 0}),
            ("POST", "/boards/arena/scores", {"user_id": "alice", "delta": "5"}),
            ("POST", "/boards/arena/scores", {"user_id": "alice", "delta": 1.5}),
            ("POST", "/boards/arena/scores", {"user_id": "alice", "delta": True}),
            ("POST", "/boards/arena/scores", {"delta": 5}),
            ("POST", "/boards/arena/scores", {"user_id": "bad user!", "delta": 5}),
            ("POST", "/boards/bad%20board/scores",
             {"user_id": "alice", "delta": 5}),
            ("POST", "/boards/arena/scores",
             {"user_id": "alice", "delta": 5, "event_id": ""}),
        ]
        for method, path, body in cases:
            with self.subTest(path=path, body=body):
                status, resp = self.call(method, path, body)
                self.assertEqual(status, 400)
                self.assertIn("error", resp)
        self.score("arena", "alice", 10)
        for path in ["/boards/arena/top?limit=0", "/boards/arena/top?limit=101",
                     "/boards/arena/top?offset=-1", "/boards/arena/top?limit=x",
                     "/boards/arena/users/alice?radius=-1",
                     "/boards/arena/users/alice?radius=51",
                     "/boards/arena/seasons/0", "/boards/arena/seasons/x"]:
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)[0], 400)

    def test_concurrent_increments_sum_exactly(self):
        threads, per_thread = 8, 25

        def worker(n):
            for i in range(per_thread):
                status, _ = self.score("arena", "alice", 1,
                                       event_id=f"t{n}-{i}")
                assert status in (200, 201), status

        pool = [threading.Thread(target=worker, args=(n,))
                for n in range(threads)]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
        _, me = self.call("GET", "/boards/arena/users/alice")
        self.assertEqual(me["score"], threads * per_thread)

    def test_concurrent_same_event_counts_once(self):
        def worker():
            self.score("arena", "alice", 10, event_id="same-event")

        pool = [threading.Thread(target=worker) for _ in range(10)]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
        _, me = self.call("GET", "/boards/arena/users/alice")
        self.assertEqual(me["score"], 10)


if __name__ == "__main__":
    unittest.main()
