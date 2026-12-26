# Smart Bookmarks

A private, self-hostable browser bookmark knowledge base. Save links, collect readable page text in the background, organize bookmarks with AI and manual tags, and ask questions with links back to the saved evidence.

This branch is a working, single-host MVP, not a production multi-tenant SaaS.

## Quick start (Python 3.11+)

Clone the repository and switch to the feature branch when testing this MVP:

```bash
git clone https://github.com/maddyrucos/smart-bookmarks.git
cd smart-bookmarks
git switch feature/knowledge-base-mvp
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Generate your private account token and keep it in a password manager. The following command generates a fresh token and configures the current shell; copy its output into your browser's token field later.

```bash
export BOOKMARKS_TOKENS_JSON="$(python -c 'import json,secrets; print(json.dumps({"igor":secrets.token_urlsafe(32)}))')"
printf '%s\n' "$BOOKMARKS_TOKENS_JSON"
export BOOKMARKS_DATABASE="$PWD/data/bookmarks.sqlite3"
```

To use the same persistent collection across restarts, load those **same** environment values from a secure local configuration. Never commit your token or database. One token is required per administrator-created account, and IDs are stable owner identifiers. Do not reuse tokens or hand out another user's token.

Terminal 1 (web service):

```bash
python -m uvicorn smart_bookmarks.app:create_app --factory --host 127.0.0.1 --port 8000
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000), paste the account token (the value for `igor` from the generated JSON), and connect. Add a public page URL, or use your browser's **Export bookmarks to HTML** menu and import the file. The interface supports Chrome/Chromium, Firefox and other browsers exporting Netscape bookmark HTML; folder hierarchy and browser metadata are not currently preserved. Unsupported/unsafe URL schemes are skipped; duplicate normalized URLs within the account are not imported twice.

Terminal 2 (background worker; activate the same virtual environment and set the same database/token environment variables):

```bash
python -m smart_bookmarks.worker
# Or drain the first 50 pending jobs and exit:
python -m smart_bookmarks.worker --once --max-jobs 50
```

Pending bookmarks are collected by the worker, which polls a durable SQLite-backed queue. Use **Refresh** to see ingestion results, or **Fetch / refresh** to ingest a single item immediately without a worker. Failed pages can be retried manually. Only one job may own a bookmark's ingestion lease at a time; an abandoned lease expires and can be recovered. Previous successful snapshots remain searchable if a refresh fails. Deleting a bookmark deletes its text, tags and search index.

### Configure AI tagging and answers

Without a model Smart Bookmarks works offline after ingestion: it creates explicitly labeled `heuristic` tags and returns exact saved excerpts with source references. For genuine AI tags and synthesized answers configure an OpenAI-compatible *operator-selected* server (for example a local LM Studio or other compatible local server), using the server's model identifier:

```bash
export BOOKMARKS_AI_BASE_URL="http://127.0.0.1:1234/v1"
export BOOKMARKS_AI_MODEL="your-loaded-model-id"
# Only if your model endpoint requires authentication:
# export BOOKMARKS_AI_API_KEY="your-server-secret"
```

Set these in both service and worker environments before starting them. The backend sends bookmark text to the configured model for tagging and selected excerpts for answering. Only enable a provider you trust with this private material; a local model avoids cloud API charges. The browser does not receive model credentials. Incorrect/incomplete structured responses cause a labeled extractive or heuristic fallback. A model's answer is not guaranteed factually correct: inspect its linked evidence.

## How it works

- FastAPI serves the browser interface and JSON API. Each request uses a bearer account token.
- Browser bookmark HTML exports are parsed without executing HTML; individual links are normalized and deduplicated.
- A background worker fetches public HTTP(S) pages, strips scripts/styles/navigation and extracts text; no browser cookies, logged-in/private pages, JavaScript rendering or active resources.
- SQLite stores bookmarks, fetch status/time, source URL, content, and tags with separate provenance: `manual`, `ai`, `heuristic`. A refresh replaces generated tags without overwriting manual tags.
- FTS5 indexes overlapping text chunks plus titles and tags for lexical retrieval, scoped by account. Questions send only retrieved excerpts to the optional model; returned citation IDs must refer to the supplied evidence. When no evidence matches, the app does not ask a model to invent an answer.
- Source text and derived answers are untrusted; the UI inserts text using safe DOM text properties, not HTML.

## API

Requests below require `Authorization: Bearer <account-token>` and JSON bodies where shown.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Liveness |
| GET | `/api/bookmarks?limit=50&offset=0` | List owner bookmarks |
| POST | `/api/bookmarks` | Save link, e.g. `{"url":"https://example.com","title":"Example"}` |
| POST | `/api/import` | Import browser export, `{"html":"<!DOCTYPE NETSCAPE-Bookmark-file-1>..."}` |
| GET | `/api/bookmarks/{id}` | Details, saved content, tags |
| POST | `/api/bookmarks/{id}/ingest` | Ingest/re-fetch now |
| PUT | `/api/bookmarks/{id}/tags` | Replace **manual** tags, `{"tags":["python","tutorial"]}` |
| DELETE | `/api/bookmarks/{id}` | Delete bookmark, content and index |
| GET | `/api/search?q=python` | Matching excerpts |
| POST | `/api/ask` | Ask a question, `{"question":"What did I save about Python?"}` |

Statuses: `pending`, `fetching`, `ready`, `failed`. Import is bounded (2 MiB / 2,000 distinct valid links), and each account is limited to 10,000 saved links. The JSON OpenAPI schema is at `/openapi.json`.

## Safety and scope

This MVP is designed for local, trusted operators. Do not expose it directly on the Internet. Bearer tokens are provisioned by the administrator, not user registration; serve behind TLS and enforce authentication/rate limits before any wider rollout. SQLite is single-host storage, not a distributed tenant database. Keep backups private.

The fetcher validates URL scheme, credentials, port and host, rejects any private/link-local/loopback/reserved or unsafe IPv6 DNS answer, connects directly to a validated numeric IP (preserving TLS hostname verification), repeats validation on redirects, and caps redirects and downloaded bytes. Socket timeouts are best-effort; slow DNS/header responses and worker resource abuse also require network-level egress policies and process isolation before a hostile multi-user deployment. No proxy environment or browser sessions are used. The application cannot access private bookmarked pages. Never import URLs with sensitive query tokens or secrets. Only ingest pages you may lawfully collect and use; respect access requirements and site terms.

Lexical retrieval is deliberately simple; no embeddings/reranker or browser extension yet. Model prompt injection protections limit output to structured labels/claims and verified source IDs; citations alone do not prove that the model's prose is supported. A production service should add stronger evidence evaluation, user registration/session management, quotas, sandboxed egress, async distributed jobs, richer extraction/deduplication and vector/semantic retrieval. Browser extension sync can then use the same authenticated API.

## Test

```bash
python -m unittest discover -s tests -v
```

Tests exercise the actual FastAPI API with a temporary database, fixture website content and mock local model outputs, with no paid API or external service. They also cover per-account isolation, redirect and DNS checks, duplicate imports, queue lease fencing, manual tag persistence, citation validation and offline fallback. See existing PR review workflows under `.github/workflows/`; this MVP adds a separate service-test workflow.

## License

[MIT](LICENSE).
