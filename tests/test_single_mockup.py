"""One captioned concept image (draft version 3, raster bundle version 2, presentation version 3)."""
import copy
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re

import pytest

from app import concepts as c, draft_import as d, materialization as m, message_review as review, raster, signature, visual_email
from synthetic_identity import DOMAIN, NORTHWIND
from test_concepts import concept, pilot, snapshot
from test_draft_import import approve, editorial, eligible, materialize, mockup_files
from test_materialization import configured
from test_message_review import decide, hashes, revise
from test_signature import signed_config
from test_visual_email import fonts, stored_payload

CAPTION = "Illustrative estimate page — fictional demo data."
ALT = "Illustrative repair-estimate page showing itemized costs and customer response options. Fictional demo data."


def concept_file(root, width=300, label="Demo data", folder="data/mockups/single"):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="160" viewBox="0 0 {width} 160" role="img">'
           f'<title>Fixture concept</title><rect x="0" y="0" width="{width}" height="160" fill="#f4f3ee"/>'
           f'<text x="10" y="30" font-family="Arial, sans-serif" font-size="14" fill="#183c35">{label} concept</text></svg>').encode()
    path = root / folder / "concept.svg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(svg)
    return {"concept": {"path": f"{folder}/concept.svg", "sha256": hashlib.sha256(svg).hexdigest(), "alt": ALT},
            "description": "One fixture concept screen", "provenance": "Synthetic test drawing", "intro": CAPTION}


@pytest.fixture
def single_editorial(editorial, tmp_path):
    return {**editorial, "version": d.SINGLE_DRAFT, "mockups": concept_file(tmp_path)}


def visual(config, bundle):
    return {**config, "image_mode": "visual", "raster_bundle_id": bundle["bundle_id"],
            "raster_manifest_sha256": bundle["manifest_sha256"]}


@pytest.fixture
def single_message(db, single_editorial, signed_config, fonts, tmp_path):
    eligible(db, single_editorial)
    package = approve(db, single_editorial, tmp_path)
    bundle = raster.export_rasters(package["package_id"], fonts, scale=2, root=tmp_path)
    created = materialize(db, package, visual(signed_config, bundle), tmp_path)
    assert created["created"], created
    return package, bundle, created


def test_single_concept_is_imported_rendered_and_sent_only_once_inline(db, single_message, signed_config, tmp_path):
    package, bundle, created = single_message
    directory = Path(package["review"]).parent
    manifest = json.loads((directory / "manifest.json").read_bytes())
    # The package owns exactly one source; no second asset is generated to satisfy the pair format.
    assert manifest["mockups"]["layout"] == "single" and manifest["mockups"]["alt"] == {"concept": ALT}
    assert {"concept.svg"} == {name for name in manifest["files"] if name.endswith(".svg")}
    assert json.loads((directory / "config.json").read_bytes())["visuals"]["layout"] == "single"
    record = json.loads((Path(bundle["directory"]) / "manifest.json").read_bytes())
    assert record["version"] == raster.SINGLE_VERSION and record["layout"] == "single"
    assert sorted(p.name for p in Path(bundle["directory"]).iterdir()) == ["concept.png", "manifest.json"]
    payload = stored_payload(db, created["outbox_id"])
    assert payload["presentation_version"] == visual_email.SINGLE_PRESENTATION
    assert [a["filename"] for a in payload["assets"]] == ["concept.png"] and payload["mockup_intro"] == CAPTION
    parsed = BytesParser(policy=policy.default).parsebytes((Path(m.export_draft(db, created["outbox_id"], tmp_path)) / "message.eml").read_bytes())
    images = [p for p in parsed.walk() if p.get_content_type() == "image/png"]
    assert [p.get_filename() for p in images] == ["concept.png", "signature.png"]
    html = parsed.get_body(preferencelist=("html",)).get_content()
    plain = parsed.get_body(preferencelist=("plain",)).get_content()
    assert re.findall(r'src="cid:([^"]+)"', html) == [str(p["Content-ID"]).strip("<>") for p in images]
    # One caption, directly above the only concept image; no automatic pair labels; HTML-only.
    assert html.count(CAPTION) == 1 and html.index(CAPTION) < html.index("cid:concept-") < html.index(NORTHWIND["sign_off"])
    assert "readable detail" not in html and "Desktop concept" not in html and "Mobile concept" not in html
    assert CAPTION not in plain and "cid:" not in plain
    assert f'alt="{ALT}"' in html and 'max-width:300px' in html
    view = review.revision_view(db, created["outbox_id"], root=tmp_path)
    assert [a["filename"] for a in view["included_assets"]] == ["concept.png"]
    assert decide(db, view, tmp_path)["final_approval_usable"]


