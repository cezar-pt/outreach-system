# Mockup design briefs (generic)

> **Status of the evidence:** no controlled study was found on whether tailored mockups increase qualified replies in cold B2B email (`C-DES-11`, gap G2). These briefs combine **well-supported constraints** (image blocking, accessibility, mobile legibility, security norms, honesty rules) with **untested hypotheses** about persuasion. Each brief separates the two. Use the briefs to design *test variants* ([`experiment_plan.md`](experiment_plan.md)), not as proven practice.
> No graphics are produced here. Recipients and businesses in the scenarios are fictional.

## Common rules for every mockup

| Rule | Basis | Confidence |
|---|---|---|
| The email text states the observation, the concept and the value; the image only illustrates | Images blocked or hidden for unknown senders (`C-DES-04`); text-in-image spam pattern (`C-DES-10`) | High |
| Descriptive alt text: what is shown and why it matters | Accessibility (`C-DES-03`) | High |
| A visible label: "Illustrative concept based on your public website — not a finished design and not affiliated with you" | Avoid misleading impressions (`C-LAW-01` deceptive-content risk; `C-DES-07` intrusiveness) | Medium |
| No real customer data, no invented metrics, no fake reviews, no implied existing relationship | Honesty and legal requirements | High |
| Use only the recipient's public, business-relevant material; no personal data | Personalization-paradox evidence (`C-DES-07`); GDPR minimization | Medium |
| Keep the email's HTML code lean, well under Gmail's ~102 KB clipping threshold | Gmail clipping is measured on message code, not on remotely hosted image files (`C-DES-05`); whether inline `cid:` image bytes count is undocumented (gap G16) | Medium |
| Size the image for its **display** width (e.g. ≤ 600 CSS px on desktop, shrinking on phones); a source of up to 2× the display width improves sharpness but does not enlarge text. Keep the file small for download speed | Mobile legibility and loading (inference); not a clipping rule | Low (design inference) |
| Or link to a hosted preview instead of embedding | Link-scanner noise (`C-MEAS-03`); privacy | Medium |
| No attachments | Security guidance (`C-DES-09`) | High |
| Hosted previews: own domain, unguessable URL, `noindex`, expiry, minimal logging, a removal contact | Link-scanner noise (`C-MEAS-03`); privacy | Medium |
| Position in a sequence is a test variable. Follow-up or after a positive reply is the conservative choice; first touch is a valid test arm when the text stands alone | No placement study found (gap G3). `C-DES-02` and `C-COPY-04` are indirect and do not test placement | Hypothesis |

---

## Brief 1: Single focused "before → after" crop of one page section

- **What to show:** one section of the recipient's own public page (e.g. the contact or booking area) next to a redesigned version of *that section only*. Two panels, the same crop size, a short label under each ("Today", "Concept").
- **Business problem communicated:** one specific friction the sender observed. For example, booking requires a phone call, or a primary action is hidden below the fold on mobile.
- **Level of detail:**
  - Low to medium.
  - Real layout structure, realistic but generic copy.
  - Placeholder content clearly marked; no pixel-perfect brand reproduction.
  - Show the idea, not a finished deliverable. This also limits the unpaid "spec work" (DES-16).
- **Surrounding copy must explain:**
  1. what was observed and where (URL, date checked);
  2. what the concept changes;
  3. why it matters for the business, stated as a hypothesis ("could make it easier to…"), never as a promised outcome;
  4. that it is illustrative;
  5. one low-commitment question.
- **Mobile and accessibility:**
  - On phones, stack the panels vertically, not side by side.
  - Minimum legible text in the image of about 14 px equivalent at display size (source pixels ÷ scale factor; a 28 px label in a 2× source displays at about 14 px).
  - Alt text describing both panels.
  - High contrast.
  - The caption repeats the key point in text.
- **When in the sequence (hypothesis):** step 2 (value-adding follow-up), or in reply to interest. Test against a text-only step 2 of equal specificity. A first-touch arm is also testable.
- **Evidence vs hypothesis:**
  - *Supported:* the rendering, accessibility and honesty constraints above.
  - *Hypothesis:* that a concrete visual of the recipient's own page increases positive replies relative to an equally specific written description.

## Brief 2: Mobile-view concept (single phone frame)

- **What to show:** one phone-sized screenshot-style concept of the recipient's key page as it could appear on mobile, with the primary action visible above the fold.
- **Business problem communicated:** visitors on phones cannot easily take the main action (call, book, request a quote).
- **Level of detail:**
  - Medium.
  - A single screen, no device-frame ornamentation needed.
  - No multi-device collage: it shrinks to illegibility on a phone and adds weight.
