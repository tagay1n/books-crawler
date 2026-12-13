# Scheduled ingestion operations

Milli Kitaphana is configured for manual dispatch and every Saturday at **06:17
UTC / 09:17 Moscow**, including fifth Saturdays. This source-specific schedule
was explicitly requested without disabling the workflow. Other 32 generated source
workflows remain manual-only. No native GitHub enable/disable state was changed;
deployment, secret setup and remote execution are not verified from this workspace.
Common Crawl remains local-only; `ingestion-runner.yml` accepts calls only.

## Runtime and storage

The runner checks for both ingestion and catalog tables before starting a source.
Use the same database for all callers. After deploying the shared-database code,
verify the copies still match and update `DATABASE_URL` before dispatching jobs.

Every caller uses `.github/workflows/ingestion-runner.yml`, a standard
`ubuntu-latest` runner and a six-hour job timeout. Source concurrency groups use
`cancel-in-progress: false`; an active source run survives another trigger.
Different sources can overlap. PostgreSQL advisory locks also protect Actions and
local writers. No Actions cache or artifact stores progress or documents.

The runner invokes the ordinary CLI with a public configuration overlay:

```bash
.venv/bin/python cli.py --summary-only --config config/sources/magarif.yaml \
  --profile config/scheduled.yaml run --source magarif
```

`--profile` merges over the explicitly selected source YAML. Relative artifact
paths in the overlay resolve beside that overlay. This command is also usable
locally; it performs real ingestion when supplied credentials. Do not use it as a
dry run. No production run is required to deploy these files.

The profile allows five hours total ingestion across all stages, including native
Litres and Milli helpers. Budget objects share one invocation deadline rather
than restarting the clock per stage. Discovery has at most one hour; incomplete
frontiers checkpoint and resume, leaving acquisition time. Litres and Milli
finalize each newly acquired document during profile-driven `run`, so a large
acquisition backlog does not postpone all finalization until time expires.
Standalone local stages retain their existing behavior.

Checkpoint uploads share a single publication budget ending half an hour after
the ingestion deadline. Setup, final uploads, reporting and shutdown must all fit
the six-hour job. Deadlines are cooperative at existing operation/checkpoint
boundaries; a network request or local assembly already in progress may finish
after the deadline. SDK retries and network timeouts remain bounded.

The profile caps discovery at 10,000 pages, acquisition/publication at 10,000
items, incoming transfers at 20 GiB, individual inputs at 1 GiB, derived PDFs at
2 GiB, and reserves 3 GiB free disk. Source pacing and source-specific format and
assembly safeguards remain in effect. Runner disk can bind before transfer caps;
insufficient space is a visible failure. These are explicit safety limits, not
the previous 25-item/15-minute pilot policy. Budget stops are successful partial
runs; no automatic continuation is dispatched. Other database, acquisition and
upload errors fail the job. Fast sources finish early.

Postgres must already have the schema initialized (see
[Postgres operations](postgres-migration.md)); Actions never initializes or imports
production state. S3 is the only automatic remote publication target. Finished
PDFs, direct documents and Markdown/media bundles use existing deterministic keys,
receipt commits and HEAD reconciliation. No intermediate inputs are stored in S3.

A fresh runner resets missing, unpublished acquisition inputs to eligible state,
retaining acquisition results and native recovery evidence. Incomplete image
assemblies reacquire missing page files instead of trusting `downloaded` flags.
Litres/Milli missing input inventories also invalidate acquisition flags. Completed
S3 receipts allow repeat runs to skip already published documents. `run` leaves
unavailable outputs pending after a budget stop; standalone `publish` continues
to report missing local files as errors. Receipt counts are reported separately
from the acquisition backlog.

Large image books, reader text/media bundles or encrypted assemblies that cannot
be acquired and finalized in one run may reacquire the same inputs every schedule.
Use a persistent local workspace for these cases or implement a later recovery
improvement. This implementation deliberately adds no intermediate S3 persistence.

## Credentials and access

Configure repository Actions secrets:

- Sources other than Litres and Milli: `DATABASE_URL`, `S3_BUCKET`, `AWS_ACCESS_KEY_ID`,
  `AWS_SECRET_ACCESS_KEY`; optional `AWS_SESSION_TOKEN`.
