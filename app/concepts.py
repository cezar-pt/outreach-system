"""Offline, curated product-enquiry concepts. Never execute supplied code."""
import base64
import copy
from contextlib import nullcontext
import hashlib
import html
import json
from pathlib import Path
import sqlite3
import time
import uuid
from string import Formatter

from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app import identity
from app.paths import ROOT, capture_artifact
from app.schema import captures, evidence, leads

TEMPLATE = "product-enquiry-v1"
VERSION = 1
RENDER_TEMPLATE = "enquiry-v2"
# Copy for a recipient who requested one test message: cites that request,
# makes no company claims and is accepted only through editorial import.
REQUESTED_TEMPLATE = "requested-test-v1"
# Template email-only campaigns (app/email_templates.py): the copy comes from the campaign's activated template,
# personalized only from stored contact-record fields. The spec names the exact template version and the input
# snapshot; resolve_sources checks that snapshot against the current contact record. No website, brief or mockup.
CAMPAIGN_TEMPLATE = "campaign-template-v1"
DEFAULT_CONFIG = {
    "version": 1, "config_id": "preview-baseline-v1",
    "subject": {"variant_id": "growth-opportunities-v1", "template": "Growth Opportunities for {business_name}"},
    "body": {"variant_id": "concise-proposal-v1", "tone": "natural", "length_target_words": {"min": 60, "max": 140},
             "cta": "Would this direction be useful to discuss?", "personalization": "verified_categories_and_proposal"},
    "visuals": {"include_in_review": True, "layout": "desktop_mobile", "email_inclusion": "separate_artifacts"}}
DEFAULT_VISUAL = {
    "eyebrow": "PROPOSED ENQUIRY", "intro": "Explore the options, then share what you need.",
    "options_title": "Choose an area of interest", "details_title": "Your enquiry",
    "sample_fields": [{"label": "Request", "value": "Example project"}, {"label": "Timing", "value": "Example planning stage"}],
    "action": "Review enquiry"}


def default_config():
    """The baseline preview configuration, with the subject from config/business.json when one is configured."""
    config = copy.deepcopy(DEFAULT_CONFIG)
    try:
        template = identity.load().subject_template
    except identity.IdentityMissing:
        return config
    if template != config["subject"]["template"]:
        config["subject"] = {"variant_id": "configured-subject-v1", "template": template}
    return config


CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


class IncompletePreview(ValueError):
    """Valid specification, but current source evidence is not available."""


def _object(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys.split()):
        raise ValueError("Concept specification has missing or unsupported fields.")


def _text(value, maximum=240):
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("Concept text is empty, too long or contains control characters.")
    return value


