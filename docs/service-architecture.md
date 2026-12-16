# Protected Document Service Architecture

Last updated: 2026-10-10

This document describes the protected document service.

## Overview

The service is a static frontend backed by a serverless gateway:

- Static assets are built by GitHub Actions and deployed as a public site artifact.
- The browser calls the gateway for authentication, search-adapter requests, analytics, and private file downloads.
- Private binaries, cache objects, custom access records, audit files, and analytics events live in object storage.
- The production account store is explicitly selected with `ACCOUNT_STORE_MODE=supabase`.
- In production, missing or failing account-store configuration rejects account and authorization requests instead of falling back to legacy object-storage indexes.

```mermaid
flowchart LR
  U["Browser"] --> S["Static site"]
  S --> API["Serverless gateway"]
  API --> OBJ["Object storage<br/>private files / cache / analytics"]
  API --> ACC["Account store<br/>users / entitlements"]
  API --> SRC["Source adapters<br/>proxied or cached"]
  GHA["GitHub Actions"] --> S
  GHA --> OBJ
```

## Core Components

| Component | Role |
| --- | --- |
| Static site | Search UI, document detail views, account UI, and admin/operator tools. |
| Gateway | Validates access, proxies selected requests, records events, and streams private files. |
| Object storage | Stores private binaries, cached adapter output, audit records, and analytics. |
| Account store | Authoritative users, subscriptions, item-level grants, and usage records. |
| Build scripts | Generate catalogs, indexes, static assets, and storage sync plans. |

## Data Boundary

The static artifact contains metadata, filtered search text, normalized titles, and UI assets. Private file bytes are served through the gateway.

## Private File Access

Private files are returned only by the gateway. The gateway checks at least one valid authorization path before streaming the file:

- an authenticated account with an active role or entitlement;
- a shared access phrase;
- a derived one-item access code;
- an administrator-created custom grant.

The gateway rechecks authorization immediately before sending the file body.

## Derived Access-Code Mechanism

Single-item access codes are deterministic, secret-backed identifiers. They are not stored in plaintext.

```text
raw = HMAC_SHA256(ACCESS_SECRET, ACCESS_DOMAIN + ":" + item_id)
code = BASE32(raw)[0:12]
display = group(code, 4, "-")
```

Rules:

- `ACCESS_SECRET` is stored only as a secret.
- `ACCESS_DOMAIN` is a private message-domain prefix and must not be reused for sessions, admin tools, captcha, or webhook verification.
- `item_id` is the stable internal identifier for the private file.
- Only the truncated, grouped code is shown to operators or users.
- Rotating `ACCESS_SECRET` changes all derived codes.

This is an access-code derivation scheme, not reversible encryption. The file itself remains private because the object is stored outside the public artifact and is served only after gateway authorization.

## Token Separation

User sessions, captcha tokens, administrator utility tokens, and webhook validation use separate HMAC message domains. Administrator tokens also verify explicit `kind`, `aud`, and `version` fields so they cannot be accepted as user tokens.

## Account Store Mode

`ACCOUNT_STORE_MODE` must be set explicitly:

| Mode | Intended Use |
| --- | --- |
| `supabase` | Production account and entitlement authority. |
| `r2` | Local tests or controlled migration work only. |

Production requires both the account-store URL and service-role credential. Partial configuration fails closed. In production mode, legacy object-storage account indexes are not used as an automatic fallback.

## Object Storage Layout

Prefixes are implementation details, but the storage model is:

| Area | Contents |
| --- | --- |
| Private files | Current downloadable binaries. |
| Adapter cache | Cached source-adapter search results and prepared files. |
| Account records | Custom grants, backups, audit logs, disabled states, and migration-only legacy records. |
| Analytics | Search, open, download, and delivery events. |
| Build cache | Files cached for admin/operator workflows. |

Capacity controls may archive old private binaries while keeping metadata searchable.

## Search Index Policy

- Metadata can be public if it has been normalized and approved.
- Full-text search fragments should be size-limited and filtered before publication.
- Historical text can be split into lazy-loaded shards so the browser does not fetch everything at first paint.
- Archived items can remain searchable as metadata-only records, while downloads continue to require gateway authorization.
- Extracted chart descriptions follow the incremental, hash-deduplicated pipeline in
  [Chart Search Architecture](chart-search-architecture.md); public chart records use
  opaque image ids and catalog report ids, never private filesystem or object paths.

## Source Adapter Policy

Public UI labels should stay generic, for example:

- primary collection;
- auxiliary collection;
- high-authority collection;
- external source adapter.

