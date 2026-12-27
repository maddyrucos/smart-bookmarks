"""Independent-review regressions, entirely synthetic, no Internet/model calls."""
import dataclasses
import subprocess
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from smart_bookmarks.app import create_app
from smart_bookmarks.config import Settings, StorageLimits
from smart_bookmarks.db import Store
from smart_bookmarks.fetch import Page
from smart_bookmarks.knowledge import ModelError, process_job

A = {"Authorization": "Bearer " + "a" * 32}
B = {"Authorization": "Bearer " + "b" * 32}


class FakeProvider:
    embedding_key = "synthetic-vector"

    def __init__(self):
        self.calls = []

    def json_call(self, *_):
        self.calls.append("tag")
        raise ModelError("offline")

    def embed(self, texts):
        self.calls.append("embed")
        return self.embedding_key, [[1., 0.]] * len(texts)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "bookmarks.sqlite3"
        self.provider = FakeProvider()
        self.settings = Settings(self.path, {"a": "a" * 32, "b": "b" * 32})

    def tearDown(self):
        self.temp.cleanup()

    def app(self, limits=None):
        app = create_app(dataclasses.replace(self.settings, storage=limits or StorageLimits()),
                         model_override=self.provider)
        client = TestClient(app)
        self.addCleanup(client.close)
        return app, client

    def add(self, client, suffix, headers=A):
        response = client.post("/api/bookmarks", headers=headers,
                               json={"url": "https://example.com/" + suffix})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["item"]

    @staticmethod
    def page(url, text="Synthetic marker apple."):
        return Page(url, "Fixture", text)

    def test_delete_while_fetching_is_fenced_before_provider(self):
        app, client = self.app()
        row = self.add(client, "one")
        worker_store = Store(self.path)
        job = worker_store.claim("a", row["id"])
        def fetch(url):
            self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=A).status_code, 204)
            return self.page(url)
        process_job(worker_store, job, self.provider, fetch)
        self.assertEqual(self.provider.calls, [])
        self.assertIsNone(app.state.store.get("a", row["id"]))
        self.assertFalse((worker_store.lock_dir / row["id"]).exists())

    def test_delete_rejected_while_other_process_holds_dispatch(self):
        app, client = self.app()
        row = self.add(client, "one")
        other = self.add(client, "other", B)
        worker_store = Store(self.path)
        worker_store.claim("a", row["id"])
        # Actual distinct OS process, not merely a thread lock; no model/network.
        code = "import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.readline()"
        process = subprocess.Popen([sys.executable, "-c", code, str(worker_store.lock_dir / row["id"])],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=A).status_code, 409)
            self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=B).status_code, 404)
            self.assertEqual(client.delete("/api/bookmarks/"+other["id"], headers=B).status_code, 204)
        finally:
            process.communicate("exit\n", timeout=5)
        self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=A).status_code, 204)

    def test_active_model_request_isolation(self):
        app, client = self.app()
        row = self.add(client, "one")
        store = Store(self.path)
        job = store.claim("a", row["id"])
        def active(*args):
            self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=A).status_code, 409)
            self.add(client, "not_blocked", B)
            raise ModelError("offline")
        with patch.object(self.provider,"json_call",side_effect=active):
            process_job(store,job,self.provider,self.page)
        self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=A).status_code, 204)
        self.assertEqual(len(store.list("b")),1)

    def test_delete_between_tag_and_embedding(self):
        app, client = self.app()
        row = self.add(client, "one")
        store = Store(self.path)
        job = store.claim("a", row["id"])
        original = store.embedding_room
        def between(*args):
            self.assertEqual(client.delete("/api/bookmarks/"+row["id"], headers=A).status_code, 204)
            return original(*args)
        with patch.object(store, "embedding_room", side_effect=between):
            process_job(store, job, self.provider, self.page)
        self.assertEqual(self.provider.calls, ["tag"])
        self.assertIsNone(app.state.store.get("a", row["id"]))

    def test_semantic_capacity_pre_dispatch_and_atomic_replace(self):
        app, client = self.app(dataclasses.replace(StorageLimits(), embedding_chunks=1))
        store = app.state.store
        row1 = self.add(client, "one"); row2 = self.add(client, "two")
        for row in (row1, row2):
            process_job(store, store.claim("a", row["id"]), self.provider, self.page)
        self.assertEqual(self.provider.calls, ["tag", "embed", "tag"])
        self.assertTrue(store.get("a", row2["id"])["semantic_limited"])
        self.assertEqual(store.semantic_count("a", self.provider.embedding_key), 1)
        result = client.post("/api/search", headers=A, json={"q":"apple"}).json()
        self.assertEqual(result["retrieval"]["semantic"], "partial_index")
        # Replacing an existing one-chunk vector does not use another slot.
        store.requeue("a", row1["id"])
        process_job(store, store.claim("a", row1["id"]), self.provider, self.page)
        self.assertEqual(store.semantic_count("a", self.provider.embedding_key), 1)
        self.assertFalse(store.get("a", row1["id"])["semantic_limited"])
        self.assertFalse(store.get("a", row1["id"])["error"])
        self.assertEqual(self.provider.calls[-2:], ["tag", "embed"])

    def test_actual_embedding_byte_cap_checked_in_finish(self):
        app, client = self.app(dataclasses.replace(StorageLimits(), embedding_bytes=1000))
        store = app.state.store
        row = self.add(client, "one")
        # Simulates two workers racing admission: the final transaction also
        # limits actual serialized size, independent of preflight estimates.
        store.finish(store.claim("a", row["id"]), self.page(row["url"]), [], "heuristic",
                     ("vec", [[0.000123456]*4096]))
        self.assertEqual(store.semantic_count("a", "vec"), 0)
        self.assertTrue(store.get("a", row["id"])["semantic_limited"])
        self.assertTrue(store.get("a", row["id"])["has_content"])

    def test_chunk_budget_and_free_space_preserve_previous_snapshot(self):
        app, client = self.app(dataclasses.replace(StorageLimits(), chunks=2))
        store = app.state.store
        row = self.add(client, "one")
        other = self.add(client, "two")
        process_job(store, store.claim("a", row["id"]), self.provider, self.page)
        self.provider.calls.clear()
        store.requeue("a", row["id"])
        process_job(store, store.claim("a", row["id"]), self.provider,
                    lambda url: self.page(url, "huge " * 1000))
        self.assertTrue(store.get("a", row["id"])["has_content"])
        self.assertEqual(store.get("a", row["id"], content=True)["content"], "Synthetic marker apple.")
        self.assertEqual(store.get("a", row["id"])["status"], "failed")
        self.assertEqual(self.provider.calls, [])
        r = client.post("/api/bookmarks",headers=A,json={"url":"https://example.com/three"})
        self.assertEqual(r.status_code,507)
        with patch("smart_bookmarks.db.shutil.disk_usage") as usage:
            usage.return_value.free = 1
            process_job(store, store.claim("a", other["id"]), self.provider, self.page)
            self.assertIn("Storage", store.get("a", other["id"])["error"])
            self.assertEqual(client.delete("/api/bookmarks/"+other["id"],headers=A).status_code,204)

    def test_hard_sqlite_page_limit_and_schema_upgrade(self):
        app, client = self.app(dataclasses.replace(StorageLimits(), database_bytes=512*1024))
        store = app.state.store
        row = self.add(client, "one")
        with store.connect() as conn:
            limit = conn.execute("PRAGMA max_page_count").fetchone()[0]
            self.assertEqual(limit * conn.execute("PRAGMA page_size").fetchone()[0],512*1024)
            with self.assertRaises(sqlite3.OperationalError) as error:
                conn.execute("UPDATE bookmarks SET content=? WHERE id=?", ("x"*1024*1024,row["id"]))
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        # An old database has no flag; v2 adds it without dropping text/vectors.
        store.finish(store.claim("a",row["id"]),self.page(row["url"]),[],"heuristic",("vec",[[1.,0.]]))
        with store.connect() as conn:
            conn.execute("ALTER TABLE bookmarks DROP COLUMN semantic_limited")
            conn.execute("PRAGMA user_version=1")
        reopened=Store(self.path)
        self.assertTrue(reopened.get("a",row["id"])["has_content"])
        self.assertEqual(reopened.semantic_count("a","vec"),1)
        with reopened.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0],2)

    def test_list_snapshot_and_bounded_lexical(self):
        app, client = self.app(dataclasses.replace(StorageLimits(), lexical_candidates=1))
        store = app.state.store
        row1 = self.add(client, "one"); row2 = self.add(client, "two")
        for row in (row1, row2):
            store.finish(store.claim("a", row["id"]),self.page(row["url"]),[],"heuristic")
        metadata = {}
        self.assertEqual(len(store.retrieve("a","apple",retrieval=metadata)),1)
        self.assertEqual(metadata["lexical"], "partial")
        original = store._display
        removed = False
        def interleave(conn, bookmark_id, owner, **kw):
            nonlocal removed
            if not removed:
                removed = True
                self.assertTrue(Store(self.path).delete("a", row1["id"]))
            return original(conn,bookmark_id,owner,**kw)
        with patch.object(store,"_display",side_effect=interleave):
            listed = client.get("/api/bookmarks", headers=A).json()["items"]
        self.assertEqual({row["id"] for row in listed}, {row1["id"],row2["id"]})
        self.assertEqual([x["id"] for x in store.list("a")],[row2["id"]])


if __name__ == "__main__":
    unittest.main()
