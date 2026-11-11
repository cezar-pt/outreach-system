# Deliverability and sending infrastructure

**Scope:** authentication, reputation, bounces, complaints, suppression, volume and pacing, shared vs dedicated infrastructure, tracking, mailbox-provider requirements, and warm-up claims.
**Research date:** 2026-10-28. Claim IDs (`C-…`) → [`../data/evidence.csv`](../data/evidence.csv). Source IDs → [`../data/sources.csv`](../data/sources.csv).

> This document explains legitimate practice. It does not recommend, and should not be used for, evading spam filters, disguising identity, rotating identities to spread reputation risk, or getting around provider limits.

## 1. Category differences

| | Cold B2B prospecting | Permission marketing | Transactional |
|---|---|---|---|
| Typical infrastructure | The sender's own Google Workspace or Microsoft 365 mailbox, sometimes through a sequencing tool | Email service provider (ESP) on shared or dedicated IPs | Transactional API (SES, Postmark, etc.) |
| Who defines the rules | Mailbox-provider policies, the Workspace or Microsoft 365 acceptable-use policy, and law | Mailbox-provider policies, ESP acceptable-use policy, and law | Mailbox-provider policies, the API provider's acceptable-use policy, and law |
| One-click unsubscribe mandate | Gmail's mandate covers marketing messages from bulk senders. Low-volume one-to-one cold mail is outside the explicit bulk scope, but a header is still good practice | Required for bulk marketing (Gmail, Yahoo) | Excluded (Gmail FAQ) |
| Permission expectations | Google: "Don't send messages to people who didn't sign up" (DELIV-01) | Opt-in expected | Triggered by the user's own action |

Most published deliverability guidance (M3AAWG, SES, SendGrid) is written for **permission-based bulk senders**. Cold outreach from personal mailboxes is a different risk position: there is no opt-in, recipients are more likely to complain, and the relevant policies are those of the mailbox provider and of the Google Workspace or Microsoft 365 account the sender uses.

## 2. Mailbox-provider requirements (verified 2026-10-28)

### 2.1 Gmail (`C-DEL-01`, `C-DEL-02`, `C-DEL-05`; DELIV-01, DELIV-02, DELIV-03)

- **All senders** (since 2024-02-01):
  - SPF **or** DKIM;
  - valid forward and reverse DNS;
  - TLS;
  - RFC 5322-compliant formatting;
  - no impersonation of Gmail From: headers;
  - spam rate in Postmaster Tools below 0.3%.
- **Bulk senders** (about 5,000+ messages per day to personal Gmail accounts):
  - SPF **and** DKIM;
  - DMARC, where p=none is allowed;
  - From: domain aligned with SPF or DKIM;
  - one-click unsubscribe (RFC 8058) plus a visible unsubscribe link for marketing and subscribed messages.
  - Volume is counted per **primary domain**. Once a sender crosses the threshold, it is treated as a bulk sender permanently.
- **Spam rate:** keep it below **0.10%** and never let it reach **0.30%**. Above 0.3%, bulk senders cannot get mitigation until the rate has stayed below 0.3% for 7 consecutive days.
- **Unsubscribe:** fulfil requests within 48 hours. Google words this as a recommendation, but links it to whether mitigation is available.
- **Enforcement:** "Starting November 2025, Gmail is ramping up its enforcement on non-compliant traffic", with temporary and permanent rejections.
- **Practices Gmail tells senders to avoid:**
  - buying addresses;
  - sending to people who didn't sign up;
  - fake "Re:"/"Fwd:" subjects;
  - content hidden with HTML or CSS;
  - display names that imply a thread or include the recipient's name;
  - sending in bursts.
- **Ramp-up:** "Start with a low sending volume to engaged users, and slowly increase the volume over time."
- **Scope caveat:** these requirements explicitly cover personal Gmail accounts. Google does not state the same requirements for recipients on Google Workspace domains, who are the typical B2B recipient. Treating them as a minimum standard anyway is a recommendation of this pack, not a stated Google requirement for Workspace recipients.

### 2.2 Yahoo (`C-DEL-03`; DELIV-04, DELIV-05)

- SPF or DKIM, spam rate below 0.3%, valid DNS, and compliance with RFC 5321 and 5322.
- Bulk senders: SPF and DKIM, plus one-click unsubscribe (RFC 8058), with requests processed within 2 days.
- Yahoo does **not publish** a bulk-volume threshold. It evaluates at the level of the authenticated domain or the From domain.
- A Complaint Feedback Loop is expected for every DKIM domain.

