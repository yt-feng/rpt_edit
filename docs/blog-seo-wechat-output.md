# Blog SEO and WeChat Output Contract

Last updated: 2026-10-10

This document records the public Blog title contract and the private-runtime
boundary used by WeChat publishing.

## Publication data flow

The daily source workflows generate temporary WeChat draft payloads. After a
draft has been accepted, `update_blog_archive_from_wechat_drafts.py` passes the
payload through the Blog HTML allow-list, derives a content fingerprint, merges
duplicates, and commits only normalized public records under
`portal_suite/data/blog_archive/YYYYMMDD/<fingerprint>.json`. The archive record
contains the editorial title, digest, sanitized HTML, normalized source label,
publication dates, and stable slug. It never contains the temporary payload
path, private object locator, API credential, or deployment hostname.

`neutral-edge-cutover.yml` reads the archive into the static build, hashes the
output, incrementally updates the inactive A/B storage slot, verifies the full
slot, and atomically switches the edge Worker. Unchanged objects are not written
again. The routine schedule is 09:30, 13:30, 17:30, and 21:30
Asia/Shanghai. The source workflows normally run at 02:00 (primary report
batch), 06:00 (institutions), 06:30 (consulting), and 06:45 (ARK), so later edge
refreshes naturally pick up the committed articles.

Archive writes are fingerprint-idempotent. Each workflow pushes with a rebase
retry helper, allowing concurrent source jobs to preserve one another's
shards. A missed day can be recovered by rerunning its source workflow or by
materializing its retained draft payload and running the archive updater;
rebuilding the edge release never deletes older archive shards.

### MinerU and OCR provenance through delivery

Normal Daily processing prefers MinerU. If article shards are incomplete, the
workflow first resumes accepted MinerU tasks and verified durable results; an
actual recovery failure enables the ordinary OCR backup. Both verified source
editions enter `recover-report-article-delivery.yml`, which generates only
missing source-bound articles and then uses the same WeChat upload and public
archive contracts. The OCR input is complete, hash-bound page text, not an
already synthesized Market Views summary. OCR text, reconstructed figures and
translation caches keep their own provenance namespace.

The private handoff binds the original run and execution SHA, recovery run and
SHA, selected manifest, source bytes and expected report count. Generated
articles and accepted draft groups have additional body and group identities.
Public Blog records keep only the sanitized publication fields and safe
discovery provenance; original PDFs, raw OCR/MinerU output, provider responses,
private handoff locations and draft media IDs do not cross that boundary.

The recovery receipt accounts for all sources as accepted articles or explicit
title-policy exclusions. Body-generation failures are errors, not exclusions.
Accepted drafts must pass remote count/title/editorial-footer readback before
their payloads enter the archive. Retrying a website release reuses the archive
and publication request rather than repeating draft creation.

### What establishes public acceptance

After a recovered archive commit, the publication watcher stores a request
containing only public slugs and content hashes. It accepts a successful main
release only when that release contains the archive commit and every requested
live article has its exact canonical URL and complete body/reference digest.
Leading title normalization is allowed by the shared renderer; the remaining
body and final source footer stay inside the digest. Publication state survives
reruns, and a superseded queued release is followed only when its successor
contains the same archive commit.

The normal primary upload requests an incremental refresh after its archive
commit. A dispatch acknowledgement or green source run is not proof that Blog
pages are live. The final cutover must also pass its immutable runtime/static
binding and public acceptance. The catalog inherits the active published
catalog before the additive source scan, verifies inherited IDs before upload,
and switches the runtime and static catalog atomically.

For the 2026-10-10 verification, release run `38036944110` was independently
checked against all 118 accepted Chinese articles from source cohorts 261004,
261008 and 261009. HTTP status, canonical URL and complete body/reference hashes
matched for 118/118; the edge identity stayed unchanged across the check. This
is Chinese article acceptance. It does not establish real OCR fallback delivery,
missing historical cohorts, or all supported language publications. Track those
as separate source/locale receipts; see
[WeChat generation and recovery](wechat-pipeline-recovery.md).

