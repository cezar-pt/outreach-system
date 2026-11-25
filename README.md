# Outreach System

> **New here? Start with [SETUP_AND_USAGE.md](SETUP_AND_USAGE.md).** It walks you from
> installation to your first campaign, step by step, and describes every command.

A local email outreach tool for small businesses. It sends individual, personalized first
emails from your own Gmail mailbox, paced and with every recipient protection applied, and
notices replies, opt-outs and bounces. It runs on your computer; nothing runs in the cloud.

```
CSV upload → campaign email (preview) → Start → paced sending → replies / opt-outs / bounces
```

## Quick start (email-only campaigns)

1. Extract the ZIP to a short folder, for example `C:\Outreach\outreach-system`.
2. Install Python 3.12+ and PowerShell 7, then create the environments
   ([SETUP_AND_USAGE.md, Steps 1–3](SETUP_AND_USAGE.md#step-1-install-the-software)).
3. Copy `config\business.example.json` to `config\business.json` and fill in your business
   (Step 4); run `mail-init` (Step 6); create your Google OAuth client (Step 7).
4. Double-click `scripts\outreach-control.cmd` → **Start** → **Open dashboard**.
5. **Signature**: postal address, opt-out sentence, optional banner and phone.
   **Settings**: your name and **Connect Gmail**.
6. **CSV uploads**: upload your contacts and **Create campaign**.
7. **Campaigns**: write the email with personal fields, **Preview with this campaign's
   contacts**, **Save email**, **Start**; **Pause**/**Resume** at any time.

No Docker, AI key or website capture is needed for this. Details, limits and campaign
deletion: [Your first email campaign in the dashboard](SETUP_AND_USAGE.md#your-first-email-campaign-in-the-dashboard).

## Features

- **Email-only campaigns.** A campaign is created from exactly the rows of one uploaded CSV.
  You write one subject and text with personal fields (`{{first_name}}`, `{{company}}`,
  `{{industry}}`, `{{location}}`, `{{opening_line}}` and your own names), optional phrases
  with fallbacks (`[[Hi {{first_name}},||Hello {{company}} team,]]`) and optional versions
  per industry, then preview it with the campaign's real contacts. Values come only from the
  contact's own CSV fields; a contact missing a required field is listed, never guessed.
  Saved emails are numbered versions; saving one is the campaign-level approval. Prices,
  attachment claims and leftover `REPLACE` placeholders are refused.
- **Continuous, paced sending.** Each email is sent as soon as it is ready and its paced slot
  comes; the mailbox is read for replies during the pacing wait, so reading does not
  lengthen the interval. Local caps (seconds between a campaign's sends, sends per 24 hours
  per campaign and per mailbox, where `0` means no local daily cap) are yours to set;
  Gmail's own limits, Retry-After and backoff always apply. Restarts continue where they
  stopped and never send twice.
- **Fast, light dashboard.** Lists and summaries read recorded state without locking the
  database; every email is fully verified when it is prepared and again right before it is
  sent. Pages keep showing their last data (with its time) while they refresh, stop polling
  when hidden, and offer **Retry** instead of loading forever.
- **Campaign deletion that keeps recipients safe.** Deleting removes the campaign, its unsent
  emails and the upload, and keeps every sent email's record, opt-outs, suppressions and
  holds, so uploading the same list again never silently re-emails anyone.
- **Configurable identity.** Your business name, website, sender, phone, sign-off, the
  positioning and email language the AI drafts use, and optional preview subject, signature
  alt text and preview colours live in
  `config/business.json`; From, Reply-To, postal address, opt-out text and an optional
  signature banner live in `config/sender.json`. Nothing is built in, no Python file
  needs editing, and `config-show` checks it all.
- **Contacts.** CSV import with validation and deduplication. A valid email address is
  enough to include a contact in a campaign you authorize (your authorization, never
  recorded as the recipient's consent). Do-not-contact decisions, opt-outs, suppressions
  and reply/bounce holds survive every re-import and always stop sending.
- **Timing you control.** Seconds between sends and between mailbox reads (10 s and up) per automatic campaign, the
  mailbox pacing shared by all campaigns, and a dashboard line showing when the next email may go and why. Research
  and mockups keep going while finished emails wait; Gmail's Retry-After and temporary errors are respected.
- **The business's own pictures.** Product, equipment or project photos from the business's own website (read under
  the capture's network rules, re-encoded, with their source kept) appear in its mockups; nothing is invented next
  to them, and a site without suitable pictures gets a typography-only design.
- **Outages and sparse websites.** A temporarily unavailable AI service (HTTP 503, timeouts, rate limits) makes the
  campaign wait with a shared, bounded backoff that honours Retry-After and survives restarts; it never costs a contact
  an attempt, and finished briefs and designs are reused. A contact whose website gives no usable page (none recorded,
  blocked, parked or redirected elsewhere; never read as proof that no website exists) gets a proposal written from
  the imported contact record (industry, research notes, published source), clearly labelled as such, with a text-only
  business name and illustrative demo data; with too little in the record it is skipped as *needs evidence* until the
  CSV is imported again with the facts.
- **Website evidence.** An isolated Docker browser saves text and screenshots from
  public websites (the homepage and its links, or up to three pages you name), with SSRF
  protection, so every claim in an email can be checked.
- **Reviewed content.** Drafts cite saved evidence. Emails can be text only, or carry
  a desktop and mobile mockup pair or one phone-width concept (SVG, rendered to inline
  PNG, with caption and alt text) that belongs to the email it illustrates.
- **Requested tests.** A test campaign bound to one requesting address lets you send
  yourself the exact email first.
- **Exact approval.** A local preview page shows each email exactly as sent; approval
  binds the exact text, HTML, images and signature.
- **Paced sending through Gmail** with daily and per-window limits, a fresh mailbox
  check before each send, and an automatic pause on provider refusals.
- **Feedback.** Replies, opt-outs and bounces stop only the contact they concern;
  unknown send outcomes block sending until reconciled, never resent. Revisions of
  addressed drafts and held messages keep their full history.
- **Local dashboard.** The launcher (`scripts/outreach-control.cmd`) or `python -m app dashboard`
  runs the everyday workflow in your browser on this computer in three sections: **CSV uploads** (upload a contact list,
  check the preview counts, create a campaign from exactly those rows), **Campaigns** (write
  and preview the email, Start / Pause / Resume, progress, recipients, delete a campaign) and
  **Signature** (name, contact lines, banner and footer with a live preview). Connection,
  pacing, troubleshooting and the optional advanced tools sit behind a small Settings control.
  It uses the same functions and checks as the commands and listens only on 127.0.0.1. Sending
  stays locked unless explicitly enabled (the launcher enables it; the mailer still starts paused).
- **AI concepts (optional, your own Gemini API key; for businesses that offer software or website work).** Under
  Settings → Advanced tools → Proposal mockups (AI), after you describe your business there, a
  model writes a business-specific design brief from a contact's captured website text,
  designs coordinated desktop and mobile mockups as structured layouts and drafts the
  accompanying email with a website quotation for every statement about the business. The
  default setup uses the Gemini API free tier with one text model (`gemini-3.5-flash-lite`) and
  no image model; with a paid-tier image model a design may add one generated picture, which is
  re-encoded in an isolated renderer. The application lays the designs out, checks everything (overflow, text size, contrast, consistent demo
  data, evidence grounding, no AI attribution in anything a recipient sees) and renders it
  offline. You request changes in plain language (each run is a new revision), approve the
  mockups, and take them with the draft into the composer. Generation never approves or sends
  anything. Without a configured provider
  this page explains what is missing; the legacy template concepts (no AI) remain available.
- **Portable.** All state uses project-relative paths, so the project folder can be
  moved.

## What sends email

Only the **campaign mailer** (`mail-*` commands, the normal path) and the specialist
**one-contact pilot** (`pilot-*`) send real email through Gmail. Both keep their state in
local SQLite files under `output/` and support only SQLite. All other commands run in
`SEND_MODE=dry-run` and never send: `run-dry` and the `sim-*` sandbox are demonstrations.
PostgreSQL is used only by the developer tests and is not a supported setup. Details:
[SETUP_AND_USAGE.md, Reference I](SETUP_AND_USAGE.md#i-limitations).

## Requirements

- Windows 10/11 with PowerShell 7 and Python 3.12 or newer (an internet connection once,
  to install the pinned Python packages).
- A Gmail or Google Workspace mailbox and your own Google Cloud OAuth client (desktop app).
- Optional, only for the evidence and mockup workflow: Docker Desktop (website capture and
  the mockup renderer) and the optional Python extras in `requirements-raster.lock.txt`.
- Optional, only for the AI-assisted mode: your own Gemini API key and
  `requirements-ai.lock.txt`.

English is the supported language of the interface, the checks and the documentation
([Limitations](SETUP_AND_USAGE.md#i-limitations)). See [SETUP_AND_USAGE.md](SETUP_AND_USAGE.md).

## Project layout

| Path | Contents |
|---|---|
| `app/` | The application (`python -m app <command>`) |
| `config/` | Your configuration; only `*.example.json` templates are included |
| `examples/` | Fictional example files and templates (`email-contacts.example.csv` and `email-template.example.json` for email-only campaigns) |
| `scripts/` | Helper scripts (capture, preparation, Gmail authorization) |
| `capture-runtime/` | The isolated capture browser image |
| `dashboard/` | The local dashboard's browser part: React sources and the prebuilt bundle in `dist/` |
| `migrations/` | Database migrations |
| `tests/` | Automated tests (synthetic data and mocked services) |
| `docs/ARCHITECTURE.md` | How the system is built, for maintainers |
| `docs/MOCKUP_GUIDELINES.md` | How to choose and draw a mockup for a recipient |
| `email-research/` | A company-neutral research pack on B2B outreach email (copy, design, deliverability, compliance) |

Your contacts, configuration, databases, evidence and tokens live in `config/`, `input/`,
`data/` and `output/`, which are excluded from version control.

## Running the tests

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
& .\.venv\Scripts\python.exe -m pip install -r requirements-raster.lock.txt
& .\.venv\Scripts\python.exe -m pytest
```

The tests use synthetic business identities, temporary folders and mocked Gmail, Google
OAuth and browser services. They never need your `config/` files. The raster renderer is
optional: without it, the image-rendering tests are skipped. Browser capture tests run
only after building the capture image (`scripts/verify-capture.ps1`). The dashboard
tests start the API on 127.0.0.1 with a mocked mailbox. To rebuild the dashboard bundle
after changing `dashboard/src/` (Node.js 20 or newer):

```powershell
Push-Location dashboard; npm ci; npm run build; Pop-Location
```

## License

No license has been chosen yet. Until a license is added, the code is not licensed for
reuse by others. Third-party dependencies keep their own licenses. The dashboard adapts
layout code from Quickly (MIT); its notices are in `dashboard/THIRD_PARTY_NOTICES.md`.
