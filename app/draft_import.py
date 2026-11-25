"""Exact editorial copy into the existing immutable, offline content review flow."""
import base64
import copy
import hashlib
import html
from pathlib import Path
import re
import unicodedata

from app import attribution, identity
from app import concepts as c, raster, signature as sig, visual_email
from app.paths import ROOT

TEMPLATE = "editorial-copy-v1"
# Exact copy plus curated desktop/mobile mockups that the package owns. The SVGs use
# only the raster allowlist and reach email solely as a raster bundle of this package.
VISUAL_TEMPLATE = "editorial-visual-v1"
TEMPLATES = (TEMPLATE, VISUAL_TEMPLATE)
MOCKUP_FOLDER = "data/mockups"
# Version 2 drafts own a desktop/mobile pair; version 3 owns one phone-width concept shown alone.
SINGLE_DRAFT = 3
MAX_SINGLE_WIDTH = 430


def draft_views(draft):
    return raster.SINGLE_VIEWS if draft["version"] == SINGLE_DRAFT else raster.VIEWS


def validate_mockups(mockups, views=raster.VIEWS):
    # intro: one HTML-only line shown directly above the inline mockups, never in plain text.
    # Optional for a pair; required for a single concept, where it is the image's only caption.
    single = views == raster.SINGLE_VIEWS
    c._object(mockups, " ".join(views) + " description provenance"
              + (" intro" if single or isinstance(mockups, dict) and "intro" in mockups else ""))
    if "intro" in mockups:
        c._text(mockups["intro"], 200)
    c._text(mockups["description"], 600)
    c._text(mockups["provenance"], 1000)
    for view in views:
        c._object(mockups[view], "path sha256 alt")
        source = mockups[view]
        path = Path(source["path"]) if isinstance(source["path"], str) else None
        if (path is None or path.is_absolute() or ".." in path.parts or path.suffix != ".svg"
                or not isinstance(source["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", source["sha256"])):
            raise ValueError("Mockups need relative private SVG paths and exact SHA-256 values.")
        # Fictional records must be identifiable as demo data, in the image and its alt text.
        if "demo" not in c._text(source["alt"], 300).casefold():
            raise ValueError("Mockup alt text must state that the records are demo data.")


def load_mockups(mockups, root, views=raster.VIEWS):
    """Read the pinned SVGs once; the package keeps its own verified copies."""
    loaded, widths = {}, {}
    folder = (Path(root) / MOCKUP_FOLDER).resolve()
    for view in views:
        path = (Path(root) / mockups[view]["path"]).resolve()
        if not path.is_relative_to(folder):
            raise ValueError("Mockups must stay within data/mockups.")
        data = raster.read_bounded(path, raster.MAX_SVG_FILE_BYTES)
        if raster.sha(data) != mockups[view]["sha256"]:
            raise ValueError("Mockup SVG hash changed.")
        tree, (widths[view], _) = raster.validate_svg(data)
        if not any("demo" in (node.text or "").casefold() for node in tree.iter("{http://www.w3.org/2000/svg}text")):
            raise ValueError("Mockups must label their fictional records as demo data.")
        loaded[view + ".svg"] = data.decode("utf-8")
    if views == raster.SINGLE_VIEWS:
        # Email shows it at most 300 CSS px wide, so only a phone-width design stays readable.
        if widths["concept"] > MAX_SINGLE_WIDTH:
            raise ValueError(f"A single concept mockup must be phone-width (at most {MAX_SINGLE_WIDTH} px).")
    elif widths["desktop"] <= widths["mobile"]:
        raise ValueError("The desktop mockup must be wider than the mobile mockup.")
    return loaded


def validate_draft(draft):
    visual = isinstance(draft, dict) and draft.get("version") in {2, SINGLE_DRAFT}
    # signature (banner artwork) is optional: without it the copy is sent as text with its plain-text contacts.
    signed = isinstance(draft, dict) and "signature" in draft
    c._object(draft, "version source_spec email" + (" signature" if signed else "") + (" mockups" if visual else ""))
    if type(draft["version"]) is not int or draft["version"] not in {1, 2, SINGLE_DRAFT}:
        raise ValueError("Unsupported editorial import version.")
    if visual:
        # A requested test may carry the approved mockups (one concept or a desktop/mobile pair) so its single
        # requesting recipient sees the visual email; the requested-test campaign still binds it to that recipient.
        validate_mockups(draft["mockups"], draft_views(draft))
    c.validate_spec(draft["source_spec"])
    c._object(draft["email"], "from subject body_text")
    email = draft["email"]
    from app.materialization import _header
    _header(email["subject"], 180)
    body = email["body_text"]
    sender = identity.load().sender_email
    if (email["from"] != sender or not isinstance(body, str) or len(body) > 20000
            or not body.endswith(sig.ending())
            or not body[:-len(sig.ending())].strip()
            or any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in body)):
        raise ValueError(f"Editorial copy requires from {sender} and must end with the configured closing and "
                         "plain-text contacts (print them with the command in SETUP_AND_USAGE.md).")
    if signed:
        sig.validate_config(draft["signature"])