## WeChat account routing

The primary Dropbox, institution, consulting, and ARK uploads share an
article-level rotation across KC桌面, TT与老葛, and 盘口观市. The private R2
routing ledger reserves each eligible article's destination by its source,
original report identity, and source date. Recovery uses the same assignment.
Images, cover media, draft creation, and readback use the assigned account.

Run **Verify existing WeChat drafts** with **Check draft API access** from the
WeChat runner before setting the `WECHAT_ROUTING_START_DATE` repository
variable. The variable takes the first Beijing publication date in
`YYYY-MM-DD` format. Dropbox batches use their source date plus one day.
Earlier batches use their original single-account delivery path. Each
successful delivery receipt records verified article counts by account.

Starting with the Beijing publication date 2026-12-02, each account's normal
edition uses three nonempty drafts and balances the article counts. Ten
articles become 3/3/4, and five become 1/2/2. One or two articles each get
their own draft. If one account has more than 24 articles, additional drafts
keep all articles in the edition and keep each group within eight articles.

The Daily publisher freezes its source plan for retries. The **Reconcile daily
WeChat drafts** workflow then checks the actual drafts for the same publication
day across Daily, Consulting, Institutions and ARK. It also runs after source
completion and at scheduled Beijing morning checks. A new delivery or a later
merge in the editor triggers the same grouping calculation. Already balanced
drafts keep their IDs. A replacement uses the live articles, including their
current covers, and is read back before its originals are removed. A missing
article or an unrelated article in a mixed draft needs investigation on that
account. Earlier editions retain their original grouping.

The readback workflow can regroup a selected publication day's remaining
receipt-bound drafts. It snapshots current draft content and editor changes
in private R2, verifies replacement content before deleting superseded groups,
and resumes accepted writes from its private checkpoint. Drafts absent from
the live draft inventory are excluded from the default regrouping. When a
day's articles have been merged into new draft IDs, `regroup_match_current`
searches each account's complete draft inventory for the receipt's prose,
cover, ordered body images and source link. It can retain an edited cover when
the title, full prose, source link and complete ordered images still match
uniquely, including at least two distinct body images. Every article must occur once
and each matched draft must contain only articles from the receipt. Preview
reports current and proposed group sizes. `regroup_accounts` can restrict
both preview and apply to named accounts, with their own checkpoint. Apply keeps compliant groups,
backs up the current articles under a dedicated private checkpoint, and
reads each replacement back before removing a superseded draft.
For an editor-selected cover with a live WeChat CDN URL and no material ID,
preview reads the live image and checks existing permanent material for
identical dimensions, decoded pixels and color profile. Apply can upload the
exact backed-up live image when needed, then verifies its permanent material
and the new draft's crop rectangles. An interrupted upload is reconciled by
its content-derived filename and pixel readback before any further operation.


## Public Blog title contract

Every rendered article title ends exactly once with ` | KC桌面`. The suffix
is applied by the static renderer, not persisted as part of the ingestion
identity. This keeps article fingerprints and URLs stable if an upstream title
already contains the suffix.

Blog cards, article headings and `BlogPosting.headline` use the normalized
editorial title. The HTML document title, WebPage name, Open Graph title
and Twitter title share the discovery title. For a verified report match,
this can include an interpretation label and a source-backed company name or
trading code. Independent articles and bilingual scripts keep their own titles.

The Blog landing page uses `KC桌面` naturally in its visible introduction,
description metadata, Open Graph metadata, and Blog JSON-LD. It must not repeat
the term mechanically inside article bodies.

For WeChat-facing titles, the original PDF filename is the highest-weight
semantic anchor. A valid title preserves the report's company, product,
technical acronym, geography, and topic, then may add only source-backed
numbers, dates, changes, comparisons, or counter-intuitive facts. Ordinary
research words such as growth, profit, record highs, guidance changes, and
`why/how` are not sensitivity violations. The deterministic guard blocks
inflammatory, adversarial, political/military, and advice-like framing, while
generic fallbacks such as `研究主题与行业变化观察` or
`某公司业务与近期数据观察` fail title quality checks.

