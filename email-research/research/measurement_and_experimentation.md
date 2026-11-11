# Measurement and experimentation

**Scope:** metric definitions and denominators, distorted metrics, success metrics for B2B outreach, and how to test copy and mockups without confusing them with targeting and offer effects.
**Research date:** 2026-10-28. Claim IDs (`C-…`) → [`../data/evidence.csv`](../data/evidence.csv). Source IDs → [`../data/sources.csv`](../data/sources.csv).

## 1. Metric definitions (proposed standard)

Every rate must state its numerator, denominator, unit (contact or company) and observation window.

| Metric | Numerator | Denominator | Notes |
|---|---|---|---|
| **Sent** | Emails accepted by your sending system | — | Count per step and per contact |
| **Delivery rate** | Sent − bounced (hard + soft at end of window) | Sent | "Delivered" means accepted by the receiving server, *not* placed in the inbox |
| **Hard bounce rate** | Permanent (5xx) failures | Sent | Suppress immediately (DELIV-12, DELIV-13) |
| **Soft bounce / deferral rate** | Temporary (4xx) failures not resolved in window | Sent | Spikes signal rate limiting (DELIV-01) |
| **Complaint rate** | Spam reports (feedback loops, Postmaster data, explicit "this is spam" replies) | Delivered | Provider targets: <0.10% Gmail; <0.3% Yahoo (`C-DEL-02`, `C-DEL-03`). Low-volume cold senders often lack FBL data, so count explicit complaints manually |
| **Unsubscribe / opt-out rate** | Opt-outs (link, header, or "remove me" reply) | Delivered | Recorded per contact and permanent |
| **Reply rate** | Contacts with ≥1 human reply (excluding auto-replies and bounces) | Contacts delivered ≥1 email | Contact-level, sequence-level. Belkins uses replies/sent and Hunter uses per-recipient sequences, which are not comparable (`C-COPY-20`) |
| **Positive reply rate** | Replies coded as interested or requesting information | Contacts delivered | Needs a written coding guide and blind coding where possible |
| **Qualified conversation rate** | Conversations meeting pre-defined qualification criteria (e.g. confirmed problem, role, timeline, budget authority) | Contacts delivered | Forrester: qualified once "validated through human interaction" (`C-MEAS-09`, MEAS-10) |
| **Meeting booked rate** | Meetings scheduled | Contacts delivered | Also report per positive reply |
| **Meeting held (show) rate** | Meetings attended | Meetings booked | No credible public benchmark was found (gap) |
| **Conversion** | Opportunities/clients won | Contacts delivered (and per qualified conversation) | Long lag; attribute with care |
| **Negative outcome rate** | Complaints + opt-outs + hostile replies | Contacts delivered | Track alongside positive outcomes; harms are rarely measured (ACAD-11 is one of the few studies that does) |

## 2. Why opens and clicks are unreliable

- **Opens:**
  - Apple Mail Privacy Protection prefetches remote content on receipt "regardless of whether you engage" (`C-MEAS-01`, DELIV-08). Apple accounts for 62% of tracked opens in marketing data, including MPP opens that the vendor itself calls unreliable (`C-DES-06`, DES-06).
  - Classic Outlook blocks images by default, which *undercounts* opens (`C-DES-04`).
  - Google says it does not track opens and that low open rates do not necessarily indicate deliverability problems (`C-MEAS-02`).
- **Clicks:**
  - Security gateways scan and detonate links before or at delivery (`C-MEAS-03`, DELIV-15).
  - Estimates of non-human B2B click share range from 20–80% (M3AAWG, unpublished data) to 87.3% (one vendor, Q1 2026) (`C-MEAS-04`; DELIV-14, DELIV-16).
  - RFC 8058 exists because anti-spam software fetches header URLs automatically (`C-MEAS-05`).
- **Consequences:**
  1. Never use opens or clicks as success metrics, or to trigger follow-ups (an "opened, so send step 2" trigger is driven by bots).
  2. Unsubscribe endpoints must ignore automated GETs.
  3. Turning tracking off loses little real information. Two vendors associate it with higher reply rates (`C-COPY-16`).
