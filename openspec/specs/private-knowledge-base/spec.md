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
candidate ranking before global candidate truncation. Semantic fallback MUST be
explicit when the configured model is unavailable, no index exists or the
10,000-chunk exact scan limit is exceeded.

### Background refresh
HTTP refresh SHALL queue work and return 202 without fetching a site or calling
an AI model. The worker SHALL process only configured owner IDs and fenced
leases; a valid current lease MUST NOT be stolen. Last successful snapshots
remain searchable when refresh fails. Query-bearing URLs SHALL remain saved
metadata but MUST NOT be transmitted by the fetcher, including redirects or
legacy queued links. Existing content is not retroactively erased on upgrade.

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