def content_id(manifest, spec, config, sources, draft):
    return c._hash(c._json({"spec": spec, "config": config, "sources": sources,
        "lead": manifest["lead"], "renderer": manifest["renderer_sha256"],
        "template": VISUAL_TEMPLATE if "mockups" in draft else TEMPLATE, "draft": draft}))


def import_draft(engine, draft, root=ROOT, previous=None):
    """Read evidence only; publish a new pending package, without approval or DB writes."""
    draft = copy.deepcopy(draft)
    validate_draft(draft)
    spec = draft["source_spec"]
    c._check_previous(previous, spec["lead_id"], root)
    lead, sources = c.resolve_sources(engine, spec, root)
    signature = sig.load_signature(draft["signature"], root) if "signature" in draft else None
    views = draft_views(draft)
    mockups = load_mockups(draft["mockups"], root, views) if "mockups" in draft else {}
    # New imports only (historical packages keep verifying): nothing a recipient sees attributes the work to AI.
    from app.dashboard_workflow import prospect_fields
    attribution.check({**prospect_fields(draft),
                       **{f"{name} picture": " ".join(attribution.svg_texts(svg)) for name, svg in mockups.items()}})
    template = VISUAL_TEMPLATE if mockups else TEMPLATE
    config = copy.deepcopy(c.DEFAULT_CONFIG)
    config["config_id"] = template
    config["visuals"].update(include_in_review=bool(mockups), email_inclusion="separate_artifacts" if mockups else "none")
    if views == raster.SINGLE_VIEWS:
        config["visuals"]["layout"] = "single"
    email = {**draft["email"], "body_html": sig.signed_html(draft["email"]["body_text"], [], signature),
             "sendable": False, "copy_origin": "Exact imported editorial text; no generated prose"}
    preview = (email["body_html"].replace("cid:" + signature["cid"], "data:image/png;base64," + signature["data_base64"])
               if signature else email["body_html"])
    renderers = (("importer", __file__), ("signature", sig.__file__), ("html", visual_email.__file__))
    manifest = c._base_manifest(spec, config, previous)
    manifest.update(template=template, lead=lead, state="pending_review", generation_state="complete",
        review_state="pending", authorship=("Campaign template text rendered from stored contact-record fields"
                                            if spec["template"] == c.CAMPAIGN_TEMPLATE else "Imported editorial copy")
                                           + (" and curated mockups" if mockups else "")
                                           + "; existing signature renderer; no model API calls",
        renderer_sha256=c._hash(c._json({name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                                       for name, path in renderers + ((("raster", raster.__file__),) if mockups else ())})),
        previous_manifest_sha256=c.verify_package(previous, root)[1] if previous else None,
        email_content_sha256=c._hash(c._json({k: email[k] for k in ("from", "subject", "body_text", "body_html")})))
    if signature is None:
        manifest["signature_artwork"] = False
    if mockups:
        manifest["mockups"] = {"alt": {view: draft["mockups"][view]["alt"] for view in views},
                               "description": draft["mockups"]["description"], "provenance": draft["mockups"]["provenance"],
                               **({"intro": draft["mockups"]["intro"]} if "intro" in draft["mockups"] else {}),
                               **({"layout": "single"} if views == raster.SINGLE_VIEWS else {})}
    manifest["content_id"] = content_id(manifest, spec, config, sources, draft)
    e = lambda value: html.escape(str(value), quote=True)
    figures = "".join(f'<figure><figcaption>{view.capitalize()} mockup (demo data)</figcaption>'
                      f'<img alt="{e(draft["mockups"][view]["alt"])}" style="max-width:100%;border:1px solid #ccc" '
                      f'src="data:image/svg+xml;base64,{base64.b64encode(mockups[view + ".svg"].encode()).decode()}"></figure>'
                      for view in views) if mockups else ""
    review = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
              f'<meta http-equiv="Content-Security-Policy" content="{c.CSP}">'
              '<title>Editorial content review</title></head><body>'
              f'<h1>{e(lead["company"])}</h1><p>Pending human content review. Sending disabled. '
              + ('Unaddressed; the mockups below are part of this content and reach email only as inline images '
                 'from a raster bundle of this package; no legal footer added. ' if mockups else
                 'Unaddressed; no concept images or legal footer added. ')
              + 'Signature appearance approval '
              'does not approve this message. Sender postal address and country remain unknown/deferred.</p>'
              f'<p>Package: {manifest["package_id"]}</p><p>Subject: {e(email["subject"])}</p>'
              '<a href="email-preview.html">View exact copy and signature</a>'
              f'<pre>{e(email["body_text"])}</pre>'
              + (f'<h2>Mockups</h2><p>{e(draft["mockups"]["description"])}</p>'
                 + (f'<p>HTML-only line above the mockups (not in plain text): {e(draft["mockups"]["intro"])}</p>'
                    if "intro" in draft["mockups"] else '') + '<p>Provenance: '
                 f'{e(draft["mockups"]["provenance"])}</p>{figures}' if mockups else '')
              + '<h2>Saved evidence and limitations</h2>'
              f'<pre>{e(c._json(sources))}</pre><h2>Proposed opportunity and source review</h2>'
              f'<pre>{e(c._json(spec))}</pre></body></html>')
    files = {"spec.json": c._json(spec), "config.json": c._json(config), "sources.json": c._json(sources),
        "draft-input.json": c._json(draft), **({"signature.json": c._json(signature)} if signature else {}),
        "email-preview.json": c._json(email), "email-preview.html": preview,
        "email-preview.txt": f'From: {email["from"]}\nSubject: {email["subject"]}\n\n{email["body_text"]}',
        "review.html": review, "content.json": c._json({"observed_facts": sources,
            **({"recipient_request": spec["request"]} if spec["template"] == c.REQUESTED_TEMPLATE else
               {"template_personalization": spec["personalization"]} if spec["template"] == c.CAMPAIGN_TEMPLATE else
               {"proposal": spec["proposal"]}),
            "visuals": ({"files": [view + ".svg" for view in views], **manifest["mockups"],
                         "example_data": "fictional demo data; not observed company operations"}
                        if mockups else "none; editorial copy only"), "copy_policy": "Human review must confirm no prices, accurate claims and one relevant CTA."}),
        "measurement.json": c._json({"scope": "Offline editorial import; no delivery or outcome collection"}), **mockups}
    return c._publish(files, manifest, root)


