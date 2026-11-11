# Mockup guidelines

These apply to every proposal mockup you attach to an email. The formats and commands are in
[SETUP_AND_USAGE.md](../SETUP_AND_USAGE.md) (Step 10 and Reference E). A mockup illustrates a
proposal. It is never evidence, a deployed product, or the recipient's existing system.

## 1. Decide the product before drawing

Write these down in the draft's `mockups.description` before designing:

- **Proposed product:** name the type plainly, for example "customer quote-approval portal",
  "dispatch board for field crews", "online quote builder", "booking page".
- **Intended user:** who uses it (the recipient's customers, office staff, technicians, buyers).
- **One workflow grounded in evidence:** the steps must follow what the recipient's saved website pages
  say they do (their forms, process, policies, services). Cite the evidence IDs in `source_spec`, and keep
  anything you infer out of the picture.
- **Fit, not habit:** choose the product type for each recipient from the evidence. Do not default to the
  same portal, CRM, generic dashboard or website redesign for everyone. If the evidence supports no
  specific workflow, propose less, or send the email without a mockup.
- **Boundaries:** state what it is not (for example "not a CRM or ERP") and never claim knowledge of the
  recipient's internal software.

## 2. Design direction specific to the business

- Derive the visual direction from the recipient's verified brand (colours from their own website, their
  own names for things) and from the job the user is doing. Swapping a logo and a colour into a template
  is not enough.
- Composition should serve the workflow: clear hierarchy (what this is → status → the decision), a
  deliberate type scale, a consistent spacing grid, aligned columns, purposeful status colours, and
  controls that look like controls.
- Avoid decorative charts, KPI tiles, filler dashboard cards, stock-style device frames and tiny text.
- Fictional data must be plausible, consistent across views (same IDs, items, totals) and labelled as
  demo data inside every image, with "proposed" or "concept" visible. The importer refuses mockups whose
  image text and alt text do not say "demo".
- Reproduce evidence-supported policy wording faithfully. Never show an invented operational fact,
  testimonial, saving, result or feature as if it already exists.

## 3. Choose the layout

- **No mockup** (draft version 1): the email is text only. This is always a valid choice.
- **Desktop and mobile** (draft version 2) for a responsive product: the same product in two layouts.
  - Desktop (about 688 px wide): use the width on purpose, for example a summary column beside the
    main task. In email it is the overview; on phones it scales down to about 320–375 px.
  - Mobile (at most 300 px wide, shown 1:1): the readable detail. Text at least 12 px, primary actions
    at least 44 px tall, one comfortable vertical flow.
- **One concept** (draft version 3) only for a single-screen proposal. It must be phone-width (at most
  430 px) and needs a caption (`mockups.intro`).

## 4. Email and image must agree

- Every feature shown must be one the email proposes, and the email must not promise anything the image
  does not show. Keep both to the same product name.
- The HTML-only caption (`mockups.intro`) names the proposal and says the data is fictional, for example
  "Proposed: a customer quote-approval portal, shown on desktop and mobile — illustrative concept with
  fictional demo data."
- Alt text describes the proposal and the view, and contains "demo".

## 5. Build and inspect before calling it finished

- Draw with the allowlisted SVG subset (`rect`, `text`, `title`, literal `#rrggbb` colours, Arial), as in
  `examples/mockup-desktop.example.svg` and `examples/mockup-mobile.example.svg`. Keep the script or file
  you drew it with as the editable source.
- Render it with `concept-raster` after import. Never send an unrendered or unviewed design.
- Look at the exported PNGs at full size, then at their email display size: desktop and phone widths
  (375 and 430 px), with images shown and blocked. Check for no horizontal overflow, legible mobile text
  and controls, no clipped or overlapping text, and consistent data between views.
- Keep a note of what you checked next to the package. Browser previews are not email-client tests.

## 6. Generated concepts (AI concepts page)

The same rules apply to generated concepts; the application enforces the mechanical ones and you
judge the rest.

- Choose the pages the proposal relies on and describe the solution in your own words. Read the brief:
  observed facts (with quotes), proposed features and fictional demo data are shown separately. Do not
  approve a concept whose product type or workflow the evidence does not support.
- The pictures carry one discreet "Proposed concept · illustrative demo data" caption. They never say
  they were made with AI and never name a model or provider; neither may the email, caption or alt
  text (imports refuse it). Provenance stays in the internal generation record.
- A generated picture (one per design, in a media slot) must show this business's kind of work and
  contain no text, logos, watermarks, badges or recognisable people; the picture is re-encoded in an
  isolated renderer and reviewed with the rendered views. If it was refused or failed, a plain panel is
  shown and the revision says why.
- Look at the rendered previews at their email size and request changes in plain language; each
  request is a new revision and earlier ones stay as they were. Approve only the exact revision you
  inspected, then write or refine the email draft for it, take both into the composer, edit the text
  as needed and render the package pictures as usual.