### 2.3 Microsoft Outlook.com (`C-DEL-04`; DELIV-06, DELIV-07)

- Domains sending more than 5,000 emails per day to consumer Outlook.com, Hotmail or Live addresses need SPF pass, DKIM pass, and DMARC of at least p=none aligned with SPF or DKIM.
- The April 2025 update says non-compliant mail is rejected with `550 5.7.515` from 2025-05-05. Older text on the same page, and on the Postmaster page, still says "junk first". **Microsoft's own pages conflict.**
- Microsoft also recommends: reachable From and Reply-To addresses, working unsubscribe, list hygiene, and "ensure your recipients have consented".

### 2.4 Standards

- **RFC 8058** (DELIV-10): List-Unsubscribe must contain an HTTPS URI, and `List-Unsubscribe-Post: List-Unsubscribe=One-Click` is required. DKIM must cover both headers. The design exists because "anti-spam software often fetches all resources in mail header fields automatically" (`C-MEAS-05`).
- **DMARC:** RFC 9989 (May 2026, Standards Track) obsoletes RFC 7489 (DELIV-11). Provider pages still describe DMARC generically.
- **RFC 5321 reply codes** (DELIV-12): a 4yz reply is temporary (retry later), and a 5yz reply is permanent (do not retry). Gmail's quota rejection `4.7.28` asks senders to wait at least 10 minutes (DELIV-01).

## 3. Authentication adoption

- Measurement studies found DMARC adoption of about 11% (data to around 2020) and limited adoption in B2B sectors even after the 2024 mandates (`C-DEL-12`; DELIV-24, DELIV-23).
- Correct alignment is still a differentiator, not something to assume. Verify your records with external checkers and DMARC aggregate reports.

## 4. Bounces, complaints and suppression

| Platform / body | Bounce guidance | Complaint guidance | Source |
|---|---|---|---|
| Gmail | — | <0.10% target; never ≥0.30% | DELIV-01, DELIV-02 |
| Yahoo | — | <0.3% | DELIV-04 |
| Amazon SES | Keep <2%; review at 5%; possible pause at 10% | Keep <0.1%; review at 0.1%; possible pause at 0.5% | DELIV-19 |
| Resend | <4% | <0.08% | PROV-17 |
| Mailgun | ≤5% | ≤0.08% | PROV-16 |
| Woodpecker (outreach tool) | <8% | <0.08% | PROV-05 |
| Postmark | ≤10% | <0.1% | PROV-15 |
| M3AAWG | Hard bounces must not be retried and must be suppressed | — | DELIV-13 |

(`C-DEL-10`)

**Denominator warning:** each platform defines its rates differently (per sent, per delivered, or per day). Gmail's spam rate counts only DKIM-authenticated mail delivered to the inbox of engaged recipients (DELIV-03). For low-volume cold senders, Postmaster Tools may show no data at all, so you may have to watch complaint signals indirectly through replies, blocks and bounce codes.

**Suppression:**
- The suppression list must be permanent and must survive imports. One outreach tool documents that bounced contacts can be emailed again after a CSV or CRM re-import (`C-PROV-03`, PROV-04).
- A tool-independent suppression list that is checked before every send is the safer design.
- Under CAN-SPAM, opted-out addresses may not be sold or transferred, and a recipient's opt-out can only be lifted by their subsequent affirmative consent (LAW-01, LAW-03).

## 5. Volume, pacing and mailbox limits

- **Google Workspace:**
  - 2,000 messages per user per day (1,500 for mail merge, 500 for trials);
  - 3,000 external unique recipients per day;
  - 10,000 total recipients per day (DELIV-17).
- **Exchange Online:**
  - 10,000 recipients per day;
  - 30 messages per minute;
  - the planned 2,000-per-mailbox external limit was **cancelled** on 2026-01-06 (DELIV-18).
- These are **ceilings for normal use, not targets** (`C-DEL-06`). The Workspace acceptable-use policy prohibits unsolicited mass email and attempts "to evade filtering capabilities" (`C-DEL-09`, DELIV-21).
- Spreading a campaign across many mailboxes or domains to stay under per-account limits looks like the "snowshoe" pattern Spamhaus lists ("poor or frequently changing identification") (`C-DEL-11`, DELIV-22). Gmail also aggregates volume by primary domain (DELIV-02).
- **Pacing that follows from the sources:** start low, avoid bursts, ramp gradually (DELIV-01, DELIV-13), and back off on 4xx deferrals (DELIV-12).
- No source supports a specific "safe" daily number for cold outreach. A Woodpecker help page suggests 25–35 emails per mailbox per day (vendor advice, PROV-05). Treat that as anecdotal.

