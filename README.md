# Smart Bookmarks

A private, self-hostable browser bookmark knowledge base. Save links, collect readable page text in the background, organize bookmarks with AI and manual tags, and ask questions with links back to the saved evidence.

This branch is a working, single-host MVP, not a production multi-tenant SaaS.

## Quick start (Python 3.11+)

Clone the repository:

```bash
git clone https://github.com/maddyrucos/smart-bookmarks.git
cd smart-bookmarks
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
python -m uvicorn smart_bookmarks.app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log --limit-concurrency 32
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000), paste the account token (the value for `igor` from the generated JSON), and connect. Add a public page URL, or use your browser's **Export bookmarks to HTML** menu and import the file. The interface supports Chrome/Chromium, Firefox and other browsers exporting Netscape bookmark HTML; folder hierarchy and browser metadata are not currently preserved. Unsupported/unsafe URL schemes are skipped; duplicate normalized URLs within the account are not imported twice.

Terminal 2 (background worker; activate the same virtual environment and set the same database/token environment variables):

```bash
python -m smart_bookmarks.worker
# Or drain the first 50 pending jobs and exit:
python -m smart_bookmarks.worker --once --max-jobs 50
```

The library has compact bookmark rows, tag and status badges, light/dark system themes and a separate Ask & search panel. On mobile, use the floating AI button in the lower-right corner to open the panel without scrolling past the library. Filters apply to the currently loaded page; **Find bookmarks** searches the collection. Tag colors and tooltips distinguish manual, AI and heuristic tags.

Pending bookmarks are collected by the worker, which polls a durable SQLite-backed queue. Use **Refresh** to see ingestion results, or **Fetch / refresh** to queue another attempt (HTTP 202). The worker is required; API requests never fetch websites. Failed pages can be retried manually. Only one job may own a bookmark's ingestion lease at a time; an abandoned lease expires and can be recovered. Previous successful snapshots remain searchable if a refresh fails. Deleting a bookmark deletes its text, tags and search index. A successful DELETE (204) fences future model calls from that ingestion job even if a fetch is still returning. If a model call is currently in progress, DELETE returns 409 and must be retried; no SQLite writer lock is held during the call. Already-started transmissions, independent Q&A requests, provider logs and backups cannot be retroactively revoked. Run both processes under the same dedicated account on one local POSIX filesystem.

### Import directly from Chromium (Chrome, Edge, Brave)

1. Start the backend and worker above.
2. Open `chrome://extensions` (or your browser’s equivalent), turn on **Developer mode**, choose **Load unpacked**, and select this repository’s `extension/` directory.
3. Open Smart Bookmarks from the extensions menu. Enter the backend origin and your account token.
4. Choose **Load bookmark preview**. Review the titles and full URLs, select the links you want to send, then choose **Import selected**. Nothing is selected by default. Allow access to your configured backend when prompted.
5. Keep the popup open until it reports the result. The backend imports in batches, deduplicates URLs, and queues eligible public pages for background ingestion. You can reopen the extension and repeat the import; it will not delete or overwrite existing bookmarks.

The extension requests bookmark-tree permission to display the preview and temporary permission to access the chosen backend. The browser may express that host permission more broadly than the exact port; the extension sends requests only to the exact origin you enter, refuses redirects, and attempts to revoke the permission after each import. Use HTTPS for any remote backend; local plain HTTP is allowed only on localhost and 127.0.0.1. The popup does not store backend credentials, send data until you click Import, access history/cookies/tab contents, or run background exports. Closing the popup can interrupt the import, but repeating it is safe. Review links before import. Query-bearing URLs may be saved but are never automatically fetched (including redirects). Private tokens can also occur in paths and titles, so exclude any URL or title containing secrets, account actions, invitation/login/reset links or private content. Query parameters remain in the private database and are visible only to the owner; do not save secrets merely because fetching is blocked.

This is additive, user-triggered import, not bidirectional synchronization; folder hierarchy and removal synchronization are not supported. The extension is not published to a browser store. Firefox and Safari can still use HTML export.

### Configure AI tagging and answers

Without a model Smart Bookmarks works offline after ingestion: it creates explicitly labeled `heuristic` tags and returns exact saved excerpts with source references. For genuine AI tags and synthesized answers configure an OpenAI-compatible *operator-selected* server (for example a local LM Studio or other compatible local server), using the server's model identifier:

```bash
export BOOKMARKS_AI_BASE_URL="http://127.0.0.1:1234/v1"
export BOOKMARKS_AI_MODEL="your-loaded-model-id"
# Only if your model endpoint requires authentication:
# export BOOKMARKS_AI_API_KEY="your-server-secret"
```