The browser should use the unified detail page and the gateway for protected flows.

Metadata-only supplemental leads use the opaque-ID and redaction contract in
[Supplemental Source-Lead Adapter](source-lead-adapter.md). Upstream locations,
brands, private locators, and contact values remain deployment secrets; public
responses expose only neutral labels and contact-only detail pages.

## Engagement And Publication Extensions

- The 30-day Course gate and privacy-preserving attribution are
  defined in [Engagement, Analytics, and Course Access](engagement-analytics-course-architecture.md).
- For activation and historical balances, see
  [Daily check-in feature flag](reward-engagement-v2-architecture.md).
- Blog persistence, title SEO, cover handling, and private hostname
  materialization are defined in [Blog SEO and WeChat Output Contract](blog-seo-wechat-output.md).
- Chart descriptions and image-hash checkpoints are defined in
  [Chart Search Architecture](chart-search-architecture.md).
- Registered-user report discovery and the 30-day member Course recommender are
  defined in [Report Chat and Course Recommendation RAG](report-chat-rag-architecture.md).

## Hosting And Public-Identity Boundary

The production hostname is served by an edge Worker backed by immutable object
storage releases. It must not be configured as a GitHub Pages custom domain.
Public source uses neutral placeholders; the production hostname, support
identity, source origins, and deny-list markers are materialized only from
encrypted deployment configuration in the short-lived Actions workspace.

`check_public_identity.py` runs before public commits and again against the
materialized release boundary. Workflow logs, artifacts, committed archives,
and public API responses must not contain private deployment values. Static
completeness and identity checks run before deployment; the active route and
the exact catalog release are verified before refreshed public data is
committed or older static releases are pruned.

## Published Catalog Continuity And Atomic Release

The active published catalog is the continuity baseline. A fresh repository
checkout alone is insufficient because source storage can stop listing older
PDFs while the live service still owns their metadata and available files.
Before the additive Dropbox scan, release preparation reads the active
release's immutable runtime catalog, verifies its manifest/hash, and requires
exact agreement with the captured public catalog. It inherits exact IDs,
source-date memberships and archive state. Newly inherited available PDFs are
verified against private storage before they are marked synced; inheritance
does not turn public metadata into an unverified download claim.

Two mandatory checks preserve that baseline: one after the Chinese build and
one after final locale assembly before upload. They reject missing IDs,
regressed PDF availability, lost date memberships and reversed archive state.
Ordinary refresh does not delete older PDFs. An explicit manual historical
recovery release can add absent IDs while retaining the active state of every
ID already published. Optional title translation reuses verified seed/cache
entries, prioritizes new sources and has a 180-second model budget; unfinished
titles remain original and uncached for the next attempt.

The static candidate and immutable runtime catalog/password rules come from
the same build. A static manifest binds the runtime release ID, prefix and
runtime tree hash; pre-cutover checks also require equal catalog/rules hashes
and sizes. The edge switch selects that exact release for both public static
discovery and gateway runtime data. Post-cutover acceptance compares immutable
and public catalog bytes, preview/full discovery parity, runtime release ID,
versioned-data verification, count and update identity. A failed acceptance
restores the captured prior edge release and verifies the restored data.

Only eligible publications enter the shared non-cancelling production lock;
disabled/ineligible triggers use isolated groups. Failed automatic English or
extended review cannot leave its environment wait holding that lock forever:
cleanup rejects the exact failed candidate, or cancels only its verified run
before cutover when review rejection is unavailable. It does not grant
approval, cancel an unrelated run, or terminate a legitimate manual review.
Manual resume retains fresh protected approval and the original immutable
candidate. Locale admission stays bound to each candidate's source generation
and accepted content; language support alone does not prove a live locale.

The 2026-10-10 accepted Chinese release contains 14,760 IDs, all 119 selected
October 8–9 sources and both prior catalog baselines without retention
regression. Separately, 118 accepted Chinese Blog bodies passed live canonical
and content-hash checks. These facts do not establish every historical article
cohort, OCR delivery or every supported language publication. See
[automation pipeline](pipeline-overview-v2.md),
[immutable runtime data](neutral-runtime-data-versioning.md),
[WeChat recovery](wechat-pipeline-recovery.md), and
[locale refresh reliability](locale-refresh-reliability.md).

## Static Response Caching And Validators

Each edge deployment binds one immutable object-storage prefix, while public
URLs remain stable across releases. Workers Caching is disabled in the generated
Wrangler configuration. The canonical-host gateway must execute before a
representation is selected, so an alias redirect cannot be replayed for the
canonical hostname through a shared cache key. The `/api` service-binding branch
passes the gateway response through unchanged; a more specific API route can
also reach the gateway directly. Private and `no-store` API policies remain
under gateway control.

