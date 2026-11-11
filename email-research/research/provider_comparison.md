# Mailing platforms and providers

**All facts verified 2026-10-28** from official provider pages (pricing pages, terms, acceptable-use policies, help centers). Prices are in USD as displayed and **change often**. Re-check before relying on them. The full field-by-field table is in [`../data/providers.csv`](../data/providers.csv). "Not verified" means the page could not be accessed or did not show the fact. This is not an endorsement of any provider.

## 1. Headline finding

| Category | Cold B2B outreach allowed by policy? | Evidence |
|---|---|---|
| **A. Mailbox-based outreach and sequencing tools** | **Conditional.** Built for prospecting, but the customer is the legal sender and must comply with spam law. Some policies' consent wording conflicts with how the tools are marketed | `C-PROV-02` |
| **B. Permission-based email marketing platforms** | **No.** Purchased, rented, scraped or "publicly available" lists are prohibited and opt-in proof is required | `C-PROV-01` |
| **C. Transactional email APIs and SMTP** | **No.** Permission required; Resend explicitly prohibits "cold outreach" | `C-PROV-01` |

**Do not use category B or C providers for cold outreach.** Their policies prohibit it, and accounts can be terminated without refund. Kit, for example, may deny data export on enforcement closure (PROV-10).

## 2. Category A: mailbox-based outreach tools

These tools connect your own Google Workspace or Microsoft 365 mailboxes and automate sequences, reply detection and stop rules. Mail is still sent through the mailbox provider, so the Google and Microsoft acceptable-use policies and sending limits still apply ([`deliverability_and_infrastructure.md`](deliverability_and_infrastructure.md)).

| Provider | Policy on cold B2B (key wording) | Pricing and billing basis (as displayed) | Notable compliance features | Concerns |
|---|---|---|---|---|
| **Instantly** (PROV-01) | Conditional: the subscriber is the "sole 'sender' and 'initiator'"; for EU B2B, the subscriber must have a good-faith reason to believe the recipient has a demonstrated interest (e.g. job relevance), otherwise another legal basis is needed | Per workspace, by contacts and emails. Monthly: Growth $47 (1,000 contacts / 5,000 emails); Hypergrowth $97 (25,000 / 125,000); Light Speed $358 (100,000 / 500,000). Annual monthly-equivalents $37.6 / $77.6 / $286.3 | Unified inbox; stop on reply; webhooks (vendor blog) | List-Unsubscribe header is an **opt-in checkbox per campaign**; the warm-up network uses "read emulation" across a 1M+ account pool |
| **Smartlead** (PROV-02) | Contradictory: the T&C prohibit sending "unsolicited commercial electronic messages ... as defined by the Spam Laws" (the definition includes a consent-based law), while the product is marketed for cold email | Base $39/mo (6,000 sends); Pro $94 (90,000); Unlimited Smart $174; Unlimited Prime $379; annual about 17% less | Global block list API; vendor claims automatic RFC 8058 headers | Warm-up "auto-moving emails from spam folders" and "cloak[ing]" warm-up emails; get legal review of the terms |
| **lemlist** (PROV-03) | Conditional: third-party lists must follow local privacy law; an immediate, clear opt-out; sender identity in every message; generally no sending on behalf of third parties | Per user: Email $69/mo ($55 discounted); Multichannel $109 ($87) | Webhooks for replies, bounces and unsubscribes; cross-campaign opt-out sync | Agency use restricted; includes warm-up product |
| **Apollo.io** (PROV-04) | Conditional: may not violate CAN-SPAM, CASL or TCPA | Per user, annual: Free; Basic $49; Professional $79; Organization $119 (minimum 3 users); credits | One-click unsubscribe **enforced** under Sending protection; auto-stop on reply | Bounced contacts **can be emailed again after CSV/CRM re-import**; bundles a contact database (see the data report) |
| **Woodpecker** (PROV-05) | Restrictive wording: contacts "should have granted clear, explicit and provable consent" or an equivalent legal ground; published thresholds of bounces <8%, complaints <0.08%, opt-outs <1.4% | By emails sent: from $39/mo for 5,000 emails (help center); $35 elsewhere; annual "Save 33%" | Global blacklist status; reply and autoresponder detection; detailed webhooks | Inconsistent pricing pages |
| **Reply.io** (PROV-06) | AUP not verified | Email-volume track $59–$99/user/mo for 1k–5k active contacts | Not verified | Verify the AUP before use |
| **Outreach / Salesloft** (PROV-07) | AUPs not verified | No public pricing (per user, sales-led) | Not verified | Opaque pricing |

**What the category A policies have in common:** none of them shifts legal responsibility away from the sender. Eligibility gating, meaning who may lawfully be contacted, must happen in your own records and process, not in the tool.

## 3. Category B: permission-based marketing platforms

Use these for **opt-in** newsletters and nurture after a prospect has explicitly agreed to receive them.

