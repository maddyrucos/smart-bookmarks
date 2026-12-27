import os, json, socket, subprocess, tempfile, time, sys, sqlite3
from pathlib import Path
import httpx
from smart_bookmarks.db import Store
from smart_bookmarks.fetch import Page
with tempfile.TemporaryDirectory(prefix="smart-bookmarks-smoke-") as path:
    database=Path(path)/"bookmarks.sqlite3"
    env={**os.environ,"BOOKMARKS_TOKENS_JSON":json.dumps({"owner":"s"*32,"other":"t"*32}),"BOOKMARKS_DATABASE":str(database)}
    for key in ("BOOKMARKS_AI_BASE_URL","BOOKMARKS_AI_MODEL","BOOKMARKS_AI_API_KEY","BOOKMARKS_EMBEDDING_MODEL"):
        env.pop(key,None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0)); port=sock.getsockname()[1]
    process=subprocess.Popen([sys.executable,"-m","uvicorn","smart_bookmarks.app:create_app","--factory","--host","127.0.0.1","--port",str(port),"--workers","1","--no-access-log","--limit-concurrency","32"],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}",timeout=5,trust_env=False) as client:
            for _ in range(50):
                try:
                    if client.get("/health").status_code==200: break
                except httpx.HTTPError: time.sleep(.1)
            else: raise RuntimeError("API did not start")
            assert "Find bookmarks" in client.get("/").text
            assert client.post("/api/import",json={"html":"unauthorized"}).status_code==401
            headers={"Authorization":"Bearer "+"s"*32}
            other={"Authorization":"Bearer "+"t"*32}
            saved=client.post("/api/bookmarks",headers=headers,json={"url":"https://example.com/?token=synthetic","title":"Synthetic legacy query link"}).json()["item"]
            assert saved["status"]=="failed"
            store=Store(database)
            with store.connect() as conn: conn.execute("UPDATE bookmarks SET status='pending' WHERE id=?",(saved["id"],))
            subprocess.run([sys.executable,"-m","smart_bookmarks.worker","--once","--max-jobs","1"],env=env,check=True,timeout=10)
            assert client.get("/api/bookmarks/"+saved["id"],headers=headers).json()["status"]=="failed"
            assert client.post("/api/search",headers=headers,json={"q":"synthetic"}).json()["items"][0]["id"]==saved["id"]
            assert client.post("/api/ask",headers=headers,json={"question":"synthetic"}).json()["mode"]=="no_evidence"
            assert client.post("/api/search",headers=other,json={"q":"synthetic"}).json()["items"]==[]
            # Synthetic fixture snapshot; no network or external model.
            row=client.post("/api/bookmarks",headers=headers,json={"url":"https://example.com/synthetic","title":"Synthetic page"}).json()["item"]
            assert store.finish(store.claim("owner",row["id"]),Page(row["url"],"Fixture","Synthetic fixture confirms bookmark text."),["fixture"],"heuristic")
            answer=client.post("/api/ask",headers=headers,json={"question":"fixture"}).json()
            assert answer["mode"]=="extractive" and answer["sources"][0]["bookmark_id"]==row["id"]
            assert client.post("/api/bookmarks/"+row["id"]+"/ingest",headers=headers).status_code==202
            assert client.get("/api/bookmarks/"+row["id"],headers=headers).json()["status"]=="pending"
            backup=Path(path)/"backup.sqlite3"
            with sqlite3.connect(database) as src,sqlite3.connect(backup) as dst:
                src.backup(dst)
                assert dst.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
            assert Store(backup).get("owner",row["id"])["has_content"]
            print("PASS real uvicorn HTTP + worker CLI safe legacy job + owner isolation + extractive synthetic snapshot + queued refresh + online SQLite backup/restore read")
    finally:
        process.terminate(); process.wait(timeout=10)
