# Source downloader requirements

Use this checklist when adding a downloader or bringing an existing source into
the shared ingestion pipeline. Apply the common requirements to every source and
select publication requirements according to the source's configured destinations.
Start with the selected source guide for language scope, access, formats, and
review rules. Use the adapter map for implementation. [Source guide index](local-ingestion.md) · [Adapter development](adapter-development.md)

## CLI and source configuration

- Use the shared `discover`, `download`, `finalize`, `run`, and `status` stages
  for staged pipelines. Register actual capabilities, including optional
  `metadata`, `review`, `publish`, or `import-state` commands. Prefer shared
  adapter hooks, budgets, validators, and checkpoint helpers. Use a native
  override when the provider needs one. [Adapter interface](adapter-interface.md)
- Keep source options and credentials in the selected private
  `config/local/<source>.yaml`. Use `database.url` for crawler progress, an
  artifact root for local files, and separate settings for publication destinations.
  Keep credentials out of Git and diagnostics. Configure scheduling according to
  the source's operating mode. [Configuration and operation](ingestion/operations.md)

## Discovery and upstream metadata

- Use stable provider record keys and retain the evidence for language, access,
  and admission decisions. Keep unreviewed candidates separate from the download
  queue when the source uses review. Require evidence that pagination ended
  before marking a scan complete. Resume incomplete scans from the saved cursor.
- Save a completed page or batch and its cursor in one transaction. Batch writes
  at that boundary. An interruption may repeat the current page. Previously
  committed pages and admission history remain available for resumption.
- Extract available upstream metadata from pages the crawler already opens for
  admitted records. Save meaningful source fields and provenance in PostgreSQL.
  Merge useful new fields without erasing earlier fields omitted by a later
  response. Use an explicit enrichment command when additional provider visits
  are required and the source supports them. [LitRes metadata example](ingestion/litres.md#backblaze-and-document-registration)

## Acquisition and restart behavior

- Use PostgreSQL as the progress authority. Keep downloaded originals, resumable
  inputs, finalized files, and explicit exports in the artifact workspace.
  Serialize writers for the same source with the shared lock. Apply item, page,
  byte, deadline, pacing, and retry limits to the stages that consume them.
- Validate responses and local inputs using the expected file type and available
  evidence of completeness. Record hashes and provenance, and promote completed
  files atomically. Checkpoint each independently recoverable acquisition and
  finalized output. Finalization assembles verified local inputs offline and
  leaves previews, corrupt files, and incomplete outputs ineligible for publication.
- Distinguish acquisition, finalization, and publication in progress. Resume
  retryable failures and reuse intact files. Rebuild missing unpublished outputs
  from verified inputs, or queue reacquisition when those inputs are missing.
  Supply a way to recheck work explicitly where the source supports it. A bounded
  run should finalize work it already acquired where possible and leave the
  remainder eligible for the next run. [Stage and checkpoint contracts](ingestion-architecture.md)

## Publication and catalog integration

- Use the shared S3 publishing path for ordinary artifact publication. Publish
  complete documents and their required media with deterministic keys and
  verified receipts. Keep staging files and intermediate inputs local.
  Standalone publication uses saved artifacts, and the full `run` can recover
  missing inputs through the normal source stages. [S3 publication](ingestion/operations.md#s3-publication)
- For sources that register documents in the shared catalog, use the separate
  catalog database URL. Hash the exact published document bytes and check
  `monocorpus.downloaded_documents` under the shared per-MD5 lock before uploading.
  A registry match records the MD5 and a duplicate outcome in progress. It skips
  the upload and document insert. Keep any supported duplicate metadata backfill
  limited to live catalog documents with a missing upstream metadata row.
- For a new document, checkpoint the pending MD5, upload and verify the configured
  destinations, then save verified receipts before catalog registration. Register
  the document and its MD5 in one catalog transaction. Insert available upstream
  metadata into a missing row and preserve any existing payload. Mark publication
  complete in the progress database after the catalog commit. A retry reconciles
  verified storage and catalog state if the progress write was interrupted.
  [MD5 registry and transaction ownership](postgres-migration.md#shared-downloaded-document-registry)
- Batch read-only catalog eligibility checks, such as finding missing metadata
  rows. Take per-document write locks only for candidates that need an update
  and recheck insert conditions under the lock. Keep durable checkpoints and
  ownership checks at write boundaries.

LitRes and Milli Kitaphana are examples of catalog-integrated sources. Both use
Backblaze and the shared MD5 registry. LitRes publishes Markdown and its media in
addition to PDFs. Milli Kitaphana also has a Yandex Disk destination. Use the
selected source guide to determine its own formats and destinations.
[LitRes](ingestion/litres.md#backblaze-and-document-registration) · [Milli Kitaphana](ingestion/milli-kitaphana.md)

## Operator output and verification

- Keep `status` read-only. Report queue state, completed work, duplicates,
  retryable failures, and budget stops. Use concise structured events on stderr
  and an interactive progress bar for manual terminal runs. Preserve one
  machine-readable result on stdout with `--summary-only`, and support
  `--log-progress` where live events are needed.
- Follow [repository instructions](../AGENTS.md) and verify with code inspection
  and bounded manual or CLI runs. Use a scratch database and artifact root for
  mutation checks. Verify a successful item, a rerun, an interrupted or failed
  item, and recovery. For catalog sources, also verify a cross-source duplicate
  and recovery after storage or catalog success followed by a failed checkpoint.
  Record source-specific evidence in the source guide. [Manual verification](adapter-development.md#verify-changes)
