# Prospect data and targeting

**Scope:** how to find relevant businesses and appropriate contacts; source quality, freshness, verification, deduplication and provenance; segmentation vs large generic lists; and why email verification is not permission. No prospect list was collected for this research.
**Research date:** 2026-10-28. Claim IDs (`C-…`) → [`../data/evidence.csv`](../data/evidence.csv). Source IDs → [`../data/sources.csv`](../data/sources.csv).

## 1. Three questions that must be kept separate

| Question | What answers it | What does **not** answer it |
|---|---|---|
| **Is this business a relevant prospect?** | Verified firmographics, an observed need, fit with the offer | That an email address exists |
| **Will an email to this address be delivered?** | Email verification (SMTP checks), recent bounces | Consent or legality |
| **May we lawfully email this person or entity, and is it acceptable under platform policy?** | Jurisdiction rules, entity type, consent records, existing-customer status, suppression list | Verification status, a public address, the industry, the country, the source URL ([`compliance_by_region.md`](compliance_by_region.md)) |

The UK ICO is explicit that bought-in lists need consent that "named your organisation" and that "generic consent covering any third party will not be enough" (`C-DATA-08`, DATA-15). Verification vendors check deliverability only (`C-DATA-03`). **Store these as separate fields with separate timestamps and sources.**

## 2. Data-source categories

| Category | Examples | Strengths | Limits / terms | Verified facts |
|---|---|---|---|---|
| **Public company registries** | SEC EDGAR (US), Companies House (UK), CVR (Denmark), OpenCorporates (aggregator) | Authoritative entity existence, legal form, status, officers | Rarely provide email or consent; rate limits; some flags restrict marketing use | EDGAR: 10 requests/second with a declared User-Agent; Companies House: 600 requests per 5 minutes; OpenCorporates: API key, share-alike terms on free keys (`C-DATA-06`, DATA-11) |
| **The company's own website** | Contact pages, team pages, service descriptions | First-hand evidence of the business and its public channels; good for observation-based relevance | A published address is **not** permission (CNIL and ICO; LAW-26, DATA-15); scraping at scale raises terms and SSRF/security issues | — |
| **Maps / places APIs** | Google Places | Discovering local businesses | Google Maps Platform terms prohibit scraping or saving business names, addresses or reviews outside the service; only latitude/longitude may be cached, for up to 30 days (archived 2025 service terms) | `C-DATA-04`, DATA-08 |
| **Professional networks** | LinkedIn | Role and tenure context | The User Agreement prohibits scraping with bots, scripts or plugins | `C-DATA-05`, DATA-10 |
| **Commercial B2B databases** | Apollo, ZoomInfo, and similar | Scale; contact-level data | Accuracy and decay claims are unaudited; the data supplier's lawful basis does not transfer to you; licence terms vary | DATA-03; PROV-04 |
| **Open data** | OpenStreetMap | Open licence | Share-alike licence obligations (not verified this session) | Gap |

**Danish note:** the Danish CVR register supports an "advertising protection" (*reklamebeskyttelse*) flag. Protected units may not be used for direct marketing. This was verified only through secondary sources (DATA-11) and should be checked against Erhvervsstyrelsen before use. Danish cold commercial email also needs prior consent regardless of the flag (`C-LAW-06`).

## 3. Freshness and decay

- The popular figure of "22.5% annual B2B data decay" is simply 2.1% per month compounded (1 − 0.979¹² ≈ 22.5%). It is attributed to MarketingSherpa, but **no original source could be located**; the oldest locatable carrier is a HubSpot page (`C-DATA-01`, DATA-01).
- A data vendor states that email addresses decay by about 3.6% per month and job titles by 2–3% per month, without methodology (`C-DATA-02`, DATA-03).
- *Low confidence in any specific rate.* The direction (contacts go stale within months) agrees with the verification vendors' statement that a status "can change at any time after it's checked" (DATA-06).
- **Practical rule (proposed):** record `verified_at` for every address and re-verify close to send time. Treat a role change (the contact left the company) as a stop condition.

## 4. Email verification: what it can and cannot tell you

| Status (vendor terms) | Meaning | Treatment (proposed) |
|---|---|---|
| Valid | The server accepted the recipient at check time | Deliverable *now*; still needs eligibility checks |
| Invalid | The server rejected the recipient | Suppress |
| Accept-all / catch-all | The server accepts every address, so the mailbox cannot be confirmed; "catch-alls bounce at about half your list's invalid rate" (NeverBounce rule of thumb, not data-backed) | Higher risk: cap the share per batch and watch bounces |
| Unknown | No definitive answer, often greylisting or security gateways (RFC 6647) | Not negative; retry later or skip |
| Role-based (info@, sales@) | A shared or functional mailbox | Lawful status varies by country (generic addresses are explicitly in scope in Denmark; usually corporate subscribers in the UK) |
| Disposable, spamtrap, abuse | Do not mail | Suppress |

Sources: `C-DATA-03`; DATA-04, DATA-05, DATA-06, DATA-07.

Mailgun's policy forbids using its validation service on non-consenting or purchased lists (PROV-16). Some verification services have their own consent conditions.

## 5. Deduplication and provenance (proposed practice)

No academic or official source sets standards for this. The practices below are derived from the legal and provider requirements:

