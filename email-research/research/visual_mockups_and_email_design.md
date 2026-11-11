# Visual mockups and email design

**Scope:** plain text vs HTML vs image-heavy email; tailored mockups; inline images, attachments and hosted previews; mobile, accessibility and image blocking; recipient perception.
**Research date:** 2026-10-28. Claim IDs → [`../data/evidence.csv`](../data/evidence.csv). Source IDs → [`../data/sources.csv`](../data/sources.csv).

## 1. Evidence quality at a glance

| Question | Best evidence available | Type | Applies to cold B2B? |
|---|---|---|---|
| Simple-looking vs designed HTML | HubSpot A/B tests on its own lists (DES-01); its "plain-text" arm still had links and tracking pixels | Vendor controlled tests | Indirectly (permission marketing, pre-2021) |
| Genuine plain text (`text/plain`) vs simple-looking HTML | **None found** | n/a | **Gap** |
| Links/images and replies | Snov.io platform data (BENCH-06) | Vendor observational | Yes, but correlational |
| Tailored mockups | **None found** | n/a | **Gap** |
| Personalized video | Vidyard "up to 5x" (DES-12) | Vendor claim, no method | Untested |
| Image blocking | Microsoft and Google documentation (DES-03, DES-04) | Official docs | Yes (mechanism) |
| Accessibility | Email Markup Consortium audits (DES-02) | Industry audit | Yes (mechanism) |
| Intrusiveness | Personalization-paradox experiments (DES-09 to DES-11) | Academic experiments (consumer) | Indirectly |
| Attachments and links | CISA and NCSC guidance (DES-13, DES-14) | Official security guidance | Yes (recipient norms) |

There is a clear divide. Rendering, accessibility and security are documented well. Whether a visual increases *qualified replies* in cold B2B is **not established by any controlled study found in this search**. Everything about mockup effectiveness and mockup placement below is labelled as a hypothesis.

## 2. Findings

### 2.1 Genuine plain text vs simple-looking HTML vs designed or image-heavy HTML

Three formats are often lumped together as "plain text". They are technically different:

| Format | What it is | Can it carry images, tracking pixels, styled links? |
|---|---|---|
| **Genuine plain text** | A message with only a `text/plain` body (no HTML part) | No |
| **Simple-looking HTML** | An HTML body styled to look like a personal email (default font, no template), usually with a `text/plain` alternative. Clients that render HTML show the HTML part | Yes, including inline images and tracking pixels |
| **Designed / image-heavy HTML** | Templates, headers, buttons, multiple images | Yes |

A message with one inline image is necessarily HTML, however plain it looks.

- In HubSpot's own A/B tests, the simpler-designed email won every test. An HTML template with images had a 21% lower clickthrough rate and 51% fewer clicks than the "plain-text" version. In HubSpot's customer data, even a single image was associated with lower click rate (`C-DES-01`, DES-01).
  - The article states that its "plain-text" emails "had some formatting capabilities (hyperlinks, tracking pixels, etc.)" and were "as close to plain-text as we could while maintaining the ability to track opens and clicks". They were therefore **simple-looking emails, not genuine `text/plain` messages** (re-checked 2026-10-28).
  - These are vendor tests on permission lists, run before Apple's privacy changes.
  - The percentages are widely misquoted by third parties. Use the original.
  - *Low–Medium.*
- In cold outreach data, emails with no links, images or attachments had replies of 1.30% vs 1.08% (`C-DES-02`, BENCH-06). This compares the presence of assets, not MIME format. Correlational, from one vendor. *Low.*
- **Interpretation:** the two sources point the same way. Visually simple, personal-looking messages do at least as well as designed ones in these data. Neither source tests genuine plain text against simple-looking HTML, so that comparison remains a gap. A one-to-one business email that looks like a newsletter also signals bulk mail. That last point is an inference.

### 2.2 Images may not be seen at all

- Classic Outlook blocks automatic picture downloads by default. Newer Outlook versions download images unless the user or an administrator enables blocking (`C-DES-04`, DES-03).
- Gmail shows images by default, **but not when it considers the sender or message suspicious**. A first-contact cold sender is more likely to be in that group (`C-DES-04`, DES-04).
- Gmail clips messages above roughly 102KB behind "View entire message" (`C-DES-05`, DES-05). This threshold comes from email-vendor documentation and was not found in official Google documentation.
  - **What the threshold measures:** the source defines the size as the byte size of the message's *code*: text, link URLs, tracking code and the HTML that styles it. It states that changing image dimensions does not change that size, because the images are loaded from the vendor's servers.
  - **What it does not measure:** image file size. A large remotely hosted image does not trigger clipping by itself, and a small image does not prevent it. Whether Gmail counts images embedded in the message itself (inline `cid:` MIME parts) toward this threshold is **not documented in the sources checked** (gap G16).
  - Image file size matters for other reasons: download time on mobile connections, total message size, and any provider message-size limits (not researched here).
