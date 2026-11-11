# Research plan and coverage checklist

Research date: 2026-10-28. Time budget: about 90 minutes (a cap, not a target).

## Objective

Find out which combinations of targeting, offer, copy, visual presentation, sending setup and follow-up practice have the best evidence behind them for producing **qualified B2B conversations**. Three email categories are kept apart:

1. **Cold B2B prospecting**: unsolicited one-to-one or one-to-few emails to business contacts with no prior relationship.
2. **Permission-based marketing/newsletters**: messages to people who opted in or are existing customers.
3. **Transactional email**: messages a user's action triggers, such as receipts, password resets and notifications.

## Method

| Workstream | Primary source types | Tools |
|---|---|---|
| Copy & structure | Peer-reviewed field experiments, survey-methodology experiments, preprints, vendor analyses (labelled) | Semantic Scholar, OpenAlex, arXiv, alphaXiv, Tavily |
| Visual design & mockups | Official client docs, accessibility reports, vendor tests (labelled), academic personalization/privacy research | Tavily, Semantic Scholar, OpenAlex |
| Deliverability | Mailbox-provider sender guidelines, RFCs, M3AAWG, provider docs | Tavily (extract official pages), Semantic Scholar/arXiv for measurement studies |
| Providers | Official pricing pages, acceptable-use policies, API docs | Tavily extract |
| Prospect data | Official API/terms docs, academic targeting/frequency studies, traced vendor claims | Tavily, Semantic Scholar, OpenAlex |
| Measurement | Statistics/experimentation literature, Apple/Microsoft docs | arXiv, Semantic Scholar, Tavily |
| Compliance | Legislation and regulators (FTC, eCFR, EUR-Lex, EDPB, ICO, legislation.gov.uk, Danish Consumer Ombudsman, Retsinformation) | Tavily extract |

The workstreams ran in parallel. Findings were recorded in `../data/sources.csv` and `../data/evidence.csv` and then cross-checked: a paper found through several tools counts as one source, and when several articles repeat one statistic they are traced back to that statistic's origin.

## Coverage checklist

- [x] Subject lines, preview text, openers, personalization
- [x] Length, readability, tone
- [x] Problem/offer/proof/credibility
- [x] CTA types (question vs direct; reply vs meeting vs link)
- [x] Links, calendar links, signatures, attachments, unsubscribe
- [x] Follow-up cadence and stopping conditions
- [~] Differences by industry/role/company size (thin evidence; see `evidence_gaps.md`)
- [x] Plain text vs HTML vs image-heavy
- [~] Tailored mockups (no direct experimental evidence; see `evidence_gaps.md`)
- [x] Image blocking, alt text, accessibility, mobile
- [x] Authentication, reputation, bounces, complaints, suppression
- [x] Volume/pacing, mailbox limits, warm-up claims
- [x] Tracking and measurement distortion
- [x] Provider comparison (3 categories, dated)
- [x] Data sources, decay, verification vs consent
- [x] Metrics, denominators, experiment design, sample size
- [x] US / EU-EEA / Denmark / UK compliance

`[~]` = covered, but the evidence is weak or indirect.