- **Keep one record per legal entity** (registry ID where available) and one per contact. Deduplicate on normalized email, normalized domain, and registry ID.
- **Keep provenance per field:** source URL or dataset, retrieval date, and licence/terms. GDPR Article 14 requires telling the person "from which source the personal data originate" (`C-LAW-05`, LAW-09). The CNIL limits guessing ("reconstructing") professional addresses (LAW-26).
- **Separate the original evidence from any interpretation.** Store the observed fact, such as "website has no online booking", with its source and capture date, apart from any proposed opportunity.
- **Suppression is checked across all duplicates.** An opt-out from one address of a company is recorded against the person, and corporate opt-outs are recorded against the domain where appropriate. The ICO says "you should comply with a corporate subscriber's opt-out request" (LAW-20).

## 6. Segmentation and relevance vs larger generic lists

**What evidence exists:**
- **Experiments in adjacent categories:** salience and relevance raise response in surveys (questionnaire salience OR 1.73, ACAD-08). Personalization raises survey response (OR 1.24). Personalization is most effective when backed by a credible sender (`C-COPY-03`, `C-COPY-05`).
- **Permission marketing:** email frequency has non-linear effects on profitability, so more volume is not monotonically better (`C-DATA-07`, DATA-13).
- **Cold B2B vendor data (correlational):**
  - smaller campaigns had higher reply rates: under 50 recipients 5.8% vs 1,000+ 2.1% (`C-COPY-21`, BENCH-07);
  - Hunter shows a similar pattern (second-hand, not verified);
  - Instantly attributes top performance to "micro-segmentation" (BENCH-01).
- **Deliverability constraint:** complaint thresholds of 0.1–0.3% (`C-DEL-02`) mean generic, low-relevance volume puts the sending domain itself at risk, independently of reply rates.

**What has not been shown:** no controlled study in cold B2B compares a narrowly segmented list with a broad list while holding the offer and copy constant. Smaller campaigns may do better because their senders personalize more and pick better lists, so the observational pattern is confounded.

**Assessment:** the convergence of adjacent causal evidence, consistent vendor observations, and the deliverability constraint supports **narrow, relevance-based targeting** at *Medium* confidence.

## 7. Targeting by role and company size

- **Role:** choose the person who owns the problem the offer addresses. Reply rates vary by department in vendor data (`C-COPY-22`, *Low*). Contacting several people at one firm creates interference for experiments (`C-MEAS-07`) and raises complaint risk. Hunter's data (second-hand) shows lower reply rates with 3+ contacts per company.
- **Company size:** no reliable evidence was found on how company size affects reply rates to cold email (gap). For small businesses, the owner is often both the decision-maker and the reader of a generic inbox. In the UK, sole traders and ordinary partnerships are **individual subscribers** who need consent (`C-LAW-08`).

## 8. Recommendations (proposed)

| # | Recommendation | Basis | Confidence |
|---|---|---|---|
| T1 | Hold relevance, deliverability and eligibility as three independent fields with sources and timestamps; never infer eligibility from the other two | C-DATA-08, C-DATA-03, C-LAW-06, C-LAW-08 | High |
| T2 | Build prospect lists from first-hand, verifiable business evidence (registries, the company's own site) within each source's terms; do not scrape maps or professional-network data | C-DATA-04, C-DATA-05, C-DATA-06 | High |
| T3 | Re-verify addresses close to send time; treat catch-all and unknown as higher risk | C-DATA-01, C-DATA-03 | Medium |
| T4 | Prefer small, narrowly defined segments with a specific observed need over broad lists | C-COPY-03, C-COPY-21, C-DATA-07, C-DEL-02 | Medium |
| T5 | Check entity type (corporate vs sole trader / partnership) and recipient country before eligibility is set | C-LAW-06, C-LAW-08, C-LAW-10 | High |
| T6 | Record the source of every personal data item so it can be disclosed in the first message where GDPR applies | C-LAW-05 | High |
| T7 | Contact one person per company per experiment wave unless the test design is cluster-randomized | C-MEAS-07 | Medium |

## Sources cited

| ID | Source | URL |
|---|---|---|
| DATA-01 | HubSpot, Database Decay Simulation | https://www.hubspot.com/database-decay |
| DATA-03 | ZoomInfo, B2B data decay | https://pipeline.zoominfo.com/marketing/b2b-data-decay |
| DATA-04 | ZeroBounce status codes | https://www.zerobounce.net/docs/email-validation-api-quickstart/v2-status-codes |
| DATA-05 | NeverBounce result codes | https://www.neverbounce.com/help/result-codes |
| DATA-06 | Hunter verification FAQ | https://help.hunter.io/en/articles/15899247-email-verification-faqs |
| DATA-07 | RFC 6647 (greylisting) | https://www.rfc-editor.org/rfc/rfc6647 |
| DATA-08 | Google Maps Platform Terms | https://cloud.google.com/maps-platform/terms |
| DATA-10 | LinkedIn User Agreement | https://www.linkedin.com/legal/user-agreement |
| DATA-11 | SEC EDGAR access; Companies House API; OpenCorporates terms | https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data |
| DATA-13 | Zhang, Kumar & Cosguner 2017, *JMR* | https://doi.org/10.1509/jmr.16.0210 |
| DATA-15 | ICO, PECR email rules / marketing lists | https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/guidance-on-direct-marketing-using-electronic-mail/how-do-we-comply-with-the-pecr-electronic-mail-marketing-rules |
| LAW-09, LAW-20, LAW-26 | GDPR; ICO B2B; CNIL | See [`compliance_by_region.md`](compliance_by_region.md) |
| BENCH-01, BENCH-07, ACAD-08 | See [`email_copy_and_structure.md`](email_copy_and_structure.md) | |