## 6. Shared vs dedicated infrastructure

| | Shared IP/pool (most ESPs, personal mailboxes) | Dedicated IP |
|---|---|---|
| Reputation | Pooled with other customers; the provider polices the pool | Fully the sender's own |
| Volume needed | Works at low volume | SES advises about 1,000 emails/day per provider per IP after warm-up (DELIV-19) |
| Warm-up | Not needed at the IP level (domain reputation still matters) | Required: SES 45 days, SendGrid 41 days of automated warm-up (DELIV-19, DELIV-20) |
| Fit for cold outreach | Mailbox infrastructure (Workspace/M365) is shared | Not applicable: the ESPs checked prohibit purchased or scraped lists and require consent (`C-PROV-01`) |

For cold B2B, the real infrastructure choice is a **sending domain and its mailboxes**, not IPs.
- A separate subdomain or domain for outreach keeps outreach reputation away from transactional and corporate mail (M3AAWG recommends warming a new subdomain, DELIV-13).
- It must be clearly the same, identifiable organization. A lookalike domain meant to hide the sender would breach the identity rules (LAW-01, LAW-08, LAW-18).

## 7. Warm-up: what is supported, uncertain or prohibited

| Practice | Status | Basis |
|---|---|---|
| **Gradual ramp of real, wanted mail** (start low, increase slowly, watch deferrals) | **Supported** by every provider and best-practice source checked | DELIV-01, DELIV-13, DELIV-19, DELIV-20 |
| Fixed day-count schedules (e.g. "6 weeks", "45 days") | Supported as rough averages for bulk or dedicated-IP senders; not validated for cold mailboxes | DELIV-13, DELIV-19 |
| **Warm-up networks** (pools of mailboxes that automatically exchange, open, reply to and "rescue" each other's mail from spam) | **High risk; not recommended here.** M3AAWG: "Artificial warming practices are not recommended and may be illegal." Google's AUP bans circumventing the services and evading filtering. No retrieved provider page names these networks explicitly, so calling them prohibited is an *inference* | `C-DEL-07`, `C-DEL-08`, `C-DEL-09`; DELIV-13, DELIV-21, PROV-01, PROV-02 |
| "Cloaking" warm-up emails from automated parsers | Designed to make mailbox providers misread engagement signals, i.e. filter evasion | PROV-02 (vendor description); DELIV-21 |
| Claims that warm-up "guarantees inbox placement" | Unsupported. No independent study was found | Gap |

## 8. Tracking pixels, link tracking and redirects

- **Open pixels:** Apple Mail Privacy Protection downloads remote content in the background when a message is received, "regardless of whether you engage with the email" (`C-MEAS-01`, DELIV-08). Google says it does not track opens and that low open rates do not necessarily indicate poor deliverability (`C-MEAS-02`).
- **Link scanning:** Microsoft Defender Safe Links scans URLs before delivery and detonates unknown URLs in the background (`C-MEAS-03`, DELIV-15). Vendor and industry estimates of non-human clicks in B2B mail range from 20–80% (M3AAWG, based on unpublished data) to 87.3% (Omeda, Q1 2026) (`C-MEAS-04`).
- **Redirects and tracking domains:** link tracking rewrites URLs through a redirect domain. This adds a domain the recipient does not recognize, and it creates shared-reputation exposure when the domain belongs to a tool. Two vendors observed higher reply rates with tracking off (`C-COPY-16`). This is correlational; the mechanism is not established.
- **Recommendation:** for cold outreach, turn off open tracking, avoid link rewriting, and measure replies (see [`measurement_and_experimentation.md`](measurement_and_experimentation.md)).

## 9. Recommendations (proposed)

| # | Recommendation | Basis | Confidence |
|---|---|---|---|
| D1 | Publish SPF and DKIM (2048-bit) and an aligned DMARC record for every sending domain before sending anything; monitor DMARC reports | C-DEL-01, C-DEL-04, C-DEL-12 | High |
| D2 | Make complaints the main guardrail: aim for well under 1 per 1,000 delivered; pause on any cluster of complaints or blocks | C-DEL-02, C-DEL-03, C-DEL-10 | High |
| D3 | Verify addresses before sending, suppress every hard bounce permanently, and stop a campaign if bounces exceed about 2% | C-DEL-10, C-DATA-03 | High (suppression); Medium (2% figure, SES guidance) |
| D4 | Keep one tool-independent suppression list (opt-outs, bounces, complaints, objections) that is checked before every send and survives imports | C-PROV-03, LAW-01, C-LAW-05 | High |
| D5 | Ramp volume slowly with genuinely relevant, individually researched emails; stay far below mailbox ceilings | C-DEL-06, C-DEL-07 | High |
| D6 | Do not use warm-up networks, engagement simulation, domain or mailbox rotation, lookalike domains, or fake reply prefixes | C-DEL-05, C-DEL-07, C-DEL-08, C-DEL-09, C-DEL-11 | High (policy risk) |
| D7 | Turn off open and click tracking for cold outreach; evaluate on replies | C-MEAS-01, C-MEAS-03, C-COPY-16 | Medium |
| D8 | Add RFC 8058 one-click headers where tooling allows, even below bulk thresholds, and handle unsubscribes from automated GETs safely | C-MEAS-05, C-DEL-01 | Medium |

## Sources cited

| ID | Source | URL |
|---|---|---|
| DELIV-01 | Google, Email sender guidelines | https://support.google.com/a/answer/81126 |
| DELIV-02 | Google, Sender guidelines FAQ | https://support.google.com/a/answer/14229414 |
| DELIV-03 | Google, Postmaster Tools dashboards | https://support.google.com/a/answer/14668346 |
| DELIV-04, DELIV-05 | Yahoo Sender Hub | https://senders.yahooinc.com/best-practices/ ; https://senders.yahooinc.com/faqs/ |
| DELIV-06 | Microsoft, Outlook high-volume sender requirements | https://techcommunity.microsoft.com/blog/microsoftdefenderforoffice365blog/strengthening-email-ecosystem-outlook%E2%80%99s-new-requirements-for-high%E2%80%90volume-senders/4399730 |
| DELIV-07 | Microsoft, Outlook.com Postmaster | https://sendersupport.olc.protection.outlook.com/pm/services.aspx |
| DELIV-08 | Apple, Mail Privacy Protection | https://support.apple.com/guide/iphone/use-mail-privacy-protection-iphf084865c7/ios |
| DELIV-10 | RFC 8058 | https://www.rfc-editor.org/rfc/rfc8058.txt |
| DELIV-11 | RFC 9989 (DMARC) | https://www.rfc-editor.org/info/rfc9989 |
| DELIV-12 | RFC 5321 | https://www.rfc-editor.org/rfc/rfc5321.txt |
| DELIV-13 | M3AAWG Sender Best Common Practices (2026) | https://www.m3aawg.org/sites/default/files/doc_files/m3aawg-sender-best-common-practices-aug-27-2026--1-.pdf |
| DELIV-14 | M3AAWG, Nonhuman Interactions | https://www.m3aawg.org/sites/default/files/doc_files/nhi_nov_2020_doc.pdf |
| DELIV-15 | Microsoft Learn, Safe Links | https://learn.microsoft.com/en-us/defender-office-365/safe-links-about |
| DELIV-16 | Omeda, Bot Clicks in Email | https://www.omeda.com/resources/report/bot-clicks-in-email |
| DELIV-17 | Google Workspace sending limits | https://knowledge.workspace.google.com/admin/gmail/gmail-sending-limits-in-google-workspace |
| DELIV-18 | Exchange Online limits | https://learn.microsoft.com/en-us/office365/servicedescriptions/exchange-online-service-description/exchange-online-limits |
| DELIV-19 | Amazon SES enforcement FAQ | https://docs.aws.amazon.com/ses/latest/dg/faqs-enforcement.html |
| DELIV-20 | Twilio SendGrid IP warm-up | https://www.twilio.com/docs/sendgrid/concepts/reputation/warm-up-ip-addresses |
| DELIV-21 | Google Workspace AUP | https://workspace.google.com/terms/use_policy/ |
| DELIV-22 | Spamhaus SBL | https://www.spamhaus.org/blocklists/spamhaus-blocklist/ |
| DELIV-23 | Kondo et al. 2025 (TMA) | https://doi.org/10.23919/TMA66427.2025.11097004 |
| DELIV-24 | Tatang et al. 2021 (RAID) | https://doi.org/10.1145/3471621.3471842 |
| PROV-01, PROV-02, PROV-04, PROV-05, PROV-15 to PROV-17 | Provider policies | See [`provider_comparison.md`](provider_comparison.md) |