- **The meaningful primary metric for cold B2B** is the **positive reply rate** (or qualified conversation rate). Hard bounces, complaints and opt-outs serve as **guardrail metrics** with pre-set stop thresholds.

## 3. Separating targeting, offer and design effects

Outreach results depend on at least four layers: **who** (segment), **what** (offer), **how** (copy and visual), and **infrastructure** (deliverability). Changing two layers at once makes the result uninterpretable.

| Design principle | How |
|---|---|
| **Randomize within a frozen target list** | Build and verify the eligible list first, then randomly assign contacts (or companies) to variants. Never let a person or a tool choose who gets which variant |
| **Change one layer per test** | E.g. copy test: same segment, same offer, same sender, same send window; only the email text differs |
| **Stratify (block) by segment** | Randomize within strata (industry × role × size × country) so that variants stay balanced; analyse per stratum and pooled |
| **Randomize at the company level when contacting several people per company** | Colleagues forward and discuss emails, which creates interference (a SUTVA violation). Use cluster randomization and cluster-aware analysis (`C-MEAS-07`; MEAS-08, MEAS-09) |
| **Hold sender and infrastructure constant, or randomize across them** | Sender identity changes response (`C-COPY-09`); mailbox reputation differs. Balance variants across mailboxes |
| **Interleave sending** | Send variants within the same hours and days so that time effects and reputation drift do not line up with one variant |
| **Keep a hold-out where ethical and useful** | For follow-up tests, a "no further email" arm measures what the follow-up itself adds |
| **Pre-register** | Write down hypothesis, primary metric, sample size, stopping rule and analysis before sending |

**Testing mockups specifically:**
- Compare (A) text-only with an offer to share a concept against (B) the same text plus a single labelled mockup (inline or hosted link).
- Keep the offer and claims identical, so that only the visual differs.
- A mockup takes research effort per prospect, which is itself a treatment ("effort signalling"). To isolate the visual, give arm A the same research depth and a written observation of equal specificity.
- Measure positive reply rate, negative outcome rate, and qualitative reply content, e.g. whether anyone felt misled or intruded upon.

## 4. Sample size and uncertainty

Reply rates in cold outreach are low, so tests need large samples to detect anything but big effects. The figures below are **my calculation**: a two-sided test of two proportions, normal approximation, α = 0.05, power 0.80, independent contacts (`C-MEAS-08`).

| Baseline vs variant | Relative lift | n per arm | Total |
|---|---|---|---|
| 1% vs 2% | +100% | 2,319 | 4,638 |
| 2% vs 3% | +50% | 3,826 | 7,652 |
| 2% vs 2.5% | +25% | 13,809 | 27,618 |
| 3% vs 4.5% | +50% | 2,518 | 5,036 |
| 5% vs 7.5% | +50% | 1,471 | 2,942 |
| 10% vs 15% | +50% | 686 | 1,372 |

- **Clustering:** with *m* contacts per company and intra-class correlation ICC, multiply by the design effect 1 + (m − 1) × ICC. For example, m = 3 and an assumed ICC of 0.05 gives ×1.10. The ICC is an assumption and should be estimated from your own data.
- **Precision of a single rate:** at a 3% reply rate, the 95% CI half-width is about ±1.9 points with 300 contacts and ±1.1 points with 1,000 contacts (my calculation). A pilot of a few hundred contacts **cannot** distinguish a 2% from a 4% campaign reliably.
- **Implications for small senders:**
  - Test only large, meaningful differences, such as a fundamentally different offer or a mockup vs no mockup, and run fewer tests.
  - Pool across waves with the same protocol.
  - Report confidence intervals, not just point estimates.
  - Treat qualitative reply analysis as a legitimate, complementary source of insight.
  - Consider Bayesian or sequential methods designed for continuous monitoring.

## 5. Stopping rules

