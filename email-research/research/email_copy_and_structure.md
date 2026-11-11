# Email copy and structure

**Scope:** subject lines, openers, personalization, length, offer and proof, calls to action, links and signatures, and follow-ups in **cold B2B prospecting**. Evidence from permission marketing and from survey invitations is used only when labelled, and its limits are explained.
**Research date:** 2026-10-28. Claim IDs (e.g. `C-COPY-04`) refer to [`../data/evidence.csv`](../data/evidence.csv). Source IDs (e.g. `ACAD-09`) refer to [`../data/sources.csv`](../data/sources.csv), and the source URLs are listed at the end.

## 1. What kind of evidence exists

| Evidence family | What it can tell us | Why it does not transfer cleanly to cold B2B |
|---|---|---|
| **Randomized email-marketing experiments** (ACAD-01, ACAD-02, ACAD-03) | Causal effects of copy features on opens and leads | The recipients had a prior relationship with the sender (permission lists), and the open metric is now distorted by privacy prefetching |
| **Survey-invitation RCTs and meta-analysis** (ACAD-08 to ACAD-14) | Causal effects of personalization, subject wording, reminders and timing on *response* | The request is non-commercial and recipients may value research. They are the closest causal evidence on "will a stranger answer?" |
| **Audit or correspondence field experiments** (ACAD-04 to ACAD-07) | Causal effects of sender identity and pitch content on replies to *cold, unsolicited* emails to professionals | The senders were fictitious and the asks were not sales offers. The investor studies (ACAD-06, ACAD-07) come closest to a cold business pitch |
| **Vendor platform analyses** (BENCH-01 to BENCH-07) | Large observational datasets of real cold B2B campaigns | Correlational. The vendors have a commercial interest, define their denominators inconsistently, and are not audited |

**Bottom line:** no applicable peer-reviewed randomized experiment measuring replies, meetings or pipeline from *cold B2B sales email* was found in this search (see [`evidence_gaps.md`](evidence_gaps.md)). Every recommendation below is therefore an inference from adjacent causal evidence combined with consistent observational patterns. Confidence ratings reflect that.

## 2. Findings by question

### 2.1 Subject lines

- **A curiosity gap does not help.** In a randomized experiment, cold research requests to academics and business owners with a *blank* subject line got no more response than informative or provocative subjects, and got more active refusals (`C-COPY-06`, ACAD-11). Causal, adjacent category. *Medium.*
- **Wording that signals a burden can hurt.** Putting "survey" in the subject reduced response (OR 0.81, 95% CI 0.67–0.97). An "Action Required" reminder showed no evidence of an effect (`C-COPY-07`, ACAD-08). *Medium.*
- **The effect of a name token is unstable.** Adding a first name raised opens by 20% and leads by 31% in randomized marketing experiments (`C-COPY-01`, ACAD-01). A 2023 replication found no positive effect, while a title-plus-surname variant raised opens by 11.8% (`C-COPY-02`, ACAD-02). The authors suggest first-name tokens have lost their novelty. *Medium for "unstable"; Low for any direction in cold B2B.*
- **Length (vendor data):** Hunter reports that 5–6-word subjects did best in its 2025 data (BENCH-03). This is correlational and from a single source. *Low.* No causal evidence on subject length or question-format subjects was found.
- **Gmail policy:** subjects may not start with "Re:" or "Fwd:" unless the message really is a reply or forward (DELIV-01). A fake reply prefix is also a misleading-subject risk under US law (`C-LAW-01`, LAW-03).

### 2.2 Preview text and opening line

- No experimental evidence on preview text in cold outreach was found (gap). Mechanically, most clients show the first characters of the body next to the subject. In a plain-text email, **the first sentence is the preview**.
- Survey evidence suggests that showing why the recipient specifically is being contacted ("salience") matters: in the postal-questionnaire meta-analysis, more interesting or salient questionnaires gave OR 1.73 (ACAD-08). Applying this to an opening sentence is an inference.

### 2.3 Personalization

