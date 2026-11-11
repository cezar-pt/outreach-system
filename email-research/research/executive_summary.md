# Executive summary

**Research date:** 2026-10-28. **Scope:** evidence on what makes B2B outreach email produce *qualified conversations*, covering copy, visuals, deliverability, providers, data, measurement and compliance in the US, EU/EEA (incl. Denmark) and UK. Confidence ratings are defined in [`../README.md`](../README.md#confidence-ratings). Claim IDs (`C-…`) → [`../data/evidence.csv`](../data/evidence.csv).

## The one-paragraph answer

The best-supported approach is **narrowly targeted, lawful, individually relevant, visually simple email from a real, fully authenticated sender**. It asks one low-commitment question, adds new information in one or two follow-ups, and stops on any reply, opt-out or bounce. Success is judged on **positive replies and qualified conversations**, with complaints and bounces as guardrails, because opens and clicks are now largely machine-generated. Tailored visual mockups are a promising **hypothesis but not an evidence-based practice**: no controlled study testing them in cold B2B outreach was found in this search. Whether a mockup belongs in the first email or a follow-up is also a hypothesis; image blocking, link scanning and intrusiveness risks are reasons to test placement explicitly, not evidence that a later position works better.

"Visually simple" is used deliberately. The vendor tests behind it compared simple-looking emails with designed HTML; they did not compare genuine plain text (a `text/plain`-only message) with simple-looking HTML. See the [terminology](../README.md#terminology).

## Strongest findings

Findings are grouped by the kind of support they have. **Verified** means directly documented in a primary official text, policy, standard or audit read for this pack, or a calculation shown in full. **Indirect** means causal evidence from an adjacent context (survey invitations, permission marketing, audit studies) or observational vendor data. **Hypothesis** means a reasoned proposal without direct evidence. Statements that something was not found refer to this search only.

### A. Verified findings

| # | Finding | Evidence | Confidence |
|---|---|---|---|
| 1 | **No applicable peer-reviewed randomized experiment on cold B2B sales email outcomes was found in this search.** All copy guidance below is therefore an inference from survey-invitation RCTs, permission-marketing experiments, audit studies and vendor correlations | [`evidence_gaps.md`](evidence_gaps.md) G1 | High (as a search result; it does not prove that no such study exists) |
| 6 | Opens are not evidence of reading (Apple prefetch; Google does not track opens), and many B2B clicks are security scanners | C-MEAS-01 to C-MEAS-04 | High (mechanism) |
| 7 | **The three mailbox providers checked (Gmail, Yahoo, Microsoft Outlook.com) set hard rules for mail to their consumer mailboxes**, which differ by provider: authentication (all three; SPF/DKIM/DMARC alignment for Gmail bulk senders and Microsoft >5,000/day); spam-rate limits (Gmail: target <0.10%, never ≥0.30%; Yahoo: <0.3%); one-click unsubscribe for bulk marketing (Gmail, Yahoo); and, in Gmail's guidelines, no purchased lists, no fake "Re:", no bursts. Other mailbox providers and corporate filtering gateways were not checked | C-DEL-01 to C-DEL-05 | High (for the providers checked) |
| 9 | **Every permission-marketing and transactional provider checked (ten, listed in `C-PROV-01`) prohibits purchased, rented or scraped lists and requires opt-in or consent** (one names cold outreach explicitly); the mailbox-based outreach tools checked allow it, conditionally, with the customer as legal sender. Providers not checked may differ | C-PROV-01, C-PROV-02 | High (for the providers checked) |
| 10 | **B2B email law differs sharply:** US = opt-out (B2B covered); UK = no consent for corporate subscribers but consent for sole traders/partnerships; Denmark and Germany = prior consent even for business and info@ addresses; France = legitimate interest for profession-relevant B2B. GDPR legitimate interest never overrides an ePrivacy consent requirement | C-LAW-01 to C-LAW-10 | High |
| 11a | Images may be blocked or hidden for unknown or suspicious senders (classic Outlook, Gmail); 99.88% of audited HTML emails have serious accessibility issues | C-DES-03, C-DES-04 | High (rendering/accessibility) |
| 12 | Published cold-email "average reply rates" (0.45% to 5.8%) are not comparable because their denominators differ; vendor benchmarks are not a valid yardstick | C-COPY-20 | High |
| 13 | Email verification only tests deliverability; it never establishes consent. Widely quoted data-decay rates (22.5%/yr) could not be traced to a method | C-DATA-01, C-DATA-03, C-DATA-08 | High |
| 14 | Sample sizes needed to detect realistic differences in reply rates are large (e.g. ~3,826 per arm for 2% → 3% at α = 0.05, power 0.80, independent contacts) | C-MEAS-08; [`measurement_and_experimentation.md`](measurement_and_experimentation.md) § 4 | High (arithmetic, under the stated assumptions) |

### B. Indirect evidence (adjacent context or observational)

| # | Finding | Evidence | Confidence |
|---|---|---|---|
| 2 | Personalization and salience causally raise response in survey invitations (pooled OR 1.24), but name tokens alone are unstable: a +20% open effect failed to replicate, and salutation effects needed a high-status sender | C-COPY-01 to C-COPY-05 | Medium |
| 3 | Sender identity causally changes cold-email reply rates in audit studies (professors, legislators, investors). Credibility matters, and manipulating identity is unlawful and against policy | C-COPY-09, C-LAW-01, C-LAW-03 | High (in those contexts) |
| 4 | Follow-ups raise response with sharply diminishing returns; varying their content helps (>+30% odds); send day/time shows no reliable effect | C-COPY-04, C-COPY-08, C-COPY-11 | Medium |
| 5 | Curiosity or blank subject lines do not help and increase refusals; wording that signals burden reduces response | C-COPY-06, C-COPY-07 | Medium |
| 8 | Warm-up networks that simulate engagement conflict with M3AAWG guidance and with acceptable-use clauses against evading filters; gradual ramping of real mail is the practice supported by the sources checked | C-DEL-07 to C-DEL-09 | High (that it is high-risk); prohibition partly inferred |
| 11b | Visually simple emails did at least as well as designed HTML in one vendor's permission-marketing tests (whose "plain-text" variants still carried hyperlinks and tracking pixels, so were simple-looking rather than genuine `text/plain`), and cold emails without links, images or attachments had slightly higher reply rates in another vendor's correlational data. Neither compares genuine plain text with simple-looking HTML | C-DES-01, C-DES-02 | Low–Medium |

### C. Hypotheses (no direct evidence found in this search)

| # | Hypothesis | Basis | Status |
|---|---|---|---|
| H1 | A tailored, clearly labelled mockup increases qualified replies compared with an equally specific written observation | None direct; `C-DES-11`, G2 | Untested; experiment E1 |
| H2 | A mockup works better in a follow-up (or after interest) than in the first email | Reasoning from image blocking (`C-DES-04`), C-DES-02 and C-COPY-04, none of which tests placement; G3 | Untested |
| H3 | Genuine plain text outperforms simple-looking HTML for cold B2B | None direct; 11b compares other things | Untested |

## Practical implications

1. **Eligibility before everything.** Decide per recipient country and entity type whether email is lawful at all. In Denmark and Germany, cold marketing email is not an option without documented consent.
2. **Fewer, better emails.** Small segments, a verified business-specific observation, one concrete offer, one question. Volume is limited by complaint thresholds, not by tool capacity.
3. **Plain, honest, identifiable.**
   - Real name, organization and postal address where required.
   - Plain opt-out line.
   - No tracking pixels, attachments or deceptive prefixes.
   - Say which format you mean: genuine plain text, or simple-looking HTML with a plain-text alternative.
4. **Visuals as a labelled experiment**, not a default asset. Placement (first touch vs follow-up) is part of what is being tested; a follow-up position is the more conservative choice given image blocking, not a demonstrated optimum.
5. **Measure what matters:** positive replies and qualified conversations per contact delivered, with randomized, pre-registered, company-level tests large enough to detect the effect.

## Uncertainty

- The largest uncertainties are mockup effectiveness, mockup placement, CTA type, sequence length and personalization depth. All need real experiments.
- Email length is an editorial choice: vendors disagree and no causal evidence on cold-email length was found (`C-COPY-17`, G7).
- Cold-email reply-rate levels vary by an order of magnitude between datasets. Treat any external number as context only.
- Legal questions remain fact-specific, e.g. whether an individual business enquiry is "direct marketing" in Denmark. Seek legal advice.
- Provider pricing and policies change frequently; all were verified on 2026-10-28.

## Priority actions

1. Build the eligibility rule table (US, UK, DK, DE, FR at minimum) and a permanent, tool-independent suppression list ([`compliance_by_region.md`](compliance_by_region.md)).
2. Authenticate sending domains (SPF, DKIM, aligned DMARC) and disable open and click tracking ([`deliverability_and_infrastructure.md`](deliverability_and_infrastructure.md)).
3. Define metrics and qualification criteria in writing ([`measurement_and_experimentation.md`](measurement_and_experimentation.md)).
4. Run the three priority experiments in [`../examples/experiment_plan.md`](../examples/experiment_plan.md):
   - **E1:** text-only vs text + one labelled mockup (follow-up position chosen as a design decision; position itself remains a separate hypothesis, H2);
   - **E2:** interest-question CTA vs direct meeting request;
   - **E3:** one vs two content-varied follow-ups.