| Provider | Policy (key wording) | Pricing and billing basis | Unsubscribe | Notes |
|---|---|---|---|---|
| **Mailchimp** (PROV-08) | Bans "purchased, rented, third-party, co-reg, publicly available data, or partner lists"; one-to-one commercial emails without consent count as spam | Per-contact tiers with send multipliers (Essentials 10×, Standard 12×, Premium 15×); USD list prices not reliably captured (geo-dynamic page); Free 500 sends/mo | One-click header plus link added automatically | — |
| **Brevo** (PROV-09) | Scraped, acquired or purchased lists are "strictly prohibited" for both marketing and transactional sends; proof of opt-in for every contact | By email volume: Starter from $9/mo; Standard from $18/mo; Free 300/day | Automatic List-Unsubscribe including one-click | Includes a transactional API under the same consent rules |
| **Kit** (PROV-10) | Permission-based only; purchased or scraped lists prohibited | Per subscriber: Free up to 10,000; Creator $33/mo billed yearly (1,000 subscribers) | Not verified | Export may be denied on enforcement closure |
| **MailerLite** (PROV-11) | No bought, scraped, or stale (more than 2 years) addresses | Comfort from $12/mo; Power from $25/mo; Free 250 subscribers | One-click on by default | — |
| **HubSpot** (PROV-12) | The marketing email tool requires verifiable permission; **one-to-one** sales emails may be used for introductions | Per seat plus contact tiers; Starter from $7–$20/seat/mo (toggle ambiguous); Professional about $800–$890/mo plus $3,000 onboarding | One-to-one emails include an unsubscribe link mapped to subscription types | Clear split between one-to-one and marketing |

## 4. Category C: transactional APIs and SMTP

Use these for receipts, notifications and product email, and for opted-in broadcasts on their dedicated broadcast streams.

| Provider | Policy | Pricing and billing basis | Events and suppression |
|---|---|---|---|
| **Amazon SES** (PROV-13) | Account review if emails "appear to be unsolicited"; may scan for unsolicited email | $0.10 per 1,000 emails; dedicated IP $24.95/mo; new pricing plans for accounts created from 2026-07-21 (plan prices not verified); legacy free tier closed to new customers | Account suppression list; SNS/Firehose events; bounce/complaint handling required; review at 5% bounces / 0.1% complaints |
| **Twilio SendGrid** (PROV-14) | No purchased or rented lists, or recipients who have not affirmatively consented; physical address and unsubscribe required | Email API Essentials from $19.95/mo; Pro from $89.95/mo; 60-day trial | Event webhooks; automatic one-click with subscription tracking |
| **Postmark** (PROV-15) | All lists must be permission-based; bulk mail only on Broadcast streams | From 10,000 emails: Basic $15, Pro $16.50, Platform $18/mo; Developer free 100/mo | Per-stream suppression; RFC 8058 on broadcasts; bounce and spam webhooks |
| **Mailgun** (PROV-16) | Third-party lists "absolutely prohibited"; explicit, provable consent for non-transactional mail; validation may not be used on purchased lists | Basic $15/mo (10,000); Foundation $35 (50,000); Scale $90 (100,000) | Webhooks; suppressions; thresholds of bounces ≤5% and complaints ≤0.08% |
| **Resend** (PROV-17) | "Unsolicited messages of any kind, including cold outreach, purchased lists, or scraped contact data" prohibited (re-verified directly) | Free 3,000/mo (100/day); Pro $20 (50,000); Scale $90 (100,000) | Suppression list with webhooks and CSV export; complaint <0.08%, bounce <4% |

## 5. Practical selection guidance (proposed)

| Need | Suitable category | Why |
|---|---|---|
| Low-volume, individually researched cold B2B emails to jurisdictions where they are lawful | Your own Workspace/M365 mailbox, optionally with a category A tool for sequencing and reply detection | Only category A policies contemplate cold outreach. Keep the suppression list and eligibility gating outside the tool |
| Sending to people who replied "yes, send me updates" | Category B | Opt-in exists |
| Product, account or transactional notifications | Category C | Purpose-built; consent model fits |
| Cold outreach through an ESP or transactional API | **None** | Prohibited by every category B and C policy checked |

**Selection checklist for any tool:**
1. Read the current AUP and terms.
2. Check that the one-click unsubscribe default is on.
3. Confirm suppression lists survive imports.
4. Confirm data export (portability).
5. Confirm webhooks exist for replies, bounces and unsubscribes.
6. Check whether open and link tracking can be turned off.
7. Note whether the tool pushes warm-up networks or multi-mailbox rotation. If it does, decline those features.

## 6. What could not be verified

- AWS AUP bullet text; SES plan prices.
- Mailchimp USD list prices.
- Smartlead and Woodpecker pricing pages (they render dynamically).
- Apollo's pricing page (prices taken from Apollo's own pages).
- lemlist terms of service.
- HubSpot anti-spam page.
- Reply.io, Outreach and Salesloft AUPs.
- Export capabilities for most category A tools.
- Feedback-loop handling for mailbox-based tools. These tools probably cannot receive ESP-style feedback loops; this is inferred.

See `verification_notes` in [`../data/providers.csv`](../data/providers.csv).
