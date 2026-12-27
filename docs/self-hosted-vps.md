# Private VPS deployment / Частный VPS

## Deployment decision

This is a **private single-host pilot**, not a public registration service. One
trusted operator, administrator-provisioned accounts, one API process and one
worker process. SQLite, a shared FTS index and static bearer credentials are
intentional limits. Do not install an extension with a default public backend,
publish a shared account token, or allow anonymous external traffic. Prefer VPN
or SSH port-forward access; add TLS at the reverse proxy if a remote browser or
extension connects. A VPN alone does not make the extension accept plain HTTP.

### 1. Dedicated service user and secret configuration

Use a dedicated non-root service account (e.g. `smartbookmarks`), not a general
login user. Install an audited release from a fixed commit into an application
directory, run `python3 -m venv .venv && .venv/bin/pip install -e .` as a deployment
user, and keep application source/venv read-only for the running service. Store
data in a dedicated directory (0700), database/WAL/SHM private (0600), and
configuration outside the repository. Use a unique random 32-byte token for
each stable account ID. For an administrator shell, generate and save once:

```bash
umask 077
python3 -c 'import json,secrets; print("BOOKMARKS_TOKENS_JSON=" + json.dumps({"owner":secrets.token_urlsafe(32)}))' > bookmarks.env
printf '%s\n' 'BOOKMARKS_DATABASE=/var/lib/smartbookmarks/bookmarks.sqlite3' >> bookmarks.env
chmod 600 bookmarks.env
```

Use a systemd `EnvironmentFile` with the raw line above (do not blindly
`source` it as shell code: JSON quoting differs). A systemd manager loads the
file before dropping privileges. Alternatively export values explicitly in a
trusted local shell. Do not print or collect tokens in logs; retrieve the token
into your password manager manually. Use a separate secret file for each service
if desired, same database/model and account map in both. Rotate a compromised
token by stopping both, replacing only that account's token, restarting both;
the old token must yield 401. Removing an account from the map disables its
access and worker processing but does **not** delete its data. Account erasure
and full secret lifecycle need dedicated tooling before broader rollout.

### 2. Run as persistent services

Example `smartbookmarks-api.service` (adapt paths/user before installing):

```ini
[Unit]
Description=Smart Bookmarks private API
After=network-online.target
[Service]
Type=simple
User=smartbookmarks
Group=smartbookmarks
WorkingDirectory=/opt/smartbookmarks
EnvironmentFile=/etc/smartbookmarks/bookmarks.env
ExecStart=/opt/smartbookmarks/.venv/bin/python -m uvicorn smart_bookmarks.app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log --limit-concurrency 32 --timeout-keep-alive 5
Restart=on-failure
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/smartbookmarks
MemoryMax=768M
TasksMax=64
[Install]
WantedBy=multi-user.target
```

Worker: same unit template/name `smartbookmarks-worker.service`, replacing
`ExecStart` with
`/opt/smartbookmarks/.venv/bin/python -m smart_bookmarks.worker`.
No external ingress for the worker. Use controlled upgrade windows; stop both,
back up, upgrade, run tests and start both. Monitor CPU/RSS and lower process
limits only after a realistic collection-size test. One API process has
in-memory admission: eight active API calls total, two per account; two
concurrent search/ask calls globally, one per owner; 120 API calls/minute and
12 search/ask calls/minute per account. Auth is checked before body reading;
a 10-second body deadline and byte caps are applied. SQLite and trusted model
operations can still consume resources; these are not distributed limits.

### 3. HTTPS reverse proxy and network boundaries

Prefer a private VPN and HTTPS with a trusted certificate. Bind API to loopback;
firewall inbound 8000 entirely. A proxy should listen only on a private/VPN
interface if possible and deny all unapproved clients. Example **partial** Nginx
config, replace placeholder private interface, domain, access list and certificate
paths; validate with `nginx -t` before applying:

```nginx
# http {} context
limit_req_zone $binary_remote_addr zone=sb_ip:10m rate=10r/s;
limit_conn_zone $binary_remote_addr zone=sb_conn:10m;
server {
    listen 10.77.0.1:443 ssl;
    server_name bookmarks.example.test;
    ssl_certificate /etc/ssl/private/bookmarks-fullchain.pem;
    ssl_certificate_key /etc/ssl/private/bookmarks-key.pem;
    allow 10.77.0.0/24;
    deny all;
    access_log off;
    error_log /var/log/nginx/smartbookmarks-error.log crit;
    client_header_timeout 10s;
    client_body_timeout 10s;
    client_max_body_size 64k;
    limit_req zone=sb_ip burst=20 nodelay;
    limit_conn sb_conn 8;
    location = /api/import {
        client_max_body_size 13m;
        proxy_pass http://127.0.0.1:8000;
        proxy_request_buffering off;
        proxy_read_timeout 75s;
    }
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_request_buffering off;
        proxy_read_timeout 75s;
    }
}
```