- **Survey invitations:** personalization causally increases response. Pooled OR 1.24 (95% CI 1.17–1.32) across RCTs (`C-COPY-03`, ACAD-08). Up to +48% odds among junior scientists and engineers (`C-COPY-04`, ACAD-09). *High within surveys; Medium as a direction for cold B2B.*
- **A key moderator:** in one experiment, a personalized salutation helped only when the sender had high status (`C-COPY-05`, ACAD-10). An unknown vendor is not a high-status sender. Name tokens alone may therefore do little in cold outreach, and **relevance to the recipient's business** is more likely to be the active ingredient. *Medium (mechanism); hypothesis for cold B2B.*
- **Vendor data agrees:** two custom attributes in the body gave 5.6% vs 3.6% replies, and manually edited emails gave 5.2% vs 4.4% (`C-COPY-15`, BENCH-03). Woodpecker reports much larger gaps but publishes no methodology (BENCH-07). *Low–Medium.*
- **Perception risk:** personalization that feels unjustified or intrusive can trigger reactance. Relevance mediates the benefit, and intrusiveness moderates it (`C-DES-07`, DES-09 to DES-11). Explain *why* you are writing and use only business-relevant public facts.
- **AI personalization:** a small human-subjects study of LLM-researched *phishing* emails found click rates of 54% vs 12% for generic messages (`C-COPY-23`, ACAD-15, preprint, N=101). This shows that specific personalization is powerful and that it is a misuse risk. A vendor survey reports that 69% of decision-makers are bothered by AI-written outreach unless it feels human (`C-COPY-19`, BENCH-03, self-report). *Low.*

### 2.4 Length, paragraphs, readability and tone

- **No universal best length.** Vendors disagree: under 80 words (Instantly), 25–50 words (Lavender), and both 61–80 and 181–200 words doing well (Hunter) (`C-COPY-17`). All of this is correlational and confounded with purpose and sender skill. *Low.*
- In the survey literature, a shorter *questionnaire* (the task being asked of the recipient) raises response (OR 1.58 for shorter postal questionnaires, ACAD-08). That is evidence about the size of the ask, not about the length of the invitation email. No verified experiment on invitation-email length was found.
- Tone: Lavender reports that an "informative" tone reduces reply rates by 26% (BENCH-05). The analysis is circular and comes from one vendor. *Low.*
- **What can be said:** the first email should be readable on a phone without scrolling. It should state the relevance, the offer and the ask in a few short paragraphs. This is a design inference, not a measured optimum.

### 2.5 Problem statement, offer, proof and credibility

- **Sender identity and credibility causally change reply rates**, but the direction depends on the audience. Professors and legislators favoured some sender identities; investors favoured others (`C-COPY-09`, ACAD-04, ACAD-05, ACAD-06). *High that identity matters.* The practical lesson is to use a **real, verifiable sender**. Manipulating identity is deceptive and is prohibited by provider policy and by law (DELIV-01, LAW-01, LAW-08).
- **Type of proof:** investors responded to information about the founding team, not to traction or endorsement by lead investors (`C-COPY-10`, ACAD-07). Third-party social proof is not established as a lever. *Medium (narrow context).*
- **Offers and incentives:** a small non-monetary incentive did not raise response from a cold, commercially sourced professional list (`C-COPY-12`, ACAD-13). Emphasizing an incentive in the subject line was also null (ACAD-12).
- **Vendor patterns:** Instantly attributes top performance to "micro-segmentation, problem-focused messaging, frequent A/B testing" (BENCH-01). This is a correlational description from one vendor. *Low.*

### 2.6 Calls to action: question, direct ask, reply, meeting or link

- **No experimental evidence** compares a question CTA with a direct CTA, or a low-commitment with a high-commitment ask, in cold email (gap).
- **Vendor evidence:** Gong's text states that an "interest" CTA (e.g. "Open to learning more?") performs best for cold emails, while a specific time request works better later in the cycle (`C-COPY-18`, BENCH-04). The supporting numbers appear only in chart images and could not be verified. In Hunter's survey, decision-makers said they prefer open-ended CTAs to meeting requests (BENCH-03). *Low.*
- **Ask for a reply or for a link click:**
  - Clicks are heavily polluted by security scanners (`C-MEAS-03`, `C-MEAS-04`), so a "click here" CTA is hard to measure.
  - Links also add phishing-like risk signals (`C-DES-09`).
  - A reply is the cleanest signal of interest and builds sender reputation through real two-way conversation (inference).
- **A calendar link in the first email** asks for the highest commitment from someone with no relationship yet. No evidence for or against was found. Treat it as a test variant, not a default.

### 2.7 Links, signatures, attachments and unsubscribe

