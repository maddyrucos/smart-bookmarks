"""Regression cases for self-hosted readiness. All data/network fixtures synthetic."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from smart_bookmarks.app import RequestLimits, create_app
from smart_bookmarks.config import Settings
from smart_bookmarks.db import Store, chunk_text
from smart_bookmarks.fetch import FetchError, Page, fetch_page, fetch_page_bounded
from smart_bookmarks.knowledge import Model, process_job, retrieve_sources

A={"Authorization":"Bearer "+"a"*32}
B={"Authorization":"Bearer "+"b"*32}


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"db"
        self.settings=Settings(self.path,{"a":"a"*32,"b":"b"*32})
        self.app=create_app(self.settings)
        self.store=self.app.state.store
        self.client=TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def add(self, suffix, title="", headers=A):
        r=self.client.post("/api/bookmarks", headers=headers,json={"url":"https://example.com/"+suffix,"title":title})
        self.assertIn(r.status_code,(200,201),r.text)
        return r.json()["item"]

    def test_metadata_search_without_fabricated_answer(self):
        one=self.add("pending","Rust guide")
        two=self.add("failed","Manual guide")
        self.add("foreign","Rust guide",B)
        self.client.put("/api/bookmarks/"+two["id"]+"/tags",headers=A,json={"tags":["rust"]})
        self.store.fail(self.store.claim("a",two["id"]), "Synthetic site failure")
        rows=self.client.post("/api/search",headers=A,json={"q":"rust"}).json()["items"]
        self.assertEqual({row["id"] for row in rows},{one["id"],two["id"]})
        self.assertTrue(all(not row["body"] for row in rows))
        answer=self.client.post("/api/ask",headers=A,json={"question":"Rust guide"}).json()
        self.assertEqual(answer["mode"],"no_evidence")
        self.assertFalse(answer["sources"])
        self.assertEqual(self.client.delete("/api/bookmarks/"+two["id"],headers=A).status_code,204)
        self.assertEqual([r["id"] for r in self.store.retrieve("a","rust")],[one["id"]])

    def test_legacy_metadata_backfill_idempotent(self):
        row=self.add("old","Legacy title")
        self.store.set_manual_tags("a",row["id"],["legacytag"])
        with self.store.connect() as conn:
            conn.execute("DELETE FROM chunks WHERE bookmark_id=?", (row["id"],))
            conn.execute("PRAGMA user_version=0")
        for _ in range(2):
            reopened=Store(self.path)
            self.assertEqual([r["id"] for r in reopened.retrieve("a","legacytag")],[row["id"]])
            with reopened.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM chunks WHERE bookmark_id=?",(row["id"],)).fetchone()[0],1)

    def test_diversity_applied_before_lexical_and_vector_candidate_cutoff(self):
        def doc(suffix,title,text):
            row=self.add(suffix,title)
            chunks=list(chunk_text(text))
            self.assertTrue(self.store.finish(self.store.claim("a",row["id"]),Page(row["url"],title,text),[],"heuristic",
                                              ("vec",[[1.,0.]]*len(chunks))))
            return row["id"],len(chunks)
        first,n=doc("long","zebra zebra zebra","zebra "*15000)
        second,_=doc("short","zebra","zebra specimen")
        self.assertGreater(n,24)
        lexical=self.store.retrieve("a","zebra")
        semantic=self.store.retrieve("a","unmatched",embedding=("vec",[1.,0.]))
        for result in (lexical,semantic):
            self.assertEqual({r["id"] for r in result},{first,second})
            self.assertLessEqual(sum(r["id"]==first for r in result),2)

    def test_semantic_limit_visible_without_sending_question(self):
        row=self.add("vec","Topic")
        model=Model(Settings(self.path, {}, "http://localhost:9000/v1",None,None,"vec"))
        content="Topic. "*400
        self.store.finish(self.store.claim("a",row["id"]),Page(row["url"],"Topic",content),[],"heuristic",
                          (model.embedding_key,[[1.,0.]]*len(list(chunk_text(content)))))
        with patch("smart_bookmarks.knowledge.MAX_SEMANTIC_CHUNKS",1),patch.object(model,"embed") as embed:
            metadata={}
            self.assertTrue(retrieve_sources(self.store,"a","Topic",model,retrieval=metadata))
            self.assertEqual(metadata["semantic"],"limit_exceeded")
            embed.assert_not_called()

    def test_query_link_save_only_and_old_queue_cannot_fetch(self):
        link=self.add("download?secret=synthetic","Saved confidential URL")
        self.assertEqual(link["status"],"failed")
        self.assertIn("saved without",link["error"])
        self.assertIsNone(self.store.claim("a"))
        self.assertEqual(self.client.post("/api/bookmarks/"+link["id"]+"/ingest",headers=A).status_code,422)
        self.assertEqual(self.store.retrieve("a","confidential")[0]["url"],link["url"])
        # Legacy queued URL may be present before migration. Worker rejects it
        # before reader/network/model, irrespective of how it was inserted.
        with self.store.connect() as conn:
            conn.execute("UPDATE bookmarks SET status='pending' WHERE id=?",(link["id"],))
        with patch("smart_bookmarks.fetch.subprocess.run") as subprocess:
            with self.assertRaises(FetchError):
                fetch_page_bounded(link["url"])
            subprocess.assert_not_called()
        with patch.object(Model,"json_call") as model,patch("smart_bookmarks.fetch.resolve_public") as resolve:
            process_job(self.store,self.store.claim("a"),Model(self.settings))
            model.assert_not_called(); resolve.assert_not_called()
        self.assertEqual(self.store.get("a",link["id"])["status"],"failed")
        with patch("smart_bookmarks.fetch.resolve_public",return_value=["8.8.8.8"]) as resolve,patch("smart_bookmarks.fetch.PinnedConnection") as pin:
            response=pin.return_value.getresponse.return_value
            response.status=302
            response.getheader.return_value="https://another-example.com/?token=synthetic"
            with self.assertRaisesRegex(FetchError,"query parameters"):
                fetch_page("https://example.com/")
            self.assertEqual(resolve.call_count,1)
            self.assertEqual(pin.call_count,1)

    def test_queue_refresh_no_synchronous_work_and_no_lease_steal(self):
        row=self.add("queued")
        path="/api/bookmarks/"+row["id"]+"/ingest"
        with patch("smart_bookmarks.knowledge.process_job") as process:
            self.assertEqual(self.client.post(path,headers=A).status_code,202)
            process.assert_not_called()
        job=self.store.claim("a",row["id"])
        self.assertEqual(self.client.post(path,headers=A).status_code,409)
        self.assertEqual(self.client.post(path,headers=B).status_code,404)
        self.assertTrue(self.store.finish(job,Page(row["url"],"Title","Body"),[],"heuristic"))
        self.assertEqual(self.client.post(path,headers=A).status_code,202)
        self.assertTrue(self.store.get("a",row["id"])["has_content"])

    def test_validation_does_not_echo_private_inputs(self):
        r=self.client.post("/api/ask",headers=A,json={"question":{"token":"PRIVATE_SYNTHETIC"}})
        self.assertEqual(r.status_code,422)
        self.assertNotIn("PRIVATE_SYNTHETIC",r.text)
        self.assertEqual(r.headers["cache-control"],"no-store")

    def test_nonloopback_model_http_requires_explicit_opt_in(self):
        env={"BOOKMARKS_TOKENS_JSON":json.dumps({"a":"a"*32}),"BOOKMARKS_AI_BASE_URL":"http://192.0.2.1:1234/v1","BOOKMARKS_AI_MODEL":"test"}
        with patch.dict(os.environ,env,clear=True):
            with self.assertRaises(RuntimeError):
                Settings.from_env()
            os.environ["BOOKMARKS_ALLOW_INSECURE_MODEL_HTTP"]="1"
            self.assertEqual(Settings.from_env().ai_model,"test")


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, middleware, path, headers, receive):
        messages=[]
        scope={"type":"http","method":"POST","path":path,"headers":headers}
        async def send(message): messages.append(message)
        await middleware(scope,receive,send)
        return messages[0]["status"]

    async def test_invalid_token_rejected_before_receiving_body(self):
        async def must_not_call(*_): raise AssertionError("unauthenticated body or handler invoked")
        middleware=RequestLimits(must_not_call,{"a":"a"*32})
        self.assertEqual(await self.invoke(middleware,"/api/import",[],must_not_call),401)
        self.assertEqual(await self.invoke(middleware,"/api/import",[(b"authorization",b"Bearer invalid")],must_not_call),401)

    async def test_account_and_global_expensive_admission(self):
        started=asyncio.Event()
        release=asyncio.Event()
        async def emulated_model(scope,receive,send):
            await receive()
            started.set()
            await release.wait()
            await send({"type":"http.response.start","status":200})
            await send({"type":"http.response.body","body":b"{}"})
        async def receive(): return {"type":"http.request","body":b"{}"}
        def auth(token): return [(b"authorization",b"Bearer "+token.encode()*32)]
        middleware=RequestLimits(emulated_model,{"a":"a"*32,"b":"b"*32,"c":"c"*32})
        task=asyncio.create_task(self.invoke(middleware,"/api/ask",auth("a"),receive))
        await asyncio.wait_for(started.wait(),1)
        self.assertEqual(await self.invoke(middleware,"/api/search",auth("a"),receive),429)
        started.clear()
        second=asyncio.create_task(self.invoke(middleware,"/api/ask",auth("b"),receive))
        await asyncio.wait_for(started.wait(),1)
        self.assertEqual(await self.invoke(middleware,"/api/ask",auth("c"),receive),429)
        release.set()
        self.assertEqual(await task,200); self.assertEqual(await second,200)
        for _ in range(11):
            self.assertEqual(await self.invoke(middleware,"/api/ask",auth("a"),receive),200)
        self.assertEqual(await self.invoke(middleware,"/api/ask",auth("a"),receive),429)

    async def test_body_deadline_releases_admission(self):
        async def must_not_call(*_): raise AssertionError("stalled body parsed")
        async def stalled():
            await asyncio.sleep(10)
        original=asyncio.timeout
        with patch("smart_bookmarks.app.asyncio.timeout",side_effect=lambda _:original(.02)):
            middleware=RequestLimits(must_not_call,{"a":"a"*32})
            self.assertEqual(await self.invoke(middleware,"/api/import",[(b"authorization",b"Bearer "+b"a"*32)],stalled),408)
            self.assertEqual(middleware.active.total(),0)

class ProviderTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_cap_and_no_redirects(self):
        class LargeBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x"*65536
                yield b"x"*65536
                yield b"x"*65536
        seen=[]
        def handler(request):
            seen.append(request)
            return httpx.Response(200, stream=LargeBody())
        client_factory=httpx.AsyncClient
        def factory(**kwargs):
            self.assertFalse(kwargs["follow_redirects"])
            self.assertFalse(kwargs["trust_env"])
            return client_factory(**kwargs,transport=httpx.MockTransport(handler))
        model=Model(Settings(Path("/unused"),{},"http://localhost:9000/v1",None,"chat",None))
        with patch("smart_bookmarks.knowledge.httpx.AsyncClient",side_effect=factory):
            with self.assertRaisesRegex(ValueError,"too large"):
                await model._request_json("/chat/completions",{},128*1024)
        self.assertEqual(len(seen),1)
        self.assertEqual(seen[0].headers["accept-encoding"],"identity")

    async def test_provider_hard_deadline_and_encoded_response_rejected(self):
        async def handler(_):
            await asyncio.sleep(10)
        model=Model(Settings(Path("/unused"),{},"http://localhost:9000/v1",None,"chat",None))
        client_factory=httpx.AsyncClient
        original=asyncio.timeout
        with patch("smart_bookmarks.knowledge.httpx.AsyncClient",side_effect=lambda **kw:client_factory(**kw,transport=httpx.MockTransport(handler))), patch("smart_bookmarks.knowledge.asyncio.timeout",side_effect=lambda _:original(.02)):
            with self.assertRaises(TimeoutError):
                await model._request_json("/chat/completions",{},1024)
        with patch("smart_bookmarks.knowledge.httpx.AsyncClient",side_effect=lambda **kw:client_factory(**kw,transport=httpx.MockTransport(lambda _:httpx.Response(200,headers={"Content-Encoding":"gzip"},stream=httpx.ByteStream(b"fake"))))):
            with self.assertRaisesRegex(ValueError,"Encoded"):
                await model._request_json("/chat/completions",{},1024)


if __name__=="__main__":
    unittest.main()
