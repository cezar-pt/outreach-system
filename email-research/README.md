# B2B outreach email research pack

A **standalone, company-neutral** research resource on what makes B2B outreach email produce qualified conversations. It covers copy, visual mockups, deliverability, providers, prospect data, measurement and compliance (US, EU/EEA incl. Denmark, UK). The folder has no dependencies and contains no business-specific content, so it can be copied into any outreach project.

- **Research date:** 2026-10-28 (all access and verification dates).
- **Status:** a research synthesis, not legal advice and not a set of proven templates. Provider prices and policies change; re-verify before relying on them.

## Start here

1. [`research/executive_summary.md`](research/executive_summary.md): strongest findings, implications, uncertainty, priority actions.
2. [`research/evidence_gaps.md`](research/evidence_gaps.md): what is *not* known.
3. [`examples/experiment_plan.md`](examples/experiment_plan.md): how to find out.

## File map

| Path | Contents |
|---|---|
| `research/research_plan.md` | Research plan, methods, coverage checklist |
| `research/executive_summary.md` | Summary of findings and priority actions |
| `research/email_copy_and_structure.md` | Subject lines, openers, personalization, length, proof, CTAs, links, signatures, opt-out, follow-ups |
| `research/visual_mockups_and_email_design.md` | Plain text vs HTML, mockups, image blocking, accessibility, mobile, hosted previews |
| `research/deliverability_and_infrastructure.md` | Gmail, Yahoo and Microsoft requirements; authentication; bounces and complaints; pacing; warm-up; tracking |
| `research/provider_comparison.md` | Outreach tools vs marketing platforms vs transactional APIs: policies, pricing, features |
| `research/prospect_data_and_targeting.md` | Data sources and their terms, decay, verification vs permission, segmentation |
| `research/measurement_and_experimentation.md` | Metric definitions, open/click distortion, test design, sample size, stopping rules |
| `research/compliance_by_region.md` | US (CAN-SPAM), EU ePrivacy + GDPR, Denmark, UK PECR + UK GDPR, DE/FR contrasts |
| `research/evidence_gaps.md` | Unresolved questions, access limitations, duplicate handling |
| `data/sources.csv` | Source register (119 entries) |
| `data/evidence.csv` | Evidence table (77 claims) |
| `data/providers.csv` | Provider comparison (17 rows, verified 2026-10-28) |
| `examples/generic_email_examples.md` | 8 illustrative emails (fictional companies, placeholders) |
| `examples/mockup_design_briefs.md` | 5 mockup briefs, with evidence vs hypothesis separated |
| `examples/experiment_plan.md` | Pre-registration, randomization, sample size, stopping rules, reporting |

## Email categories (kept separate throughout)

| Category | Definition | Main rule sources |
|---|---|---|
| **Cold B2B prospecting** | Unsolicited one-to-one or one-to-few email to business contacts with no prior relationship | Electronic-marketing law per country; mailbox-provider policies; outreach-tool terms |
| **Permission-based marketing / newsletters** | Email to people who opted in (or existing customers under a soft opt-in) | The same, plus ESP acceptable-use policies |
| **Transactional** | Email triggered by a user's action (receipts, resets, notifications) | Provider policies; generally excluded from marketing rules |

Findings from one category are applied to another only with an explicit note on the limitation. Most causal evidence on email copy comes from **survey invitations** and **permission marketing**, not from cold B2B.

## Terminology

- **Positive reply:** a human reply expressing interest or asking for information (coded with a written guide).
- **Qualified conversation:** a conversation meeting pre-defined criteria, e.g. confirmed problem, decision role, intent to discuss.
- **Complaint rate:** spam reports ÷ delivered emails.
- **Hard bounce:** permanent (5xx) failure. **Soft bounce / deferral:** temporary (4xx) failure.
- **MPP:** Apple Mail Privacy Protection, which prefetches images and so fires open pixels automatically.
- **NHI:** non-human interactions, i.e. security scanners clicking or opening links.
- **SPF / DKIM / DMARC:** email authentication standards. **Alignment** means the From domain matches the authenticated domain.
- **One-click unsubscribe:** RFC 8058 `List-Unsubscribe` + `List-Unsubscribe-Post` headers.
- **Corporate vs individual subscriber (UK):** companies and LLPs vs sole traders and ordinary partnerships, under PECR.
- **Soft opt-in:** an exception that allows email marketing of similar products to existing customers, under conditions.
- **Eligibility:** whether a specific recipient may lawfully and acceptably be emailed. This is separate from relevance and from deliverability.
- **Genuine plain text:** a message whose only body is `text/plain`. It cannot contain images, styled links or tracking pixels.
- **Simple-looking HTML:** an HTML body made to look like a personal email (no template, default font), usually sent with a `text/plain` alternative. HTML-capable clients display the HTML part. Any email with an inline image is HTML. Vendor "plain text" tests often used this format.
- **Clipping threshold vs image size:** Gmail's ~102KB clipping threshold is documented (by an email vendor) as the size of the message *code*. Image file size is a separate consideration (legibility, loading); the two should not be traded against each other.
- **Source resolution vs display size:** an image's pixel dimensions vs the CSS width at which a client shows it. Legibility depends on display size.