## WeChat editorial label

Generated prompts request `KC评论`. The upload-time sanitizer also converts
the historical label to `KC评论`, including a standalone unquoted label, and
the HTML renderer owns the final label.
This makes old drafts and newly generated drafts produce the same visible
heading without duplicated prefixes.

The Blog renderer performs the same label normalization for immutable legacy
archive records. It also cleans common adjacent-punctuation artifacts at
render time; source archive JSON remains unchanged.

## Reference editorial tone

Both the primary-report generator and the institution/consulting generator
append the shared tone card from `wechat_article_quality.py` before the hard
delivery guard. The tone card was distilled from the maintained best-practice
references and defines a three-step editorial rhythm: source evidence, a plain
causal explanation, and an explicit choice of the next variable worth
watching.

From the Shanghai edition of 2026-12-02, keep the institution’s findings,
figures and attribution in the translated text. Write one `KC评论` beside a
specific source passage. Choose a method that fits the question, such as a
bottleneck analysis or a counterfactual comparison. Explain an alternative
interpretation and identify an observation that would distinguish it. A human
editor can supply a hypothesis in the report’s private `kc_editor_notes.md`.
Treat it as an idea to test. A separately labeled `公开检索词` line may specify
a public topic in English for the search. Other notes stay out of the search query. Attribute interviews or human review only where
there is actual evidence.

The editorial stage uses DeepSeek Search for public topic terms and DeepSeek
Fetch to read the selected institutional pages. Every published comparison
carries the institution and page title. Its supporting passage and the
report excerpt are recorded privately. If a source cannot be substantiated,
use only the original report for the analysis. Historical editions keep their
existing editorial path.

## Public footer and private website value

Every persisted WeChat template ends with `更新信息参见` plus the neutral
`PUBLIC_SITE_HOST_PLACEHOLDER`. The production value is assembled only in the
in-memory submission clone, so the private deployment identity is not written
to the repository or public Blog archive. It is a fixed editorial value and is
never derived from `PORTAL_SITE_URL`.

The WeChat workflow still reads the production site origin from the
`PORTAL_SITE_URL` secret and validates that it is an origin-only HTTPS URL for
private `content_source_url` fields.

For each draft, the uploader creates two payloads:

1. a public template containing only the neutral footer and source-URL
   placeholders;
2. an in-memory submission clone in which the footer placeholder is replaced
   by `PUBLIC_SITE_HOST`, while source-URL placeholders are replaced by the
   validated `PORTAL_SITE_URL` hostname.

Only the second payload is sent to the WeChat API. Private source URLs are
never written to the repository, logs, summaries, or public artifacts.
Static-site deployment resolves placeholders found in legacy Blog bodies and
normalizes old labels without mutating the committed archive.

## Complete-sentence budget

The renderer never creates a sentence by cutting arbitrary characters and
adding `。`. When the visible-text budget is reached, prose keeps only the last
complete source sentence that fits. Headings and list items are atomic: they
are included whole or omitted. This prevents fragments such as `关注管理。`
from being manufactured at a body-length boundary.

## Article images and covers

Both the translated-report uploader and the OCR/XHS uploader use the same image
admission and free-illustration path. Valid original report figures remain first
choice. Known contact-card pixels (including renamed copies and cover crops),
unreadable files, generated PDF-page title cards and the historical
navy/gold/cream placeholder are excluded from body illustrations and covers.
A PDF first page with a title overlay is not an extracted source chart. White-background research charts remain valid.
The trailing contact card has its own role and never counts toward the body-image
minimum.