- **Implication:** a mockup embedded inline may be invisible to some recipients. The email must make complete sense with images off. Keep the HTML code lean to avoid clipping, and judge image file size separately.

### 2.3 Accessibility

- In 2026, 99.88% of about 376,000 audited HTML emails had serious or critical accessibility issues (`C-DES-03`, DES-02). No email client supports every accessibility feature tested.
- **Practical requirements if any visual is used:**
  - Put the message in real text; an image only illustrates it.
  - Give each image descriptive alt text that states what the image shows and why it matters.
  - Keep contrast sufficient.
  - Never put the key claim only inside an image. That is also a known spam pattern: image-spam classifiers reach 0.76–0.98 accuracy (`C-DES-10`, DES-17).

### 2.4 Mobile readability

- No current, verifiable share of B2B email read on mobile was found. Open-based client statistics are inflated by Apple prefetching: Apple accounts for 62.26% of tracked opens, including opens the vendor itself calls unreliable (`C-DES-06`, DES-06). Gong's often-repeated smartphone statistic has no stated source (BENCH-04).
- **Design implication:** assume both phone and desktop reading.
  - On a phone, a wide multi-screen composition shrinks to illegibility.
  - One focused crop with a single legible point is the safer default. This is a design inference, not a measured effect.
  - Distinguish **source resolution** (the image's pixel dimensions) from **display size** (the CSS width it is shown at). A 600 px-wide source shown at 300 CSS px halves every text size in it. Check legibility at the smallest display width the layout allows, not at source size; a 2× source improves sharpness on high-density screens but does not make small text larger.

### 2.5 Inline image vs attachment vs hosted preview link

| Option | Advantages | Risks | Evidence |
|---|---|---|---|
| **Attachment** (PDF or image) | Self-contained | Matches the unsolicited-attachment pattern that CISA and NCSC warn about; may be stripped or quarantined | C-DES-09 (High as guidance) |
| **Inline image** | Visible without clicking (if images load) | Blocked or hidden for suspicious senders; adds size; HTML structure; accessibility burden | C-DES-04, C-DES-05, C-DES-03 |
| **Hosted preview link** | Light email; full detail available; can be updated or removed | Link-scanner clicks pollute analytics; one more link; the recipient must choose to click; the page must be secure and noindex | C-MEAS-03, C-MEAS-04, C-DES-09 |
| **Offer to send ("Want me to send a screenshot?")** | No asset in the first touch; a reply is the signal | Adds a step | No direct evidence (hypothesis) |

### 2.6 Does a tailored mockup feel useful, generic, misleading or intrusive?

- **No empirical study of recipients' reactions to unsolicited tailored mockups was found** (`C-DES-11`).
- **Adjacent evidence:**
  - Personalization helps when it is relevant and hurts when it feels intrusive or unjustified (`C-DES-07`, DES-09 to DES-11).
  - A mockup built from someone's public website is highly personalized. Whether it reads as "they did homework" or as "they copied my brand" is untested.
  - Design bodies discourage unpaid spec work (DES-16). That is a professional norm on the *sender* side and says nothing about recipient response.
  - Highly specific, AI-researched messages are effective for phishing (ACAD-15). Recipients and filters may become more suspicious of unexpected, polished visuals bearing their own brand.
- **Misleading risk:** a mockup that looks like a live product, a finished deliverable or an existing client relationship can mislead. Label it clearly, for example "Illustrative concept based on your public website — not a finished design and not affiliated with you", and avoid implying results.

### 2.7 Captions and surrounding copy

- No study isolates captions in email. The accessibility evidence (DES-02) and the image-blocking evidence (DES-03, DES-04) imply that the **caption and surrounding text must carry the full value claim**. The visual is then supporting evidence, not the message.
- **A useful caption names:**
  - the specific observed problem;
  - what the concept changes;
  - why it matters for the business;
  - that it is illustrative.

### 2.8 First email vs follow-up (hypothesis only)

- No applicable study of a visual's position within a sequence was found in this search (G3).
- **Indirect considerations** (none of these tests placement):
  - Emails with no links, images or attachments had slightly higher replies in one vendor's correlational data (`C-DES-02`). This mixes all asset types and all sequence steps.
  - Images are more likely to be hidden from unknown senders (DES-04, `C-DES-04`); a prior exchange may change that, but this is not documented for cold sequences.
  - Varied follow-up content increases response in survey research (`C-COPY-04`), which makes a visual one candidate for "new information".
- **Competing hypotheses:**
  - *H-later:* text first, then a visual as the "new information" in a follow-up or after a positive reply.
  - *H-first:* a visual in the first email makes a specific observation concrete at the moment of first impression, when most replies to a sequence may occur.
  - Neither is supported over the other. The experiment plan tests the follow-up position as a design decision ([`../examples/experiment_plan.md`](../examples/experiment_plan.md)); a first-email arm is an equally valid test if image-off rendering is acceptable.

### 2.9 Video

- Vendor claims ("up to 5x reply rate", "95% retention") lack methodology or traceable studies (`C-DES-08`, DES-12). *Very low.*

## 3. Recommendations (proposed)

| # | Recommendation | Basis | Confidence |
|---|---|---|---|
| V1 | Default the first touch to a visually simple message with no attachments or tracking pixels; state whether it is genuine plain text or simple-looking HTML. Whether to include one image is a test decision (see V6) | C-DES-01, C-DES-02, C-DES-04, C-DES-09, C-COPY-16 | Medium (no attachments/tracking); Low (format choice) |
| V2 | If a visual is used, show one focused, legible crop that addresses one observed problem, checked at its smallest display width. No multi-device collage in email | C-DES-04 + mobile legibility inference | Low (design inference) |
| V3 | Prefer a hosted preview link or "reply and I'll send it" over attachments. Never attach files in cold email | C-DES-09, C-MEAS-03 | Medium (security norms); Low (performance) |
| V4 | The email text must convey the full value without the image; write descriptive alt text | C-DES-03, C-DES-04, C-DES-10 | High (rendering and accessibility) |
| V5 | Label every mockup as an illustrative concept; never imply a relationship, completed work or results | C-DES-07, C-DES-11, C-LAW-01 (misleading content) | Medium |
| V6 | Treat mockup placement as a test variable. A follow-up or after-interest position is the more conservative choice; a first-email position is a legitimate test arm if the text stands alone | C-DES-02, C-COPY-04 + gap G3 | Hypothesis |
| V8 | Keep HTML code lean to stay under Gmail's ~102KB clipping threshold, and size images separately for display legibility and download weight | C-DES-05 | Medium (threshold); Low (image-size guidance) |
| V7 | Treat video, personalized images and animated GIFs as untested; do not adopt them on vendor claims | C-DES-08 | High (that evidence is lacking) |

Detailed mockup briefs: [`../examples/mockup_design_briefs.md`](../examples/mockup_design_briefs.md).

## Sources cited

| ID | Source | URL |
|---|---|---|
| DES-01 | HubSpot, plain text vs HTML emails | https://blog.hubspot.com/marketing/plain-text-vs-html-emails-data |
| DES-02 | Email Markup Consortium, Accessibility Report | https://emailmarkup.org/en/reports/accessibility/2026 |
| DES-03 | Microsoft Support, classic Outlook picture downloads | https://support.microsoft.com/en-us/outlook/block-or-unblock-automatic-picture-downloads-in-classic-outlook-email-messages |
| DES-04 | Google Gmail Help, images on/off | https://support.google.com/mail/answer/145919 |
| DES-05 | Mailchimp Help, Gmail clipping | https://mailchimp.com/help/gmail-is-clipping-my-email |
| DES-06 | Litmus, email client market share | https://www.litmus.com/email-client-market-share |
| DES-09 | White et al. 2008, *Marketing Letters* | https://doi.org/10.1007/s11002-007-9027-9 |
| DES-10 | Aguirre et al. 2015, *J. Retailing* | https://doi.org/10.1016/j.jretai.2014.09.005 |
| DES-11 | de Groot 2022, *J. Interactive Advertising* | https://doi.org/10.1080/15252019.2022.2032492 |
| DES-12 | Vidyard, Video in Motion 2026 | https://www.vidyard.com/2026-video-in-motion-benchmark-report |
| DES-13 | CISA, email attachments | https://www.cisa.gov/news-events/news/using-caution-email-attachments |
| DES-14 | UK NCSC, suspicious emails | https://www.ncsc.gov.uk/guidance/suspicious-email-actions |
| DES-16 | AIGA Eye on Design, free pitching | https://eyeondesign.aiga.org/the-design-industry-needs-to-take-a-stand-against-free-pitching |
| DES-17 | Dredze et al. 2007, image spam classifiers | https://www.cs.jhu.edu/~mdredze/publications/image_spam_ceas07.pdf |
| BENCH-06 | Snov.io, cold email statistics | https://snov.io/blog/cold-email-statistics |
| ACAD-15 | Heiding et al. 2024 (preprint) | https://arxiv.org/abs/2412.00586 |
