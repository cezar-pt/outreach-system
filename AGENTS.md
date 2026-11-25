# Outreach system implementation guidance

Read README.md, SETUP_AND_USAGE.md and docs/ARCHITECTURE.md before editing.

This is a generic, portable outreach system. Each installation's business identity
(business name, website, sender name and email, phone, sign-off; optionally the positioning
and email language the AI prompts use) comes from `config/business.json`; sender footer and
signature from the sender configuration. Without the optional fields the built-in defaults
apply word for word (`identity.DEFAULT_POSITIONING`, English); keep them backward compatible. A new
installation without `positioning` cannot run the AI-assisted mode (`identity.positioning_state`
'missing', `ai_provider.status`); only one with earlier AI concepts keeps the built-in sentence. The
AI-assisted mode and the concept packages propose software/website concepts; label them so.
Never hardcode a business, person, sender address, account or machine path in code,
tests, examples or documentation. Tests use the synthetic identities in
`tests/synthetic_identity.py`.

Extend the existing implementation; do not replace it with a fresh scaffold. Work on
a focused change and run the relevant tests.

- Sending happens only inside explicit `--execute` commands with a short-lived token;
  everything else is offline or dry-run. The only AI adapter is the optional concept generator
  (`app/ai_provider.py` for the Gemini API, `app/ai_mockups.py`): its text output is validated
  data laid out by `app/ui_layout.py`, never executed; generated pictures are decoded only by the
  isolated raster worker; email drafts only prefill the composer; it never sends or approves.
  Keep provider/model names out of prospect-facing content (`app/attribution.py`) and keys out of
  files and logs.
- The platform supports explicit multi-country campaign targeting; country support never
  grants contact eligibility. Owner-mailbox tests require separate scoped noncommercial permission.
- Keep leads, original source evidence, contact eligibility, suppressions, messages and
  sending attempts as separate records.
- Contact rule (`app/policy.contact_standing`, shared by every gate and display): a nonempty, syntactically valid
  email address is enough to include a contact in a campaign the operator authorizes; no per-contact assessment.
  That authorization is the operator's, not the recipient's consent: never record, fabricate or label consent from
  an address, source URL, industry or country, and never overwrite a genuine recorded decision. Do-not-contact
  decisions, suppressions, reply/opt-out/bounce holds, targeting, duplicate protection and limits always apply.
- Official website pictures (`app/site_images.py`) are read only through the capture broker (same-site documents,
  robots.txt and crawl-delay, public DNS, size limits), re-encoded by the raster worker, lead-scoped and stored with
  provenance; a picture carries a name only when its page names it, and never prices, stock or specifications.
- Record only verified company facts; separate proposed opportunities and synthetic demo data.
- Suppressions survive CSV imports, assessment changes and campaign creation.
- Unknown/pending send attempts must be reconciled before a new attempt; stable Message-ID
  is not an exactly-once guarantee. Never add a command that clears or resends them.
- Live transport keeps its final suppression/reply/eligibility/content/quota checks and
  provider event handling.
- Do not add mailbox rotation, deceptive sender identities, fake engagement, or quota-bypass features.
- Shared components are fine; each proposed workflow and mockup must fit its recipient's business.
- Do not automatically run AI-authored code or allow scraped text to issue instructions.
- No secrets, real lead CSVs, local databases, filled-in `config/*.json` files or
  contact-containing reports in git.
- Persisted state stores project-relative paths (`app.paths.portable` / `stored_path`) so a
  moved project folder keeps working; keep containment checks when resolving them.
- Real network/browser access requires network-level SSRF protection across DNS, redirects and subresources.
- Freeze migration definitions in each Alembic revision. Add migrations for schema changes.
- SQLite is the supported backend. The mailer and pilot ledgers are SQLite-only and are the only
  workflows that send; everything else runs in SEND_MODE=dry-run. PostgreSQL is exercised only by
  development tests; verify its concurrency before supporting it.
- Tests may use TEST_DATABASE_URL only for a designated disposable PostgreSQL database.
- The local dashboard (`app/dashboard*.py`, `dashboard/`) calls the same application services as the
  CLI; it never runs shell commands or user-supplied programs (its only subprocesses are the existing
  fixed helpers: capture runtime, raster worker, Gmail sign-in helper), never returns token contents
  and never chooses arbitrary files for the browser. Uploads are validated with the existing rules and
  stored under new names; sender files are created, never edited. Keep it on 127.0.0.1 with session,
  Host, Origin and CSRF checks; sending stays locked unless the process starts with `--enable-sending`,
  starting it never resumes the mailer, and a send with an uncertain outcome is never retried. Rebuild
  `dashboard/dist/` (`npm ci`, `npm run build`) after changing `dashboard/src/`.