def test_pair_packages_and_bundles_keep_their_original_format(db, editorial, signed_config, fonts, tmp_path):
    pair = {**editorial, "version": 2, "mockups": mockup_files(tmp_path)}
    eligible(db, pair)
    package = approve(db, pair, tmp_path)
    manifest = json.loads((Path(package["review"]).parent / "manifest.json").read_bytes())
    assert "layout" not in manifest["mockups"]
    assert json.loads((Path(package["review"]).parent / "config.json").read_bytes())["visuals"]["layout"] == "desktop_mobile"
    bundle = raster.export_rasters(package["package_id"], fonts, scale=1, root=tmp_path)
    record = json.loads((Path(bundle["directory"]) / "manifest.json").read_bytes())
    assert record["version"] == raster.VERSION and "layout" not in record
    created = materialize(db, package, visual(signed_config, bundle), tmp_path)
    payload = stored_payload(db, created["outbox_id"])
    assert payload["presentation_version"] == 2 and [a["filename"] for a in payload["assets"]] == ["desktop.png", "mobile.png"]
    assert "Desktop view" in payload["body_html"] and "Mobile view" in payload["body_html"]
    # A message stored before the plain headings (1 November 2026) still verifies with its original wording.
    legacy = payload["body_html"].replace(">Desktop view<", ">Desktop concept / overview<").replace(
        ">Mobile view<", ">Mobile concept / readable detail<")
    assert signature.is_signed_html(legacy, payload["body_text"], payload["assets"], payload["signature"],
                                    payload.get("mockup_intro"))


def tamper(payload, mutation):
    concept_asset = payload["assets"][0]
    if mutation == "pair_version":
        payload["presentation_version"] = 2
    elif mutation == "unversioned":
        del payload["presentation_version"]
    elif mutation == "pair_assets":
        payload["assets"] = [{**concept_asset, "filename": "desktop.png"}, {**concept_asset, "filename": "mobile.png"}]
    elif mutation == "duplicate":
        payload["assets"] = [concept_asset, concept_asset]
    elif mutation == "missing":
        payload["assets"] = []
    elif mutation == "unexpected":
        payload["assets"] = [concept_asset, {**concept_asset, "filename": "extra.png"}]
    elif mutation == "not_an_asset":
        payload["assets"] = ["concept.png"]
    elif mutation == "cid":
        payload["assets"] = [{**concept_asset, "cid": "mobile-" + concept_asset["sha256"] + "@" + DOMAIN}]
    elif mutation == "hash":
        payload["assets"] = [{**concept_asset, "sha256": "0" * 64}]
    elif mutation == "caption_removed":
        del payload["mockup_intro"]
    elif mutation == "caption_changed":
        payload["mockup_intro"] = "Something else."
    elif mutation == "label_added":
        payload["body_html"] = payload["body_html"].replace(
            "<img src=\"cid:concept-", '<p style="margin:24px 0 10px;font-size:16px">Mobile concept / readable detail</p><img src="cid:concept-', 1)
    elif mutation == "pre_fix_banner":
        payload["body_html"] = signature.signed_html(payload["body_text"], payload["assets"], payload["signature"],
                                                     payload["mockup_intro"], signature.LEGACY_BANNER_STYLE)
    elif mutation == "unsigned":
        del payload["signature"], payload["signature_version"]
    elif mutation == "text_only":
        payload.update(image_mode="text_only", assets=[])
    return payload


@pytest.mark.parametrize("mutation", ["pair_version", "unversioned", "pair_assets", "duplicate", "missing", "unexpected",
                                      "not_an_asset", "cid", "hash", "caption_removed", "caption_changed", "label_added",
                                      "pre_fix_banner", "unsigned", "text_only"])
def test_tampered_single_presentation_is_rejected(db, single_message, mutation):
    payload = stored_payload(db, single_message[2]["outbox_id"])
    m.mime_bytes(copy.deepcopy(payload))  # The untouched stored message is valid.
    with pytest.raises(ValueError):
        m.mime_bytes(tamper(payload, mutation))


def test_bundle_layout_must_match_its_package(db, single_editorial, editorial, signed_config, fonts, tmp_path):
    eligible(db, single_editorial)
    single = approve(db, single_editorial, tmp_path)
    single_bundle = raster.export_rasters(single["package_id"], fonts, scale=1, root=tmp_path)
    pair = approve(db, {**editorial, "version": 2, "mockups": mockup_files(tmp_path)}, tmp_path)
    pair_bundle = raster.export_rasters(pair["package_id"], fonts, scale=1, root=tmp_path)
    for package, bundle in ((single, pair_bundle), (pair, single_bundle)):
        before = snapshot(db)
        result = materialize(db, package, visual(signed_config, bundle), tmp_path)
        assert not result["created"] and "raster_assets_missing_altered_or_mismatched" in result["readiness"]["local_blockers"]
        assert snapshot(db) == before
    # A bundle manifest edited to claim the other layout no longer matches its content-derived identity.
    path = Path(single_bundle["directory"]) / "manifest.json"
    edited = json.loads(path.read_bytes())
    edited.pop("layout")
    edited["version"] = raster.VERSION
    path.write_bytes(c._json(edited).encode())
    with pytest.raises(ValueError):
        raster.load_bundle(single_bundle["bundle_id"], raster.sha(path.read_bytes()), single["package_id"],
                           c.verify_package(single["package_id"], tmp_path)[1], tmp_path)


