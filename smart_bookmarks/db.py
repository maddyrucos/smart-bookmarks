from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import time
import uuid
import unicodedata
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from .config import StorageLimits
from .fetch import Page, fetchable_url, FetchError

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookmarks (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    final_url TEXT,
    content TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','fetching','ready','failed')),
    error TEXT,
    created_at REAL NOT NULL,
    fetched_at REAL,
    lease_id TEXT,
    lease_until REAL,
    semantic_limited INTEGER NOT NULL DEFAULT 0,
    UNIQUE (owner,url)
);
CREATE INDEX IF NOT EXISTS bookmarks_owner ON bookmarks(owner,created_at);
CREATE INDEX IF NOT EXISTS bookmarks_pending ON bookmarks(status,lease_until,created_at);
CREATE TABLE IF NOT EXISTS tags (
    bookmark_id TEXT NOT NULL REFERENCES bookmarks(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('manual','ai','heuristic')),
    PRIMARY KEY (bookmark_id, name, source)
);
CREATE TABLE IF NOT EXISTS embeddings (
    bookmark_id TEXT NOT NULL REFERENCES bookmarks(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    model TEXT NOT NULL,
    body TEXT NOT NULL,
    vector TEXT NOT NULL,
    PRIMARY KEY (bookmark_id, position)
);
CREATE INDEX IF NOT EXISTS embeddings_model ON embeddings(model);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
    bookmark_id UNINDEXED, heading, body, tags, tokenize='unicode61'
);
"""
MAX_OWNER_BOOKMARKS = 10_000
MAX_SEMANTIC_CHUNKS = 10_000
# Worst-case JSON float representation, plus chunk body and row overhead.
MAX_VECTOR_ESTIMATE = 4096 * 32 + 8192


class StorageLimit(Exception):
    pass


class DispatchBusy(Exception):
    pass


def normalize_tags(tags: list[str]) -> list[str]:
    result = []
    for value in tags:
        tag = " ".join(value.casefold().split())
        if not tag or len(tag) > 40 or any(ord(c) < 32 or ord(c) == 127 for c in tag):
            continue
        if tag not in result:
            result.append(tag)
        if len(result) == 20:
            break
    return result


def chunk_text(text: str):
    # Character windows with overlap bounded by words when possible.
    start = 0
    while start < len(text):
        end = min(start + 1800, len(text))
        if end < len(text):
            split = text.rfind(" ", start + 900, end)
            if split != -1:
                end = split
        yield text[start:end].strip()
        if end == len(text):
            break
        start = max(start + 1, end - 180)


class Store:
    def __init__(self, path: Path, limits: StorageLimits | None = None):
        self.path = path.resolve()
        self.limits = limits or StorageLimits()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock_dir = self.path.with_name(self.path.name + ".dispatch-locks")
        self.lock_dir.mkdir(exist_ok=True, mode=0o700)
        # Precreate a new private database with owner-only permissions (umask-independent).
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # Backfill metadata-only bookmarks from the preceding MVP; this is
            # idempotent and transactional under concurrent service/worker startup.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                conn.execute("""INSERT INTO chunks(bookmark_id,heading,body,tags)
                    SELECT b.id,b.title,'',COALESCE((SELECT group_concat(t.name,' ') FROM tags t
                        WHERE t.bookmark_id=b.id),'')
                    FROM bookmarks b WHERE COALESCE(b.content,'')=''
                      AND b.id NOT IN (SELECT bookmark_id FROM chunks)""")
                conn.execute("PRAGMA user_version=1")
            if "semantic_limited" not in {row[1] for row in conn.execute("PRAGMA table_info(bookmarks)")}:
                conn.execute("ALTER TABLE bookmarks ADD COLUMN semantic_limited INTEGER NOT NULL DEFAULT 0")
            conn.execute("PRAGMA user_version=2")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count={max(1, self.limits.database_bytes // page_size)}")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _space(self, conn, extra=0):
        # SQLite hard page limit bounds the main database; keep a conservative
        # headroom check for WAL writes. A dedicated filesystem quota is still
        # required to bound WAL, backup and concurrent external writers.
        free = shutil.disk_usage(self.path.parent).free
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        unused = conn.execute("PRAGMA freelist_count").fetchone()[0]
        if (pages * page_size > self.limits.database_bytes or
                (pages - unused) * page_size + extra > self.limits.database_bytes or
                free < self.limits.reserve_bytes + extra):
            raise StorageLimit("Storage budget or free disk reserve reached")

    def _chunk_capacity(self, conn, count, exclude_id=None):
        used = conn.execute("SELECT count(*) FROM chunks WHERE (? IS NULL OR bookmark_id!=?)",
                            (exclude_id, exclude_id)).fetchone()[0]
        if used + count > self.limits.chunks:
            raise StorageLimit("Indexed chunk budget reached")

    def _embedding_capacity(self, conn, bookmark_id, count, size):
        used, used_bytes = conn.execute("""SELECT count(*),coalesce(sum(length(CAST(vector AS BLOB)) +
                length(CAST(body AS BLOB)) + length(CAST(model AS BLOB)) + 128),0)
                FROM embeddings WHERE bookmark_id!=?""", (bookmark_id,)).fetchone()
        return (used + count <= self.limits.embedding_chunks and
                used_bytes + size <= self.limits.embedding_bytes)

    def text_room(self, job, page):
        with self.connect() as conn:
            self._space(conn, len(page.text.encode()) * 8 + 65536)
            self._chunk_capacity(conn, max(1, len(list(chunk_text(page.text)))), job["id"])

    def embedding_room(self, job, count):
        # Conservative admission before sending text to a model. Recheck exact
        # serialized bytes atomically on finish; concurrent workers may fill it.
        with self.connect() as conn:
            try:
                self._space(conn, count * MAX_VECTOR_ESTIMATE * 3)
            except StorageLimit:
                return False
            return self._embedding_capacity(conn, job["id"], count, count * MAX_VECTOR_ESTIMATE)

    @contextmanager
    def _dispatch_lock(self, bookmark_id):
        # Local POSIX flock works between API and worker processes, without
        # holding a SQLite write transaction over a provider call. IDs are
        # generated by this store, not interpreted as paths.
        if not re.fullmatch(r"[0-9a-f]{32}", bookmark_id):
            raise ValueError("Invalid bookmark ID")
        path = self.lock_dir / bookmark_id
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DispatchBusy() from None
            yield path
        finally:
            os.close(fd)

    @contextmanager
    def provider_dispatch(self, job):
        # Check the lease only after acquiring the same per-bookmark lock
        # used by DELETE. DELETE cannot succeed until active dispatch exits.
        with self._dispatch_lock(job["id"]) as path:
            with self.connect() as conn:
                row = conn.execute("SELECT owner,status,lease_id,lease_until FROM bookmarks WHERE id=?",
                                   (job["id"],)).fetchone()
                alive = bool(row and row["owner"] == job["owner"] and row["status"] == "fetching"
                             and row["lease_id"] == job["lease"] and row["lease_until"] > time.time())
            yield alive
            if row is None:
                # Stale work may open a lock after deletion. Clean it only if
                # the UUID is gone; never unlink a live bookmark's lock.
                path.unlink(missing_ok=True)

    def add_many(self, owner: str, items: list[tuple[str, str]]) -> tuple[list[dict], int]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT COUNT(*) FROM bookmarks WHERE owner=?", (owner,)).fetchone()[0]
            inserted = []
            existing = 0
            used_chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
            extra_bytes = 65536
            for url, title in items:
                already = conn.execute("SELECT id FROM bookmarks WHERE owner=? AND url=?", (owner, url)).fetchone()
                if already:
                    existing += 1
                    continue
                if count >= MAX_OWNER_BOOKMARKS:
                    raise ValueError(f"Account limit of {MAX_OWNER_BOOKMARKS} bookmarks reached")
                extra_bytes += (len(url.encode()) + len(title.encode()) + 256) * 8
                self._space(conn, extra_bytes)
                if used_chunks + len(inserted) + 1 > self.limits.chunks:
                    raise StorageLimit("Indexed chunk budget reached")
                bookmark_id = uuid.uuid4().hex
                conn.execute("INSERT INTO bookmarks(id,owner,url,title,created_at) VALUES(?,?,?,?,?)",
                             (bookmark_id, owner, url, title, time.time()))
                try:
                    fetchable_url(url)
                except FetchError as exc:
                    conn.execute("UPDATE bookmarks SET status='failed',error=? WHERE id=?", (str(exc), bookmark_id))
                conn.execute("INSERT INTO chunks(bookmark_id,heading,body,tags) VALUES (?,?,?,?)",
                             (bookmark_id, title, "", ""))
                count += 1
                inserted.append(self._display(conn, bookmark_id, owner))
            return inserted, existing

    def add(self, owner: str, url: str, title: str) -> tuple[dict, bool]:
        rows, _ = self.add_many(owner, [(url, title)])
        if rows:
            return rows[0], True
        with self.connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT id FROM bookmarks WHERE owner=? AND url=?", (owner, url)).fetchone()
            if row:
                return self._display(conn, row["id"], owner), False
        raise RuntimeError("Bookmark removed during request; retry")

    def _display(self, conn, bookmark_id: str, owner: str, *, content=False):
        row = conn.execute("SELECT * FROM bookmarks WHERE id=? AND owner=?", (bookmark_id, owner)).fetchone()
        if row is None:
            return None
        result = {k: row[k] for k in ("id", "url", "title", "final_url", "status", "error", "created_at", "fetched_at")}
        result["has_content"] = bool(row["content"])
        result["semantic_limited"] = bool(row["semantic_limited"])
        result["tags"] = [dict(t) for t in conn.execute(
            "SELECT name,source FROM tags WHERE bookmark_id=? ORDER BY source,name", (bookmark_id,))]
        if content:
            result["content"] = row["content"]
        return result

    def get(self, owner, bookmark_id, *, content=False):
        with self.connect() as conn:
            conn.execute("BEGIN")
            return self._display(conn, bookmark_id, owner, content=content)

    def list(self, owner, limit=50, offset=0):
        with self.connect() as conn:
            conn.execute("BEGIN")  # same read snapshot for IDs and details
            rows = conn.execute("SELECT id FROM bookmarks WHERE owner=? ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                                (owner, limit, offset)).fetchall()
            return [self._display(conn, row["id"], owner) for row in rows]

    def set_manual_tags(self, owner, bookmark_id, tags):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._display(conn, bookmark_id, owner):
                return None
            self._space(conn, 1024*1024)
            conn.execute("DELETE FROM tags WHERE bookmark_id=? AND source='manual'", (bookmark_id,))
            conn.executemany("INSERT INTO tags VALUES(?,?,'manual')",
                             [(bookmark_id, tag) for tag in normalize_tags(tags)])
            self._reindex(conn, bookmark_id)
            return self._display(conn, bookmark_id, owner)

    def delete(self, owner, bookmark_id):
        # Authorize before opening a lock path; repeat under the lock.
        if not self.get(owner, bookmark_id):
            return False
        with self._dispatch_lock(bookmark_id) as path:
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if not self._display(conn, bookmark_id, owner):
                    return False
                conn.execute("DELETE FROM chunks WHERE bookmark_id=?", (bookmark_id,))
                conn.execute("DELETE FROM bookmarks WHERE id=? AND owner=?", (bookmark_id, owner))
            # Once committed, this UUID is never reused. A stale waiter opening
            # a different inode must still fail the database lease check.
            path.unlink(missing_ok=True)
            return True

    def requeue(self, owner: str, bookmark_id: str):
        """Schedule refresh; never fetch or call a model in the request thread."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._display(conn, bookmark_id, owner)
            if row is None:
                return None
            fetchable_url(row["url"])
            cur = conn.execute("""UPDATE bookmarks SET status='pending',error=NULL,lease_id=NULL,lease_until=NULL
                WHERE id=? AND owner=? AND (status!='fetching' OR lease_until<?)""",
                               (bookmark_id, owner, time.time()))
            if not cur.rowcount:
                return False
            return self._display(conn, bookmark_id, owner)

    def claim(self, owner=None, bookmark_id=None, *, retry=False):
        """Reserve exactly one job; expired leases may be recovered by other workers."""
        now = time.time()
        conditions = ["(status='pending' OR (status='fetching' AND lease_until<?)" +
                      (" OR status IN ('failed','ready')" if retry else "") + ")"]
        params = [now]
        if owner is not None:
            conditions.append("owner=?")
            params.append(owner)
        if bookmark_id is not None:
            conditions.append("id=?")
            params.append(bookmark_id)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT id,owner,url,title FROM bookmarks WHERE " + " AND ".join(conditions) +
                               " ORDER BY created_at,id LIMIT 1", params).fetchone()
            if row is None:
                return None
            lease = uuid.uuid4().hex
            conn.execute("UPDATE bookmarks SET status='fetching',error=NULL,lease_id=?,lease_until=? WHERE id=?",
                         (lease, now + 300, row["id"]))
            return dict(row) | {"lease": lease}

    def finish(self, job: dict, page: Page, tags: list[str], source: str, embedding=None, *, semantic_limited=False):
        if source not in {"ai", "heuristic"}:
            raise ValueError("Invalid generated tag source")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            alive = conn.execute("SELECT 1 FROM bookmarks WHERE id=? AND owner=? AND lease_id=?",
                                 (job["id"], job["owner"], job["lease"])).fetchone()
            if not alive:
                return False
            chunks = list(chunk_text(page.text))
            self._space(conn, len(page.text.encode()) * 8 + 65536)
            self._chunk_capacity(conn, max(1, len(chunks)), job["id"])
            rows = []
            if embedding:
                model, vectors = embedding
                if len(chunks) != len(vectors):
                    raise ValueError("Embedding count mismatch")
                rows = [(job["id"], i, model, body, json.dumps(vector, allow_nan=False))
                        for i, (body, vector) in enumerate(zip(chunks, vectors))]
                size = sum(len(model.encode()) + len(body.encode()) + len(vector.encode()) + 128
                           for _, _, model, body, vector in rows)
                if not self._embedding_capacity(conn, job["id"], len(rows), size):
                    rows = []
                    semantic_limited = True
                else:
                    try:
                        self._space(conn, size * 3 + len(page.text.encode()) * 8 + 65536)
                    except StorageLimit:
                        rows = []
                        semantic_limited = True
            cur = conn.execute(
                """UPDATE bookmarks SET final_url=?, title=CASE WHEN title='' THEN ? ELSE title END,
                   content=?,status='ready',error=NULL,fetched_at=?,lease_id=NULL,lease_until=NULL,semantic_limited=?
                   WHERE id=? AND owner=? AND lease_id=?""",
                (page.url, page.title, page.text, time.time(), int(semantic_limited), job["id"], job["owner"], job["lease"]))
            if not cur.rowcount:
                return False
            conn.execute("DELETE FROM tags WHERE bookmark_id=? AND source!='manual'", (job["id"],))
            conn.executemany("INSERT INTO tags VALUES(?,?,?)",
                             [(job["id"], tag, source) for tag in normalize_tags(tags)])
            self._reindex(conn, job["id"])
            # Replace vectors alongside text, including when embedding failed or was disabled.
            conn.execute("DELETE FROM embeddings WHERE bookmark_id=?", (job["id"],))
            if rows:
                conn.executemany("INSERT INTO embeddings VALUES(?,?,?,?,?)", rows)
            return True

    def fail(self, job: dict, error: str):
        with self.connect() as conn:
            conn.execute("""UPDATE bookmarks SET status='failed',error=?,lease_id=NULL,lease_until=NULL
                            WHERE id=? AND owner=? AND lease_id=?""",
                         (error[:300], job["id"], job["owner"], job["lease"]))
            # Last successful snapshot stays available for retrieval even when refresh fails.

    def _reindex(self, conn, bookmark_id: str):
        row = conn.execute("SELECT title,content FROM bookmarks WHERE id=?", (bookmark_id,)).fetchone()
        conn.execute("DELETE FROM chunks WHERE bookmark_id=?", (bookmark_id,))
        if not row:
            return
        tags = " ".join(t[0] for t in conn.execute("SELECT name FROM tags WHERE bookmark_id=?", (bookmark_id,)))
        conn.executemany("INSERT INTO chunks(bookmark_id,heading,body,tags) VALUES (?,?,?,?)",
                         [(bookmark_id, row["title"], chunk, tags) for chunk in (list(chunk_text(row["content"])) if row["content"] else [""])])

    def semantic_count(self, owner, model) -> int:
        with self.connect() as conn:
            return conn.execute("""SELECT count(*) FROM embeddings e JOIN bookmarks b ON e.bookmark_id=b.id
                WHERE b.owner=? AND e.model=?""", (owner, model)).fetchone()[0]

    def semantic_limited(self, owner):
        with self.connect() as conn:
            return bool(conn.execute("SELECT 1 FROM bookmarks WHERE owner=? AND semantic_limited=1 LIMIT 1",
                                     (owner,)).fetchone())

    def retrieve(self, owner: str, question: str, limit: int = 6, embedding=None, *, content_only=False,
                 retrieval=None):
        # Quote FTS terms instead of interpolating user-controlled operators.
        tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", question.casefold())))[:24]
        tokens = [t for t in tokens if len(t) > 1]
        query = " OR ".join(f'"{term}"' for term in tokens)
        # Shared FTS5 BM25 uses corpus-wide statistics, leaking weak information
        # through rank changes when another account adds content. Rank matches
        # using only the calling account's document text and the query terms.
        def words(value):
            folded = "".join(c for c in unicodedata.normalize("NFKD", value.casefold())
                             if not unicodedata.combining(c))
            return Counter(re.findall(r"[^\W_]+", folded))
        query_words = set(words(" ".join(tokens)))
        def lexical_score(heading, body, tags):
            return sum(weight * sum(min(counts.get(term, 0), 5) for term in query_words)
                       for weight, counts in ((3, words(heading)), (1, words(body)), (2, words(tags))))
        with self.connect() as conn:
            conn.execute("BEGIN")
            rows = []
            if tokens:
                deadline = time.monotonic() + self.limits.lexical_seconds
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                try:
                    candidates = conn.execute("""SELECT b.id,b.url,b.final_url,b.title,b.fetched_at,b.status,
                            c.heading,c.body,c.tags,c.rowid AS chunk_id FROM chunks c
                            JOIN bookmarks b ON c.bookmark_id=b.id
                            WHERE chunks MATCH ? AND b.owner=? AND (?=0 OR c.body!='') LIMIT ?""",
                            (query, owner, int(content_only), self.limits.lexical_candidates+1)).fetchall()
                    limited = len(candidates) > self.limits.lexical_candidates
                    scored = []
                    for row in candidates[:self.limits.lexical_candidates]:
                        if time.monotonic() >= deadline:
                            limited = True
                            break
                        scored.append((lexical_score(row["heading"], row["body"], row["tags"]), row))
                    scored.sort(key=lambda pair: (-pair[0],pair[1]["id"],pair[1]["chunk_id"]))
                    counts = Counter()
                    for _, row in scored:
                        if counts[row["id"]] >= 2:
                            continue
                        counts[row["id"]] += 1
                        rows.append({k: row[k] for k in ("id","url","final_url","title","fetched_at","status","body")})
                        if len(rows) >= limit*4:
                            break
                    if retrieval is not None:
                        retrieval["lexical"] = "partial" if limited else "used"
                except sqlite3.OperationalError as exc:
                    if getattr(exc,"sqlite_errorcode",None) != sqlite3.SQLITE_INTERRUPT:
                        raise
                    if retrieval is not None:
                        retrieval["lexical"] = "deadline_exceeded"
                finally:
                    conn.set_progress_handler(None, 0)
            semantic = []
            if embedding:
                model, query_vector = embedding
                # Bounded exact cosine search for a single-host MVP. Larger collections
                # fall back to FTS instead of silently querying only a partial index.
                count = conn.execute(
                    """SELECT count(*) FROM embeddings e JOIN bookmarks b ON e.bookmark_id=b.id
                       WHERE b.owner=? AND e.model=?""", (owner, model)).fetchone()[0]
                if retrieval is not None:
                    partial = conn.execute("SELECT 1 FROM bookmarks WHERE owner=? AND semantic_limited=1 LIMIT 1",
                                           (owner,)).fetchone()
                    retrieval["semantic"] = "limit_exceeded" if count > MAX_SEMANTIC_CHUNKS else ("partial_index" if partial else "used" if count else "no_index")
                if count <= MAX_SEMANTIC_CHUNKS:
                    vectors = conn.execute(
                        """SELECT b.id,b.url,b.final_url,b.title,b.fetched_at,b.status,e.body,e.vector
                           FROM embeddings e JOIN bookmarks b ON e.bookmark_id=b.id
                           WHERE b.owner=? AND e.model=?""", (owner, model))
                    for row in vectors:
                        vector = json.loads(row["vector"])
                        if len(vector) != len(query_vector):
                            continue
                        similarity = sum(a*b for a,b in zip(vector, query_vector))
                        if math.isfinite(similarity) and similarity >= 0.35:
                            semantic.append((similarity, {k: row[k] for k in row.keys() if k != "vector"}))
                    semantic.sort(key=lambda pair: (-pair[0], pair[1]["id"], pair[1]["body"]))
                    counts = Counter()
                    diverse = []
                    for _, row in semantic:
                        if counts[row["id"]] >= 2:
                            continue
                        diverse.append(row)
                        counts[row["id"]] += 1
                        if len(diverse) >= limit*4:
                            break
                    semantic = diverse
            # Reciprocal rank fusion avoids comparing unrelated lexical/cosine scales.
            if semantic:
                fused = {}
                for ranking in (rows, semantic):
                    for rank, row in enumerate(ranking, 1):
                        key = (row["id"], row["body"])
                        score, _ = fused.get(key, (0, row))
                        fused[key] = (score + 1/(60+rank), row)
                rows = [row for _,row in sorted(fused.values(), key=lambda pair: pair[0], reverse=True)]
        # At most two chunks from any one bookmark; never expose another owner.
        seen = {}
        results = []
        for row in rows:
            if len(results) >= limit:
                break
            if seen.get(row["id"], 0) >= 2:
                continue
            seen[row["id"]] = seen.get(row["id"], 0) + 1
            results.append(dict(row))
        return results
