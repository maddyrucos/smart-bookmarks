# Private knowledge base

## Requirements

### Owner-scoped ingestion and search
The service SHALL authenticate an administrator-configured bearer token before
reading an API request body, reject invalid/duplicate credentials, and apply
single-process admission, request-byte and body-duration limits. Validation and
unexpected errors MUST NOT echo raw inputs or sensitive model responses.

Metadata-only pending and failed bookmarks SHALL be searchable by title and
tags, including data saved by the previous MVP on upgrade. Only saved page
content SHALL be evidence for generated or extractive answers. Lexical rankings
MUST NOT use another account's corpus statistics. For lexical and semantic
candidate retrieval, at most two chunks per bookmark SHALL survive each
bounded candidate ranking before final result truncation. Lexical work SHALL
be bounded by candidate count and a deadline, with explicit partial/deadline
metadata. Semantic fallback MUST be explicit when the configured model is
unavailable, no index exists, ingestion has reached its budget or the
10,000-chunk exact scan limit is exceeded. List results SHALL use a consistent
read snapshot for bookmark and tag metadata.

### Background refresh
HTTP refresh SHALL queue work and return 202 without fetching a site or calling
an AI model. The worker SHALL process only configured owner IDs and fenced
leases; a valid current lease MUST NOT be stolen. Last successful snapshots
remain searchable when refresh fails. Query-bearing URLs SHALL remain saved
metadata but MUST NOT be transmitted by the fetcher, including redirects or
legacy queued links. Existing content is not retroactively erased on upgrade.
Before each ingestion provider call the worker SHALL acquire the per-bookmark
cross-process dispatch lock and verify its current unexpired fenced lease.
DELETE SHALL share that lock and return conflict before removing a bookmark if
provider dispatch is active; success MUST prevent new provider calls by that
job. Other bookmarks SHALL remain writable while the call is active. The
operator SHALL be warned that transmissions already initiated, separate Q&A
requests, provider retention and backups cannot be revoked retroactively.

### Capacity
Global configurable SQLite main-file, free-disk reserve, FTS chunk and vector
chunk/serialized-byte budgets SHALL bound new ingestion. Before dispatching
embedding requests, check conservative capacity; recheck exact serialized
bytes/count inside the replacement transaction, excluding the existing index
for that bookmark. Capacity-limited vectors SHALL degrade to labeled lexical
snapshots. Failed text admission SHALL preserve the previous snapshot. No
schema upgrade SHALL silently erase preexisting over-budget data. OS quota and
WAL/backup headroom are independent mandatory deployment settings.

### Website and model trust boundaries
The public reader MUST validate every DNS answer, connect only to a validated
numeric address, verify TLS hostname, revalidate redirected URLs, limit
redirects/bytes and enforce the hard reader deadline. The reader MUST NOT
inherit operator/model secrets. The OS/network policy is an independent
deployment requirement; code alone MUST NOT be represented as an egress sandbox.
Provider destinations SHALL be administrator-selected HTTPS or loopback HTTP
unless explicit trusted-LAN HTTP opt-in is configured. Model response byte and
network time limits SHALL apply, with fallback on invalid or unavailable output.

### Evidence and privacy
Model-generated claims SHALL reference valid supplied source IDs or fall back
to extractive mode. Citation membership does not prove factual correctness or
entailment; users SHALL be warned to inspect source excerpts. Metadata-only
matches MUST NOT produce fabricated page evidence. No model is configured by
default. The operator SHALL understand that configured providers receive private
page/query data; do not log those inputs. The API SHOULD prefer POST search
over query-string search to avoid URL logging.

### Deployment
The supported scope is a private single-host, one API process/one worker pilot,
not public multi-tenant SaaS. Deploy behind private ingress/TLS, enforce independent
egress policies and filesystem limits, and use consistent SQLite backup and
tested restore procedures. Preserve owner scope, existing snapshots and vectors
during schema upgrade. Production sign-up, tenant isolation, comprehensive
erasure/retention, distributed quotas and ANN are out of MVP scope.

### Library interface
The self-hosted web UI SHALL provide a responsive bookmark library with
compact status and tag provenance, save/import controls, and a distinct
search/answer panel with visible source excerpts and degraded retrieval modes.
On small screens, a fixed bottom-right AI launcher SHALL open the same panel
as a native accessible modal rather than putting it after the bookmark list.
The launcher is available only for a connected account. Closing and reopening
retains the current session's question and response; Escape, explicit close,
and switching to the desktop layout return the panel without duplicate DOM
or private state. Account changes close it and clear all private content.
Local title/URL/tag and status filters MUST be explicitly scoped to the loaded
page; full collection search continues through the authenticated POST API.
The interface SHALL remain usable in light and dark system themes and via
keyboard without external assets or third-party scripts. Keep operational
copy concise while retaining warnings about secret URLs and AI evidence.

An account token SHALL be kept only in the current page's memory. Before a
successful connection, private operations SHALL be disabled. Switching or
disconnecting accounts MUST clear the page, filters, drafts, selected import
and results; stale async work MUST NOT populate the active view or submit a
file under a different account. Source and bookmark data MUST render as text
and only credential-free HTTP(S) links may be clickable.