- Litres uses `LITRES_SID` and `DATABASE_URL` for progress and document
  registration. It shares the Backblaze
  bucket, endpoint and region variables listed for Milli and uses
  `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and optional `AWS_SESSION_TOKEN`.
  The key needs access to both `ttdocs` and `ttimgs`.
- Milli uses nine secrets including `DATABASE_URL`, `AWS_ACCESS_KEY_ID`,
  `AWS_SECRET_ACCESS_KEY`,
  `MILLI_KITAPHANA_YANDEX_DISK_OAUTH_TOKEN`, `MILLI_KITAPHANA_AES_RAW_KEY`,
  `MILLI_KITAPHANA_AES_DEFAULT_IV`, `MILLI_KITAPHANA_AES_SALT`,
  `MILLI_KITAPHANA_PRIV_KEY`, `MILLI_KITAPHANA_SIG_PREFIX`. The five crypto
  values are base64 strings. Four ordinary variables configure destination
  settings: `MILLI_KITAPHANA_S3_BUCKET`, `MILLI_KITAPHANA_S3_ENDPOINT_URL`,
  `MILLI_KITAPHANA_S3_REGION`, `MILLI_KITAPHANA_YANDEX_DISK_TARGET_DIR`.
  Credential setup has been completed by the repository owner; the temporary bulk
  setup helper was removed afterward. For future rotation, use `gh secret set NAME
  --repo OWNER/REPO` or `gh variable set NAME --repo OWNER/REPO`, entering the value
  interactively or through stdin. Shared database/AWS secrets are also used by
  other workflows; supply the intended shared values.
  The runner renders and validates one owner-only temporary standalone YAML;
  the parser reads settings only from that file. The file is removed by the
  `always()` cleanup step. No entire config file is stored in GitHub parameters.
- Miras only: `MIRAS_SESSION_JSON`; Miras periodicals only:
  `MIRAS_PERIODICALS_SESSION_JSON`. Each contains its valid browser session export
  as documented in the respective [source guide](local-ingestion.md). Missing,
  invalid or rejected sessions fail visibly and require a new export.

Repository variables: optional `S3_ENDPOINT_URL` (empty means AWS), optional
`AWS_DEFAULT_REGION` (defaults to `us-east-1`). The shared runner receives only the
selected source's secret values, using explicit caller mappings rather than
`secrets: inherit`. Session exports are written with mode 0600 under `RUNNER_TEMP`
and removed in an `always()` step. Sessions and raw CLI output are never uploaded
as artifacts. Raw output is captured to a temporary file and removed; durable
error details remain in Postgres. Job summaries contain numeric discovery,
download, assembly, publication and backlog counters, duration, failure count and
allowlisted stop reasons, with no error messages, URLs or session data. Setup
failures receive a fallback summary.

Milli enables `--log-progress` with `--summary-only`: its credential-free JSON
progress goes to the live Actions log on stderr, while the final compact result
stays in the temporary stdout file. Other sources continue to capture private
stderr diagnostics for cleanup. Milli uses its source template's unlimited
processing caps without `config/scheduled.yaml`; the six-hour Actions job timeout
still applies. See its [source guide](ingestion/milli-kitaphana.md) for log fields
and console commands. This logging change has not been deployed or run on GitHub.

## Disabled rollout (required before adding schedules)

The explicitly authorized Milli weekly schedule is an exception to the fleet-wide
rollout procedure below. Generate it using the ordinary `generate` command; it
persists the weekly configuration without disabling any workflow. Do not run
`disable`, `verify` or `generate --scheduled` just to update Milli. The guarded
fleet-wide rollout remains available for the other sources.

GitHub native workflow state is external to YAML. Follow this order on the
default branch; do not enable or dispatch a workflow as part of rollout:

1. Publish the current manual-only files. No push event runs them.
2. With authenticated GitHub CLI in this repository, run:

   ```bash
   .venv/bin/python scripts/ingestion_workflows.py disable
   .venv/bin/python scripts/ingestion_workflows.py verify
   ```

   `disable` disables every registered source workflow and verifies every state
   is `disabled_manually`. Missing workflows, API errors and other states fail.
3. Generate scheduled triggers only after that verification:

   ```bash
   .venv/bin/python scripts/ingestion_workflows.py generate --scheduled
   ```

   This independently checks all remote states before changing any files. Review
   and publish the generated update while every source workflow remains disabled.
4. After publishing, run `scripts/ingestion_workflows.py verify` with
   `.venv/bin/python` again. Do not claim rollout complete until this passes.

GitHub CLI is unavailable in the implementation environment. All four remote
steps and native-state verification remain pending. No remote state is assumed.
The `generate --scheduled` guard was exercised and refused to add schedules when
GitHub CLI was unavailable.

The user can then enable individual sources: **Actions → select workflow → Enable
workflow**. To disable: **⋯ → Disable workflow**. Equivalent commands using actual
filenames:

```bash
gh workflow list --all
gh workflow disable ingest-magarif.yml
gh workflow enable ingest-magarif.yml
gh workflow run ingest-magarif.yml
```

Manual dispatch requires an enabled workflow. Disabled workflows accept neither
scheduled nor manual starts. Disabling does not cancel an already active run.

## Regenerating cadence and adding sources

`config/ingestion-schedules.yaml` defaults to two starts per calendar month.
`overrides` maps source names to starts per month (integers 1–28). For example,
`overrides: {magarif: 1}` changes only cadence, not pipeline logic.

```bash
.venv/bin/python scripts/ingestion_workflows.py generate
```

This default preserves explicitly configured `weekly` sources, writes manual-only
callers for other sources and updates the readable
[source/schedule table](ingestion-schedules.md). For a fleet-wide schedule update or new registry
source, follow the full disabled rollout above: publish manual-only files, disable
and verify the entire source fleet, generate schedules, publish, verify again,
and let the user re-enable selected workflows. New sources therefore cannot
silently enter enabled automation. Retire removed-source workflows explicitly;
the generator refuses to silently delete stale callers.

Slots span days 1–28, with nonzero minutes; both leap and ordinary Februaries get
all starts. The final three days of long months intentionally have no nominal
monthly starts. Milli instead follows its weekly cron, giving four or five starts
per month. The remaining 32 sources have 64 planned monthly starts, which remain
manual-only until their fleet-wide rollout is authorized.

GitHub runs schedules on the default branch and may delay or drop starts,
especially during busy periods. Public-repository schedules may be automatically
disabled after 60 days without activity. There is no external scheduler or
activity-commit workaround. These constraints and the six-hour hosted-runner limit
were checked against the official references on 2026-11-06:
[scheduled events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule),
[native workflow controls](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows),
[Actions limits](https://docs.github.com/en/actions/reference/limits).

## Verification limits

Implementation checks and outstanding integration checks are recorded in the
[verification archive](archive/implementation-verification.md#scheduled-ingestion-verification-2026-11-06).
Remote rollout and disabled-state verification remain pending; follow the rollout
procedure above before adding scheduled triggers.
