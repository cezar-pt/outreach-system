import copy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from typer.testing import CliRunner

from app import concepts, schema as s
from app.cli import app
from app.capture import enqueue_captures, publish_capture
from app.jobs import claim
from test_capture import fake_result, request_for
from test_concepts import concept, pilot, snapshot


def test_repeatable_content_identity_and_config_lineage(db, concept, tmp_path):
    spec, _ = concept
    before = snapshot(db)
    first = concepts.generate_preview(db, spec, tmp_path)
    second = concepts.generate_preview(db, spec, tmp_path, previous=first["package_id"])
    assert first["package_id"] != second["package_id"] and first["content_id"] == second["content_id"]
    manifest, digest = concepts.verify_package(second["package_id"], tmp_path)
    assert digest == second["manifest_sha256"]
    assert manifest["previous_package_id"] == first["package_id"]
    cfg = copy.deepcopy(concepts.DEFAULT_CONFIG)
    cfg["subject"] = {"variant_id": "fixture-subject-b", "template": "A concept for {business_name}"}
    cfg["body"]["cta"] = "Would you like to discuss the idea?"
    cfg["body"]["length_target_words"] = {"min": 1, "max": 2}
    third = concepts.generate_preview(db, spec, tmp_path, config=cfg, previous=second["package_id"])
    other, _ = concepts.verify_package(third["package_id"], tmp_path)
    assert third["content_id"] != second["content_id"]
    assert other["configuration_sha256"] != manifest["configuration_sha256"]
    email = json.loads((Path(third["review"]).parent / "email-preview.json").read_text())
    assert email["subject_variant"] == "fixture-subject-b" and not email["within_length_target"]
    assert "Would you like to discuss the idea?" in email["body_text"]  # no truncation to the target
    assert before == snapshot(db)


def test_defaults_clean_copy_and_unavailable_measurements(db, concept, tmp_path):
    spec, _ = concept
    result = concepts.generate_preview(db, spec, tmp_path)
    directory = Path(result["review"]).parent
    email = json.loads((directory / "email-preview.json").read_text())
    manifest, _ = concepts.verify_package(result["package_id"], tmp_path)
    assert email["subject"] == "Growth Opportunities for " + manifest["lead"]["company"]
    assert email["body_text"].endswith("Kind regards,\nRobin Fixture\n")
    assert all(s not in email["body_text"] for s in ("INTERNAL", "postal address", "suppression", "blocked", "**"))
    assert "<strong>" not in email["body_html"] and "<b>" not in email["body_html"]
    assert "Real sender postal address" in Path(result["review"]).read_text()
    measurements = json.loads((directory / "measurement.json").read_text())
    assert measurements["package_id"] == result["package_id"]
    assert all(v["count"] is None for v in measurements["outcomes"].values())
    assert measurements["outcomes"]["opens"]["availability"] == "not_instrumented"
    assert measurements["outcomes"]["provider_accepted"]["availability"] == "not_connected"
    assert measurements["outcomes"]["inbox_placement"]["count"] is None


def test_generic_service_visual_content_and_long_text_fit(db, pilot, tmp_path):
    enqueue_captures(db, pilot)
    job = claim(db, stage="website_capture")
    request = request_for(db, job)
    result = fake_result(request["website_url"], "blocked")
    for page in result["pages"]:
        page["visible_text"] = "Heating and cooling services. Commercial property maintenance."
    capture = publish_capture(db, job, request, result, {}, tmp_path / "output/captures")
    with db.connect() as conn:
        page = conn.execute(select(s.evidence).where(s.evidence.c.capture_id == capture)).mappings().first()
    spec = {"version": 2, "template": "enquiry-v2", "lead_id": job["lead_id"], "lead_revision": 1,
        "source_review": {"reviewer": "Fixture source selector", "limitations": ["Synthetic fixture; concept approval pending."]},
        "proposal": {"title": "W" * 72, "rationale": "A proposed service request for property maintenance.",
            "categories": [{"label": label, "quote": "Heating and cooling services.", "evidence_id": page["id"]}
                           for label in ("Heating", "Cooling")]},
        "visual": {"eyebrow": "Proposed service enquiry", "intro": "W" * 200,
            "options_title": "What help would you like?", "details_title": "Property details",
            "sample_fields": [{"label": "W" * 32, "value": "W" * 64}] * 4, "action": "W" * 40}}
    package = concepts.generate_preview(db, spec, tmp_path)
    for filename in ("desktop.svg", "mobile.svg"):
        svg = ET.parse(Path(package["review"]).parent / filename).getroot()
        width, height = float(svg.attrib["width"]), float(svg.attrib["height"])
        for node in svg.iter():
            if node.tag.endswith("text"):
                assert float(node.attrib["x"]) + float(node.attrib["textLength"]) <= width - 23
                assert float(node.attrib["y"]) <= height - 24
            elif node.tag.endswith("rect") and "x" in node.attrib:
                assert float(node.attrib["y"]) + float(node.attrib["height"]) <= height
        assert "equipment" not in "".join(svg.itertext()).casefold()
        assert "Property details" in "".join(svg.itertext())
        # The footer follows content; there is no fixed empty tail.
        last = list(svg)[-1]
        assert height - float(last.attrib["y"]) <= 40