- **Surrounding copy must explain:** how the observation was made ("checked on a phone on [date]"), what the concept moves or adds, and that it is illustrative.
- **Mobile and accessibility:**
  - A tall image must still be legible at ~320–400 px viewport width.
  - Keep the file small for download speed. This is unrelated to Gmail's ~102 KB clipping threshold, which applies to the message code (`C-DES-05`).
  - Alt text describes the screen and the moved element.
- **When in the sequence (hypothesis):** follow-up, or after interest.
- **Evidence vs hypothesis:**
  - *Supported:* image blocking (`C-DES-04`). *Design inference:* mobile legibility constraints.
  - *Unknown:* the true share of B2B recipients reading on mobile (gap G11). *Hypothesis:* a mobile-specific concept is persuasive for businesses whose own customers are mostly on mobile.

## Brief 3: Hosted multi-screen preview (link, not inline)

- **What to show:** on a private web page, 2–4 screens (e.g. desktop and mobile, or a three-step flow) with short annotations. In the email, at most one small thumbnail, or none.
- **Business problem communicated:** a workflow problem that one image cannot show. For example, a customer request currently takes three manual steps.
- **Level of detail:**
  - Medium to high on the page, low in the email.
  - Annotations explain each step in text.
  - All data is visibly fake ("Sample customer", "00.00").
- **Surrounding copy must explain:** what the preview contains, that it needs no sign-up or download, that it is illustrative, and that the preview can be deleted on request.
- **Mobile and accessibility:**
  - The page is responsive and has real HTML text rather than image-only content.
  - Images on it have alt text.
  - Keyboard-navigable; no autoplay.
- **When in the sequence (hypothesis):** after a positive reply (preferred), or as a link-variant test arm. Expect click metrics to be inflated by link scanners (`C-MEAS-03`, `C-MEAS-04`). Measure replies.
- **Evidence vs hypothesis:**
  - *Supported:* a link is lighter and safer than an attachment (`C-DES-09`); clicks are unreliable.
  - *Hypothesis:* a richer preview helps convert already-interested prospects into qualified conversations. Its effect on cold first touch is untested (gap G4).

## Brief 4: Annotated "current state" screenshot (no redesign)

- **What to show:** a cropped screenshot of the recipient's public page with 1–2 numbered callouts marking the observed issue. No redesign at all.
- **Business problem communicated:** makes an observation concrete and verifiable, without producing unpaid design work and without "copying" the brand into a new design.
- **Level of detail:** low; a crop plus callouts.
- **Surrounding copy must explain:** each callout in words, and why it matters, framed as a suggestion with no criticism of the recipient. Note the capture date (pages change).
- **Mobile and accessibility:** a single small crop; the callout text is repeated in the email body; alt text.
- **When in the sequence (hypothesis):** step 2, as a lower-effort alternative to Brief 1. This is a useful control arm: it separates "a visual is present" from "a redesign concept is present".
- **Evidence vs hypothesis:**
  - *Supported:* specificity and relevance help (`C-COPY-03`, `C-COPY-15`).
  - *Hypothesis:* the annotated crop reads as helpful rather than critical. Monitor negative replies.

## Brief 5: Workflow diagram (process, not pixels)

- **What to show:** a simple three-box diagram: "Today: phone call → manual entry → callback" vs "Concept: online request → automatic entry → confirmation".
- **Business problem communicated:** an operational inefficiency for businesses where the value is in the process rather than in the look of a page (e.g. logistics, wholesale, services).
- **Level of detail:** very low; generic shapes, plain labels, no brand imitation.
- **Surrounding copy must explain:** how the "today" process was inferred, from public information only, and phrased tentatively ("It looks like…"); what changes; one question.
- **Mobile and accessibility:** vertical layout; large text; alt text that spells out both flows; or render the diagram as plain text arrows inside the email, with no image at all.
- **When in the sequence (hypothesis):** step 2, or after interest. It can also replace a page mockup when the observed problem is not visual.
- **Evidence vs hypothesis:**
  - *Supported:* a text-equivalent version works even with images blocked.
  - *Hypothesis:* process-level framing fits operations-focused buyers better than page visuals. Stratify any test by industry.

---

## Choosing a brief

| Observed problem | Suggested brief | Fallback if images are risky |
|---|---|---|
| One page element blocks a key action | 1 or 4 | Plain-text description + offer to send the sketch |
| Mobile-specific friction | 2 | Text description of what a phone visitor sees |
| Multi-step workflow | 3 or 5 | Text-arrow diagram in the email body |
| Unsure whether a redesign is welcome | 4 | Ask: "Would a quick sketch be useful?" |
