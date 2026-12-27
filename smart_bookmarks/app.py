
import asyncio
import hmac
import logging
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBearer
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from .config import Settings
from .db import Store, StorageLimit, DispatchBusy, normalize_tags
from .fetch import FetchError, normalize_url
from .importer import BookmarkParser, MAX_IMPORT_BYTES
from .knowledge import Model, answer_question, retrieve_sources

STATIC = Path(__file__).parent / "static"
log = logging.getLogger(__name__)


class RequestLimits:
    """Single API process admission; authenticated body reads and expensive work bounded."""
    def __init__(self, app, tokens):
        self.app = app
        self.tokens = {owner: token.encode("utf-8") for owner, token in tokens.items()}
        self.active = Counter()
        self.expensive = Counter()
        self.window = 0
        self.requests = Counter()
        self.model_requests = Counter()

    def owner(self, scope):
        values = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
        if len(values) != 1 or len(values[0]) > 4096:
            return None
        parts = values[0].split()
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            return None
        owner = None
        for account, secret in self.tokens.items():
            if hmac.compare_digest(parts[1], secret):
                owner = account
        return owner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = False

        async def secured_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message.setdefault("headers", []).extend([
                    (b"cache-control", b"no-store"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
                ])
            await send(message)

        async def reject(code, detail, headers=None):
            await JSONResponse({"detail": detail}, status_code=code, headers=headers)(scope, receive, secured_send)

        path = scope["path"]
        if not (path == "/api" or path.startswith("/api/")):
            return await self.app(scope, receive, secured_send)
        owner = self.owner(scope)
        if owner is None:
            return await reject(401, "Valid bearer token required", {"WWW-Authenticate": "Bearer"})
        scope.setdefault("state", {})["owner"] = owner
        costly = path in {"/api/search", "/api/ask"}
        window = int(time.monotonic() // 60)
        if window != self.window:
            self.window = window
            self.requests.clear()
            self.model_requests.clear()
        if self.requests[owner] >= 120 or (costly and self.model_requests[owner] >= 12):
            return await reject(429, "Request rate limit reached", {"Retry-After": "60"})
        if self.active.total() >= 8 or self.active[owner] >= 2 or (costly and
                (self.expensive.total() >= 2 or self.expensive[owner] >= 1)):
            return await reject(429, "Too many concurrent operations", {"Retry-After": "2"})
        self.active[owner] += 1
        self.requests[owner] += 1
        if costly:
            self.expensive[owner] += 1
            self.model_requests[owner] += 1
        try:
            if scope["method"] in {"POST", "PUT", "PATCH"}:
                max_body = MAX_IMPORT_BYTES * 6 + 4096 if path == "/api/import" else 64 * 1024
                body = bytearray()
                try:
                    async with asyncio.timeout(10):
                        while True:
                            message = await receive()
                            if message["type"] == "http.disconnect":
                                return
                            chunk = message.get("body", b"")
                            if len(body) + len(chunk) > max_body:
                                return await reject(413, "Request is too large")
                            body.extend(chunk)
                            if not message.get("more_body", False):
                                break
                except TimeoutError:
                    return await reject(408, "Request body timed out")
                original_receive = receive
                replayed = False

                async def receive():
                    nonlocal replayed
                    if not replayed:
                        replayed = True
                        return {"type":"http.request", "body":bytes(body), "more_body":False}
                    return await original_receive()
            return await self.app(scope, receive, secured_send)
        except Exception as exc:
            # API errors should not log raw URLs, provider responses or records.
            log.warning("API operation failed (%s)", type(exc).__name__)
            if started:
                raise RuntimeError("API response interrupted") from None
            return await reject(500, "Internal error")
        finally:
            self.active[owner] -= 1
            if costly:
                self.expensive[owner] -= 1


class BookmarkInput(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=300)


class ImportInput(BaseModel):
    html: str = Field(min_length=1, max_length=MAX_IMPORT_BYTES)


class TagInput(BaseModel):
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(max_length=20)


class QuestionInput(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


class SearchInput(BaseModel):
    q: str = Field(min_length=1, max_length=2000)


def create_app(settings: Settings | None = None, *, model_override=None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.database, settings.storage)
    model = model_override or Model(settings)
    app = FastAPI(title="Smart Bookmarks", version="0.1.0", docs_url=None, redoc_url=None)
    app.add_middleware(RequestLimits, tokens=settings.tokens)
    bearer = HTTPBearer(auto_error=False)

    def authenticated(request: Request, credentials=Depends(bearer)) -> str:
        # Middleware has already checked the token before accepting any body.
        owner = getattr(request.state, "owner", None)
        if owner is None:
            raise HTTPException(401, "Valid bearer token required")
        return owner

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _error):
        # FastAPI's default validation response includes the raw invalid input.
        return JSONResponse({"detail": "Invalid request fields"}, status_code=422)

    @app.exception_handler(StorageLimit)
    async def storage_limit(_request, _error):
        return JSONResponse({"detail": "Storage capacity reached; contact operator"}, status_code=507)

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_failure(_request, error):
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            return JSONResponse({"detail": "Storage capacity reached; contact operator"}, status_code=507)
        log.warning("Database operation failed")
        return JSONResponse({"detail": "Database unavailable; retry later"}, status_code=503)

    def get_or_404(owner, bookmark_id, *, content=False):
        result = store.get(owner, bookmark_id, content=content)
        if result is None:
            raise HTTPException(404, "Bookmark not found")
        return result

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/app.js", include_in_schema=False)
    def script():
        return FileResponse(STATIC / "app.js", media_type="application/javascript")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/bookmarks")
    def list_bookmarks(owner: Annotated[str, Depends(authenticated)],
                       limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        return {"items": store.list(owner, limit, offset), "limit": limit, "offset": offset}

    @app.post("/api/bookmarks", status_code=201)
    def add_bookmark(data: BookmarkInput, owner: Annotated[str, Depends(authenticated)]):
        try:
            url = normalize_url(data.url)
            row, created = store.add(owner, url, " ".join(data.title.split()))
        except (FetchError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None
        return JSONResponse({"item": row, "created": created}, status_code=201 if created else 200)

    @app.post("/api/import", status_code=201)
    def import_bookmarks(data: ImportInput, owner: Annotated[str, Depends(authenticated)]):
        if len(data.html.encode("utf-8")) > MAX_IMPORT_BYTES:
            raise HTTPException(413, "Bookmark export exceeds 2 MiB limit")
        try:
            parser = BookmarkParser()
            parser.feed(data.html)
            items, invalid = parser.result()
            inserted, existing = store.add_many(owner, items)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"created": len(inserted), "existing": existing, "invalid": invalid}

    @app.get("/api/bookmarks/{bookmark_id}")
    def details(bookmark_id: str, owner: Annotated[str, Depends(authenticated)]):
        return get_or_404(owner, bookmark_id, content=True)

    @app.put("/api/bookmarks/{bookmark_id}/tags")
    def manual_tags(bookmark_id: str, data: TagInput, owner: Annotated[str, Depends(authenticated)]):
        result = store.set_manual_tags(owner, bookmark_id, normalize_tags(data.tags))
        if result is None:
            raise HTTPException(404, "Bookmark not found")
        return result

    @app.post("/api/bookmarks/{bookmark_id}/ingest", status_code=202)
    def ingest(bookmark_id: str, owner: Annotated[str, Depends(authenticated)]):
        try:
            result = store.requeue(owner, bookmark_id)
        except FetchError as exc:
            raise HTTPException(422, str(exc)) from None
        if result is None:
            raise HTTPException(404, "Bookmark not found")
        if result is False:
            raise HTTPException(409, "Bookmark is already being ingested")
        return result

    @app.delete("/api/bookmarks/{bookmark_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete(bookmark_id: str, owner: Annotated[str, Depends(authenticated)]):
        try:
            if not store.delete(owner, bookmark_id):
                raise HTTPException(404, "Bookmark not found")
        except DispatchBusy:
            raise HTTPException(409, "Model request in progress; retry deletion shortly") from None

    @app.get("/api/search")
    def search(owner: Annotated[str, Depends(authenticated)], q: str = Query(min_length=1,max_length=2000)):
        retrieval = {}
        return {"items":retrieve_sources(store, owner, q, model, retrieval=retrieval), "retrieval": retrieval}

    @app.post("/api/search")
    def private_search(data: SearchInput, owner: Annotated[str, Depends(authenticated)]):
        retrieval = {}
        return {"items": retrieve_sources(store, owner, data.q, model, retrieval=retrieval), "retrieval": retrieval}

    @app.post("/api/ask")
    def ask(data: QuestionInput, owner: Annotated[str, Depends(authenticated)]):
        return answer_question(store, owner, data.question, model)

    app.state.store = store
    return app