The example is not an applied firewall or certificate. TLS termination must
not log bearer headers, queries, bodies or provider data; legacy GET search
contains a private query in its URL. Error logs may still contain request details
depending on proxy settings; restrict/rotate them and verify with synthetic URLs.
Check that a non-VPN client cannot reach either API or reverse proxy. Do not
reuse this config as a public SaaS ingress.

**SSRF defense in depth is mandatory before remote pilot.** The application
validates each DNS result, rejects private/link-local/loopback/reserved and IPv6
transition destinations, dials a numeric IP without a second DNS lookup,
revalidates every redirect, and bounds the child reader at 17 seconds.
It rejects query-containing links before DNS/HTTP, even after redirect.
But public IPs may still route to a host-owned admin service, NAT hairpin,
cloud infrastructure or private routes. The reader subprocess strips inherited
environment secrets, but shares the worker's OS identity and network privileges.

Before enabling automatic fetch on a VPS:

- Put fetch/worker outbound traffic in a separately enforced network namespace
  or firewall policy. Permit DNS only to trusted resolver(s); public TCP 80/443
  only; deny private, loopback, link-local, multicast, reserved, carrier-grade
  NAT, metadata/control-plane IPs, the host's public/private addresses, and any
  infrastructure networks. Deny IPv6 entirely unless the same policy is
  implemented and tested for IPv6.
- Model endpoints are operator-controlled, not supplied by bookmarks. The API
  needs model egress only. A worker that uses a private model requires a narrowly
  scoped endpoint exception. For stronger isolation, put the reader in a
  separate sandbox/service without model privileges and the model client in
  a separate network policy. Current reader subprocess is **not** that sandbox.
  If policy can't enforce this safely, use local offline/heuristic mode and
  avoid opening automatic fetch to other users. Do not make a blanket LAN
  exception or permit unrestricted outbound proxying.
- Test from the *actual* service identity/network policy using synthetic destinations:
  no cloud metadata, loopback, host control plane or private services reachable;
  mixed DNS answers and redirects blocked; allowed synthetic public text fetch
  within limits. Never probe real metadata credentials. The app tests simulate
  DNS/redirect/proxy attacks; actual VPS firewall behavior has not been tested.

Query-bearing URLs are saved privately, not transmitted by the reader. A
path/title may still contain a secret or a side-effecting GET link, so import
only links whose retrieval you accept. No logged-in pages, cookies, browser JS,
active resources, remote scripts or encoded web bodies.

### 4. Model privacy, disk and operations

Default to no AI model (heuristic tags + extractive answers). A remote
OpenAI-compatible provider can receive saved text, page titles, queries and
selected excerpts. Do not configure one until its confidentiality, data
retention, jurisdiction and pricing satisfy your use case. Private local LM
Studio works on loopback; a deliberately trusted LAN HTTP provider requires
explicit `BOOKMARKS_ALLOW_INSECURE_MODEL_HTTP=1` and sends private text in
plaintext. Remote HTTPS is preferred. Do not share API keys with extension
users. Responses have a 30-second request deadline, no redirects and caps
(128 KiB chat / 16 MiB embeddings), and fall back when unavailable. The exact
vector scan supports at most 10,000 indexed chunks per account/model;
`retrieval.semantic=limit_exceeded` explicitly indicates lexical fallback.
No entailment guarantee: models can still hallucinate or obey malicious source
instructions despite valid source IDs. Treat answers as drafts; verify excerpts.