- **Do not peek and stop.** Continuously monitoring a test and stopping when it "looks significant" makes p-values "wholly unreliable" (`C-MEAS-06`, MEAS-06). Either fix the sample size in advance, or use always-valid or sequential methods (MEAS-06). Many intuitive A/B rules promoted by vendors are misleading (MEAS-07).
- **Guardrail stops are different and *should* be immediate:** pause a variant or campaign on a complaint cluster, a bounce rate above about 2%, blocklisting, or any legal or ethical issue. Pre-define these thresholds.
- **Multiple comparisons:** with several variants or segments, adjust for multiple testing, or declare one primary comparison in advance.

## 6. Attribution

- Replies can come days or weeks later, through a different channel, or from a colleague. Use a fixed attribution window (e.g. 30 days after the last step) and count the contact or company as converted if any person there replies (company-level analysis).
- Website visits after an email cannot be cleanly attributed without tracking, and that tracking is itself polluted by scanners. Treat "self-reported source" in the conversation as supplementary evidence only.
- Long-cycle outcomes (contracts) are too rare to power tests. Optimize on qualified conversations and track downstream conversion descriptively.

## 7. Recommendations (proposed)

| # | Recommendation | Basis | Confidence |
|---|---|---|---|
| M1 | Primary metric: positive reply rate per contact delivered, with written coding rules; secondary: qualified conversation rate | C-MEAS-01 to C-MEAS-04, C-MEAS-09 | High |
| M2 | Guardrails: hard bounce, complaint, opt-out and negative-reply rates, with pre-set pause thresholds | C-DEL-02, C-DEL-10 | High |
| M3 | Never use opens or clicks as success metrics or triggers | C-MEAS-01, C-MEAS-03, C-MEAS-04 | High |
| M4 | Randomize within a frozen, verified list; one layer per test; stratify; cluster by company | C-MEAS-07, C-COPY-09 | High |
| M5 | Size tests in advance; expect to detect only large effects; report CIs | C-MEAS-08 | High |
| M6 | Fixed-horizon or sequential analysis; no optional stopping | C-MEAS-06 | High |
| M7 | Benchmark only against your own baseline, never vendor averages | C-COPY-20 | High |

A concrete plan is in [`../examples/experiment_plan.md`](../examples/experiment_plan.md).

## Sources cited

| ID | Source | URL |
|---|---|---|
| DELIV-08 | Apple, Mail Privacy Protection | https://support.apple.com/guide/iphone/use-mail-privacy-protection-iphf084865c7/ios |
| DELIV-14 | M3AAWG, Nonhuman Interactions | https://www.m3aawg.org/sites/default/files/doc_files/nhi_nov_2020_doc.pdf |
| DELIV-15 | Microsoft Learn, Safe Links | https://learn.microsoft.com/en-us/defender-office-365/safe-links-about |
| DELIV-16 | Omeda, Bot Clicks in Email | https://www.omeda.com/resources/report/bot-clicks-in-email |
| DES-06 | Litmus, client market share | https://www.litmus.com/email-client-market-share |
| MEAS-06 | Johari, Pekelis & Walsh, Always Valid Inference | https://arxiv.org/abs/1512.04922 |
| MEAS-07 | Kohavi, Tang & Xu 2020; Kohavi, Deng & Vermeer 2022 | https://doi.org/10.1017/9781108653985 ; https://doi.org/10.1145/3534678.3539160 |
| MEAS-08 | Ugander et al. 2013, graph cluster randomization | https://arxiv.org/abs/1305.6979 |
| MEAS-09 | Donner & Klar 2004, cluster randomization pitfalls | https://doi.org/10.2105/ajph.94.3.416 |
| MEAS-10 | Forrester; Salesforce funnel definitions | https://www.forrester.com/blogs/abm-and-sales-technology-using-demand-unit-waterfall |
| BENCH-02, BENCH-03 | Belkins; Hunter | https://belkins.io/blog/cold-email-response-rates ; https://hunter.io/the-state-of-cold-email |