- **Attachments:** government security guidance tells users to be wary of unsolicited attachments (`C-DES-09`, DES-13, DES-14). Do not attach files to first-touch emails.
- **Links:** one vendor's data shows slightly higher replies with no links, images or attachments (1.30% vs 1.08%, `C-DES-02`, BENCH-06). *Low.* Use at most one link, on the sender's own domain, with visible destination text, and only where it serves the reader.
- **Tracking:** two independent vendors found higher reply rates with open tracking off (Hunter 7.4% vs 4.4%; Snov.io 2.36% vs 1.08%; `C-COPY-16`). The finding is correlational, but it agrees across two datasets and fits the fact that open data is unreliable (`C-MEAS-01`). *Low–Medium.*
- **Signature:** include a real name, role, organization and website. Under CAN-SPAM, commercial email to US recipients also needs a **valid physical postal address** (`C-LAW-01`). EU and UK rules require sender identity not to be concealed and a valid opt-out address (`C-LAW-03`, `C-LAW-08`).
- **Opt-out:**
  - CAN-SPAM allows an opt-out by reply email or a single web page, honoured within 10 business days (LAW-01).
  - GDPR requires the right to object to be presented explicitly at the first communication (`C-LAW-05`).
  - For bulk marketing, Gmail and Yahoo (two of the three mailbox providers checked) require RFC 8058 one-click unsubscribe headers; Microsoft's checked requirements recommend a working unsubscribe (`C-DEL-01`, `C-MEAS-05`).
  - A plain-language line ("If this isn't relevant, reply 'no' and I won't email again") meets the reply route. Add a List-Unsubscribe header where your tooling supports it.

### 2.8 Follow-up cadence, sequence length and stopping

- **Follow-ups help, with sharply diminishing returns.** A Cochrane review found electronic reminders raised response (OR 1.60, ACAD-08). In a sequential protocol, cumulative response went 19.1% → 28.9% → 37.2% → 39.3% → 42.0% over five contacts (`C-COPY-11`, ACAD-14). *Medium.*
- **Vary the content.** Changing the wording of reminders over time raised response odds by more than 30% (`C-COPY-04`, ACAD-09). *Medium.*
- **Vendor data on sequence length conflicts:**
  - Instantly: 58% of replies come from step 1 and 42% from steps 2–4, and it recommends 4–7 touches (`C-COPY-13`).
  - Hunter: three total messages did best, and three or more follow-ups averaged lower (`C-COPY-14`).
  - The likely reasons are confounding (worse lists get longer sequences) and different denominators. *Low–Medium.*
- **Timing:** randomized studies found no overall effect of day or hour (`C-COPY-08`). Weekend landing of reminders reduced participation in one panel (ACAD-14). There is no evidence-based "best send time".
- **Stopping conditions:** stop the sequence on any reply (including "not now"), an opt-out, a bounce, an auto-reply indicating departure, or a complaint. These follow from legal and provider requirements (LAW-01; `C-DEL-02`); they are not optimization findings.

### 2.9 Differences by industry, role, company size and relationship stage

- Evidence is thin. One vendor shows reply rates varying by department, from 3.4% (HR) to 6.8% (Sales) (`C-COPY-22`, BENCH-05; circular analysis). *Low.*
- The audit studies show that populations respond very differently: legislators replied at 56.5%, professors at 67% within a week, and cold physician survey lists at 6–11% (ACAD-05, ACAD-04, ACAD-12, ACAD-13). **Do not pool results across segments.** Stratify tests by industry and role.
- Relationship stage matters. Specific meeting-time CTAs reportedly work better *after* engagement (BENCH-04). Personalization helped more with a high-status, known sender (ACAD-10).

## 3. Conflicts and likely explanations

| Conflict | Likely explanation |
|---|---|
| First-name subject: +20% opens (ACAD-01) vs no effect (ACAD-02) | Novelty wore off as tokens spread; different populations; opens now distorted by privacy prefetching |
| Sender-identity direction differs across professors, legislators and investors | Audience norms and incentives differ (investors look for deal flow) |
| Sequence length: 4–7 steps (Instantly) vs 3 total (Hunter) | Observational confounding (weak lists get longer sequences); undefined denominators |
| Email length optimum differs across vendors | Purpose, audience and sender skill confound length; each vendor's user base differs |
| Reply-rate "averages" range from 0.45% to 5.8% | Different denominators (sends vs openers vs recipients) and populations (`C-COPY-20`) |

## 4. Recommendations (proposed, not proven)