@pytest.mark.parametrize("cause,expected", [("missing", "incomplete"), ("tampered", "failed"), ("render", "failed")])
def test_explicit_noncomplete_package_states(db, concept, tmp_path, monkeypatch, cause, expected):
    spec, page = concept
    if cause == "missing":
        (tmp_path / page["text_path"]).unlink()
    elif cause == "tampered":
        (tmp_path / page["text_path"]).write_text("Changed source")
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("Never expose internal exception text in prospect assets")
        monkeypatch.setattr(concepts, "render_svg", fail)
    before = snapshot(db)
    result = concepts.generate_preview(db, spec, tmp_path)
    assert result["state"] == expected and result["review_state"] == "not_ready"
    directory = Path(result["review"]).parent
    assert not (directory / "desktop.svg").exists() and not (directory / "email-preview.txt").exists()
    assert "Never expose" not in Path(result["review"]).read_text()
    with pytest.raises(ValueError, match="complete"):
        concepts.record_review(result["package_id"], "approved", "Reviewer", "Fixture", result["manifest_sha256"], tmp_path)
    assert before == snapshot(db)


def test_review_chain_and_revisions_never_inherit_approval(db, concept, tmp_path):
    spec, _ = concept
    package = concepts.generate_preview(db, spec, tmp_path)
    directory = Path(package["review"]).parent
    original = {p:p.read_bytes() for p in directory.iterdir()}
    before = snapshot(db)
    with pytest.raises(ValueError, match="exact"):
        concepts.record_review(package["package_id"], "approved", "Fixture reviewer", "Checked", "wrong", tmp_path)
    approved = concepts.record_review(package["package_id"], "approved", "Fixture reviewer", "Synthetic approval fixture", package["manifest_sha256"], tmp_path)
    assert approved["review_state"] == "approved" and not approved["sendable"]
    assert approved["reviews"][0]["content_id"] == package["content_id"]
    changed = concepts.record_review(package["package_id"], "changes_requested", "Fixture reviewer", "Revise wording", package["manifest_sha256"], tmp_path)
    assert changed["reviews"][1]["previous_record_sha256"] == changed["reviews"][0]["record_sha256"]
    assert changed["state"] == "changes_requested" and len(changed["reviews"]) == 2
    revised = concepts.generate_preview(db, spec, tmp_path, previous=package["package_id"])
    assert concepts.package_status(revised["package_id"], tmp_path)["review_state"] == "pending"
    assert all(p.read_bytes() == value for p,value in original.items())
    assert snapshot(db) == before


def test_review_rejects_tampered_artifact_and_concurrent_write(db, concept, tmp_path):
    spec, _ = concept
    package = concepts.generate_preview(db, spec, tmp_path)
    folder = tmp_path / "output/concept-reviews" / package["package_id"]
    folder.mkdir(parents=True)
    (folder / ".review.lock").write_text("Another process")
    with pytest.raises(ValueError, match="active"):
        concepts.record_review(package["package_id"], "approved", "Reviewer", "Fixture", package["manifest_sha256"], tmp_path)
    (Path(package["review"]).parent / "email-preview.txt").write_text("Altered")
    with pytest.raises(ValueError, match="integrity"):
        concepts.package_status(package["package_id"], tmp_path)