## Evidence classes and absence statements

Findings are labelled as **verified** (primary official text, policy, standard, audit or shown calculation), **indirect** (causal evidence from an adjacent context, or observational vendor data) or **hypothesis** (no direct evidence). "Not found" or "no study" always means *no applicable study was found in this search*, never that none exists. Provider policies are stated only for the providers actually checked and named.

## Corrections log

- **2026-10-28 (post-review corrections):** absolute absence wording changed to "not found in this search"; executive findings grouped into verified / indirect / hypothesis; genuine plain text distinguished from simple-looking HTML (HubSpot's "plain-text" arm carried hyperlinks and tracking pixels, re-checked on the source page); Gmail's clipping threshold separated from image file size (re-checked on the source page) and a gap added for embedded images; mockup effectiveness and first-email vs follow-up placement restated as hypotheses; mailbox-provider and ESP statements limited to the providers checked. The sample-size calculations in `measurement_and_experimentation.md` § 4 were recomputed and are unchanged (two-sided two-proportion test, normal approximation, α = 0.05, power 0.80, independent contacts).

## How to read citations

- **Source IDs** (e.g. `ACAD-08`, `DELIV-01`, `LAW-14`) point to rows in `data/sources.csv`. Prefixes:
  - `ACAD` academic;
  - `BENCH` vendor benchmark;
  - `DES` design/visual;
  - `DELIV` deliverability;
  - `DATA` data/targeting;
  - `MEAS` measurement methods;
  - `LAW` law/regulator;
  - `PROV` provider policy/pricing.
- **Claim IDs** (always prefixed `C-`, e.g. `C-COPY-04`) point to rows in `data/evidence.csv`. They hold the exact finding, metric, value, population, sample size, period, source IDs, confidence, limitations and practical implication.
- The `role` column in `sources.csv` separates **evidence** sources (46: studies, benchmarks, audits) from **policy/reference** sources (73: laws, regulator guidance, provider terms and pricing, technical standards). The evidence sources are the substantive empirical base. Reference sources are cited only for what they state.
- Each report ends with a table of the IDs it cites and their URLs.

## Confidence ratings

Confidence describes how strongly the evidence supports a claim **for the stated context**. Transferring a finding from surveys or permission marketing to cold B2B lowers confidence.

| Rating | Meaning |
|---|---|
| **High** | Primary official text read directly (law, regulator, provider policy, standard); or a well-designed causal study or meta-analysis in the same context; or several independent sources agreeing; or a mechanism documented by the platform itself |
| **Medium** | Causal evidence from an adjacent context (survey invitations, permission marketing, audit studies); or consistent observational evidence from independent sources; or official sources with conflicting wording |
| **Low** | A single vendor's observational analysis, self-report surveys, partially verified figures, or a strong context transfer |
| **Very low** | Vendor claims without methodology ("up to 5×") or untraceable statistics |
| **Hypothesis** | No direct evidence; a reasoned proposal to be tested |

Labels used for study design:
- **controlled experiment / RCT** (causal);
- **audit field experiment** (causal; fictitious senders);
- **meta-analysis** (pooled causal);
- **observational** (correlational);
- **survey** (self-report);
- **preprint** (not peer-reviewed);
- **vendor** (commercially interested);
- **official documentation / policy / legislation** (normative).

**Sourced findings vs recommendations:** each report presents sourced findings first. Recommendations come in a separate final section, labelled "proposed", with their basis and confidence.

## How to reuse this folder

1. Copy the whole folder. All links are relative, and nothing depends on a parent project.
2. Before using it for a live decision, re-verify:
   - provider pricing and policies (`data/providers.csv`, column `date_verified`);
   - mailbox-provider requirements;
   - the legal sources for your recipient countries.
3. Add jurisdictions by extending `research/compliance_by_region.md` and adding `LAW-` rows to `data/sources.csv`.
4. To add evidence, append rows to `data/sources.csv` (stable new IDs; never renumber) and `data/evidence.csv` (new `C-` IDs). Count a study found through several tools or articles as **one** source.
5. Replace the placeholders in `examples/` with your own real, verifiable content. Never add invented results, testimonials or client names.
6. Record your own experiment results separately from this pack, and keep any contact data out of it.

## What this folder deliberately excludes

- No company branding, offers, signatures, credentials, campaign details or private data.
- No real prospect lists, contact data or lead CSVs.
- No API keys, tokens or secrets.
- No sending configuration, and no recommendations for evading spam controls, disguising identity, rotating mailboxes or domains, or bypassing provider limits.

## Method and tools

- **Academic discovery:** Semantic Scholar, OpenAlex and arXiv.
- **Web, official documentation, pricing and regulators:** Tavily search and extract.
- **Key vendor figures** (Hunter, Instantly, the Resend AUP) were spot-checked against their original pages.
- **Limitations:**
  - alphaXiv was not used substantively.
  - Several publisher pages returned empty extracts.
  - Some pricing pages render dynamically.
  - See [`research/evidence_gaps.md`](research/evidence_gaps.md) § 2.
