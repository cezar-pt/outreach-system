import copy
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import uuid

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app import concepts as c, draft_import as d, materialization as m, message_review as r, raster, schema as s
from app.cli import app
from app.outbox import reserve_attempt, record_outcome
from app.policy import record_eligibility, suppress
from synthetic_identity import CLOSING, CONTACT_TEXT
from test_concepts import concept, pilot, snapshot
from test_materialization import configured
from test_message_review import decide, hashes, revise
from test_signature import signed_config, synthetic_png
from test_visual_email import fonts


@pytest.fixture
def editorial(concept, signed_config):
    return {"version": 1, "source_spec": concept[0],
            "email": {"from": "hello@northwind.example.org", "subject": "Growth Opportunities for Fixture Company",
                      "body_text": "Hello fixture team,\n\nA tailored proposal & <literal text>.\n\nWhat details help your team?"
                                   + CLOSING + CONTACT_TEXT + "\n"},
            "signature": signed_config["signature"]}


def approve(db, editorial, root, previous=None):
    package = d.import_draft(db, editorial, root, previous)
    status = c.record_review(package["package_id"], "approved", "Synthetic reviewer", "Fixture only",
                             package["manifest_sha256"], root)
    package["approval_id"] = status["reviews"][-1]["review_id"]
    return package


def eligible(db, editorial):
    with db.connect() as conn:
        lead = dict(conn.execute(select(s.leads).where(s.leads.c.id == editorial["source_spec"]["lead_id"])).mappings().one())
    record_eligibility(db, lead["email"], "eligible", "Synthetic fixture", "Synthetic evidence", "Test reviewer")
    return lead


def materialize(db, package, config, root):
    return m.materialize_email(db, package["package_id"], package["approval_id"], config, root=root)


def test_exact_copy_pending_no_database_writes_or_generated_mockups(db, editorial, signed_config, tmp_path):
    before = snapshot(db)
    package = d.import_draft(db, editorial, tmp_path)
    directory = Path(package["review"]).parent
    preview = json.loads((directory / "email-preview.json").read_bytes())
    assert all(preview[k] == value for k, value in editorial["email"].items())
    assert '&lt;literal text&gt;' in preview["body_html"]
    assert 'width="480"' in preview["body_html"] and 'https://northwind.example.org' in preview["body_html"]
    assert json.loads((directory / "sources.json").read_bytes()) == c.resolve_sources(db, editorial["source_spec"], tmp_path)[1]
    assert not list(directory.glob("*.svg"))
    assert c.package_status(package["package_id"], tmp_path)["reviews"] == []
    report = m.email_readiness(db, package["package_id"], None,
                              {**signed_config, "postal_address": None}, root=tmp_path)
    assert {"package_approval_missing", "postal_address_missing"} <= set(report["local_blockers"])
    # A valid address needs no separate eligibility assessment.
    assert not any(b.startswith("contact_eligibility") for b in report["local_blockers"])
    assert not report["sendable"] and before == snapshot(db)


def test_import_to_mime_final_review_and_same_slot_revision(db, editorial, signed_config, tmp_path):
    eligible(db, editorial)
    first = approve(db, editorial, tmp_path)
    result = materialize(db, first, signed_config, tmp_path)
    assert result["created"], result
    directory = Path(m.export_draft(db, result["outbox_id"], tmp_path))
    original_files = hashes(directory)
    parsed = BytesParser(policy=policy.default).parsebytes((directory / "message.eml").read_bytes())
    text = parsed.get_body(preferencelist=("plain",)).get_content().replace("\r\n", "\n")
    assert text == editorial["email"]["body_text"] + "\n" + signed_config["postal_address"] + "\n" + signed_config["opt_out_text"] + "\n"
    assert str(parsed["Subject"]) == editorial["email"]["subject"]
    assert [p.get_payload(decode=True) for p in parsed.walk() if p.get_content_type() == "image/png"] == [synthetic_png()]
    view = r.revision_view(db, result["outbox_id"], root=tmp_path)
    approved = decide(db, view, tmp_path)
    assert approved["final_approval_usable"] and not approved["sendable"]
    before = snapshot(db)
    changed = copy.deepcopy(editorial)
    changed["email"]["body_text"] = changed["email"]["body_text"].replace("tailored proposal", "revised proposal")
    pending = d.import_draft(db, changed, tmp_path, first["package_id"])
    blocked = m.materialize_email(db, pending["package_id"], first["approval_id"], signed_config, root=tmp_path)
    assert not blocked["created"] and "package_approval_missing" in blocked["readiness"]["local_blockers"]
    assert before == snapshot(db)
    assert hashes(directory) == original_files
    review = c.record_review(pending["package_id"], "approved", "Fixture reviewer", "Changed synthetic copy",
                             pending["manifest_sha256"], tmp_path)
    pending["approval_id"] = review["reviews"][-1]["review_id"]
    revised = revise(db, view, pending, signed_config, tmp_path)
    current = r.revision_view(db, result["outbox_id"], root=tmp_path)
    assert current["revision_id"] != view["revision_id"] and not current["final_approval_usable"]
    assert snapshot(db)["final_message_reviews"] == before["final_message_reviews"]
    assert all((directory / name).read_bytes() for name in original_files)
    assert {name: hashes(directory)[name] for name in original_files} == original_files
    decide(db, current, tmp_path)
    with pytest.raises(ValueError, match="not ready"):
        reserve_attempt(db, result["outbox_id"])


