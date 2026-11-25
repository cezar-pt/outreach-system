# Architecture

This document explains how the outreach system is built, for maintainers. Users should
start with [SETUP_AND_USAGE.md](../SETUP_AND_USAGE.md).

## Principles

- **Explicit operator control.** Nothing is approved or sent implicitly. Real Gmail access
  happens only inside commands run with an explicit execute flag and a short-lived token.
- **Separate records.** Leads, source evidence, contact eligibility, suppressions, messages,
  approvals and send attempts are separate records with their own audit trail.
- **Exact content binding.** Approvals bind hashes of the exact text, HTML, images and
  signature. Any change requires a new review.
- **Fail closed.** Unknown or ambiguous states (an unclear send outcome, an incomplete
  mailbox check, changed evidence) block sending until resolved by a supported step.
- **Configured identity.** The business identity comes from `config/business.json`
  (`app/identity.py`). Nothing falls back to a built-in identity. Optional fields
  (`subject_template`, `signature_text`, `brand`) affect only new generated previews and
  new signatures; leaving them out reproduces the defaults exactly. `positioning` and
  `email_language` shape only the AI prompts (a new installation must set `positioning` before AI generation:
  `identity.positioning_state` is 'missing' without it and no earlier `output/ai-concepts/*/revisions`, and
  `ai_provider.status` then lists `identity.POSITIONING_NEEDED`; the AI page saves it through `save_business`;
  `ai_mockups._context`, the email format and its
  greeting check, the brief's evidence labels); without them every prompt is word for word the
  earlier one (`identity.DEFAULT_POSITIONING`, English), so recorded prompt hashes and saved
  briefs and designs stay reusable (`tests/test_business_voice.py`). The sender file
  (From, Reply-To, footer, optional banner) is validated by `materialization._sender_config`;
  `config-show` reports both.
- **Stored content stays verifiable.** Rendering changes keep earlier presentations
  verifiable: `signature.is_signed_html` accepts the current render and the documented
  earlier variants (banner style, canvas colour), so approved and sent records keep
  verifying byte for byte.
- **Portable state.** Persisted paths are project-relative (`app/paths.py`: `portable`,
  `stored_path`, `capture_artifact`). Moving the whole project folder keeps state usable.

## Layers

| Layer | Modules | Purpose |
|---|---|---|
| Configuration | `config.py`, `identity.py`, `paths.py` | `.env` settings, business identity, project-relative paths |
| Storage | `schema.py`, `db.py`, `migrations/` | SQLAlchemy tables and frozen Alembic migrations |
| Contacts | `importer.py`, `normalize.py`, `policy.py`, `campaigns.py` | CSV import, normalization, eligibility, suppressions, campaign targeting |
| Offline review | `jobs.py`, `reports.py` | Durable preview jobs and the import review report |
| Website evidence | `capture.py`, `capture_net.py`, `capture_runtime.py`, `capture-runtime/` | Isolated Docker Chromium capture with SSRF-safe networking and immutable evidence |
| Concepts and mockups | `concepts.py`, `draft_import.py`, `raster.py`, `raster_worker.py` | Evidence-linked packages, editorial drafts, SVG mockups rendered to PNG |
| Messages | `signature.py`, `visual_email.py`, `materialization.py`, `message_review.py`, `outbox.py` | Signed text/HTML MIME, inline images, final review and revisions |
| Gmail delivery | `gmail_api.py`, `gmail_transport.py`, `gmail_delivery.py`, `gmail_mailbox.py`, `gmail_correlation.py`, `gmail_stops.py` | One-request REST transport, final gates, attempts, mailbox polling, reply/opt-out/bounce handling, reconciliation |
| Campaign mailer | `mailer.py` | Ledger for batches: review pages, approvals, paced sending, feedback, pause/resume |
| Simulation | `simulation.py`, `simulation_events.py` | Offline delivery sandbox with scripted outcomes |
| Pilot and recovery | `pilot_activation.py`, `pilot_evidence.py`, `enrollment.py`, `mailbox_*.py`, `coverage.py`, `feedback_review.py` | One-contact pilot, disposable enrollment, bounded mailbox reads and coverage assessment |
| Adoption | `adoption.py`, `adoption_inventory.py`, `adoption_lineage.py`, `adoption_recovery.py` | Rehearsed, non-destructive adoption of an older database into the current schema |
| Command line | `cli.py` | Typer commands (`python -m app ...`) |
| Local dashboard | `dashboard.py`, `dashboard_views.py`, `dashboard_jobs.py`, `dashboard_workflow.py`, `dashboard/` | Browser UI on 127.0.0.1 over the same services as the CLI (mailer, capture, concepts, raster, draft import); persistent jobs |

## State locations

| Path | Contents |
|---|---|
| `config/` | Business identity, sender, limits, campaigns, Google OAuth client (user-owned, ignored by Git) |
| `input/` | Contact CSVs (ignored by Git) |
| `data/` | Working database (`data/outreach.db`), signature PNG, SVG mockups, capture readiness |
| `output/mailer/` | Campaign mailer ledger (`mail.db`, `mail.json`) and review pages |
| `output/dashboard/` | Dashboard jobs and logs (`jobs.db`), uploaded CSV files, settings (token file path only), identity backups |
| `output/captures/`, `output/concepts/`, `output/concept-sequence/`, `output/concept-rasters/` | Evidence, packages, package publication numbers, PNG bundles |
| `output/credentials/` | Short-lived Gmail tokens |
| `output/pilots/`, `output/enrollments/`, `output/reconciliations/`, `output/adoption-*` | Specialist workflow state |

## Sending gates (campaign mailer)

A message is submitted only when all of these hold at the moment of sending: the mailer is
resumed and not on review hold; no attempt is pending or unknown; a complete, fresh mailbox
check exists; the daily and window limits allow it; the recipient has a valid address and
no do-not-contact decision (`policy.contact_standing`: no separate assessment is needed),
is targeted, not suppressed, not held by a reply/bounce/related event and not already contacted; the
approval exists, has not expired and still matches the exact stored message bytes; and the
authenticated mailbox is the configured sender. Gmail API acceptance is recorded as
acceptance only; Inbox placement is never observed.

## Local dashboard

`python -m app dashboard` serves the prebuilt React bundle (`dashboard/dist/`) and a JSON API from
one standard-library HTTP server bound to 127.0.0.1. The API calls the same functions as the
`mail-*` commands (`mailer.status`, `send` without execution for dry runs, `import_leads`,
`import_draft`, `render`, `approve`, `poll`, `reconcile`, `send`, `pause`, `resume`, `suppress`,
`review_event`, `campaigns.create_campaign`, `message_review.revision_view`). `dashboard_workflow`
prepares the inputs the CLI reads from files and calls the same services: a one-row capture CSV
from the stored contact for `capture.enqueue_captures`/`run_captures` (artifacts under the ledger's
installation), `concepts.generate_preview` for template concepts, `raster.export_rasters` with an
installed font pair, an editorial draft for `mailer.import_draft`, `policy.record_eligibility`, and
new sender files checked by the materializer's `_sender_config`. It also derives the per-campaign
workflow (contact, evidence, email, pictures, preview, approval, send, replies) from the existing
views. A contact's email is its newest current package by `created_at` (whole seconds); packages from
the same second are ordered by `publication_sequence`, a number each new package claims exclusively in
`output/concept-sequence/`. Package folders are random UUIDs, so same-second packages without that
number (older packages) and same-second preview batches are reported as ambiguous rather than ordered. Every view, the
status summaries included, reads the ledger through a read-only SQLite connection (`mailer.reading_ledger` verifies
the manifest and configuration first), so a page never takes the write lock a send or mailbox read needs.
The browser cannot run commands, choose arbitrary files or read token contents; the only helper
programs are the capture runtime, the raster worker and the fixed Gmail sign-in helper
(`scripts/gmail_readonly_oauth.py --authorize-mailer` in `.venv-oauth`).

- **Requests.** Sign-in with a per-process token printed on start, exchanged for an HttpOnly,
  SameSite=Strict session cookie; a Host check (DNS rebinding), an Origin check and a CSRF header on
  every change; body size limits; a strict Content-Security-Policy. Email HTML and review pages
  are shown in sandboxed frames without scripts or network access.
- **Jobs.** Imports, draft import, rendering, approval, inbox sync, reconciliation and send runs are
  jobs in `output/dashboard/jobs.db` (status, log, result), as are captures and the capture check
  (their own lane), concept generation and picture rendering (a local lane) and Gmail sign-in (its own
  lane). Failed, cancelled or interrupted jobs carry plain next-step advice. Ledger jobs run one at a time; the queue is
  bounded; one request key per click returns the same job on a repeated click, and one inbox/send/
  reconcile job can be active at a time. On start, jobs left queued or running are marked
  `interrupted` and never resumed. A send run can be cancelled at its pacing wait, a capture between
  businesses and the sign-in helper at any time.
- **Files.** Uploaded SVG mockups and signature PNGs are validated with the raster/draft rules and
  stored under content-addressed names in `data/mockups/` and `data/email-signature/`; an existing
  file is never replaced. Sender files are only ever created. An identity edit that changes message
  wording needs an explicit acknowledgement while approved messages are unsent; stored messages are
  never rewritten and fail closed until previewed and approved again.
- **Sending.** Locked unless the process starts with `--enable-sending`; starting never resumes the
  mailer. A send request must name the campaign and carry the dry-run plan it was shown; a changed
  plan is refused. The mailer's own gates then decide each submission.
- **Branding.** The bundle contains no identity; the name and accent colour come from
  `config/business.json` at run time.
- **AI concepts.** `ai_concept` jobs run in their own lane (one at a time, cancellable while a
  model call is in flight, never restarted from the jobs list). See "AI concept generation" below.
- **Bundle freshness.** `dashboard/dist/build-info.json` records a hash of the dashboard sources;
  the release builder refuses a bundle that does not match them.
- **Page loads.** Summary pages (the campaign list and pages, Manual sending, Outbox) report each message's *recorded* queue state
  (`mailer.status(..., verify=False)`: attempts, the current revision pointer, the send authorization and its approval
  record, expiry and pacing settings, suppressions, holds, mailbox events, earlier contact) without rebuilding the
  stored message; a campaign's own page, a message's page, the dry-run plan, `mail-status` and every send verify the
  exact content (`verify=True`, once per message). Identical page reads in flight share one computation
  (`SharedReads`); the mockup renderer probe runs in a background thread. In the browser one request per resource is
  open at a time (first load, periodic refresh and reload share it), leaving a page aborts its request and ignores a
  late answer, a read without an answer in 45 s ends with an explained error and Retry, periodic refreshes pause in a
  hidden tab, and a page visited earlier shows its previous data with its time while it reloads (display only; no
  action relies on it).

## AI concept generation

Optional. `config/ai.json` (personal, ignored; documented by `config/ai.example.json`) selects the
provider (Google's Gemini API), the tier, the text model and its thinking level, the optional
image model and size, and the per-run and daily limits; the API key is read only from the
environment variable it names (default `GEMINI_API_KEY`), and on Windows from the user
environment when the process started before the variable was set (the value is not copied into
the process environment, so child processes never inherit it). `ai_provider.GeminiProvider` uses
Google's official SDK (`google-genai`, `requirements-ai.lock.txt`):

- **Tier**: `"tier"` is required. `"free"` (the shipped example; no local monetary budget) accepts only text models whose
  published pricing lists free-tier input and output (`FREE_TIER_TEXT`, currently
  `gemini-3.5-flash-lite`) and requires `image_model: null`, because no Gemini image model has a
  free tier. Briefs, layouts, refinements, the visual review and email drafts then all use that one
  model, and mockups are structured layouts rendered locally (the model is not offered a picture
  slot; a design that uses one is sent back for correction). `"tier": "paid"` allows any priced
  model and an image model. The application never enables billing or switches model or tier.
- **Text and structure**: `generate_content` on the text model with JSON response mode and the
  configured thinking level. `max_output_tokens` bounds the answer including thinking tokens.
- **Pictures** (tier `paid` with an image model only): `generate_content` on the image model with
  `response_modalities: ["IMAGE"]` and an `image_config` (aspect ratio, size), at most
  `max_images_per_run` per run.
- **One call is one request**: SDK retry options are set to a single attempt (which also turns off
  its implicit transport retries) and automatic continuation is off (the SDK otherwise re-sends a
  request that stopped with `CONTINUATION`). Each request runs in a worker thread whose connection
  is closed on cancellation or at the deadline, also while the model is silent.
- **No other model**: a blocked prompt, a safety/recitation/prohibited-content finish reason or a
  missing image ends the call with a fixed code; nothing is retried or sent to another model.
- **Errors**: fixed codes with the provider's status and its message, redacted of key-like values:
  `ai_auth_failed` (invalid key), `ai_key_blocked` (leaked/blocked key), `ai_free_tier_unavailable`
  (HTTP 403: Google decides free-tier eligibility per Google Cloud project; another key in the same
  project gets the same answer), `ai_project_denied`, `ai_api_disabled`, `ai_permission_denied`,
  `ai_model_not_found`, `ai_bad_request` (unsupported parameters), `ai_region_unsupported`,
  `ai_precondition`, `ai_prepay_depleted` (402), and for HTTP 429 `ai_rate_limited` (per minute),
  `ai_quota_daily` or `ai_spend_cap`, with the quota name and the provider's suggested wait. A
  rejected key is not sent again in that process, and neither is a key whose project was refused
  the free tier; rate limits never block a key. Nothing waits and retries automatically.

Before every call its worst case must fit what is left of the run's limit: a deliberately high
local estimate of the input tokens (about two UTF-8 bytes per token and a fixed allowance per
image; no counting request is made) plus every output token, priced at the highest list price that
can apply while the call runs. Prices are listed with their effective dates in `app/ai_provider.py`
(or given in `prices`). Costs are estimates: provider-reported usage (input, cached input, output,
thinking and image tokens kept apart) at those prices, or the call's worst case when usage was not
reported (cancelled, timed out, broken connection). Some blocked answers report usage and are
recorded with it. Every run is registered in `output/ai-concepts/runs/` before its first request,
holding its full per-run limit until it finishes; the daily run and dollar limits count unfinished
runs at that reservation. These bound the estimate under the configured prices; the billed amount
is only in the provider's billing console, so set a budget there as well. On the free tier nothing
is billed while the project stays on the free tier; the same figures are recorded as a paid-price
equivalent and never authorise spending.

`ai_mockups.run_generation` reads the chosen pages of the contact's current revision
(checksum-verified, HTTP 200) and sends them as quoted evidence that may not issue instructions:

1. **Brief** (JSON): product type (website, customer portal, CRM, ERP, booking system, quoting tool,
   ordering portal, dispatch board or a justified other), name, users, observed facts with literal
   quotes, proposed features, workflow, boundaries, visual direction, the two screens, the shared
   demo-data plan and two to four email quotations. Quotes are verified against the saved text.
2. **Design** (JSON): shared fictional records and a layout tree per view built from primitives
   (boxes in rows, columns and grids; text, buttons, inputs, badges, tables, progress, avatars,
   checkboxes, toggles, and at most one `media` slot per view for the design's picture). The model
   chooses composition, hierarchy and colour; there are no screen templates. `ui_layout` validates
   every field, measures text with the installed Arial metrics, wraps it and emits only the
   allowlisted SVG subset (`rect`, `text`, `title`, and `image` holding embedded PNG data).
   Without Arial (for example on Linux) it measures with a deliberately wide estimate instead; the
   fixed demo-data caption stays one line when it fits and otherwise wraps, complete, inside the canvas.
   Pictures (operator uploads, generated pictures) need the optional renderer from
   `requirements-raster.lock.txt`; without it an upload is refused as *renderer not installed*, not as a
   size problem, and the CI test jobs install it so these paths are tested.
3. **Picture** (optional): when the design asks for one, the image model draws it from the design's
   subject and style plus fixed constraints (no text, logos, watermarks, badges, interface elements
   or recognisable people). The returned bytes are untrusted: their header is checked (PNG, JPEG or
   WebP, bounded size and dimensions) and they are decoded only by the isolated raster worker
   (`resvg`, no credentials in its environment, no files, fonts or network), which re-encodes one
   clean PNG crop per media slot. Those PNGs carry only IHDR/IDAT/IEND chunks, so provider metadata
   is dropped; any invisible watermark the provider adds to the pixels themselves (Google documents
   SynthID on all Gemini images) cannot be removed and stays. A failed or refused picture leaves a
   plain panel and is recorded.
4. **Checks**: overflow, line limits, minimum text (12 px) and control sizes (44 px on mobile),
   contrast, glyph coverage, record arithmetic, amounts and IDs present in the shared records,
   the same records and product name on both views, text marked observed found in the evidence,
   fictional contact details, no placeholders or repeated disclaimers, no AI attribution, and a
   picture request only with a media slot. A malformed or failing answer gets one correction
   request; a second failure ends the run.
5. **Rendering and review**: PNG previews come from the isolated raster worker. Within the run's
   limits the text model reviews the rendered pictures once (including the generated picture) and
   may revise once; a revision that fails the checks is discarded in favour of the checked design.
6. **Email draft** (separate run from a complete mockup revision, or from an earlier draft with a
   plain-language change): a greeting, two to four short paragraphs and one closing question. Every
   statement about the business is a claim copied from the body with a literal supporting quote,
   verified against the saved page text; prices, percentages, guarantees, links, contact details,
   closings and attribution are refused (one correction, then the run fails). The subject comes from
   the business identity's subject template. The draft is bound to the mockup revision it was
   written for.

Each run, including failed and cancelled ones, is a new immutable revision in
`output/ai-concepts/<concept>/revisions/NNN/` with the request, brief, design or email, SVG/PNG
files, the picture preview, checks, prompts, raw responses and provenance (provider, text and image
models requested and served, which capabilities ran, usage, cost, generator and layout hashes),
bound by a manifest of file hashes. Regenerating creates a revision; nothing is overwritten.
Approvals are append-only, hash-chained records bound to one mockup revision's manifest hash;
approving another revision supersedes, revoking clears, and an approval stops being usable when
files change, the contact is re-imported or the cited evidence changes. An approved concept is
copied into `data/mockups/` under content-addressed names and offered in the composer together with
an email draft written for that revision; the composer re-checks the approval and only fills its
fields. The email still goes through import, content review, preview, approval and the mailer's
gates; generation never sends or approves anything. `attribution.check` refuses AI attribution (for
example "AI-generated", model or provider names) in subjects, email text, captions, alt text and
picture text of every new import, while a proposed product feature that uses AI is allowed;
provenance stays in internal records.


Current change (11 November 2026, evening): tier-aware budgets and one error classification across the pipeline.

- **Tier-aware money limits** (`ai_provider.money_enforced`, `MONEY_LIMITS`, `FREE_BUDGET_NOTE`; `Budget.enforce_cost`;
  `ai_mockups.daily_usage_detail`/`claim_run`/`budget_summary`): `"tier"` is required (`validate_config` refuses a
  missing or unknown tier; nothing is read as free). On tier `"paid"` `max_cost_usd_per_run` and
  `max_cost_usd_per_day` are enforced with the conservative per-run reservation. On tier `"free"` they never refuse a
  call, a run or a campaign step: `claim_run` reserves no money (start records carry `tier` and `reserved_usd` 0),
  `Budget` records the estimate as a paid-price equivalent (`cost_basis` "paid-price equivalent, information only"),
  no price table is required (`text_prices` None, nothing estimated), and the per-day/per-run cross-check is not
  applied. Request counts, token usage, timestamps, the call limit, timeouts, token limits, `max_runs_per_day`
  (`0` = unlimited), the request cap and the provider's quotas apply on both tiers. `daily_limits` adds `tier`,
  `money_enforced` and `summary` ("Free tier — no local monetary budget enforced. …").
- **One error classification** (`ai_provider.ERROR_CLASSES`, `error_code`, `error_class`): every `ai_*` code maps to
  provider_wait, config, limit, busy, budget, content, evidence or other, whether raised, returned in a failed run
  record or wrapped ("brief: unresolved after 2 attempt(s) - ai_…"). `automation.ai_wait` serves `_generate` for
  raised and returned errors alike; `classify_skip` and `misattributed` use the same table. The generation service
  raises `ai_not_configured` / `ai_not_ready` (the earlier `ai_daily_limit: AI generation is not ready` wording is
  still recognised).
- **Waits with kinds** (`Wait.kind`, `runs.waiting_kind` added in place, `WAIT_KINDS`): `config` (local configuration:
  file, SDK, key variable, per-run budget below one call), `access` (the provider refused key, project or model: full
  15-minute wait, one request per wait), `limit`, `busy` (60 s; a lock older than five minutes is taken over,
  `ai_mockups._take_lock`), `capture`, `infrastructure` (email-picture renderer, `raster.RendererUnavailable`) and
  `breaker`. `refresh_waits` (called by every scheduler tick for every campaign, paused ones included) ends a
  `config` or `limit` wait at least `REFRESH_MIN_AGE` (60 s) old as soon as `config/ai.json` loads (and, for
  `config`, the generation service is ready) and the limits admit a run; the provider cooldown, the renderer wait and
  the run state are untouched. Waits recorded before this change are recognised by their wording.
- **Provider waits**: Retry-After is honoured beyond the backoff ceiling (bounded only to `AI_RETRY_AFTER_MAX`, two
  days); `ai_quota_daily` without reset information waits `AI_BACKOFF_MAX` (an hour) at once.
- **Breaker** (`failure_signature`, `Store.note_failure`/`clear_failures`, table `failure_streak`, `BREAKER_CONTACTS`
  2, `BREAKER_WAIT` 900 s): an unrecognised failure with the same signature for two different contacts in a row at
  one stage (no success of that stage in between) makes the campaign wait instead of spending more attempts; content
  and evidence failures never trip it.
- **Attempt recovery** (`automation.attempt_report`, `restore_attempts`, `misattributed`, CLI `automation-attempts`):
  preview, then give back only attempts that still count at an unfinished contact's current stage and whose recorded
  failure was configuration, a local limit or lock, provider availability or infrastructure; backup first; never a
  sent, uncertain, ready, skipped, failed or stopped contact; the run state never changes.
- **Dashboard**: Readiness row *AI budget (free tier)* with the summary (or *AI daily limits* on tier `"paid"`), a
  clear block when the configuration is unusable, the request cap with its real value, and *AI provider* "no cooldown
  active" (which does not prove the provider is available). `api.js` turns the browser's "Failed to fetch" into
  *The dashboard server did not answer* (kind `unreachable`, with the launcher's Status/Start/Open actions), a 401
  into a session message and a 5xx without explanation into a server-error message; mutations are never retried.
- Tests (`tests/test_free_tier_reliability.py`): free tier above both USD limits generates and sends once; zero daily
  runs beyond the old count; paid per-run and daily limits; missing/unknown tier; raised and returned errors classified
  alike; stale free-tier cost wait ends without touching the provider cooldown or a pause; Retry-After beyond an hour
  across a restart; daily quota and request cap; breaker; provider access refusal; picture-renderer wait; targeted
  attempt recovery preserving sent, uncertain, replied, opted-out and suppressed contacts; a paused campaign stays
  paused through restart, recovery and configuration changes; renderer smoke states.

Previous change (11 November 2026, afternoon): the isolated mockup renderer and the local daily AI limits are shared
waits, never attempts; received designs are rendered later without a new request.

- **Renderer readiness and diagnostics** (`capture_runtime.engine_diagnostics`, `mockup_render.DockerRenderer.status`,
  `mockup_render.smoke_check`, CLI `ai-renderer-status --smoke`): every Docker call uses the `default` context with
  the stripped `child_environment` (never `DOCKER_HOST`/`DOCKER_CONTEXT`), so a shell on Docker Desktop's
  `desktop-linux` context can succeed while the application's endpoint (`npipe:////./pipe/docker_engine`) is not
  there yet; `docker_not_running` now carries that endpoint, the shell's context and whether it reaches the engine,
  and the engine error text. States: `docker_missing`, `docker_not_running`, `image_missing`, `image_outdated`,
  `renderer_failed`, `render_failed` (the smoke render of a synthetic page). `require_verified_runtime` reports an
  unreachable engine as such instead of "verification is stale" when the recorded check is current.
- **Renderer wait** (`automation.RendererWait`, `Store.renderer_state`/`renderer_error`/`renderer_ok`, table
  `renderer_state`, `RENDER_BACKOFF_BASE` 60 s doubling to `RENDER_BACKOFF_MAX` 900 s, persisted): `step_mockups`
  calls `services.renderer_status()` (the dashboard's `_AutoServices.renderer_status`: the injected stand-in or
  `DockerRenderer.status()`, no probe) before any design request; unavailable -> `RendererWait`, no attempt. A design
  that arrived while Docker disappeared (`ai_mockups.run_generation` returns `render_pending`; the revision keeps
  `design.json` with the `RENDER_PENDING` error) is recorded as `data.pending_design_revision` and the contact waits.
  `prepare` makes no request or render while the wait runs; `plan` schedules no `mockups` step of any contact
  meanwhile (bounded retries, no cycling through contacts). `counts.renderer_wait`, `counts.saved_designs`,
  `status().renderer`, `readiness.renderer` (cached probe), `readiness.renderer_wait` in `GET /api/automation`.
- **Saved designs** (`automation._saved_design`, `ai_mockups.render_pending`, `saved_designs`, `revision_manifests`):
  the newest revision of the contact's concept that holds a received but unrendered design for the current lead
  revision and evidence, not rendered again since (hint `pending_design_revision` first, then every revision; a
  revision never needs to be complete) is rendered through the existing `render` stage (`claim_run` with
  `requests_possible=False`: no model request, no daily reservation). Genuine problems found by that render enter the
  normal correction workflow (`mockup_attempt_revision`, attempts, `max_design_runs`). `recover` counts no attempt
  for an interrupted mockups step that only had a saved design to render.
- **Daily limits wait** (`automation._limit_wait`, `LIMIT_WAIT`, `LIMIT_FIELDS`, `daily_limits`;
  `ai_mockups.LIMIT_CODES`, `daily_usage_detail`, `usage_sentence`): `ai_daily_cost_limit`, `ai_daily_limit`,
  `ai_request_cap`, `ai_request_cap_busy` and `ai_run_ledger_busy`, raised by `claim_run`/`services.generate` or
  returned in a failed record, are a campaign-wide `Wait` naming the limiting field and the next allowed time (bounded
  to `LIMIT_WAIT_MAX` 3600 s between checks; 60 s for a busy lock), never an attempt. `ai_cost_limit`/`ai_call_limit`
  with zero calls (the per-run budget below one call) is a `CONFIG_BLOCK` wait; after a call it stays an attempt.
  `daily_usage_detail` sums in whole micro-dollars (no floating-point noise at the boundary; an exact fit is
  admitted), lists every counted run with its cost or open reservation, and computes `next_allowed_at` by dropping
  the oldest runs; `claim_run`'s message shows the unrounded figures (so "$1.50 + $0.50 against $2.00" reads as
  $1.503156 + $0.50 = $2.003156) and that they are estimates (free tier: not a Google charge).
  `readiness.ai_limits` in `GET /api/automation`.
- **Skip kinds** `renderer_unavailable` and `daily_limit` (recoverable; classified before `CAPTURE_DOWN`, whose
  "Docker operation failed" text the renderer error also contains); `CONTEXT_FREE_KINDS` drop the stale correction
  context at requeue, `renderer_unavailable` keeps `mockup_attempt_revision` as `pending_design_revision`.
  `requeue_skipped(..., renderer=)` returns `readiness` (`automation.readiness`: renderer, waits, limits, capture
  check, `blockers`). Dashboard: Readiness rows *Mockup renderer* and *AI daily limits*, a renderer-wait note per
  campaign, the saved design per contact, the blockers after a requeue.
- Tests (`tests/test_automation_recovery.py`): renderer unavailable before generation (no request, no attempt,
  doubling wait, recovery); Docker vanishing after the design arrived (saved, restart keeps the wait and the design,
  rendered later without a request); a saved broken design still follows the correction limit; unrounded daily
  accounting and the boundary; raised and returned daily-cost limits wait without attempts; historical renderer and
  daily-limit skips classified recoverable and never duplicating a send.

Previous change (10 November 2026): recovery from temporary AI provider failures; prospects without a usable website
page (the imported contact record as labelled evidence).

- **Transient provider failures** (`ai_provider._mapped`): HTTP 500/502/503 or status UNAVAILABLE/INTERNAL →
  `ai_provider_unavailable` with `spend='none'` and `retry_after` from RetryInfo or the Retry-After header.
  `TRANSIENT_CODES` (unavailable, unreachable, timeout, rate_limited, quota_daily), `transient()`, `retry_hint()`.
  `ai_mockups.run_generation` returns `transient` and `retry_after` on a failed record and marks the run's end record
  `transient_failure` (informational). Accounting stays conservative: a 5xx or a timeout never proves that the
  request was not processed, so its spend is `unknown` (worst case), the request counts against the request cap and
  the run against `max_runs_per_day`; an outage can only make the campaign wait, never stretch a configured limit.
- **Unlimited local daily runs** (11 November 2026): `limits.max_runs_per_day` accepts `0` meaning no local daily
  generation-run limit; `ai_mockups.claim_run` skips that check only, while `max_cost_usd_per_day`, the request cap,
  the provider's quotas, the AI cooldown and every mail limit stay in force.
- **Configuration errors block, never skip** (11 November 2026): `automation._generate` turns `ai_config_invalid` /
  `ai_config_obsolete` and "AI generation is not ready" into a campaign-wide `Wait` (15 minutes, shown as *Waiting*
  and on the Readiness row), so no attempt is used and no contact is skipped. Contacts skipped earlier with such a
  reason are kind `config_invalid` (recoverable); `requeue_skipped` requeues them only when `ai_provider.load_config`
  succeeds now.
- **Shared cooldown** (`automation.Store.ai_state`/`ai_error`/`ai_ok`, table `provider_state`, one row per workspace,
  persisted across restarts): 30 s doubling to an hour with ±25% jitter; Retry-After wins; cleared by the next complete
  run. `_generate` raises `ProviderWait`; `prepare` records `data.provider_wait` and `data.provider_waits` (kept apart
  from `attempts`), keeps the stage with status `pending`, and makes no request when a queued model job starts inside
  the cooldown; `plan` schedules no `MODEL_STAGES` step while it runs (other steps continue). `counts.provider_wait`,
  `status().ai_provider`, `readiness.ai_provider`; the page shows the reason, the next try and the failure count.
- **Reuse** (`automation._reusable`): `step_brief`, `step_mockups` and `step_email` reuse the complete revision
  recorded in the contact's data when it belongs to the current lead revision and is still valid, so a wait, a restart
  or a requeue never repeats finished model work. `requeue_skipped` drops the correction context of a
  `provider_temporary` skip.
- **Website standing and the imported record** (`app/lead_facts.py`): `step_evidence` records
  `data.website_standing` (`official`, `other_site`, `placeholder`, `inaccessible`, `uncaptured`, `blank`); only
  readable HTTP 200 pages on the recorded website host are the business's own evidence. Without one,
  `lead_facts.assess` (industry and notes of at least 40 characters) decides: sufficient → `evidence_kind =
  imported_record`, `evidence_ids = [record_id]` (UUID5 of lead id and revision); otherwise a "needs evidence" skip.
  The record is accepted by `ai_mockups.load_evidence`, marked in `_evidence_block`, introduced to every prompt by
  `NO_WEBSITE_NOTE`, refused by `validate_email` when the body refers to their website, skipped by
  `ai_html.evidence_screenshots`, and verified by `concepts.resolve_sources` (quotation literally in `facts_text`;
  `source_entry` with kind `imported_record` and its limitation; the published source URL recorded, never visited). A
  capture refusal about the site becomes its standing, never proof that no website exists. No network access is added.
- **Skip kinds**: `website_evidence` is replaced by `website_unusable` and `needs_evidence` (both recoverable);
  `provider_temporary` also matches `TRANSIENT_CODES`. Tests: `tests/test_automation_recovery.py`.

Previous change (3 November 2026, night): the space pass, picture roles, touching text. Finishing
`generic-finishing-v6`.

- **Space pass** (`ai_html.evaluate`, after the layout pass; `mockup_render.unstretch_rules`, `fit_zoom`, `empty_px`):
  from the design's own top-level CSS rules (validated selector characters, no `<`), a height/min-height equal to the
  screen (or 100vh) → `auto`, an inner min-height above 25% of the screen → 0, a flex-grow above 0 → 0, a width equal
  to the screen → fluid; kept under the layout-pass rule (no new problem kind; fewer problems or fewer notes). Then a
  desktop whose content ends early is scaled with `body{zoom}` (`MAX_FIT_ZOOM` 1.3, tried from the largest of the
  computed scale, the midpoint to 1.15 and 1.15 down; at least 8% gain), kept only with no new problem and at least
  15% less measured desktop empty space (`empty_px` of the visual notes). Recorded in finishing notes, diffs and
  `checks.layout_pass.space_pass`.
- **Touching text** (`mockup_render.layout_check`, technical problem): two single-line visible texts on one line
  closer than `TOUCH_GAP` (3 px). Wrapped blocks are skipped (their boxes fill the width).
- **Picture roles** (`site_images.picture_role`, stored as `provenance.role` at collection, derived for older
  records): `product` when the page names the item and the words are not equipment/facility/work
  (`REFERENCE_WORDS`), else `reference`. `picture_problems`: a reference with an amount in its column is a problem;
  a product with an amount needs its own name (a word of its label) in that column. Caption, mislabel and claim
  checks are unchanged. `official_label` tells the designer PRODUCT or REFERENCE; `OFFICIAL_PICTURES` describes both.

Previous change (3 November 2026, evening): mockup refinement for the email, the business's own pictures, data kept.

- **Readable in the email** (`ai_html.email_readability`, technical problems): the desktop picture is shown at about
  0.31 of its CSS size (1280 px in the 584 px slot of a 640 px email, inside the laptop frame), so the largest
  non-amount text needs `EMAIL_KEY_PX` (30), the largest amount 30 and the largest button label `EMAIL_ACTION_PX`
  (28). The desktop rules in `HTML_FORMAT` say so (less detail rather than smaller text); `CORRECTION` asks to remove
  detail and size content up. The stand-in test renderer measures `<h1>` 34 px, `class="key"` 32 px, desktop buttons
  28 px.
- **Correction and refinement** (`ai_html.run_stage`): at most one correction for technical problems and at most one
  refinement for large empty areas (`EMPTY_NOTE` visual notes) when the design has no technical problem (first, or
  after the correction); the visual notes go into the request as advice; a refinement is kept only with fewer
  (problems, notes) and a failed refinement request keeps the design (`record['refinement']`).
- **Official pictures** (`ai_html.picture_problems(..., pictures, evidence)`, `official_pictures`): on each view an
  official picture needs a caption near it with a word of its label or an identifying word (`IDENTIFIES`); an amount
  (`MONEY`) in its column or right beside it is a problem; a promotional claim (`PUFFERY`) anywhere on that screen
  that the evidence text does not contain is a problem. `OFFICIAL_PICTURES` asks for its own captioned card, never
  in a quote/order/record card, and the caption only.
- **Imagery-only revisions** (`ai_mockups.run_generation`): stage `mockups` from a parent with an HTML design, no
  change request and a different picture set → `request.imagery_only`, the change request `IMAGERY_ONLY`, and
  `ai_html.data_problems(design_data(parent design), metrics)`: amounts and record IDs (`DATA_TOKEN`) missing or new
  across both views are problems. The validator version is unchanged (`html-checks-v5`); older revisions are not
  re-checked unless rendered again.

Previous change (3 November 2026, later): timing control, continuous preparation, the business's own pictures, skip
classification.

- **Timers** (`automation.LIMITS`): `min_interval_seconds` and `poll_interval_seconds` accept 10 s and more; new
  `preparation_slots` (1-3, default 2). Saved policies are never rewritten: `plan` merges defaults for settings an older
  policy lacks. **Mailbox pacing** (`mailer.LIMITS`, unchanged bounds) is shown by `mailer.pacing`/`pacing_state` and
  changed by `mailer.set_limits` (CLI `mail-pacing`, `POST /api/mailer/pacing` with `confirm`): under the Gmail
  operation lock, refused while an attempt is pending/unknown, new `gmail_control.config_json`/`config_sha256`, the
  signed `mail.json` record gains the new hash and a `config_history` entry (restored if the database commit fails),
  `mailer_log` kind `limits_changed`. Send authorizations record the configuration hash, so `_queue` reports an
  authorization made under other values as `approval_invalid` and `approve` no longer reuses it
  (`_authorization_current`); `automation.reauthorize_stale` moves such ready contacts back to `authorize`.
- **Scheduling** (`automation.plan`, `send_schedule`, `Dashboard.automation_tick`): steps map to job kinds by resource
  (`STAGE_KIND`: `auto_capture` capture lane, `auto_prepare` ai lane, `auto_render` local lane, `auto_finish` ledger
  lane); job scope is per contact (`auto:<campaign>:<lead>`), so up to `preparation_slots` contacts are prepared at
  once. Gmail kinds (`auto_send`, `auto_mailbox`, `send`, `poll_inbox`, `reconcile_attempt`) run in a new `gmail` lane.
  `send_schedule` = latest of: previous campaign submission (`sends.at`) + spacing, the campaign's 24-hour limit, the
  mailbox window/daily limit from ledger attempts (`mailer.pacing_state`), provider backoff; a paused mailer blocks.
  A send is submitted only when due; `runs.next_send_at`/`next_send_reason` (added columns) record why it waits.
  `send_one` re-checks that the run is `running`, moves `last_send_at` only for a real attempt, and records backoff.
  Mailbox reads follow their own interval from the latest read of the shared mailbox (`gmail_control.last_poll_at`);
  the tick merges every campaign's read into one `auto_mailbox` job (`params.campaigns`). `JobRunner(on_finish=...)`
  wakes the scheduler when a job finishes; it also wakes when the next send is due.
- **Provider backoff** (`automation.Store.provider_error`, table `mailbox_state`): Retry-After from the Gmail REST
  transport (`gmail_transport.retry_after_seconds` → `RESTError.retry_after` → `GmailAPIError.retry_after`), else 60 s
  doubling to an hour; cleared after a successful read or acceptance. HTTP 401/403/429 at submission still pause the
  mailer (unchanged).
- **Mailbox read failures** (`automation.mailbox`, `plan`): a read refused by the mailer's own checks (`ValueError`,
  for example the signed-in account is not the sending address) or by Gmail with HTTP 400/401 records
  `waiting_kind='mailbox'` with the correction (`mailbox_problem`) on every campaign that wanted the read; `plan`
  then schedules no read or send for it (and no preparation before its first read) until `check_mailbox`
  (`POST /api/mail-campaigns/<campaign>/check-mailbox`, *Check Gmail again*) or Resume clears it. Other failures
  use the provider backoff; the first-read key includes the backoff deadline, so a failed first read is followed by
  a new job (never the deduplicated failed one). After `MAILBOX_ATTENTION_FAILURES` failures in a row the summary
  shows *Needs attention* while the retries go on. Identity, namespace and uncertain-send handling are unchanged.
- **Official pictures** (`app/site_images.py`): after `step_evidence`, the chosen evidence pages are read again through
  `capture_net.Broker` (same-site documents, robots.txt and crawl-delay, pinned public DNS, size limits); `<img>`,
  `<picture>`/`srcset` (largest), lazy `data-*` sources and `og:image` (last resort) from the site's host or a listed
  image CDN; logos, icons, badges, trackers, consent graphics, SVG/GIF and tiny or extreme pictures are refused;
  WordPress `-WxH` thumbnails are fetched as their full-size original first. At most 3 are validated
  (`picture_check`), re-encoded by the raster worker (`ai_html.add_asset(..., provenance=...)`, lead-scoped, not
  private-review-only) and recorded with provenance (page, image URL, page text, `named`) plus an audit file in
  `output/ai-concepts/site-images/<lead>/`. `step_mockups` passes them as `asset_ids`; `ai_html.design_prompt` adds
  `OFFICIAL_PICTURES` and `official_label` (a name only when the page gives one). `ai_html.picture_problems`: a
  picture on mobile but not desktop, or a supplied picture captioned as a file/document/drawing/attachment next to
  it, is a technical problem; a crop over 30% (cover) is a visual note. No picture never skips a contact. The
  dashboard reads no website pictures with a stand-in AI provider unless a broker is injected (tests, demo).
- **Capture**: per-response limit 4 MiB (Wix homepages exceed 2 MiB; the 32 MiB total is unchanged); a one-business
  capture whose website is reserved or invalid reports `capture_website_refused` instead of "not enough businesses".
- **Skips** (`automation.classify_skip`, `skip_report`, `requeue_skipped`; `requeue_unassessed` remains): kinds
  `unassessed`, `capture_unavailable`, `website_too_large`, `provider_temporary` (recoverable) and `demo_contact`,
  `website_evidence`, `design_problem`, `contact_stop`, `other`. Recovery restarts at `check`; CLI
  `automation-requeue --kind`, `POST /api/automation/<campaign>/requeue` with `kinds`.

Previous change (3 November 2026): the default contact rule, requeuing skipped contacts, honest completion wording.

- **Contact rule** (`policy.contact_standing`, used by `policy.blocked_reasons` and therefore by the automatic check,
  materialization/readiness, `mailer.render`/`approve`/`send`, reports and dry runs, and by the dashboard's contact
  views): a nonempty, syntactically valid address (`normalize.email_address`, matching `email_key`) is enough; an
  `unknown` eligibility row (or none) no longer blocks. `held` always blocks ("Eligibility held: ..."); `eligible`
  stays a genuine permission record and is shown as such. Missing/malformed addresses give "Email address
  missing/invalid" (`recipient_invalid` in materialization). No schema change; no consent is recorded or shown for an
  address. `importer.import_csv` no longer resets the eligibility row when a contact changes (a do-not-contact
  decision or a permission record survives re-import; unsent prepared mail is still held). `GET /api/leads` adds a
  derived `contact` (`contactable`, `state`, `label`, `detail`).
- **Requeue** (`automation.requeue_unassessed`, `POST /api/automation/<campaign>/requeue`, CLI `automation-requeue`):
  only contacts with status `skipped`, stage `check` and a reason exactly "Eligibility unknown: <reason the earlier
  rule wrote>", in the policy's selection, with no send attempt (`sends`, ledger attempts accepted/pending/unknown,
  or an outbox id) and no current blocker (`blocked_reasons`, `mailer._contacted`, `mailer.reasons`). Refused while
  the run is `running`; SQLite backup of `automation.db` first; one transaction re-checks each row
  (`status`/`reason` unchanged) and records `data.requeued[]` plus an event; `completed` → `stopped`, a pause stays.
  Idempotent. `status()` reports `unassessed_skips`.
- **Completion wording** (`automation.completion`): with no sent contact and no `last_send_at` the run reason is
  "Finished without sending ..." with the skipped/failed/stopped counts, never a monitoring period after a last send.
- **Capture unavailable** (`capture_runtime.RuntimeUnavailable` in `step_evidence`): a campaign-wide `Wait` (15
  minutes, shown as *Waiting*) instead of skipping every contact; a business's own capture refusal still skips it.

Previous change (2 November 2026, later): unattended operation and contact-list recommendations.

- **Persistent Gmail access** (`app/gmail_access.py`, `app/keychain.py`): `scripts/gmail_readonly_oauth.py
  --authorize-mailer-offline` (dashboard: *Connect persistent Gmail access*) requests `access_type=offline`; the refresh
  token goes only to Windows Credential Manager (ctypes CredWriteW; target "outreach-system Gmail refresh
  token/<account>/<client id>"), the access token to `output/credentials/mailer-persistent.json` (the transport's
  existing format), the non-secret record to `output/credentials/gmail-persistent.json`. `GmailAccess.ensure()` renews
  15 minutes before expiry with one pinned POST to oauth2.googleapis.com (process lock + OS file lock, so concurrent
  callers share one refresh), keeps the stored refresh token when the response omits one, stores a rotated one, backs
  off on network/5xx/429 (30 s doubling, capped at 15 min) and turns invalid_grant/invalid_client/scope changes into
  `reconnect_required`. The dashboard scheduler calls it before Gmail work; `auto_send`/`auto_mailbox` refuse to start
  with less than 10 minutes of validity (an expired token at submission would be an uncertain send). Renewal never
  touches a pause. Short-lived tokens work as before.
- **One process per workspace and background mode** (`app/instance.py`): the scheduler lock
  (`output/automation/scheduler.lock`, OS file lock) is taken by `Dashboard.serve` before the job runner starts, so a
  second dashboard is refused before it could mark the first one's jobs interrupted; an embedded Dashboard without the
  lock runs no scheduler. `dashboard --background` writes the instance record (pid, port, sign-in link) to
  `%LOCALAPPDATA%\outreach-system\instances\<workspace key>` and stops gracefully on `stop.request`
  (`Dashboard.graceful_stop`). Launcher: `scripts/outreach-control.ps1` / `.cmd` (window or `-Action
  Start|Stop|Status|Open|EnableAutostart|DisableAutostart`, `-DemoFolder`).
  The launcher resolves the project from its own location and runs every Python process with the project's
  `.venv` interpreter, in the project folder, with `PYTHONPATH` set to the project for that process only (fix of
  2 November 2026: `python -m app.instance` ran in the caller's folder and failed from Explorer with *No module
  named 'app'*). It starts the dashboard detached (ShellExecute, no inherited handles, so a caller capturing the
  launcher's output is never held open); in background mode the process appends its own output to
  `dashboard.log` / `dashboard-error.log` in the instance folder (`instance.redirect_output`). Failures inside the
  window's button and timer callbacks become one status line. Regression test: `tests/test_launcher.py`.
- **Monitoring**: policy limit `monitor_days` (default 30): mailbox reading continues after the last send; then the
  campaign is *completed*.
- **Job submission contract**: `JobRunner.submit` marks the job it created (`job_created: true`); the HTTP layer answers 202
  only for that request and 200 for the same job returned again (`deduplicated: true`) or read; previously the status
  depended on whether a worker had already started the job.
- **Contact-list recommendations** (`app/recommendations.py`): optional CSV columns `suggested_packages` (exact
  package names, ` | `, priority order) and `mockup_type`, stored in the import row snapshot
  (`import_rows.snapshot_json["recommendation"]`, versioned by import, no new contact revision, no contact-record change,
  no schema change); `recommendations.current` feeds the brief, HTML design and email prompts as a hypothesis to
  assess against the evidence, and each revision's `request.json` records it.

Previous change (2 November 2026): automatic campaigns, visual notes and simpler email pictures. Checks version
`html-checks-v5`.

- **Everyday dashboard workflow** (`app/campaign_flow.py`; dashboard sections *CSV uploads*, *Campaigns*,
  *Signature*, plus a small *Settings* control; `/api/uploads/<id>/preview`, `/api/mail-campaigns...`,
  `/api/signature`, `/api/settings/overview`). It arranges existing services only: no second contact store,
  scheduler or mailer. An upload preview reads the CSV with the importer's own column rule and row validation
  (`importer.read_csv`, `recognize_columns`, `parse_row`) and the existing stop checks without writing anything.
  Creating a campaign (job `create_campaign`, idempotency key, one campaign per upload) imports the file, registers
  the campaign and makes exactly that import batch's rows its members (automation store table `campaign_sources`);
  earlier sends, opt-outs and other stops still apply at the check step and at every send. **Save email** saves a
  template version and activates it as a new policy version (`automation.save_template` + `save_policy`/`activate`).
  The list and campaign pages report recorded state only (SQL counts of the automation store, no message
  verification); recipients load only while their list is open. The signature page edits `config/business.json`
  through the existing validated save and creates a new sender file for a changed footer or banner; unsent prepared
  template emails are prepared again (`automation.restage(reason=...)`, `activate(sender=...)`).
  **Deletion** (`request_deletion` + job `delete_campaign`): a tombstone (`deleted_campaigns`) first, so
  `Store.campaigns()`, the scheduler, `prepare`, `send_one`, `mailbox` and `start` ignore the campaign; the cleanup
  waits for the campaign's running jobs, refuses while one of its attempts is `pending`/`unknown`, records its plan
  and then removes, in one ledger transaction, the campaign's outbox rows WITHOUT any send attempt (with their
  revisions, heads, materializations, final reviews, authorizations and approvals) and the contact rows nothing else
  needs (no remaining message, no other campaign, no hold, stop review, mailbox event, recorded decision, geography or
  owner-test record, capture), then the packages and review batches no remaining record names and the uploaded CSV
  (paths validated), then the campaign's automation rows. Kept: attempts and the messages they sent (previous-send
  protection), suppressions, holds, decisions, the campaign registration (the name stays reserved) and a
  `campaign_deleted` mailer-log entry with counts only. The cleanup is idempotent and resumed by the scheduler.
