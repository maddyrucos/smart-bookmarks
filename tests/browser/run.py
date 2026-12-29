"""Run the browser smoke against a disposable, offline fixture library."""
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from smart_bookmarks.app import create_app
from smart_bookmarks.config import Settings
from smart_bookmarks.fetch import Page


def main():
    with tempfile.TemporaryDirectory(prefix="smart-bookmarks-ui-") as tmp:
        app = create_app(Settings(Path(tmp) / "db.sqlite", {"owner": "a" * 32, "other": "b" * 32}))
        store = app.state.store
        fixtures = [
            ("https://docs.python.org/3/library/asyncio.html", "Python asyncio — asynchronous I/O", ["python", "backend"]),
            ("https://www.sqlite.org/fts5.html", "SQLite FTS5 — Full-Text Search", ["database", "search"]),
            ("https://www.w3.org/WAI/WCAG22/quickref/", "WCAG 2.2 Quick Reference", ["design", "accessibility"]),
            ("https://tree-sitter.github.io/tree-sitter/", "Tree-sitter: parsing source code", ["developer-tools", "python"]),
            ("https://example.com/reference", "Useful reference", []),
            ("https://example.com/archive", "Archived documentation", []),
        ]
        for url, title, tags in reversed(fixtures):
            item, _ = store.add("owner", url, title)
            if tags:
                text = {
                    "Python asyncio — asynchronous I/O": "Python async I/O uses coroutines and tasks to perform network operations concurrently. Await lets other tasks run while an operation is pending.",
                    "SQLite FTS5 — Full-Text Search": "FTS5 indexes text for efficient full-text search. Queries can match phrases, prefixes, and column filters.",
                    "WCAG 2.2 Quick Reference": "Web accessibility includes keyboard navigation, adequate contrast, and clear focus indicators.",
                    "Tree-sitter: parsing source code": "Tree-sitter builds a concrete syntax tree and can update it incrementally as source files change.",
                }[title]
                assert store.finish(store.claim("owner", item["id"]), Page(url, title, text), tags, "heuristic")
                if "Python" in title:
                    store.set_manual_tags("owner", item["id"], ["reading"])
        store.add("other", "https://example.com/other", "Other account fixture")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                with httpx.Client(trust_env=False, timeout=1) as client:
                    for _ in range(50):
                        try:
                            if client.get(base_url + "/health").status_code == 200:
                                break
                        except httpx.HTTPError:
                            time.sleep(.1)
                    else:
                        raise RuntimeError("Browser fixture API did not start")
                subprocess.run(
                    ["node", str(Path(__file__).with_name("smoke.js"))],
                    env={**os.environ, "SB_UI_BASE_URL": base_url}, check=True, timeout=90,
                )
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    raise RuntimeError("Browser fixture server did not stop")


if __name__ == "__main__":
    main()