def verify_content(manifest, spec, config, sources, preview, draft, signature, mockups=None):
    """Bind exact copy, evidence, signature bytes, mockups and rendering to the approved package."""
    validate_draft(draft)
    signed = "signature" in draft
    if signed:
        sig.checked_signature({"signature_version": sig.VERSION, "signature": signature})
    views = draft_views(draft)
    expected = {view + ".svg": draft["mockups"][view]["sha256"] for view in views} if "mockups" in draft else {}
    # The single layout is chosen by the draft and must agree everywhere the package records it.
    single = bool(expected) and views == raster.SINGLE_VIEWS
    if ({name: raster.sha(data.encode()) for name, data in (mockups or {}).items()} != expected
            or manifest.get("template") != (VISUAL_TEMPLATE if expected else TEMPLATE)
            or raster.package_views(manifest) != (raster.SINGLE_VIEWS if single else raster.VIEWS)
            or config["visuals"]["layout"] != ("single" if single else "desktop_mobile")
            or draft["source_spec"] != spec or content_id(manifest, spec, config, sources, draft) != manifest["content_id"]
            or (signature or {}).get("sha256") != (draft["signature"]["sha256"] if signed else None)
            or manifest.get("signature_artwork", True) is not signed
            or any(preview[k] != draft["email"][k] for k in ("from", "subject", "body_text"))
            or not sig.is_signed_html(preview["body_html"], preview["body_text"], [], signature)):
        raise ValueError("Imported copy, signature or evidence references disagree.")
