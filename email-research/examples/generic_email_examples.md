# Generic B2B outreach email examples

> **These are illustrations, not proven winning templates.** They show patterns that the evidence in [`../research/`](../research/) supports to varying degrees, and they should be tested ([`experiment_plan.md`](experiment_plan.md)), not copied as-is.
> All companies are **fictional**. `[Bracketed]` items are placeholders. No real results, clients, testimonials or completed work are implied, and none should ever be added unless true and verifiable.
> **Check eligibility first.** Sending any of these unsolicited may be unlawful depending on the recipient's country and entity type (e.g. prior consent is required in Denmark and Germany, and for UK sole traders). See [`../research/compliance_by_region.md`](../research/compliance_by_region.md).

## Shared elements

These elements are used in every example:

```
Signature block
[Sender full name]
[Role], [Sender organization]
[Website]
[Valid postal address — required for US commercial email (CAN-SPAM)]

Opt-out line (plain language; reply-based opt-out is permitted by CAN-SPAM)
If this isn't relevant, just reply "no" and I won't contact you again.

Where GDPR / UK GDPR applies, add (first email):
I found your business email on [source, e.g. your website's contact page].
You can object to further emails at any time by replying "stop";
[link to privacy notice].
```

Technical defaults across all examples:
- visually simple: genuine plain text (`text/plain` only), or simple-looking HTML with a plain-text alternative when an image is included. The cited evidence compares simple-looking with designed emails, not these two formats with each other;
- no open pixel;
- no link rewriting;
- no attachments;
- List-Unsubscribe header where the tool supports it.

Basis: `C-COPY-16`, `C-DES-09`, `C-MEAS-01`, `C-LAW-01`, `C-LAW-05`.

---

## Example 1: Concise text-only introduction

**Approach:** short; one relevance statement, one offer, one interest question.
**Use when:** first touch; segment-level relevance is strong but no firm-specific observation is available.
**Evidence:**
- Informative subject (`C-COPY-06`).
- Low-commitment interest CTA (`C-COPY-18`, Low).
- Visually simple, with no assets (`C-DES-01`, `C-DES-02`; neither compares genuine plain text with simple-looking HTML).
- Length is not evidence-fixed (`C-COPY-17`).

```
Subject: Online booking for physiotherapy clinics

Hi [First name],

I work with small physiotherapy clinics on [specific service, e.g. setting up
online booking that syncs with the practice's existing calendar].

Is reducing phone-based booking something Kestrel Valley Physiotherapy is
looking at this year?

[Signature block]
[Opt-out line]
```

---

## Example 2: Observation-based personalized message

**Approach:** opens with a verified, public, business-relevant observation, says where it came from, and links it to one specific problem.
**Use when:** you have checked a fact on the recipient's own site.
**Evidence:**
- Personalization and salience raise response in surveys (`C-COPY-03`, `C-COPY-04`).
- Vendor data favours custom attributes and manual editing (`C-COPY-15`).
- Explaining *why* you are writing reduces intrusiveness (`C-DES-07`).

```
Subject: Quote requests on harbourline-roofing.example

Hi [First name],

I was looking at Harbourline Roofing's website and noticed the "Get a quote"
page asks visitors to call during office hours — there's no way to send
photos or details online.

For roofing jobs, customers often want to send pictures first. I help
contractors add a simple quote-request form that collects photos and job
details and drops them into the inbox they already use.

Would it be useful if I described how that might look for your site?

[Signature block]
[Opt-out line]
```

*Note:* the observation must be **true when sent**, checked by a person, and stored with its source and date. Do not use personal or private information.

---

## Example 3: Message containing one tailored mockup (inline)

**Approach:** one focused, clearly labelled concept image; the text carries the full message even if the image is blocked.
**Use when:** as a **test variant** (E1 in the experiment plan uses a follow-up position; placement is itself a hypothesis). No direct evidence was found that this outperforms text.
**Evidence:**
- Image blocking for unknown senders (`C-DES-04`).
- Accessibility (`C-DES-03`).
- Mockup effectiveness is a gap (`C-DES-11`).

```
Subject: A sketch of a booking page for Kestrel Valley Physiotherapy

Hi [First name],

Following up on my note last week. To make the idea concrete, I sketched what
a "Book an appointment" section on your homepage could look like:

[Inline image — displayed at ≤ 600 CSS px wide, legible at phone width; file kept small for loading. Gmail's ~102KB clipping limit concerns the HTML code, not this file]
  alt="Illustrative concept: a 'Book an appointment' panel on a physio clinic
       homepage showing three available time slots and a 'Choose a time'
       button."

Caption: Illustrative concept based on your public website — not a finished
design and not affiliated with your clinic. It shows how patients could pick
a slot without calling.

The idea: patients choose a time from your existing calendar, and you get a
confirmation in your inbox.

Worth a short conversation, or should I leave it here?

[Signature block]
[Opt-out line]
```

---

## Example 4: Message linking to a hosted preview