Protect SQLite with a dedicated data disk or filesystem quota, private backups
and alert when free space <20%; monitor DB/WAL size, pending/failed jobs,
oldest pending age, RSS, errors and model request rate/cost. Set the same storage
variables on API and worker (see [README capacity table](../README.md#storage-and-query-capacity-same-api-and-worker-settings)).
The default main SQLite cap is 512 MiB, disk reserve 128 MiB plus estimated
write headroom, global FTS chunks 50,000, global vectors 10,000 and logical
embedding budget 128 MiB. Estimates are conservative; new vector work is
skipped when it cannot fit, and actual serialized bytes/count are checked
again in the write transaction. Refresh atomically replaces the old index;
failed text refresh retains the last good snapshot. The API reports 507
when saving exceeds capacity. `semantic_limited` and `partial_index` identify
partial semantic indexing; lexical candidate cap/deadline are exposed in
`retrieval.lexical`. Legacy databases above the configured cap are not erased;
check size before upgrade and choose capacity that fits, then reclaim disk
only during a planned maintenance window with a verified backup. The SQLite
main page cap does **not** limit WAL, SHM, temporary files, backups or other
processes; the disk reserve is best-effort admission, not a filesystem quota.
Bound the entire data directory, keep extra reserve for checkpoints/restores,
and benchmark representative collections before increasing defaults.

Use a local filesystem supporting POSIX flock (Linux/macOS; no NFS/shared
cluster storage), and keep the database and adjacent private dispatch-lock
folder owned by the same dedicated account. Never delete or recreate the lock
folder while either process runs. DELETE returns 409 while a job is dispatching
an AI request; retry after the bounded provider call. A 204 fences future
provider dispatch by that ingestion job. It cannot revoke already-started
network requests or provider storage, separate Q&A operations or backups.
Test delete/refresh with your own synthetic fixture before pilot rollout.

Start with one trusted account. Never grant another tenant access to filesystem
or model logs. A missing worker leaves pending jobs; `/health` only reports HTTP
liveness, not ingestion or provider readiness.

### 5. Consistent SQLite backup and recovery

Do not copy the open main DB file alone in WAL mode. Prefer a stopped snapshot
or the SQLite backup API. Example (run as the dedicated account/admin with
private backup directory, **new** backup path each time):

```bash
umask 077
python3 - /var/lib/smartbookmarks/bookmarks.sqlite3 /secure-backups/bookmarks-YYYYMMDD.sqlite3 <<'PY'
import os, sqlite3, sys
from pathlib import Path
source, target = map(Path, sys.argv[1:])
assert source.is_file()
fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
os.close(fd)
with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
    src.backup(dst)
    assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
PY
```

Encrypt off-host backups using a separate recovery key; retain only necessary
versions (e.g. 7 daily and 4 weekly), keep configuration/credentials separately
and do not restore obsolete tokens by accident. Test restoration into an
isolated directory and synthetic smoke/health before trusting a backup. Stop API
and worker before replacing the DB; move old DB/WAL/SHM aside together, restore
the verified backup with 0600 permissions, start matching release and verify
owner isolation and queue state. Do not reuse stale WAL with restored DB.
Deleting a bookmark removes logical data/index/vectors, not necessarily
historical SQLite pages/WAL or backups; this is not cryptographic erasure.
Define retention and a backup deletion procedure before external users.

### Public service blockers remaining

No production multi-tenant identity/session lifecycle, signup/abuse controls,
distributed quotas/jobs, tenant-isolated storage/search timing or legal/privacy
onboarding. No independent reader OS sandbox or verified VPS egress policy,
production backup restore drill, capacity benchmark, browser-store review or
real-model evaluation. Before public service, add those controls, robust
account erasure/retention, scalable retrieval (pgvector/ANN or equivalent) and
measured relevance/evidence support. Do not advertise end-to-end encryption or
factually verified answers.

## Кратко (RU)

- Один доверенный владелец, VPN + HTTPS, backend только на loopback. Не публикуйте
  порт FastAPI и не раздавайте общий bearer token. Один API и один worker.
- До обновления остановите оба процесса и сделайте согласованную SQLite-копию;
  миграция версии 1 добавляет поиск по метаданным и не меняет сохранённые тексты.
  Кнопка Fetch / refresh теперь ставит задачу в очередь; без worker она не выполнится.
- URL с query-параметрами сохраняются, но никогда не запрашиваются автоматически.
  В старой базе ранее загруженный текст остаётся: проверьте и удалите чувствительные
  ссылки. Секреты могут быть и в путях/заголовках.
- Проверьте egress на реальном VPS: запрет внутренних, облачных и собственных
  адресов; отдельный рабочий контур, ограниченный доступ к модели. Программный
  DNS/IP-пиннинг не заменяет firewall или отдельный sandbox.
- AI-провайдеру передаётся частный текст и запросы. По умолчанию модели нет;
  HTTPS удалённо, LAN HTTP только с явным согласием. Ссылки на источники не
  подтверждают истинность вывода модели.
- Следите за размером DB/WAL, свободным диском, очередью и модельными расходами.
  Храните зашифрованные резервные копии и тренируйте восстановление отдельно.
  Публичный SaaS пока не готов.
