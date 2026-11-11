# Experiment plan (generic template)

> A reusable plan for testing outreach copy and visuals without confusing targeting, offer and design effects. Methods are explained in [`../research/measurement_and_experimentation.md`](../research/measurement_and_experimentation.md). **Run tests only on recipients who are lawfully eligible** ([`../research/compliance_by_region.md`](../research/compliance_by_region.md)). An experiment never creates permission to email.

## 0. Pre-conditions (all must be true before the first send)

- [ ] Eligibility rule applied per contact (country, entity type, consent/soft opt-in where required); ineligible contacts excluded *before* randomization
- [ ] Global suppression list checked (opt-outs, objections, bounces, complaints) and re-checked at send time
- [ ] SPF, DKIM and aligned DMARC verified on each sending domain
- [ ] Open and click tracking disabled; replies captured centrally
- [ ] Reply-coding guide written: positive / neutral / negative / opt-out / auto-reply / wrong person
- [ ] Qualification criteria written (e.g. confirmed problem + decision role + intent to discuss within a stated period)
- [ ] Guardrail stop thresholds set (see § 4)
- [ ] Pre-registration filled in (§ 5) and stored with a timestamp

## 1. Primary and guardrail metrics

| Type | Metric | Unit / denominator |
|---|---|---|
| **Primary** | Positive reply rate within 21 days of the last step | Companies (cluster) with ≥1 delivered email |
| Secondary | Qualified conversation rate within 45 days | Companies delivered |
| Secondary | Meeting booked rate | Companies delivered |
| Guardrail | Hard bounce rate | Emails sent |
| Guardrail | Complaint rate (explicit spam reports or complaints) | Emails delivered |
| Guardrail | Opt-out rate; negative reply rate | Contacts delivered |
| Qualitative | Themes in replies (useful / generic / misleading / intrusive) | All replies, coded blind to arm where possible |

## 2. Priority experiments

### E1. Does one labelled mockup in follow-up step 2 increase positive replies?

- **Hypothesis:** a step-2 follow-up containing one focused, clearly labelled concept image (Brief 1 or 4 in [`mockup_design_briefs.md`](mockup_design_briefs.md)) raises the positive reply rate, compared with a step-2 follow-up containing an equally specific *written* observation and an offer to share a sketch.
- **Why first:**
  - Visuals are the largest evidence gap (G2, G3).
  - Plausibly a large effect, which is the only kind small samples can detect.
  - High practical value.
- **Arms:**
  - A: text follow-up, same research depth, "Want me to send a quick sketch?"
  - B: the same text plus one inline labelled image (or B′: a hosted preview link, as a later test).
- **Held constant:** segment, step-1 email, sender, send window, offer, claims, sequence length.
- **Isolating the visual:** both arms get the *same per-prospect research*. Only the presence of the visual differs (a matched-effort control).
- **Extra outcomes:** negative and intrusiveness-themed replies; the share of A-arm recipients who accept the sketch offer (itself a positive signal).

### E2. Interest-question CTA vs direct meeting request (step 1)

- **Hypothesis:** a low-commitment interest question ("Is this something you're looking at?") produces more positive replies than a direct meeting request with proposed times. Qualified-conversation rates are compared to check that the extra replies are not low quality.
- **Basis:** vendor claims only (`C-COPY-18`); no experimental evidence (G5).
- **Arms:** A, an interest question; B, "Would a 15-minute call on [day] or [day] work?"
- **Held constant:** everything except the final CTA sentence.

### E3. One vs two content-varied follow-ups

- **Hypothesis:** adding a second, content-varied follow-up (step 3) increases cumulative positive replies without raising complaints or opt-outs above guardrails.
- **Basis:** survey evidence of diminishing but positive returns (`C-COPY-11`, `C-COPY-04`); conflicting vendor data (`C-COPY-13`, `C-COPY-14`) (G6).
- **Arms:** A, steps 1–2 then stop; B, steps 1–3 (step 3 = new information, then a final close).
- **Analysis:** cumulative outcomes at day 21 after each arm's last step; per-step complaint and opt-out rates.

### Later experiments (lower priority, larger samples needed)

- Inline mockup vs hosted preview link (G4).
- Firm-specific observation vs segment-level personalization (G9).
- AI-assisted vs fully human-written drafts, both human-reviewed (G10).
- Subject-line variants: only if very large samples are available, since effects are small (G7).

## 3. Randomization and sample size

- **Unit of randomization: the company.** All contacts at one company get the same arm, because colleagues interact (`C-MEAS-07`). Prefer one contact per company per wave.
- **Stratification:** randomize within strata of industry × role × company-size band × country, using a seeded random generator. Record the seed and the assignment table before sending.
- **Allocation:** 1:1. Interleave sends across arms within the same hours and mailboxes.
- **Sample size:** see the table in the measurement report (`C-MEAS-08`). For example, detecting 2% → 3% needs about 3,826 companies per arm at α = 0.05 and power 0.8. Detecting 5% → 7.5% needs about 1,471 per arm.
  - If the eligible population is smaller, treat the test as a **pilot**.
  - Report a 95% CI for the difference and code replies qualitatively.
  - Pool identical waves.
  - Do not claim significance from underpowered tests.
- **Clustering:** if more than one contact per company is used, inflate n by 1 + (m − 1) × ICC and analyse with cluster-robust methods.

## 4. Stopping rules

- **Fixed horizon:** analyse once, at the pre-registered sample size plus the follow-up window. Do not stop early because one arm "looks better" (`C-MEAS-06`). If interim looks are needed, use a pre-specified sequential method.
- **Guardrail stop (immediate, any time):** pause an arm or the campaign if any of the following occur:
  - hard bounce rate > 2% in a batch;
  - any complaint cluster: e.g. ≥ 2 explicit complaints per 1,000 delivered, set stricter than provider limits (`C-DEL-02`);
  - blocklisting or provider rejection codes (5.7.x);
  - an ethics or legal concern, e.g. replies reporting a misleading impression.
- **After a stop:** investigate and fix the cause, then resume as a *new* wave. Do not merge it with the stopped data.

## 5. Pre-registration template

```
Experiment ID:            [E1 / E2 / E3 / ...]
Date registered:          [YYYY-MM-DD]
Hypothesis:               [one sentence, direction stated]
Population & eligibility: [segment definition; countries; entity types; exclusions]
Unit of randomization:    [company]
Strata:                   [industry × role × size × country]
Arms:                     [A: ...; B: ...] (attach exact texts/images)
Held constant:            [sender, offer, step-1 copy, timing window, ...]
Primary metric:           [positive reply rate per company delivered, 21-day window]
Secondary metrics:        [...]
Guardrails & thresholds:  [...]
Target n per arm:         [n, with calculation and assumed baseline]
Analysis:                 [two-proportion test / cluster-robust regression; CI reported]
Stopping rule:            [fixed horizon at n; guardrail stops as listed]
Reply-coding procedure:   [coder(s), blind to arm? coding guide version]
Known risks:              [...]
```

## 6. Reporting template

| Field | Arm A | Arm B | Difference (95% CI) |
|---|---|---|---|
| Companies randomized | | | |
| Companies delivered ≥1 email | | | |
| Hard bounces (rate) | | | |
| Complaints (rate) | | | |
| Opt-outs (rate) | | | |
| Positive replies (rate) | | | |
| Qualified conversations (rate) | | | |
| Meetings booked / held | | | |
| Negative / intrusive-themed replies | | | |

Also report:
- deviations from the protocol;
- the stop events;
- the data-collection window;
- what was **not** learned (e.g. "underpowered for effects < +50% relative").
