#!/usr/bin/env python3
"""Leaderboard service: ranked scores, ties, around-me, seasons.

Score model: clients submit signed integer *deltas* (never absolute scores).
A board is created implicitly by its first score event. An optional
``event_id`` makes a submission idempotent per board, forever: replaying it
returns the original result instead of counting twice.

Ordering: score DESC, then who reached that score first (a monotonic
sequence number assigned in the same transaction), then user_id.
Rank numbers use competition ranking: 1, 2, 2, 4.
"""
import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

BOARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def check_board(board):
    if not isinstance(board, str) or not BOARD_RE.match(board):
        raise ApiError(400, "invalid board id")
    return board


def check_user(user_id):
    if not isinstance(user_id, str) or not USER_RE.match(user_id):
        raise ApiError(400, "invalid user_id")
    return user_id


def parse_pagination(query):
    try:
        limit = int(query.get("limit", ["10"])[0])
        offset = int(query.get("offset", ["0"])[0])
    except ValueError:
        raise ApiError(400, "limit and offset must be integers")
    if not 1 <= limit <= 100:
        raise ApiError(400, "limit must be between 1 and 100")
    if offset < 0:
        raise ApiError(400, "offset must be >= 0")
    return limit, offset


def with_ranks(rows):
    """rows: dicts already sorted by score desc. Add competition rank."""
    out, prev_score, prev_rank = [], None, 0
    for i, row in enumerate(rows):
        rank = prev_rank if row["score"] == prev_score else i + 1
        out.append({**row, "rank": rank})
        prev_score, prev_rank = row["score"], rank
    return out


