# Outreach System: Setup and Usage Guide

This guide takes you from a new Windows computer to your first email campaign, step by
step. You do not need to know how to program. Copy each command block into PowerShell
exactly as shown.

- **Part 1** is the first run, in order: Steps 1–7 set up the computer, your business and
  Gmail; then [your first email campaign in the dashboard](#your-first-email-campaign-in-the-dashboard)
  (upload a CSV, write and preview the email, Start). Steps 8–15 are the optional manual
  evidence-and-mockup workflow on the command line.
- **Part 2** is reference material that Part 1 links to.
- **Part 3** describes every command and helper script.

**Quick path for plain email campaigns** (no Docker, no AI key): Steps 1–4, Step 6 (only
`mail-init`), Step 7 (the Google Cloud part), then the dashboard section after Step 7.

Commands were written for and syntax-checked with **PowerShell 7.6** on Windows 11.
Windows PowerShell 5.1 and macOS have not been tested. The application runs on
Python 3.12 or newer (the automated tests were run with Python 3.12 and 3.14 on Windows).

Two kinds of boxes appear in this guide:

- **"Run in PowerShell"** boxes are commands. Paste them into PowerShell and press Enter.
- **"File contents"** boxes show what a file should contain. Do not run them.

## What the outreach system does

It helps a small business send individual, personalized first emails from its own Gmail
mailbox, paced and with every recipient protection applied, and it notices replies,
opt-outs and bounces.

There are two ways to prepare the emails:

- **Email-only campaigns (the normal way, in the dashboard).** You upload a contact CSV,
  write one email with personal fields (for example the contact's first name, company and
  city) and press **Start**. Each email is prepared from your text and the contact's own
  CSV fields only, and sent as soon as it is ready and its paced slot comes. No AI service,
  Docker, website capture or mockup is involved.

  ```
  CSV upload → campaign email (preview) → Start → paced sending → replies / opt-outs / bounces
  ```

- **Evidence and mockups (optional, advanced).** Website evidence captured in an isolated
  browser (Docker), emails you write that quote it, optional proposal mockups, and an
  optional AI-assisted mode with your own Gemini API key. This is Steps 8–15 and the
  AI-assisted mode of Reference L:

  ```
  import contacts → save website evidence → write emails (optional mockups) → preview → approve → send → check replies
  ```

What applies to both:

- **Import contacts** from a CSV file. A valid email address is enough; the campaign you
  authorize is the approval, and do-not-contact decisions, opt-outs and holds always apply.
- **Preview** shows emails exactly as they will be sent.
- **Approval:** in an email-only campaign, saving the campaign's email is the campaign-level
  approval (no per-email approval); in the manual workflow you approve the exact emails.
  Any change needs approval again.
- **Send** uses the Gmail API, slowly and within limits you set. One initial email per
  contact; no follow-up sequences.
- **Check replies:** a reply, opt-out or bounce stops further email to that contact.
  Conversations are answered in Gmail itself.

The optional evidence workflow adds: **Save website evidence** (a locked-down browser saves
text and screenshots from each contact's public website, so every claim can be checked) and
**Write emails yourself** citing that evidence, optionally with a picture of a proposed idea
(a "mockup"). The optional mockup tools and the AI-assisted mode are designed for businesses
that propose software or website work; the email-only mode makes no assumption about what you
offer.

"Accepted" means the Gmail API accepted a message, not that it reached an Inbox.

---

# Part 1: First run

## Step 1: Install the software

Install these with their official installers (or `winget`):

| Software | Needed for |
|---|---|
| **PowerShell 7** | The commands in this guide (the dashboard launcher itself uses the Windows PowerShell that comes with Windows) |
| **Python 3.12 or newer** (tick "Add python.exe to PATH") | The application |
| A text editor (Notepad is fine) | Editing configuration files |
| A **Gmail or Google Workspace mailbox** and access to **Google Cloud Console** | Sending through the Gmail API with your own OAuth client (Step 7) |
| *Optional:* **Docker Desktop** with Linux containers | Only the evidence and mockup workflow: website capture (Step 9) and the AI-assisted mockup renderer. Email-only campaigns never use it. |
| *Optional:* a **Gemini API key** | Only the AI-assisted mode ([Reference K](#k-ai-concepts-optional)). Email-only campaigns never use it. |

Node.js is not needed: the dashboard's browser part is prebuilt. Arial fonts, used for mockup
pictures, are already part of Windows.

## Step 2: Put the project in a permanent, short location

Unzip the release ZIP (or copy the project folder) somewhere short, for example
`C:\Outreach\outreach-system`. Any drive and Windows user name work, and spaces or accented
letters in the path are fine. Keep the full path short (under about 60 characters): Windows
limits file paths to 260 characters and the project creates deep folders. Avoid a folder that a
cloud service synchronises while campaigns run: the databases are written continuously.

You can move the folder later (see [Reference G](#g-backups-moving-and-updating)).

Open **PowerShell 7**, then go to the project folder. Replace the path with yours.

Run in PowerShell:

```powershell
Set-Location -LiteralPath 'C:\Outreach\outreach-system'
Test-Path -LiteralPath .\app\cli.py
```

The second line must print `True`. Every later command runs from this folder.

## Step 3: Create the Python environments

This creates `.venv` (the application) and `.venv-oauth` (used only to connect Gmail),
then the private folders the project uses. It needs an internet connection once, to
download the pinned Python packages.

Run in PowerShell:

```powershell
python -m venv .venv
if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment. Is Python installed and on PATH?' }
& .\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
python -m venv .venv-oauth
if ($LASTEXITCODE -ne 0) { throw 'Could not create the OAuth environment.' }
& .\.venv-oauth\Scripts\python.exe -m pip install -r requirements-oauth.lock.txt
if ($LASTEXITCODE -ne 0) { throw 'OAuth dependency installation failed.' }
New-Item -ItemType Directory -Force config\campaigns, input\drafts, data\email-signature, data\mockups, output\credentials | Out-Null
& .\.venv\Scripts\python.exe -m app --help
```

The last command lists all commands. If it does, installation worked.

*Optional, only for mockup pictures* (the evidence workflow and the AI-assisted mode):

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-raster.lock.txt
if ($LASTEXITCODE -ne 0) { throw 'Mockup renderer installation failed.' }
```

The AI-assisted mode also needs `requirements-ai.lock.txt` ([Reference K](#k-ai-concepts-optional)).

**Session variables** (command-line workflow only; the dashboard does not need them). Run
this block at the start of **every** new PowerShell window in which you run the commands of
Steps 8–15. Replace the two `REPLACE-` values:

- `$campaign`: a short name for this group of emails, such as `spring-batch-1`. A
  campaign cannot be changed later; use a new name instead.
- `$operator`: your name. It is recorded with approvals, pauses and sends.

Run in PowerShell:

```powershell
$py = '.\.venv\Scripts\python.exe'
$campaign = 'REPLACE-campaign-name'
$operator = 'REPLACE-your-name'
$env:DATABASE_URL = 'sqlite:///output/mailer/mail.db'
if ($campaign -like 'REPLACE*' -or $operator -like 'REPLACE*') { throw 'Fill in $campaign and $operator first.' }
```

`DATABASE_URL` makes the capture, eligibility and suppression commands use the same
contact database as the mailer. Never set `SEND_MODE`; sending only happens inside
commands you run with `--execute`.

## Step 4: Describe your business

Your business name, website, sender, phone and sign-off are used in every email,
signature, review page and website capture. Nothing is built in: until you fill in this file,
the application stops with a message naming the field, and a value still containing `REPLACE`
(or an `example.com` address) is refused, so a placeholder can never be sent.

Run in PowerShell:

```powershell
Copy-Item -LiteralPath config\business.example.json -Destination config\business.json
notepad config\business.json
```

Replace every value, save, and close Notepad. Later you can change the name, business name,
website, phone, phone visibility and closing on the dashboard's **Signature** page; the sending
address is fixed once the mailer exists (Step 6). What each field means:

| Field | Example | Meaning |
|---|---|---|
| `business_name` | `Northwind Studio LLC` | Shown in the plain-text contact lines and banner text |
| `website` | `https://www.northwind.example` | Full address; the signature banner links here |
| `sender_name` | `Robin Lee` | The name under your sign-off |
| `sender_email` | `hello@northwind.example` | The Gmail or Google Workspace mailbox that sends |
| `phone` | `+1 555 0100` or `""` | Optional; leave `""` to omit it |
| `sign_off` | `Best regards,` | The line before your name |
| `subject_template` | `A quick question for {business_name}` | The subject a new campaign email starts with (you can change it per campaign) and the subject of generated concept previews. `{business_name}` here means the **contact's** company. Without this field the built-in default `Growth Opportunities for {business_name}` is used. |
| `positioning` | `a joinery workshop that builds fitted furniture for hotels` | What your business does, as the AI concept generator tells the model: it completes the sentence "We are *business_name*, …" (one line, no final full stop, at most 200 characters). Used only by the optional AI-assisted mode ([Reference K](#k-ai-concepts-optional)). |
| `email_language` | `English` or `German` | The language the AI writes email drafts in (and the short labels of the quoted evidence). A language name in words. Used only by the AI-assisted mode. |

**Email-only campaigns do not use `positioning` or `email_language`.** If you do not plan to
use the AI-assisted mode, delete the `positioning` line (its `REPLACE` text is otherwise
refused). The AI-assisted mode proposes software or website concepts to prospects, so it needs
to know what your business offers: on a new installation it stays off until `positioning` is set
(here, or later on its page: **Settings → Advanced tools → Proposal mockups (AI) → Your business,
as the AI describes it**). Nothing describes you with a built-in sentence. Only an installation that
already generated AI concepts before this setting existed keeps the earlier built-in sentence word for
word until it sets its own; the page says so. Without `email_language` AI emails are written in English with the
fixed greeting "Hello *company* team,". With another language the greeting is one line in that
language ending with a comma. Some automatic wording checks (closing phrases such as "Best
regards", references to a website) only recognise English phrases; your own `sign_off` is
refused in the body in any language. The built-in enquiry template (`concept-preview`) stays
English. Languages are described in [Reference I](#i-limitations).

You may also add these optional fields. Leave them out to keep the defaults:

| Optional field | Example | Meaning |
|---|---|---|
| `signature_text` | `"Northwind Studio banner"` | Alt text of your signature banner picture. Default: business name, website, email and phone. |
| `show_phone` | `false` | Whether your phone number appears in the plain-text contacts and the signature alt text of new emails (default `true`). If your signature banner picture shows the number, use a banner without it as well (a new sender file). Messages already sent keep theirs; unsent approved messages must be prepared again. |
| `brand` | `{"accent": "#1f3b57", "canvas": "#ffffff"}` | Colours of generated concept preview pictures: any of `text`, `accent`, `card`, `panel`, `canvas`, `muted`, each `#rrggbb`. Mockups you draw yourself use their own colours. |

Check it:

Run in PowerShell:

```powershell
& .\.venv\Scripts\python.exe -m app config-show
if ($LASTEXITCODE -ne 0) { throw 'config\business.json needs fixing; the message above names the field.' }
```

It prints your identity, the exact ending of every email (`derived.closing` followed by
`derived.contact_text`) and the countries in use. If it shows an error, the message
names the field to fix.

## Step 5: Set up your sender details

**Email-only campaigns in the dashboard: skip this step.** You enter the postal address,
opt-out sentence, optional reply-to address and optional banner on the dashboard's
**Signature** page instead ([D2](#d2-fill-in-your-signature)); it creates its own sender file.
The block below is for the command-line workflow (Steps 8–15).

Fill in the `REPLACE` values below (your postal address and your opt-out sentence) and
run the block. It creates `config\sender.json`.

- **Signature banner (optional).** To show a banner picture under your name, put a PNG
  of at most 1.5 MB, about 480 pixels wide, in `data\email-signature\` and set
  `$signature` to its path. Leave `$signature` empty (`''`) to send without any picture:
  your business name, phone, email and website then appear as text instead.
- **Reply-To (optional).** Set `$replyTo` to another address that should receive
  replies, or leave it empty. Replies are only detected in your sending mailbox.

Run in PowerShell:

```powershell
$signature = ''
$replyTo = ''
$postalAddress = 'REPLACE: your postal address'
$optOutText = 'REPLACE: for example, Reply to this email to opt out of further messages.'
if ($postalAddress -like 'REPLACE*' -or $optOutText -like 'REPLACE*') { throw 'Fill in the footer first.' }
if ($signature -and -not (Test-Path -LiteralPath $signature)) { throw "Put your signature PNG at $signature first." }
$business = Get-Content -Raw -LiteralPath config\business.json | ConvertFrom-Json
$sender = [ordered]@{
    version        = 1
    config_id      = 'sender-1'
    from_email     = $business.sender_email
    reply_to       = $(if ($replyTo) { $replyTo } else { $null })
    postal_address = $postalAddress
    opt_out_text   = $optOutText
    image_mode     = 'text_only'
}
if ($signature) {
    $sender.signature = [ordered]@{ path = $signature
                                    sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $signature).Hash.ToLowerInvariant() }
}
$sender | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath config\sender.json
& $py -m app config-show --sender config\sender.json
if ($LASTEXITCODE -ne 0) { throw 'Configuration check failed.' }
```

The output must show `"valid": true` under `sender`; otherwise `issues` names the field
to fix. The postal address and opt-out sentence are printed below every email. Details:
[Reference B](#b-configuration-files).

## Step 6: Create the mailer and your campaign

The mailer keeps its records (the "ledger") in `output\mailer\mail.db`. This creates it,
empty and **paused**, with the mailbox pacing in `config\mailer.json`. The defaults send
at most 20 emails a day, two minutes apart. You can change the pacing later on the
dashboard (**Settings → Sending → Change the pacing**) or with `mail-pacing`
([Reference B](#b-configuration-files)). The mailer belongs to the `sender_email` of
Step 4 from now on.

Run in PowerShell:

```powershell
if (-not (Test-Path -LiteralPath config\mailer.json)) { Copy-Item -LiteralPath config\mailer.example.json -Destination config\mailer.json }
& .\.venv\Scripts\python.exe -m app mail-init --config config\mailer.json
if ($LASTEXITCODE -ne 0) { throw 'Mailer setup failed; see the message above.' }
```

**Email-only campaigns in the dashboard: stop here.** The dashboard creates and registers a
campaign for each CSV you upload. The countries it accepts are those in `ACTIVE_COUNTRIES`
(default `US`; to target other countries copy `.env.example` to `.env` and set, for example,
`ACTIVE_COUNTRIES=US,CA,GB`, then restart the dashboard).

For the command-line workflow, now register the campaign. `target_countries` are two-letter country codes for the
contacts you will email. `evidence` records your own decision about whom this campaign
targets; it is not permission to email anyone. Replace the `REPLACE` text first.

Run in PowerShell:

```powershell
$campaignFile = "config\campaigns\$campaign.json"
$campaignConfig = [ordered]@{
    campaign         = $campaign
    purpose          = 'commercial'
    target_countries = @('US')
    reviewer         = $operator
    evidence         = 'REPLACE: who this campaign targets and why'
}
if ($campaignConfig.evidence -like 'REPLACE*') { throw 'Describe the campaign scope in evidence first.' }
$campaignConfig | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath $campaignFile
& $py -m app campaign-create --config $campaignFile --database output\mailer\mail.db
if ($LASTEXITCODE -ne 0) { throw 'Campaign registration failed.' }
```

## Step 7: Connect Gmail

**Once, in Google Cloud Console** (by the mailbox owner or a Workspace administrator):

1. Create or choose a Google Cloud project and **enable the Gmail API**.
2. Configure the **OAuth consent screen**. For an external app in testing mode, add your
   sender address as a test user. Reading Gmail (`gmail.readonly`) is a restricted
   scope: check which Google verification or Workspace approval applies to you.
3. Create an **OAuth client ID** of type **Desktop app** and download its JSON file.

**Once, on this computer:** save that file as `config\google-oauth-client.json`. Replace
the path with the file you downloaded.

Run in PowerShell:

```powershell
$downloaded = 'REPLACE-path-to-the-downloaded-client.json'
if (-not (Test-Path -LiteralPath $downloaded)) { throw "Downloaded client file not found: $downloaded" }
if (Test-Path -LiteralPath config\google-oauth-client.json) { throw 'config\google-oauth-client.json already exists; it was not replaced.' }
Copy-Item -LiteralPath $downloaded -Destination config\google-oauth-client.json -ErrorAction Stop
```

Already keep the client file (or an OAuth environment) elsewhere on this computer? Use it in
place instead of copying it: set `OUTREACH_OAUTH_CLIENT` to the client file's absolute path
before running the helper, or, in the dashboard, open **Settings → Advanced tools → Full setup
check → Use an existing OAuth client file or sign-in environment** and enter both paths once.
The files are checked and read where they are; nothing is copied or shown.

**For dashboard campaigns** you connect Gmail later in the dashboard (**Settings → Gmail
connection → Connect Gmail**, see [D3](#d3-settings-your-name-gmail-and-pacing)); that grants
lasting access, so you do not need the hourly token below.

**For the command-line workflow, each time you need a token** (tokens last about one hour):

Run in PowerShell:

```powershell
& .\.venv-oauth\Scripts\python.exe -B .\scripts\gmail_readonly_oauth.py --authorize-mailer
if ($LASTEXITCODE -ne 0) { throw 'No token was created. Nothing was read or sent.' }
$token = (Get-ChildItem output\credentials -Filter 'mailer-*.json' | Sort-Object Name | Select-Object -Last 1).FullName
$token
```

Your browser opens Google's sign-in and consent page:

1. Choose the account in `config\business.json`.
2. Allow **both** reading and sending Gmail.
3. Finish within five minutes.

A new file `output\credentials\mailer-<UTC time>.json` is saved. The helper prints its
name and expiry time, never the token itself. It does not call Gmail. More:
[Reference F](#f-gmail-authorization-and-tokens).

## Your first email campaign in the dashboard

This is the normal, email-only way to run a campaign. It needs Steps 1–4, `mail-init` from
Step 6 and the Google Cloud client of Step 7; no Docker, AI key, website capture or mockup.
Every check described in this guide still applies to every email.

### D1. Start the dashboard

Double-click `scripts\outreach-control.cmd` in the project folder. A small window opens with
**Start**, **Stop**, **Open dashboard** and a status line. Press **Start**, then **Open
dashboard**: your browser opens the dashboard on this computer (`127.0.0.1`), already signed in.
Closing the small window leaves the dashboard running; **Stop** ends it gracefully. The
launcher finds the project from its own location, so it works from Explorer, a shortcut or any
folder, also when the path contains spaces. It starts the dashboard with sending unlocked, but
the mailer stays **paused** until you start a campaign, and starting the dashboard never resumes
anything by itself.

Without the launcher (for example to watch its output), run in PowerShell from the project folder:

```powershell
& .\.venv\Scripts\python.exe -B -m app dashboard --enable-sending --open
```

The dashboard has three sections, **CSV uploads**, **Campaigns** and **Signature**, plus a
small **Settings** control. A fresh installation shows *No campaigns yet*.

### D2. Fill in your signature

Open **Signature**. It shows how every email ends: your closing words, your name, the contact
lines (business name, optional phone, sending address and website), an optional banner picture
and the footer that every email must carry. Fill in:

- **Postal address** and **Opt-out sentence** (both required in every email);
- optionally a **Reply-to address**;
- optionally a **Banner image (PNG**, at most 1.5 MB, about 480 pixels wide) and its
  description; with **No banner (contact lines as text)** the email shows the contact lines
  as text only;
- **Show the phone number in emails** on or off (the phone itself comes from Step 4 and
  can be edited here).

The live preview shows the HTML and plain-text endings. **Save signature** checks everything
and creates a new sender file; existing files are never edited, and emails already sent keep
the signature they were sent with. Change the signature only while campaigns are paused:
prepared but unsent emails of every campaign are then prepared again with the new signature.

### D3. Settings: your name, Gmail and pacing

Open **Settings** (the small control at the bottom of the menu):

1. **Your name** is recorded with campaign actions (create, start, pause, email changes,
   deletion). The dashboard asks for it once.
2. **Gmail connection → Connect Gmail.** Your browser opens Google's consent page: choose the
   sending account of Step 4 and allow reading and sending, within five minutes. Google then
   grants lasting access; the refresh credential is kept in Windows Credential Manager (never
   in a file or the project folder) and renewed automatically. The row then says the
   connection is persistent. While the Google Cloud app is in *Testing*, Google ends this access
   after 7 days and the row asks you to **Reconnect Gmail** ([Reference L](#l-automatic-campaigns)).
3. **Sending → Change the pacing** sets the mailbox pacing shared by all campaigns (see
   [D6](#d6-start-pause-resume-and-what-pacing-to-expect)).

Everything else on this page (**Advanced tools**) is optional and not needed for email campaigns.

### D4. Upload a CSV

Open **CSV uploads** and choose (or drop) a CSV file saved as UTF-8 from Excel or Google
Sheets. Each row needs a business name and an email address. Used when present: contact name,
industry, city, state, country, website and an `opening_line` (one sentence you wrote for that
contact). The columns are recognized by name; only when the business-name or email column is
not recognized does the page ask which column holds them. `examples\email-contacts.example.csv`
shows the columns with four fictional rows. Its reserved `example.*` addresses are always
stopped, so you can upload it to see the preview, but it never produces an email.

The preview shows the first rows and counts: contacts to email, contacts already in your records
(their details are updated from this file), repeated addresses (used once), unusable rows with
the reason, and contacts that earlier records stop (emailed before in any campaign, opted out,
suppressed, replied or bounced, marked do not contact, outside your countries, example
addresses). Name the campaign, choose the email text to start from (a new one, or a copy of an
earlier campaign's email) and press **Create campaign**. The campaign contains **exactly the rows
of that file**, never other stored contacts; a double click creates one campaign only.

### D5. Write and preview the email

Open the new campaign (**Campaigns** → its name). A new campaign starts with a neutral
example text whose middle paragraph begins with `REPLACE`: write your own offer there. The
example cannot be saved until you do, and neither can a price, an attachment claim or your
closing words in the body. Your closing, signature, postal address and opt-out line are added
automatically.

- **Subject** and **Email text** use the personal fields `{{company}}`, `{{first_name}}`,
  `{{industry}}`, `{{location}}`, `{{opening_line}}`, `{{business_name}}` and `{{sender_name}}`.
- **Optional phrases:** `[[ in {{location}}]]` is left out when a contact has no location;
  `[[Hi {{first_name}},||Hello {{company}} team,]]` uses the first alternative whose fields all
  have values. A field used outside `[[ … ]]` (other than the company and your own names) is
  required, and the campaign names every contact that lacks it.
- **Add a version for an industry**: industry words (for example `roofing, plumbing`) and
  their own subject and/or text; the first version whose word appears in a contact's industry
  is used.
- **Preview with this campaign's contacts** shows the exact text several of your contacts
  would receive, which fields were used, and every contact the text cannot prepare. Nothing is
  saved or sent by a preview.
- **Save email** stores a new numbered version and puts it in use for this campaign. That is
  your campaign-level approval; no email needs a separate approval.

`examples\email-template.example.json` is the same kind of text as a file, for the
command-line `automation-template --save`. The full rules are in
[Reference L](#l-automatic-campaigns).

### D6. Start, pause, resume, and what pacing to expect

Press **Start** (the first time **Resume sending and start**, because a new mailer is paused).
Emails are prepared one by one in the background, and each is sent as soon as it is ready and
its paced slot comes; the campaign never waits for the whole list. **Pause** stops new steps at
once and stops a waiting send at its pacing wait, never in the middle of a submission;
**Resume** continues. The campaign page shows counts (contacts, preparing, ready, sent,
skipped), the next send time or what it is waiting for, recent sends, skipped contacts with the
reason, and every recipient with the outcome. Progress survives a restart of the dashboard or
the computer, and nothing is sent twice: a send whose outcome is uncertain is checked against
Gmail's Sent folder before anything else is sent, never retried blindly.

How fast emails go is the **strictest** of these limits:

| Limit | Where it is set | Default |
|---|---|---|
| Seconds between this campaign's sends | The campaign page, **Sending pace** card, while the campaign is paused (10 s or more). A new campaign starts at 60 s, or with the value of your most recent email campaign; saved campaigns keep theirs | 60 s |
| This campaign's sends per 24 hours | `automation-mode CAMPAIGN --mode template_email --daily-sends N --operator NAME --execute` while paused (`0` = no campaign daily cap) | 20 |
| Mailbox pacing: emails per pacing window, window length, emails per 24 hours (`0` = no local daily cap), mailbox reading freshness | **Settings → Sending → Change the pacing** (or `mail-pacing`); shared by every campaign | 1 per 120 s, 20 per 24 hours |
| Gmail's own sending limits for your account | Google; the application cannot raise them | Depends on your account |

The first three are **local application caps**: you choose them, and `0` daily values remove
only the local count cap, never the pacing, Gmail's limits or any recipient protection. Gmail's
limits are **provider limits**: when Gmail refuses a submission for rate or account reasons the
mailer pauses itself until you resume it, and after a temporary Gmail error it waits as long as
Gmail's Retry-After asks (otherwise 60 s, doubling, at most an hour). So a steady gap that
matches your settings is **expected pacing**; a longer gap with a *waiting* reason (a Gmail
backoff, a reconnect request, a paused mailer) is a **provider or connection delay**, shown on
the campaign page and in **Settings → Recent problems**. The mailbox is read for replies before
sends while the pacing wait runs, so reading does not add to the interval. The **Sending pace** card
shows the spacing you will actually get: when the mailbox pacing is slower than the campaign's own
interval (for example 1 per 120 s against 60 s), it says that the mailbox pacing decides.

**When the Gmail check fails.** A started campaign first reads the mailbox (replies, opt-outs,
bounces), and every send needs a recent read. If Gmail is temporarily unavailable (no connection,
HTTP 429 or 5xx), the campaign shows *Waiting for Gmail* with the next try; retries follow the
bounded backoff (60 s, doubling, at most an hour, or Gmail's Retry-After), emails are still prepared
meanwhile, and after five failures in a row the campaign also shows *Needs attention* while retrying.
If the problem is one no retry can fix (the Gmail account that is signed in is not your sending
address, Gmail rejected the sign-in with HTTP 401, a request was refused), the campaign shows
**Needs attention** with what to correct, and nothing is read or sent for it until you correct it and
press **Check Gmail again** (or Pause, then Resume). Progress is kept: sent emails stay sent, nothing
is sent twice, and no contact loses an attempt.

Keep the computer on, awake and online while a campaign runs; nothing runs in the cloud.

### D7. Delete a campaign, and what stays

**Campaigns → ⋯ → Delete campaign…** (or **Delete campaign…** on its page). The confirmation
lists what is removed and what stays. The campaign is paused first; an email being sent
finishes first, and while a send of the campaign has an uncertain outcome, deletion waits
(**Check uncertain sends** reads Gmail's Sent folder, it never resends).

- **Removed:** the campaign with its email versions, settings and history; prepared emails
  that were never sent; contact records nothing else needs; the uploaded CSV; and the packages
  of the unsent emails.
- **Kept:** every email already sent with its delivery record (emails cannot be unsent);
  opt-outs, suppressions, reply and bounce holds and do-not-contact decisions; contact records
  that another campaign or a stop record still needs; a log entry with counts only. The
  campaign name stays reserved.

Because the delivery records and stops are kept, **uploading the same list again never
silently emails those people again**: the preview counts them under *stopped (emailed before,
opted out …)* and the new campaign skips them. Other campaigns and shared files are not
touched. An interrupted deletion resumes automatically.

Answer replies in Gmail itself. There are no follow-up sequences, meeting scheduling or
automatic replies. For the remaining optional workflows, read on; for daily use, see
[Daily usage](#daily-usage).

---

**The manual evidence-and-mockup workflow (optional, Steps 8–15).** The rest of Part 1
describes the command-line path: capture each contact's website, write emails that quote it,
optionally add mockups, approve the exact messages and send them in batches. It needs the
session variables of Step 3, `config\sender.json` (Step 5), a registered campaign (Step 6),
an hourly token (Step 7) and, for website capture, Docker Desktop. Skip it if you only send
email-only campaigns.

## Step 8: Import your contacts

Put your contacts in `input\contacts.csv`. The format, validation rules and a complete
synthetic example are in [Reference C](#c-contacts-csv-eligibility-and-stops)
(`examples\contacts.example.csv` shows the exact columns).

A contact with a valid email address needs nothing else: no separate assessment,
permission entry or consent checkbox. Your authorization is the campaign you run (an
automatic campaign policy, or your approval of the exact messages). Importing records
nothing about consent, and nobody is shown as having consented.

Run in PowerShell:

```powershell
$importArgs = @('-m', 'app', 'mail-import', 'input\contacts.csv')
& $py @importArgs
if ($LASTEXITCODE -ne 0) { Write-Warning 'Some rows were rejected (listed above as errors). Valid rows were imported.' }
```

Optional: if you hold real consent records for these contacts, you can also record your
statement with `--consent-attestation` (see Reference C). It is never required.

## Step 9: Save website evidence

A locked-down browser inside Docker opens each contact's public website and saves its
text and screenshots under `output\captures\`.

**Once:** start Docker Desktop, then build the capture browser and check it. The second
command is valid for 24 hours; run it again when capture asks for it.

Run in PowerShell:

```powershell
docker --context default build --pull -t outreach-capture:1 .\capture-runtime
if ($LASTEXITCODE -ne 0) { throw 'Capture image build failed. Is Docker Desktop running?' }
& $py -m app capture-doctor --verify
if ($LASTEXITCODE -ne 0) { throw 'Capture runtime verification failed.' }
```

**Each capture run handles 1 to 3 businesses.** Make `input\capture-1.csv` with the
header line and 1–3 rows copied **unchanged** from `input\contacts.csv`. Set `$count`
to the number of rows.

Run in PowerShell:

```powershell
$captureCsv = 'input\capture-1.csv'
$count = '1'
$queueArgs = @('-m', 'app', 'queue-captures', '--pilot-csv', $captureCsv, '--limit', $count, '--campaign', $campaign)
& $py @queueArgs
if ($LASTEXITCODE -ne 0) { throw 'Queueing failed; see the message above.' }
$runArgs = @('-m', 'app', 'run-captures', '--pilot-csv', $captureCsv, '--limit', $count, '--campaign', $campaign)
& $py @runArgs
if ($LASTEXITCODE -ne 0) { throw 'Capture failed; see the message above.' }
& $py -m app capture-report
Start-Process output\capture-review.html
```

Repeat with `input\capture-2.csv` and so on for more businesses. The helper script
`scripts\capture-websites.ps1` runs the same steps with a log (Part 3).

**Choosing the pages yourself.** By default the capture saves the homepage and follows
a few of its links. To save specific pages of **one** business instead (for example its
services or quote-request page), name them with `--page` (at most 3, on the same
website) together with `--company`. Only those pages are saved: no homepage and no link
discovery. Use the same `--page` values for queueing and running.

Run in PowerShell:

```powershell
$company = 'REPLACE: the company name exactly as in the CSV'
$pages = @('--page', 'https://REPLACE.example.org/services/')
$queueArgs = @('-m', 'app', 'queue-captures', '--pilot-csv', $captureCsv, '--limit', '1', '--campaign', $campaign, '--company', $company) + $pages
& $py @queueArgs
if ($LASTEXITCODE -ne 0) { throw 'Queueing failed; see the message above.' }
$runArgs = @('-m', 'app', 'run-captures', '--pilot-csv', $captureCsv, '--limit', '1', '--campaign', $campaign, '--company', $company) + $pages
& $py @runArgs
if ($LASTEXITCODE -ne 0) { throw 'Capture failed; see the message above.' }
```

On content-heavy websites, give each page its own queue and run (one `--page` each) so
each page gets the full time budget.

## Step 10: Write your emails

For each contact you write one email, citing the saved evidence.

**10a. Find the IDs to cite.** This lists the contact ("lead") ID, revision and evidence
IDs saved by each capture:

Run in PowerShell:

```powershell
Get-ChildItem output\captures -Filter manifest.json -Recurse | ForEach-Object {
    $m = Get-Content -Raw -LiteralPath $_.FullName | ConvertFrom-Json
    foreach ($page in $m.evidence) {
        [pscustomobject]@{ lead_id = $m.lead_id; lead_revision = $m.lead_revision; evidence_id = $page.id
                           url = $page.source_url; viewport = $page.viewport; http = $page.http_status; text_file = $page.text_path }
    }
} | Format-Table -AutoSize
```

Copy quotations **exactly** from the page's text file (`text_file` is relative to the
project folder) or from "Observed visible text" in the capture report. Use pages with
HTTP status 200.

**10b. Write the draft.** Copy `examples\draft.example.json` to `input\drafts\<name>.json`
and fill it in ([Reference D](#d-drafts-and-email-templates) explains every field). Its
`signature` must be the same as in `config\sender.json`; if you send without a banner
picture, delete the draft's `signature` entry. Its `from` is your `sender_email`, and its
text must end with your configured closing. Print that ending in the exact form to paste:

Run in PowerShell:

```powershell
& $py -c "import json; from app.signature import ending; print(json.dumps(ending()))"
```

Paste the printed text, without its outer quotation marks, at the very end of `body_text`.

**10c. Import the draft.** This creates a "package" with its own review page:

Run in PowerShell:

```powershell
$draftResult = & $py -m app mail-import-draft input\drafts\REPLACE-draft.json
if ($LASTEXITCODE -ne 0) { throw 'Draft rejected; the message above names the problem.' }
$package = $draftResult -join "`n" | ConvertFrom-Json
$package.package_id
Start-Process $package.review
```

Keep each printed `package_id`. To correct a draft, edit it and import it again with
`--previous <old package id>`; the old package can then no longer be approved.

**Optional mockups.** To add pictures of your proposal (a desktop and a mobile view, or
one phone-width concept), follow [Reference E](#e-mockups) and
[docs\MOCKUP_GUIDELINES.md](docs/MOCKUP_GUIDELINES.md). It gives you a `--raster` value
for Step 11. Emails without mockups are complete on their own. With an AI provider configured,
the dashboard's AI concepts page can generate and refine the desktop/mobile pair and an email
draft for you ([Reference K](#k-ai-concepts-optional)); you still approve, edit and attach them yourself.

## Step 11: Preview

List every package for this batch, and the `--raster` value of each package with mockups.

Run in PowerShell:

```powershell
$packages = @('REPLACE-package-id-1', 'REPLACE-package-id-2')
$rasters = @()
$renderArgs = @('-m', 'app', 'mail-render', '--campaign', $campaign, '--sender-config', 'config\sender.json')
foreach ($p in $packages) { $renderArgs += @('--package', $p) }
foreach ($r in $rasters) { $renderArgs += @('--raster', $r) }
$renderOutput = & $py @renderArgs
if ($LASTEXITCODE -ne 0) { throw 'Preview failed; see the message above.' }
$render = $renderOutput -join "`n" | ConvertFrom-Json
$render.messages | Format-Table to, company, blockers
$batch = $render.batch_file
Start-Process $render.review_html
```

The review page shows each email exactly as it will be sent: recipient, subject, plain
text with footer, and the HTML version with its pictures. It also lists any **blocking
issue**, for example: a do-not-contact decision, opted out, already contacted, outside the
campaign's countries, mockups without their pictures, or a package replaced by a newer
version. Fix the cause and preview again.

## Step 12: Approve

Read every email on the review page first. Then list the addresses you approved.

Run in PowerShell:

```powershell
$approved = @('REPLACE@recipient.example')
$statement = "Approved these exact rendered messages on $(Get-Date -Format 'yyyy-MM-dd')."
$approveArgs = @('-m', 'app', 'mail-approve', '--batch', $batch, '--reviewer', $operator, '--statement', $statement)
foreach ($a in $approved) { $approveArgs += @('--recipient', $a) }
& $py @approveArgs
if ($LASTEXITCODE -ne 0) { throw 'Some messages were not approved; read each result above.' }
```

`--all` instead of `--recipient` approves the whole batch. Results:

- `approved` / `already_approved`: done.
- `changed_since_review`: something changed after the preview. Preview again.
- `blocked`: fix the listed issue first.

Approval covers the **exact** text, HTML, pictures and signature. Any change needs a new
preview and approval. Approvals expire after 30 days (`--expires-days`, 1–90).

In the dashboard you can also first **Prepare as held message (no approval to send)** from the
batch review: it records your content review and stores the exact message in the Outbox as
*held*, so you can inspect it or export the `.eml`; it is not approved and cannot be sent until
you approve it as above.

## Step 13: Dry run (nothing is contacted)

Run in PowerShell:

```powershell
& $py -m app mail-status --campaign $campaign
if ($LASTEXITCODE -ne 0) { throw 'Status failed.' }
& $py -m app mail-send --campaign $campaign --limit 5
if ($LASTEXITCODE -ne 0) { throw 'Dry run failed.' }
```

Your approved emails appear in `queue` with status `ready`. While the mailer is paused,
`would_send` is empty and `global_blockers` shows `paused`. That is expected.

## Step 14: Send

**Recommended first:** send one requested test email to an inbox you control
([Reference J](#j-a-requested-test-email)) and look at it in your mail program before
sending to anyone else.

**First mailbox check (once per installation).** With a current `$token` from Step 7, the
mailer reads the whole mailbox (about 3,000 messages per run) to learn about earlier
conversations with your contacts. Repeat until it reports `"coverage": "fresh"`.

Run in PowerShell:

```powershell
if (-not $token -or -not (Test-Path -LiteralPath $token)) { throw 'Create a current token first (Step 7).' }
& $py -m app mail-poll --token-file $token --execute
if ($LASTEXITCODE -ne 0) { Write-Warning 'Mailbox check not complete yet; run it again.' }
```

**Send a bounded batch.** This resumes the mailer, sends at most `$limit` approved
emails, and **always tries to pause again afterwards**, even after an error.

Run in PowerShell:

```powershell
$limit = 5
if (-not $token -or -not (Test-Path -LiteralPath $token)) { throw 'Create a current token first (Step 7).' }
& $py -m app mail-resume --operator $operator --notes "Send run for $campaign"
if ($LASTEXITCODE -ne 0) { throw 'Resume failed; nothing was sent.' }
$sendExit = 1
try {
    $sendArgs = @('-m', 'app', 'mail-send', '--campaign', $campaign, '--limit', [string]$limit, '--execute',
                  '--token-file', $token, '--operator', $operator)
    & $py @sendArgs
    $sendExit = $LASTEXITCODE
} finally {
    & $py -m app mail-pause --reason 'Send run finished' --operator $operator
    if ($LASTEXITCODE -ne 0) { Write-Warning 'PAUSE FAILED: run mail-pause again now.' }
}
if ($sendExit -ne 0) { throw 'The run stopped early. Read "stopped" above and run mail-status. Nothing is retried automatically.' }
```

During the run the mailbox is checked again whenever the last check is too old, emails are
spaced `window_seconds / window_limit` seconds apart, and the run stops at the daily
limit or at the first refusal or unclear outcome. Each result is `accepted`, `failed` or
`unknown`. **`accepted` means only that the Gmail API accepted the message.**

## Step 15: Check results

Run in PowerShell:

```powershell
& $py -m app mail-poll --token-file $token --execute
if ($LASTEXITCODE -ne 0) { Write-Warning 'Mailbox check incomplete; run it again.' }
& $py -m app mail-status --campaign $campaign
if ($LASTEXITCODE -ne 0) { throw 'Status failed.' }
```

- A **reply** puts a hold on that contact; answer it yourself in Gmail.
- An **opt-out** reply creates a permanent suppression.
- A **bounce** (a delivery failure naming the contact) puts a delivery hold on it.
- Each stop affects only its own contact. Unrelated mail is counted as information only.
- A contact already emailed in one campaign is never emailed again in a later one.

If anything looks wrong, see [Reference H](#h-troubleshooting).

## Daily usage

**Email-only campaigns (dashboard).** Nothing is required while a campaign runs: keep the
computer on and online, and open the launcher (`scripts\outreach-control.cmd` → **Open
dashboard**) to check progress. Act only when a page asks (for example *Reconnect Gmail* in
Settings). For a new list: **CSV uploads** → **Create campaign** → write and preview the email
→ **Save email** → **Start**. Answer replies in Gmail; replies, opt-outs and bounces stop
further email to that contact automatically. Optional: `scripts\outreach-control.cmd -Action
EnableAutostart` starts the dashboard at every Windows sign-in.

**Command-line evidence workflow (Steps 8–15):**

1. Open PowerShell 7 in the project folder and run the session variables (Step 3).
2. `mail-status`: check for pauses, holds and unresolved attempts.
3. New contacts: `mail-import` (Step 8), capture evidence (Step 9), write and import drafts (Step 10).
4. `mail-render` and read the review page (Step 11).
5. `mail-approve` the emails you approved (Step 12).
6. `mail-send` without `--execute`: dry run (Step 13).
7. Create a token (Step 7), then send a bounded batch (Step 14).
8. `mail-poll --execute` and `mail-status`: check replies, opt-outs and bounces (Step 15).

`scripts\mailer-prepare.ps1` can run import, campaign check, preview and dry run in one
command once you have package IDs (Part 3).

The dashboard's **Settings → Advanced tools** pages (website evidence, concepts and
mockups, manual emails, manual sending, outbox) run the same evidence workflow in the
browser (Part 3, section 6a).

---

# Part 2: Reference

## A. Folders and files

| Path | Contents | Created by | In Git? |
|---|---|---|---|
| `config\business.json` | Your business identity | You (Step 4) | No |
| `config\sender.json` | Sender footer and signature | You (Step 5) | No |
| `config\mailer.json` | Sending limits | You (Step 6) | No |
| `config\campaigns\*.json` | Campaign registrations | You (Step 6) | No |
| `config\google-oauth-client.json` | Google OAuth desktop client | You (Step 7) | No |
| `output\dashboard\` | Dashboard settings, uploaded CSV files, job logs | The dashboard | No |
| `output\mailer-inputs\` | Sender files (signature and footer) made on the Signature page | The dashboard | No |
| `output\automation\` | Campaigns: email versions, settings versions, progress | The dashboard | No |
| `config\*.example.json` | Placeholder templates | The project | Yes |
| `input\` | Contact CSVs and drafts | You | No |
| `data\email-signature\` | Signature banner PNG (optional) | You | No |
| `data\mockups\` | SVG mockups | You | No |
| `data\outreach.db` | Optional working database for the general commands | `init-db` | No |
| `output\mailer\` | Ledger (`mail.db`, `mail.json`) and review pages | The mailer | No |
| `output\captures\`, `output\concepts\`, `output\concept-rasters\` | Evidence, packages, PNG pictures | The application | No |
| `output\credentials\` | Short-lived Gmail tokens | The OAuth helper | No |
| `examples\` | Fictional examples and templates | The project | Yes |

Everything that is "No" stays private on your computer and is excluded by `.gitignore`.

## B. Configuration files

**How the settings fit together.** Everything that personalizes the system is in three
places, and `config-show` checks them together:

| Where | What it holds |
|---|---|
| `config\business.json` | Who you are: business name, website, sender name and email, phone, sign-off; optionally your positioning and the language of AI-written emails, the default subject of generated previews, the signature alt text and preview colours. |
| `config\sender.json` | How an email is sent and signed: From (your sender email), Reply-To, postal address, opt-out sentence, and the optional signature banner picture. |
| `.env` (optional) | Where data lives and where you work: `DATABASE_URL`, `ACTIVE_COUNTRIES`, `OUTREACH_BUSINESS_CONFIG`. Each campaign's own countries are set when you register it. |

No Python file needs editing. Mockup pictures you draw are your own SVG files
([Reference E](#e-mockups)).

**`config\business.json`** (Step 4). All fields in the Step 4 table are required; `phone`
may be `""`. `positioning`, `email_language`, `subject_template`, `signature_text` and
`brand` are optional (an existing file without the two newer fields keeps working unchanged;
see Step 4 for their defaults). The dashboard's Signature page edits the name, business
name, website, phone, phone visibility, closing and banner description, and keeps every other
field of the file as it is. The
sender address must be a plain address you can sign in to with Gmail. Values containing
`REPLACE` or `example.com` are refused as unfilled placeholders. To use another file, set
the environment variable `OUTREACH_BUSINESS_CONFIG` to its path.

Changing `sender_email` after creating the ledger is refused
(`mailer_sender_identity_invalid`), because sent history belongs to one sender. Use a new
project folder for a different sender. Changing the name, sign-off, phone or website is
allowed, but drafts already imported keep their old ending, so import them again.

**`config\sender.json`** (Step 5):

| Field | Meaning |
|---|---|
| `version` | Always `1`. |
| `config_id` | Any short name. |
| `from_email` | Must equal `sender_email` in `config\business.json`. |
| `reply_to` | A reply address, or `null`. |
| `postal_address` | **Required.** Printed in every email's footer. |
| `opt_out_text` | **Required.** Printed in every email's footer. |
| `image_mode` | Keep `text_only`; mockups are added per email with `--raster`. |
| `signature` | Optional. `path` (under `data/email-signature/`) and `sha256` of the banner PNG. Without it, emails carry no banner and show your contact lines as text. |

If you replace the banner PNG, update its `sha256` and import your drafts again. A draft
must use the same choice as `config\sender.json`: the same `signature`, or none.

**`config\mailer.json`** (Step 6). The initial mailbox pacing for `mail-init`; change it
later with **Settings → Sending → Change the pacing** or `mail-pacing` (recorded with your
name and reason):

| Setting | Meaning | Allowed | Default |
|---|---|---|---|
| `daily_limit` | Emails in any rolling 24 hours (`0` = no local daily cap; Gmail's limits still apply) | 0–500 | 20 |
| `window_limit` | Emails within one window | 1–50 | 1 |
| `window_seconds` | Window length; sends are spaced `window_seconds / window_limit` apart | 60–86400 | 120 |
| `poll_max_age_seconds` | Maximum age of the last mailbox check before sending | 30–300 | 120 |
| `evidence_kind` | `gmail-controlled-test` for real Gmail; `mocked-api` is for tests and never sends | | |

Keep `daily_limit` well within your Google account's own sending limits.

**`config\campaigns\<name>.json`** (Step 6): `campaign`, `purpose` (`commercial`),
`target_countries` (two-letter codes), `reviewer`, `evidence`. A registered campaign
cannot be changed; register a new name instead.

**`.env`** (optional; copy `.env.example`): `DATABASE_URL` (the database for the general
commands; relative SQLite paths are resolved from the project folder), `ACTIVE_COUNTRIES`
(countries for commands run without `--campaign`, default `US`), `OUTREACH_BUSINESS_CONFIG`.
`SEND_MODE` may only be `dry-run`.

## C. Contacts CSV, eligibility and stops

Save contacts as UTF-8 CSV in `input\`. The header row is:

File contents:

```
company,contact_name,email,website,country,timezone,industry,source_url,notes,phone
```

(optionally followed by `,suggested_packages,mockup_type`; see below)

Rules:

- `company` and `email` are required on every row.
- `country`: an ISO two-letter code (`US`, `CA`, `DK`), or `USA`, `Canada` or `Denmark`.
  A missing country is **never guessed**. Contacts outside the campaign's countries
  cannot be captured or emailed in it.
- `website`, `source_url`: public web addresses. `timezone`: an IANA name such as
  `America/New_York`.
- Different column names: map them with a JSON file like `examples\column_mapping.json`
  and add `--mapping <file>` to `mail-import`.
- Optional recommendations (blank cells are fine; older files without these columns still import):
  - `suggested_packages`: one or more of the exact package names `Growth web + SEO`, `AI SEO + content`,
    `CRM + AI automation`, `Commerce + CRM`, `Operations ERP pilot`, separated by ` | `, in priority order
    (the first is the primary package). An unknown or repeated name is a row error.
  - `mockup_type`: the product or workflow to visualise, a short name such as `responsive_website`,
    `search_content_hub`, `crm_workspace`, `storefront_and_crm` or `operations_dashboard`.

  They are recommendations, never verified facts about the prospect: the brief, the mockups and the email assess them
  against the captured website evidence (in manual mode and in automatic campaigns, without any extra approval). The
  primary package focuses the proposal, secondary packages are mentioned only when relevant, and desktop and mobile
  show the same concept as an original design for that business. When they are blank, the product is chosen from the
  evidence and the campaign instructions as before. A changed recommendation is recorded with its import without a new contact version or a permission reset; a blank cell keeps the
  earlier value. Each generated revision records the recommendation it used.

Complete synthetic example (`examples\contacts.example.csv`; example domains are refused
by website capture, so use it only to check the format):

File contents:

```
company,contact_name,email,website,country,timezone,industry,source_url,notes,phone,suggested_packages,mockup_type
Example Supply Co (SYNTHETIC EXAMPLE),Alex Example,office@supply.example.com,https://supply.example.com,US,America/Chicago,Wholesale,https://supply.example.com/contact,Synthetic example row - replace with your own contacts,+1 555 0100,Commerce + CRM | Growth web + SEO,storefront_and_crm
Example Repair Works (SYNTHETIC EXAMPLE),,service@repair.example.net,https://repair.example.net,CA,America/Toronto,Repair services,,Synthetic example row,,,
```
**Optional personalization columns for template emails** (Reference L): `city`, `state` (a US state name or its two-letter code) and `opening_line` (one sentence of 10-300 characters, written by you for that contact, ending with `.`, `!` or `?`, without links or email addresses). They are versioned with each import like the recommendation columns, a blank cell keeps the earlier value, and they never change the contact's version.

**Import behavior.** Invalid rows are listed as `errors` with row numbers and the command
exits with code 1; valid rows are still imported. Contacts are matched by email address,
so importing the same file again changes nothing. A changed row (same email, other
details) creates a new version of the contact and holds any unsent prepared email. It
never erases a do-not-contact decision or a recorded permission.

**Who can be contacted.** A contact with a nonempty, valid email address can be included
in a campaign you authorize; no separate assessment is needed. That authorization is
yours, to run the campaign; it is not the recipient's consent, and the tool never records
or shows anyone as having consented. A missing or malformed address is rejected at import
with its row number ("Email address is missing." or "Email address has invalid syntax.").
A contact is still skipped, with the reason shown, when any of these applies: a
do-not-contact decision, a suppression (opt-out), a reply or delivery-failure (bounce)
hold, the campaign's target countries, an earlier send, or a sending limit.

Optional records, never required:

- `record-eligibility ... --decision held` marks a contact **do not contact**; every
  campaign skips it.
- `record-eligibility ... --decision eligible` records real permission you hold, with
  where it is documented (shown as "Permission recorded").
- `mail-import ... --consent-attestation` records your statement for the whole file
  (with the file hash, row, your name and the recording date; not independently
  verified) for contacts without an earlier record.

Run in PowerShell (marks one contact do-not-contact):

```powershell
$eligibilityArgs = @('-m', 'app', 'record-eligibility', 'REPLACE-contact@example.com', '--decision', 'held',
                     '--reason', 'REPLACE: why this contact must not be emailed', '--evidence', 'REPLACE: where the request is recorded',
                     '--reviewer', $operator)
& $py @eligibilityArgs
if ($LASTEXITCODE -ne 0) { throw 'The decision was not recorded.' }
```

**Stops and duplicate prevention.**

- `& $py -m app suppress 'person@business.example' --reason 'Asked not to be contacted'`
  stops an address permanently.
- Add `--scope domain` and give a domain to stop a whole organization.
- Suppressions survive re-imports and apply to every campaign.
- Opt-out replies create suppressions automatically.
- A contact already sent to in any campaign is blocked in later campaigns.
- A recipient appears at most once per batch.

## D. Drafts and email templates

A draft (`examples\draft.example.json`) has four parts:

- `source_spec`: the contact and the facts you rely on: `lead_id` and `lead_revision`
  (Step 10a), `source_review` (your name and 1–8 honest notes about the evidence's
  limitations), and `proposal` with a `title` (≤ 72 characters), a `rationale` (≤ 400)
  and 2–4 `categories`. Each category has a `label`, an `evidence_id` and an exact
  `quote` from that page that contains the label (capitals ignored).
- `email`: `from` (your `sender_email`), `subject` (≤ 180 characters) and `body_text`,
  the exact plain-text email, ending with your configured closing.
- `signature`: the same `path` and `sha256` as in `config\sender.json`. Leave it out
  when your sender configuration has no banner picture.
- `version`: `1` for text-only; `2` adds a desktop and mobile `mockups` pair; `3` adds one
  phone-width concept ([Reference E](#e-mockups)).
- For a requested test, `source_spec` cites the request instead of website evidence
  ([Reference J](#j-a-requested-test-email)).

File contents (`examples\draft.example.json`):

```json
{
  "version": 1,
  "source_spec": {
    "version": 1,
    "template": "product-enquiry-v1",
    "lead_id": "REPLACE-lead-id",
    "lead_revision": 1,
    "source_review": {
      "reviewer": "REPLACE with your name",
      "limitations": ["Website text only; no conversation with the business yet."]
    },
    "proposal": {
      "title": "Faster equipment enquiries",
      "rationale": "A proposed guided enquiry form; no claim about current internal operations.",
      "categories": [
        {"label": "Refrigeration", "evidence_id": "REPLACE-evidence-id", "quote": "REPLACE exact text containing Refrigeration"},
        {"label": "Cooking equipment", "evidence_id": "REPLACE-evidence-id", "quote": "REPLACE exact text containing Cooking equipment"}
      ]
    }
  },
  "email": {
    "from": "REPLACE-with-your-sending-address@example.com",
    "subject": "REPLACE subject",
    "body_text": "Hello REPLACE team,\n\nREPLACE your message.PASTE-REQUIRED-ENDING-HERE"
  },
  "signature": {"path": "data/email-signature/REPLACE-signature.png", "sha256": "REPLACE-lowercase-sha256"}
}
```

**Generated concept previews.** `concept-preview` builds a package with an automatic
subject and short text from a specification (`examples\concept_spec.synthetic.json`)
and an optional template configuration (`examples\preview_config.json`: subject
template, call-to-action sentence, length target). It is useful for drafting ideas; the
mailer sends packages imported with `mail-import-draft`.

## E. Mockups

A mockup is a simple picture of the proposed idea, sent inline in the HTML version of
the email (never as an attachment or link). You draw two SVG files, a desktop view and a
narrower mobile view, and save them in `data\mockups\`. Starting points:
`examples\mockup-desktop.example.svg` and `examples\mockup-mobile.example.svg`.

Rules:

- Only `<svg>`, `<title>`, `<rect>` and `<text>` elements; no styles, scripts, links,
  images or strokes.
- Whole-number `width` and `height`, `viewBox` exactly `0 0 <width> <height>`, at most
  4000 pixels per side.
- Colours are six-digit hex values (`#1a2b3c`); `font-family` is exactly `Arial, sans-serif`.
- Example records must be fictional and **labelled as demo data in the picture** (some
  text must contain "demo").
- The desktop view must be wider than the mobile view.

File contents (`examples\mockup-desktop.example.svg`):

```xml
<svg xmlns="http://www.w3.org/2000/svg" width="688" height="360" viewBox="0 0 688 360" role="img">
  <title>Proposed enquiry dashboard (demo data)</title>
  <rect x="0" y="0" width="688" height="360" fill="#ffffff"/>
  <rect x="24" y="24" width="640" height="48" rx="6" fill="#1f3b57"/>
  <text x="40" y="55" font-family="Arial, sans-serif" font-size="18" font-weight="700" fill="#ffffff">Enquiries</text>
  <text x="40" y="110" font-family="Arial, sans-serif" font-size="14" fill="#333333">Demo data: Sample Customer, 2 items</text>
</svg>
```

In the draft, set `"version": 2` and add this part (`examples\mockups.example.json`):

File contents:

```json
"mockups": {
  "desktop": {"path": "data/mockups/REPLACE-desktop.svg", "sha256": "REPLACE", "alt": "Proposed dashboard, desktop view (demo data)"},
  "mobile": {"path": "data/mockups/REPLACE-mobile.svg", "sha256": "REPLACE", "alt": "Proposed dashboard, mobile view (demo data)"},
  "description": "What the mockup shows, in one or two sentences.",
  "provenance": "Who drew it and from which information.",
  "intro": "The mockup below shows the idea with demo data."
}
```

Both `alt` texts must contain "demo". `intro` is optional and appears only in the HTML
version, above the pictures. Get each file's `sha256` with
`(Get-FileHash -Algorithm SHA256 -LiteralPath <file>).Hash.ToLowerInvariant()`.

**One concept instead of a pair.** For a single-screen idea, draw one phone-width SVG
(at most 430 pixels wide), set `"version": 3` and use a `concept` entry instead of
`desktop` and `mobile`. `intro` is then required: it is the picture's caption.

File contents:

```json
"mockups": {
  "concept": {"path": "data/mockups/REPLACE-concept.svg", "sha256": "REPLACE", "alt": "Proposed booking page, phone view (demo data)"},
  "description": "What the mockup shows, in one or two sentences.",
  "provenance": "Who drew it and from which information.",
  "intro": "Proposed: a booking page, shown on a phone with fictional demo data."
}
```

How it looks in the email: the text, then the caption and the picture(s), then your
sign-off with the banner (or your contact lines as text), then the footer, on a white
background that adapts to phone widths. The plain-text version never contains the
pictures or the caption. What to draw: [docs\MOCKUP_GUIDELINES.md](docs/MOCKUP_GUIDELINES.md).

Import the draft (Step 10c), then turn the SVGs into PNG pictures:

Run in PowerShell:

```powershell
$packageId = 'REPLACE-package-id'
$rasterArgs = @('-m', 'app', 'concept-raster', $packageId, '--font-file', 'C:\Windows\Fonts\arial.ttf',
                '--bold-font-file', 'C:\Windows\Fonts\arialbd.ttf', '--scale', '2')
$rasterOutput = & $py @rasterArgs
if ($LASTEXITCODE -ne 0) { throw 'Mockup rendering failed; see the message above.' }
$bundle = $rasterOutput -join "`n" | ConvertFrom-Json
$rasterValue = "$packageId=$($bundle.bundle_id):$($bundle.manifest_sha256)"
$rasterValue
```

Add `$rasterValue` to `$rasters` in Step 11. Without it, that email is blocked.

## F. Gmail authorization and tokens

- **Command:** `& .\.venv-oauth\Scripts\python.exe -B .\scripts\gmail_readonly_oauth.py --authorize-mailer`
  (Step 7). It uses Google's normal desktop sign-in with your own OAuth client
  (`config\google-oauth-client.json`). It suggests the account in `config\business.json`.
- **Scopes:** exactly `gmail.readonly` and `gmail.send`. Reading detects replies,
  opt-outs and bounces and settles unclear sends. If Google grants anything else,
  including only one of the two, no token is saved.
- **Token file:** `output\credentials\mailer-<UTC time>.json`, containing only
  `access_token` and `expires_at`. Token files must stay under `output\`.
- **Expiry:** about one hour. Nothing refreshes a token automatically and no refresh token
  is requested or stored. Every Gmail request checks the expiry with a 30-second margin;
  an expired token stops the command before anything is read or sent.
- **Renewal:** run the command again. Each run creates a new file and never changes an
  earlier one; the Step 7 snippet picks the newest. Expired files can be deleted.
- **Account check:** signing in does not prove the mailbox. Every mailer Gmail command
  first checks that the connected mailbox is your configured sender and stops otherwise.
- **Safety:** never paste a token into chat, a command line or a shared file. The helper
  prints only fixed messages, the file name and the expiry.
- **Read-only token:** `--authorize` (without `-mailer`) creates
  `output\credentials\read-only.json` for the specialist mailbox-read commands. The mailer
  cannot send with it.

## G. Backups, moving and updating

**Backups.** Close every PowerShell window that is running a command, then copy the whole
project folder (or at least `config\`, `input\`, `data\` and `output\`) to a safe place.
The ledger and evidence contain contact data: keep backups private.

**Moving the project.** All stored state uses paths relative to the project folder, so
the whole folder can be moved or copied to another location, including one whose path
contains spaces:

1. Close every PowerShell window that is running a command.
2. Move the whole folder. Keep the new path short (see Step 2).
3. Python environments contain absolute paths, so recreate them. Run in the new folder:

Run in PowerShell:

```powershell
Remove-Item -Recurse -Force .venv, .venv-oauth
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
& .\.venv\Scripts\python.exe -m pip install -r requirements-raster.lock.txt
python -m venv .venv-oauth
& .\.venv-oauth\Scripts\python.exe -m pip install -r requirements-oauth.lock.txt
& .\.venv\Scripts\python.exe -m app mail-status
```

Paths you type into JSON input files (for example drafts, or the specialist adoption and pilot
inputs) should be project-relative, like `data/mockups/desktop.svg`. Absolute paths inside the
project are accepted, but they point at the old location after a move.

Paths you type **on the command line** (`--database`, `--config`, `--inputs` and so on) are read
from the folder you are in, like any other command. This guide always runs commands from the
project folder, where the two are the same. If you run a command from another folder, give full
paths, such as `C:\Outreach\outreach-system\output\mailer\mail.db`.

The Docker capture image and your Google client file are unaffected. `capture-doctor
--verify` must be run again if its 24-hour proof has expired.

**Updating to a new release.** Keep your `config\`, `input\`, `data\` and `output\`
folders, replace the other project files with the new release, then reinstall the
requirements as above and run `mail-status`. Read the release notes before updating: if a
release changes the database structure it says so and how to apply it.

## H. Troubleshooting

Errors from the mailer start with `Mailer stopped:`. `mail-status` shows the current
state. `mail-pause` stops all sending until `mail-resume`; pausing never removes contacts,
stops or history.

| Problem | What you see | What to do |
|---|---|---|
| Business identity missing or unfilled | "Business identity is not configured …" or "… still contains a placeholder" | Fill in `config\business.json` (Step 4). The message names the field. |
| Different sender than the ledger | `mailer_sender_identity_invalid` | `config\business.json` changed after `mail-init`. Restore the original `sender_email`, or use a new project folder for the new sender. |
| Sender settings invalid | `mailer_sender_configuration_invalid: …` (for example `postal_address_missing`) | Fix `config\sender.json` (Step 5); `from_email` must match `config\business.json`. |
| Draft rejected | "Editorial copy requires from … and must end with the configured closing …" | Set `from` to your sender and paste the ending printed in Step 10b. |
| Missing or expired token | A Gmail command stops before reading or sending | Create a new token (Step 7), run the command again, then check `mail-status`. |
| Wrong Google account | "Authenticated mailbox differs from the authorized configured identity." | Create a new token signed in as your configured sender. |
| Token helper fails | "Provisioning failed or was cancelled." plus a fixed hint | Follow the hint: client file location, business identity, or wait a second and retry. Allow both permissions within five minutes. |
| Malformed CSV | `errors` with row numbers; exit code 1 | Fix those rows and import the same file again. |
| Capture CSV refused | "Pilot does not contain enough distinct imported businesses …" or "Pilot and database differ …" | Copy rows unchanged from the imported contacts file, use contacts in the campaign's countries with real public websites, and set `--limit` to the number of rows. |
| Docker not available | "Docker is unavailable …" | Start Docker Desktop (Linux containers) and build the image (Step 9). |
| Capture verification expired | "Capture verification is stale …" | Run `capture-doctor --verify` again. |
| Missing or changed mockup files | Draft import names the problem, or the preview says "render it with its raster bundle (mail-render --raster)" | Fix the SVGs, update their `sha256`, import again with `--previous`, run `concept-raster`, preview with `--raster`. |
| Path too long | Errors such as "No such file or directory" for paths that exist | Move the project to a shorter path (Reference G). |
| Expired approval | Status `approval_expired` | Preview and approve again. |
| Approval no longer valid | `approval_invalid` or `pending_approval` | Something changed. Preview, review and approve again. |
| Paused | `global_blockers` shows `paused: <reason>` | Read the reason. Resume only when it is resolved; the Step 14 block resumes and pauses for you. |
| Gmail rate or account refusal (HTTP 401, 403 or 429) | That message is `failed`; the mailer pauses itself | Check the Google account and its sending limits. When resolved, send again; the refused message is tried once more. |
| Gmail rejects one message (HTTP 400) | That message is `failed` | It is not retried. Check its content and recipient. |
| Daily limit reached | `stopped: ["daily_limit_reached"]` | Continue later; the limit covers a rolling 24 hours. |
| Contact on hold | Status `held` with a reason naming a mailbox event | Read that email in Gmail. If it does not concern this message, record that with `mail-review-event` (Part 3). Reply holds, opt-outs and bounce holds are never removed this way. |
| Interrupted run (crash, closed window, lost network) | The run ended without a summary | 1. `mail-pause`. 2. `mail-status`. 3. Settle every unresolved attempt as below. |
| Unknown outcome | Result `unknown`; `global_blockers` lists `unresolved_attempts: <ids>` | **Never resend it and never try to clear it another way.** Run `mail-reconcile` for each attempt (below). |

**Settling an unknown attempt.** This reads Gmail's Sent folder and never sends.

Run in PowerShell:

```powershell
$attempt = 'REPLACE-attempt-id'
$reconcileArgs = @('-m', 'app', 'mail-reconcile', '--attempt-id', $attempt, '--token-file', $token,
                   '--operator', $operator, '--notes', 'Checked after interrupted run', '--execute')
& $py @reconcileArgs
if ($LASTEXITCODE -ne 0) { throw 'Reconciliation stopped; the attempt stays unresolved.' }
```

The outcome is:

- `accepted`: exactly one matching email was found in Sent, so it counts as sent.
- `not_submitted`: the email never left, so it becomes sendable again in the next run.
- `unknown`: no certain answer yet. Gmail can show a sent email a little later, so run
  `mail-reconcile` again after a while.

While any attempt remains unknown, **all** sending stays blocked. This is deliberate: it
prevents a possible duplicate email.

## I. Limitations

- **Gmail only.** Sending uses the Gmail API from one Gmail or Google Workspace mailbox.
  The From header shows the address; your name appears in the sign-off.
- **One sender per installation.** The ledger belongs to the sender it was created with.
- **Research and writing are yours.** Email-only campaigns personalize your text with the
  contact's own CSV fields only; nothing is researched or invented for a contact. In the
  evidence workflow, website evidence is captured automatically, but the email text is yours.
  The optional AI concepts page ([Reference K](#k-ai-concepts-optional)) generates design
  briefs, mockups and an email draft you edit; it never approves or sends anything.
- **Languages.** The dashboard, the messages and this guide are in English, and English is
  the tested default. You can write a campaign email in another language, but the automatic
  wording checks recognise English phrases (closing phrases, references to attachments or
  phone calls, the lower-case paragraph check), the `{{first_name}}` and `{{industry}}`
  rules were designed for English, and `{{location}}` understands US state names and codes
  only. `email_language` changes only AI-written drafts. No translation is provided, and
  non-English emails have not been validated.
- **What the optional tools assume.** The legacy concept packages (`concept-preview`, the
  `suggested_packages` CSV column) and the AI-assisted mockups propose software or website
  work. Email-only campaigns make no such assumption.
- **One initial email per contact.** No follow-up sequences, meeting scheduling or automatic
  replies; conversations happen in Gmail.
- **Website capture** needs Docker Desktop, handles 1–3 businesses per run and refuses
  reserved, example and private addresses. Some sites block automated visits; blocked
  pages are reported, not hidden.
- **Tokens last about an hour** for the command-line workflow and are renewed by running the
  helper again; the dashboard's persistent Gmail connection renews itself (Windows Credential
  Manager; other platforms are not supported for it).
- **Which workflows send real email.** Only two, and both use SQLite files under `output\`:
  - the **campaign mailer** (ledger `output\mailer\mail.db`): dashboard campaigns, and the
    `mail-*` commands of Steps 8–15, which send with `mail-send --execute`;
  - the **one-contact pilot** (`pilot-*`, specialist), at most one email per pilot.

  Everything else never sends. The working-database commands (`init-db`, `import-csv`,
  captures, `email-*`) accept only `SEND_MODE=dry-run`. `run-dry` and the `sim-*` sandbox
  are demonstrations. The `gmail-*` commands record local test controls and evidence and
  have no sending command.
- **SQLite, local and single-user.** All data lives in SQLite files in this folder; do not
  run commands from two windows at once. The mailer and the pilot work only with SQLite.
  The other commands can technically use a PostgreSQL `DATABASE_URL` (the developer tests
  do), but that is not a supported setup in this release and its concurrency is untested.
- **Windows path length.** Keep the project path short.
- **Tested platforms.** The automated tests ran on Windows 11 with Python 3.12 and 3.14
  and PowerShell 7.6. A Linux test workflow (Python 3.12, `.github\workflows\tests.yml`)
  is included but has not run for this release. macOS, Linux and Windows PowerShell 5.1
  are untested.
- **Live services.** The automated tests use mocked Gmail and controlled capture fixtures
  only. The application has been used with real Gmail sending, mailbox checks and website
  capture on Windows 11 with a Google Workspace mailbox, but your Google account, OAuth
  client and the websites you capture will differ. Start with a requested test to
  yourself ([Reference J](#j-a-requested-test-email)) and a small first batch.
- **Specialist workflows** (one-contact pilot, mailbox recovery, adoption of an older
  database, simulation sandbox) are maintained but have less user documentation; see the
  notes in Part 3.

## J. A requested test email

Before your first real batch, send one email to an inbox you control, or to a person
who asked to receive one. The mailer handles it like any other email (preview, approval,
paced sending, mailbox checks), but the campaign is bound to that **one** address and
the draft cites the request instead of website evidence.

1. **Import the recipient** as a contact without `website` or `source_url` (Step 8). A
   researched business cannot be relabelled as a requested test.
2. **Register the campaign** with `campaign-create` (Step 6), using this file:

   File contents (`config\campaigns\<name>.json`):

   ```json
   {
     "campaign": "REPLACE-test-name",
     "purpose": "requested_test",
     "recipient": "REPLACE-the-requesting-address@example.com",
     "target_countries": [],
     "reviewer": "REPLACE with your name",
     "evidence": "REPLACE: who asked for this email, when and how"
   }
   ```

3. **Write the draft** like Step 10, but with this `source_spec` (version 3). The
   statement records the request in your own words:

   File contents:

   ```json
   "source_spec": {
     "version": 3,
     "template": "requested-test-v1",
     "lead_id": "REPLACE-lead-id",
     "lead_revision": 1,
     "source_review": {"reviewer": "REPLACE with your name", "limitations": ["Requested test; no website research."]},
     "request": {"statement": "REPLACE: the recipient asked on <date> to receive one example email."}
   }
   ```

   This prints the recipient's `lead_id` and `lead_revision` (read-only):

   Run in PowerShell:

   ```powershell
   $recipient = 'REPLACE-the-requesting-address@example.com'
   & $py -c "import sqlite3, sys; c = sqlite3.connect('file:output/mailer/mail.db?mode=ro', uri=True); print(c.execute('select id, revision from leads where email_key = ?', (sys.argv[1].lower(),)).fetchone())" $recipient
   ```

   The draft may carry mockups (draft version 2 or 3) so you can see the visual email.
4. **Import, preview, approve and send** with Steps 10c–14, using the test campaign's
   name as `$campaign`. Earlier contact in another campaign does not block this one
   recipient; opt-outs and suppressions still do.

---

## K. AI concepts (optional)

The dashboard's **Proposal mockups** page (the AI concepts workflow) turns a contact's captured website text and your description of
the proposed solution into a design brief, matching desktop and mobile mockups and an accompanying
email draft. The model designs each mockup as a structured layout (product, content, hierarchy,
spacing, type sizes and colours) that the application lays out and renders on your computer. It
uses your own Google Gemini API account through Google's official SDK; nothing is generated without
it, and nothing is substituted with a template.

**Set up once:**

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-ai.lock.txt
Copy-Item config\ai.example.json config\ai.json
```

1. Describe your business: **Your business, as the AI describes it** at the top of the Proposal mockups (AI)
   page (or `positioning` and `email_language` in `config\business.json`, Step 4). They tell the model who you are
   and which language your email drafts use; a new installation cannot generate until the description is set. This
   mode proposes **software or website concepts** (desktop and mobile mockups); it is meant for businesses that offer
   that kind of work, not for every industry. Then check `config\ai.json`.
   The example is the **free-tier** setup: `"tier": "free"`,
   `text_model` `gemini-3.5-flash-lite` (the model whose Google pricing lists free-tier input and
   output; it writes the brief, the layouts, refinements, the visual review and the email),
   `thinking_level` (`minimal`, `low`, `medium` or `high`; higher is slower and uses more of the
   free-tier token allowance) and `image_model` `null`. No Gemini image model has a free tier, so
   the free tier never requests a picture. `"tier"` is required: a file without it, or with any
   other value than `"free"` or `"paid"`, is refused, and every AI step waits with that reason
   (never read as free or as unlimited). `limits` sets model calls per run, output tokens per call
   (thinking included), seconds per call, runs per day (`max_runs_per_day`; `0` means no local
   daily run limit, while the provider's own quotas, the request cap and cooldowns still apply) and
   estimated US dollars per run and per day (`max_cost_usd_per_run`, `max_cost_usd_per_day`).
   **On the free tier no local monetary budget is enforced**: the two dollar fields are kept and
   checked for a later switch to `"paid"`, but they never stop a request, a run or a campaign, and
   no price table is needed. Dollar figures are still recorded, labelled as a paid-price
   equivalent (what the same usage would cost if billing were linked to the project): information
   only, never a charge. The tier is this application's setting, not proof of the Google project's
   billing status, and the application never changes billing or falls back to a paid model.
   For billed use set `"tier": "paid"`; then the two dollar limits are enforced (each run reserves
   its worst case until it ends) and any model with a known list price (in
   `app\ai_provider.py`, or given in `prices` as `{"text": {"input": ..., "output": ...}, "image":
   {"input": ..., "text_output": ..., "image_output": ...}}` in USD per million tokens), an
   optional `image_model` and `image_size`, and `max_images_per_run` apply; the amount actually
   billed is in your Google billing account, where you should also set a budget.
2. In Google AI Studio, create an API key. Make it available as the environment variable named by
   `api_key_env` (default `GEMINI_API_KEY`), preferably as a Windows user environment variable
   (Settings → System → About → Advanced system settings → Environment Variables → New under "User
   variables"), or in the project's `.env` file (never in `config\ai.json`, and not in a
   synchronised folder you share). The dashboard also finds a Windows user variable that was set
   after it started. The key is never displayed, logged or copied; Setup shows only whether it is
   set and where it was found.
3. Restart the dashboard. **Setup → AI concept generation** shows the tier, model, limits and
   anything still missing.

**HTML mockups (recommended: `"mockup_renderer": "html"`, as in the example).** Instead of a
structured layout, the model writes each screen as static HTML and CSS (desktop 1280 × 800, mobile
390 × 844), choosing the product and each screen's audience (customers, or the business's staff
for a CRM or operations workspace). The application never runs that markup itself: it removes
anything active or external, then renders it in an **isolated render container** (the capture
image's browser with no network, a read-only file system, no credentials, JavaScript off and only
the listed fonts and pictures served). Set it up once, after the capture image (Reference capture
setup) exists, and check it:

```powershell
Push-Location capture-runtime
docker build -f render.Dockerfile --build-arg BASE=outreach-capture:1 -t outreach-render:1 .
Pop-Location
& .\.venv\Scripts\python.exe -B -m app ai-renderer-status
```

The rendered screens are checked automatically, on what is actually **visible**:

- every item the brief says a screen must show (its `requirements`, plus the product name on both
  screens) is in the visible rendered text; hidden, clipped or off-screen text does not count, and a
  required action must be a visible button;
- no container cuts off text, an amount or a control (a picture frame may crop a picture);
- empty space is measured on visible text, controls, pictures and icons, never on wrappers: a large
  empty band, a large empty area below the content, or a card or sidebar left about a third empty is
  a **visual note** for your review, never a blocker (a sidebar with unused space is normal); content
  pushed out of sight still blocks;
- text size: nothing below 12 px, and most visible text at least 14 px, so a design cannot fit by
  shrinking everything;
- readable in the email: the email shows the desktop screen at about one third of its size, so the
  desktop page heading and key amounts need at least 30 px and the primary action label at least 28 px
  (designers are asked to show less detail rather than smaller text); the phone screen is shown at about
  three quarters of its size and keeps its own limits;
- the business's own website pictures: the same pictures on desktop and phone, never captioned as a
  file, drawing or attachment, and no promotional claim ("state-of-the-art") the website evidence does
  not make. A picture's role decides where it may stand: a *product* (its page names the item) may stand
  beside its price together with that name; a *reference* (equipment, facility, team or work, or an
  unnamed photo) gets its own card captioned as the business's own (for example "Our equipment: heavy
  machining") and never stands with a price or total, so it never reads as the quoted item;
- separate texts on one line with no space between them (for example "Total$4,400.00") are a problem;
- adding pictures to an existing design without another requested change (an *imagery-only* revision:
  `--parent` with `--asset` and no `--change`) keeps that design's names, IDs, line items, amounts and
  totals: a changed or missing amount or ID is a problem;
- the screens use the brief's screen language (`<html lang>`), and record IDs come from the demo-data
  plan when it names any;
- text and button sizes, the phone camera and home-indicator areas, fonts, pictures, blocked
  references, demo-data amounts, IDs and arithmetic, contact details, placeholders and AI attribution.

Content problems and layout problems are listed separately. Before the design's own CSS (which may
override it) a small baseline applies border-box sizing, the page font for form controls, pictures
bounded by their container and, on mobile, the phone's safe areas as `--safe-area-top` /
`--safe-area-bottom`; it never sets overflow or heights. CSS is cleaned by a tokenizer that removes
every `@import` and resource function (`url()` except `url(#id)`) and keeps the rest byte for byte.
Finishing never changes content: a generic pass (standards mode, page clipping removed while the
design's height is kept, scroll areas) and, when it helps without adding a problem, a layout pass
(picture baselines, sections spread apart, text below 12 px and actions below 16 px raised to those
minimums) are applied without a model request and recorded as diffs; the received HTML is kept
unchanged. A space pass follows, also without a model request: stretching the design does not need is
removed from its own CSS (a height or minimum height equal to the screen, an inner minimum height above a
quarter of the screen, a section grown with `flex` to fill the screen, a width equal to the screen), and a
desktop whose content then uses clearly less than the screen is scaled up proportionally (at most 1.3x;
the phone keeps its sizes). Each step is kept only when it adds no problem and reduces the measured empty
space. A design without technical problems but with large empty areas gets **one** refinement request
(the same screenshots and the measured notes: size the existing content up, add nothing); it is kept only
when it has no more problems and fewer notes, and a failed refinement request never costs the valid design.
When problems remain, **one** correction
request is made with the actual rendered screenshots and the list of problems; nothing else is
retried. A revision whose problems remain is kept as **needs attention** with everything it rendered:
request changes, edit the brief, or **Render again (no request)**, for example after starting Docker.
The page states **Technical checks passed — visual review required**, **failed**, **out of date**
(made by older rules: render again) or **unavailable**; **Visual notes** list the spacing measurements,
and selecting a revision that has them needs a tick acknowledging them (stored with the selection); *Technical details* show the version
values, and the selection button appears only when the server allows the selection (otherwise the
reasons are listed). **Render again (no request)** is always available and creates a new revision
checked by the current rules. A run refused before it records a revision (for example by the request
cap) shows its reason and keeps your text. A revision corrected by hand (`ai-repair`) is marked as a
*manual repair*, also when rendered again. Passing the technical checks is not an approval and says
nothing about whether the design is attractive: you judge the pictures and select them yourself (in an
automatic campaign the campaign policy selects; see L).

`ai-renderer-status` names what is missing: Docker not installed, Docker not running, the image not
built, the image outdated (built from an older render worker), or fonts missing or changed (the
fonts in `app\render_assets\fonts\` are pinned in `fonts.json`; a missing family falls back to the
container's fonts and the checks name it).

Each mockup revision also has a **showcase** (laptop and phone, drawn by the application), a tightly
framed **phone detail**, the clean screens and the two email pictures that the composer uses: the
desktop picture is the clean device showcase (desktop and mobile together); the mobile picture is the
phone screen alone, with only a plain blank band at its bottom trimmed (a margin is kept; cards,
sidebars and backgrounds are never cut). The page shows both exactly as wide as they appear inside a
640 px window and on a 340 px phone. **Pictures**
(optional) are added on the page or with `ai-asset-add` and linked to the business; you can search and
page through all of them. Each is *Not used*, *In the screens* (at most three) or *Reference only* (at
most two: shown to the designer, never embedded); the limits are shown and nothing is dropped
silently. Every picture is re-encoded without metadata and keeps its source and terms. A picture
marked **private review only** (the default) that is embedded in the screens keeps the revision out of
selection and email until reuse permission is confirmed. **Write the brief myself** and **Edit the
brief** open a form with every field of the brief (a JSON view keeps fields the form does not show);
saving records a new revision after the same quotation checks, without a model request (or use
`ai-brief`). Optional quality references go in `data\ai-references\` and `visual_references` in
`config\ai.json`; the captured screenshots of the chosen pages are sent as the business's real look
(an unusable screenshot is not sent and is listed on the revision).

**Request cap.** `python -m app ai-request-cap --set 20 --operator "Your name" --note "Why"` caps the
live provider requests of this installation. Every attempt, also a failed one, is counted before it is
sent, in `output\ai-concepts\request-attempts.jsonl`; the count is never reset and raising the cap is
recorded. Replaying saved answers, editing a brief and rendering again need no request, and do not count
towards the daily run and spending limits of `config\ai.json`.

**If Google refuses the free tier.** Google decides free-tier eligibility per Google Cloud project.
A refused project gets `ai_free_tier_unavailable` (HTTP 403 "The Gemini API free tier is not
available for this project"): the key was accepted, the model is not the cause, and a new key in
the same project gets the same answer (see Google's troubleshooting page, "project unavailable").
The application does not ask again until the dashboard restarts, never retries, never switches
model and never changes billing; whether to use another eligible project or the paid tier is your
decision. Rate limits are reported as `ai_rate_limited` (per minute) or `ai_quota_daily` (per day)
with the quota name and Google's suggested wait; nothing waits and retries automatically. The
free-tier limits for your project are shown in Google AI Studio.

**Use:** choose the business, tick the captured pages the proposal relies on (pages marked *partial
evidence* were received but some scripts, fonts or images on them were refused by the capture
policy), describe the solution and click **Generate brief** (or **Write the brief myself**), then
**Generate mockups**. The job shows progress and a **Cancel** button; after a page refresh the
running job is shown again (a run is never submitted twice). Each call is one request: nothing is retried, a
blocked or refused request is never sent to another model, and with a paid-tier image model a refused
picture leaves a plain panel (recorded). Review the brief (observed facts with quotes, proposed
features and fictional demo data are listed separately) and the rendered previews, then type changes
with **Request changes**;
each run is a new revision and earlier ones never change. **Select this revision for email** (your
name as reviewer), then **Create email draft**: the composer opens with the pictures, alt text,
caption and cited quotations; write the email text there, or use **Generate email text (optional)**,
which cites a website quotation for every statement about the business and contains no prices, links
or closing. Edit anything and continue with Steps 11-14. The email is reviewed and
approved like any other; generation never approves or sends anything.

**What is sent to the provider:** the text of the pages you choose (at most 8 pages, long pages
shortened, which the revision records), the captured screenshots of those pages (HTML mockups), the
pictures you chose for the screens, any configured quality references, your solution description and
change requests, the picture description (paid tier with an image model only), and the rendered
mockup pictures for one review or correction pass. Contact details, eligibility,
notes and mailbox data are never sent. Every run is recorded in `output\ai-concepts\` with its
prompts, answers, the models and capabilities used, usage and estimated cost (private; keep it out of
version control).

**What recipients see:** only the pictures with one "Proposed concept · illustrative demo data"
caption and your email. Imports refuse text that attributes the work to AI or names a model or
provider (a proposed product feature that uses AI is fine). On the free tier the mockups contain no
generated imagery. With a paid-tier image model, generated pictures are re-encoded without metadata;
Google adds an invisible SynthID watermark to the pixels of every generated image, which cannot be
removed.

# Part 3: Command reference

This section lists every command of the outreach tool (`python -m app <command>`),
grouped by what it is for, plus the five maintained helper scripts. Most people
only need the **normal path**: the campaign mailer, website capture and the
concept/draft commands. The other families are specialist tools kept for
advanced setups, older installations and offline testing.

## L. Automatic campaigns

Every campaign in the dashboard's **Campaigns** section is an automatic campaign: it runs the whole chain for the
contacts of one CSV upload without a person approving each email or batch. The everyday walk-through is
[Your first email campaign in the dashboard](#your-first-email-campaign-in-the-dashboard); this section is the
reference. Manual mode (the Proposal mockups and Emails pages under Settings → Advanced tools) stays available and
unchanged.

**Preparation mode.** Each automatic campaign uses one of two modes, chosen in its policy and shown on its page
(*Advanced settings*). A campaign created from a CSV upload starts in template email-only mode:

- **Template email only**: every email is prepared from the campaign's activated template and the contact's stored
  record. No AI model, API key, AI budget, provider cooldown, website capture, mockup renderer (Docker), brief,
  mockup or picture is used, so none of those can block it. Steps: checks → template email → email package →
  message → authorization → paced sending → mailbox reading.
- **AI-assisted email and mockups** (optional; *Advanced settings → Switch to AI-assisted mode* while the campaign is
  paused, after setting up [Reference K](#k-ai-concepts-optional) and Docker): website evidence → brief → HTML
  mockups → automatic selection → email text → email package → package pictures → review batch → authorization →
  paced sending → mailbox reading. Policies saved before modes existed use this mode.

Both modes use the same package, final review, authorization, mailer, suppression, reply/opt-out/bounce handling and
records; there is no second mailer.

**Template email only, step by step.**

1. *Campaigns → (campaign) → Email* (a new campaign is created from a CSV upload, see "Local dashboard"). Paste
   or write the **subject** and **body**, optionally add **industry variants** (keywords, for example
   `plumbing, hvac`, matched as whole words of the contact's industry; the first matching variant replaces the
   subject and/or body). The closing, signature, postal address and opt-out line are added automatically and must not
   be in the template. *Preview with real contacts* shows the exact plain text several real contacts would receive,
   which contact fields were used and where they came from, and every contact the text cannot prepare. Nothing is
   saved or sent by a preview. *Save as new version* stores an immutable, numbered version.
2. **Variables** (only these; values are inserted once, as plain text, so a value can never add a variable, markup or
   a header line):

   | Variable | Source |
   |---|---|
   | `{{company}}` | The contact's company, without a trailing legal form such as `Inc.`, `LLC` or `Ltd.` |
   | `{{first_name}}` | First word of the contact name when it reads as a personal name (not an initial, title or role such as *Office* or *Sales*) |
   | `{{industry}}` | The contact's industry as a lower-case phrase; empty when it holds a comma or more than five words |
   | `{{location}}` | *City, State* from the optional CSV columns `city`/`state`; otherwise the US state on a structured `State: <name>` line of the imported notes |
   | `{{opening_line}}` | The optional CSV column `opening_line`: one sentence a person wrote for this contact |
   | `{{business_name}}`, `{{sender_name}}` | Your identity (`config\business.json`) |

   Research notes are never pasted into an email. **Optional phrases:** `[[ in {{location}}]]` is left out when the
   contact has no location; `[[Hi {{first_name}},||Hello {{company}} team,]]` uses the first alternative whose
   variables all have values. A variable outside `[[ ... ]]` (other than company and your own names) is required:
   activation names every contact that lacks it.
3. **Checks before saving and activating:** unknown variables, unbalanced or nested `[[ ]]`, HTML tags, bold markers,
   prices or rates, a claim that something is attached or shown below, the sign-off inside the body and a multi-line
   subject are refused with the reason; a request for a phone call and more than one link are warnings. Sample
   renders with every optional field present and with all of them missing must read cleanly.
4. **Activate** the version (**Save email** on the campaign page saves and activates in one step; *Advanced settings →
   Use this version* activates an earlier one; or `automation-mode`). Activation saves a new
   policy version: that is the campaign-level approval, recorded under the policy's name; no email needs a separate
   approval. It is refused, with the contacts and fields named, when the template cannot prepare an unfinished contact.
   Activating a later version prepares every unsent message of an earlier version again: its send authorization is
   revoked and the message is replaced in its slot (history kept), so an outdated text is never sent.
5. A template problem (for example a changed or invalid stored template) makes the campaign **wait** with the reason;
   no contact is skipped or loses an attempt. A contact that later lacks a required value is skipped as *needs
   template data* (recoverable with `automation-requeue` after you fix the template or the CSV), without an attempt.
   Reserved example/test addresses (`example.com`, `.test`, `.invalid` ...) are stopped at the first check.

**Switching an existing campaign to template email only.** Pause it, save and activate a template version, then
convert the contacts that were prepared in the AI-assisted mode:

```powershell
.\.venv\Scripts\python.exe -m app automation-template CAMPAIGN --save template.json --operator "Your Name"
.\.venv\Scripts\python.exe -m app automation-mode CAMPAIGN --mode template_email --template-version 1 --operator "Your Name"
.\.venv\Scripts\python.exe -m app automation-mode CAMPAIGN --mode template_email --template-version 1 --operator "Your Name" --execute
.\.venv\Scripts\python.exe -m app automation-convert CAMPAIGN --operator "Your Name"
.\.venv\Scripts\python.exe -m app automation-convert CAMPAIGN --operator "Your Name" --execute
```

`automation-template CAMPAIGN --preview [--version N | --save FILE]` shows previews for real contacts.
`automation-mode` without `--execute` only checks; with `--sender FILE` it can also switch to another sender file and
with `--daily-sends N` change the campaign's daily cap (`0` = none) and with `--send-interval SECONDS` the seconds
between its sends (at least 10). `automation-convert` without `--execute` is a
preview. It converts contacts waiting at a step of the other mode and contacts skipped or failed **only** because of
a step the new mode does not have (website evidence, briefs, mockups, the renderer, AI configuration, limits or
availability). It never changes sent, uncertain, replied, opted-out or suppressed contacts, contacts with a send
attempt in any campaign, or contacts that fail a current check (listed with the reason). With `--execute` it backs up
the automation database and the mailer ledger, revokes the send authorization of any unsent message of a converted
contact, and restarts those contacts at the first check; earlier briefs, designs and messages stay on disk as
history. The campaign stays paused; a job queued before the conversion does nothing when it runs. The dashboard's
*Advanced settings → Preview conversion to this mode* on the campaign page does the same.

**The authorization is the campaign policy.** Creating a campaign from an upload and saving its email writes it for
you: the campaign, the sender file of the Signature page, exactly the uploaded contacts, the limits, your name, the
activated template version and the statement *I authorize sending this campaign's email to the N contact(s) uploaded
from FILE, within the campaign limits. Every send check still applies.* (An AI-assisted policy also names what to
propose and the picture font.) Each change saves a new version; earlier versions are kept with their SHA-256. Every automated decision is recorded through the existing
records under the policy's name, for example *Automatic campaign policy spring-dk v1*: the mockup selection (with its
visual notes acknowledged by the policy), the package review, the final message review, the Gmail authorization and
the mailer approval. Nothing is recorded as a person's review; the policy record names who enabled it.

**What still applies to every message** (the same gates as manual sending, checked again at each send):
a valid email address and no do-not-contact decision (no separate assessment per contact: the policy is your
authorization to run the campaign, not the recipients' consent), suppressions, reply/opt-out/bounce holds,
duplicate contact (a contact already contacted in another campaign is skipped; one initial message per contact and
campaign, no follow-ups), campaign targeting, the mailer's daily and window limits, the policy's own daily limit and
pacing (a daily limit of `0` means no additional local daily count cap; pacing and Gmail's own limits still apply), a fresh mailbox view before sending, and no new send while any attempt is unresolved. Cosmetic visual notes
never block; technical check problems do.

**Limits** (per policy): design runs per contact (each run is a design plus at most one automatic correction; a
second run asks for the listed technical problems to be fixed), brief/email runs per contact, sends per 24 hours
(default 20; `0` = no campaign daily cap), seconds between sends (60 for a new email campaign; the built-in policy
default for other policies is 600), seconds between mailbox reads, how many days an automatic authorization stays
usable, how long replies are still read after the last send, and how many contacts are prepared at once (1-3, default
2). A new campaign copies the limits of your most recent email campaign; saved campaigns keep theirs. The campaign
page's **Sending pace** card changes the seconds between sends while the campaign is paused (a new settings version,
nothing else changes), and `automation-mode CAMPAIGN --mode template_email --daily-sends N --send-interval SECONDS
--operator NAME --execute` changes the two sending limits from the command line (without `--execute` it only checks).
The AI request cap and the daily AI limits of `config/ai.json` also apply: when one is reached the campaign shows
*Waiting* and tries again an hour later without using up a contact's attempts. A temporary AI provider problem (HTTP
503 *high demand*, unreachable, a timeout or a rate limit) is never a contact's attempt either: the Readiness row
*AI provider* and the campaign card show the reason and the next try; the briefs, mockups and email texts of every
campaign wait together (30 seconds, doubling up to an hour, or as long as the provider's Retry-After asks) while
captures, packages and pictures continue; the wait survives a restart; and a finished brief or design is reused when
the step runs again, so nothing is requested twice. Saving a new policy version never
resets contacts or repeats finished work; an earlier policy keeps its values.

**Timing in plain words.** The two timers are independent and neither ever delays research, briefs, mockups or email
preparation:

- **Seconds between sends** (send spacing, 10 s or more) controls outbound submissions only: the next message of the
  campaign may go that long after its previous submission. If a message becomes ready later than that, it goes at
  once; no extra interval is added. A refused or failed request does not restart the clock.
- **Seconds between mailbox reads** (mailbox polling, 10 s or more) controls how often replies, opt-outs and bounces
  are checked. One read serves every running campaign on the same mailbox. Every send needs a read no older than
  the mailbox's *read fresh for* value: when a send slot is at most 15 s away and the last read would be too old by
  then, the scheduler reads the mailbox while the pacing wait runs, so the read is not added to the interval (with
  one send per 60 s, messages go 60 s apart). A send reads first itself only when that read did not happen, for
  example right after a Gmail backoff.
- A ready message that the mailer holds (a mailbox event to review, a suppression) is never sent; its contact shows
  the mailer's own reason, and no Gmail read or send is made while only held messages are left.

Other limits always apply on top: the campaign's **sends per 24 hours**; the **mailbox pacing** shared by all
campaigns (sends per pacing window, window length, sends per 24 hours, read freshness), shown and changed under
*Settings → Sending → Change the pacing* (or `mail-pacing`); Gmail's own limits; a **Gmail
backoff** after a temporary error (it waits as long as Gmail's Retry-After asks, otherwise 60 s, doubling, at most an
hour); and authorization expiry. Gmail refusing a submission for rate or authorization reasons pauses the mailer
until you resume it. Changing the mailbox pacing is recorded with your name and reason; messages approved under the
earlier values are approved again (automatic campaigns re-authorize them under their policy). The closest possible
spacing is the stricter of the campaign spacing and the mailbox window (window seconds divided by sends per window);
for 10-second sends set, for example, 6 sends per 60-second window. A ready message's card shows its next send time
and which of these limits it waits for.

**Concurrency.** Up to *contacts prepared at once* contacts move through the steps at the same time; each step runs in
the lane of the resource it uses (one website capture, one AI request, one ledger write, one picture rendering and one
Gmail request at a time), so a capture or a Gmail read never waits for an AI request. A finished step starts the next
one at once; the scheduler also checks every few seconds.

**The business's own pictures.** After the website capture, a few pictures from the captured pages (product,
equipment, project or venue photos on the business's own site or its image host) are read through the same isolated
capture network rules (robots.txt and crawl-delay respected, no logins, forms or consent clicks), re-encoded, and
given to the designer with the page's own words for them. A picture appears with a name only when the page names it;
nothing is invented next to it (prices, stock, specifications); desktop and phone show the same pictures. The final
email embeds the finished mockup pictures, so recipients never load the website's images. Logos, icons, badges,
tracking pixels and consent graphics are never used. When a site offers no suitable picture (or asks crawlers to
wait longer than a run allows), the mockups use typography and layout only; the contact is never skipped for that.

**Outcomes per contact**: *waiting*, *working*, *ready to send*, *sent* (accepted by the Gmail API, which is not
proof of inbox delivery), *skipped* (with the reason, for example unresolved technical problems after the configured
design runs, *needs evidence* (no usable website page and too little in the contact record), a do-not-contact
decision, an invalid address, suppressed or already contacted), *failed* (a local step failed three times), *stopped*
(a reply, opt-out or bounce arrived before sending) and *send outcome uncertain*. After sending, *replied* and *opted
out* are shown per contact; an opt-out becomes a permanent suppression. Other contacts continue in every case. When
the isolated capture browser itself is unavailable (Docker stopped, or its daily capture check expired), the campaign
shows *Waiting* instead of skipping contacts: run the capture check under Settings → Advanced tools → Full setup check and it continues. When the isolated **mockup renderer** (the Docker engine or the `outreach-render:1` image) is unavailable, the Readiness row says which it is (engine unreachable, with the Docker context and endpoint the application uses; image missing or outdated; a failing render) and the mockup steps of every campaign wait with a bounded retry (one minute, doubling to fifteen) instead of using design attempts or skipping contacts; readiness is checked before a design is requested, and a design that arrived while Docker disappeared is kept in its revision and rendered later without a new model request. When a local AI limit refuses a run (on tier `"paid"` the estimated daily cost `limits.max_cost_usd_per_day`; on every tier the daily run count `limits.max_runs_per_day` and the request cap), the campaign waits and shows the limiting field, the unrounded accounting and the next time a run is allowed; no attempt is used. On the free tier the Readiness row reads *Free tier — no local monetary budget enforced*, shows local daily runs as unlimited when `max_runs_per_day` is `0`, and lists the request cap and provider waits separately; dollar figures there are a paid-price equivalent for information, never money owed. Every AI error carries a fixed code and is classified the same way whether it was raised, returned or wrapped: configuration or credentials block the campaign (a corrected `config\ai.json` ends that wait within a minute; a refusal by the provider, such as an unknown model, waits its full 15 minutes because only another request can tell), local limits and locks wait, a temporary provider failure or the provider's own quota is a shared cooldown that honours Retry-After (even beyond an hour; a daily quota without reset information waits an hour at once), and only invalid generated content, evidence problems or unknown errors use an attempt. When the same unrecognised failure hits two different contacts in a row at one step, the campaign waits 15 minutes instead of using more attempts, so one shared fault never skips the whole list. An unavailable email-picture renderer is an infrastructure wait too. If the dashboard stops answering, pages say so (*The dashboard server did not answer*, with how to restart it and sign in again) instead of the browser's bare *Failed to fetch*; a change is never repeated automatically. `ai-renderer-status --smoke` renders one synthetic page through the same isolated path.

**Prospects without a usable website page.** Each contact's website standing is recorded and shown: the business's
own pages were read; the address led to another site (a parent, affiliate or unrelated site, whose pages are not
treated as this business's); a placeholder or parked page; inaccessible now (blocked, timed out, consent wall, refused
or no received page, which is never proof that no website exists); not captured yet; or no address recorded (also
never proof). When no page of the business's own website is usable, the proposal is written from the **imported
contact record**, clearly labelled as such everywhere (the brief, the package's saved evidence and its limitations):
the business name, industry, country, the published source URL (recorded, never visited) and the research notes of
the contact CSV, which must give the industry and at least 40 characters of notes. Quotations are checked against that
record exactly as against a page; the mockups show the business name as plain text (no logo, brand colours, customers,
testimonials or figures are invented); every record is illustrative demo data; and the email never refers to a website
it did not read. Nothing is inferred from the email address. With too little in the record the contact is skipped as
*needs evidence* with the specific missing fields; add them to the CSV, import it again and requeue it.

**When a campaign finishes**, it says which case applies: *Finished without sending* (every contact was skipped or
stopped before a message was sent; each contact shows its reason) or *Finished: N message(s) sent* (after the reply
monitoring period that follows the last send).

**Skipped contacts and recovery.** The campaign card lists every skipped contact with its recorded reason and its kind:
a demonstration or invalid contact (reserved example/test domain), a website that gave no usable page while the
contact record says enough (recoverable: the proposal is then written from the record), a contact that *needs
evidence* (recoverable after a re-import with the industry and research notes), a temporary infrastructure problem
(the capture browser or the mockup renderer was unavailable; a design received meanwhile is rendered again without a new model request), a local AI limit reached while the contact was prepared (daily cost, run count or request cap; recoverable, the campaign now waits instead), a temporary AI provider problem (recoverable; a finished brief or design is
kept and reused), a page larger than an earlier capture limit, the earlier eligibility rule (no separate assessment;
no longer required), mockups that kept failing the technical checks, or a genuine stop. While the campaign is not
running, **Requeue them** (or `automation-requeue CAMPAIGN --operator NAME`, first without and then with `--execute`;
`--kind` limits it to chosen kinds) requeues only the recoverable kinds, and only when every check passes now; they
start again at the first check. Contacts with any send attempt, a do-not-contact decision, an opt-out or a hold stay as
they are. The selection, the history and any pause are kept; a finished campaign becomes *stopped*, and nothing runs
until you press **Start**. The result (also of the preview without `--execute`) reports what the requeued contacts
would wait for right now: the mockup renderer, an active renderer or provider wait, the local daily AI limits and
the website capture check.

**Uncertain sends are never retried blindly.** If a submission may have reached Gmail (lost connection, a stopped
dashboard), the campaign first reconciles that attempt from the mailbox's Sent evidence (read only). Proven never
submitted: the message may go once. Found in Sent: it is recorded as sent. Still unknown: sending stays stopped and
the page says so.

**Start, pause, resume.** Press **Start** on the campaign page (the first time **Resume sending and start**: a new
mailer starts paused; your name from Settings is recorded). **Pause** stops new steps at once and stops a waiting send
at its pacing wait, never in the middle of a submission; **Resume** continues. The page refreshes every five seconds
while it is shown: counts, the next send or what it waits for, recent sends, skipped contacts with reasons and the
recipient list.

**Background operation.** The scheduler runs inside the dashboard process: every few seconds it submits the next step
of each running campaign as an ordinary dashboard job (Settings → Advanced tools → Background tasks), one preparation at a time, with request keys that
prevent duplicate jobs. Only one dashboard process per workspace runs: a second start is refused, so there is never a
second scheduler. Progress, pauses and the policy are stored in `output/automation/automation.db`; after a restart a
running campaign continues from its last completed step (an interrupted model step counts as one attempt), a paused one
stays paused, and starting the dashboard never resumes a paused mailer. After the last initial message the campaign
keeps reading the mailbox for replies, opt-outs and bounces for `monitor_days` (policy limit, default 30) and then
shows *completed*. Automatic campaigns send one initial message per contact; there are no follow-ups.

**The launcher** keeps the dashboard running without a terminal or a browser tab. Double-click
`scripts\outreach-control.cmd`: a small window with **Start**, **Stop**, **Open dashboard** and a live status line
opens; closing it leaves the dashboard running. **Start** runs the dashboard hidden with sending unlocked;
**Stop** asks it to stop gracefully (a waiting send stops at its pacing wait, never in the middle of a submission; a
running step finishes first). From a PowerShell prompt the same actions are
`scripts\outreach-control.cmd -Action Start` (or `Stop`, `Status`, `Open`), and
`-Action EnableAutostart` starts it at every Windows sign-in (`DisableAutostart` removes that). The private sign-in
link and the process record are kept in `%LOCALAPPDATA%\outreach-system\instances\`, outside the project folder.
The launcher finds the project from its own location, so it works from Explorer, a shortcut, the Startup folder
or any console folder, also when paths contain spaces. The dashboard writes its own output to `dashboard.log` and
`dashboard-error.log` in that instance folder; if **Start** fails, the window shows the reason and the log location
(one status line, no error dialog). Without the `.venv` of the setup steps above the window says so.
**The computer must stay switched on, awake and online** while a campaign runs (set Windows *Power & sleep* to never
sleep when plugged in); nothing runs in the cloud, and a sleeping computer simply resumes the schedule when it wakes.

**Persistent Gmail access (no hourly sign-in).** A normal Gmail sign-in lasts about an hour. For unattended
campaigns, connect persistent access once: **Settings → Gmail connection → Connect Gmail**
(the same Google consent screen; allow reading and sending). Google then grants offline access: the refresh
credential is stored in **Windows Credential Manager** for your Windows account (never in a file, the project
folder, a synchronised cloud folder, a log or the dashboard), and the dashboard renews the hour-long access token automatically before
it expires. Renewal is separate from sending: Gmail work starts only with at least ten minutes of token validity
left, and nothing is ever re-sent because of a renewal. A temporary network or Google problem is retried
automatically (30 s, doubling, at most every 15 minutes); a revoked or expired grant shows *Reconnect required* and a
**Reconnect Gmail** button, and the campaign waits (it is not paused). Renewal never lifts a pause. **Disconnect**
removes the stored credential; you can also remove the app's access at myaccount.google.com/permissions. The
short-lived sign-in keeps working for manual sending. The Gemini API key is unrelated and unchanged.

One-time Google check for persistent access: in Google Cloud Console → *Google Auth Platform → Audience* for the OAuth
client in `client_secret.json`, the publishing status decides how long the grant lasts. While the app is in
**Testing**, Google expires refresh tokens after **7 days** (the page then shows *Reconnect required*); for lasting
unattended access set it to **In production** (an internal or personal-use app with the restricted Gmail scopes may
need Google verification for other users; for your own account Google shows an "unverified app" notice you can
accept). Changing this is your decision in your Google account.

**Sending needs**: the dashboard started with sending unlocked (the launcher does this; manually:
`--enable-sending`), and Gmail access (persistent, or a current short-lived sign-in).

**Try it on synthetic data first**: `.\.venv\Scripts\python.exe scripts\dashboard_demo.py --folder C:\Temp\auto-demo --automation`
(or with the launcher: `scripts\outreach-control.cmd -DemoFolder C:\Temp\auto-demo`) starts a separate demo dashboard:
synthetic contacts, recorded model answers, the isolated renderer and a mocked Gmail mailbox that answers the sent
proposals; no provider request, nothing leaves the computer. Delete the folder afterwards.

**One-time setup:**

1. Steps 1–4, `mail-init` (Step 6) and the Google OAuth client (Step 7). For the AI-assisted mode also AI
   generation ([Reference K](#k-ai-concepts-optional)) and Docker for the capture browser and renderer.
2. Start the dashboard (double-click `scripts\outreach-control.cmd`, **Start**, then **Open dashboard**).
3. **Signature**: postal address and opt-out sentence (D2). **Settings**: your name, then **Gmail connection →
   Connect Gmail**, complete Google's consent; the row shows the persistent connection.
4. **CSV uploads → Create campaign**, write the email, **Save email**, **Start** (D4–D6).
5. Optional: `scripts\outreach-control.cmd -Action EnableAutostart`.

**Daily**: nothing is required. Keep the computer on and online; open the launcher (or the dashboard page) to check the
status, counts and activity; **Pause** a campaign at any time. Act only when the page asks (for example *Reconnect
required*).

## At a glance

| Family | Commands | What it is for | Normal users need it? |
|---|---|---|---|
| Setup & working database | `config-show`, `init-db`, `status`, `import-csv`, `run-dry`, `report`, `suppress`, `record-eligibility` | Your configuration check; the general contacts database: import, overview, stops, eligibility | Partly: `config-show`, `suppress`, `record-eligibility` (normal); the rest optional |
| Campaign scope | `campaign-create`, `recipient-geography`, `owner-test-review` | Register a campaign and its countries; correct a contact's country | `campaign-create`: **yes** |
| Website evidence capture | `capture-doctor`, `queue-captures`, `run-captures`, `capture-report` + 2 scripts | Save text and screenshots from a business's public website | **Yes (normal path)** |
| Concept packages & mockups | `concept-preview`, `concept-status`, `concept-review`, `concept-raster` | Check packages, make PNG mockups, record content reviews | **Yes (normal path)** |
| Email drafts & addressed messages | `email-import-draft`, `email-readiness`, `email-materialize`, `email-draft-status`, `email-final-view`, `email-final-review`, `email-revise`, `email-draft-export` | Step-by-step version of what `mail-approve` does automatically | Advanced (inspection / manual path) |
| Campaign mailer | `mail-init` … `mail-suppress` (14 commands, with `mail-pacing`) + 2 scripts | Import, preview, approve, send in paced batches, track replies, mailbox pacing | **Yes (normal path)** |
| AI concepts | `ai-concept`, `ai-brief`, `ai-repair`, `ai-asset-add`, `ai-renderer-status`, `ai-request-cap` | The dashboard's Proposal mockups workflow from the command line | Optional |
| Local dashboard | `dashboard`, `automation-requeue`, `automation-attempts` + 1 script | The everyday workflow (contacts, captures, concepts, emails, approval, sending, replies) in your browser on this computer; requeuing recoverable skipped contacts | Optional |
| Controlled Gmail test | `gmail-*` (7 commands) | A separate, single owned-inbox test integration | Specialist |
| Simulated delivery | `sim-*` (8 commands) | A disposable sandbox that pretends to send | Specialist (testing) |
| One-contact pilot | `pilot-*` (21 commands) | The older one-message-at-a-time Gmail pilot | Specialist (older installations) |
| Mailbox read / recovery / coverage | `mailbox-*` (13 commands) | Bounded mailbox reads and offline evidence review for the pilot | Specialist |
| Adoption & enrollment | `adoption-*`, `enrollment-*` (5 commands) | Bring an older database's history into disposable copies | Specialist |

## Read this first

**How to run commands.** Open PowerShell 7 in the project folder and set:

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m app --help              # list all commands
& $py -m app mail-send --help    # exact options of one command
```

Every command prints JSON (or a short error) and exits with a nonzero code when
it stops. Check `$LASTEXITCODE` after each one. For long commands, build an
argument array instead of using line continuations:

```powershell
$cmd = @('-m', 'app', 'mail-status', '--campaign', '<campaign>')
& $py @cmd
```

**Your business identity.** Anything that renders, imports or sends email,
captures websites or checks the mailbox reads `config\business.json` (business
name, website, sender name, sender email, phone, sign-off). Copy
`config\business.example.json` and fill it in first. The sender address used
everywhere (From, Message-IDs, the capture browser's contact) comes from this
file; a missing or placeholder file stops those commands. The environment
variable `OUTREACH_BUSINESS_CONFIG` can point to a different file.

**`SEND_MODE` must stay `dry-run`.** Never set it to anything else. Most
commands refuse to start otherwise. Real Gmail access happens only in the few
commands listed below, and only when you pass their explicit execute flag plus a
token file.

**Which database a command uses.**

| Commands | Database |
|---|---|
| `mail-*` | `output\mailer\mail.db` (the "ledger"). `--database` can only point to a file with that name inside an `output\mailer\` folder; normally leave it out. |
| `campaign-create`, `recipient-geography` | The existing SQLite file given with `--database` (normally `output\mailer\mail.db`). Never creates or migrates one. |
| `init-db`, `status`, `import-csv`, `run-dry`, `report`, `suppress`, `record-eligibility`, `capture-doctor`, `queue-captures`, `run-captures`, `capture-report` | The `DATABASE_URL` setting (default `sqlite:///data/outreach.db`; relative paths are resolved from the project folder). |
| `concept-preview`, `email-import-draft` | `DATABASE_URL`, opened **read-only**; the file must already exist. |
| `email-readiness`, `email-materialize`, `email-draft-status`, `email-final-view`, `email-final-review`, `email-revise`, `email-draft-export` | `DATABASE_URL`; must be an existing local SQLite file. |
| `concept-status`, `concept-review`, `concept-raster` | No database; files under `output\concepts\`, `output\concept-reviews\`, `output\concept-rasters\`. |
| `sim-*` | A new sandbox `output\simulations\<id>\simulation.db` (`--database`). |
| `gmail-*`, `owner-test-review` | A dedicated `output\gmail-integrations\<id>\integration.db` (`--database`). |
| `pilot-*` | A pilot context `output\pilots\<id>\operation.db` (`--database`). |
| `mailbox-*` | A read/recovery runtime `output\reconciliations\<id>\pass-N\runtime.db` (`--runtime`) or an enrollment workspace (`--workspace`). |
| `adoption-*`, `enrollment-*` | Files you name, plus new folders under `output\`. |

**Using the general commands with the mailer.** Website capture,
`record-eligibility` and `suppress` must work on the same contacts as the mailer.
Point them at the ledger for the session:

```powershell
$env:DATABASE_URL = 'sqlite:///output/mailer/mail.db'
```

You can also put `DATABASE_URL=...` in a `.env` file in the project folder.

**Commands that contact anything outside your computer.**

| Command | What it contacts |
|---|---|
| `mail-send --execute` | **SENDS EMAIL** through Gmail (reads the mailbox first when needed) |
| `pilot-run --execute-once` | Reads Gmail, then **SENDS at most one email** |
| `pilot-finalize --execute-once`, `pilot-send-once --execute-once` | **SENDS one email** through Gmail |
| `mail-poll --execute`, `mail-reconcile --execute` | Reads Gmail (never sends) |
| `mailbox-read-run --execute-read-only`, `pilot-read-run --execute-read-only` | Reads Gmail (read-only) |
| `run-captures` | Visits public websites from an isolated Docker browser |
| `capture-doctor` | Runs Docker locally (no websites) |
| `scripts\capture-websites.ps1` | Visits public websites (runs the capture commands) |
| `scripts\verify-capture.ps1` | Downloads the browser image from Docker's registry; runs tests locally |
| `scripts\gmail_readonly_oauth.py` | Google sign-in and consent in your browser (no Gmail API call) |

Every other command works only on local files.

---

## 1. Setup & working database

### `config-show`
Checks your personalization settings and shows what every email will use: business identity, the exact ending, the countries in use and (optionally) one sender configuration file.
- **Changes:** none · **Contacts:** none · **Needs first:** `config\business.json` (Step 4).
- **Syntax:** `python -m app config-show [--sender FILE]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--sender` | no | A sender configuration such as `config\sender.json` to validate as well. Shows `valid`, the `issues` found, From, Reply-To, footer, image mode and the banner picture's size (or `null` without a banner). |

```powershell
& $py -m app config-show --sender config\sender.json
```

- Exit code 1 when `config\business.json` is missing or invalid; the message names the field. Sender problems are listed under `sender.issues` instead. The database is shown only by type (`sqlite`), never with credentials.

### `init-db`
Creates or upgrades the general database named by `DATABASE_URL` to the current structure.
- **Changes:** writes database (makes a SQLite backup first; the backup path is printed as `sqlite_backup`) · **Contacts:** none · **Needs first:** nothing.
- **Syntax:** `python -m app init-db`
- Options: none.
- Not needed for the mailer: `mail-init` creates and prepares `output\mailer\mail.db` itself. Do not run `init-db` against sandbox, pilot or Gmail-test databases.

### `status`
Shows counts of contacts, imports, suppressions, prepared messages, send attempts and background jobs.
- **Changes:** none · **Contacts:** none · **Needs first:** an initialized `DATABASE_URL` database.
- **Syntax:** `python -m app status`
- Options: none.
- For the mailer, use `mail-status` instead.

### `import-csv`
Imports contacts from a UTF-8 CSV file into the `DATABASE_URL` database.
- **Changes:** writes database (contacts, import record, an empty contact record `unknown` for new contacts (no assessment is needed), an offline preview job per contact) · **Contacts:** none · **Needs first:** `init-db`.
- **Syntax:** `python -m app import-csv PATH [--mapping FILE] [--delimiter CHAR]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `PATH` | yes | The CSV file, e.g. `input\contacts.csv`. |
| `--mapping` | no | JSON file mapping your column names to the expected ones (see `examples\column_mapping.json`). |
| `--delimiter` | no | One character (`,`). |

- Expected header: `company,contact_name,email,website,country,timezone,industry,source_url,notes,phone`, optionally `suggested_packages,mockup_type` (`company` and `email` required; see `examples\contacts.example.csv`). A bad row is reported and skipped; other rows still import. A country is never guessed.
- For the mailer, use `mail-import` instead.

### `run-dry`
Processes the queued offline "profile preview" jobs created by imports and records, per contact, what would block an email.
- **Changes:** writes database (job results only) · **Contacts:** none (no websites, no AI, no email) · **Needs first:** imported contacts; business identity configured.
- **Syntax:** `python -m app run-dry [--limit N] [--campaign NAME]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--limit` | no | Jobs to process, 1–10000 (20). |
| `--campaign` | no | Use this registered campaign's countries; otherwise `ACTIVE_COUNTRIES` (default `US`). |

- Output reports `processed` and `emails_sent: 0`. This is an inspection aid, not part of sending.

### `report`
Writes a private HTML page listing imported contacts, their eligibility and possible duplicates.
- **Changes:** writes a file · **Contacts:** none · **Needs first:** imported contacts.
- **Syntax:** `python -m app report [--output FILE] [--campaign NAME]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--output` | no | Page to write (`output\import-review.html`). |
| `--campaign` | no | Use this registered campaign's countries; otherwise `ACTIVE_COUNTRIES`. |

- The page contains contact data. Keep it private.

### `suppress`
Permanently stops all email to one address or one whole organization domain.
- **Changes:** writes database (suppression record; unsent drafts for matching contacts become `held`) · **Contacts:** none · **Needs first:** an initialized database (`DATABASE_URL`; set it to the ledger when using the mailer).
- **Syntax:** `python -m app suppress TARGET --reason TEXT [--scope email|domain]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `TARGET` | yes | An email address, or a domain with `--scope domain`. |
| `--reason` | yes | Why (recorded). |
| `--scope` | no | `email` or `domain` (`email`). |

```powershell
$env:DATABASE_URL = 'sqlite:///output/mailer/mail.db'
& $py -m app suppress 'person@client.example' --reason 'Asked not to be contacted'
```

- Suppressions survive re-imports, eligibility changes and new campaigns. There is no command to remove one.

### `record-eligibility`
Records an optional decision about one contact: do not contact (`held`), or real permission you hold (`eligible`). Neither is needed to contact a valid address in a campaign you authorize.
- **Changes:** writes database (the contact's record) · **Contacts:** none · **Needs first:** the contact is imported (`DATABASE_URL`; set it to the ledger when using the mailer).
- **Syntax:** `python -m app record-eligibility EMAIL --decision eligible|held --reason TEXT --evidence TEXT --reviewer NAME`

| Option | Req. | Meaning (default) |
|---|---|---|
| `EMAIL` | yes | The contact's address. |
| `--decision` | yes | `held` (do not contact: every campaign skips it) or `eligible` (permission recorded). |
| `--reason` | yes | Why. |
| `--evidence` | yes | Where the request, consent or permission is recorded. |
| `--reviewer` | yes | Your name. |

```powershell
$elig = @('-m', 'app', 'record-eligibility', 'person@client.example', '--decision', 'held',
          '--reason', '<why this contact must not be emailed>', '--evidence', '<where the request is recorded>', '--reviewer', '<your name>')
& $py @elig
```

- A re-import never erases either decision. A public address alone is never recorded as consent. Recording never sends anything.

---

## 2. Campaign scope

### `campaign-create`
Registers a campaign: its name, purpose, target countries, reviewer and your description of whom it targets.
- **Changes:** writes database (permanent campaign record) · **Contacts:** none · **Needs first:** an existing, already set-up SQLite database (normally the ledger from `mail-init`).
- **Syntax:** `python -m app campaign-create --config FILE --database DB`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--config` | yes | JSON with `campaign`, `target_countries` (two-letter codes, e.g. `["US"]`), `reviewer`, `evidence`, optionally `purpose` (`commercial` default; also `owner_test`, `requested_test`). See `config\campaign.example.json`. |
| `--database` | yes | Existing SQLite file, e.g. `output\mailer\mail.db`. |

```powershell
& $py -m app campaign-create --config config\campaigns\<campaign>.json --database output\mailer\mail.db
```

- A campaign cannot be changed later; registering the identical record again is harmless. Use a new name for different settings. Countries are not permission to email anyone.
- The mailer sends `commercial` campaigns and `requested_test` campaigns. A `requested_test` campaign also needs `recipient`: the one address that asked for the email ([Reference J](#j-a-requested-test-email)). `owner_test` campaigns belong to the specialist `gmail-*` integration.

### `recipient-geography`
Records your assessment of which country a contact is in (or that it is unknown), without changing the imported data.
- **Changes:** writes database (append-only geography record) · **Contacts:** none · **Needs first:** the contact is imported in that database.
- **Syntax:** `python -m app recipient-geography --review FILE --database DB`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--review` | yes | JSON with `recipient`, `country` (two-letter code, or `""` for unknown), `reviewer`, `evidence`, optional `previous_id` (required when correcting an earlier assessment). |
| `--database` | yes | Existing SQLite file, e.g. `output\mailer\mail.db`. |

- The latest assessment overrides the imported country for targeting checks. A missing country blocks commercial messages.

### `owner-test-review`
Records (or revokes) your permission to send a reviewed, noncommercial test message to an inbox you own, inside a controlled Gmail test integration.
- **Changes:** writes database · **Contacts:** none · **Needs first:** a `gmail-init` integration with an `owner_test` campaign; an approved package.
- **Syntax:** `python -m app owner-test-review --review FILE --database DB`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--review` | yes | JSON with `campaign`, `recipient`, `package_id`, `package_manifest_sha256`, `sender_config`, `reviewer`, `ownership_evidence`, `noncommercial: true`, optional `decision` (`authorized`/`revoked`) and `previous_id`. |
| `--database` | yes | `output\gmail-integrations\<id>\integration.db` only. |

- Specialist. Grants no sending by itself and never makes a contact commercially eligible.

---

## 3. Website evidence capture

Capture opens each selected business's public website in a locked-down browser
inside Docker and saves screenshots, visible text and a manifest under
`output\captures\<capture-id>\`. You quote that text in your drafts. Each run
handles 1–3 businesses. Requirements: Docker Desktop with Linux containers, the
image `outreach-capture:1` (built by `scripts\verify-capture.ps1`), a passed
`capture-doctor --verify` in the last 24 hours, and a configured business
identity. Point `DATABASE_URL` at the database that holds the contacts (the
ledger, for the mailer).

### `capture-doctor`
Checks the capture browser image; with `--verify`, proves it works in isolation against built-in test pages.
- **Changes:** with `--verify`, writes `data\capture-readiness.json` (an earlier proof is archived) · **Contacts:** runs Docker locally; visits no website · **Needs first:** Docker Desktop running; image `outreach-capture:1`.
- **Syntax:** `python -m app capture-doctor [--verify]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--verify` / `--no-verify` | no | Run the full isolated check (`--no-verify`: only show the image identity). |

- A passed check is valid for 24 hours and only for the same image. `run-captures` refuses to start without it.

### `queue-captures`
Selects 1–3 imported businesses from a small CSV and queues their websites for capture.
- **Changes:** writes database (capture jobs) · **Contacts:** none · **Needs first:** contacts imported; campaign registered (if `--campaign` is used).
- **Syntax:** `python -m app queue-captures --pilot-csv FILE [--limit 1-3] [--refresh] [--company NAME] [--campaign NAME] [--page URL]...`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--pilot-csv` | yes | CSV with the header and 1–3 rows copied unchanged from your contacts file (e.g. `input\capture-1.csv`). |
| `--limit` | no | How many businesses to select, 1–3 (3). Must equal the number of usable businesses in the CSV. |
| `--refresh` / `--no-refresh` | no | Queue a new capture even if one already exists (`--no-refresh`). |
| `--company` | no | Queue only this one company (exact name). The CSV must then contain three usable businesses. |
| `--campaign` | no | Use this registered campaign's countries; otherwise `ACTIVE_COUNTRIES`. |
| `--page` | no | A page of the `--company` business's own website to capture instead of the homepage and link discovery. Repeatable, at most 3. Needs `--company`. |

- Rows must match the imported contacts exactly (company, website, country). Rows outside the target countries, and example/reserved or invalid domains, are skipped. If fewer than `--limit` businesses remain, the command stops.
- With `--page`, only that one business is queued (the CSV needs only its row), and only the named pages are captured. Pages must be on the same website as the contact's `website`.

### `run-captures`
Runs the queued captures for the businesses in the same CSV, one isolated browser session per business.
- **Changes:** writes database and files (`output\captures\<capture-id>\`: screenshots, text, manifest) · **Contacts:** **visits public websites** (via Docker) · **Needs first:** `queue-captures` with the same CSV; `capture-doctor --verify` within 24 hours; business identity configured.
- **Syntax:** `python -m app run-captures --pilot-csv FILE [--limit 1-3] [--company NAME] [--campaign NAME] [--page URL]...`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--pilot-csv` | yes | The same CSV given to `queue-captures`. |
| `--limit` | no | Captures in this run, 1–3 (3). Use the same value as for `queue-captures`. |
| `--company` | no | Capture only this one company. |
| `--campaign` | no | Same campaign as used for queueing. |
| `--page` | no | The same `--page` values as used for queueing; runs only that business's explicit-page request. A run without `--page` never runs explicit-page requests. |

```powershell
$env:DATABASE_URL = 'sqlite:///output/mailer/mail.db'
$capture = @('--pilot-csv', 'input\capture-1.csv', '--limit', '2', '--campaign', '<campaign>')
$queue = @('-m', 'app', 'queue-captures') + $capture
$run = @('-m', 'app', 'run-captures') + $capture
& $py -m app capture-doctor --verify
& $py @queue
& $py @run
& $py -m app capture-report
```

- Blocked, timed-out or failed captures are reported as such, not as successes. Each job gets one attempt per run.
- With `--company` (and no `--page`), the CSV must contain three usable businesses (the company is chosen among them).
- Explicit pages: see Step 9, "Choosing the pages yourself".

### `capture-report`
Writes a private HTML page of all captured evidence, including explicit capture failures.
- **Changes:** writes a file · **Contacts:** none · **Needs first:** at least one capture.
- **Syntax:** `python -m app capture-report [--output FILE]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--output` | no | Page to write (`output\capture-review.html`). |

- Use it to copy exact quotations and evidence IDs for your drafts.

### Script: `scripts\verify-capture.ps1`
Builds the capture browser image and proves it works, without capturing any real website.
- **Changes:** builds Docker image `outreach-capture:1`; writes logs under `output\browser-verification-<id>\` and test files under `output\ct-<id>\`; writes `data\capture-readiness.json` · **Contacts:** downloads the base browser image and one package from public registries; runs Docker and the full test suite locally · **Needs first:** Docker Desktop (default context, Linux engine); `.venv` installed; `TEST_DATABASE_URL` not set.
- **Syntax:** `& .\scripts\verify-capture.ps1` (no parameters)
- Runs one redirect test, then the whole test suite with the browser enabled, then `capture-doctor --verify`. Stops at the first failure. Expect it to take a while.

### Script: `scripts\capture-websites.ps1`
Runs one complete capture pass (check, queue, run, report, status) for 1–3 businesses, with a transcript log.
- **Changes:** as `queue-captures` + `run-captures` + `capture-report`; log in `output\capture-run-<id>\transcript.txt` · **Contacts:** **visits public websites** · **Needs first:** as `run-captures` (Docker, verified image, imported contacts, business identity).
- **Syntax:** `& .\scripts\capture-websites.ps1 -CsvPath FILE -Campaign NAME [-Count 1-3] [-Company NAME]`

| Parameter | Req. | Meaning (default) |
|---|---|---|
| `-CsvPath` | yes | Capture CSV (rows copied from your contacts file). |
| `-Campaign` | yes | Registered campaign name. |
| `-Count` | no | Number of businesses, 1–3 (3). |
| `-Company` | no | Capture only this company. |

- Uses the `DATABASE_URL` of the session; set it to the ledger first when using the mailer. It never sends email.

---

## 4. Concept packages & mockups

A **package** is one prepared email (and optional mockups), stored unchanged
under `output\concepts\<package-id>\` with its own `review.html`. Packages are
normally created by `mail-import-draft` (section 6). A **raster bundle** is the
PNG version of a package's SVG mockups.

### `concept-preview`
Builds a package automatically from a JSON specification that cites captured evidence: desktop and mobile mockup drawings, an email preview and a review page.
- **Changes:** writes files (`output\concepts\<package-id>\`) · **Contacts:** none · **Needs first:** captured evidence in the `DATABASE_URL` database (opened read-only); business identity.
- **Syntax:** `python -m app concept-preview SPEC [--config FILE] [--previous PACKAGE_ID]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `SPEC` | yes | Specification JSON: contact ID and revision, evidence IDs with exact quotations, proposal. Format example: `examples\concept_spec.v2.synthetic.json` (fictional IDs; it will not render against your data). |
| `--config` | no | Subject/body/visual settings, e.g. `examples\preview_config.json` (built-in defaults). |
| `--previous` | no | Package this one replaces (same contact). |

- Exit code 1 when the result is `incomplete` or `failed`; the reason is in the output. The preview has no recipient and can never be sent directly. Most users write drafts and use `mail-import-draft` instead.

### `concept-status`
Verifies a package's files and shows its review history, including the manifest hash needed for reviews.
- **Changes:** none · **Contacts:** none · **Needs first:** a package.
- **Syntax:** `python -m app concept-status PACKAGE_ID`
- Options: only `PACKAGE_ID` (required).

### `concept-review`
Records your content decision on one exact package version.
- **Changes:** writes files (append-only record under `output\concept-reviews\<package-id>\`) · **Contacts:** none · **Needs first:** a package; its manifest hash from `concept-status`.
- **Syntax:** `python -m app concept-review PACKAGE_ID --decision D --reviewer NAME --notes TEXT --manifest-sha256 HASH`

| Option | Req. | Meaning (default) |
|---|---|---|
| `PACKAGE_ID` | yes | The package. |
| `--decision` | yes | `approved`, `changes_requested` or `rejected`. |
| `--reviewer` | yes | Your name. |
| `--notes` | yes | What you checked. |
| `--manifest-sha256` | yes | Exact manifest hash of the reviewed version. |

- Not needed with the mailer: `mail-approve` records the package approval for you. A decision never authorizes sending.

### `concept-raster`
Turns a package's SVG mockups into PNG images (a "raster bundle") that can be sent inline in the email.
- **Changes:** writes files (`output\concept-rasters\<bundle>\`; the package is not changed) · **Contacts:** none · **Needs first:** a package with mockups; the mockup renderer installed (`requirements-raster.lock.txt`); a local font file.
- **Syntax:** `python -m app concept-raster PACKAGE_ID --font-file FONT [--bold-font-file FONT] [--scale 1|2]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `PACKAGE_ID` | yes | Package whose mockups to render. |
| `--font-file` | yes | Regular font file (TTF), e.g. `C:\Windows\Fonts\arial.ttf`. |
| `--bold-font-file` | no | Bold font of the same family. |
| `--scale` | no | 1 or 2 (1). `2` renders at double resolution so pictures stay sharp on high-density screens; the email shows them at the same size. |

```powershell
$r = @('-m', 'app', 'concept-raster', '<package-id>', '--font-file', 'C:\Windows\Fonts\arial.ttf',
       '--bold-font-file', 'C:\Windows\Fonts\arialbd.ttf')
$bundle = (& $py @r) -join "`n" | ConvertFrom-Json
"<package-id>=$($bundle.bundle_id):$($bundle.manifest_sha256)"   # value for mail-render --raster
```

---

## 5. Email drafts & addressed messages (advanced)

These commands turn an approved package into an addressed message step by step
and let you inspect it. **The mailer's `mail-approve` performs the same steps
for you** (package approval, addressed message, final review, approval for
sending). Use this family for inspection or for a manual workflow. All of it
uses the `DATABASE_URL` database (must be an existing local SQLite file) and the
business identity. None of it sends. Message IDs below are "outbox" IDs.

### `email-import-draft`
Imports a hand-written email draft (exact text plus cited evidence) as a new package pending review.
- **Changes:** writes files (new package under `output\concepts\`); no database writes · **Contacts:** none · **Needs first:** contact and evidence in the `DATABASE_URL` database; business identity; signature PNG if configured.
- **Syntax:** `python -m app email-import-draft DRAFT [--previous PACKAGE_ID]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `DRAFT` | yes | Draft JSON (same format as for `mail-import-draft`). |
| `--previous` | no | Package this draft replaces. |

- Mailer users use `mail-import-draft`, which reads the ledger.

### `email-readiness`
Checks, without changing anything, whether an approved package could become an addressed message, and lists what blocks it.
- **Changes:** none · **Contacts:** none · **Needs first:** a package.
- **Syntax:** `python -m app email-readiness PACKAGE_ID [--approval-id ID] [--config FILE] [--campaign NAME] [--step N]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--approval-id` | no | The package review ID (from `concept-status`). |
| `--config` | no | Sender/footer JSON (format: `config\sender.example.json`). |
| `--campaign` | no | Campaign name (`offline-preview`). |
| `--step` | no | Message step, 0 or more (0). |

- Exit code 1 while not ready.

### `email-materialize`
Creates (or reuses) the held, addressed message for an approved package and exports its exact text, HTML and MIME files.
- **Changes:** writes database (held outbox message) and files (`output\email-drafts\<outbox-id>\`) · **Contacts:** none · **Needs first:** package approved with `concept-review`; a valid contact address without a do-not-contact decision; a sender config with real postal address and opt-out text.
- **Syntax:** `python -m app email-materialize PACKAGE_ID --approval-id ID --config FILE [--campaign NAME] [--step N]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--approval-id` | yes | Package review ID. |
| `--config` | yes | Sender/footer JSON. |
| `--campaign` | no | Campaign name (`offline-preview`). |
| `--step` | no | Message step (0). |

- The exported files contain the recipient's address. Keep them private.

### `email-draft-status`
Rechecks a stored message against current approval, contact, suppression, configuration and file integrity.
- **Changes:** none · **Contacts:** none · **Needs first:** a materialized message.
- **Syntax:** `python -m app email-draft-status MESSAGE_ID`

### `email-final-view`
Shows the exact final message (recipient, headers, text, HTML, footer, images) and its review history.
- **Changes:** none · **Contacts:** none · **Needs first:** a materialized message.
- **Syntax:** `python -m app email-final-view MESSAGE_ID [--revision-id ID] [--approval-id ID]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--revision-id` | no | Show an earlier version (current version). |
| `--approval-id` | no | Check whether this final approval is still usable (exit 1 if not). |

- With `DATABASE_URL` set to the ledger, this should also display messages created by `mail-approve` (not verified).

### `email-final-review`
Records your decision on the exact final message version.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `email-final-view` (for the IDs and hashes).
- **Syntax:** `python -m app email-final-review MESSAGE_ID --revision-id ID --message-sha256 H --revision-sha256 H --decision D --reviewer NAME --notes TEXT [--previous-review-id ID]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--revision-id`, `--message-sha256`, `--revision-sha256` | yes | Exact version, copied from `email-final-view`. |
| `--decision` | yes | `approved`, `rejected` or `revoked`. |
| `--reviewer`, `--notes` | yes | Your name and what you checked. |
| `--previous-review-id` | after the first | Latest earlier review ID. |

### `email-revise`
Replaces a never-sent message with content from a newer approved package, keeping the same message slot.
- **Changes:** writes database (new version; old approvals stop counting) · **Contacts:** none · **Needs first:** a newer approved package; the message has never been attempted.
- **Syntax:** `python -m app email-revise MESSAGE_ID --expected-revision-id ID --expected-revision-sha256 H --package-id ID --approval-id ID --config FILE --reviewer NAME --reason TEXT`
- All options are required. The new version needs a fresh `email-final-review`.

### `email-draft-export`
Re-exports the current message version to private files, keeping earlier exports.
- **Changes:** writes files (`output\email-drafts\<outbox-id>\`, revisions in `revisions\<revision-id>\`) · **Contacts:** none · **Needs first:** a materialized message.
- **Syntax:** `python -m app email-draft-export MESSAGE_ID`

---

## 6. Campaign mailer (normal path)

The mailer keeps everything in one ledger, `output\mailer\mail.db`. The flow is:
`mail-init` (once) → `campaign-create` → `mail-import` → capture evidence →
`mail-import-draft` → (`concept-raster` for mockups) → `mail-render` →
`mail-approve` → `mail-send` (dry run) → `mail-poll --execute` →
`mail-resume` → `mail-send --execute` → `mail-pause` → `mail-poll --execute` /
`mail-status`. All `mail-*` commands need the business identity and refuse to
run unless `SEND_MODE` is `dry-run`. `--database` is optional everywhere and only
accepts an `output\mailer\mail.db` file.

### `mail-init`
Creates the mailer ledger with your sending limits; it starts paused.
- **Changes:** writes database and files (`output\mailer\mail.db`, `output\mailer\mail.json`) · **Contacts:** none · **Needs first:** business identity; a limits file.
- **Syntax:** `python -m app mail-init --config FILE`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--config` | yes | Limits JSON, e.g. a copy of `config\mailer.example.json`: `version: 1`, `evidence_kind`, `daily_limit` (1–500), `window_limit` (1–50), `window_seconds` (60–86400), `poll_max_age_seconds` (30–300). |

- Run once per installation; it refuses if a ledger exists. Limits cannot be changed later. `evidence_kind` must be `gmail-controlled-test` for real Gmail; `mocked-api` can never send.
- Do not move or rename the project folder's `output\mailer\` contents. If an older one-contact pilot exists, all its contexts must be closed; their history is carried into the ledger.

### `mail-import`
Imports contacts from a CSV into the ledger (a valid email address is enough to contact them in a campaign you authorize) and, optionally, records your consent statement.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `mail-init`.
- **Syntax:** `python -m app mail-import PATH [--mapping FILE] [--delimiter CHAR] [--consent-attestation TEXT --attested-by NAME] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `PATH` | yes | Contacts CSV, e.g. `input\contacts.csv` (format as `import-csv`). |
| `--mapping` | no | Column-name mapping JSON. |
| `--delimiter` | no | One character (`,`). |
| `--consent-attestation` | no | Optional: your statement of how these contacts gave permission, only if you hold real consent records. Must be used together with `--attested-by`. |
| `--attested-by` | with the above | Your name. |

```powershell
$imp = @('-m', 'app', 'mail-import', 'input\contacts.csv')
& $py @imp
```

- The optional attestation is recorded (as permission, noting it was not independently verified) only for contacts without an earlier record; it never replaces a do-not-contact decision.
- Exit code 1 if any row is invalid (listed under `errors`, for example "Email address is missing." or "Email address has invalid syntax."); valid rows are still imported. Re-importing unchanged rows changes nothing; a changed row creates a new contact version and keeps the contact's recorded decisions.

### `mail-import-draft`
Imports your written email (exact text plus quotations from captured evidence) as a new package pending review.
- **Changes:** writes files (new package under `output\concepts\<package-id>\` with `review.html`); the ledger is only read · **Contacts:** none · **Needs first:** the contact imported and its website captured; business identity; signature PNG if used.
- **Syntax:** `python -m app mail-import-draft DRAFT [--previous PACKAGE_ID] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `DRAFT` | yes | Draft JSON: `version` (1 text only, 2 adds `mockups`), `source_spec` (contact ID/revision, evidence IDs with exact quotations, proposal), `email` (`from`, `subject`, `body_text`), `signature` (`path`, `sha256`). See `examples\draft.example.json`. |
| `--previous` | no | Package this draft replaces; the old one can then no longer be approved. |

- `email.from` must be the sender from `config\business.json`, and `body_text` must end with the configured closing. Print the required ending with `& $py -c "import json; from app.signature import ending; print(json.dumps(ending()))"`.
- Keep the printed `package_id`.

### `mail-render`
Writes one private review page showing each listed email exactly as it will be sent, plus the batch file that approval binds to.
- **Changes:** writes files (`output\mailer\reviews\<campaign>-<time>-<id>\review.html` and `batch.json`); no approval · **Contacts:** none · **Needs first:** registered commercial campaign in the ledger; packages; a sender config.
- **Syntax:** `python -m app mail-render --campaign NAME --sender-config FILE --package ID [--package ID ...] [--raster VALUE ...] [--output DIR] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--campaign` | yes | Registered campaign. |
| `--sender-config` | yes | Sender JSON (copy of `config\sender.example.json`): `from_email` (your configured sender), `reply_to` or `null`, `postal_address`, `opt_out_text`, `image_mode` (`text_only`), optional `signature` (`path`, `sha256`). |
| `--package` | yes (repeatable) | One package per recipient. |
| `--raster` | no (repeatable) | `PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256` from `concept-raster`, to send that package's mockups inline. |
| `--output` | no | Review folder (new timestamped folder). |

```powershell
$render = @('-m', 'app', 'mail-render', '--campaign', '<campaign>', '--sender-config', 'config\sender.json',
            '--package', '<package-id-1>', '--package', '<package-id-2>')
$result = (& $py @render) -join "`n" | ConvertFrom-Json
Start-Process $result.review_html
```

- Each message lists its **blocking issues** (do-not-contact decision, opt-out, already contacted, superseded package, mockups without `--raster`, etc.). A package whose mockups are part of its content is blocked without its `--raster` value.

### `mail-approve`
Records your explicit approval of selected exact messages from a reviewed batch.
- **Changes:** writes database and review records (package approval if needed, the addressed message, final review, send approval) · **Contacts:** none · **Needs first:** `mail-render`; you have read the review page.
- **Syntax:** `python -m app mail-approve --batch FILE --reviewer NAME --statement TEXT (--recipient EMAIL ... | --all) [--expires-days N] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--batch` | yes | `batch.json` printed by `mail-render`. |
| `--reviewer` | yes | Your name. |
| `--statement` | yes | Your approval statement (recorded). |
| `--recipient` | one of | Approve this recipient's message (repeatable). |
| `--all` | one of | Approve every message in the batch. |
| `--expires-days` | no | Approval lifetime, 1–90 days (30). |

- Results per message: `approved` / `already_approved` (done), `changed_since_review` (render and review again), `blocked` (fix the listed issue), `materialized_content_differs`. Exit code 1 if any message was not approved.
- Approval covers the exact text, images and signature. Any change needs a new render and approval.

### `mail-review-event`
Records that one specific mailbox event (shown in `mail-status`) does not concern one recipient, so it no longer blocks them.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `mail-status` shows the event as related to that recipient.
- **Syntax:** `python -m app mail-review-event --event-id ID --recipient EMAIL --reviewer NAME --notes TEXT [--database DB]`
- All options except `--database` are required. It never removes reply holds, opt-outs or bounce holds.

### `mail-pacing`
Shows the mailbox-wide pacing that every campaign on this mailbox shares (and when it next allows a send), or changes it. The same as *Settings → Sending → Change the pacing*.
- **Changes:** with values: writes database (new configuration and a log entry) and `output\mailer\mail.json` (its configuration hash and history) · **Contacts:** none; never sends · **Needs first:** `mail-init`; no pending or unknown send attempt (reconcile first).
- **Syntax:** `python -m app mail-pacing [--daily-limit N] [--window-limit N] [--window-seconds N] [--poll-max-age N] [--operator NAME --reason TEXT] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--daily-limit` | no | Sends per 24 hours across all campaigns (0-500; `0` = no local daily count cap: the pacing window, Gmail's own limits and its refusals still apply). |
| `--window-limit` | no | Sends allowed inside one pacing window (1-50). |
| `--window-seconds` | no | Length of the pacing window in seconds (60-86400). Closest spacing = window / sends per window. |
| `--poll-max-age` | no | Seconds a mailbox read stays fresh enough to send (30-300); an older view is read first. |
| `--operator`, `--reason` | to change | Your name and why; recorded with the change. |

```powershell
& .\.venv\Scripts\python.exe -B -m app mail-pacing --window-limit 6 --window-seconds 60 --operator '<your name>' --reason 'Ten-second spacing'
```

- Without values it only shows the pacing. A change renews send approvals of messages not yet sent (approve them again; automatic campaigns re-authorize under their policy). Gmail's own limits still apply; this never overrides them.

### `mail-status`
Shows the mailer's state: paused or not, global blockers, quota left, mailbox check freshness, per-campaign message states and stops.
- **Changes:** none · **Contacts:** none · **Needs first:** `mail-init`.
- **Syntax:** `python -m app mail-status [--campaign NAME] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--campaign` | no | Show only this campaign (all registered commercial campaigns). |

- Message states include `ready`, `pending_approval`, `approval_expired`, `approval_invalid`, `held`, `suppressed`, `accepted_by_gmail_api`, `failed`, `unknown`.

### `mail-send`
Without `--execute`: shows which approved messages would be sent (dry run). With `--execute`: checks the mailbox if needed and **sends** up to `--limit` approved messages, paced by your limits.
- **Changes:** dry run: none. `--execute`: writes database (attempts, mailbox events, holds) · **Contacts:** dry run: none (no token read). `--execute`: **reads Gmail and SENDS EMAIL** · **Needs first:** approved messages; for `--execute`: `mail-resume`, a current mailer token, a fresh mailbox check (done automatically when possible).
- **Syntax:** `python -m app mail-send --campaign NAME [--limit N] [--execute --token-file FILE --operator NAME] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--campaign` | yes | Campaign to send. |
| `--limit` | no | Maximum messages this run, 1–500 (1). |
| `--execute` | no | Really send. Without it, nothing is contacted or changed. |
| `--token-file` | with `--execute` | Mailer token from `gmail_readonly_oauth.py --authorize-mailer`. |
| `--operator` | with `--execute` | Your name (recorded). |

```powershell
$token = (Get-ChildItem output\credentials -Filter 'mailer-*.json' | Sort-Object Name | Select-Object -Last 1).FullName
& $py -m app mail-resume --operator '<your name>' --notes 'Send run for <campaign>'
try {
    $send = @('-m', 'app', 'mail-send', '--campaign', '<campaign>', '--limit', '5', '--execute',
              '--token-file', $token, '--operator', '<your name>')
    & $py @send
} finally {
    & $py -m app mail-pause --reason 'Send run finished' --operator '<your name>'
}
```

- Stops at the daily limit, at the first refusal, or at the first unclear (`unknown`) outcome. Gmail refusals 401/403/429 pause the mailer. "Accepted" means the Gmail API accepted the message, not Inbox delivery.
- Exit code 1 if the run stopped for any reason other than `nothing_ready` or `daily_limit_reached`.

### `mail-poll`
Reads new mail in the mailbox and records replies (contact hold), opt-outs (permanent suppression) and bounces (delivery hold).
- **Changes:** writes database · **Contacts:** **reads Gmail** (never sends) · **Needs first:** a current mailer token.
- **Syntax:** `python -m app mail-poll --token-file FILE --execute [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--token-file` | yes | Mailer token. |
| `--execute` | yes in practice | Confirms the Gmail read; without it the command refuses. |

- Exit code 1 until the check reports `"coverage": "fresh"`; on the first run of an installation, repeat until it does. Sending stays blocked until coverage is fresh.
- A message that Gmail listed but no longer has when it is read (for example an autosaved draft that was deleted) is listed under `deleted_before_read` in the result and does not stop the poll. Its content is gone, so it is not classified and creates no hold: if you deleted a real reply before the poll ran, hold or suppress that contact yourself (`suppress`).

### `mail-reconcile`
Settles one send attempt with an unclear outcome by looking for it in Gmail's Sent folder.
- **Changes:** writes database · **Contacts:** **reads Gmail** (never resends) · **Needs first:** the attempt ID from `mail-status` (`unresolved_attempts`); a current token.
- **Syntax:** `python -m app mail-reconcile --attempt-id ID --token-file FILE --operator NAME --notes TEXT --execute [--database DB]`
- All options except `--database` are required (without `--execute` it refuses). Outcomes: `accepted` (found once in Sent), `not_submitted` (may be sent again later), or still `unknown` (try again later). While any attempt is unknown, all sending stays blocked. Never resend such a message by hand.

### `mail-pause`
Stops all further sending until `mail-resume`.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `mail-init`.
- **Syntax:** `python -m app mail-pause --reason TEXT --operator NAME [--database DB]`
- Pausing never removes contacts, stops or history. Run it after every send run and after any crash.

### `mail-resume`
Allows later `mail-send --execute` runs again.
- **Changes:** writes database · **Contacts:** none · **Needs first:** the reason for the pause is resolved.
- **Syntax:** `python -m app mail-resume --operator NAME --notes TEXT [--database DB]`
- Every send check still applies after resuming.

### `mail-suppress`
Adds a permanent suppression for one address or a whole organization domain to the mailer ledger.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `mail-init`.
- **Syntax:** `python -m app mail-suppress ADDRESS_OR_DOMAIN --reason TEXT --operator NAME [--scope email|domain] [--database DB]`
- Use it when someone asks by phone or letter not to be contacted. Matching unsent messages are held. Suppressions survive imports, approvals and campaign changes, and no command removes them. (`suppress` does the same for the working database, not the mailer ledger.)

### Script: `scripts\mailer-prepare.ps1`
Runs the local preparation steps in one go: ledger, import with consent statement, campaign, sender config, render and dry run. It never approves, resumes or sends.
- **Changes:** writes files under `output\mailer-inputs\` (`mailer.json`, `campaign-<campaign>.json`, `sender-<campaign>.json`, `<campaign>-latest-batch.txt`, each written once and never overwritten with different content); runs `mail-init` (only if no ledger exists), `mail-import`, `campaign-create`, `mail-render`, `mail-status`, `mail-send` (dry run), and `mail-pause` if the mailer is not paused · **Contacts:** none (never reads credentials) · **Needs first:** business identity; your contacts CSV; a sender config; package IDs.
- **Syntax:** `& .\scripts\mailer-prepare.ps1 @params`

| Parameter | Req. | Meaning (default) |
|---|---|---|
| `-Campaign`, `-TargetCountry`, `-Reviewer`, `-CampaignEvidence` | yes | Campaign registration (countries as an array, e.g. `@('US')`). |
| `-CsvPath` | yes | Contacts CSV. |
| `-ConsentAttestation`, `-AttestedBy` | no | Optional consent statement (both or neither), recorded only for contacts without an earlier record. |
| `-SenderConfigSource` | yes | Your sender JSON; its `from_email` must be the configured sender. |
| `-PackageId` | yes | Package IDs (array). |
| `-Raster` | no | `PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256` values. |
| `-DailyLimit`, `-WindowLimit`, `-WindowSeconds`, `-PollMaxAgeSeconds` | no | Limits (20, 1, 120, 120); must match an existing ledger. |
| `-EvidenceKind` | no | `gmail-controlled-test` or `mocked-api` (`gmail-controlled-test`). |
| `-AllowRowErrors` | no | Continue when some CSV rows are invalid. |
| `-OpenReview` | no | Open the review page when done. |
| `-RepoRoot`, `-Python` | no | Project folder and Python path (auto-detected). |

```powershell
$prepare = @{
    Campaign = '<campaign>'; TargetCountry = @('US'); Reviewer = '<your name>'
    CampaignEvidence = '<who this campaign targets and why>'
    CsvPath = 'input\contacts.csv'
    SenderConfigSource = 'config\sender.json'
    PackageId = @('<package-id-1>', '<package-id-2>')
}
& .\scripts\mailer-prepare.ps1 @prepare
```

- Safe to rerun. A given consent statement is recorded only for contacts without an earlier record. Read `Get-Help .\scripts\mailer-prepare.ps1 -Full` first.

### Script: `scripts\gmail_readonly_oauth.py`
Creates a short-lived Gmail access token after you sign in to Google in your browser.
- **Changes:** writes a token file (`--authorize-mailer`: new `output\credentials\mailer-<UTC time>.json`; `--authorize`: `output\credentials\read-only.json`, refused if it exists) · **Contacts:** Google sign-in/consent and Google's token service; makes no Gmail API call and sends nothing · **Needs first:** the separate OAuth environment `.venv-oauth` (`requirements-oauth.lock.txt`); your Google "Desktop app" OAuth client saved as `config\google-oauth-client.json`, or named by `OUTREACH_OAUTH_CLIENT` (absolute path, read in place); business identity (its sender email is the account to choose).
- **Syntax:** `& .\.venv-oauth\Scripts\python.exe -B .\scripts\gmail_readonly_oauth.py --authorize-mailer` (or `--authorize`). Exactly one argument.

| Argument | Creates | Used by |
|---|---|---|
| `--authorize-mailer` | Read **and send** token, new timestamped file each run | `mail-send --execute`, `mail-poll`, `mail-reconcile` |
| `--authorize` | Read-only token | The bounded `mailbox-read-*` commands |

- Choose the configured sender account and allow every requested permission within five minutes. Tokens last about one hour and are never refreshed; run the helper again for a new one. Earlier token files are never overwritten. Each Gmail command checks that the mailbox really is the configured sender.
- Never paste a token anywhere. Keep token files under `output\`.

---

## 6a. Local dashboard (optional)

**Everyday workflow (three sections).** The sidebar has exactly three sections, plus a small **Settings** control:

1. **CSV uploads**: choose a CSV. The columns are recognized automatically (business name and email are required;
   contact name, industry, city, state, country, website and opening line are used when present); only when the
   business-name or email column is not recognized does it ask which column holds them. A preview shows a few rows and
   counts: contacts to email, contacts already in your records (their details are updated from the file), repeated
   addresses (used once), unusable rows (with the reason in plain words) and contacts that earlier records stop
   (emailed before in any campaign, opted out, suppressed, replied or bounced, marked do not contact, outside your
   countries, example addresses). The counts are a preview; every contact is checked again when it is prepared and
   right before each send. Name the campaign, choose the email text to start from (a copy of an earlier campaign's
   email, or a new one) and press **Create campaign**: the file is imported and the campaign contains **exactly the
   rows of that file**, never other stored contacts. A double click or a repeated request creates one campaign; one
   upload makes at most one campaign.
2. **Campaigns**: the list shows each campaign's status (Draft, Running, Paused, Completed, Needs attention), its
   contacts, preparing, ready, sent and skipped counts, and the next send time or what it waits for. A campaign page
   holds the email (subject, text and optional versions by industry; **Preview with this campaign's contacts**;
   **Save email** stores a new numbered version and puts it in use for the campaign, the campaign-level approval), the
   signature it uses, **Start / Pause / Resume**, recent sends, skipped contacts with their reasons and a collapsible
   list of every recipient and outcome. After Start the existing automatic workflow prepares each email and sends it
   as soon as it is ready and its paced slot comes (it never waits for the whole list); progress survives restarts
   and nothing is sent twice. Changing the email while paused prepares unsent emails again. **More → Delete
   campaign** removes the campaign (below).
3. **Signature**: your name, business name, website, phone (with **Show the phone number in emails**), closing
   words, banner image and its description, postal address, opt-out sentence and reply-to address, with a live
   preview. Saving validates and backs up `config/business.json` as before; a changed footer or banner is a new
   sender file (files are never edited). Pause running campaigns first: unsent prepared emails of every campaign are
   then prepared again with the new signature; emails already sent keep theirs.

**Settings** (the small control at the bottom of the sidebar) holds your name (recorded with campaign actions; asked
once), the Gmail connection with **Connect / Reconnect Gmail**, whether sending is unlocked or paused, the mailbox
pacing, recent problems with what to do, and **Advanced tools**: the full setup check, background tasks (logs),
mailbox events, the optional AI proposal mockups, concepts, manual emails, website evidence, manual sending and the
outbox. They open only when chosen; no page that is not shown loads or refreshes anything.

Replies, opt-outs, bounces, suppressions and uncertain sends are still read and settled in the background; answer
conversations in Gmail itself. There are no follow-up sequences, meeting scheduling or automatic replies.

**Deleting a campaign** (*Campaigns → More → Delete campaign*). The confirmation lists what is removed and what
stays. The campaign is paused first and no new step starts; an email being sent finishes first. While a send of the
campaign has an uncertain outcome, deletion waits: *Check uncertain sends* reads Gmail's Sent folder (never resends).
Removed: the campaign with its email versions, settings and history; prepared emails that were never sent (they can no
longer be sent); contact records nothing else needs; the uploaded CSV; and the packages and review files of the unsent
emails. Kept: every email already sent with its delivery record (emails cannot be unsent, and the address is never
emailed again automatically, even when the same file is uploaded again); opt-outs, suppressions, reply and bounce
holds and recorded decisions; contact records another campaign or a stop record still needs; the campaign name stays
reserved; a log entry with counts only. Deletion is resumed automatically if it is interrupted, and a step that
finishes after the request changes nothing.

The **Advanced tools** run the manual evidence workflow of Steps 8–15 in your browser, with
the same functions and checks as the commands: **import contacts → capture and review website
evidence → create concepts and mockups → compose the email → preview and approve the exact
message → dry run and send → sync and review replies.** On **Manual sending**, each campaign's
**Workflow** tab shows, per contact, the next step and the exact reason when something blocks it. Long operations (imports, captures,
picture rendering, previews, approvals, Gmail sign-in, inbox sync, send runs) run as jobs
with progress, a log, cancellation where it is safe, and what to do next if they fail. It is
optional: every step stays available on the command line.

Pages:

| Page | What you do there | Same as |
|---|---|---|
| CSV uploads | Upload a contact CSV, check the preview counts and create a campaign from exactly those rows | `mail-import`, `campaign-create` |
| Campaigns | Write, preview and save the email; Start, Pause, Resume; progress, recipients and outcomes; delete a campaign | `automation-template`, `automation-mode` |
| Signature | Name, business, website, phone visibility, closing, banner and footer with a live preview | `config\business.json` and the `sender.json` file of Step 6 |
| Settings | Your name, Gmail connection, sending state, mailbox pacing, recent problems, Advanced tools | `mail-pacing` |

Advanced tools (Settings → Advanced tools; optional, not needed for email campaigns):

| Page | What you do there | Same as |
|---|---|---|
| Full setup check | See whether the ledger, identity, sender file, capture runtime, picture renderer and Gmail connection are ready, with the fix for anything missing; check the capture runtime; sign in to Gmail and choose the token to use | `capture-doctor --verify`, `scripts\gmail_readonly_oauth.py --authorize-mailer` |
| Evidence | Capture up to three contacts' websites, automatically or by naming up to three pages; read the observed text and screenshots | `queue-captures` + `run-captures` |
| Concepts & mockups | Generate a template concept from quotations you select in the captured text; upload SVG mockups you drew; preview desktop and mobile; render the email pictures | `concept-preview`, `concept-raster` |
| Emails | Compose an email linked to its quotations, with optional mockups; preview the exact message with its pictures; prepare exact messages as **held** Outbox messages (content review only, no approval to send); approve exact recipients | `mail-import-draft`, `mail-render`, `mail-approve` |
| Outbox | Every stored message with its state; per message the exact headers, HTML and text parts, image hashes, the package and mockup revision it came from, and **Export .eml** (the stored bytes, hash-verified) | `email-draft-status` |
| Manual sending | Register a campaign; follow each contact's workflow; dry run, send, pause, resume, reconcile | `campaign-create`, `mail-status`, `mail-send`, `mail-pause`, `mail-resume`, `mail-reconcile` |
| Mailbox events | Read the mailbox and review related events | `mail-poll`, `mail-review-event` |
| Background tasks | Every preparation, send and mailbox task with its log | — |

The **Concepts** page fills a fixed template with your quotations and wording (no AI); mockups there
are SVG files you draw (see "Mockups" in Part 2). The separate **AI concepts** page generates a
business-specific brief, desktop/mobile mockups and an email draft only when you configure your own provider key
([Reference K](#k-ai-concepts-optional)).

What it does and does not do:

- It listens only on `127.0.0.1` (this computer). Sign in with the private link it prints;
  the link works only while that window runs. The browser never receives token contents,
  and it cannot run commands or open arbitrary files.
- Sending is **locked** unless you start it with `--enable-sending`. Even then the mailer
  stays paused until you resume it, and every send check applies (approval of the exact
  revision, suppressions, holds, a fresh mailbox read, limits, unresolved attempts). A send
  run is bound to the dry-run plan you reviewed and asks you to type the campaign name.
- "Accepted by Gmail API" is shown as such, never as inbox delivery. Counts come only from
  the ledger.
- The campaign list and pages, Manual sending and Outbox show each message's recorded state (approval, stops, attempts) and load in about a
  second; the exact content is verified when you open a campaign or a message, in a dry run, and again before each
  send. A page you return to shows its previous data with the time it was loaded while it refreshes; if the dashboard
  does not answer, the page says so and offers **Retry** instead of loading forever.
- When the dashboard stops, a running or queued job is marked *interrupted* and never
  continues by itself. Check the ledger, then start it again explicitly. A send run that was
  interrupted is settled with **Reconcile** (as `mail-reconcile`) before anything else is sent;
  a send is never retried automatically.
- Sender files are never edited: a change is a new file, so messages already previewed or
  approved keep exactly what you reviewed. An identity edit that changes message wording
  (sign-off, contacts, signature text) asks you to confirm when approved messages are still
  unsent; those messages then stop as unverifiable until you preview and approve them again.
- Uploaded mockups and signature banners are checked with the same rules as the command
  line and stored under new names; existing files are never replaced. Token files are
  chosen by name and expiry; their contents are never shown.
- Its only helper programs are the existing ones: the isolated capture browser, the
  picture renderer and the Gmail sign-in helper. It cannot run other commands.

What stays on the command line, and why:

| Command(s) | Why it is not in the dashboard |
|---|---|
| `mail-init` | Creates the ledger once with sending limits that can never change; the dashboard opens an existing ledger. |
| Installing Python, Docker, the capture image, `.venv-oauth` and the Google OAuth client file | One-time computer setup outside the application. **Settings → Advanced tools → Full setup check** shows each missing part and the exact command. |
| `concept-raster` with your own font files | The dashboard renders with installed fonts (Arial, Segoe UI, Calibri, Verdana or DejaVu Sans) only. |
| `concept-status`, `concept-review` | Older package content-review records; the exact-message approval replaces them in the mailer workflow. |
| `email-readiness`, `email-materialize`, `email-draft-status`, `email-final-view`, `email-final-review`, `email-revise`, `email-draft-export` | The older offline materialization path into the operational database, superseded by previews and approvals in the mailer ledger. |
| `init-db`, `import-csv`, `status`, `run-dry`, `report`, `suppress`, `capture-report` | The milestone-A operational database and its HTML reports; the dashboard works on the mailer ledger and shows evidence directly. |
| `owner-test-review`, `recipient-geography` | Separate scoped decisions (owner-mailbox test consent, per-recipient geography review) that are recorded deliberately and rarely. |
| `sim-*`, `gmail-*`, `pilot-*`, `mailbox-*`, `enrollment-*`, `adoption-*` | Specialist sandboxes and recovery tools with their own databases (sections 7 and later). |

The browser part is prebuilt in `dashboard\dist\`. You need Node.js only if you change
the files in `dashboard\src\`: then run `npm ci` and `npm run build` in `dashboard\`.

### `dashboard`
Starts the local dashboard for the mailer ledger.
- **Changes:** writes `output\dashboard\` (its job list, uploaded CSV files and settings); uploaded mockups go to `data\mockups\`, signature banners to `data\email-signature\` and new sender files to `output\mailer-inputs\` (always new files); the actions you take in it change the ledger like the matching commands · **Contacts:** none when started; websites only in capture jobs you start; Gmail only in jobs you start (sign-in, inbox sync, reconcile, send) · **Needs first:** `mail-init`; business identity.
- **Syntax:** `python -m app dashboard [--port 8765] [--enable-sending] [--open] [--database DB]`
- `--open` opens the sign-in link in your browser. Stop it with Ctrl+C. Connect Gmail under **Settings → Gmail connection**; for the manual workflow choose a short-lived token under **Settings → Advanced tools → Full setup check** (the dashboard stores the file name only).

```powershell
& .\.venv\Scripts\python.exe -B -m app dashboard --open
```

### `ai-concept`
Runs one AI concept stage for one contact, exactly as the dashboard's **Proposal mockups** page does, and records a new revision. Exit status: 0 complete, 2 recorded but needs attention, 1 failed, cancelled or refused.
- **Changes:** writes `output\ai-concepts\` · **Contacts:** none (Google Gemini receives the brief, the chosen page text and screenshots, and the chosen pictures) · **Needs first:** `config\ai.json`, the key variable, captured evidence; for HTML mockups the render image.
- **Syntax:** `python -m app ai-concept --lead ID --stage brief|mockups|email|render [--evidence ID ...] [--solution TEXT] [--generation ID] [--parent N] [--change TEXT] [--asset ID ...] [--reference-asset ID ...] [--replay CONCEPT:REVISION] [--operator NAME] [--database DB]`
- `--stage render` renders an existing HTML design again without a model request. `--replay` reuses the recorded answers of an earlier revision instead of live requests (no network, no cost; the revision is marked as replayed).

```powershell
& .\.venv\Scripts\python.exe -B -m app ai-concept --lead $leadId --stage mockups --generation $conceptId --parent 1
```

### `ai-brief`
Records a brief you wrote or edited (JSON) as a new revision after the same checks as a generated brief; no model request.
- **Changes:** writes `output\ai-concepts\` · **Contacts:** none · **Needs first:** captured evidence.
- **Syntax:** `python -m app ai-brief --lead ID --brief FILE --operator NAME [--evidence ID ...] [--solution TEXT] [--generation ID] [--parent N] [--database DB]`

### `ai-asset-add`
Adds a picture the mockups may use, re-encoded without metadata, with its label, source and terms.
- **Changes:** writes `output\ai-concepts\assets\` · **Contacts:** none · **Needs first:** the raster extra.
- **Syntax:** `python -m app ai-asset-add --file FILE --label TEXT --source TEXT [--public] [--database DB]`
- Without `--public` the picture is **private review only**: concepts that use it cannot be approved for email.

### `ai-renderer-status`
Shows whether the isolated HTML mockup renderer (Docker image `outreach-render:1`) is ready, and if not, what is missing (Docker not installed or not running, image not built or outdated) and what to do; also which fonts are missing or changed. Exit status 0 ready, 1 not ready.
- **Changes:** none · **Contacts:** none · **Needs first:** Docker.
- **Syntax:** `python -m app ai-renderer-status`

### `ai-repair`
Records a manual repair of an HTML design: your corrected desktop and mobile HTML are sanitised, rendered and checked exactly like a generated design, without a model request, and kept as a new revision marked as a manual repair (with diffs against the received markup and your note). The earlier revision is unchanged. Exit status as `ai-concept`.
- **Changes:** writes `output\ai-concepts\` · **Contacts:** none · **Needs first:** a revision with an HTML design; the render image.
- **Syntax:** `python -m app ai-repair --lead ID --generation ID --parent N --desktop-html FILE --mobile-html FILE --note TEXT --operator NAME [--database DB]`

### `ai-request-cap`
Shows, or explicitly sets, the cap on live provider requests of this installation. Every attempt is counted before it is sent and the count is never reset; a change is recorded with who, when and why.
- **Changes:** with `--set`, writes `output\ai-concepts\request-cap.json` · **Contacts:** none · **Needs first:** nothing.
- **Syntax:** `python -m app ai-request-cap [--set N --operator NAME --note TEXT] [--database DB]`

### `automation-requeue`
Lists every skipped contact of one automatic campaign with its classified reason, and requeues the recoverable ones (the earlier eligibility rule, a temporarily unavailable capture browser, a page larger than an earlier capture limit, a temporary AI provider problem, the mockup renderer unavailable, a local daily AI limit). On the campaign page, *Skipped and problems → Try the … contact(s) without template data again* requeues the template-data kind.
- **Changes:** with `--execute`, writes `output\automation\automation.db` (after a backup in `output\automation\backups\`) · **Contacts:** none; never sends · **Needs first:** the campaign is not running (pause it first).
- **Syntax:** `python -m app automation-requeue CAMPAIGN --operator NAME [--kind KIND ...] [--execute] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `CAMPAIGN` | yes | The automatic campaign's name. |
| `--operator` | yes | Your name, recorded with each requeued contact. |
| `--kind` | no | Repeat to requeue only these kinds: `unassessed`, `capture_unavailable`, `website_too_large`, `provider_temporary`, `website_unusable`, `needs_evidence` (default: all six). |
| `--execute` | no | Apply. Without it the command only lists what it would requeue and why others stay. |

```powershell
& .\.venv\Scripts\python.exe -B -m app automation-requeue '<campaign>' --operator '<your name>'
```

- Only contacts skipped for that reason alone are requeued, and only when every current check passes (do-not-contact decision, suppression, reply/opt-out/bounce holds, targeting, earlier sends). A contact with any send attempt (accepted, pending or uncertain) is never requeued. Earlier events stay; each requeue is a new event. A finished campaign becomes *stopped* (a paused one stays paused); nothing runs until you press **Start**. Running it again changes nothing.

### `automation-attempts`
Lists the attempts of unfinished contacts of one automatic campaign that were used up by something that was not the contact's own problem (AI configuration or credentials, a local AI limit or lock, temporary provider availability, an unavailable renderer or capture browser), and gives exactly those back. Genuine content or evidence failures keep their attempts.
- **Changes:** with `--execute`, writes `output\automation\automation.db` (after a backup in `output\automation\backups\`) · **Contacts:** none; never sends · **Needs first:** the campaign is not running (pause it first).
- **Syntax:** `python -m app automation-attempts CAMPAIGN --operator NAME [--execute] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `CAMPAIGN` | yes | The automatic campaign's name. |
| `--operator` | yes | Your name, recorded with each restoration. |
| `--execute` | no | Apply. Without it the command only lists what it would give back and why. |

```powershell
& .\.venv\Scripts\python.exe -B -m app automation-attempts '<campaign>' --operator '<your name>'
```

- Only attempts that still count at the contact's current step (after its last requeue or restoration) are considered. Sent, uncertain, ready, skipped, failed and stopped contacts are never changed (skipped ones are for `automation-requeue`); the contact keeps its step and finished work; the campaign stays paused or stopped. Running it again changes nothing.

### `automation-template`
Lists, saves or previews the email template of a template email-only campaign (Reference L). The same as the **Email** section of the campaign page.
- **Changes:** with `--save` (without `--preview`), adds a new immutable template version to `output\automation\automation.db`; it is used only after `automation-mode` activates it · **Contacts:** none; never sends · **Needs first:** nothing for listing; contacts in the campaign's policy for previews.
- **Syntax:** `python -m app automation-template CAMPAIGN [--save FILE --operator NAME [--note TEXT]] [--preview [--version N] [--limit N]] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `CAMPAIGN` | yes | The automatic campaign's name. |
| `--save` | no | A JSON file with `subject`, `body` and optional `variants` (`name`, `match`, `subject`, `body`): validated and saved as the next version; with `--preview`, previewed without saving. |
| `--preview` | no | Personalized previews for real contacts of the campaign and every contact the text cannot prepare. |
| `--version` | no | The saved version to preview (default: the activated one). |
| `--limit` | no | How many previews (1-20, default 8). |
| `--operator` | with `--save` | Your name, recorded with the version. |
| `--note` | no | A note saved with the version. |

```powershell
& .\.venv\Scripts\python.exe -B -m app automation-template '<campaign>' --save template.json --preview
```

### `automation-mode`
Checks, then saves a new policy version that changes only the preparation mode (`template_email` or `ai_mockups`), the activated template version, the sender file and/or the campaign's limits (sends per 24 hours, seconds between sends). This is the campaign-level approval of the template; no email needs a separate approval. **Save email** and *Advanced settings* on the campaign page do the same for the template and the mode; the two limits are changed only here.
- **Changes:** with `--execute`, a new policy version in `output\automation\automation.db`; unsent messages made from an earlier template are prepared again (their send authorization is revoked in the mailer ledger) · **Contacts:** none; never sends · **Needs first:** the campaign is not running; for `template_email`, a saved template that prepares every unfinished contact.
- **Syntax:** `python -m app automation-mode CAMPAIGN --mode MODE --operator NAME [--template-version N] [--sender FILE] [--daily-sends N] [--send-interval SECONDS] [--execute] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `CAMPAIGN` | yes | The automatic campaign's name. |
| `--mode` | yes | `template_email` (template email only) or `ai_mockups` (AI-assisted email and mockups). |
| `--operator` | yes | Your name, recorded as enabling the new policy version. |
| `--template-version` | for `template_email` | The template version to activate (default: the one already active). |
| `--sender` | no | Another sender file in `output\mailer-inputs` (default: unchanged). |
| `--daily-sends` | no | The campaign's sends per 24 hours; `0` = no additional campaign daily count cap (default: unchanged). |
| `--send-interval` | no | Seconds between this campaign's sends, 10–86400 (default: unchanged; a new email campaign copies the value of the most recent one, else 60). The campaign page's **Sending pace** card does the same. The mailbox pacing and Gmail's limits still apply. |
| `--execute` | no | Save. Without it the command only checks and lists the contacts the template cannot prepare. |

```powershell
& .\.venv\Scripts\python.exe -B -m app automation-mode '<campaign>' --mode template_email --template-version 1 --operator '<your name>'
```

### `automation-convert`
Previews, then applies, the move of a campaign's contacts to its policy's preparation mode: contacts waiting at a step of the other mode, and contacts skipped or failed only because of a step that mode does not have. The same as *Advanced settings → Preview conversion to this mode* on the campaign page.
- **Changes:** with `--execute`, writes `output\automation\automation.db` and revokes unsent send authorizations in the mailer ledger, after backing up both in `output\automation\backups\` · **Contacts:** none; never sends · **Needs first:** the campaign is not running (pause it first) and its policy uses the target mode (`automation-mode`).
- **Syntax:** `python -m app automation-convert CAMPAIGN --operator NAME [--execute] [--database DB]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `CAMPAIGN` | yes | The automatic campaign's name. |
| `--operator` | yes | Your name, recorded with each converted contact. |
| `--execute` | no | Apply. Without it the command only lists what it would convert, and why the others stay. |

```powershell
& .\.venv\Scripts\python.exe -B -m app automation-convert '<campaign>' --operator '<your name>'
```

- Never changed: sent, uncertain, replied, opted-out and suppressed contacts, contacts with a send attempt for their address in any campaign, and contacts that fail a current check (listed with the reason). Converted contacts restart at the first check with no attempts; earlier briefs, designs and messages stay as history. The campaign stays paused or stopped; running it again changes nothing.

### Script: `scripts\dashboard_demo.py`
Runs the dashboard on synthetic demo data with a simulated Gmail mailbox, to try it out safely.
- **Changes:** creates the demo folder you name (outside the project) · **Contacts:** none; Gmail is simulated in memory · **Needs first:** the development dependencies (`pytest`), because it reuses the test fixtures.
- **Syntax:** `& .\.venv\Scripts\python.exe -B .\scripts\dashboard_demo.py --folder C:\Temp\dashboard-demo [--port 8766]`
- The demo shows a permanent banner. Its website captures use a stand-in that returns synthetic pages (no Docker, no website visited). Delete the demo folder afterwards.

---

## 7. Controlled Gmail test integration (specialist)

A separate, dedicated database for a tightly limited test send to inboxes you
own (`output\gmail-integrations\<id>\integration.db`). **No command in this
family connects to Gmail or sends**; they only configure and record decisions.
All need `SEND_MODE=dry-run`.

### `gmail-init`
Creates a new, disabled and paused test-integration database from a configuration file.
- **Changes:** writes database (new file) · **Contacts:** none · **Needs first:** business identity; a config file.
- **Syntax:** `python -m app gmail-init --config FILE`
- `--config` (required): JSON like `examples\gmail_controlled_test_config.json` (`database` path with a new ID, `artifact_root`, `sender_email`, `mailbox_email`, 1–5 owned `recipient_allowlist` addresses, `campaign`, `lifetime_limit`, `window_limit`, `window_seconds`, `poll_max_age_seconds`, `evidence_kind`).

### `gmail-status`
Shows the integration's controls, limits, attempts and saved mailbox evidence.
- **Changes:** none · **Contacts:** none · **Needs first:** `gmail-init`.
- **Syntax:** `python -m app gmail-status --database DB`

### `gmail-reprocess`
Re-classifies one saved mailbox event using verified associations.
- **Changes:** writes database · **Contacts:** none · **Needs first:** a saved event.
- **Syntax:** `python -m app gmail-reprocess --database DB --event-id ID --reviewer NAME --notes TEXT` (all required)

### `gmail-record-stop`
Records your evidence-linked hold or suppression for one contact, based on a saved mailbox event.
- **Changes:** writes database · **Contacts:** none · **Needs first:** a saved event and the affected contact.
- **Syntax:** `python -m app gmail-record-stop --database DB --review FILE`
- `--review` JSON: `version: 1`, `event_id`, `event_sha256`, `lead_id`, `recipient`, `action` (`hold` or `suppress`), `reviewer`, `reason`, `previous_id`. Never releases a stop.

### `gmail-stop-history`
Shows the audit history of operator stops for one contact.
- **Changes:** none · **Contacts:** none · **Needs first:** `gmail-init`.
- **Syntax:** `python -m app gmail-stop-history --database DB --lead-id ID`

### `gmail-controls`
Sets the integration's local enabled/paused switches.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `gmail-init`.
- **Syntax:** `python -m app gmail-controls --database DB [--enabled|--no-enabled] [--paused|--no-paused]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--enabled` / `--no-enabled` | no | Enable the integration (`--no-enabled`). |
| `--paused` / `--no-paused` | no | Pause it (`--paused`). |

- Running it with no switches disables and pauses. A real integration cannot be enabled while `SEND_MODE` is `dry-run`.

### `gmail-test-review`
Records a separate authorization (or revocation) for one exact, finally approved message to be test-sent.
- **Changes:** writes database · **Contacts:** none · **Needs first:** a materialized message with a final approval in this integration.
- **Syntax:** `python -m app gmail-test-review --database DB --outbox-id ID --revision-id ID --revision-sha256 H --message-sha256 H --final-approval-id ID --reviewer NAME --notes TEXT [--decision authorized|revoked] [--previous-id ID]`
- `--decision` default `authorized`; for `revoked`, give `--previous-id`. Does not connect or send. The actual test send exists only as a Python function, not as a command.

---

## 8. Simulated delivery sandbox (specialist)

A disposable database that pretends to send exact reviewed messages, for
exercising limits, failures and events. Every result is labelled
"SIMULATION ONLY — NOT REAL DELIVERY". No network is used. All commands need
the business identity and `SEND_MODE=dry-run`; all except `sim-init` take the
sandbox path with `--database`.

### `sim-init`
Creates a new sandbox database with its sending limits.
- **Changes:** writes database (new `output\simulations\<id>\simulation.db`) · **Contacts:** none · **Needs first:** business identity.
- **Syntax:** `python -m app sim-init [--global-limit N] [--window-seconds N] [--message-attempt-limit N]`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--global-limit` | no | Simulated sends per window, 1–1000 (10). |
| `--window-seconds` | no | Window length, 1–86400 (3600). |
| `--message-attempt-limit` | no | Lifetime attempts per message, 1–5 (2). |

### `sim-campaign`
Configures a simulation-only campaign and its attempt limit.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `sim-init`.
- **Syntax:** `python -m app sim-campaign --database DB --campaign NAME [--attempt-limit N] [--status active|paused]`
- `--attempt-limit` 1–1000 (10); `--status` (`active`). Limits cannot be reset later.

### `sim-pause`
Pauses or unpauses the whole sandbox.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `sim-init`.
- **Syntax:** `python -m app sim-pause --database DB [--paused|--no-paused]` (default `--paused`).

### `sim-dispatch`
"Sends" one exact approved message to the local simulator, with a chosen outcome scenario.
- **Changes:** writes database (simulated attempt) · **Contacts:** none · **Needs first:** a materialized, finally approved message inside the sandbox.
- **Syntax:** `python -m app sim-dispatch --database DB --outbox-id ID --revision-id ID --revision-sha256 H --message-sha256 H --approval-id ID --request-id UUID [--scenario S] [--retry-of ATTEMPT_ID]`
- `--approval-id` is the final message approval. `--scenario` (`accept`): `accept`, `reject`, `timeout_accept`, `timeout_reject`, `timeout_unknown`, `crash_after_reservation`, `crash_before_dispatch`, `crash_after_dispatch`. `--retry-of` only after a proven rejection, with a new request ID.

### `sim-event`
Feeds one synthetic provider event (accepted, delivered, bounce, complaint, reply, opt-out) into the sandbox.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `sim-init`.
- **Syntax:** `python -m app sim-event --database DB --event FILE`
- Event JSON: `provider: "simulated-v1"`, `event_id`, `kind`, integer `observed_at`, `attempt_id` and/or `provider_reference`, optional `recipient`, `revision_id`, `message_sha256`.

### `sim-rematch`
Re-tries matching one previously unmatched simulated event.
- **Changes:** writes database · **Contacts:** none · **Needs first:** an unmatched event.
- **Syntax:** `python -m app sim-rematch --database DB --event-record-id ID`

### `sim-reconcile`
Settles one pending or unknown simulated attempt from the recorded evidence.
- **Changes:** writes database · **Contacts:** none · **Needs first:** an unresolved simulated attempt.
- **Syntax:** `python -m app sim-reconcile --database DB --attempt-id ID --reviewer NAME --notes TEXT` (all required)

### `sim-status`
Shows the sandbox's limits, attempts, events and holds.
- **Changes:** none · **Contacts:** none · **Needs first:** `sim-init`.
- **Syntax:** `python -m app sim-status --database DB`

---

## 9. One-contact pilot (specialist, older installations)

The predecessor of the mailer: one "context" at a time, each allowed exactly one
email, with a bounded mailbox read right before it. **New pilot contexts cannot
be created once a mailer ledger exists** (`pilot-create`/`pilot-start` refuse),
and `mail-init` requires every pilot context to be closed. On a mailer
installation, use this family only to inspect, close or resolve an old context.
Most inputs are private JSON files under `output\`; contexts live in
`output\pilots\<run-id>\operation.db`. Commands print a fixed reason code on
failure; never retry automatically.

### `pilot-approve-messages`
Records your advance content approval of 1–10 exact messages (text only; not consent or send permission).
- **Changes:** writes files (`output\pilots\approvals\`) · **Contacts:** none · **Needs first:** business identity.
- **Syntax:** `python -m app pilot-approve-messages --inputs FILE`
- JSON: `version`, `reviewer`, `statement`, `expires_at` (Unix time, at most 90 days ahead), `messages` (each `to`, `from`, `reply_to`, `subject`, `body_text`, `signature_sha256`).

### `pilot-approve-rules`
Approves recipient-scoped rules that let routine, authenticated notification emails pass the pre-send mailbox check (never security alerts).
- **Changes:** writes files (`output\pilots\rules\`) · **Contacts:** none · **Needs first:** nothing.
- **Syntax:** `python -m app pilot-approve-rules --inputs FILE`
- JSON: `version`, `reviewer`, `statement`, `expires_at`, `recipient`, `rules`.

### `pilot-decide`
Records your explicit decisions on individual mailbox events that block a context; non-matching entries are ignored.
- **Changes:** writes database · **Contacts:** none · **Needs first:** an open context reporting `decisions_required`.
- **Syntax:** `python -m app pilot-decide --database DB --inputs FILE --reviewer NAME`

### `pilot-start`
Creates the next pilot context and prepares its exact message offline (eligibility, content, addressed message).
- **Changes:** writes database and files (new context) · **Contacts:** none · **Needs first:** no open context; no mailer ledger; for a successor, the previous context closed.
- **Syntax:** `python -m app pilot-start --inputs FILE --run-id ID`
- `--run-id`: 1–32 letters, digits, `_` or `-`. The inputs name the recipient, campaign, eligibility evidence, message or package, sender config and approval.

### `pilot-run`
One supervised run: a bounded fresh mailbox read, all checks, and **at most one email sent**, then the context closes.
- **Changes:** writes database and files · **Contacts:** **reads Gmail (≤20 requests) and may SEND ONE EMAIL** · **Needs first:** a prepared context; a read+send token with at least 5 minutes left, under `output\`.
- **Syntax:** `python -m app pilot-run --database DB --token-file FILE --reviewer NAME --notes TEXT [--residual FILE] --execute-once`

| Option | Req. | Meaning (default) |
|---|---|---|
| `--token-file` | yes | Read+send token. |
| `--reviewer`, `--notes` | yes | Attribution. |
| `--residual` | no | Decisions JSON for events that need one. |
| `--execute-once` | yes in practice | Without it, the command refuses. |

- States: `read_incomplete` (run again), `read_blocked`, `decisions_required`, `fresh_check_required`, `accepted`/`failed` (closes), `unknown` (do not rerun; use `pilot-resolve`).

### `pilot-close`
Closes the open context by its recorded outcome (an unresolved attempt keeps it open).
- **Changes:** writes database and files · **Contacts:** none · **Needs first:** an open context.
- **Syntax:** `python -m app pilot-close --database DB --reviewer NAME --notes TEXT`

### `pilot-resolve`
Settles a context's unknown attempt from saved evidence: no submission claim means not sent; otherwise exactly one matching Sent message in a later read means accepted.
- **Changes:** writes database · **Contacts:** none (uses an existing read runtime) · **Needs first:** an unknown attempt; for a possible send, a completed later read.
- **Syntax:** `python -m app pilot-resolve --database DB --reviewer NAME --notes TEXT [--runtime RUNTIME_DB]`

### `pilot-create`
Low-level offline handoff that creates one disabled pilot context (normally done by `pilot-start`).
- **Changes:** writes database and files · **Contacts:** none · **Needs first:** no open context; no mailer ledger.
- **Syntax:** `python -m app pilot-create --config FILE --run-id ID`

### `pilot-status`
Shows a context's state, attempts, decisions and blockers.
- **Changes:** none · **Contacts:** none · **Needs first:** a context.
- **Syntax:** `python -m app pilot-status --database DB`

### `pilot-stop`
Disables and pauses a context and revokes its read/send authority (emergency stop; never releases a stop).
- **Changes:** writes database · **Contacts:** none · **Needs first:** a context.
- **Syntax:** `python -m app pilot-stop --database DB --reviewer NAME --notes TEXT`

### `pilot-prepare`
Runs one preparation step on the context's own copy of the data.
- **Changes:** writes database and files · **Contacts:** none · **Needs first:** an open context.
- **Syntax:** `python -m app pilot-prepare --database DB --action ACTION --inputs FILE`
- `--action`: `eligibility`, `draft-import`, `package-review`, `materialize`, `final-review` or `stop`.

### `pilot-read-prepare`
Creates a new bounded mailbox-read runtime for the context (the token is not opened).
- **Changes:** writes files (`output\reconciliations\<run-id>\pass-N\runtime.db`) · **Contacts:** none · **Needs first:** an open context; a token path under `output\`.
- **Syntax:** `python -m app pilot-read-prepare --database DB --token-file FILE --run-id ID [--checkpoint-from RUNTIME_DB]`

### `pilot-read-run`
Executes one authorized read of at most 20 Gmail requests, then revokes the remaining read grant and assesses the result.
- **Changes:** writes files and database · **Contacts:** **reads Gmail** (read-only) · **Needs first:** `pilot-read-prepare`; a grant from `mailbox-read-authorize`.
- **Syntax:** `python -m app pilot-read-run --database DB --runtime RUNTIME_DB --authorization-id ID --execute-read-only`
- Without `--execute-read-only` (default `--no-execute-read-only`) it refuses.

### `pilot-clearance-scope`
Writes the exact evidence bindings you need for a clearance decision to a new private file.
- **Changes:** writes a file (must be under `output\`; never overwrites) · **Contacts:** none · **Needs first:** a completed read runtime.
- **Syntax:** `python -m app pilot-clearance-scope --database DB --runtime RUNTIME_DB --output FILE`

### `pilot-clearance-review`
Records an authorized or revoked clearance decision for the context.
- **Changes:** writes database · **Contacts:** none · **Needs first:** `pilot-clearance-scope`.
- **Syntax:** `python -m app pilot-clearance-review --database DB --review FILE`

### `pilot-send-authorize`
Binds a recorded clearance to the exact approved message as a one-time send authorization.
- **Changes:** writes database · **Contacts:** none · **Needs first:** clearance recorded.
- **Syntax:** `python -m app pilot-send-authorize --database DB --review FILE`

### `pilot-send-revoke`
Revokes a send authorization.
- **Changes:** writes database · **Contacts:** none · **Needs first:** an authorization.
- **Syntax:** `python -m app pilot-send-revoke --database DB --authorization-id ID --reviewer NAME --notes TEXT`

### `pilot-plan`
Writes an unapproved finalization plan (`approved: false`) for you to review before the send window.
- **Changes:** writes a file (under `output\`) · **Contacts:** none · **Needs first:** prepared message; residual decisions.
- **Syntax:** `python -m app pilot-plan --database DB --inputs FILE --output FILE`

### `pilot-review-inputs`
Writes the structural list of mailbox events that still need your decision (no message bodies).
- **Changes:** writes a file (under `output\`) · **Contacts:** none · **Needs first:** an open context.
- **Syntax:** `python -m app pilot-review-inputs --database DB --output FILE`

### `pilot-finalize`
Binds your approved plan, records clearance and send authority, **sends the one email**, then pauses.
- **Changes:** writes database and files · **Contacts:** **SENDS ONE EMAIL** via Gmail · **Needs first:** a plan you set to `approved: true`; a just-completed read.
- **Syntax:** `python -m app pilot-finalize --database DB --runtime RUNTIME_DB --plan FILE --execute-once`
- Without `--execute-once` it refuses. The plan expiry is never extended.

### `pilot-send-once`
Uses an existing exact send authorization once; no new authority and no retry.
- **Changes:** writes database · **Contacts:** **SENDS ONE EMAIL** via Gmail · **Needs first:** `pilot-send-authorize`.
- **Syntax:** `python -m app pilot-send-once --database DB --authorization-id ID --request-id UUID --execute-once`
- For a real Gmail context this path requires `SEND_MODE=gmail-pilot` in the environment, which conflicts with the rule to keep `dry-run`; prefer `pilot-run` or `pilot-finalize`, which switch the mode only for the single send.

---

## 10. Mailbox read, recovery, coverage and feedback (specialist)

Offline and bounded tools behind the one-contact pilot: they create "runtimes"
(`output\reconciliations\<run-id>\pass-N\runtime.db`) from an enrollment
workspace, record read grants, run bounded reads, and let you review saved
mailbox evidence. Only `mailbox-read-run --execute-read-only` touches Gmail.
All require `SEND_MODE=dry-run`. Output can contain private mailbox data; keep
it out of Git.

### `mailbox-feedback-status`
Shows saved mailbox events, their original classification and your earlier reviews (no message bodies).
- **Changes:** none · **Contacts:** none · **Needs first:** a runtime.
- **Syntax:** `python -m app mailbox-feedback-status --runtime RUNTIME_DB`

### `mailbox-feedback-review`
Records your disposition of one saved event (`verified_correlation`, `out_of_scope` or `unresolved`).
- **Changes:** writes files (`output\feedback-reviews\`) · **Contacts:** none · **Needs first:** `mailbox-feedback-status` (copy its exact objects).
- **Syntax:** `python -m app mailbox-feedback-review --runtime RUNTIME_DB --review FILE`
- JSON (max 64 KiB): `version`, `scope`, `event`, `disposition`, `reviewer`, `rationale`, `evidence`, `previous_id`. Never changes stops.

### `mailbox-read-start`
Creates a new read runtime for one enrolled mailbox source, without opening the token.
- **Changes:** writes files · **Contacts:** none · **Needs first:** an enrollment workspace; a read-only token path under `output\` (e.g. `output\credentials\read-only.json`).
- **Syntax:** `python -m app mailbox-read-start --workspace WORKSPACE_DB --source SOURCE --expected-mailbox EMAIL --token-file FILE --run-id ID` (all required)

### `mailbox-read-status`
Shows a read runtime's exact scope (needed for authorization), latest grant, request count and blockers.
- **Changes:** none · **Contacts:** none · **Needs first:** a runtime.
- **Syntax:** `python -m app mailbox-read-status --runtime RUNTIME_DB`

### `mailbox-read-authorize`
Records a read grant or its revocation; never executes it.
- **Changes:** writes files · **Contacts:** none · **Needs first:** `mailbox-read-status`.
- **Syntax:** `python -m app mailbox-read-authorize --runtime RUNTIME_DB --review FILE`
- JSON (max 32 KiB): `scope`, `operations` (subset of `history`, `message`, `messages`, `profile`; must include `profile`), `expires_at`, `max_requests`, `reviewer`, `notes`, `decision` (`authorized`/`revoked`), `previous_id`.

### `mailbox-read-run`
Executes an authorized, bounded, read-only mailbox read.
- **Changes:** writes files · **Contacts:** **reads Gmail** (read-only) · **Needs first:** a grant; a valid read token.
- **Syntax:** `python -m app mailbox-read-run --runtime RUNTIME_DB --authorization-id ID [--max-steps N] --execute-read-only`
- `--max-steps` (20). Without `--execute-read-only` it refuses.

### `mailbox-coverage-assess`
Saves an offline assessment of how completely a runtime covers the mailbox (never clears coverage).
- **Changes:** writes files (`output\coverage-assessments\`) · **Contacts:** none · **Needs first:** a runtime.
- **Syntax:** `python -m app mailbox-coverage-assess --runtime RUNTIME_DB`

### `mailbox-coverage-status`
Shows the current assessment, its findings and history.
- **Changes:** none · **Contacts:** none · **Needs first:** an assessment.
- **Syntax:** `python -m app mailbox-coverage-status --runtime RUNTIME_DB`

### `mailbox-provider-start`
Creates a disabled runtime for a mocked (test) mailbox client.
- **Changes:** writes files · **Contacts:** none · **Needs first:** an enrollment workspace with a mocked source.
- **Syntax:** `python -m app mailbox-provider-start --workspace WORKSPACE_DB --source SOURCE --expected-mailbox EMAIL --run-id ID`
- Continuing such a runtime needs a test harness in Python; there is no command for it.

### `mailbox-recovery-inventory`
Lists an enrollment's mailbox identities, saved positions and gaps (no message content).
- **Changes:** none · **Contacts:** none · **Needs first:** an enrollment workspace.
- **Syntax:** `python -m app mailbox-recovery-inventory --workspace WORKSPACE_DB`

### `mailbox-recovery-start`
Creates a disabled replay runtime from a pinned local JSON fixture for a mocked source.
- **Changes:** writes files · **Contacts:** none · **Needs first:** an enrollment workspace; a fixture file and its SHA-256.
- **Syntax:** `python -m app mailbox-recovery-start --workspace WORKSPACE_DB --source SOURCE --fixture FILE --sha256 HASH --run-id ID`

### `mailbox-recovery-resume`
Replays a bounded number of steps from the local fixture.
- **Changes:** writes files · **Contacts:** none (never loads tokens) · **Needs first:** `mailbox-recovery-start`.
- **Syntax:** `python -m app mailbox-recovery-resume --runtime RUNTIME_DB [--max-steps N]` (20; 1–100)

### `mailbox-recovery-status`
Reports a runtime's progress and remaining coverage gaps.
- **Changes:** none · **Contacts:** none · **Needs first:** a runtime.
- **Syntax:** `python -m app mailbox-recovery-status --runtime RUNTIME_DB`

---

## 11. Adoption of an older database and disposable enrollment (specialist)

These commands rehearse bringing the history of an older installation
(databases, stops, attempts) into new disposable copies. Original files are only
read. They never connect to Gmail and never make anything sendable. All require
`SEND_MODE=dry-run`; input formats are not covered here.

### `adoption-rehearse`
Inventories the listed old databases and files, takes read-only snapshots and migrates disposable copies, then writes a private report.
- **Changes:** writes files (`output\adoption-rehearsals\<run-id>\pass-N\`) · **Contacts:** none · **Needs first:** an inventory manifest JSON.
- **Syntax:** `python -m app adoption-rehearse --manifest FILE --run-id ID [--lineage FILE] [--recovery-decision FILE --recovery-sha256 HASH]`
- Exit code 1 with `state: blocked` means "inspect the report" (for example unresolved data conflicts).

### `adoption-record-recovery`
Records an explicitly approved recovery decision for an exact proposal (offline, disposable recovery only).
- **Changes:** writes files (`output\adoption-decisions\<hash>\decision.json`) · **Contacts:** none · **Needs first:** a proposal and its hash; an authorization JSON.
- **Syntax:** `python -m app adoption-record-recovery --proposal FILE --proposal-sha256 HASH --authorization FILE`

### `adoption-validate-recovery-bundle`
Checks a pinned recovery bundle (`adopted.json`), including its mandatory coverage block.
- **Changes:** none · **Contacts:** none · **Needs first:** a bundle and its SHA-256 from the rehearsal report.
- **Syntax:** `python -m app adoption-validate-recovery-bundle --bundle FILE --sha256 HASH`

### `enrollment-create`
Turns a validated recovery bundle into disposable, migrated databases (one per source) with a combined stop index; sending stays blocked.
- **Changes:** writes files and databases (`output\enrollments\<run-id>\pass-N\`) · **Contacts:** none · **Needs first:** a validated bundle and its SHA-256.
- **Syntax:** `python -m app enrollment-create --bundle FILE --sha256 HASH --run-id ID`

### `enrollment-status`
Shows an enrollment's history, effective stops and the reasons sending stays blocked.
- **Changes:** none · **Contacts:** none · **Needs first:** `enrollment-create`.
- **Syntax:** `python -m app enrollment-status --workspace WORKSPACE_DB`
- Output can contain private contact data.

---

## Behaviour not confirmed

The entries above come from `--help` and the source code; none of the commands
was run while writing this. These points could not be confirmed confidently:

- `email-final-view` (and the other `email-*` commands) pointed at the mailer
  ledger through `DATABASE_URL`: expected to work, not verified.
- `sim-dispatch`: no command puts a materialized message into a new sandbox; how a
  user is meant to populate it (other than the automated tests) is unclear.
- `pilot-send-once`: for a real Gmail context it requires `SEND_MODE=gmail-pilot`,
  which contradicts the standing `dry-run` rule; its intended operator use is unclear.
- Exact JSON input formats for `pilot-start`, `pilot-create`, `pilot-decide`,
  `pilot-approve-rules`, `pilot-plan`, `pilot-clearance-review`,
  `pilot-send-authorize`, `adoption-rehearse --lineage`,
  `adoption-record-recovery` and `enrollment-create` bundles are only summarized.
- `capture-doctor` without `--verify` still loads `DATABASE_URL` settings, though
  it does not appear to use the database.
