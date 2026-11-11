# Compliance by region: United States, EU/EEA (incl. Denmark) and United Kingdom

**Research date:** 2026-10-28. **This is a research summary, not legal advice.** Laws, guidance and enforcement change; get qualified advice for any specific campaign. Claim IDs (`C-…`) → [`../data/evidence.csv`](../data/evidence.csv). Source IDs → [`../data/sources.csv`](../data/sources.csv).

## 0. Four separate layers

At least four layers of rules apply **cumulatively** to any outreach email:

1. **Electronic-marketing rules** decide whether you may send unsolicited commercial email to a given recipient type at all: CAN-SPAM, the ePrivacy Directive and its national transpositions (e.g. Danish *Markedsføringsloven* § 10, German UWG § 7), and UK PECR.
2. **Privacy / data-protection law** governs collecting, storing and using personal data, including named business contacts (GDPR, UK GDPR): lawful basis, transparency, and the right to object.
3. **Platform policies** are contractual rules of mailbox providers and sending tools. They are often **stricter than the law** ([`provider_comparison.md`](provider_comparison.md), [`deliverability_and_infrastructure.md`](deliverability_and_infrastructure.md)).
4. **General consumer-protection and unfair-practice law** covers misleading content, which applies to claims inside the email and to mockups that could mislead.

Passing one layer never implies passing another. In particular, **GDPR legitimate interest does not authorize unsolicited email where national ePrivacy law requires consent** (`C-LAW-04`, LAW-10). Neither does a published address, a verified address, the industry or the country.

## 1. United States

**Electronic marketing (CAN-SPAM; `C-LAW-01`; LAW-01, LAW-02, LAW-03, LAW-05)**
- "The law makes no exception for business-to-business email."
- **Opt-out model:** prior consent is not required for commercial email. Every message must meet these conditions:
  - accurate From/To/Reply-To and routing headers that identify the sender;
  - a subject line that is not deceptive, i.e. not "likely to mislead a recipient, acting reasonably under the circumstances, about a material fact" (15 U.S.C. 7704(a)(2));
  - clear and conspicuous identification as an advertisement or solicitation (7704(a)(5)(A)(i); there is a prior-consent exception whose interplay was not re-verified);
  - clear notice of how to opt out;
  - a **valid physical postal address**: a street address, or a P.O. box or private mailbox registered as the rules specify (16 CFR 316.2(p)).
- **Opt-out rules:**
  - The mechanism must work for at least 30 days after sending.
  - Opt-outs must be honoured within **10 business days**.
  - No fee may be charged, and you may require nothing beyond the email address plus a reply or a single web page.
  - Opted-out addresses may not be sold or transferred.
- **Responsibility:** both the advertiser and the sender can be liable; "you can't contract away your legal responsibility".
- **Aggravated violations:** address harvesting and dictionary attacks.
- **Penalty:** up to **$53,088 per violating email**. This is the 2025 level; the FTC announced that amounts stay unchanged for 2026 (LAW-05).
- **States (`C-LAW-02`):** CAN-SPAM preempts state email law except for provisions against falsity or deception. California B&P § 17529.5 provides $1,000 per misleading email, up to $1,000,000 per incident (LAW-07, secondary mirror).