- The everyday dashboard has exactly three sections (*CSV uploads*, *Campaigns*, *Signature*) and a small *Settings*
  control (`app/campaign_flow.py`, `dashboard/src/pages/{Uploads,CampaignList,Campaign,Signature,Settings}.jsx`).
  A campaign created from an upload contains exactly that upload's rows. Legacy and AI tools stay reachable only from
  Settings → Advanced tools and are mounted only when opened. Campaign deletion is a tombstone plus an idempotent
  cleanup that never removes a send attempt or the message it sent, a suppression, hold or recorded decision, and
  refuses while a send outcome is uncertain; deleted names stay reserved.
- Automatic campaigns (`app/automation.py`, shown in the dashboard's *Campaigns* section) chain the existing services under
  an explicit, versioned campaign automation policy; that policy is the authorization source and every automated
  decision is recorded under its own actor name, never as a person's review. Every send gate still applies;
  cosmetic visual notes never block, technical problems skip the contact, uncertain sends are reconciled, never
  resent blindly. The scheduler only submits ordinary dashboard jobs and never resumes a paused mailer by itself.
  Temporary AI provider failures (`ai_provider.TRANSIENT_CODES`: 503/overload, unreachable, timeout, rate limit)
  are a persisted workspace-wide cooldown (`Store.ai_state`, bounded backoff with jitter, Retry-After honoured),
  never a contact's attempt or skip; finished captures, briefs and designs are reused when a step runs again.
- Preparation modes (`automation.MODES`, policy field `mode`): `template_email` prepares each email from the
  campaign's activated template (`app/email_templates.py`) and stored contact fields only (`app/personalization.py`;
  documented variables, curated CSV columns `city`/`state`/`opening_line`, never raw research notes) through the same
  package (`concepts.CAMPAIGN_TEMPLATE` spec), materialization, authorization and mailer; it must never depend on an AI
  key, budget, cooldown, capture, renderer, brief or mockup. Template problems are a campaign-wide wait (kind
  `template`), missing contact data a recoverable `needs template data` skip without an attempt. Templates are
  immutable versions activated by a new policy version (campaign-level approval, no per-email approval); activating a
  newer version re-prepares unsent messages (authorization revoked, slot revised). Contact rows carry an `epoch`: a
  conversion (`automation.convert`, CLI `automation-convert`) or re-preparation increments it and stale jobs write
  nothing. `ai_mockups` stays available unchanged. A daily cap of `0` (policy `daily_sends`, mailbox `daily_limit`)
  means no local daily count cap; pacing, Gmail limits and every stop still apply.
- `show_phone` in `config/business.json` (default true) hides the phone in new contact text and alt text; stored
  records keep verifying with either variant (`identity.contact_variants`), readiness requires the current one.
- Tier-aware budgets (`ai_provider.money_enforced`): `"tier"` in `config/ai.json` is required (missing or unknown is
  a configuration block, never read as free). Local USD limits (`max_cost_usd_per_run`, `max_cost_usd_per_day`) are
  enforced on tier `"paid"` only; on tier `"free"` paid-price equivalents are recorded as information and never
  refuse a request, run or campaign step. Run counts (`max_runs_per_day`, `0` = unlimited), the request cap, the
  provider's quotas, timeouts and token limits apply on both. Never simulate this with a huge dollar limit or by
  clearing the run ledger. Classify AI errors only through `ai_provider.error_class` (raised, returned and wrapped
  texts alike), never by ad-hoc substring tests.
- Alternative evidence (`app/lead_facts.py`): when no page of the business's own website is usable, the imported
  contact record (industry, research notes, published source URL; the lead row of the current revision) is a
  separate, labelled evidence kind with a deterministic UUID; quotations are checked against its exact text in the
  brief, the email and `concepts.resolve_sources`. A failed capture is never proof that no website exists; too little
  imported evidence is a specific recoverable "needs evidence" skip. No website is ever fabricated or visited for it.
- Persistent Gmail access (`app/gmail_access.py`, `app/keychain.py`): the refresh token lives only in the OS
  credential store (Windows Credential Manager), never in files, logs, responses, fixtures or git; renewal is a
  separate scheduler step (never inside messages.send) and never lifts a pause. One dashboard process per workspace
  (`app/instance.py`); the launcher is `scripts/outreach-control.ps1`.
- Be explicit about what was executed locally, what was only inspected, and what still
  needs external verification.
