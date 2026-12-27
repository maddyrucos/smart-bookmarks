from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
import uuid
import unicodedata
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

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
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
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

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def add_many(self, owner: str, items: list[tuple[str, str]]) -> tuple[list[dict], int]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT COUNT(*) FROM bookmarks WHERE owner=?", (owner,)).fetchone()[0]
            inserted = []
            existing = 0
            for url, title in items:
                already = conn.execute("SELECT id FROM bookmarks WHERE owner=? AND url=?", (owner, url)).fetchone()
                if already:
                    existing += 1
                    continue
                if count >= MAX_OWNER_BOOKMARKS:
                    raise ValueError(f"Account limit of {MAX_OWNER_BOOKMARKS} bookmarks reached")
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
        result["tags"] = [dict(t) for t in conn.execute(
            "SELECT name,source FROM tags WHERE bookmark_id=? ORDER BY source,name", (bookmark_id,))]
        if content:
            result["content"] = row["content"]
        return result

    def get(self, owner, bookmark_id, *, content=False):
        with self.connect() as conn:
            return self._display(conn, bookmark_id, owner, content=content)

    def list(self, owner, limit=50, offset=0):
        with self.connect() as conn:
            rows = conn.execute("SELECT id FROM bookmarks WHERE owner=? ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                                (owner, limit, offset)).fetchall()
            return [self._display(conn, row["id"], owner) for row in rows]

    def set_manual_tags(self, owner, bookmark_id, tags):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._display(conn, bookmark_id, owner):
                return None
            conn.execute("DELETE FROM tags WHERE bookmark_id=? AND source='manual'", (bookmark_id,))
            conn.executemany("INSERT INTO tags VALUES(?,?,'manual')",
                             [(bookmark_id, tag) for tag in normalize_tags(tags)])
            self._reindex(conn, bookmark_id)
            return self._display(conn, bookmark_id, owner)

    def delete(self, owner, bookmark_id):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._display(conn, bookmark_id, owner):
                return False
            conn.execute("DELETE FROM chunks WHERE bookmark_id=?", (bookmark_id,))
            conn.execute("DELETE FROM bookmarks WHERE id=? AND owner=?", (bookmark_id, owner))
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

    def finish(self, job: dict, page: Page, tags: list[str], source: str, embedding=None):
        if source not in {"ai", "heuristic"}:
            raise ValueError("Invalid generated tag source")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """UPDATE bookmarks SET final_url=?, title=CASE WHEN title='' THEN ? ELSE title END,
                   content=?,status='ready',error=NULL,fetched_at=?,lease_id=NULL,lease_until=NULL
                   WHERE id=? AND owner=? AND lease_id=?""",
                (page.url, page.title, page.text, time.time(), job["id"], job["owner"], job["lease"]))
            if not cur.rowcount:
                return False
            conn.execute("DELETE FROM tags WHERE bookmark_id=? AND source!='manual'", (job["id"],))
            conn.executemany("INSERT INTO tags VALUES(?,?,?)",
                             [(job["id"], tag, source) for tag in normalize_tags(tags)])
            self._reindex(conn, job["id"])
            # Replace vectors alongside text, including when embedding failed or was disabled.
            conn.execute("DELETE FROM embeddings WHERE bookmark_id=?", (job["id"],))
            if embedding:
                model, vectors = embedding
                chunks = list(chunk_text(page.text))
                if len(chunks) != len(vectors):
                    raise ValueError("Embedding count mismatch")
                conn.executemany("INSERT INTO embeddings VALUES(?,?,?,?,?)",
                                 [(job["id"], i, model, body, json.dumps(vector))
                                  for i, (body, vector) in enumerate(zip(chunks, vectors))])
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
            conn.create_function("owner_lexical_score", 3, lexical_score, deterministic=True)
            conn.execute("BEGIN")
            rows = conn.execute(
                """WITH scored AS (
                       SELECT b.id,b.url,b.final_url,b.title,b.fetched_at,b.status,c.body,c.rowid AS chunk_id,
                              owner_lexical_score(c.heading,c.body,c.tags) AS score
                       FROM chunks c JOIN bookmarks b ON c.bookmark_id=b.id
                       WHERE chunks MATCH ? AND b.owner=? AND (?=0 OR c.body!='')
                   ), diverse AS (
                       SELECT *,row_number() OVER (PARTITION BY id ORDER BY score DESC,chunk_id) AS doc_rank
                       FROM scored
                   ) SELECT id,url,final_url,title,fetched_at,status,body FROM diverse
                   WHERE doc_rank<=2 ORDER BY score DESC,id,chunk_id LIMIT ?""",
                (query, owner, int(content_only), limit * 4)).fetchall() if tokens else []
            semantic = []
            if embedding:
                model, query_vector = embedding
                # Bounded exact cosine search for a single-host MVP. Larger collections
                # fall back to FTS instead of silently querying only a partial index.
                count = conn.execute(
                    """SELECT count(*) FROM embeddings e JOIN bookmarks b ON e.bookmark_id=b.id
                       WHERE b.owner=? AND e.model=?""", (owner, model)).fetchone()[0]
                if retrieval is not None:
                    retrieval["semantic"] = "limit_exceeded" if count > MAX_SEMANTIC_CHUNKS else ("used" if count else "no_index")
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
