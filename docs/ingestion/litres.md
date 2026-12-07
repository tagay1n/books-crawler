# Litres unified pipeline

Follow [shared operations](operations.md) for configuration, limits, recovery and
compact CLI output, and the [stage contract](../ingestion-architecture.md#unified-stage-contract)
for shared lifecycle rules. Set `sources.litres.sid` to your Litres SID cookie for
catalog discovery, downloads and metadata refresh. Status and local finalization
do not require a SID. Provider helpers use the active runtime, never the retired
`litres/config.yaml`.

## Source-specific stages

Select your operational YAML with `--config`; for example:

```bash
.venv/bin/python cli.py --config config/local/litres.yaml discover --source litres --max-pages 1
.venv/bin/python cli.py --config config/local/litres.yaml download --source litres --format pdf --limit 1
.venv/bin/python cli.py --config config/local/litres.yaml finalize --source litres --limit 1
```

Discovery modes are `catalog`, `candidates` and `all`. Candidate discovery retains
the provider's language filters and scoring. Review actions are `export`, `sync`
and `import`; statuses are `candidate`, `accepted`, `rejected` and `maybe`. Only
accepted candidates are admitted by review import. Candidate searches skip books
already in the download index before fetching their detail pages. Previously
saved candidates remain in PostgreSQL, but indexed books are excluded from review
exports and skipped during import.

`litres review --action export` writes `candidates-review.html` in the source
artifact directory. Open it in your browser: the page contains book links,
authors, and acceptance checkboxes. Undecided books are checked by default;
previously rejected or deferred books remain unchecked. Check a book to accept
it or uncheck it to reject it. Saved decisions include every listed candidate.
Choices persist as browser drafts when local storage is available. Click **Save
decisions** to download `candidates-review.json`, then sync the downloaded file:

```bash
.venv/bin/python cli.py litres review --action sync --from ~/Downloads/candidates-review.json
.venv/bin/python cli.py litres review --action import
```

Use the actual downloaded filename if your browser adds a suffix. Sync stores
decisions durably in PostgreSQL; subsequent exports include those statuses.
Re-exporting does not read browser drafts, so save and sync before switching
browsers or computers. Legacy TSV decisions can still be synced with an explicit
`--from path/to/candidates-review.tsv`. With no `--from`, sync looks for
`candidates-review.json` in the source artifact directory, falling back to the old
TSV only when no HTML export exists. PostgreSQL holds current books, candidates
and progress.

Download accepts `--format pdf`, `text` or `all`. PDF inputs are page images; text
inputs are decoded fragments and media. Browser acquisition prefers the full
subscription reader button over preview links and follows the configured click
retry count. PDF release file IDs are read from the selected book's own
structured data, excluding related audio editions. Finalization verifies recorded input
hashes and builds PDFs or Markdown locally, reporting missing unfinished inputs
as `awaiting_inputs`. `--recheck` refreshes acquisition inputs.
Markdown conversion preserves hyperlinks, strikethrough, embedded footnotes,
and printed endnote references with their separate comments sections.

`run` composes discovery, acquisition, finalization and automatic S3 publication
under the [shared publication rules](operations.md#s3-publication). LitRes runs
on demand. A manual terminal run shows progress for catalog pages, book work,
PDF pages and text fragments. Stage events and failures use the same JSON log
format as Milli Kitaphana and go to stderr. Use `--summary-only` for JSON output
without progress, or add `--log-progress` to retain the JSON events on stderr.

Set `limits.soft_deadline_seconds: null` in the private source YAML to disable
the overall run deadline. LitRes has no per-run item or cumulative response-byte
cap, no finalized-output size cap, and no required free-space reserve. Individual
responses are limited by `limits.max_file_bytes`; discovery still uses the
configured page cap. HTTP request timeouts and retry limits still apply.

## Legacy state and publication targets

Use `import-state --source litres --from DIRECTORY` to import former book and
candidate indexes and review TSV files. Originals remain untouched. Valid local
PDFs and Markdown are copied and hashed; missing files remain eligible for
acquisition. Imported outputs do not establish complete source-image or text-input
inventories. Repeat import preserves existing records and review decisions. See
[database migration](../postgres-migration.md) for importing completion evidence
without local document files.

## Backblaze and document registration

Use `database.url` for crawler progress and `sources.litres.database_url` for
the separate document catalog. Configure the Backblaze endpoint, region and
credentials under `storage.s3`, with bucket `ttdocs`. Both `run` and
`publish --target s3` publish complete finalized documents as `<md5>.pdf` or
`<md5>.md`. The catalog MD5 describes the published bytes. Existing matching
catalog documents are preserved.

Referenced Markdown images go to public bucket `ttimgs` under
`litres/<sha256>.<extension>`. The published Markdown uses blank-line-delimited
HTML figures with stable Backblaze image URLs and captions when supplied.
Local Markdown retains its relative image links.

LitRes extracts book-page details from pages already opened for admitted books
during discovery and acquisition. This uses the existing HTTP responses and
browser pages. `litres metadata` still fetches details explicitly for books
that a normal run skips. Both paths save details in the ingestion database.
Extraction uses semantic page markers where available and preserves all
description paragraphs. To backfill existing publications, run `litres metadata`
followed by `litres publish --target s3`. The metadata command visits all known
book pages (subject to the item limit); publication fills missing catalog metadata
rows for eligible publications without reuploading completed documents.

Under the shared per-MD5 lock, a registry hit is recorded as a duplicate
without another upload. For new documents, the crawler checkpoints verified
Backblaze objects before registering the document and its hash in one catalog
transaction. A retry can reconcile a completed catalog commit using that
checkpoint, even if the local file is gone. Older pending checkpoints without
verified receipts treat a registry hit as a duplicate.

When book-page details are available for a live catalog document, publication
inserts upstream metadata for a verified MD5 only if that metadata row is
missing. This also applies to already-published and duplicate documents.
Existing rows are preserved. Ingestion PostgreSQL stores retry state and
upload receipts. Historical completion counts alone do not qualify a file for
publication. An unverified or missing output can be rebuilt by `run`;
`publish` uses existing verified outputs or reconciles already uploaded objects.

Publication checks for missing upstream metadata in batches. It acquires a
per-document lock only for missing rows identified by that check, then uses
the same insert-only operation under the lock.

## Source-specific limits and evidence

Catalog discovery checkpoints each page's books and pagination cursor together.
An interrupted page is checked again on the next run. Completion requires native
pagination evidence; missing cards or repeated batches are errors. Candidate
search checkpoints completed pages and restarts a
completed campaign on the next invocation. Browser navigation has page-load
timeouts and deadline checks, but browser-internal traffic is not byte-accounted.
Authenticated acquisition and browser fallback require live verification with a
valid SID. Follow the [manual verification workflow](../adapter-development.md#verify-changes).
[Historical migration checks](../archive/litres-verification.md) retain prior
sample counts, temporary paths and retired command names.