**Approach:** keeps the email light; one transparent link on the sender's own domain to a private, non-indexed preview page.
**Use when:** the concept needs more detail than one image, e.g. a desktop and mobile view.
**Evidence:**
- Links add scanner noise (`C-MEAS-03`, `C-MEAS-04`).
- Avoid attachments (`C-DES-09`).
- Response effect untested (gap G4).

```
Subject: Stock report concept for Ostara Wholesale

Hi [First name],

On your site, Ostara Wholesale's trade customers download a PDF price list.
I put together a short concept of a live stock-and-availability page for
trade customers instead.

You can see it here (no sign-up, nothing to download):
https://[your-domain]/preview/[unguessable-id]

It's an illustration only — built from your public product categories, with
placeholder numbers, not real data.

If it's not relevant, no problem. If it is, I'm happy to explain how it
would connect to your current system.

[Signature block]
[Opt-out line]
```

*Preview page hygiene:*
- `noindex`;
- no tracking beyond basic server logs;
- an expiry date;
- a "remove this preview" contact;
- placeholder data clearly labelled;
- no third-party trademarks beyond what is needed to show the concept.

---

## Example 5: Value-adding follow-up (no visual)

**Approach:** new, useful information rather than "just bumping this"; a different angle from the first email.
**Use when:** step 2, 3–7 business days after step 1, avoiding weekend landing.
**Evidence:**
- Varied reminder content (`C-COPY-04`).
- Diminishing returns (`C-COPY-11`).
- No send-time optimum (`C-COPY-08`).

```
Subject: Re: Quote requests on harbourline-roofing.example
          ← only acceptable because it is a genuine reply in the same thread

Hi [First name],

One more thought, then I'll leave it with you: many roofing customers
browse on their phones. On a phone, your quote page currently shows the phone
number but the "Call us" button is below the fold.

Even without any new form, moving that button up would make it easier to act
on. Happy to send a two-line description of the change if useful.

[Signature block]
[Opt-out line]
```

---

## Example 6: Final follow-up

**Approach:** brief, polite close that makes it easy to say "not now" or "no", and an explicit statement that no further emails will follow.
**Use when:** the last step (step 2 or 3 at most); stop afterwards.
**Evidence:**
- Diminishing returns and possible harm from extra contacts (`C-COPY-11`, `C-COPY-14`).
- Opt-outs are permanent (`C-LAW-01`).

```
Subject: Re: Online booking for physiotherapy clinics

Hi [First name],

I haven't heard back, so I'll assume online booking isn't a priority right
now — I won't email again about this.

If that changes, you can reach me at this address.

[Signature block]
```

---

## Example 7: Reply to a positive response (sharing the mockup after interest)

**Approach:** the visual is delivered *after* the recipient asked for it. This is a consent-like signal, and the image is more likely to display once a correspondence exists.
**Use when:** the recipient replied "sure, show me" to Example 2 or 5.
**Evidence:**
- Gmail hides images from suspicious senders (`C-DES-04`).
- The specific-time CTA fits a later stage (`C-COPY-18`).

```
Subject: Re: Quote requests on harbourline-roofing.example

Hi [First name],

Thanks — here's the concept I mentioned. It's an illustration based on your
public site, not a finished design:

[Inline image with alt text, or link to private preview]

What it does: visitors attach up to five photos and a short description; you
receive one email per request with everything in it.

If it's worth discussing, would Tuesday or Thursday afternoon suit for a
15-minute call? Or reply with a better time.

[Signature block]
```

---

## Example 8: UK corporate subscriber with GDPR transparency (first touch)

**Approach:** the same structure as Example 1, plus the data-source and objection statements GDPR/UK GDPR requires for named contacts.
**Use when:** the recipient is a UK limited company or LLP (entity type verified), and a legitimate-interests assessment is documented.
**Evidence:** `C-LAW-05`, `C-LAW-08`.

```
Subject: Delivery-slot booking for Fenwick & Hale Ltd

Hi [First name],

I help regional distributors let customers book delivery slots online
instead of by phone. Is that something Fenwick & Hale is working on?

[Signature block]

I found your business email address on fenwickhale.example/contact. You can
object to any further emails at any time by replying "stop" — I'll remove you
straight away. How I handle your data: [link to privacy notice].
```

---

## Anti-patterns these examples avoid

| Anti-pattern | Why |
|---|---|
| Fake "Re:"/"Fwd:" on first touch | Prohibited by Gmail; misleading subject risk under CAN-SPAM (`C-DEL-05`, `C-LAW-01`) |
| Curiosity or blank subject lines | No lift; more refusals (`C-COPY-06`) |
| Attachments on first touch | Security norms; filtering (`C-DES-09`) |
| Message text only inside an image | Blocked images; spam pattern (`C-DES-04`, `C-DES-10`) |
| Invented social proof ("we helped 200 clinics…") | Misleading; unlawful if false (`C-LAW-01`) |
| Open-pixel "I saw you opened my email" follow-ups | Opens are machine-generated; intrusive (`C-MEAS-01`) |
| Prices in the first email | Not evidence-tested here; omitted to keep the first touch focused on relevance |
| Asking a Danish recipient by email for permission to send marketing | The request itself is marketing (`C-LAW-06`) |
