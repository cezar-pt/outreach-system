# Outreach System

> **New here? Start with [SETUP_AND_USAGE.md](SETUP_AND_USAGE.md).** It walks you from
> installation to your first campaign, step by step, and describes every command.

An evidence-based email outreach tool for small businesses. It helps you send individually
written emails, one approved message at a time, from your own Gmail mailbox, to contacts
who have agreed to hear from you.

```
import contacts → save website evidence → write emails (optional mockups) → preview → approve → send → check replies
```

## Features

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
- **Local dashboard (optional).** `python -m app dashboard` runs the everyday workflow in
  your browser on this computer without typing commands: import contacts, capture websites,
  create template concepts and mockup pictures, compose and preview exact emails, approve,
  dry run, send and review replies, with a per-contact next step and setup checks. It uses
  the same functions and checks as the commands. Sending stays locked unless explicitly
  enabled.
- **AI concepts (optional, your own Gemini API key).** On the dashboard's AI concepts page a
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

Windows 10/11 with PowerShell 7, Python 3.12 or newer, Docker Desktop (for website
capture), and a Gmail or Google Workspace mailbox with your own Google Cloud OAuth
client. See [SETUP_AND_USAGE.md](SETUP_AND_USAGE.md).

## Project layout

| Path | Contents |
|---|---|
| `app/` | The application (`python -m app <command>`) |
| `config/` | Your configuration; only `*.example.json` templates are included |
| `examples/` | Fictional example files and templates |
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
