
import hmac
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from .config import Settings
from .db import Store, normalize_tags
from .fetch import FetchError, fetch_page_bounded, normalize_url
from .importer import BookmarkParser, MAX_IMPORT_BYTES
from .knowledge import Model, answer_question, process_job, retrieve_sources

STATIC = Path(__file__).parent / "static"


class RequestLimits:
    """Bound JSON payloads before parsing. No streaming upload endpoints."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        # HTML escaped within JSON may take up to 6 bytes per input character.
        max_body = MAX_IMPORT_BYTES * 6 + 4096 if scope["path"] == "/api/import" else 64 * 1024
        if scope["method"] in {"POST", "PUT", "PATCH"}:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > max_body:
                    await JSONResponse({"detail":"Request is too large"}, status_code=413)(scope, receive, send)
                    return
                if not message.get("more_body", False):
                    break
            original_receive = receive
            replayed = False

            async def receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type":"http.request", "body":bytes(body), "more_body":False}
                return await original_receive()

        async def secured_send(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend([
                    (b"cache-control", b"no-store"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
                ])
            await send(message)
        return await self.app(scope, receive, secured_send)


class BookmarkInput(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=300)


class ImportInput(BaseModel):
    html: str = Field(min_length=1, max_length=MAX_IMPORT_BYTES)


class TagInput(BaseModel):
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(max_length=20)


class QuestionInput(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


def create_app(settings: Settings | None = None, *, fetcher=fetch_page_bounded, model_override=None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.database)
    model = model_override or Model(settings)
    app = FastAPI(title="Smart Bookmarks", version="0.1.0", docs_url=None, redoc_url=None)
    app.add_middleware(RequestLimits)
    bearer = HTTPBearer(auto_error=False)

    def authenticated(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
        # Scan all accounts; compare strings as UTF-8 bytes to handle invalid Unicode tokens safely.
        token = credentials.credentials.encode("utf-8") if credentials else b""
        owner = None
        for account, secret in settings.tokens.items():
            if hmac.compare_digest(token, secret.encode("utf-8")):
                owner = account
        if owner is None:
            raise HTTPException(401, "Valid bearer token required", headers={"WWW-Authenticate":"Bearer"})
        return owner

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

    @app.post("/api/bookmarks/{bookmark_id}/ingest")
    def ingest(bookmark_id: str, owner: Annotated[str, Depends(authenticated)]):
        get_or_404(owner, bookmark_id)
        job = store.claim(owner, bookmark_id, retry=True)
        if job is None:
            raise HTTPException(409, "Bookmark is already being ingested")
        process_job(store, job, model, fetcher)
        return get_or_404(owner, bookmark_id)

    @app.delete("/api/bookmarks/{bookmark_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete(bookmark_id: str, owner: Annotated[str, Depends(authenticated)]):
        if not store.delete(owner, bookmark_id):
            raise HTTPException(404, "Bookmark not found")

    @app.get("/api/search")
    def search(owner: Annotated[str, Depends(authenticated)], q: str = Query(min_length=1,max_length=2000)):
        return {"items":retrieve_sources(store, owner, q, model)}

    @app.post("/api/ask")
    def ask(data: QuestionInput, owner: Annotated[str, Depends(authenticated)]):
        return answer_question(store, owner, data.question, model)

    app.state.store = store
    return app