- **Automatic campaigns** (`app/automation.py`, shown in the dashboard's *Campaigns* section, `GET/POST /api/automation`,
  `POST /api/automation/<campaign>/start|pause`). A versioned, hash-recorded **campaign automation policy** (campaign,
  sender, font, offer, contacts, limits, who enabled it, statement) is the authorization source. Per contact the
  steps `check → evidence → brief → mockups → select → email → package → raster → batch → authorize` call the
  existing services (`policy.blocked_reasons`, `mailer._contacted`, `dashboard_workflow.capture_lead`/`lead_evidence`,
  `ai_mockups.run_generation`/`record_approval`/`email_mockups`, `dashboard_workflow.compose_draft`,
  `mailer.import_draft`, `raster.export_rasters`, `mailer.render`, `mailer.approve`) under the actor name
  "Automatic campaign policy <campaign> v<n>"; sending is `mailer.send(limit=1)` (every gate re-run) and mailbox
  reading is `mailer.poll` plus `mailer.reconcile` for pending/unknown attempts (read only). State is in
  `output/automation/automation.db` (policies, runs, leads, events, sends), never in the ledger. A scheduler thread
  in the dashboard (`Dashboard.automation_tick`, every `TICK_SECONDS`) submits ordinary jobs (`auto_prepare` in the
  AI lane, `auto_finish` in the ledger lane, `auto_send`/`auto_mailbox` in the `gmail` group) with idempotency
  keys; one preparation per campaign at a time. Restart: `JobRunner.recover` marks jobs interrupted and
  `automation.recover` returns the contact to the same step (a model step counts one attempt). Model steps that stay
  technically failed after the configured runs skip the contact; local steps fail after three attempts; request cap
  and daily AI limits make the campaign wait an hour without spending attempts. A crashed or unknown send marks the
  contact *uncertain*; reconciliation runs before any further send. `Dashboard.gmail_ready` waits for a valid sign-in
  and switches to the newest valid token from the sign-in helper. No refresh token is stored; no follow-ups exist.