@pytest.mark.parametrize("mutation", ["header", "sender", "closing", "controls", "extra", "quote", "lead", "signature"])
def test_invalid_import_never_publishes_or_mutates(db, editorial, tmp_path, mutation):
    before = snapshot(db)
    if mutation == "header":
        editorial["email"]["subject"] += "\nBcc: hidden@example.com"
    elif mutation == "sender":
        editorial["email"]["from"] = "other@example.com"
    elif mutation == "closing":
        editorial["email"]["body_text"] = "Changed signoff"
    elif mutation == "controls":
        editorial["email"]["body_text"] = "\u202e" + editorial["email"]["body_text"]
    elif mutation == "extra":
        editorial["email"]["body_html"] = "<script>untrusted</script>"
    elif mutation == "quote":
        editorial["source_spec"]["proposal"]["categories"][0]["quote"] += " invented fact"
    elif mutation == "lead":
        editorial["source_spec"]["lead_revision"] += 1
    else:
        editorial["signature"]["sha256"] = "0" * 64
    with pytest.raises(ValueError):
        d.import_draft(db, editorial, tmp_path)
    assert before == snapshot(db) and not (tmp_path / "output/concepts").exists()


@pytest.mark.parametrize("mutation", ["missing_signature", "changed_signature", "source", "revoke", "copy", "suppression", "reply_hold", "accepted", "unknown"])
def test_changes_and_operational_holds_survive_import(db, editorial, signed_config, tmp_path, concept, mutation):
    lead = eligible(db, editorial)
    package = approve(db, editorial, tmp_path)
    if mutation in {"accepted", "unknown"}:
        result = materialize(db, package, signed_config, tmp_path)
        view = r.revision_view(db, result["outbox_id"], root=tmp_path)
        decide(db, view, tmp_path)
        with db.begin() as conn:
            conn.execute(s.outbox.update().where(s.outbox.c.id == result["outbox_id"]).values(state="ready"))
        attempt = reserve_attempt(db, result["outbox_id"])
        record_outcome(db, attempt, mutation, "Synthetic receipt")
    elif mutation == "missing_signature":
        signed_config.pop("signature")
    elif mutation == "changed_signature":
        from app.raster import sha
        path = tmp_path / signed_config["signature"]["path"]
        path.write_bytes(synthetic_png(80))
        signed_config["signature"] = {**signed_config["signature"], "sha256": sha(path.read_bytes())}
    elif mutation == "source":
        (tmp_path / concept[1]["text_path"]).write_text("changed source")
    elif mutation == "revoke":
        c.record_review(package["package_id"], "changes_requested", "Fixture", "Revoke fixture",
                        package["manifest_sha256"], tmp_path)
    elif mutation == "copy":
        (Path(package["review"]).parent / "email-preview.txt").write_text("changed copy")
    elif mutation == "suppression":
        suppress(db, lead["email"], "Synthetic stop")
    elif mutation == "reply_hold":
        with db.begin() as conn:
            event = str(uuid.uuid4())
            conn.execute(s.gmail_mailbox_messages.insert().values(id=event, provider_id="fixture-reply", content_sha256="0"*64,
                resource_json="{}", classification="reply", reason="Fixture", received_at=1))
            conn.execute(s.gmail_contact_holds.insert().values(email_key=lead["email_key"], lead_id=lead["id"],
                event_id=event, reason="Fixture reply", created_at=1))
    before = snapshot(db)
    # A fresh import never clears a stop or accepted/uncertain attempt.
    if mutation in {"suppression", "reply_hold", "accepted", "unknown"}:
        package = approve(db, editorial, tmp_path, package["package_id"])
    result = materialize(db, package, signed_config, tmp_path)
    assert not result["created"] and result["readiness"]["local_blockers"]
    assert not result["readiness"]["sendable"] and before == snapshot(db)


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("db", ["sqlite"], indirect=True)
def test_cli_import_uses_readonly_database(db, editorial, tmp_path, monkeypatch, valid):
    document = tmp_path / "import.json"
    if not valid:
        editorial["email"]["subject"] = "Invalid\nheader"
    document.write_text(json.dumps(editorial), encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", str(db.url))
    original = d.import_draft
    def run(engine, draft, **kwargs):
        with engine.connect() as conn:
            with pytest.raises(Exception, match="readonly"):
                conn.exec_driver_sql("UPDATE leads SET revision=revision+1")
        return original(engine, draft, tmp_path, **kwargs)
    monkeypatch.setattr(d, "import_draft", run)
    before = snapshot(db)
    result = CliRunner().invoke(app, ["email-import-draft", str(document)])
    assert result.exit_code == (0 if valid else 1), result.output
    assert before == snapshot(db)


def mockup_files(root, label="Demo data", folder="data/mockups/fixture", intro=None):
    """Pinned synthetic desktop/mobile SVGs within the allowlisted subset."""
    pinned = {}
    for view, width in (("desktop", 400), ("mobile", 200)):
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="120" viewBox="0 0 {width} 120" role="img">'
               f'<title>Fixture mockup</title><rect x="0" y="0" width="{width}" height="120" fill="#f4f3ee"/>'
               f'<text x="10" y="30" font-family="Arial, sans-serif" font-size="14" fill="#183c35">{label} {view}</text></svg>').encode()
        path = root / folder / f"{view}.svg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(svg)
        pinned[view] = {"path": f"{folder}/{view}.svg", "sha256": hashlib.sha256(svg).hexdigest(),
                        "alt": f"{view.capitalize()} mockup with demo data"}
    return {**pinned, "description": "Fixture mockups", "provenance": "Synthetic test drawing", **({"intro": intro} if intro else {})}