def _uuid(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("Expected a canonical UUID.")


def validate_personalization(value):
    """The template reference and input snapshot of a campaign-template spec (CAMPAIGN_TEMPLATE)."""
    from app import personalization
    _object(value, "campaign template_version template_sha256 variant inputs inputs_sha256")
    _text(value["campaign"], 255)
    if type(value["template_version"]) is not int or value["template_version"] < 1:
        raise ValueError("Expected a positive campaign template version.")
    for key in ("template_sha256", "inputs_sha256"):
        if not isinstance(value[key], str) or len(value[key]) != 64 or any(c not in "0123456789abcdef" for c in value[key]):
            raise ValueError("Expected an exact SHA-256 value.")
    _text(value["variant"], 60)
    inputs = value["inputs"]
    if not isinstance(inputs, dict) or not set(inputs) <= set(personalization.INPUTS):
        raise ValueError("Template inputs name unsupported contact fields.")
    for item in inputs.values():
        if not isinstance(item, str) or len(item) > 400 or any(ord(c) < 32 or ord(c) == 127 for c in item):
            raise ValueError("Template inputs must be single lines of at most 400 characters.")
    from app.email_templates import inputs_sha256
    if inputs_sha256(inputs) != value["inputs_sha256"]:
        raise ValueError("Template input snapshot does not match its hash.")


def validate_spec(spec):
    requested = isinstance(spec, dict) and spec.get("template") == REQUESTED_TEMPLATE
    templated = isinstance(spec, dict) and spec.get("template") == CAMPAIGN_TEMPLATE
    extended = isinstance(spec, dict) and type(spec.get("version")) is int and spec["version"] == 2
    _object(spec, "version template lead_id lead_revision source_review " +
            ("request" if requested else "personalization" if templated else "proposal" + (" visual" if extended else "")))
    if (type(spec["version"]) is not int or not isinstance(spec["template"], str) or (spec["version"], spec["template"]) not in
            {(1, TEMPLATE), (2, RENDER_TEMPLATE), (3, REQUESTED_TEMPLATE), (4, CAMPAIGN_TEMPLATE)}):
        raise ValueError("Unsupported concept schema or template version.")
    _uuid(spec["lead_id"])
    if type(spec["lead_revision"]) is not int or spec["lead_revision"] < 1:
        raise ValueError("Expected a positive lead revision.")
    review = spec["source_review"]
    _object(review, "reviewer limitations")
    _text(review["reviewer"], 120)
    if not isinstance(review["limitations"], list) or not 1 <= len(review["limitations"]) <= 8:
        raise ValueError("Record the human source-review limitations explicitly.")
    for limitation in review["limitations"]:
        _text(limitation, 600)
    if requested:
        _object(spec["request"], "statement")
        _text(spec["request"]["statement"], 2000)
        return
    if templated:
        validate_personalization(spec["personalization"])
        return
    proposal = spec["proposal"]
    _object(proposal, "title rationale categories")
    _text(proposal["title"], 72)
    _text(proposal["rationale"], 400)
    categories = proposal["categories"]
    if not isinstance(categories, list) or not 2 <= len(categories) <= 4:
        raise ValueError("The enquiry template requires two to four sourced categories.")
    labels = set()
    for category in categories:
        _object(category, "label evidence_id quote")
        label = _text(category["label"], 36)
        _uuid(category["evidence_id"])
        _text(category["quote"], 600)
        if label.casefold() not in category["quote"].casefold() or label.casefold() in labels:
            raise ValueError("Each distinct category label must appear in its source quotation.")
        labels.add(label.casefold())
    if extended:
        validate_visual(spec["visual"])


def validate_visual(visual):
    _object(visual, "eyebrow intro options_title details_title sample_fields action")
    for key, maximum in (("eyebrow", 48), ("intro", 200), ("options_title", 64), ("details_title", 64), ("action", 40)):
        _text(visual[key], maximum)
    if not isinstance(visual["sample_fields"], list) or not 1 <= len(visual["sample_fields"]) <= 4:
        raise ValueError("Provide one to four explicitly synthetic example fields.")
    for field in visual["sample_fields"]:
        _object(field, "label value")
        _text(field["label"], 32)
        _text(field["value"], 64)


def validate_config(config, layouts=("desktop_mobile",)):
    """layouts: generation renders a desktop/mobile pair; only imported editorial packages may also be "single"."""
    _object(config, "version config_id subject body visuals")
    if type(config["version"]) is not int or config["version"] != 1:
        raise ValueError("Unsupported preview configuration version.")
    _text(config["config_id"], 80)
    _object(config["subject"], "variant_id template")
    _text(config["subject"]["variant_id"], 80)
    template = _text(config["subject"]["template"], 180)
    fields = list(Formatter().parse(template))
    if any(field not in {None, "business_name"} or fmt or conversion for _, field, fmt, conversion in fields):
        raise ValueError("Subject supports only the plain {business_name} placeholder.")
    _object(config["body"], "variant_id tone length_target_words cta personalization")
    for key in ("variant_id", "cta"):
        _text(config["body"][key], 200)
    if config["body"]["tone"] != "natural" or config["body"]["personalization"] != "verified_categories_and_proposal":
        raise ValueError("Unsupported baseline copy approach.")
    target = config["body"]["length_target_words"]
    _object(target, "min max")
    if any(type(target[k]) is not int for k in ("min", "max")) or not 1 <= target["min"] <= target["max"] <= 500:
        raise ValueError("Invalid copy length target; this is a review target, not automatic truncation.")
    visual = config["visuals"]
    _object(visual, "include_in_review layout email_inclusion")
    if (type(visual["include_in_review"]) is not bool or visual["layout"] not in layouts
            or not isinstance(visual["email_inclusion"], str)
            or visual["email_inclusion"] not in {"separate_artifacts", "none"}):
        raise ValueError("Unsupported preview visual setting.")


def read_json(path):
    with Path(path).open("rb") as handle:
        payload = handle.read(65537)
    if len(payload) > 65536:
        raise ValueError("Concept specification exceeds 64 KiB.")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate concept specification field.")
            result[key] = value
        return result
    return json.loads(payload, object_pairs_hook=unique)


def read_spec(path):
    spec = read_json(path)
    validate_spec(spec)
    return spec


def local_readonly_engine(database_url):
    """The initial artifact command deliberately supports the existing SQLite demo only."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database:
        raise ValueError("Concept preview currently requires an existing local SQLite database.")
    path = Path(url.database).resolve()
    if not path.is_file():
        raise ValueError("Concept preview requires an existing database; do not initialize another.")
    return create_engine("sqlite://", creator=lambda: sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


def _artifact(value, checksum, capture_id, root):
    path = capture_artifact(value, capture_id, root)
    if path is None or not path.is_file():
        raise IncompletePreview("Required source artifact is missing or outside its capture directory.")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != checksum:
        raise ValueError("Source artifact checksum mismatch.")
    return payload


def resolve_sources(engine, spec, root=ROOT, connection=None):
    """Quotes are observations, never instructions; blocked status is not a rejection of usable text."""
    validate_spec(spec)
    with (nullcontext(connection) if connection is not None else engine.connect()) as conn:
        lead = conn.execute(select(leads).where(leads.c.id == spec["lead_id"])).mappings().one_or_none()
        if not lead or lead["revision"] != spec["lead_revision"]:
            raise IncompletePreview("Concept requires a current imported lead revision.")
        # Source integrity is independent of geography. Addressed materialization
        # separately enforces the selected campaign's targeting and contact policy.
        _text(lead["company"], 120)
        if spec["template"] == REQUESTED_TEMPLATE:
            # Never a substitute for a researched prospect's website evidence.
            if lead["website"] or lead["domain"] or lead["source_url"]:
                raise ValueError("Requested-test copy cannot replace a researched prospect's evidence.")
            return ({"id": lead["id"], "revision": lead["revision"], "company": lead["company"]},
                    [{"kind": "recipient_request", "statement": spec["request"]["statement"]}])
        if spec["template"] == CAMPAIGN_TEMPLATE:
            # Only stored contact-record fields (and curated import columns); never a website visit or research.
            from app import personalization
            inputs = spec["personalization"]["inputs"]
            facts = personalization.facts(conn, lead)
            if any(facts["values"].get(key, "") != value for key, value in inputs.items()):
                raise ValueError("Template inputs no longer match the stored contact record; prepare the email again.")
            return ({"id": lead["id"], "revision": lead["revision"], "company": lead["company"]},
                    [personalization.source_entry(inputs, facts)])
        sources = []
        from app import lead_facts
        record = lead_facts.record_id(lead)
        for category in spec["proposal"]["categories"]:
            if category["evidence_id"] == record:
                # The imported contact record of this exact lead revision (app/lead_facts.py): the quotation must
                # occur literally in the imported fields; it is a labelled evidence kind, never a captured page.
                if not lead_facts.assess(lead)["sufficient"] or category["quote"] not in lead_facts.facts_text(lead):
                    raise ValueError("Quotation must occur literally in the imported contact record of this lead revision.")
                sources.append(lead_facts.source_entry(lead, category["label"], category["quote"]))
                continue
            page = conn.execute(select(evidence).where(evidence.c.id == category["evidence_id"])).mappings().one_or_none()
            capture = (conn.execute(select(captures).where(captures.c.id == page["capture_id"])).mappings().one_or_none()
                       if page else None)
            if (not capture or capture["lead_id"] != lead["id"] or capture["lead_revision"] != lead["revision"]
                    or page["http_status"] != 200):
                raise IncompletePreview("Evidence must belong to this lead revision and contain a received public page.")
            manifest = json.loads(_artifact(capture["manifest_path"], capture["manifest_sha256"], capture["id"], root))
            observed = next((p for p in manifest["evidence"] if p["id"] == page["id"]), None)
            if (manifest["capture_id"] != capture["id"] or manifest["lead_id"] != lead["id"]
                    or manifest["status"] != capture["status"]
                    or manifest["lead_revision"] != lead["revision"] or observed is None
                    or any(observed.get(key) != page[key] for key in
                           ("text_sha256", "source_url", "final_url", "captured_at", "viewport", "status", "http_status"))):
                raise ValueError("Evidence and immutable capture manifest disagree.")
            text = _artifact(page["text_path"], page["text_sha256"], capture["id"], root).decode("utf-8")
            if text != page["visible_text"] or category["quote"] not in text:
                raise ValueError("Quotation must occur literally in checksum-verified source text.")
            sources.append({"label": category["label"], "quote": category["quote"],
                "evidence_id": page["id"], "capture_id": capture["id"],
                "capture_status": capture["status"], "capture_error": capture["error"],
                **{key: page[key] for key in ("source_url", "final_url", "captured_at", "viewport", "status", "error", "text_sha256")},
                "manifest_sha256": capture["manifest_sha256"],
                "recorded_limitations": observed.get("limitations", []),
                "text_usability": observed.get("text_usability", "not recorded"),
                "screenshot_usability": observed.get("screenshot_usability", "not recorded")})
    # Contact details, notes, eligibility and suppressions are never copied to the package.
    return {"id": lead["id"], "revision": lead["revision"], "company": lead["company"]}, sources


def _line_width(value, size):
    # Conservative drawing metrics, with explicit SVG textLength to bound the
    # final glyph span independently of font fallback. No runtime font download.
    return sum(0.3 if c in " ilI.,:;'!|" else 0.95 if c in "MWmw@%" else
               1.2 if ord(c) > 127 else 0.64 for c in value) * size


def _lines(value, size, width):
    lines, current = [], ""
    for word in value.split():
        candidate = (current + " " + word).strip()
        if _line_width(candidate, size) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = ""
        for char in word:
            if current and _line_width(current + char, size) > width:
                lines.append(current)
                current = ""
            current += char
    return lines + ([current] if current else [])


def render_svg(company, proposal, mobile=False, visual=None, brand=None):
    """Content-driven fixed drawing; dynamic heights prevent clipping/blank tails."""
    visual = visual or DEFAULT_VISUAL
    brand = {**identity.DEFAULT_BRAND, **(brand or {})}
    width, margin = (390, 24) if mobile else (1440, 64)
    available = width - 2 * margin
    parts = []
    def rect(x, y, w, h, fill, radius=0):
        parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{radius}" fill="{fill}"/>')
    def text(value, x, y, size=18, color=brand["text"], area=None, weight=400):
        area = width - margin - x if area is None else area
        lines = _lines(value, size, area)
        for i, line in enumerate(lines):
            span = _line_width(line, size)
            parts.append(f'<text x="{x}" y="{y + size + i * (size + 10)}" textLength="{span:.2f}" lengthAdjust="spacingAndGlyphs" font-family="Arial, sans-serif" font-size="{size}" font-weight="{weight}" fill="{color}">{html.escape(line)}</text>')
        return len(lines) * (size + 10)
    y = 24
    y += text(company, margin, y, 22 if mobile else 28, weight=700) + 20
    y += text(visual["eyebrow"], margin, y, 13, weight=700) + 12
    y += text(proposal["title"], margin, y, 30 if mobile else 46, weight=700) + 16
    y += text(visual["intro"], margin, y, 18 if mobile else 22) + 24
    y += text(visual["options_title"], margin, y, 18 if mobile else 22, weight=700) + 16
    columns = 1 if mobile else 2
    gap = 14
    card_width = (available - gap * (columns - 1)) / columns
    categories = proposal["categories"]
    for start in range(0, len(categories), columns):
        group = categories[start:start + columns]
        card_height = max(len(_lines(item["label"], 20, card_width - 40)) * 30 + 40 for item in group)
        for i, item in enumerate(group):
            x = margin + i * (card_width + gap)
            rect(x, y, card_width, card_height, brand["card"], 8)
            text(item["label"], x + 20, y + 20, 20, area=card_width - 40, weight=700)
        y += card_height + gap
    y += 12
    panel_top = y
    panel = len(parts)
    y += 20
    y += text(visual["details_title"], margin + 20, y, 20, weight=700, area=available - 40) + 12
    for field in visual["sample_fields"]:
        y += text(field["label"] + ": " + field["value"], margin + 20, y, 18, area=available - 40) + 10
    y += 8
    action_height = len(_lines(visual["action"], 18, available - 72)) * 28 + 24
    rect(margin + 20, y, available - 40, action_height, brand["accent"], 5)
    text(visual["action"], margin + 36, y + 12, 18, brand["card"], area=available - 72, weight=700)
    y += action_height + 20
    parts.insert(panel, f'<rect x="{margin}" y="{panel_top}" width="{available}" height="{y-panel_top}" rx="10" fill="{brand['panel']}"/>')
    y += 16
    y += text("Visual concept / example data", margin, y, 12, brand["muted"])
    height = y + 24
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img">'
            '<title>Proposed enquiry concept with example data</title>'
            f'<rect width="{width}" height="{height}" fill="{brand['canvas']}"/>' + "".join(parts) + '</svg>')


def email_preview(company, proposal, sources, config=None):
    config = config or default_config()
    validate_config(config)
    labels = " and ".join(s["label"] for s in sources)
    subject = config["subject"]["template"].format(business_name=company)
    _text(subject, 180)
    body = (f"Hello {company} team,\n\n"
        f"Your public website lists {labels}. I prepared an initial concept around those areas.\n\n"
        f"The proposal: {proposal['rationale']}\n\n"
        + ("The desktop and mobile visuals use synthetic project details. This is an initial concept, not a deployed application.\n\n"
           if config["visuals"]["email_inclusion"] == "separate_artifacts" else "This is a proposed concept, not a deployed application.\n\n")
        + config["body"]["cta"] + identity.load().closing)
    content = f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{CSP}"><title>Email content preview</title></head><body>'
    content += "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in body.strip().split("\n\n"))
    words = len(body.split())
    target = config["body"]["length_target_words"]
    return {"from": identity.load().sender_email, "subject": subject, "body_text": body,
            "body_html": content + "</body></html>", "sendable": False,
            "subject_variant": config["subject"]["variant_id"], "body_variant": config["body"]["variant_id"],
            "word_count": words, "within_length_target": target["min"] <= words <= target["max"],
            "missing_before_sending": ["Human content approval", "Real sender postal address", "Contact eligibility and suppression/reply checks",
                "Provider approval and delivery/event safeguards", "Email-compatible raster preview and hosting if selected"]}


def _json(value):
    return json.dumps(value, indent=2, ensure_ascii=True, sort_keys=True)


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


SEQUENCE = Path("output") / "concept-sequence"


def _claim_sequence(root, package_id):
    """The next package publication number. A number is claimed by creating its marker file exclusively, so two
    writers never share one and none is reused. Packages published before this existed carry no number."""
    folder = Path(root) / SEQUENCE
    folder.mkdir(parents=True, exist_ok=True)
    number = max((int(p.stem) for p in folder.glob("*.txt") if p.stem.isdigit()), default=0) + 1
    while True:
        try:
            with (folder / f"{number:012d}.txt").open("x", encoding="utf-8") as handle:
                handle.write(package_id + "\n")
            return number
        except FileExistsError:
            number += 1


def newest(items):
    """(newest item, []) by whole-second created_at, or (None, tied items) when that order cannot be established.

    created_at has one-second resolution and package folders are random UUIDs, so neither listing order nor UUID
    order is chronological. Items created in the same second are ordered only by their publication_sequence; when
    any of them has none (packages published before the sequence existed, preview batches), the result is ambiguous
    and the caller must say so instead of picking one."""
    if not items:
        return None, []
    top = max(x.get("created_at") or 0 for x in items)
    tied = [x for x in items if (x.get("created_at") or 0) == top]
    if len(tied) == 1:
        return tied[0], []
    numbers = [x.get("publication_sequence") for x in tied]
    if all(type(n) is int for n in numbers) and len(set(numbers)) == len(numbers):
        return max(tied, key=lambda x: x["publication_sequence"]), []
    return None, tied


def _publish(files, manifest, root):
    """Publish only complete artifact sets; leave earlier versions untouched."""
    base = Path(root) / "output" / "concepts"
    base.mkdir(parents=True, exist_ok=True)
    staging = base / (".building-" + manifest["package_id"])
    staging.mkdir(exist_ok=False)
    for name, value in files.items():
        (staging / name).write_bytes(value.encode("utf-8"))
    manifest["publication_sequence"] = _claim_sequence(root, manifest["package_id"])
    manifest["files"] = {name: _hash(value) for name, value in files.items()}
    (staging / "manifest.json").write_bytes(_json(manifest).encode("utf-8"))
    directory = base / manifest["package_id"]
    staging.rename(directory)
    return {"package_id": manifest["package_id"], "content_id": manifest.get("content_id"),
        "state": manifest["state"], "review_state": manifest["review_state"],
        "manifest_sha256": _hash(_json(manifest)), "review": str((directory / "review.html").resolve()),
        "manifest": str((directory / "manifest.json").resolve()), "send_mode": "dry-run", "emails_sent": 0}


def _base_manifest(spec, config, previous):
    return {"version": 2, "package_id": str(uuid.uuid4()), "created_at": int(time.time()),
        "input_schema_version": spec["version"], "input_template": spec["template"], "template": RENDER_TEMPLATE,
        "previous_package_id": previous, "configuration_version": config["version"], "config_id": config["config_id"],
        "configuration_sha256": _hash(_json(config)), "spec_sha256": _hash(_json(spec)),
        "renderer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "authorship": "curated structured JSON; fixed internal SVG renderer; no model API calls",
        "model": None, "prompt": None, "api_cost": 0, "sendable": False}


def _check_previous(previous, lead_id, root):
    if previous is not None:
        manifest, _ = verify_package(previous, root)
        if manifest["lead"]["id"] != lead_id:
            raise ValueError("Previous package must belong to the same lead.")


def _visual_spec(spec):
    if isinstance(spec, dict) and spec.get("template") == REQUESTED_TEMPLATE:
        raise ValueError("Requested-test copy is imported editorial text only; no concept visuals.")


def build_concept(engine, spec, root=ROOT, config=None, previous=None):
    _visual_spec(spec)
    config = default_config() if config is None else copy.deepcopy(config)
    validate_config(config)
    _check_previous(previous, spec["lead_id"], root)
    lead, sources = resolve_sources(engine, spec, root)
    visual = copy.deepcopy(spec.get("visual", DEFAULT_VISUAL))
    brand = identity.load().brand
    desktop = render_svg(lead["company"], spec["proposal"], visual=visual, brand=brand)
    mobile = render_svg(lead["company"], spec["proposal"], mobile=True, visual=visual, brand=brand)
    email = email_preview(lead["company"], spec["proposal"], sources, config)
    manifest = _base_manifest(spec, config, previous)
    manifest["previous_manifest_sha256"] = verify_package(previous, root)[1] if previous else None
    manifest.update(lead=lead, state="pending_review", generation_state="complete", review_state="pending",
        email_content_sha256=_hash(_json({k: email[k] for k in ("from", "subject", "body_text", "body_html")})))
    manifest["content_id"] = _hash(_json({"spec": spec, "config": config, "sources": sources,
        "lead": lead, "renderer": manifest["renderer_sha256"], "template": RENDER_TEMPLATE}))
    e = lambda value: html.escape(str(value), quote=True)
    images = "".join(f'<figure class="{label.lower()}"><figcaption>{label} / proposed visual</figcaption><img alt="{label} concept" src="data:image/svg+xml;base64,{base64.b64encode(svg.encode()).decode()}"></figure>'
                     for label, svg in (("Desktop", desktop), ("Mobile", mobile)))
    if not config["visuals"]["include_in_review"]:
        images = '<p>Visual display omitted by configuration. Both visual files remain in this package.</p>'
    citations = "".join(f'<li><strong>{e(s["label"])}</strong>: <q>{e(s["quote"])}</q><br>Source: {e(s["final_url"])}<br>Captured UTC epoch: {s["captured_at"]}; capture {e(s["capture_id"])}; evidence {e(s["evidence_id"])}; status {e(s["capture_status"])} / {e(s["status"])}<br>Recorded limitations: {e(s["recorded_limitations"])}; {e(s["capture_error"])}</li>' for s in sources)
    limitations = "".join(f'<li>{e(s)}</li>' for s in spec["source_review"]["limitations"])
    review = f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="{CSP}"><title>{e(lead['company'])} — concept review</title>
<style>body{{margin:0;background:#f4f3ee;color:#183c35;font:16px/1.6 Arial,sans-serif}}main{{max-width:1600px;margin:auto;padding:24px}}h1{{font-size:36px;overflow-wrap:anywhere}}.banner{{padding:20px;background:#dce7d6}}.visuals{{display:flex;flex-wrap:wrap;align-items:flex-start;gap:24px}}figure{{margin:20px 0}}.desktop{{flex:1 1 900px;max-width:1100px}}.mobile{{width:390px;max-width:100%}}img{{display:block;width:100%;height:auto;border:1px solid #c8d3c6}}pre{{white-space:pre-wrap;background:white;padding:24px;overflow-wrap:anywhere}}li{{margin:12px 0;overflow-wrap:anywhere}}</style></head><body><main>
<p>{e(identity.load().business_name)} / PRIVATE REVIEW / {RENDER_TEMPLATE}</p><h1>{e(lead['company'])}</h1><p class="banner"><strong>Visual concept and email content preview. Sending disabled.</strong> Proposed workflow with synthetic demo data. Review state at generation: pending. Capture limitations are not evidence of a broken live website.</p>
<p>Package: {manifest['package_id']}<br>Content: {manifest['content_id']}<br>Configuration: {e(config['config_id'])}. Read the current decision with <code>python -m app concept-status {manifest['package_id']}</code>. This immutable review page is a generation snapshot.</p>
<h2>Proposed opportunity</h2><p>{e(spec['proposal']['rationale'])}</p><div class="visuals">{images}</div>
<h2>Source observations</h2><ul>{citations}</ul><h2>Source review limitations</h2><p>Recorded by: {e(spec['source_review']['reviewer'])}</p><ul>{limitations}</ul>
<h2>Email content preview</h2><p>From: {e(email['from'])}<br>Recipient: intentionally unaddressed<br>Subject: {e(email['subject'])}</p><pre>{e(email['body_text'])}</pre>
<p>Copy length: {email['word_count']} words; target {config['body']['length_target_words']['min']}–{config['body']['length_target_words']['max']}; within target: {email['within_length_target']}. This is a baseline, not a measured winner.</p>
<h2>Still required before sending</h2><ul>{''.join('<li>' + e(x) + '</li>' for x in email['missing_before_sending'])}</ul></main></body></html>'''
    files = {"spec.json": json.dumps(spec, indent=2, ensure_ascii=True), "sources.json": json.dumps(sources, indent=2, ensure_ascii=True),
        "desktop.svg": desktop, "mobile.svg": mobile, "email-preview.json": json.dumps(email, indent=2, ensure_ascii=True),
        "email-preview.txt": f"From: {email['from']}\nSubject: {email['subject']}\n\n{email['body_text']}",
        "email-preview.html": email["body_html"], "review.html": review,
        "config.json": _json(config), "content.json": _json({"observed_facts": sources, "proposal": spec["proposal"],
            "visual": visual, "example_data": "synthetic; not observed company operations"})}
    outcomes = ("provider_accepted", "inbox_placement", "delivery_failures", "replies", "positive_replies",
                "opt_outs", "complaints", "meetings", "conversions", "opens", "clicks")
    files["measurement.json"] = _json({"version": 1, "package_id": manifest["package_id"], "content_id": manifest["content_id"],
        "scope": "Preview only; no delivery or outcome collection", "outcomes": {
            name: {"availability": "not_instrumented" if name in {"opens", "clicks"} else "not_connected", "count": None}
            for name in outcomes}})
    return _publish(files, manifest, root)


def generate_preview(engine, spec, root=ROOT, config=None, previous=None):
    """Record valid requests that lack evidence or fail; never invent a successful visual."""
    config = default_config() if config is None else copy.deepcopy(config)
    validate_spec(spec)
    _visual_spec(spec)
    validate_config(config)
    _check_previous(previous, spec["lead_id"], root)
    try:
        return build_concept(engine, spec, root=root, config=config, previous=previous)
    except IncompletePreview:
        state, code = "incomplete", "current_evidence_unavailable"
    except SQLAlchemyError:
        state, code = "failed", "database_read_failed"
    except (ValueError, KeyError, TypeError, RuntimeError):
        state, code = "failed", "source_integrity_or_render_failure"
    manifest = _base_manifest(spec, config, previous)
    manifest["previous_manifest_sha256"] = verify_package(previous, root)[1] if previous else None
    manifest.update(state=state, generation_state=state, review_state="not_ready", content_id=None,
        lead={"id": spec["lead_id"], "revision": spec["lead_revision"]}, error_code=code)
    files = {"spec.json": _json(spec), "config.json": _json(config),
        "review.html": f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{CSP}"><title>Preview {state}</title></head><body><h1>Preview {state}</h1><p>{code}</p><p>No prospect-facing content was produced. Correct the source/specification and generate a new version. Sending disabled.</p></body></html>'}
    return _publish(files, manifest, root)


def verify_package(package_id, root=ROOT):
    """Read and verify one immutable package, including compatible historical packages."""
    _uuid(package_id)
    base = (Path(root) / "output/concepts").resolve()
    directory = (base / package_id).resolve()
    if directory.parent != base:
        raise ValueError("Package escaped the private concept directory.")
    payload = (directory / "manifest.json").read_bytes()
    manifest = json.loads(payload)
    if manifest.get("package_id", package_id) != package_id or not isinstance(manifest.get("files"), dict):
        raise ValueError("Invalid package identity or file manifest.")
    if manifest.get("version") == 2:
        complete = manifest.get("generation_state") == "complete"
        required = {"spec.json", "config.json", "review.html"}
        if complete:
            required |= {"sources.json", "desktop.svg", "mobile.svg", "email-preview.json", "email-preview.txt",
                         "email-preview.html", "content.json", "measurement.json"}
            if manifest.get("template") == "editorial-copy-v1":
                required -= {"desktop.svg", "mobile.svg"}
            elif manifest.get("template") == "editorial-visual-v1" and (manifest.get("mockups") or {}).get("layout") == "single":
                required = required - {"desktop.svg", "mobile.svg"} | {"concept.svg"}
            if manifest.get("template") in {"editorial-copy-v1", "editorial-visual-v1"}:
                # Drafts without banner artwork (signature_artwork: false) own no signature.json.
                required |= {"draft-input.json"} | (set() if manifest.get("signature_artwork") is False else {"signature.json"})
        if (set(manifest["files"]) != required or manifest.get("sendable") is not False
                or manifest.get("state") != ("pending_review" if complete else manifest.get("generation_state"))
                or manifest.get("state") not in {"pending_review", "incomplete", "failed"}):
            raise ValueError("Incomplete or inconsistent package manifest.")
    for name, digest in manifest["files"].items():
        path = (directory / name).resolve()
        if path.parent != directory or Path(name).name != name or name == "manifest.json":
            raise ValueError("Invalid package artifact path.")
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Package integrity check failed.")
    return manifest, hashlib.sha256(payload).hexdigest()


def package_status(package_id, root=ROOT):
    manifest, digest = verify_package(package_id, root)
    state = manifest.get("state", "pending_review")
    review_state = manifest["review_state"]
    previous, records = None, []
    base = (Path(root) / "output/concept-reviews").resolve()
    folder = (base / package_id).resolve()
    if folder.parent != base:
        raise ValueError("Review escaped the private review directory.")
    for number, file in enumerate(sorted(folder.glob("*.json")), 1):
        record = json.loads(file.read_bytes())
        if (file.name != f"{number:06d}.json" or record["sequence"] != number
                or record["package_id"] != package_id or record["manifest_sha256"] != digest
                or manifest.get("generation_state") != "complete"
                or any(record[k] != manifest[k] for k in ("content_id", "configuration_sha256", "email_content_sha256"))
                or record["previous_record_sha256"] != previous
                or record["decision"] not in {"approved", "changes_requested", "rejected"}):
            raise ValueError("Review history integrity check failed.")
        previous = hashlib.sha256(file.read_bytes()).hexdigest()
        records.append({**record, "record_sha256": previous})
        review_state = record["decision"]
        state = review_state
    return {"package_id": package_id, "manifest_sha256": digest, "content_id": manifest.get("content_id"),
        "generation_state": manifest.get("generation_state", "complete"), "state": state,
        "review_state": review_state, "reviews": records, "sendable": False}


from app.review_lock import synchronized_review


@synchronized_review
def record_review(package_id, decision, reviewer, notes, manifest_sha256, root=ROOT):
    """An explicit human content decision; never a sending/eligibility authorization."""
    if decision not in {"approved", "changes_requested", "rejected"}:
        raise ValueError("Review decision must be approved, changes_requested or rejected.")
    _text(reviewer, 120)
    _text(notes, 1000)
    status = package_status(package_id, root)
    manifest, digest = verify_package(package_id, root)
    if manifest.get("version") != 2 or status["generation_state"] != "complete" or digest != manifest_sha256:
        raise ValueError("Review requires the exact complete version-2 package manifest hash.")
    folder = Path(root) / "output/concept-reviews" / package_id
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / ".review.lock"
    try:
        handle = lock.open("x")
    except FileExistsError:
        raise ValueError("Another review write is active; inspect the lock before retrying.") from None
    try:
        with handle:
            # Recheck inside the writer lock; do not overwrite a concurrent decision.
            status = package_status(package_id, root)
            if status["manifest_sha256"] != digest:
                raise ValueError("Package changed during review.")
            sequence = len(status["reviews"]) + 1
            record = {"version": 1, "review_id": str(uuid.uuid4()), "sequence": sequence,
                "package_id": package_id, "manifest_sha256": digest, "content_id": manifest["content_id"],
                "configuration_sha256": manifest["configuration_sha256"], "email_content_sha256": manifest["email_content_sha256"],
                "decision": decision, "reviewer": reviewer, "notes": notes, "created_at": int(time.time()),
                "previous_record_sha256": status["reviews"][-1]["record_sha256"] if status["reviews"] else None,
                "scope": "Content review only; sending remains disabled"}
            with (folder / f"{sequence:06d}.json").open("x", encoding="utf-8") as output:
                output.write(_json(record))
    finally:
        lock.unlink()
    return package_status(package_id, root)
