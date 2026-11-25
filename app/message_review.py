"""Offline immutable message revisions and final content review. No delivery gate."""
import hashlib
import json
from pathlib import Path
import time
import uuid

from sqlalchemy import inspect, select

from app.concepts import _hash, _json, _text, _uuid
from app.paths import ROOT
from app.review_lock import synchronized_review
from app.schema import (outbox, leads, eligibility, attempts, email_materializations,
                        email_revisions, email_revision_heads, final_message_reviews)


def _digest(record, field):
    return _hash(_json({k: v for k, v in record.items() if k != field}))


def _slot(message):
    return {k: message[k] for k in ("lead_id", "campaign", "step")}


def _locked_slot(conn, outbox_id):
    # Same lock order as materialization/import/assessment: lead, then outbox.
    lead_id = conn.execute(select(outbox.c.lead_id).where(outbox.c.id == outbox_id)).scalar_one()
    conn.execute(select(leads.c.id).where(leads.c.id == lead_id).with_for_update()).one()
    return dict(conn.execute(select(outbox).where(outbox.c.id == outbox_id).with_for_update()).mappings().one())


def _unsent(conn, message):
    if (message["state"] not in {"held", "draft"}
            or conn.execute(select(attempts.c.id).where(attempts.c.outbox_id == message["id"])).first()):
        raise ValueError("Only never-attempted held/draft messages can be revised or approved; reconcile delivery history first.")


def _revision(materialization, message, previous, operation_key, reviewer, reason):
    record = dict(id=str(uuid.uuid4()) if previous else message["id"], outbox_id=message["id"],
        number=previous["number"] + 1 if previous else 1, previous_revision_id=previous["id"] if previous else None,
        operation_key=operation_key, materialization_json=_json(dict(materialization)), slot_json=_json(_slot(message)),
        reviewer=reviewer, reason=reason, created_at=int(time.time()))
    record["revision_sha256"] = _digest(record, "revision_sha256")
    return record


def register_initial_revision(conn, materialization, message):
    record = _revision(materialization, message, None, _hash("initial:" + message["id"]),
                       "materializer", "Initial offline materialization; final review pending.")
    conn.execute(email_revisions.insert().values(**record))
    conn.execute(email_revision_heads.insert().values(outbox_id=message["id"], revision_id=record["id"]))
    return record


def _reviews(conn, revision, materialization):
    records = [dict(r) for r in conn.execute(select(final_message_reviews).where(
        final_message_reviews.c.revision_id == revision["id"]).order_by(final_message_reviews.c.sequence)).mappings()]
    previous = None
    for number, record in enumerate(records, 1):
        if (record["sequence"] != number or record["previous_record_sha256"] != previous
                or record["message_sha256"] != materialization["final_message_sha256"]
                or record["revision_sha256"] != revision["revision_sha256"]
                or record["record_sha256"] != _digest(record, "record_sha256")):
            raise ValueError("Final review history integrity failed.")
        previous = record["record_sha256"]
    return records


def _directory(root, outbox_id, revision):
    base = (Path(root) / "output/email-drafts").resolve()
    directory = base / outbox_id
    target = (directory if revision["number"] == 1 else directory / "revisions" / revision["id"]).resolve()
    if not target.is_relative_to(base):
        raise ValueError("Draft export escaped its private directory.")
    return target


def _files(materialization):
    from app.materialization import mime_bytes
    from app.visual_email import visual_files
    message = json.loads(materialization["message_json"])
    return {"message.json": materialization["message_json"].encode(), "trace.json": materialization["trace_json"].encode(),
        "message.txt": message["body_text"].encode(), "message.html": message["body_html"].encode(),
        "message.eml": mime_bytes(message), **visual_files(message)}