When original figures are insufficient, `free_editorial_images.py` first selects
from a reviewed, topic-specific catalog of free Unsplash and Pexels photographs.
These are ordinary free-license photos selected from their public source pages,
not the Unsplash API. The catalog retains the source page, author and license internally;
production downloads only the catalog's allowed image URLs. Neither the report
title nor the article body is sent to a public service. Unsplash's ordinary
[license](https://unsplash.com/license) does not require attribution, while its
[API rules](https://help.unsplash.com/en/articles/2511245-unsplash-api-guidelines)
require attribution and hotlinking; the API is not used for this delivery route.
Pexels entries similarly use its ordinary [free license](https://www.pexels.com/license/)
and retain their official source-page records in the private metadata.

If the catalog has no available eligible photo, a bounded Commons search accepts
only explicit CC0 metadata. CC BY images are excluded from this caption-free
publication path. Provider time, host, redirect, byte, dimensions and decoded
pixels remain checked. A distinct local illustration is the final fallback after
photo sources, without a model call. No blank title card or QR code substitutes
for article imagery.

Supplemental pictures have no visible source, author, license, original-artwork
claim or repeated illustration disclaimer in the article. Provenance stays in
internal metadata. The renderer also removes recognized historical generated
photo notices while preserving report citations, data sources, figure captions
and editorial prose. The old anonymous Pollinations endpoint is not used.

Selections remain stable for the same article and image position. Photo URL and
decoded-image identities are deduplicated across the batch. The photo policy
versions its selection cache so historical CC BY or illustration selections do
not bypass the new preference order. An exhausted photo pool uses a distinct
illustration instead of repeating one photograph.

Covers prefer a validated original report chart, then the article's valid
supplemental image. When OCR has no retained source charts, the licensed-photo
and varied-illustration chain supplies the missing visuals.
They are normalized to a 1200 x 675 JPEG. A crop rejection first removes explicit
crop fields while retaining each article's own cover; further normalization is
per article. It never replaces a whole group with one generic blank cover.
HTML fitting retains at least one body image whenever images were supplied;
generated photo credit blocks are excluded from the final HTML.

## Media verification and existing draft repair

As of 2026-10-13, `--current-drafts` provides a targeted cleanup of recognized
photo notices in currently existing drafts. The cloud workflow audits before
applying. Original-illustration notices are removed without downloading or
replacing their images. Historical Commons photos that need attribution are
replaced with photos from the new no-attribution-required provider chain.
Fresh draft content is the baseline; author, order, title, prose, report source
and unrelated media remain protected. Each write has a fresh concurrency check
and strict readback. Locked or deleted drafts are reported and never recreated.
This supersedes the former visible photo-credit policy described in the
historical diagnostic records below.


`draft/get` verification compares the expected cover ID and ordered body/footer
image identities in addition to the editorial contract. Read-only audits remain
read-only. Uploaders can explicitly repair media at the same draft ID and article
index when titles, authors and prose still match; uncertain writes are followed
by readback rather than duplicate draft creation.

`wechat-draft-image-repair.yml` accepts an exact successful source run and its
unexpired draft diagnostic artifact. Source validation uses a bounded, authenticated
GitHub REST read and does not require the self-hosted runner to have `gh` installed.
Audit mode performs no uploads or updates.
Apply mode checks the live draft against its saved prose identity, inspects actual
WeChat CDN image bytes, replaces defective covers/body images and fills missing
body illustrations, then reads back the saved media. A second fresh read before
each update protects intervening edits. Legacy images without an exact source
reference remain usable existing body images, not proven PDF charts. Repair
records whether the selected cover used a retained source reference, another
retained body image or a new illustration; existing usable images do not trigger
extra filler just to reach a count. It never adds, deletes, publishes or
regenerates an article. Complete generated image credits are excluded from prose
identity, and attribution text plus source/license URLs are checked separately
on readback. The one observed legacy exception is described below; it remains
invalid for media acceptance until its image and credit are replaced.
A WeChat 40007 response isolates an invalid historical receipt. Only a complete
current-draft listing with one exact, ordered whole-group match of title, author,
prose and source URL, followed by a fresh `draft/get`, can bind it to another
existing ID. Missing or ambiguous matches remain unresolved while other valid
groups continue. Such a completed maintenance run explicitly reports
`partial=true`, `fully_repaired=false` and `ok=false`; workflow completion is not
full repair acceptance. It never recreates a missing draft. Sanitized progress
permits a later rerun to repair only what remains.

An existing ID whose title, prose or source URL differs from the saved receipt,
or whose article order changed, is unresolved at group level; that group receives
no media calls, and later valid groups still run. There is an explicit author-only
admission: when the original saved receipt ID still resolves
and its ordered titles, prose, source URLs and count match exactly, media repair
preserves the live author values instead of restoring saved authors. Successful
groups record `resolution=author_change_preserved`. This allowance never applies
to 40007 catalog rebinding. Update preparation and readback still compare authors
strictly against the initial live values, so another author edit stops the group.
One deleted article is also preserved at that same original live ID: the current
group must contain exactly one fewer article and match exactly one ordered
subsequence of the receipt by title, prose and source URL. Live authors remain
unchanged. Ambiguous deletions, reordered or added articles, multiple removals
and changed prose/source are not admitted, and 40007 catalog recovery never uses
this rule. The deleted article is not recreated; updates use current live indices.
The group records `resolution=single_removed_article_preserved`, original/current
counts and the zero-based removed original index. `preserved_removed_article_count`
counts that deliberately retained deletion separately from unresolved work.
Sanitized diagnostics record per-field match booleans and
SHA-256 values only for mismatched fields, plus article counts and positions;
they never include titles, article text, source URLs or draft IDs. This separates
source-URL differences from prose differences without assuming either is an
edit or a harmless server normalization. A fresh-read mismatch during image
preparation stops updates to that group and preserves any intervening edit.
For that comparison, all articles' `draft/update` writable fields are compared
strictly: title, author, digest, content, source URL, thumbnail media ID and the
two comment settings. A changed field stops that group; prose and media checks
remain in force. Response-only fields such as `thumb_url` and `url` are not an
optimistic concurrency lock: they are absent from the update payload and do not
override the thumbnail's media-ID binding. Their changes are logged separately
with standard field names, writable/read-only classification and hashes only.
`updated_articles` counts confirmed `draft/update` responses separately from
examined/changed article counts; final `fully_repaired` still requires complete
coverage of the current articles and the existing media readback checks; an
explicitly preserved deletion is not an unfinished article.
The observed WeChat refusal `53407` with the fixed message
`定时发布中，无法删除或修改` means that group is locked for scheduled publication.
Repair records `scheduled_publish_locked` with the remaining article count and
continues other independent groups. It neither retries that write nor cancels
or changes the publication schedule. Already confirmed members retain their
verified counts; the locked members remain unresolved, not repaired or uncertain
writes. This exception requires both the code and the observed message prefix.
Other error codes, different messages and uncertain transport failures still
stop execution; they are not treated as successful or safely rejected writes.
After an update, a fresh `draft/get` must pass both the unchanged prose/source
identity and the full media contract for the article just processed. Only that
updated article then adopts the
validated server representation as its next comparison baseline. This permits
the server's equivalent HTML normalization without accepting edits to the other
articles. The repair reader emits counts rather than raw media IDs.
For a multi-article draft, every step still checks the whole group's count,
order, titles, authors, prose, source URLs and editorial contract; later members'
cover and inline-image identities and all complete saved credits must also stay
equal to the frozen baseline.
Only an exact known legacy stripped credit that remains unchanged from that
baseline may temporarily await its member's turn, while the processed prefix
including the current article must pass complete media acceptance.
Deferred members are not counted as verified, and the group can finish
successfully only after every current article passes the strict media contract.
If a group stops partway through, `remaining_articles` and
`unresolved_article_count` count only its unfinished members, so examined plus
unresolved plus preserved removals equals the original expected total.
`uncertain_article_count` is an explicit
subset of unresolved: an update was confirmed but its readback was unavailable
or failed validation. Such an article is never reported as verified or unwritten.
The final `progress.json` is synchronized with the terminal result, including
partial status and any uncertain updates.

Read-only run `38123347060` isolated the two uncertain historical updates from
`38120919897`. One contained three Commons credits; the other contained two
Commons credits and one original-illustration credit. WeChat removed all five
Commons external anchor elements while retaining their author, allowed license,
fixed caption, marker and class. Removing only those complete known credit
paragraphs for the diagnostic comparison produced exactly the original receipt's
visible-prose hashes in both articles. Titles, authors, source URLs and group
counts also matched. The existing image identities differed from the original
receipt as expected after repair, but the unavailable post-update payload means
this diagnostic alone was not full media acceptance.

New Commons credits put the complete source and license URLs in visible text,
so their destinations survive external-anchor removal. A small, explicitly
wrapping credit paragraph keeps long file-page URLs within the article width.
The verifier supports
the old complete linked format and the new visible-URL format with the same
canonical author/license/URL signature. If a client makes the visible URLs
clickable, the two destinations must equal those exact visible URLs. HTTPS,
host, source-file path and license-version binding remain strict; query strings,
fragments, unknown licenses and misleading links are rejected.

The exact observed legacy paragraph with no anchors, a complete fixed caption,
an allowed license and both managed markers is recognized for prose identity
only. Media verification explicitly rejects this incomplete attribution even
when comparing a draft with itself. An adjacent photo with this legacy credit
is replaced together with its entire old credit; its missing source URL is never
guessed from the author. The cover is rebound to a known admissible image too,
so it cannot retain an untraceable crop of the old photo. A retained original
report chart remains the preferred candidate. Unknown or appended prose,
different credit structures and nonadjacent text are not removed by this rule.
Local regression exercises the observed three-Commons and two-Commons/one-local
shapes through repair and strict readback.

Cloud recovery run `38124781216` subsequently verified 20 of the historical 44
articles with strict whole-group readback: groups 1, 2 and 6 contained 8, 8 and 4
articles respectively. This run actually changed and updated 8 articles, with
8 cover replacements, 5 body-image replacements and 18 added body images;
the new images comprised 8 Commons photos and 15 original local illustrations.
The other 12 verified articles did not require an update in this run. The
previously uncertain second article of group 1 had its three incomplete Commons
images and cover replaced, and the second article of group 6 had its two
incomplete Commons images and cover replaced. Both passed the strict readback;
the run ended with zero uncertain updates.

The overall historical recovery remains partial: 24 articles' old receipt IDs
returned 40007, and a complete current-draft catalog contained no exact group
match. Those articles remain unresolved; this evidence does not establish that
they were deleted. The completed workflow therefore does not mean all 44
articles were repaired, and the 20 verified articles must not be reported as
20 new repairs.

The separate latest-43 maintenance run `38122896778` finished partially:
10 existing articles passed verification, 16 remained locked for scheduled
publication, 16 had invalid old receipt IDs without an exact current match, and
one user-deleted article stayed deleted. That run performed zero updates;
the 10 verified articles were not newly repaired in that run. Invalid IDs alone
do not establish that those articles were deleted.

New draft payloads carry the images and attribution into the existing Blog
archive path. Repairing an already saved WeChat draft is a distinct operation:
it does not by itself prove that an older public Blog archive has been updated.

Ordinary Markdown blockquotes remain ordinary quotations. Only blockquotes
that explicitly begin with the current or historical editorial-comment label
are rendered as `KC评论`; the historical label is normalized at upload time.

## Verification

Changes to this contract should run:

```text
python scripts/test_portal_blog_build.py
python scripts/test_wechat_article_quality.py
python scripts/test_wechat_output_contract.py
python scripts/test_xhs_draft_streaming.py
python scripts/check_public_identity.py
```

The identity check intentionally allows the exact Chinese editorial term while
continuing to reject the private deployment identity, deployment domain, and
repository association markers.


## Discovery provenance sidecar

The report uploaders retain optional original-basename metadata in a parallel
`source_reports` list in persisted `draft_payload_*.json` templates. It is not
sent as part of WeChat API article objects. The Blog importer requires exact
positional alignment, validates the safe name/ID fields and preserves them
outside the immutable title/content fingerprint. The site builder resolves only
unique source matches and applies editorial display overrides to copies after
persistence. See `seo-geo-architecture.md` for matching, reciprocal links,
archive identity and the unresolved-source contract.