class Store:
    def __init__(self, db_path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS boards(
                    name TEXT PRIMARY KEY,
                    season INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS scores(
                    board TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    achieved_at REAL NOT NULL,
                    achieved_seq INTEGER NOT NULL,
                    PRIMARY KEY(board, user_id));
                CREATE INDEX IF NOT EXISTS idx_scores_rank
                    ON scores(board, score DESC, achieved_seq ASC);
                CREATE TABLE IF NOT EXISTS events(
                    board TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    result_score INTEGER NOT NULL,
                    PRIMARY KEY(board, event_id));
                CREATE TABLE IF NOT EXISTS seasons(
                    board TEXT NOT NULL,
                    season INTEGER NOT NULL,
                    archived_at REAL NOT NULL,
                    total_players INTEGER NOT NULL,
                    PRIMARY KEY(board, season));
                CREATE TABLE IF NOT EXISTS archived_scores(
                    board TEXT NOT NULL,
                    season INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    rank INTEGER NOT NULL,
                    achieved_at REAL NOT NULL,
                    achieved_seq INTEGER NOT NULL,
                    PRIMARY KEY(board, season, user_id));
                CREATE TABLE IF NOT EXISTS meta(
                    key TEXT PRIMARY KEY, value INTEGER NOT NULL);
                INSERT OR IGNORE INTO meta VALUES('seq', 0);
                """
            )
            self.db.commit()

    def _next_seq(self):
        self.db.execute("UPDATE meta SET value=value+1 WHERE key='seq'")
        return self.db.execute(
            "SELECT value FROM meta WHERE key='seq'").fetchone()[0]

    def _board(self, board):
        row = self.db.execute(
            "SELECT * FROM boards WHERE name=?", (board,)).fetchone()
        if row is None:
            raise ApiError(404, "unknown board")
        return row

    def _standings(self, board):
        rows = self.db.execute(
            "SELECT user_id, score, achieved_at FROM scores WHERE board=?"
            " ORDER BY score DESC, achieved_seq ASC, user_id ASC",
            (board,)).fetchall()
        return with_ranks([dict(r) for r in rows])

    def submit(self, board, user_id, delta, event_id):
        check_board(board)
        check_user(user_id)
        if isinstance(delta, bool) or not isinstance(delta, int):
            raise ApiError(400, "delta must be an integer")
        if delta == 0:
            raise ApiError(400, "delta must be non-zero")
        if event_id is not None and (
                not isinstance(event_id, str) or not 1 <= len(event_id) <= 128):
            raise ApiError(400, "event_id must be a string of 1-128 chars")
        with self.lock:
            try:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute(
                    "INSERT OR IGNORE INTO boards(name) VALUES(?)", (board,))
                if event_id is not None:
                    seen = self.db.execute(
                        "SELECT * FROM events WHERE board=? AND event_id=?",
                        (board, event_id)).fetchone()
                    if seen is not None:
                        if seen["user_id"] != user_id or seen["delta"] != delta:
                            raise ApiError(
                                409, "event_id already used with other data")
                        season = self._board(board)["season"]
                        self.db.commit()
                        return 200, {"board": board, "user_id": user_id,
                                     "score": seen["result_score"],
                                     "season": season, "duplicate": True}
                existed = self.db.execute(
                    "SELECT 1 FROM scores WHERE board=? AND user_id=?",
                    (board, user_id)).fetchone() is not None
                seq, now = self._next_seq(), time.time()
                # Atomic increment: the new total is computed by SQLite,
                # never read-modify-written in Python.
                self.db.execute(
                    "INSERT INTO scores VALUES(?,?,?,?,?)"
                    " ON CONFLICT(board, user_id) DO UPDATE SET"
                    " score=score+excluded.score,"
                    " achieved_at=excluded.achieved_at,"
                    " achieved_seq=excluded.achieved_seq",
                    (board, user_id, delta, now, seq))
                score = self.db.execute(
                    "SELECT score FROM scores WHERE board=? AND user_id=?",
                    (board, user_id)).fetchone()[0]
                if event_id is not None:
                    self.db.execute(
                        "INSERT INTO events VALUES(?,?,?,?,?)",
                        (board, event_id, user_id, delta, score))
                season = self._board(board)["season"]
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            return (200 if existed else 201), {
                "board": board, "user_id": user_id, "score": score,
                "season": season, "duplicate": False}

    def board_info(self, board):
        check_board(board)
        with self.lock:
            row = self._board(board)
            total = self.db.execute(
                "SELECT COUNT(*) FROM scores WHERE board=?",
                (board,)).fetchone()[0]
            return {"board": board, "season": row["season"],
                    "total_players": total}

    def top(self, board, limit, offset):
        check_board(board)
        with self.lock:
            season = self._board(board)["season"]
            standings = self._standings(board)
            return {"board": board, "season": season,
                    "total_players": len(standings),
                    "limit": limit, "offset": offset,
                    "entries": standings[offset:offset + limit]}

    def around(self, board, user_id, radius):
        check_board(board)
        check_user(user_id)
        if not 0 <= radius <= 50:
            raise ApiError(400, "radius must be between 0 and 50")
        with self.lock:
            season = self._board(board)["season"]
            standings = self._standings(board)
            pos = next((i for i, r in enumerate(standings)
                        if r["user_id"] == user_id), None)
            if pos is None:
                raise ApiError(404, "unknown user on this board")
            me, total = standings[pos], len(standings)
            below = sum(1 for r in standings if r["score"] < me["score"])
            percentile = 100.0 if total == 1 else round(
                100.0 * below / (total - 1), 2)
            window = [{**r, "is_self": r["user_id"] == user_id}
                      for r in standings[max(0, pos - radius):
                                         pos + radius + 1]]
            return {"board": board, "season": season, "user_id": user_id,
                    "score": me["score"], "rank": me["rank"],
                    "position": pos + 1, "total_players": total,
                    "percentile": percentile, "neighbours": window}

    def reset(self, board):
        check_board(board)
        with self.lock:
            try:
                self.db.execute("BEGIN IMMEDIATE")
                season = self._board(board)["season"]
                standings = self._standings(board)
                now = time.time()
                self.db.execute(
                    "INSERT INTO seasons VALUES(?,?,?,?)",
                    (board, season, now, len(standings)))
                for r in standings:
                    seq_row = self.db.execute(
                        "SELECT achieved_seq FROM scores"
                        " WHERE board=? AND user_id=?",
                        (board, r["user_id"])).fetchone()
                    self.db.execute(
                        "INSERT INTO archived_scores VALUES(?,?,?,?,?,?,?)",
                        (board, season, r["user_id"], r["score"], r["rank"],
                         r["achieved_at"], seq_row[0]))
                self.db.execute("DELETE FROM scores WHERE board=?", (board,))
                self.db.execute(
                    "UPDATE boards SET season=season+1 WHERE name=?", (board,))
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            return {"board": board, "archived_season": season,
                    "season": season + 1,
                    "total_players": len(standings)}

    def season(self, board, number, limit, offset):
        check_board(board)
        with self.lock:
            self._board(board)
            row = self.db.execute(
                "SELECT * FROM seasons WHERE board=? AND season=?",
                (board, number)).fetchone()
            if row is None:
                raise ApiError(404, "unknown archived season")
            rows = self.db.execute(
                "SELECT user_id, score, rank, achieved_at"
                " FROM archived_scores WHERE board=? AND season=?"
                " ORDER BY score DESC, achieved_seq ASC, user_id ASC"
                " LIMIT ? OFFSET ?",
                (board, number, limit, offset)).fetchall()
            return {"board": board, "season": number,
                    "archived_at": row["archived_at"],
                    "total_players": row["total_players"],
                    "limit": limit, "offset": offset,
                    "entries": [dict(r) for r in rows]}


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "invalid Content-Length")
            if length <= 0 or length > 65536:
                raise ApiError(400, "request body must be JSON")
            try:
                data = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeDecodeError):
                raise ApiError(400, "invalid JSON body")
            if not isinstance(data, dict):
                raise ApiError(400, "JSON body must be an object")
            return data

        def _route(self, method):
            parsed = urlparse(self.path)
            parts = [unquote(p) for p in parsed.path.split("/") if p]
            query = parse_qs(parsed.query)
            if method == "GET" and parts == ["health"]:
                return 200, {"status": "ok"}
            if len(parts) >= 2 and parts[0] == "boards":
                board = parts[1]
                if method == "GET" and len(parts) == 2:
                    return 200, store.board_info(board)
                if method == "POST" and parts[2:] == ["scores"]:
                    data = self._body()
                    if "user_id" not in data or "delta" not in data:
                        raise ApiError(400, "user_id and delta are required")
                    return store.submit(board, data["user_id"], data["delta"],
                                        data.get("event_id"))
                if method == "GET" and parts[2:] == ["top"]:
                    limit, offset = parse_pagination(query)
                    return 200, store.top(board, limit, offset)
                if method == "GET" and len(parts) == 4 and parts[2] == "users":
                    raw = query.get("radius", ["2"])[0]
                    try:
                        radius = int(raw)
                    except ValueError:
                        raise ApiError(400, "radius must be an integer")
                    return 200, store.around(board, parts[3], radius)
                if method == "POST" and parts[2:] == ["reset"]:
                    return 200, store.reset(board)
                if method == "GET" and len(parts) == 4 and parts[2] == "seasons":
                    try:
                        number = int(parts[3])
                    except ValueError:
                        raise ApiError(400, "season must be an integer")
                    if number < 1:
                        raise ApiError(400, "season must be >= 1")
                    limit, offset = parse_pagination(query)
                    return 200, store.season(board, number, limit, offset)
            raise ApiError(404, "not found")

        def _handle(self, method):
            try:
                status, payload = self._route(method)
            except ApiError as exc:
                status, payload = exc.status, {"error": exc.message}
            except Exception:
                status, payload = 500, {"error": "internal error"}
            self._send(status, payload)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


def main():
    port = int(os.environ.get("PORT", "8020"))
    db_path = os.environ.get("DB_PATH", "leaderboard.db")
    server = ThreadingHTTPServer(("0.0.0.0", port),
                                 make_handler(Store(db_path)))
    print(f"listening on {port}, db={db_path}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