def _verify_export(root, revision, materialization):
    directory = _directory(root, revision["outbox_id"], revision)
    if not directory.exists():
        return
    # A parent containing only revision subdirectories is not an initial export.
    if revision["number"] == 1 and not any(p.is_file() for p in directory.iterdir()):
        return
    files = _files(materialization)
    manifest = json.loads((directory / "manifest.json").read_bytes())
    if (manifest["files"] != {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
            or manifest["outbox_id"] != revision["outbox_id"]
            or manifest["final_message_sha256"] != materialization["final_message_sha256"]
            or manifest["sendable"] is not False or manifest["final_message_approved"] is not False
            or {p.name for p in directory.iterdir() if p.is_file()} != set(files) | {"manifest.json"}
            or any((directory / name).read_bytes() != data for name, data in files.items())):
        raise ValueError("Existing export differs; it will not be overwritten.")


def load_revisions(conn, message, root=ROOT):
    """Verify all immutable versions, original materialization and current projection."""
    from app.materialization import _verify_stored
    records = [dict(r) for r in conn.execute(select(email_revisions).where(
        email_revisions.c.outbox_id == message["id"]).order_by(email_revisions.c.number)).mappings()]
    head = conn.execute(select(email_revision_heads.c.revision_id).where(
        email_revision_heads.c.outbox_id == message["id"])).scalar_one_or_none()
    if not records or head != records[-1]["id"]:
        raise ValueError("Message revision history/current pointer is missing or inconsistent.")
    history, previous = [], None
    for number, record in enumerate(records, 1):
        _uuid(record["id"])
        if (record["number"] != number or record["previous_revision_id"] != previous
                or record["revision_sha256"] != _digest(record, "revision_sha256")
                or json.loads(record["slot_json"]) != _slot(message)):
            raise ValueError("Message revision history integrity failed.")
        mat = json.loads(record["materialization_json"])
        payload = json.loads(mat["message_json"])
        if mat["outbox_id"] != message["id"]:
            raise ValueError("Revision belongs to another message.")
        projection = {**_slot(message), "recipient": payload["to"], "subject": payload["subject"],
                      "body_text": payload["body_text"]}
        projection["content_hash"] = _hash(projection["recipient"] + "\0" + projection["subject"] + "\0" + projection["body_text"])
        _verify_stored(mat, projection)
        if record["id"] == head:
            _verify_stored(mat, message)
        if number == 1:
            original = conn.execute(select(email_materializations).where(
                email_materializations.c.outbox_id == message["id"])).mappings().one()
            if dict(original) != mat:
                raise ValueError("Original materialization was altered.")
        _verify_export(root, record, mat)
        history.append({"revision": record, "materialization": mat, "message": payload,
                        "reviews": _reviews(conn, record, mat)})
        previous = record["id"]
    return history


def _eligibility_hash(conn, lead_id):
    row = conn.execute(select(eligibility).where(eligibility.c.lead_id == lead_id)).mappings().one_or_none()
    return _hash(_json(dict(row) if row else None))


def _view(conn, message, history, revision_id, approval_id, root, check_attempt_history=True, ignored_attempt_id=None):
    from app.materialization import _inspect
    target = next((item for item in history if item["revision"]["id"] == revision_id), None)
    if target is None:
        raise ValueError("Revision does not belong to this message.")
    revision, mat, payload, reviews = (target[k] for k in ("revision", "materialization", "message", "reviews"))
    trace = json.loads(mat["trace_json"])
    report, context = _inspect(conn.engine, mat["package_id"], mat["approval_id"], trace["sender_configuration"],
                         message["campaign"], message["step"], root, connection=conn, ignored_attempt_id=ignored_attempt_id)
    blockers = report["local_blockers"]
    if 'targeting' in trace and trace['targeting'] != context.get('targeting'):
        blockers.append('targeting_or_owner_permission_changed_since_materialization')
    elif 'targeting' not in trace and context.get('targeting',{}).get('policy',{}).get('explicit'):
        blockers.append('legacy_message_has_no_explicit_campaign_binding')
    if payload["image_mode"] == "visual" and context.get("assets") != payload.get("assets"):
        blockers.append("included_assets_do_not_match_current_bundle")
    if payload.get('signature') != context.get('signature'):
        blockers.append('included_signature_does_not_match_current_configuration')
    current = revision_id == history[-1]["revision"]["id"]
    if not current:
        blockers.append("message_revision_superseded")
    if check_attempt_history:
        try:
            _unsent(conn, message)
        except ValueError:
            blockers.append("message_has_delivery_state_or_attempt_history")
    latest = reviews[-1] if reviews else None
    review_blockers = []
    if latest is None:
        review_blockers.append("final_message_review_missing")
    elif latest["decision"] != "approved":
        review_blockers.append("final_message_review_" + latest["decision"])
    elif latest["eligibility_sha256"] != _eligibility_hash(conn, message["lead_id"]):
        review_blockers.append("eligibility_changed_since_final_review")
    if approval_id is not None and (latest is None or latest["id"] != approval_id):
        review_blockers.append("final_approval_id_not_current")
    usable = not blockers and not review_blockers
    if usable:
        report["delivery_blockers"].remove("final_addressed_message_review_missing")
    report["materialization_ready"] = not blockers
    from app.visual_email import asset_metadata
    assets = asset_metadata(payload.get("assets", []))
    displayed_message = {**payload, "assets": assets} if assets else payload
    included_signature = asset_metadata([payload['signature']])[0] if 'signature' in payload else None
    if included_signature is not None:
        displayed_message = {**displayed_message, 'signature': included_signature}
    return {"outbox_id": message["id"], "state": message["state"], "slot": _slot(message),
        "revision_id": revision_id, "revision_number": revision["number"], "revision_sha256": revision["revision_sha256"],
        "current_revision_id": history[-1]["revision"]["id"], "is_current": current,
        "final_message_sha256": mat["final_message_sha256"], "message": displayed_message,
        "requested_final_approval_id": approval_id,
        "footer": {k: trace["sender_configuration"][k] for k in ("postal_address", "opt_out_text")},
        "included_assets": assets, "included_signature": included_signature, "provenance": trace,
        "review_state": latest["decision"] if latest else "pending", "reviews": reviews,
        "final_review_ready": not blockers, "final_approval_usable": usable,
        "final_review_blockers": review_blockers, "readiness": report,
        "history": [{"revision_id": item["revision"]["id"], "number": item["revision"]["number"],
            "previous_revision_id": item["revision"]["previous_revision_id"],
            "revision_sha256": item["revision"]["revision_sha256"],
            "final_message_sha256": item["materialization"]["final_message_sha256"],
            "reviewer": item["revision"]["reviewer"], "reason": item["revision"]["reason"],
            "created_at": item["revision"]["created_at"], "reviews": item["reviews"]} for item in history],
        "sendable": False, "delivery_ready": False, "emails_sent": 0}


def revision_view(engine, outbox_id, revision_id=None, approval_id=None, root=ROOT):
    """Private exact-content view; approvals here are offline content decisions only."""
    _uuid(outbox_id)
    if revision_id is not None:
        _uuid(revision_id)
    if approval_id is not None:
        _uuid(approval_id)
    with engine.connect() as conn:
        message = dict(conn.execute(select(outbox).where(outbox.c.id == outbox_id)).mappings().one())
        try:
            if not inspect(conn).has_table("email_revisions"):
                raise ValueError("Message revision schema missing; no implicit migration.")
            history = load_revisions(conn, message, root)
            return _view(conn, message, history, revision_id or history[-1]["revision"]["id"], approval_id, root)
        except (ValueError, OSError, KeyError, TypeError):
            return {"outbox_id": outbox_id, "state": message["state"], "final_approval_usable": False,
                "final_review_ready": False, "message": None, "sendable": False, "delivery_ready": False,
                "readiness": {"materialization_ready": False, "local_blockers": ["materialized_draft_altered", "revision_unavailable"],
                              "sendable": False, "delivery_ready": False}}


@synchronized_review
def record_final_review(engine, outbox_id, revision_id, message_sha256, revision_sha256,
                        decision, reviewer, notes, previous_review_id=None, root=ROOT):
    _uuid(outbox_id)
    _uuid(revision_id)
    if decision not in {"approved", "rejected", "revoked"}:
        raise ValueError("Decision must be approved, rejected or revoked.")
    _text(reviewer, 255)
    _text(notes, 2000)
    request_key = _hash(_json(dict(outbox_id=outbox_id, revision_id=revision_id, message_sha256=message_sha256,
        revision_sha256=revision_sha256, decision=decision, reviewer=reviewer, notes=notes, previous_review_id=previous_review_id)))
    with engine.begin() as conn:
        message = _locked_slot(conn, outbox_id)
        history = load_revisions(conn, message, root)
        view = _view(conn, message, history, revision_id, None, root)
        if view["final_message_sha256"] != message_sha256 or view["revision_sha256"] != revision_sha256:
            raise ValueError("Review requires the exact message and immutable revision hashes.")
        existing = conn.execute(select(final_message_reviews).where(final_message_reviews.c.request_key == request_key)).mappings().one_or_none()
        if existing is not None:
            return {**view, "review_record": dict(existing), "created": False}
        latest = view["reviews"][-1] if view["reviews"] else None
        if (latest["id"] if latest else None) != previous_review_id:
            raise ValueError("Final review changed; inspect its latest decision before reviewing again.")
        if decision == "approved" and not view["final_review_ready"]:
            raise ValueError("Final review blocked by current revision, package, contact or delivery state.")
        record = dict(id=str(uuid.uuid4()), revision_id=revision_id, sequence=len(view["reviews"]) + 1,
            request_key=request_key, message_sha256=message_sha256, revision_sha256=revision_sha256,
            eligibility_sha256=_eligibility_hash(conn, message["lead_id"]), decision=decision, reviewer=reviewer,
            notes=notes, created_at=int(time.time()), previous_record_sha256=latest["record_sha256"] if latest else None)
        record["record_sha256"] = _digest(record, "record_sha256")
        conn.execute(final_message_reviews.insert().values(**record))
        history = load_revisions(conn, message, root)
        return {**_view(conn, message, history, revision_id, record["id"], root), "review_record": record, "created": True}


def revise_draft(engine, outbox_id, expected_revision_id, expected_revision_sha256,
                 package_id, approval_id, config, reviewer, reason, root=ROOT):
    """Compare-and-swap within one slot. The transaction never writes exports or attempts."""
    from app.materialization import _inspect, _message, mime_bytes
    _uuid(outbox_id)
    _uuid(expected_revision_id)
    _text(reviewer, 255)
    _text(reason, 2000)
    with engine.begin() as conn:
        message = _locked_slot(conn, outbox_id)
        _unsent(conn, message)
        history = load_revisions(conn, message, root)
        predecessor = next((h["revision"] for h in history if h["revision"]["id"] == expected_revision_id), None)
        if predecessor is None or predecessor["revision_sha256"] != expected_revision_sha256:
            raise ValueError("Expected predecessor revision/hash does not match this message.")
        report, context = _inspect(engine, package_id, approval_id, config, message["campaign"], message["step"],
                                   root, connection=conn)
        if not report["materialization_ready"]:
            raise ValueError("Replacement package/contact/configuration is blocked ("
                             + ", ".join(report["local_blockers"])[:400] + "); inspect email-readiness.")
        if context["lead"]["id"] != message["lead_id"]:
            raise ValueError("Replacement must belong to the same lead and slot.")
        payload, trace, request_key = _message(context, message["campaign"], message["step"])
        operation_key = _hash(_json(dict(outbox_id=outbox_id, predecessor=expected_revision_id,
            predecessor_sha256=expected_revision_sha256, request_key=request_key, reviewer=reviewer, reason=reason)))
        current = history[-1]
        existing = next((h for h in history if h["revision"]["operation_key"] == operation_key), None)
        if existing:
            if existing is not current:
                raise ValueError("Retried revision has since been superseded; it cannot be reactivated.")
            return {**_view(conn, message, history, current["revision"]["id"], None, root), "created": False}
        if current["revision"]["id"] != expected_revision_id:
            raise ValueError("Current revision changed; review the replacement before revising again.")
        if current["materialization"]["request_key"] == request_key:
            return {**_view(conn, message, history, current["revision"]["id"], None, root), "created": False}
        mat = dict(outbox_id=outbox_id, version=1, request_key=request_key,
            **{k: trace[k] for k in ("package_id", "package_manifest_sha256", "approval_id", "approval_record_sha256",
                "lead_revision", "content_id", "configuration_sha256", "sender_configuration_sha256")},
            final_message_sha256=hashlib.sha256(mime_bytes(payload)).hexdigest(), message_json=_json(payload), trace_json=_json(trace), created_at=int(time.time()))
        record = _revision(mat, message, current["revision"], operation_key, reviewer, reason)
        conn.execute(email_revisions.insert().values(**record))
        changed = conn.execute(email_revision_heads.update().where(email_revision_heads.c.outbox_id == outbox_id,
            email_revision_heads.c.revision_id == expected_revision_id).values(revision_id=record["id"]))
        if changed.rowcount != 1:
            raise ValueError("Current revision changed concurrently; transaction rolled back.")
        conn.execute(outbox.update().where(outbox.c.id == outbox_id).values(recipient=payload["to"],
            subject=payload["subject"], body_text=payload["body_text"],
            content_hash=_hash(payload["to"] + "\0" + payload["subject"] + "\0" + payload["body_text"]), state="held"))
        message = dict(conn.execute(select(outbox).where(outbox.c.id == outbox_id)).mappings().one())
        history = load_revisions(conn, message, root)
        return {**_view(conn, message, history, record["id"], None, root), "created": True}
