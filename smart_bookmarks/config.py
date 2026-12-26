from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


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
               not isinstance(v, str) or not v.isascii() or len(v) < 32 or
               any(c.isspace() for c in v) for k, v in tokens.items()):
            raise RuntimeError("Account IDs must be nonempty and tokens >=32 ASCII non-space characters")
        if len(set(tokens.values())) != len(tokens):
            raise RuntimeError("Each account must have a distinct token")
        model = os.getenv("BOOKMARKS_AI_MODEL")
        base = os.getenv("BOOKMARKS_AI_BASE_URL")
        embedding = os.getenv("BOOKMARKS_EMBEDDING_MODEL")
        if bool(base) != bool(model or embedding):
            raise RuntimeError("Set BOOKMARKS_AI_BASE_URL and at least one model, or neither")
        return cls(Path(os.getenv("BOOKMARKS_DATABASE", "data/bookmarks.sqlite3")), tokens,
                   base, os.getenv("BOOKMARKS_AI_API_KEY"), model, embedding)
