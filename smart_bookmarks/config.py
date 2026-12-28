from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
import ipaddress


@dataclass(frozen=True)
class StorageLimits:
    # Global single-host budgets, shared by API and worker.
    database_bytes: int = 512 * 1024 * 1024
    reserve_bytes: int = 128 * 1024 * 1024
    chunks: int = 50_000
    embedding_chunks: int = 10_000
    embedding_bytes: int = 128 * 1024 * 1024
    lexical_candidates: int = 2_000
    lexical_seconds: float = 2.0

    @classmethod
    def from_env(cls):
        def integer(name, default, minimum, maximum):
            try:
                value = int(os.getenv(name, str(default)))
                if not minimum <= value <= maximum:
                    raise ValueError()
                return value
            except ValueError:
                raise RuntimeError(f"Invalid {name}: expected {minimum}..{maximum}") from None
        mib = 1024 * 1024
        return cls(
            database_bytes=integer("BOOKMARKS_DB_MAX_MIB", 512, 16, 8192)*mib,
            reserve_bytes=integer("BOOKMARKS_DISK_RESERVE_MIB", 128, 16, 8192)*mib,
            chunks=integer("BOOKMARKS_MAX_CHUNKS", 50_000, 1, 200_000),
            embedding_chunks=integer("BOOKMARKS_MAX_EMBEDDING_CHUNKS", 10_000, 0, 10_000),
            embedding_bytes=integer("BOOKMARKS_MAX_EMBEDDING_MIB", 128, 0, 4096)*mib,
            lexical_candidates=integer("BOOKMARKS_LEXICAL_CANDIDATES", 2_000, 1, 10_000),
            lexical_seconds=integer("BOOKMARKS_LEXICAL_SECONDS", 2, 1, 10),
        )


@dataclass(frozen=True)
class Settings:
    database: Path
    tokens: dict[str, str]  # owner ID -> bearer token
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_model: str | None = None
    embedding_model: str | None = None
    storage: StorageLimits = field(default_factory=StorageLimits)

    @classmethod
    def from_env(cls) -> Settings:
        raw = os.getenv("BOOKMARKS_TOKENS_JSON", "{}")
        try:
            tokens = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError("BOOKMARKS_TOKENS_JSON must be a JSON object") from exc
        if not isinstance(tokens, dict) or not tokens:
            raise RuntimeError("Configure BOOKMARKS_TOKENS_JSON with at least one account")
        if any(not isinstance(k, str) or not k or len(k) > 100 or
               not isinstance(v, str) or not v.isascii() or not 32 <= len(v) <= 1024 or
               any(not 33 <= ord(c) <= 126 for c in v) for k, v in tokens.items()):
            raise RuntimeError("Account IDs must be nonempty and tokens 32–1024 ASCII non-space characters")
        if len(set(tokens.values())) != len(tokens):
            raise RuntimeError("Each account must have a distinct token")
        model = os.getenv("BOOKMARKS_AI_MODEL")
        base = os.getenv("BOOKMARKS_AI_BASE_URL")
        embedding = os.getenv("BOOKMARKS_EMBEDDING_MODEL")
        if bool(base) != bool(model or embedding):
            raise RuntimeError("Set BOOKMARKS_AI_BASE_URL and at least one model, or neither")
        if base:
            try:
                if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in base):
                    raise ValueError()
                url = urlsplit(base)
                _ = url.port
                if url.scheme not in {"https", "http"} or not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment:
                    raise ValueError()
                if url.scheme == "http":
                    try:
                        loopback = ipaddress.ip_address(url.hostname).is_loopback
                    except ValueError:
                        loopback = url.hostname == "localhost"
                    if not loopback and os.getenv("BOOKMARKS_ALLOW_INSECURE_MODEL_HTTP") != "1":
                        raise ValueError()
            except ValueError:
                raise RuntimeError("Model endpoint must be HTTPS or loopback HTTP; explicit trusted LAN opt-in required") from None
        return cls(Path(os.getenv("BOOKMARKS_DATABASE", "data/bookmarks.sqlite3")), tokens,
                   base, os.getenv("BOOKMARKS_AI_API_KEY"), model, embedding, StorageLimits.from_env())
