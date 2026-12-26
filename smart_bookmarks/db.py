from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .fetch import Page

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
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
    bookmark_id UNINDEXED, heading, body, tags, tokenize='unicode61'
);
"""
MAX_OWNER_BOOKMARKS = 10_000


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

    def finish(self, job: dict, page: Page, tags: list[str], source: str):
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
        if not row or not row["content"]:
            return
        tags = " ".join(t[0] for t in conn.execute("SELECT name FROM tags WHERE bookmark_id=?", (bookmark_id,)))
        conn.executemany("INSERT INTO chunks(bookmark_id,heading,body,tags) VALUES (?,?,?,?)",
                         [(bookmark_id, row["title"], chunk, tags) for chunk in chunk_text(row["content"])])

    def retrieve(self, owner: str, question: str, limit: int = 6):
        # Quote FTS terms instead of interpolating user-controlled operators.
        tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", question.casefold())))[:24]
        tokens = [t for t in tokens if len(t) > 1]
        if not tokens:
            return []
        query = " OR ".join(f'"{term}"' for term in tokens)
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT b.id,b.url,b.final_url,b.title,b.fetched_at,c.body
                   FROM chunks c JOIN bookmarks b ON c.bookmark_id=b.id
                   WHERE chunks MATCH ? AND b.owner=?
                   ORDER BY bm25(chunks, 0, 3, 1, 2), c.rowid LIMIT ?""",
                (query, owner, limit * 4)).fetchall()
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