@pytest.fixture
def visual_editorial(editorial, tmp_path):
    return {**editorial, "version": 2, "mockups": mockup_files(tmp_path)}


def test_visual_import_owns_its_mockups_and_sends_them_only_inline(db, visual_editorial, signed_config, fonts, tmp_path):
    eligible(db, visual_editorial)
    package = approve(db, visual_editorial, tmp_path)
    directory = Path(package["review"]).parent
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["template"] == d.VISUAL_TEMPLATE and manifest["mockups"]["description"] == "Fixture mockups"
    assert all((directory / f"{v}.svg").read_bytes() == (tmp_path / f"data/mockups/fixture/{v}.svg").read_bytes()
               for v in ("desktop", "mobile"))
    assert json.loads((directory / "config.json").read_bytes())["visuals"]["email_inclusion"] == "separate_artifacts"
    assert "data:image/svg+xml;base64," in (directory / "review.html").read_text(encoding="utf-8")
    # The mockups are part of the reviewed content: a text-only message is refused, not sent without them.
    text_only = materialize(db, package, signed_config, tmp_path)
    assert not text_only["created"] and "editorial_mockups_require_visual_mode" in text_only["readiness"]["local_blockers"]
    bundle = raster.export_rasters(package["package_id"], fonts, scale=2, root=tmp_path)
    assert [a["alt"] for a in bundle["assets"]] == ["Desktop mockup with demo data", "Mobile mockup with demo data"]
    visual = {**signed_config, "image_mode": "visual", "raster_bundle_id": bundle["bundle_id"],
              "raster_manifest_sha256": bundle["manifest_sha256"]}
    result = materialize(db, package, visual, tmp_path)
    assert result["created"], result
    parsed = BytesParser(policy=policy.default).parsebytes((Path(m.export_draft(db, result["outbox_id"], tmp_path)) / "message.eml").read_bytes())
    images = {str(p["Content-ID"]).strip("<>"): p.get_payload(decode=True) for p in parsed.walk() if p.get_content_type() == "image/png"}
    expected = {f'{a["filename"][:-4]}-{a["sha256"]}@northwind.example.org': (Path(bundle["directory"]) / a["filename"]).read_bytes()
                for a in bundle["assets"]}
    assert {k: v for k, v in images.items() if not k.startswith("signature-")} == expected
    html = parsed.get_body(preferencelist=("html",)).get_content()
    assert set(re.findall(r'src="cid:([^"]+)"', html)) == set(images)
    assert "cid:" not in parsed.get_body(preferencelist=("plain",)).get_content()
    # The package keeps its own copy; changing it afterwards fails verification instead of sending other images.
    (directory / "desktop.svg").write_bytes((directory / "desktop.svg").read_bytes().replace(b"Demo data", b"Demo dat4"))
    report = m.email_readiness(db, package["package_id"], package["approval_id"], visual, root=tmp_path)
    assert "package_or_approval_integrity_failed" in report["local_blockers"]


@pytest.mark.parametrize("mutation", ["unlabelled", "alt", "hash", "escape", "script", "requested"])
def test_invalid_mockups_never_publish(db, visual_editorial, tmp_path, mutation):
    before = snapshot(db)
    mockups = visual_editorial["mockups"]
    if mutation == "unlabelled":
        visual_editorial["mockups"] = mockup_files(tmp_path, label="Example")
    elif mutation == "alt":
        mockups["mobile"]["alt"] = "Mobile mockup"
    elif mutation == "hash":
        mockups["desktop"]["sha256"] = "0" * 64
    elif mutation == "escape":
        visual_editorial["mockups"] = mockup_files(tmp_path, folder="data/elsewhere")
    elif mutation == "script":
        path = tmp_path / mockups["desktop"]["path"]
        path.write_bytes(path.read_bytes().replace(b"</svg>", b"<script>alert(1)</script></svg>"))
        mockups["desktop"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    else:
        visual_editorial["source_spec"]["template"] = c.REQUESTED_TEMPLATE
    with pytest.raises(ValueError):
        d.import_draft(db, visual_editorial, tmp_path)
    assert before == snapshot(db) and not (tmp_path / "output/concepts").exists()