Set these in both service and worker environments before starting them. Remote model endpoints must use HTTPS. For deliberately trusted LAN HTTP (such as your own LM Studio), explicitly set `BOOKMARKS_ALLOW_INSECURE_MODEL_HTTP=1`; plaintext traffic is observable on that network. Never use that switch across the public Internet. The backend sends bookmark text to the configured model for tagging and selected excerpts for answering. Only enable a provider you trust with this private material; a local model avoids cloud API charges. The browser does not receive model credentials. Incorrect/incomplete structured responses cause a labeled extractive or heuristic fallback. A model's answer is not guaranteed factually correct: inspect its linked evidence. IDs are checked for membership; semantic entailment is not verified. Do not treat generated prose as a verified fact or instruction.

### Optional semantic and hybrid search

Configure an OpenAI-compatible provider with an embedding model:

```bash
export BOOKMARKS_AI_BASE_URL="http://127.0.0.1:1234/v1"
export BOOKMARKS_EMBEDDING_MODEL="your-loaded-embedding-model-id"
# Optional: BOOKMARKS_AI_MODEL and BOOKMARKS_AI_API_KEY as above.
```

The service and worker must use the same embedding configuration. An embedding model can be used without a chat model: answers remain extractive and tags heuristic in that case. When configured, the backend sends page text chunks to the operator-selected embedding service during ingestion and the question text during search. Use only a trusted provider; these are private data. Provider errors, invalid vectors, missing embeddings or an unconfigured endpoint fall back to FTS5. For existing bookmarks, use **Fetch / refresh** to index them under the selected model; changing models (or changing a model under the same ID) requires re-fetching/reindexing. A new endpoint/model ID never compares against vectors from an older endpoint/model ID.

Hybrid retrieval combines owner-scoped FTS5 matches ranked by weighted per-document term frequency (not shared corpus statistics) with cosine-ranked embeddings (a minimum similarity of 0.35 and reciprocal rank fusion), and uses exactly the same citations pipeline for both. Vectors are stored locally in SQLite, updated atomically with the new page snapshot and removed on deletion. Manual tags update lexical search without discarding page vectors. This MVP runs an exact vector scan for up to 10,000 indexed chunks per account/model; above that limit, search uses FTS5 without sending unnecessary query embeddings. New ingestion additionally enforces global chunk and serialized embedding-byte budgets. When an embedding budget is exhausted the lexical snapshot is saved and marked `semantic_limited`; later refresh can retry after capacity is available. Search/ask return explicit `retrieval.semantic` (`used`, `disabled`, `unavailable`, `no_index`, `limit_exceeded`, `partial_index`) and `retrieval.lexical` (`used`, `partial`, `deadline_exceeded`) statuses; the UI surfaces degraded retrieval. The bounded lexical candidate pool is ranked with a deadline, then the two-chunk-per-bookmark diversity cap is applied before result truncation; broad queries may return partial results, not an exhaustive rank. Semantic similarity is heuristic and not proof of relevance. For a larger public service, use an approximate-nearest-neighbor index such as pgvector and evaluate ranking against a labeled dataset.


### Storage and query capacity (same API and worker settings)

| Environment variable | Default | Scope |
| --- | ---: | --- |
| `BOOKMARKS_DB_MAX_MIB` | 512 | SQLite main file hard page cap + conservative write admission |
| `BOOKMARKS_DISK_RESERVE_MIB` | 128 | Minimum remaining disk + estimated write headroom |
| `BOOKMARKS_MAX_CHUNKS` | 50000 | All owners' FTS chunks, including metadata |
| `BOOKMARKS_MAX_EMBEDDING_CHUNKS` | 10000 | All owners/models' stored vectors (0 disables new vectors) |
| `BOOKMARKS_MAX_EMBEDDING_MIB` | 128 | Serialized vector/chunk/model byte budget (0 disables new vectors) |
| `BOOKMARKS_LEXICAL_CANDIDATES` | 2000 | Candidate pool for owner-local lexical ranking |
| `BOOKMARKS_LEXICAL_SECONDS` | 2 | Lexical SQLite and ranking deadline |

Admission uses a worst-case estimate before embedding, and rechecks actual bytes/counts atomically at replacement, excluding the previous version of the same bookmark. A failed text refresh preserves the last good snapshot. New saves over capacity return HTTP 507. SQLite `max_page_count` limits main-file growth, not WAL/SHM, backups, logs or other writers: **a dedicated filesystem quota and free-space monitoring remain mandatory**. Existing data over a newly lowered limit is preserved; delete/reindex with room or increase the limit deliberately after checking disk, never remove the live database. These are global capacity limits for trusted users, not per-tenant SaaS quotas.

## How it works