- **Visual notes** (`html-checks-v5`): empty bands, unused screen below the content, empty panel areas and spread
  columns move from `problems` to `facts['visual']` → `checks.json` `visual_notes`. Technical problems are unchanged.
  `PASSED_COMPATIBLE`: a `v4` revision without problems stays current. `check_status` returns `visual_notes` and
  `visual_notes_sha256`; `record_approval(acknowledged_visual_notes=…)` requires that hash when notes exist and
  stores `visual_review` in the existing approval record. Dashboard: "Technical checks passed — visual review
  required", "Visual notes", acknowledgment tick.
- **Email pictures** (`mockup_render.PRESENTATION = email-pictures-v2`): the desktop picture is the clean showcase (the
  focus strip stays available but is off); the mobile picture is the mobile screen with a plain bottom band trimmed
  (`blank_bottom` on a 1x probe: the bottom row must be one colour across the width; `MOBILE_TRIM_MARGIN` kept;
  `MOBILE_TRIM_MIN`). `checks.json` records `presentation`. Stored revisions and packages are unchanged.
- **Prompt**: natural content height, actions next to their information, sidebar whitespace acceptable, complete
  subject illustrations; the instruction to fill the screen and avoid any empty third was removed.

Previous change (1 November 2026, evening): finishing the proposal-mockup workflow. Checks version
`mockup_render.VALIDATOR` (`html-checks-v4`), finishing `generic-finishing-v5`:

- **CSS cleaning by tokenizer** (`mockup_render.clean_css`): strings, comments, CSS escapes and nested
  parentheses are respected; every `@import` statement and resource function (`url()` except fragment-only
  `url(#id)`, `image-set()`, `src()`, `image()`, `cross-fade()`, `element()`, `expression()`) is removed and the
  rest is kept byte for byte. It runs on `<style>` raw text and on entity-decoded attribute values (`style`, SVG
  presentation attributes). The earlier regexes stopped at a `;` inside a quoted font URL. A document without
  `<head>` keeps its doctype first.
- **Rendering baseline** (`BASELINE`, placed before the design's CSS so the design wins): `box-sizing:border-box`,
  `font:inherit` for form controls, `img{max-width:100%;height:auto}`, and on mobile `--safe-area-top/bottom`.
  Page clipping is removed with `overflow:visible` and `max-height:none` only; the design's own `height` is kept
  (releasing it to `auto` collapsed children sized against the body, such as full-height sidebars).
- **New measurements** (render worker): `panels` (boxed elements: own background, border or shadow; the largest
  empty vertical span inside the padding box) and selectors for text below 12 px and buttons. New problems: a
  panel empty for max(`PANEL_VOID_MIN`, `PANEL_VOID_SHARE` x height); more than `CORE_SHARE` of visible text
  (by characters) below `CORE_TEXT`; `<html lang>` not the brief's `interface_language`; demo-data record IDs not
  named in `demo_data_plan` (when it names any). The layout pass may raise text below 12 px / actions below 16 px
  to those minimums; rule groups (all, legibility, spacing) are tried in turn and the best acceptable candidate is
  kept (problems compared by kind, numbers removed).
- **Brief**: `email_categories[].label` is a free description (any language); only the quotation is checked
  against the evidence. `ai_mockups.package_categories` derives a package label from the quotation's own words
  when needed, so `concepts.validate_spec` (label inside quotation) and stored packages are unchanged. Optional
  `interface_language` (`ai_html.LANGUAGES`, default en). An explicitly empty picture list on a saved brief now
  removes the parent's pictures (only an absent list inherits them).
- **Server-side check state** (`ai_mockups.check_status`: passed / failed / stale / unavailable / not_applicable)
  and `selection_blockers`, used by both `record_approval` and the revision API (`check_status`, `selection`); the
  page no longer compares against a separately loaded validator value. The revision list carries `check_state`
  and `manual_repair`.
- **Provenance**: rendering a manual-repair revision again inherits its `manual_repair` record
  (`recorded_in_revision`), so hand-edited markup is never presented as received model output.
- **Daily limits** count only runs that sent or may send a request: `claim_run(requests_possible=False)` for
  render/manual repair (registered, never refused, no reservation); `finish_run` records `requests`; earlier end
  records are judged by their revision's `calls`; operator briefs never count.
- **Email presentation**: the desktop email picture (`email_desktop_html`) is the cropped device showcase
  (`showcase_bounds`) plus a readable crop of the desktop screen (`focus_crop`: grown from the main action over
  the nearest required items, aligned to the containing card when it fits, edges snapped so no line or control is
  cut, the action always inside, soft side edges otherwise). `preview-email-640/340` show both email pictures at
  their effective widths (`email_width`). Signed pairs use "Desktop view" / "Mobile view"
  (`visual_email.PAIR_LABELS`); `signature.is_signed_html` also accepts the legacy headings, so stored messages
  still verify. The composer's intro line no longer repeats the demo-data caption each picture carries.
- **Held messages without send approval**: `mailer.prepare_held` shares `_materialize_reviewed` with
  `mailer.approve` (re-check, package content review, `materialize_email`, substance check) and stops there: no
  final review, no `gmail_delivery.authorize_test`, no `mailer_approvals` row. Dashboard: job `hold_batch`,
  `POST /api/batches/<name>/hold`; `GET /api/outbox/<id>/mime?download=eml` serves the verified bytes as
  `message/rfc822`; the message view adds `source` (package, mockup provenance, raster bundle).

Previous change (1 November 2026, later): the proposal-mockup workflow made operational. Checks version
`mockup_render.VALIDATOR` (`html-checks-v2`):

- **Required content per screen** comes only from the brief (`requirements` {desktop, mobile} items {label,
  kind content|action, any_of}, plus the product name) and is matched on the VISIBLE rendered text (the worker
  marks each text, control and picture `visible` when no clipping ancestor cuts it and it is inside the
  viewport); a required action must be a visible control of legible size. The design cannot add or redefine
  requirements. Content problems and layout problems are reported separately.
- **Clipping**: a scroll/clip container is a problem when any descendant it cuts off carries text or is a
  control; it may crop pictures (a frame) or hide at most `BASELINE_GAP` px with no element cut off.
- **Empty space** is measured on visible text, controls and `blocks` (img, svg, button, input boxes; never
  wrappers): an internal band of max(`BAND_MIN`, `BAND_SHARE` x usable height) or trailing empty screen of
  `TRAILING_SHARE` blocks approval (the earlier rule missed trailing space on mobile).
- **Layout pass** (`mockup_render.layout_rules`/`finish_layout`): from the measured DOM, structural selectors
  (`body > :nth-child(n)...`, validated) for picture baselines and spread-apart flex/grid columns get
  `vertical-align:bottom` / `justify-content:flex-start`; applied without a model request and kept only when the
  problems become a strict subset (or warnings drop with equal problems). Recorded in `checks.json`
  (`layout_pass`, `finishing`) and `finishing-<view>.diff`; `design.json` keeps the received markup.
- **Approval gate**: `ai_mockups.outdated_checks` refuses approval of an HTML revision checked by another
  validator version and makes an existing approval invalid (so the email hand-off refuses it). Revisions are
  never re-checked in place; `render` creates a new revision.
- **Operations**: `ai_mockups.request_cap`/`set_request_cap`: live attempts are appended to
  `output/ai-concepts/request-attempts.jsonl` before sending (replays and operator providers are not counted) and
  refused at the cap; `DockerRenderer.status(probe=True)` distinguishes docker_missing, docker_not_running,
  image_missing, image_outdated (identity probe: the worker answers `{"jobs": [], "identity": true}` after
  proving isolation) and font inventory (`fonts.json` pins every font file by SHA-256); `ai-concept` exits 0/2/1;
  revision preview PNGs are fully validated (`raster.png_dimensions` with `PREVIEW_LIMITS`); unusable evidence
  screenshots are reported (`evidence_screenshots_omitted`); pictures are linked to a business, embedded (≤ 3)
  or reference-only (≤ 2, never served to the HTML), and the private-review check uses the pictures actually
  embedded in the rendered screens.
- **Capture**: the worker records each refusal's resource type; a received page whose only refusals were
  subresources (script, stylesheet, image, font; not a timeout or budget) is partial evidence
  (`subresources_denied`) and no longer stops the remaining explicit pages; a refused document, an unrecorded
  refusal, a timeout or an exhausted budget still stops the viewport (fixture `explicit_page_subresource_denial`).
- **Release**: binary files only from `BINARY_MANIFESTS` folders, pinned by name, size and SHA-256, with their
  licence texts; licence copyright lines may carry author addresses (`ATTRIBUTION_FILES`).

### HTML mockups (`"mockup_renderer": "html"`)

`app.ai_html` is the mockups stage of `ai_mockups.run_generation` when `config/ai.json` selects the HTML
renderer (the structured-layout renderer remains for `"layout"` and older revisions). The model receives the
brief, the quoted evidence, checksum-verified screenshots of the chosen pages, optional operator pictures
(`ai_html.add_asset`: re-encoded by the raster worker, with label, source and a private-review-only flag) and
optional quality references (`visual_references`, PNGs under `data/ai-references/`), and answers with demo data
and two complete HTML documents. `app.mockup_render`:

- **sanitises** the markup (no scripts, handlers, frames, forms, links, external URLs or CSS imports; `<img>`
  only for the listed pictures) and adds a strict Content-Security-Policy and the bundled OFL fonts;
- **renders** it only in the isolated render container (`capture-runtime/render_worker.py`, image
  `outreach-render:1` built from the capture image): `--network none`, read-only root, all capabilities dropped,
  seccomp, JavaScript disabled, pages and files served from memory, everything else aborted; the worker proves
  its isolation and identity (`worker_sha256`) before answering. There is no host-browser fallback;
- **measures** the DOM (overflow, scroll/clip containers hiding content, text cut off or off-screen, text and
  button sizes, phone safe areas, fonts, images, blocked references, empty bands) and applies **generic
  finishing** (standards mode, released body clipping, no internal scroll areas) recorded as a diff;
- **presents** the result (CSS laptop/phone showcase, tightly framed phone detail, 640/340 px previews and the
  email-slot pictures wrapped in allowlisted SVG with the "demo data" caption, so approval, the composer and
  the raster export are unchanged).

Text checks on the rendered text cover demo-data amounts, signs and IDs, cross-view records, contact details,
placeholders, disclaimers and AI attribution. Failing checks trigger at most one correction request with the
rendered screenshots; remaining problems give status `needs_attention` (kept, never approvable). Stage `render`
re-renders a stored design without a model request. Approval and the email hand-off refuse revisions that use
private-review-only pictures. Operator-written briefs (`ai_mockups.save_brief`) are revisions without model calls;
`ai_provider.RecordedProvider` replays recorded answers (marked `gemini-recorded`).

## Message layouts

- **Signed layout** (`signature.signed_html`): copy, optional caption and inline mockups,
  sign-off, then the banner picture linking to the website, then the footer, on a white
  canvas. It is used for every editorial draft (copy that ends with the configured
  closing and contact lines), with or without banner artwork; without artwork the contact
  lines and website appear as text where the banner would be, and the package records
  `signature_artwork: false` and owns no `signature.json`.
- **Generated preview layout** (`visual_email.visual_html`): concept-preview packages
  whose copy ends at the sign-off.
- **Mockups:** a desktop/mobile pair (draft version 2, presentation version 2) or one
  phone-width concept with a required caption (draft version 3, presentation version 3).
  Rasters are produced only from the package's own SVGs (`concept-raster`).
- **Requested tests:** a `requested_test` campaign is bound to one recipient without
  researched website data; its draft uses `source_spec` version 3 (`requested-test-v1`)
  citing the recorded request. Earlier contact in another campaign does not block that
  one recipient; suppressions and holds still do.

## Website capture pages

By default a capture saves the homepage and a bounded set of discovered links. With
`--page` (repeatable, at most `max_pages - 1`) and `--company`, the request names exact
same-site pages instead; the explicit pages are part of the request's cache key, and a run
without `--page` never claims an explicit-page request.

## Testing

`tests/` uses synthetic identities (`tests/synthetic_identity.py`), temporary project roots
and mocked Gmail, OAuth and capture services. Browser capture tests run only when
`OUTREACH_TEST_CAPTURE_BROWSER=1` is set after building the Docker image. PostgreSQL tests
run only against a disposable database named by `TEST_DATABASE_URL`.

## Preparation modes and template email-only campaigns

- **Modes** (`automation.MODES`, `mode`, `stages_for`): `ai_mockups` (`AI_STAGES`, the chain above; the mode of
  policies saved before modes existed) and `template_email` (`TEMPLATE_STAGES`: check → template → package → batch →
  authorize → send). `save_policy` requires AI configuration only for `ai_mockups` and an activated template version
  (`template_check` renders every unfinished selected contact first) for `template_email`. `activate` (CLI
  `automation-mode`, `POST /api/automation/<campaign>/activate`) saves a new policy version changing only the mode,
  template, sender or limits; `restage` re-prepares unsent template messages of an earlier version.
- **Templates** (`app/email_templates.py`; `Store.templates`, table `templates`, append-only with SHA-256;
  `save_template`, `preview_template`; CLI `automation-template`; `GET/POST /api/automation/<campaign>/templates`,
  `POST .../templates/preview`): subject, body and keyword variants with `{{variables}}`, optional segments
  `[[ ... ]]` and alternatives `[[ a || b ]]`; one-pass substitution, tidy-up and `rendered_problems`; validation
  refuses HTML, bold, prices, attachment/mockup claims, the sign-off and multi-line subjects. Facts come from
  `app/personalization.py` (record fields with fixed rules; curated import columns stored in the import snapshot as
  `personalization`; a structured `State:` line of the notes checked against the US state list).
- **Steps**: `step_template` renders the activated template (`_active_template` raises a `template` Wait for a
  missing, changed or invalid template; `NeedsData` skips a contact without an attempt); `_template_package` builds
  an editorial draft whose spec is `concepts.CAMPAIGN_TEMPLATE` (version 4: template version/hash, variant and the
  input snapshot, which `concepts.resolve_sources` checks against the current record); `step_batch` renders it
  without pictures; `step_authorize` calls `_replace_slot` (revoke + `message_review.revise_draft`) when the slot
  holds an older never-attempted message. `Restage` sends a contact back to the template step when its email belongs
  to another template version. A reserved example/test address stops at the first check.
- **Stale work**: `leads.epoch` (additive column); `prepare(..., expect_stage, expect_epoch)` from the job params
  and `Store.update_lead(expect_epoch=...)` make a job queued or running before a conversion or re-preparation change
  nothing; `guard_queue` (before every automatic send) revokes the authorization of a ready message that is not the
  one the automation prepared for a ready contact now (`revoke_authorization`, gmail_delivery decision `revoked`).
- **Conversion** (`conversion_plan`, `convert`; CLI `automation-convert`; `POST /api/automation/<campaign>/convert`):
  groups `convert`, `on_path`, `protected` (sent, uncertain, stopped or any send attempt for the address),
  `blocked` (current checks) and `kept`; execute backs up both databases, revokes unsent authorizations, moves earlier
  preparation keys to `data.earlier_preparations`, increments the epoch and restarts at `check`.
- **Readiness** (`readiness(..., mode_name)`): in template mode AI, capture and renderer are reported as not
  required (`NOT_REQUIRED`); the dashboard shows them per campaign. `refresh_waits` ends a `template` wait once the
  activated template validates again.
- **Daily caps**: `0` means no local daily count cap for the policy's `daily_sends` (`send_schedule`) and the
  mailbox `daily_limit` (`mailer._global` returns `daily_remaining` None, `pacing_state`, the gmail_delivery
  reservation gate). Window pacing, campaign spacing, Retry-After (now carried from a refused send into the
  backoff), the pause on 401/403/429 and every stop are unchanged.
- **Signature contacts**: `identity.show_phone`, `contact_variants`, `alt_variants`; `signature.endings()` and
  `signed_html` derive the contact block from the stored body, so stored records verify under either setting while
  `draft_import.validate_draft` and materialization readiness require the current `ending()`.
