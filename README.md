# Leaderboard Service

Ranked scores for any number of named boards, with correct tie handling,
an "around me" view, idempotent score events, and season resets that archive
the final standings instead of deleting them.

> Note: this is an original fill-in topic in a 30-project backend /
> system-design series, written from scratch (Python standard library only).

## Score model

Clients submit **signed integer deltas**, never absolute scores:
`{"user_id": "alice", "delta": 50}` adds 50; `delta: -15` is a penalty.
Zero, non-integer, and boolean deltas are rejected with `400`. A total may go
negative. A board is created implicitly by its first score event.

An optional `event_id` makes a submission **idempotent per board, forever**
(including across season resets): replaying the same `event_id` with the same
user and delta returns the original result with `"duplicate": true` and does
not count twice; reusing it with different data is a `409` conflict. This is
what makes client retries safe.

## Ranking rules

- Order: score descending, then **who reached that score first**, then
  `user_id` for determinism. "First" is a monotonic sequence number assigned
  inside the same transaction as the score change, so it never depends on
  wall-clock resolution.
- Rank numbers use **competition ranking**: scores 30, 20, 20, 10 rank
  **1, 2, 2, 4** (tied players share a rank; the next rank skips).
- `position` is different from `rank`: it is the 1-based row in the sorted
  list, used to slice the around-me window.
- `percentile = 100 * (players with a strictly lower score) / (total - 1)`,
  rounded to 2 decimals (`100.0` for a lone player). Tied players share a
  percentile; the unique top player is `100.0`, the bottom player `0.0`.

## Seasons

`POST /boards/{board}/reset` archives the current final standings under the
current season number (with ranks frozen), increments the season, and starts
the board empty — all in one transaction, so a crash cannot leave a
half-archived board. Archived seasons stay retrievable forever. Event IDs
are kept, so a pre-reset event replayed after the reset still cannot
double-count.

## Architecture

```
                +----------------------+
  HTTP client   |  ThreadingHTTPServer |
 -------------->|  routing + validation|
                +----------+-----------+
                           |
                +----------v-----------+
                |  Store (one RLock)   |
                |  BEGIN IMMEDIATE     |
                |  atomic SQL upsert:  |
                |  score = score+delta |
                +----------+-----------+
                           |
                +----------v-----------+
                |  SQLite (WAL mode)   |
                |  boards | scores     |
                |  events (dedupe)     |
                |  seasons + archived  |
                +----------------------+
```

Concurrency safety: every operation runs under one lock and writes run in
`BEGIN IMMEDIATE` transactions; the score increment itself is computed by
SQLite (`score = score + excluded.score`), never read-modify-written in
Python, so parallel increments cannot lose updates. A test fires
8 threads × 25 increments at one player and checks the exact total, and
another fires the same `event_id` from 10 threads and checks it counted once.

## API

| Method | Path | Description |
|---|---|---|
| GET | `/health` | `{"status": "ok"}` |
| POST | `/boards/{board}/scores` | Submit a delta. `201` new player, `200` existing/duplicate |
| GET | `/boards/{board}` | Board info: current season, total players |
| GET | `/boards/{board}/top?limit=&offset=` | Paginated standings (limit 1–100, default 10) + total |
| GET | `/boards/{board}/users/{user_id}?radius=` | Rank, position, score, percentile, neighbours (radius 0–50, default 2) |
| POST | `/boards/{board}/reset` | Archive current season, start the next one empty |
| GET | `/boards/{board}/seasons/{n}?limit=&offset=` | Archived final standings of season `n` |

Board ids: `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`. User ids additionally allow
`.` and `-`. Invalid input → `400 {"error": "..."}`; unknown board, user,
or archived season → `404`; conflicting `event_id` reuse → `409`.

### Examples

```bash
# submit scores (second call is a safe retry of the same event)
curl -X POST localhost:8020/boards/arena/scores \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","delta":100,"event_id":"match-1-alice"}'
curl -X POST localhost:8020/boards/arena/scores \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","delta":100,"event_id":"match-1-alice"}'
# -> {"board":"arena","user_id":"alice","score":100,"season":1,"duplicate":true}

curl 'localhost:8020/boards/arena/top?limit=10&offset=0'
curl 'localhost:8020/boards/arena/users/alice?radius=2'
curl -X POST localhost:8020/boards/arena/reset
curl 'localhost:8020/boards/arena/seasons/1'
curl localhost:8020/health
```

## Run and test

```bash
python3 app.py            # PORT env (default 8020), DB_PATH env (default leaderboard.db)
PORT=9000 DB_PATH=/tmp/lb.db python3 app.py
python3 -m unittest -v    # 17 tests, temp DB, no setup needed
```

## The system-design lesson

A leaderboard looks like "sort by score", but the hard parts are the edges:
ties need a defined, stable order (first-to-reach beats alphabetical or
random); rank ≠ position once ties exist; retries must not double-count, so
score events need idempotency keys; concurrent increments need atomic
updates, not read-modify-write; and "reset" is really "archive + start a new
season" if history matters. Percentile and around-me are derived views over
the same ordering, so defining that ordering once, precisely, is the design.

## Production scaling (honest)

This implementation uses **only SQLite** — no Redis, no PostgreSQL, no queue.
Ranking is computed by sorting the board's rows per request, which is fine
for thousands of players on one node and wrong for millions.

How it would scale, in order:

1. **Redis sorted sets** are the classic answer: `ZINCRBY` for atomic delta
   updates, `ZREVRANGE` for top-N, `ZREVRANK` for rank, and range-by-rank
   for around-me — all O(log n). Tie-breaking by first-reached needs care
   (Redis orders equal scores lexicographically by member), so production
   systems often encode score and timestamp into one composite float, or
   keep a secondary structure.
2. **Sharding by board** — boards are independent, so they shard cleanly;
   a single mega-board is the hard case and may need approximate ranks
   (e.g. bucketed score histograms for percentile).
3. **Durability split**: keep the event log (with `event_id`s) in a durable
   store as the source of truth and treat the sorted set as a rebuildable
   read model; archive seasons to cold storage.
4. **Caching top-N** at the edge with a short TTL, since the top of a
   leaderboard is read far more than it changes, while around-me stays
   uncached or per-user cached.
