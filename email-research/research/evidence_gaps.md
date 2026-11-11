# Evidence gaps and unresolved questions

**Research date:** 2026-10-28. This file lists what the research **could not establish**, why, and what would resolve it. Items marked 🧪 need real, controlled campaign experiments; see [`../examples/experiment_plan.md`](../examples/experiment_plan.md).

**Wording convention:** "not found" means *no applicable study was found in this search* (the tools and sources listed in § 2 and in [`research_plan.md`](research_plan.md)). It is not a claim that no such study exists anywhere.

## 1. Gaps in the evidence base

| # | Question | Status | Why it is unresolved | Resolution |
|---|---|---|---|---|
| G1 | Does any copy feature causally increase **qualified conversations** in cold B2B sales email? | No applicable peer-reviewed RCT was found in this search | The academic studies found cover survey invitations, permission marketing or audit studies; the vendors found publish only correlational data | 🧪 Own randomized tests |
| G2 | Do **tailored mockups** increase qualified replies, and do recipients find them useful, generic, misleading or intrusive? | No applicable empirical study was found in this search | Highly context-specific; no academic or vendor test with a disclosed method was located | 🧪 Mockup vs matched-effort text test plus reply coding for perceived intrusiveness |
| G3 | Should a visual go in the first email or a follow-up? | No applicable study was found in this search; both positions remain hypotheses | Only indirect considerations (image blocking, asset-free reply correlations, varied follow-ups), none of which tests placement | 🧪 Sequence-position test |
| G4 | Inline image vs hosted preview vs "reply to receive" | No applicable study of response was found in this search; mechanism evidence only (image blocking, link scanning) | No comparison located | 🧪 Three-arm test (large sample needed) |
| G5 | Question CTA vs direct CTA; reply vs meeting vs link ask | Vendor claims only; numbers unverifiable (Gong data in chart images) | No experimental study was found in this search | 🧪 CTA test |
| G6 | Optimal **number and spacing** of follow-ups, and their effect on complaints | Survey evidence (diminishing returns); vendor data conflicts (3 vs 4–7 steps) | Observational confounding | 🧪 Randomize sequence length; measure complaints per step |
| G7 | Email length and readability for cold B2B | Vendors disagree; no causal evidence was found in this search | Confounded with purpose | 🧪 Only if a large sample is available; low priority |
| G8 | Differences by industry, role and company size | One vendor's circular analysis | No study was found in this search | Stratify all tests; accumulate data |
| G9 | Effect of observation-based (firm-specific) vs token personalization | No causal evidence in legitimate outreach was found in this search | Phishing studies only | 🧪 Personalization-depth test |
| G10 | Effect of AI-drafted vs human-written outreach on replies and trust | Survey self-reports only | No study was found in this search | 🧪 With human review in both arms |
| G11 | True share of B2B prospects reading on mobile; client mix | Only marketing data with privacy-prefetch distortion | Opens are unmeasurable | Design for both; not resolvable via opens |
| G12 | Meeting show-rate benchmarks | None credible | Proprietary CRM data | Own data |
| G13 | Magnitude of bot clicks in B2B | 20–80% (unpublished) to 87.3% (vendor) | Opaque methods | Server-side bot filtering on own links if links are used |
| G14 | Contact-data decay rate | The widely cited 22.5%/yr is untraceable | Vendor claims without method | Measure bounce rates by data age |
| G15 | Whether warm-up networks actually improve inbox placement | No independent study was found in this search | Vendor claims only; policy risk | Not recommended to test (policy and ethics) |
| G16 | Do images embedded in the message (inline `cid:` MIME parts) count toward Gmail's ~102 KB clipping threshold? | Not documented in the sources checked; the vendor source defines the threshold by message code and excludes remotely hosted images | No official Google documentation of the threshold was found | Controlled send to an owned Gmail test mailbox, comparing clipped status with and without embedded images |
| G17 | Does genuine plain text (`text/plain` only) perform differently from simple-looking HTML in cold B2B? | No applicable study was found in this search; the vendor tests found compared simple-looking with designed emails | Formats are often conflated under "plain text" | 🧪 Format test with identical copy; only with a large sample |

## 2. Gaps in source access during this research

- **Abstracts not retrieved (paywalled or elided):** White et al. 2008 (DES-09) and Aguirre et al. 2015 (DES-10). Only title-level claims are used.
- **Partial text only:** Sahni et al. 2018 (ACAD-01) and Defau & Zauner 2023 (ACAD-02); the latter's sample sizes were not captured.
- **Second-hand only, therefore excluded from the claims:**
  - numeric versions of Gong's CTA results;
  - Hunter's recipients-per-campaign and contacts-per-company splits;
  - Belkins' earlier "one-touch 8.4%" figure;
  - the Munz et al. (ACAD-03) numbers.
- **Not checked:** Campaign Monitor and Klaviyo benchmarks; Loom and Hyperise; Proofpoint, Mimecast and Barracuda link-scanning documentation; OpenStreetMap ODbL; US state privacy laws; EU Member States other than DK, DE and FR.
- **Dynamic or unrendered pricing pages:** Mailchimp (USD), Brevo, Woodpecker, Smartlead, Apollo. Figures were taken from official help or secondary official pages, or marked "not verified".
- **Conflicting official statements:** Microsoft Outlook.com enforcement (reject vs junk); Google Postmaster Tools v2 dashboard changes (vendor-reported dates conflict).
- **Tool limitations:**
  - The alphaXiv MCP tool was not used substantively by the academic workstream.
  - arXiv keyword searches for cold or sales email returned little of relevance. Academic coverage relied mainly on Semantic Scholar, OpenAlex and publisher pages.
  - Several publisher pages (INFORMS, SSRN, SAGE, Taylor & Francis) returned empty extracts.
  - The GitHub MCP server failed to connect; it was not needed.

## 3. Duplicate-source handling

The same underlying study found through several tools or workstreams was merged into one source ID:
- Sahni et al. → ACAD-01;
- Defau & Zauner → ACAD-02;
- Apple MPP documentation → DELIV-08;
- Litmus market share → DES-06;
- M3AAWG NHI → DELIV-14;
- Safe Links → DELIV-15;
- Omeda → DELIV-16;
- FTC CAN-SPAM guide → LAW-01;
- ICO B2B guidance → LAW-20;
- the Gmail images help page → DES-04.

Vendor pages that re-publish other vendors' statistics (e.g. Woodpecker re-using Instantly's 3.43% and 42%) were not counted as independent confirmation.

## 4. Questions that must be answered by a competent professional, not by research

- Whether a specific message is "direct marketing" under Danish or German law (individual enquiry vs promotion).
- Which lawful basis and legitimate-interests balancing applies to a specific B2B data set under GDPR or UK GDPR.
- Contract interpretation of outreach-tool terms whose wording conflicts with their marketed use (e.g. Smartlead, Woodpecker).