The static host applies cache policy at response time instead of trusting
upload-time object metadata. Browser and edge policy are deliberately
separated: `Cache-Control` contains browser freshness, while
`Cloudflare-CDN-Cache-Control: no-store` prevents shared edge response reuse.
The `edge` TTL constants in the source are not the active response policy.
An actual network request for a static file therefore invokes the gateway;
browser cache hits do not. Moving immutable assets to direct static serving
requires separate verification of host canonicalization and release identity.

- HTML has a one-minute browser freshness window.
- Catalog, configuration, manifest, and search JSON use five-minute browser
  freshness windows. Explicit client `no-store` fetches bypass that browser cache.
- JavaScript, CSS, fonts, and images with a content hash in the path or a
  `v=<content-hash>` query are cached for one year with `immutable`. Only real
  hexadecimal content versions receive this policy.
- Unversioned assets keep a short cache window because the public URL can point
  to a different object after the next release switch. XML and text discovery
  documents also use bounded caching so crawlers see fresh feeds and sitemaps.

The host publishes storage ETags and `Last-Modified`, implements weak
`If-None-Match` comparison for GET and HEAD, gives `If-None-Match` precedence
over `If-Modified-Since`, and returns bodyless `304` responses. Byte ranges keep
`206`, `Content-Range`, and full-object-length semantics; unsatisfiable ranges
return `416` with `bytes */<size>`. `If-Range` uses strong ETag comparison or
the advertised HTTP-date precision: a matching validator permits `206`, while
a stale, weak, or invalid validator ignores the range and returns the complete
`200` representation. Range syntax is validated against object metadata before
the object read, so a storage read failure is never misreported as `416`. HEAD
always describes the complete selected representation, and a missing URL never
turns the range of `404.html` into a successful partial response.

Every release build requires a non-empty `catalog_preview.json`. After route
verification, the workflow downloads both the preview and complete catalog
through the production origin using the new release identifier. Local and live
pairs must agree on schema/update version, total item count, and latest report
date, and both live payloads must exactly match their locally built summaries.

The API Worker deploy is completed before any static client release that
depends on a new API contract. Its deployment workflow polls the live
`/api/health` route and verifies the active check-in flag and tests the configured
responses. Redemption always returns HTTP 410. Anonymous Course and Chat requests still require authentication. Only after that smoke succeeds is
the neutral static release migrated and its preview/full catalog parity checked.

## Admin And Operator Tools

The admin surface can expose account, entitlement, analytics, and file-cache operations according to role. The operator surface should expose only the subset needed for daily operations.

Access edits use version fields such as `change_id` or `updated_at` so a stale editor cannot overwrite newer edits from another session. Limited-use grants should update counters with conditional writes.

## Request Volume Controls

- The admin hot-report preview loads one 60-row page. The full-list dialog
  fetches subsequent cursor pages only when the operator selects Load more.
  Generation changes restart the first page, and incomplete/duplicate pages
  cannot silently replace a complete collection.
- A users snapshot marked fresh with data does not trigger an immediate
  users-export request on opening the admin panel. Missing or stale snapshots
  still request current users; explicit refresh and account edits retain live
  verification.
- Concurrent authentication refreshes share work for the same session.
  Report-access and storage metadata initialization wait for that verification
  and discard superseded responses. Grants are not cached with a new TTL, and
  the download endpoint remains the final authorization authority.
- The shared analytics client combines synchronous events into envelopes of at
  most 20 events and 24 KiB, split by captured authorization identity. Leaving
  the page flushes queued events with keepalive. The API also accepts legacy
  single events, validates the entire envelope before persistence, and shares
  user/IP enrichment while preserving individual sanitized event records.
- Release preparation retains exact state and discovery-data checks without
  running the full public route matrix. Changed releases run one complete
  matrix before cutover and require three consecutive complete passes after
  cutover. Rollback, immutable release, content, and locale acceptance checks
  remain mandatory. With the current 37-request matrix, a healthy changed
  release uses 148 route probes instead of 333; unchanged runs avoid the former
  111 preparation probes. Other validation requests and failure retries are
  separate from these counts.

## Deployment Checks

Before publishing gateway changes:

1. Validate JavaScript syntax.
2. Run the relevant worker tests.
3. Confirm account-store schema and row-level access configuration.
4. Confirm required repository variables mark schema and data-audit completion.
5. Deploy the gateway before publishing frontend changes that depend on it.