- FastAPI serves the browser interface and JSON API. Each request uses a bearer account token.
- Browser bookmark HTML exports are parsed without executing HTML; individual links are normalized and deduplicated.
- A background worker fetches public HTTP(S) pages, strips scripts/styles/navigation and extracts text; no browser cookies, logged-in/private pages, JavaScript rendering or active resources.
- SQLite stores bookmarks, fetch status/time, source URL, content, and tags with separate provenance: `manual`, `ai`, `heuristic`. A refresh replaces generated tags without overwriting manual tags.
- FTS5 indexes overlapping text chunks plus titles and tags for lexical retrieval, scoped by account. The **Find bookmarks** action searches metadata for not-yet-fetched or failed links; those metadata-only results cannot become page evidence in **Ask saved content**. Questions send only retrieved excerpts to the optional model; returned citation IDs must refer to the supplied evidence. When no evidence matches, the app does not ask a model to invent an answer.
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
| POST | `/api/bookmarks/{id}/ingest` | Queue re-fetch; 202 pending / 409 active lease / 422 query URL |
| PUT | `/api/bookmarks/{id}/tags` | Replace **manual** tags, `{"tags":["python","tutorial"]}` |
| DELETE | `/api/bookmarks/{id}` | Delete bookmark, content and index |
| POST | `/api/search` | Find bookmarks / excerpts, `{"q":"python"}` (preferred: no query in URL) |
| GET | `/api/search?q=python` | Legacy equivalent; disable access logging |
| POST | `/api/ask` | Ask a question, `{"question":"What did I save about Python?"}` |

Statuses: `pending`, `fetching`, `ready`, `failed`. Import is bounded (2 MiB / 2,000 distinct valid links), and each account is limited to 10,000 saved links. The JSON OpenAPI schema is at `/openapi.json`.

## Safety and scope

This MVP is designed for local, trusted operators. Do not expose it directly on the Internet. See the [private VPS deployment and recovery guide](docs/self-hosted-vps.md) before hosting, including network-level fetch isolation, TLS/access control and SQLite backups. Bearer tokens are provisioned by the administrator, not user registration; serve behind TLS and enforce authentication/rate limits before any wider rollout. SQLite is single-host storage, not a distributed tenant database. Keep backups private.

The fetcher validates URL scheme, credentials, port and host, rejects any private/link-local/loopback/reserved or unsafe IPv6 DNS answer, connects directly to a validated numeric IP (preserving TLS hostname verification), repeats validation on redirects, and caps redirects and downloaded bytes. A dedicated reader subprocess has a 17-second parent timeout including DNS, HTTP headers, body reads and extraction; socket inactivity timeouts remain an additional control. Deprecated IPv6 site-local and transition addresses are also rejected. The subprocess is not an OS security sandbox. Worker resource abuse, shared-index query timing, and unexpected network routes require network-level egress policies, quotas and stronger process/tenant isolation before a hostile multi-user deployment. No proxy environment or browser sessions are used. The application cannot access private bookmarked pages. Never import URLs or titles with secrets; query-bearing links are saved without being fetched, including query-bearing redirect targets. Path-only URLs can still be sensitive or cause actions. Only ingest pages you may lawfully collect and use; respect access requirements and site terms.

Hybrid retrieval and the optional browser extension are intentionally local-first MVPs; no ANN search, learned reranker or background browser sync yet. Model prompt injection protections limit output to structured labels/claims and verified source IDs; citations alone do not prove that the model's prose is supported. A production service should add stronger evidence evaluation, user registration/session management, quotas, sandboxed egress, async distributed jobs, richer extraction/deduplication and scalable vector retrieval. Bidirectional browser extension sync can later use the same authenticated API.

## Upgrade from the previous MVP

Stop both API and worker, make a consistent SQLite backup (see deployment guide),
then start the new version. Schema version 1 backfills FTS rows for bookmarks with no
saved page text; it does not rewrite existing content, generated tags or vectors.
The refresh API now returns 202 and needs the background worker. Existing query-bearing
bookmarks and their previously saved content are **not** erased automatically; review
and delete sensitive historical links or snapshots. The new reader refuses them even
if queued by an older release. Keep a backup for rollback; do not run old and new
workers simultaneously. A 1-process API and 1-process worker are required for admission
limits and SQLite resource predictability.

## Test

```bash
python -m unittest discover -s tests -v
python scripts/smoke.py  # disposable local server/worker/backup; no external traffic
node extension/popup.test.js
node tests/test_ui.js
```

Tests exercise the actual FastAPI API with a temporary database, fixture website content and mock local model outputs, with no paid API or external service. They also cover per-account isolation, redirect and DNS checks, duplicate imports, queue lease fencing, manual tag persistence, citation validation offline fallback, persisted hybrid retrieval and vector invalidation. The extension’s Node tests cover bookmark flattening, destination validation, HTML escaping and batching; UI tests reproduce account switching during a delayed private-file read and verify that no request is sent using another user’s token. The service-test workflow under `.github/workflows/` runs these checks.

### Browser smoke (optional)

This uses a temporary database containing only synthetic bookmarks, and no
worker or model services. Install the test-only browser dependency and run
the smoke against an installed Chromium/Chrome:
```bash
npm ci --prefix tests/browser --ignore-scripts
CHROMIUM_PATH="$(command -v google-chrome)" python tests/browser/run.py
```
Set `SB_UI_SCREENSHOTS` to an output directory for desktop/light and mobile/dark
screenshots. CI runs the same smoke on its Chrome browser.

## License

[MIT](LICENSE).