These follow from the findings above. Confidence describes how strongly the *evidence* supports each recommendation for cold B2B. The scale is defined in [`../README.md`](../README.md#confidence-ratings).

| # | Recommendation | Basis | Confidence |
|---|---|---|---|
| R1 | Use a clear, informative subject line that names the topic. No curiosity gaps, fake "Re:", or manufactured urgency | C-COPY-06, C-COPY-07, C-DEL-05, C-LAW-01 | Medium |
| R2 | Make the first sentence say why *this* business is being contacted, based on a verified, public, business-relevant observation | C-COPY-03, C-COPY-04, C-COPY-05, C-COPY-15, C-DES-07 | Medium |
| R3 | Do not count on first-name tokens; test them only against a no-token control, measured on replies | C-COPY-01, C-COPY-02 | Medium |
| R4 | Keep the first email short enough to read on a phone. State the relevance, one concrete offer, and one low-commitment question | C-COPY-17, C-COPY-18 (weak); burden evidence ACAD-08 | Low |
| R5 | Ask for a reply, not a click or a calendar booking, in the first touch | C-COPY-18, C-MEAS-03, C-MEAS-04, C-DES-09 | Low–Medium |
| R6 | No attachments; at most one transparent link; no open-pixel tracking | C-DES-09, C-DES-02, C-COPY-16, C-MEAS-01 | Medium |
| R7 | Use a real sender identity with a full signature, a postal address where required, and a plain opt-out line in every email | C-COPY-09, C-LAW-01, C-LAW-03, C-LAW-05, C-LAW-08 | High (legal); Medium (performance) |
| R8 | Send 1–2 follow-ups that add new information. Stop on any reply, opt-out, bounce or complaint, and measure complaint and opt-out rates per step before adding more | C-COPY-04, C-COPY-11, C-COPY-13, C-COPY-14, C-DEL-02 | Medium |
| R9 | Do not optimize send day or time beyond avoiding weekend landings | C-COPY-08 | Medium |
| R10 | Stratify every test by segment (industry × role × company size) and do not compare with vendor benchmarks | C-COPY-20, C-COPY-22 | High |

Generic illustrations of these patterns are in [`../examples/generic_email_examples.md`](../examples/generic_email_examples.md).

## Sources cited

| ID | Source | URL |
|---|---|---|
| ACAD-01 | Sahni, Wheeler & Chintagunta 2018, *Marketing Science* | https://doi.org/10.1287/mksc.2017.1066 |
| ACAD-02 | Defau & Zauner 2023, *Marketing Letters* | https://doi.org/10.1007/s11002-023-09701-7 |
| ACAD-04 | Milkman, Akinola & Chugh 2015, *J. Applied Psychology* | https://doi.org/10.1037/apl0000022 |
| ACAD-05 | Butler & Broockman 2011, *AJPS* | https://doi.org/10.1111/j.1540-5907.2011.00515.x |
| ACAD-06 | Gornall & Strebulaev 2025, *Management Science* | https://doi.org/10.1287/mnsc.2024.4990 |
| ACAD-07 | Bernstein, Korteweg & Laws 2017, *J. Finance* | https://doi.org/10.1111/jofi.12470 |
| ACAD-08 | Edwards et al. 2023, Cochrane review | https://doi.org/10.1002/14651858.MR000008.pub5 |
| ACAD-09 | Sauermann & Roach 2013, *Research Policy* | https://doi.org/10.1016/j.respol.2012.05.003 |
| ACAD-10 | Joinson & Reips 2007, *Computers in Human Behavior* | https://doi.org/10.1016/j.chb.2004.12.011 |
| ACAD-11 | Sappleton & Lourenço 2016, *IJSRM* | https://doi.org/10.1080/13645579.2015.1078596 |
| ACAD-12 | So et al. 2018, *JMIR* | https://doi.org/10.2196/jmir.8561 |
| ACAD-13 | Cook et al. 2016, *JMIR* | https://doi.org/10.2196/jmir.6318 |
| ACAD-14 | Jezek et al. 2024; Lynn et al. 2023 | https://doi.org/10.1093/eurpub/ckae176 ; https://doi.org/10.1177/08944393231173887 |
| ACAD-15 | Heiding et al. 2024, arXiv preprint | https://arxiv.org/abs/2412.00586 |
| BENCH-01 | Instantly, Cold Email Benchmark Report 2026 | https://instantly.ai/cold-email-benchmark-report-2026 |
| BENCH-02 | Belkins, cold email response rates 2026 | https://belkins.io/blog/cold-email-response-rates |
| BENCH-03 | Hunter, The State of Email Outreach 2026 | https://hunter.io/the-state-of-cold-email |
| BENCH-04 | Gong, sales email tips | https://www.gong.io/blog/these-are-the-best-sales-email-tips-youll-read-in-2021 |
| BENCH-05 | Lavender, Cold Email Benchmark Report | https://lavender.ai/blog/the-cold-email-benchmark-report |
| BENCH-06 | Snov.io, cold email statistics | https://snov.io/blog/cold-email-statistics |
| BENCH-07 | Woodpecker, cold email statistics | https://woodpecker.co/blog/cold-email-statistics |
| DES-09 to DES-11 | Personalization reactance and paradox studies | See sources.csv |
| DES-13, DES-14 | CISA; UK NCSC suspicious email guidance | https://www.cisa.gov/news-events/news/using-caution-email-attachments ; https://www.ncsc.gov.uk/guidance/suspicious-email-actions |
| DELIV-01 | Google, Email sender guidelines | https://support.google.com/a/answer/81126 |
| LAW-01, LAW-03 | FTC CAN-SPAM guide; 15 U.S.C. 7704 | https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business |