def test_renderer_accepts_only_a_pair_or_one_concept(fonts, tmp_path):
    svg = concept_file(tmp_path)
    data = (tmp_path / svg["concept"]["path"]).read_bytes()
    output, images = raster._render({"concept": data}, fonts, 1)
    assert set(images) == {"concept"} and raster.png_dimensions(images["concept"]) == (300, 160)
    for request in ({"desktop": data, "concept": data}, {"mobile": data}, {"other": data}):
        with pytest.raises(ValueError):
            raster._render(request, fonts, 1)


@pytest.mark.parametrize("mutation", ["no_caption", "pair_keys", "wide", "unlabelled", "alt", "pair_in_v2", "requested"])
def test_invalid_single_drafts_never_publish(db, single_editorial, tmp_path, mutation):
    before = snapshot(db)
    mockups = single_editorial["mockups"]
    if mutation == "no_caption":
        del mockups["intro"]
    elif mutation == "pair_keys":
        single_editorial["mockups"] = {**mockup_files(tmp_path), "intro": CAPTION}
    elif mutation == "wide":
        single_editorial["mockups"] = concept_file(tmp_path, width=d.MAX_SINGLE_WIDTH + 1)
    elif mutation == "unlabelled":
        single_editorial["mockups"] = concept_file(tmp_path, label="Example")
    elif mutation == "alt":
        mockups["concept"]["alt"] = "Estimate page"
    elif mutation == "pair_in_v2":
        single_editorial["version"] = 2
    else:
        single_editorial["source_spec"]["template"] = c.REQUESTED_TEMPLATE
    with pytest.raises(ValueError):
        d.import_draft(db, single_editorial, tmp_path)
    assert before == snapshot(db) and not (tmp_path / "output/concepts").exists()


def test_generated_previews_still_refuse_the_single_layout():
    config = copy.deepcopy(c.DEFAULT_CONFIG)
    config["visuals"]["layout"] = "single"
    with pytest.raises(ValueError):
        c.validate_config(config)
    c.validate_config(config, ("desktop_mobile", "single"))


def test_layout_disagreement_inside_a_package_fails_verification(db, single_message, signed_config, tmp_path):
    package, bundle, _ = single_message
    directory = Path(package["review"]).parent
    config = json.loads((directory / "config.json").read_bytes())
    config["visuals"]["layout"] = "desktop_mobile"
    manifest = json.loads((directory / "manifest.json").read_bytes())
    with pytest.raises(ValueError):
        d.verify_content(manifest, json.loads((directory / "spec.json").read_bytes()), config,
                         json.loads((directory / "sources.json").read_bytes()),
                         json.loads((directory / "email-preview.json").read_bytes()),
                         json.loads((directory / "draft-input.json").read_bytes()),
                         json.loads((directory / "signature.json").read_bytes()),
                         {"concept.svg": (directory / "concept.svg").read_text(encoding="utf-8")})


def test_changing_the_presentation_needs_a_fresh_final_approval(db, editorial, signed_config, fonts, tmp_path):
    pair_draft = {**editorial, "version": 2, "mockups": mockup_files(tmp_path)}
    eligible(db, pair_draft)
    pair = approve(db, pair_draft, tmp_path)
    pair_bundle = raster.export_rasters(pair["package_id"], fonts, scale=1, root=tmp_path)
    created = materialize(db, pair, visual(signed_config, pair_bundle), tmp_path)
    view = review.revision_view(db, created["outbox_id"], root=tmp_path)
    approved = decide(db, view, tmp_path)
    assert approved["final_approval_usable"]
    export = Path(m.export_draft(db, created["outbox_id"], tmp_path))
    before = hashes(export)
    # Same copy, single presentation: a different draft, so a different package with its own approval.
    single = approve(db, {**editorial, "version": d.SINGLE_DRAFT, "mockups": concept_file(tmp_path)}, tmp_path, pair["package_id"])
    assert single["package_id"] != pair["package_id"]
    single_bundle = raster.export_rasters(single["package_id"], fonts, scale=1, root=tmp_path)
    # The slot cannot silently take the other presentation.
    blocked = materialize(db, single, visual(signed_config, single_bundle), tmp_path)
    assert not blocked["created"] and "outbox_slot_has_different_request" in blocked["readiness"]["local_blockers"]
    replaced = revise(db, view, single, visual(signed_config, single_bundle), tmp_path, "Synthetic single-image presentation")
    assert replaced["message"]["presentation_version"] == visual_email.SINGLE_PRESENTATION
    assert replaced["final_message_sha256"] != view["final_message_sha256"] and not replaced["final_approval_usable"]
    prior = review.revision_view(db, created["outbox_id"], view["revision_id"], approved["review_record"]["id"], tmp_path)
    assert not prior["final_approval_usable"] and hashes(export) == before
    assert decide(db, replaced, tmp_path)["final_approval_usable"]