**Privacy:** no general federal privacy statute governs B2B contact data comparably to GDPR. State privacy laws (e.g. California's) have B2B-related provisions that **were not reviewed** here (gap).

**Practical summary:** cold B2B email to US businesses can be lawful if every message is honest, identified, includes a postal address and a working opt-out, and suppressions are permanent. Provider policies may still prohibit it (§ 0, layer 3).

## 2. EU / EEA

**Electronic marketing (ePrivacy Directive 2002/58/EC, Art. 13; `C-LAW-03`; LAW-08)**
- Art. 13(1): email for direct marketing is allowed only to subscribers or users "who have given their prior consent".
- Art. 13(2), **soft opt-in:** contact details obtained in the context of a sale may be used to market the same organization's similar products, provided objection is offered at collection and in every message.
- Art. 13(4): it is always prohibited to disguise or conceal the sender's identity or to omit a valid address for opt-out requests.
- Art. 13(5): paragraphs 1 and 3 apply to **natural persons**. **Member States decide** how to protect the "legitimate interests" of legal persons (companies). EU treatment of B2B email is therefore **not harmonized**.
- The proposed ePrivacy Regulation was **withdrawn** (published 2025-10-06), so the Directive and national laws still govern (`C-LAW-11`, LAW-11). The EU "Digital Omnibus" proposals may amend parts of GDPR and ePrivacy; their status was not verified (LAW-12).

**Data protection (GDPR; `C-LAW-05`; LAW-09, LAW-10)**
- Named business contacts (e.g. firstname.lastname@company) are personal data.
- Recital 47: direct marketing "may be regarded as carried out for a legitimate interest". That requires a documented balancing test, and **it cannot override national ePrivacy consent rules**. EDPB Guidelines 1/2024, para. 114: where ePrivacy requires consent, "the processing for direct marketing purposes may not be based on Article 6(1)(f) GDPR" (consultation version adopted 2024-10-08; a final version was not confirmed).
- Art. 14: when data was not obtained from the person, tell them the source ("from which source the personal data originate"). Do this at the latest at the first communication, or within one month.
- Art. 21(2)–(4): the right to object to direct marketing is absolute, and it must be "explicitly brought to the attention of the data subject ... clearly and separately" **at the latest at the first communication**.

**Member-state variation (examples; `C-LAW-10`)**

| Country | B2B email to corporate addresses | Source |
|---|---|---|
| **Denmark** | **Prior consent required**, for every recipient type (see § 3) | LAW-13, LAW-14 |
| **Germany** | **Prior express consent required** for email advertising to any addressee (UWG § 7(2) Nr. 2); existing-customer exception under § 7(3) | LAW-25 |
| **France** | Profession-relevant B2B prospecting may rely on legitimate interest, with information and an easy objection; generic addresses (info@, contact@) of legal persons fall outside these rules. The CNIL limits guessing ("reconstructing") professional addresses | LAW-26 |
| Other Member States | **Not reviewed.** Default to "not eligible" until checked | Gap |

## 3. Denmark (detail)

**Electronic marketing: Markedsføringsloven § 10 (`C-LAW-06`, `C-LAW-07`; LAW-13 to LAW-16)**
- § 10(1): a trader may not contact *anyone* (*nogen*) by electronic mail for direct marketing without that person's prior consent. Consent can be withdrawn easily and free of charge.
- The Consumer Ombudsman's guidance (LAW-14) says the ban applies to all recipients — consumers, businesses, public authorities — and regardless of whether mail goes to a generic mailbox such as info@, a main mailbox, or a named employee such as a director.
- **Asking for consent by email is itself marketing** and is therefore prohibited (LAW-15, 2026-06-03).
- Consent must be a "voluntary, informed, unambiguous and specific" indication of will (§ 2, nr. 14). The business must be able to **document** it.
- **Exception:** § 10(2) allows marketing of similar products to existing customers, under conditions.
- **Content requirements** (§ 10(3)):
  - the message is clearly recognizable as marketing;
  - it states on whose behalf it is sent;
  - it gives an address for stop requests;
  - it does not link to non-compliant sites.
- **Enforcement:** criminal fines for negligent breaches. Administrative fine notices observed at DKK 10,000 and DKK 40,000 (individual cases, not a tariff).
- An unsubscribe triggered from a mail client by a person or a company counts as withdrawal of consent (LAW-16).

**Data protection:** Datatilsynet supervises GDPR aspects such as data collection and selection. It refers spam-ban questions to the Consumer Ombudsman (LAW-17). The Danish Data Protection Act § 13 adds limits on disclosing customer data for marketing.

**Practical summary:** **cold marketing email to Danish recipients, including businesses, is not permitted without documented prior consent.** Lawful routes include inbound enquiries, existing-customer soft opt-in, and non-email channels under their own rules (not reviewed here). Whether a genuinely non-marketing, individually written enquiry falls outside "direct marketing" is fact-specific and **unresolved** (§ 6).

## 4. United Kingdom

**Electronic marketing: PECR (`C-LAW-08`, `C-LAW-09`; LAW-18, LAW-20, LAW-21, LAW-22)**
- **Regulation 22** applies to *individual subscribers*. They need consent, or the soft opt-in for similar products after a sale or negotiation. A charitable-purpose soft opt-in has applied since 2026-02-05.
- **Corporate subscribers** (companies, LLPs, Scottish partnerships, some government bodies): "The main difference is that the rule on marketing by electronic mail ... doesn't apply to corporate subscribers". Cold B2B email to them **does not require consent**.
- **Sole traders and other partnerships are individual subscribers** and need consent or a soft opt-in. Emailing a generic business address "would usually be considered marketing to a corporate subscriber".
- **Regulation 23 (all subscribers):** do not disguise or conceal identity, and provide a valid address for opt-out requests. The ICO says you "should comply with a corporate subscriber's opt-out request" and recommends a do-not-email list.
- **Penalties:** since 2026-02-05, the ICO can fine up to **£17.5 million or 4% of global turnover** under PECR (Data (Use and Access) Act 2025; ICO statement). The exact statutory section was not verified.

**Data protection: UK GDPR**
- "If you are processing personal data for direct marketing purposes, even in a business context, the UK GDPR applies."
- You need a lawful basis (usually documented legitimate interests) and transparency about collection and use.
- The right to object is "absolute". Keep objectors on a suppression list "instead of simply deleting all record of them" (LAW-20).
- Bought-in lists need consent that named your organisation (`C-DATA-08`, DATA-15).

**Practical summary:** cold B2B email to UK **limited companies and LLPs** can be lawful under PECR if:
- sender identity is clear;
- an opt-out address is given and opt-outs are honoured;
- UK GDPR duties are met for named contacts;
- the entity type has been checked (e.g. Companies House), because sole traders and ordinary partnerships need consent.

## 5. Comparison

| | US | EU baseline | Denmark | UK | Germany | France |
|---|---|---|---|---|---|---|
| Consent for cold email to corporate/generic business addresses | No (opt-out) | Member-state choice | **Yes** | No (corporate subscribers) | **Yes** | No for profession-relevant B2B |
| Consent for sole traders / individuals | No (opt-out) | Yes (or soft opt-in) | Yes | Yes (or soft opt-in) | Yes | Yes for B2C |
| Identity and opt-out address | Required + postal address + ad disclosure | Required (Art. 13(4)) | Required (§ 10(3)) | Required (reg. 23) | Required | Required |
| Privacy-law transparency / objection | Limited federal | GDPR Art. 14, 21 | GDPR | UK GDPR | GDPR | GDPR |
| Opt-out deadline | 10 business days | "Without delay" in practice; no fixed figure verified | Easy, free withdrawal | Honour opt-outs | — | — |
| Max penalty (as verified) | $53,088 per email | National + GDPR | Fines (DKK 10k–40k observed) | £17.5m / 4% | Not verified | Not verified |
| Sources | LAW-01–07 | LAW-08–12 | LAW-13–17 | LAW-18–22 | LAW-25 | LAW-26 |

## 6. Uncertainties and open legal questions

1. Whether a final, post-consultation version of EDPB Guidelines 1/2024 exists.
2. The status of the EU Digital Omnibus amendments.
3. Whether an individually written, non-promotional business enquiry is "direct marketing" in Denmark or Germany. This is fact-specific and needs legal advice.
4. EU Member States other than DK, DE and FR, and US state privacy laws, were not reviewed.
5. The exact DUAA provision for the PECR penalty uplift was not verified, and ICO B2B guidance may be revised after DUAA.
6. The California § 17529.5 text was read from a secondary mirror; preemption case law was not verified.
7. GDPR Art. 14(3)(b) was quoted from the standard official text but was not in the extracted fragment.

## 7. Recommendations (proposed)

| # | Recommendation | Basis | Confidence |
|---|---|---|---|
| L1 | Keep a per-country rule table (consent required? for which entity types?) and default unknown jurisdictions to "not eligible" | C-LAW-03, C-LAW-10 | High |
| L2 | Do not send cold marketing email to Danish or German recipients without documented prior consent, including to info@ and other generic addresses | C-LAW-06, C-LAW-10 | High |
| L3 | For the UK, verify corporate entity type before contact; exclude sole traders and ordinary partnerships without consent | C-LAW-08 | High |
| L4 | For US recipients, include accurate identity, a valid postal address, a clear opt-out, and honest subject lines in every commercial email | C-LAW-01, C-LAW-02 | High |
| L5 | Where GDPR or UK GDPR applies, document a legitimate-interests assessment, disclose the data source, and present the right to object in the first email | C-LAW-04, C-LAW-05 | High |
| L6 | Treat every opt-out or objection (link, header, mail-client unsubscribe, or reply) as permanent and global | C-LAW-01, C-LAW-07, C-LAW-08 | High |

## Sources cited

| ID | Source | URL |
|---|---|---|
| LAW-01 | FTC, CAN-SPAM compliance guide | https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business |
| LAW-02 | 16 CFR Part 316 | https://www.ecfr.gov/current/title-16/chapter-I/subchapter-C/part-316 |
| LAW-03 | 15 U.S.C. 7704, 7707 | https://www.law.cornell.edu/uscode/text/15/7704 |
| LAW-05 | 16 CFR 1.98; FTC 2026 notice | https://www.federalregister.gov/documents/2026/09/15/2026-18853/civil-penalty-inflation-adjustments |
| LAW-07 | Cal. B&P 17529.5 (mirror) | https://codes.findlaw.com/ca/business-and-professions-code/bpc-sect-17529-5 |
| LAW-08 | ePrivacy Directive | https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=CELEX:02002L0058-20091219 |
| LAW-09 | GDPR | https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=CELEX:32016R0679 |
| LAW-10 | EDPB Guidelines 1/2024 | https://www.edpb.europa.eu/system/files/2024-10/edpb_guidelines_202401_legitimateinterest_en.pdf |
| LAW-11 | EP Legislative Train, ePrivacy Regulation | https://www.europarl.europa.eu/legislative-train/theme-protecting-our-democracy-upholding-our-values/file-jd-e-privacy-reform |
| LAW-12 | EDPB-EDPS Joint Opinion 2/2026 | https://www.edpb.europa.eu/system/files/2026-02/edpb_edps_jointopinion_202602_digitalomnibus_en.pdf |
| LAW-13 | Markedsføringsloven (LBK 1420/2024) | https://www.retsinformation.dk/eli/lta/2024/1420 |
| LAW-14 | Forbrugerombudsmanden, Vejledning om spamforbuddet | https://forbrugerombudsmanden.dk/media/bjajzdv1/vejledning-om-spamforbuddet-2021-a.pdf |
| LAW-15 | Forbrugerombudsmanden press release 2026-06-03 | https://forbrugerombudsmanden.dk/nyheder/forbrugerombudsmanden/pressemeddelelser/2026/20260603-bilforhandlere-orienteres-om-reglerne-for-samtykke-til-markedsfoering |
| LAW-16 | Forbrugerombudsmanden spam cases | https://forbrugerombudsmanden.dk/find-sager/sager/markedsfoeringsloven/sager-efter-markedsfoeringsloven/spam/administrativ-boede-paa-10000-kr-for-spam |
| LAW-17 | Datatilsynet, direkte markedsføring | https://www.datatilsynet.dk/Media/638237218449834564/Vejledning%20om%20direkte%20markedsf%C3%B8ring.pdf |
| LAW-18 | PECR regs 22–23 | https://www.legislation.gov.uk/uksi/2003/2426/regulation/22 |
| LAW-20 | ICO, B2B marketing | https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/business-to-business-marketing |
| LAW-21 | ICO, marketing and data protection in detail | https://ico.org.uk/for-organisations/advice-for-small-organisations/direct-marketing-and-data-protection/marketing-and-data-protection-in-detail |
| LAW-22 | ICO, DUAA commencement statement | https://ico.org.uk/about-the-ico/media-centre/news-and-blogs/2026/02/statement-on-the-commencement-of-the-data-use-and-access-act-duaa |
| LAW-25 | UWG § 7 | https://www.gesetze-im-internet.de/uwg_2004/__7.html |
| LAW-26 | CNIL, prospection commerciale | https://www.cnil.fr/fr/la-prospection-commerciale-par-courrier-electronique |
| DATA-15 | ICO, PECR email rules / marketing lists | https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/guidance-on-direct-marketing-using-electronic-mail/how-do-we-comply-with-the-pecr-electronic-mail-marketing-rules |