def test_manifest_file_omission_and_review_reference_mismatch_fail_closed(db, concept, tmp_path):
    spec, _ = concept
    package = concepts.generate_preview(db, spec, tmp_path)
    manifest_file = Path(package["manifest"])
    original = manifest_file.read_bytes()
    manifest = json.loads(original)
    manifest["files"].pop("mobile.svg")
    manifest_file.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="manifest"):
        concepts.package_status(package["package_id"], tmp_path)
    manifest_file.write_bytes(original)
    concepts.record_review(package["package_id"], "approved", "Fixture reviewer", "Synthetic decision", package["manifest_sha256"], tmp_path)
    record_file = tmp_path / "output/concept-reviews" / package["package_id"] / "000001.json"
    record = json.loads(record_file.read_bytes())
    record["email_content_sha256"] = "wrong message"
    record_file.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="history"):
        concepts.package_status(package["package_id"], tmp_path)


def test_database_failure_has_an_explicit_state_without_query_details(db, concept, tmp_path, monkeypatch):
    spec, _ = concept
    def failure(*args, **kwargs):
        raise SQLAlchemyError("Sensitive query detail must not enter artifacts")
    monkeypatch.setattr(concepts, "resolve_sources", failure)
    package = concepts.generate_preview(db, spec, tmp_path)
    assert package["state"] == "failed"
    manifest, _ = concepts.verify_package(package["package_id"], tmp_path)
    assert manifest["error_code"] == "database_read_failed"
    assert "Sensitive" not in Path(package["review"]).read_text()


@pytest.mark.parametrize("change", ["unknown", "placeholder", "window", "length", "boolean", "tone"])
def test_only_current_preview_settings_are_accepted(change):
    config = copy.deepcopy(concepts.DEFAULT_CONFIG)
    if change == "unknown":
        config["provider"] = "Not selected"
    elif change == "placeholder":
        config["subject"]["template"] = "{business_name.__class__}"
    elif change == "window":
        config["sending_window"] = "all day"
    elif change == "length":
        config["body"]["length_target_words"] = {"min": 200, "max": 100}
    elif change == "boolean":
        config["visuals"]["include_in_review"] = "false"
    else:
        config["body"]["tone"] = "unsupported"
    with pytest.raises(ValueError):
        concepts.validate_config(config)


def test_visual_omission_preserves_assets_and_records_setting(db, concept, tmp_path):
    spec, _ = concept
    cfg = copy.deepcopy(concepts.DEFAULT_CONFIG)
    cfg["visuals"]["include_in_review"] = False
    cfg["visuals"]["email_inclusion"] = "none"
    package = concepts.generate_preview(db, spec, tmp_path, config=cfg)
    directory = Path(package["review"]).parent
    assert '<img ' not in (directory / "review.html").read_text()
    assert (directory / "desktop.svg").exists() and (directory / "mobile.svg").exists()
    assert "desktop" not in json.loads((directory / "email-preview.json").read_text())["body_text"]


def test_cli_roundtrip_and_incomplete_exit_status(db, concept, tmp_path, monkeypatch):
    if db.dialect.name != "sqlite":
        pytest.skip("Local preview CLI uses existing SQLite only")
    spec, page = concept
    file = tmp_path / "spec.json"
    file.write_text(json.dumps(spec))
    monkeypatch.setenv("DATABASE_URL", str(db.url))
    monkeypatch.setenv("SEND_MODE", "dry-run")
    original_generate, original_status, original_review = concepts.generate_preview, concepts.package_status, concepts.record_review
    monkeypatch.setattr(concepts, "generate_preview", lambda engine, value, **kwargs: original_generate(engine, value, root=tmp_path, **kwargs))
    # CLI entry points and their internally nested status lookups share the fixture root.
    monkeypatch.setattr(concepts, "package_status", lambda package_id, root=tmp_path: original_status(package_id, root))
    monkeypatch.setattr(concepts, "record_review", lambda *args: original_review(*args, root=tmp_path))
    runner = CliRunner()
    result = runner.invoke(app, ["concept-preview", str(file)])
    assert result.exit_code == 0, result.output
    package = json.loads(result.output)
    review = runner.invoke(app, ["concept-review", package["package_id"], "--decision", "approved", "--reviewer", "Fixture reviewer",
        "--notes", "Synthetic review fixture", "--manifest-sha256", package["manifest_sha256"]])
    assert review.exit_code == 0, review.output
    status = runner.invoke(app, ["concept-status", package["package_id"]])
    assert json.loads(status.output)["review_state"] == "approved"
    (tmp_path / page["text_path"]).unlink()
    result = runner.invoke(app, ["concept-preview", str(file), "--previous", package["package_id"]])
    assert result.exit_code == 1 and json.loads(result.output)["state"] == "incomplete"
