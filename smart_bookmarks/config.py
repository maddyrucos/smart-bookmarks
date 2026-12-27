from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
import ipaddress


@dataclass(frozen=True)
class Settings:
    database: Path
    tokens: dict[str, str]  # owner ID -> bearer token
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_model: str | None = None
    embedding_model: str | None = None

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
                   base, os.getenv("BOOKMARKS_AI_API_KEY"), model, embedding)
