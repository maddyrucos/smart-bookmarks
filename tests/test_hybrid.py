import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from smart_bookmarks.app import create_app
from smart_bookmarks.config import Settings
from smart_bookmarks.db import Store
from smart_bookmarks.fetch import Page
from smart_bookmarks.knowledge import Model, ModelError, process_job

A={"Authorization":"Bearer "+"a"*32}
B={"Authorization":"Bearer "+"b"*32}


class SemanticModel:
    failed = False
    model_key = "one"

    def embed(self, texts):
        if self.failed:
            return None
        return self.model_key, [[1.,0.] if any(x in t.lower() for x in ("vehicle","automobile")) else [0.,1.] for t in texts]

    def json_call(self, *_):
        raise ModelError("offline chat")


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"db"
        self.model=SemanticModel()
        self.texts={"https://example.com/a":"Automobile engine maintenance.",
                    "https://example.com/b":"Automobile private other owner.",
                    "https://example.com/c":"Plant cultivation."}
        self.settings=Settings(self.path, {"a":"a"*32,"b":"b"*32})
        self.app=create_app(self.settings,model_override=self.model)
        self.client=TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def add(self, suffix, headers=A):
        row=self.client.post("/api/bookmarks", headers=headers,json={"url":"https://example.com/"+suffix}).json()["item"]
        self.ingest(row,headers)
        return row

    def ingest(self,row,headers=A):
        response = self.client.post("/api/bookmarks/"+row["id"]+"/ingest",headers=headers)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"],"pending")
        owner = "a" if headers == A else "b"
        store = self.app.state.store
        process_job(store, store.claim(owner,row["id"]), self.model, lambda url: Page(url,"",self.texts[url]))
        self.assertEqual(store.get(owner,row["id"])["status"],"ready")

    def search(self,q,headers=A):
        return self.client.get("/api/search",headers=headers,params={"q":q}).json()["items"]

    def test_semantic_citations_persistence_and_isolation(self):
        a,b=self.add("a"),self.add("b",B)
        self.add("c")
        self.assertEqual([x["id"] for x in self.search("vehicle")],[a["id"]])
        self.assertEqual([x["id"] for x in self.search("vehicle",B)],[b["id"]])
        answer=self.client.post("/api/ask",headers=A,json={"question":"vehicle"}).json()
        self.assertEqual(answer["sources"][0]["bookmark_id"],a["id"])
        self.assertNotIn("other owner",str(answer))
        reopened=Store(self.path)
        self.assertEqual(reopened.retrieve("a","vehicle",embedding=("one",[1.,0.]))[0]["id"],a["id"])
        self.client.put("/api/bookmarks/"+a["id"]+"/tags",headers=A,json={"tags":["new-tag"]})
        self.assertEqual(self.search("vehicle")[0]["id"],a["id"])

    def test_refresh_delete_and_fallback(self):
        a=self.add("a")
        self.model.failed=True
        self.assertEqual(self.search("Automobile")[0]["id"],a["id"])
        self.assertEqual(self.search("vehicle"),[])
        self.model.failed=False
        self.model.model_key="two"
        self.assertEqual(self.search("vehicle"),[])
        self.model.model_key="one"
        self.texts["https://example.com/a"]="Plant cultivation."
        self.ingest(a)
        self.assertEqual(self.search("vehicle"),[])
        self.texts["https://example.com/a"]="Automobile again."
        self.ingest(a)
        self.assertEqual(self.search("vehicle")[0]["id"],a["id"])
        self.model.failed=True
        self.ingest(a) # refresh without vectors invalidates previous embedding
        self.model.failed=False
        self.assertEqual(self.search("vehicle"),[])
        self.ingest(a)
        self.assertEqual(self.client.delete("/api/bookmarks/"+a["id"],headers=A).status_code,204)
        self.assertEqual(self.search("vehicle"),[])
        with self.app.state.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0],0)

    def test_other_owner_corpus_does_not_change_lexical_rank(self):
        store=self.app.state.store
        def add_doc(owner, suffix, text):
            url="https://example.com/"+suffix
            item,_=store.add(owner,url,"")
            job=store.claim(owner,item["id"])
            self.assertTrue(store.finish(job,Page(url,"",text),[],"heuristic"))
            return item["id"]
        a1=add_doc("a","alpha","apple apple banana")
        a2=add_doc("a","beta","banana banana banana")
        before=[row["id"] for row in store.retrieve("a","apple banana")]
        self.assertEqual(set(before),{a1,a2})
        for i in range(20):
            add_doc("b",f"other{i}","apple "*30)
        after=[row["id"] for row in store.retrieve("a","apple banana")]
        self.assertEqual(before,after)

    def test_embedding_api_validation(self):
        model=Model(Settings(self.path,{}, "http://localhost:9000/v1",None,None,"vec"))
        response=httpx.Response(200,request=httpx.Request("POST","http://localhost:9000/v1/embeddings"),
                                json={"data":[{"index":1,"embedding":[0.,4.]},{"index":0,"embedding":[3.,0.]}]})
        with patch.object(model, "_request_json", return_value=response.json()) as call:
            self.assertEqual(model.embed(["one","two"])[1],[[1.,0.],[0.,1.]])
            call.return_value = {"data":[{"index":0,"embedding":[0.,0.]}]}
            self.assertIsNone(model.embed(["one"]))


if __name__=="__main__":
    unittest.main()
