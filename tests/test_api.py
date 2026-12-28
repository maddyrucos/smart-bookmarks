import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from smart_bookmarks.app import create_app
from smart_bookmarks.config import Settings
from smart_bookmarks.fetch import FetchError, Page
from smart_bookmarks.knowledge import Model, ModelError, process_job

A = {"Authorization": "Bearer " + "a" * 32}
B = {"Authorization": "Bearer " + "b" * 32}


class FakeModel:
    def __init__(self):
        self.payloads = []
        self.invalid = False

    def json_call(self, system, payload):
        self.payloads.append((system, payload))
        if "page_text" in payload:
            return {"tags": ["Python", "Concurrency"]}
        if self.invalid:
            return {"claims": [{"text": "Fake citation", "source_ids": [99]}]}
        return {"claims": [{"text": "Async I/O can improve concurrency.", "source_ids": [1]}]}


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(Path(self.tmp.name) / "db.sqlite3", {"alice": "a" * 32, "bob": "b" * 32})
        self.model = FakeModel()
        self.pages = {
            "https://example.com/python": Page("https://example.com/python", "Python async I/O", "Async I/O in Python improves concurrency. Tasks await network operations."),
            "https://example.com/private": Page("https://example.com/private", "Python secret", "Python secret Bob confidential note"),
        }
        def fetcher(url):
            if url not in self.pages:
                raise FetchError("No readable page")
            return self.pages[url]
        self.fetcher = fetcher
        self.app = create_app(self.settings, model_override=self.model)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def add(self, url, headers=A, title=""):
        r = self.client.post("/api/bookmarks", headers=headers,json={"url":url,"title":title})
        self.assertIn(r.status_code, [200,201], r.text)
        return r.json()["item"]

    def ingest(self, item, headers=A):
        r = self.client.post("/api/bookmarks/"+item["id"]+"/ingest", headers=headers)
        self.assertEqual(r.status_code,202,r.text)
        self.assertEqual(r.json()["status"],"pending")
        store = self.app.state.store
        owner = "alice" if headers == A else "bob"
        process_job(store, store.claim(owner, item["id"]), self.model, self.fetcher)
        return self.client.get("/api/bookmarks/"+item["id"], headers=headers).json()

    def test_api_round_trip(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        root = self.client.get("/")
        self.assertEqual(root.status_code, 200)
        self.assertIn("Smart Bookmarks", root.text)
        self.assertEqual(self.client.get("/app.js").status_code, 200)
        self.assertEqual(self.client.get("/api/bookmarks").status_code, 401)
        self.assertEqual(self.client.get("/api/bookmarks", headers={"Authorization":"Bearer wrong"}).status_code, 401)
        item = self.add("https://example.com/python")
        self.assertEqual(item["status"],"pending")
        duplicated = self.add("https://example.com/python#section")
        self.assertEqual(duplicated["id"], item["id"])
        self.assertEqual(self.ingest(item)["status"], "ready")
        r = self.client.put("/api/bookmarks/"+item["id"]+"/tags",headers=A,json={"tags":["Tutorial","python"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn({"name":"tutorial","source":"manual"},r.json()["tags"])
        self.assertIn({"name":"python","source":"ai"},r.json()["tags"])
        self.ingest(item)
        self.assertIn({"name":"python","source":"manual"}, self.client.get("/api/bookmarks/"+item["id"],headers=A).json()["tags"])
        r = self.client.get("/api/search",headers=A,params={"q":"tutorial"})
        self.assertEqual(r.json()["items"][0]["id"],item["id"])
        answer=self.client.post("/api/ask",headers=A,json={"question":"How does Python concurrency work?"}).json()
        self.assertEqual(answer["mode"],"ai")
        self.assertIn("[1]",answer["answer"])
        self.assertEqual(answer["sources"][0]["bookmark_id"],item["id"])
        self.assertEqual(self.client.delete("/api/bookmarks/"+item["id"],headers=A).status_code,204)
        self.assertEqual(self.client.post("/api/ask",headers=A,json={"question":"Python"}).json()["mode"],"no_evidence")

    def test_ownership_and_model_payload(self):
        a,b = self.add("https://example.com/python"),self.add("https://example.com/private",B)
        self.ingest(a);self.ingest(b,B)
        for method,path,kwargs in [
            ("GET","/api/bookmarks/"+b["id"],{}),
            ("POST","/api/bookmarks/"+b["id"]+"/ingest",{}),
            ("PUT","/api/bookmarks/"+b["id"]+"/tags",{"json":{"tags":["oops"]}}),
            ("DELETE","/api/bookmarks/"+b["id"],{}),
        ]:
            self.assertEqual(self.client.request(method,path,headers=A,**kwargs).status_code,404)
        rows=self.client.get("/api/bookmarks",headers=A).json()["items"]
        self.assertEqual([x["id"] for x in rows],[a["id"]])
        res=self.client.post("/api/ask",headers=A,json={"question":"Python secret"}).json()
        self.assertEqual(res["mode"], "ai")
        self.assertTrue(all(s["bookmark_id"]==a["id"] for s in res["sources"]))
        self.assertNotIn("Bob confidential",str(self.model.payloads[-1][1]))

    def test_import_and_failed_ingestion(self):
        html='<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><DT><A HREF="https://example.com/python">Python</A><DT><A HREF="https://example.com/python#dup">dup</A><DT><A HREF="javascript:alert(1)">bad</A><DT><A HREF="https://example.com/missing">Missing</A></DL>'
        result=self.client.post("/api/import",headers=A,json={"html":html})
        self.assertEqual(result.status_code,201,result.text)
        self.assertEqual(result.json(),{"created":2,"existing":0,"invalid":1})
        r=self.client.post("/api/import",headers=A,json={"html":html})
        self.assertEqual(r.json(),{"created":0,"existing":2,"invalid":1})
        row=next(x for x in self.client.get("/api/bookmarks",headers=A).json()["items"] if x["url"].endswith("missing"))
        self.assertEqual(self.ingest(row)["status"],"failed")

    def test_invalid_model_citations_fall_back(self):
        item=self.add("https://example.com/python"); self.ingest(item)
        self.model.invalid=True
        result=self.client.post("/api/ask",headers=A,json={"question":"Python"}).json()
        self.assertEqual(result["mode"],"extractive")
        self.assertNotIn("Fake citation",result["answer"])
        self.assertIn("[1]",result["answer"])

    def test_no_model_offline_mode(self):
        self.client.close()
        self.model=Model(self.settings)
        self.app=create_app(self.settings)
        self.client=TestClient(self.app)
        item=self.add("https://example.com/python")
        row=self.ingest(item)
        self.assertTrue(row["tags"])
        self.assertTrue(all(tag["source"]=="heuristic" for tag in row["tags"]))
        result=self.client.post("/api/ask",headers=A,json={"question":"Python"}).json()
        self.assertEqual(result["mode"],"extractive")

    def test_body_limit(self):
        response=self.client.post("/api/ask",headers=A,json={"question":"x"*70000})
        self.assertEqual(response.status_code,413)

    def test_token_config_fail_closed(self):
        with patch.dict(os.environ, {"BOOKMARKS_TOKENS_JSON":"{}"}, clear=True):
            with self.assertRaises(RuntimeError):
                Settings.from_env()


if __name__ == "__main__":
    unittest.main()
