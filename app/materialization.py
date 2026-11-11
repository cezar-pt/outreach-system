"""Offline addressed email drafts linked to the existing outbox. No transport."""
from contextlib import nullcontext
from email.message import EmailMessage
from email.policy import SMTP
import hashlib
import html
import json
from pathlib import Path
import time
import unicodedata
import uuid

from sqlalchemy import inspect, select

from app import identity
from app.concepts import (_hash, _json, _uuid, package_status, resolve_sources,
                          validate_config, validate_spec, verify_package)
from app.normalize import email_address
from app.outbox import save_draft_on_connection
from app.paths import ROOT
from app.policy import blocked_reasons
from app.schema import leads, eligibility, outbox, attempts, email_materializations
from app.raster import MAX_MESSAGE_BYTES
from app.campaigns import targeting_context

VERSION = 1
CONFIG_FIELDS = {"version", "config_id", "from_email", "reply_to", "postal_address", "opt_out_text", "image_mode",
                 "raster_bundle_id", "raster_manifest_sha256", "signature"}
DELIVERY_BLOCKERS = ["sending_disabled", "final_addressed_message_review_missing", "live_final_authorization_not_implemented",
    "reply_ingestion_not_implemented", "quota_reservations_not_implemented", "provider_policy_and_authentication_unverified",
    "provider_events_and_reconciliation_not_implemented", "live_unsubscribe_safeguards_not_implemented",
    "email_client_rendering_unverified"]


def _header(value, maximum=255):
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in value)):
        raise ValueError("Invalid header value.")
    return value


def _address(value):
    _header(value, 320)
    return email_address(value)[0]


def _sender_config(config):
    issues = []
    if config is None:
        issues.append("sender_configuration_missing")
        config = {}
    if not isinstance(config, dict) or set(config) - CONFIG_FIELDS:
        return {}, ["sender_configuration_invalid"]
    if type(config.get("version")) is not int or config["version"] != VERSION:
        issues.append("sender_configuration_version_invalid")
    if not isinstance(config.get("config_id"), str) or not config["config_id"].strip():
        issues.append("sender_configuration_id_missing")
    normalized = dict(config)
    for field in ("from_email", "postal_address", "opt_out_text", "image_mode"):
        value = config.get(field)
        if value is None or isinstance(value, str) and not value.strip():
            issues.append(field + "_missing")
            continue
        if not isinstance(value, str):
            issues.append(field + "_invalid")
            continue
        try:
            if field == "from_email":
                normalized[field] = _address(value)
                if normalized[field].casefold() != identity.load().sender_email:
                    issues.append("sender_identity_mismatch")
            elif field == "image_mode":
                if value not in {"text_only", "visual"}:
                    issues.append("image_mode_invalid")
            elif len(value) > 2000 or any(unicodedata.category(c).startswith("C") and c != "\n" for c in value):
                issues.append(field + "_invalid")
        except ValueError:
            issues.append(field + "_invalid")
    if config.get("reply_to") is not None:
        try:
            normalized["reply_to"] = _address(config["reply_to"])
        except ValueError:
            issues.append("reply_to_invalid")
    else:
        normalized["reply_to"] = None
    if config.get("image_mode") == "visual" and any(not config.get(k) for k in ("raster_bundle_id", "raster_manifest_sha256")):
        issues.append("raster_bundle_missing")
    if config.get("image_mode") == "text_only" and any(k in config for k in ("raster_bundle_id", "raster_manifest_sha256")):
        issues.append("raster_configuration_requires_visual_mode")
    if 'signature' in config:
        from app.signature import validate_config as validate_signature_config
        try:
            validate_signature_config(config['signature'])
        except ValueError:
            issues.append('signature_configuration_invalid')
    return normalized, issues


def _read(directory, name, manifest):
    payload = (directory / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != manifest["files"][name]:
        raise ValueError("Package changed while reading.")
    return json.loads(payload)


def _inspect(engine, package_id, approval_id, config, campaign, step, root, connection=None, lock_lead=False,
             ignored_attempt_id=None):
    _uuid(package_id)
    _header(campaign, 255)
    if type(step) is not int or step < 0:
        raise ValueError("Step must be a nonnegative integer.")
    normalized, problems = _sender_config(config)
    report = {"version": VERSION, "package_id": package_id, "requested_approval_id": approval_id,
        "materialization_ready": False, "local_blockers": problems, "delivery_blockers": list(DELIVERY_BLOCKERS),
        "sendable": False, "delivery_ready": False, "inbox_placement": "unavailable",
        "image_handling": {"mode": normalized.get("image_mode"), "attachments": [],
                           "raster_export": "available_separately", "visual_email_complete": False}}
    if normalized.get("image_mode") != "visual":
        report["delivery_blockers"].append("visual_email_not_complete")
    context = {}
    signature = None
    if 'signature' in normalized and 'signature_configuration_invalid' not in problems:
        from app.signature import load_signature
        from app.visual_email import asset_metadata
        try:
            signature = load_signature(normalized['signature'], root)
            report['image_handling']['signature'] = asset_metadata([signature])[0]
        except (ValueError, OSError, KeyError, TypeError):
            problems.append('signature_missing_or_altered')
    if approval_id is None:
        problems.append("package_approval_missing")
    else:
        _uuid(approval_id)
    try:
        manifest, digest = verify_package(package_id, root)
        status = package_status(package_id, root)
        if manifest.get("version") != 2 or status["generation_state"] != "complete":
            problems.append("package_incomplete")
            return report, context
        if status["manifest_sha256"] != digest:
            raise ValueError("Package changed while checking approval.")
        reviews = status["reviews"]
        approval = reviews[-1] if reviews else None
        if approval is None:
            if "package_approval_missing" not in problems:
                problems.append("package_approval_missing")
        elif approval["decision"] != "approved":
            problems.append("package_approval_revoked")
        elif approval["review_id"] != approval_id:
            problems.append("package_approval_changed")
        directory = Path(root) / "output/concepts" / package_id
        spec = _read(directory, "spec.json", manifest)
        preview_config = _read(directory, "config.json", manifest)
        preview = _read(directory, "email-preview.json", manifest)
        sources = _read(directory, "sources.json", manifest)
        validate_spec(spec)
        # Only imported visual packages may own a single concept; verify_content checks it matches the draft.
        validate_config(preview_config, ("desktop_mobile", "single") if manifest.get("template") == "editorial-visual-v1"
                        else ("desktop_mobile",))
        from app.draft_import import TEMPLATES, VISUAL_TEMPLATE, verify_content
        editorial = manifest.get("template") in TEMPLATES
        if editorial:
            imported = _read(directory, "draft-input.json", manifest)
            imported_signature = _read(directory, "signature.json", manifest) if "signature.json" in manifest["files"] else None
            mockups = {name: (directory / name).read_bytes().decode("utf-8")
                       for name in ("desktop.svg", "mobile.svg", "concept.svg") if name in manifest["files"]}
            verify_content(manifest, spec, preview_config, sources, preview, imported, imported_signature, mockups)
            if signature != imported_signature:
                problems.append("imported_signature_missing_or_changed")
            # Mockups are part of the reviewed content: they are sent inline or the package is not sent.
            if manifest["template"] == VISUAL_TEMPLATE and normalized.get("image_mode") != "visual":
                problems.append("editorial_mockups_require_visual_mode")
            elif manifest["template"] != VISUAL_TEMPLATE and normalized.get("image_mode") != "text_only":
                problems.append("editorial_package_requires_text_only")
        if (_hash(_json(spec)) != manifest["spec_sha256"]
                or _hash(_json(preview_config)) != manifest["configuration_sha256"]
                or _hash(_json({k: preview[k] for k in ("from", "subject", "body_text", "body_html")})) != manifest["email_content_sha256"]
                or (not editorial and _hash(_json({"spec": spec, "config": preview_config, "sources": sources,
                    "lead": manifest["lead"], "renderer": manifest["renderer_sha256"], "template": manifest["template"]})) != manifest["content_id"])):
            raise ValueError("Package content references disagree.")
        report.update(package_manifest_sha256=digest, content_id=manifest["content_id"])
        assets, raster_manifest = [], None
        if normalized.get("image_mode") == "visual" and "raster_bundle_missing" not in problems:
            from app.raster import load_bundle
            from app.visual_email import asset_metadata
            try:
                raster_manifest, assets = load_bundle(normalized["raster_bundle_id"], normalized["raster_manifest_sha256"],
                                                      package_id, digest, root)
                report["image_handling"].update(attachments=asset_metadata(assets), raster_export="verified",
                                                visual_email_complete=True)
            except (ValueError, OSError, KeyError, TypeError):
                problems.append("raster_assets_missing_altered_or_mismatched")
        try:
            from app.signature import closing as sign_off, ending
            closing = ending() if editorial else sign_off()
            _address(preview["from"])
            _header(preview["subject"], 180)
            if (preview["from"].casefold() != identity.load().sender_email or not isinstance(preview["body_text"], str)
                    or len(preview["body_text"]) > 20000 or not preview["body_text"].endswith(closing)
                    or any(unicodedata.category(c).startswith("C") and c != "\n" for c in preview["body_text"])):
                raise ValueError("Invalid approved copy.")
        except ValueError:
            problems.append("approved_headers_or_copy_invalid")
        with (nullcontext(connection) if connection is not None else engine.connect()) as conn:
            if not inspect(conn).has_table("email_materializations"):
                problems.append("materialization_schema_missing")
            if any(not inspect(conn).has_table(name) for name in ("email_revisions", "email_revision_heads", "final_message_reviews")):
                problems.append("message_revision_schema_missing")
            query = select(leads).where(leads.c.id == spec["lead_id"])
            lead = conn.execute(query.with_for_update() if lock_lead else query).mappings().one_or_none()
            if not lead:
                problems.append("lead_missing")
                return report, context
            if (lead["revision"] != spec["lead_revision"] or manifest["lead"]["revision"] != lead["revision"]
                    or manifest["lead"]["company"] != lead["company"]):
                problems.append("lead_revision_stale")
            recipient = None
            try:
                recipient = _address(lead["email"])
                if recipient.casefold() != lead["email_key"]:
                    problems.append("recipient_identity_mismatch")
            except ValueError:
                problems.append("recipient_invalid")
            targeting = targeting_context(conn,lead,campaign,package_id=package_id,
                package_manifest_sha256=digest,sender_configuration_sha256=_hash(_json(normalized)),root=root)
            report['targeting'] = targeting
            decision = conn.execute(select(eligibility).where(eligibility.c.lead_id == lead["id"])).mappings().one_or_none()
            if recipient:
                for reason in blocked_reasons(conn, lead, campaign=campaign,package_id=package_id,
                        package_manifest_sha256=digest,sender_configuration_sha256=_hash(_json(normalized)),root=root):
                    # Preparing/reviewing immutable content is not permission to send.
                    # Pilot clearance is independently enforced by readiness and both
                    # reservation/submission gates; all contact/content stops remain here.
                    if reason.startswith('Pilot authority: '):
                        report['delivery_blockers'].append(reason)
                        continue
                    code = ("suppressed" if reason.startswith("Suppressed:") else
                            "reply_hold" if reason.startswith("Reply hold:") else
                            "owner_test_authorization_missing_or_changed" if reason.startswith("Owner-test") else
                            "requested_test_recipient_mismatch" if reason.startswith("Requested-test") else
                            "contact_eligibility_held" if reason.startswith("Eligibility held") else
                            "recipient_invalid" if reason.startswith("Email address") else
                            "country_outside_campaign")
                    if code not in problems:
                        problems.append(code)
                # A valid address needs no assessment; a recorded permission must still be a complete record.
                if decision and decision["decision"] == "eligible" and any(not decision[k].strip() for k in ("reason", "evidence", "reviewer")):
                    problems.append("contact_assessment_incomplete")
            unresolved = conn.execute(select(attempts.c.id).join(outbox, attempts.c.outbox_id == outbox.c.id).where(
                outbox.c.lead_id == lead["id"], attempts.c.state.in_(["pending", "unknown"]),
                attempts.c.id != ignored_attempt_id if ignored_attempt_id else True)).first()
            if unresolved:
                problems.append("unresolved_send_attempt_requires_reconciliation")
            accepted = conn.execute(select(attempts.c.id).join(outbox, attempts.c.outbox_id == outbox.c.id).where(
                outbox.c.lead_id == lead["id"], outbox.c.campaign == campaign, outbox.c.step == step,
                attempts.c.state == "accepted")).first()
            if accepted:
                problems.append("accepted_attempt_prevents_resubmission")
            try:
                actual_lead, actual_sources = resolve_sources(engine, spec, root, connection=conn)
                if actual_sources != sources or actual_lead != manifest["lead"]:
                    problems.append("source_evidence_changed")
            except (ValueError, OSError, KeyError, TypeError):
                problems.append("source_evidence_unavailable_or_stale")
            context = {"lead": dict(lead), "recipient": recipient, "manifest": manifest, "approval": approval,
                       "preview": preview, "preview_config": preview_config, "sender_config": normalized,
                       "assets": assets, "raster_manifest": raster_manifest, "targeting":targeting,
                       "signature": signature}
        # Recheck filesystem state after source/DB reads. This is still an offline snapshot, not a live gate.
        current = package_status(package_id, root)
        if current != status:
            problems.append("package_or_approval_changed_during_check")
    except (ValueError, OSError, KeyError, TypeError):
        problems.append("package_or_approval_integrity_failed")
    report["local_blockers"] = list(dict.fromkeys(problems))
    report["materialization_ready"] = not report["local_blockers"]
    return report, context


def email_readiness(engine, package_id, approval_id, config, campaign="offline-preview", step=0, root=ROOT):
    """Read-only offline prerequisites. This can never report permission to submit."""
    return _inspect(engine, package_id, approval_id, config, campaign, step, root)[0]


def _message(context, campaign, step):
    manifest, preview, config, approval = (context[k] for k in ("manifest", "preview", "sender_config", "approval"))
    body = preview["body_text"].rstrip("\n") + "\n\n" + config["postal_address"] + "\n" + config["opt_out_text"] + "\n"
    from app.visual_email import addressed_sections
    from app.signature import signed_layout
    # Signed copy can already contain its readable contacts. Render it once with
    # the shared signature renderer below, rather than parsing it as unsigned copy.
    # Editorial copy (ending with the contacts) uses that layout even without banner artwork.
    signed = 'signature' in config or signed_layout(preview["body_text"])
    body_html = ('' if signed else
        '<!doctype html><html lang="en"><head><meta charset="utf-8"></head><body>' + "".join(
        addressed_sections(body)) + '</body></html>')
    message = {"from": config["from_email"], "to": context["recipient"], "reply_to": config["reply_to"],
               "subject": preview["subject"], "body_text": body, "body_html": body_html, "image_mode": config["image_mode"]}
    if config["image_mode"] == "visual":
        from app.visual_email import visual_html
        message["assets"] = context["assets"]
        # The bundle's layout (bound to the package's draft) selects the single captioned image or the pair.
        message["presentation_version"] = 3 if (context["raster_manifest"] or {}).get("layout") == "single" else 2
        if not signed:  # Signed messages are rendered once by signed_html below.
            message["body_html"] = visual_html(body, message["assets"])
    if signed:
        from app.signature import VERSION as SIGNATURE_VERSION, signed_html, with_contacts
        if 'signature' in config:
            message['signature'] = context['signature']
            message['signature_version'] = SIGNATURE_VERSION
        message['body_text'] = (with_contacts(preview['body_text']) + '\n'
                                + config['postal_address'] + '\n' + config['opt_out_text'] + '\n')
        intro = (manifest.get('mockups') or {}).get('intro') if config['image_mode'] == 'visual' else None
        if intro:  # HTML-only introduction above the package's own mockups.
            message['mockup_intro'] = intro
        message['body_html'] = signed_html(message['body_text'], message.get('assets', []), message.get('signature'), intro)
    trace = {"package_id": manifest["package_id"], "package_manifest_sha256": approval["manifest_sha256"],
        "approval_id": approval["review_id"], "approval_record_sha256": approval["record_sha256"],
        "lead_id": context["lead"]["id"], "lead_revision": context["lead"]["revision"],
        "content_id": manifest["content_id"], "configuration_sha256": manifest["configuration_sha256"],
        "sender_configuration_sha256": _hash(_json(config)), "sender_configuration": config,
        "template": manifest["template"], "renderer_sha256": manifest["renderer_sha256"],
        "preview_email_sha256": manifest["email_content_sha256"], "preview_configuration": context["preview_config"],
        "materializer_version": VERSION, "materializer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "approval_scope": "Package content only; final addressed message is not approved", "final_message_approved": False,
        "targeting":context["targeting"]}
    if config["image_mode"] == "visual":
        trace["raster_manifest"] = context["raster_manifest"]
    request_key = _hash(_json({"trace": trace, "message": message, "campaign": campaign, "step": step}))
    message["message_id"] = f"<offline-{request_key}@{identity.load().domain}>"
    mime_bytes(message)  # Includes PNG validation and final encoded-message limit before persistence.
    return message, trace, request_key


def mime_bytes(message):
    from app.visual_email import inline_assets, validate_visual
    images = validate_visual(message)
    email = EmailMessage(policy=SMTP)
    for key, value in (("From", message["from"]), ("To", message["to"]), ("Subject", message["subject"]), ("Message-ID", message["message_id"])):
        _header(value, 998)
        email[key] = value
    if message["reply_to"] is not None:
        email["Reply-To"] = _address(message["reply_to"])
    email.set_content(message["body_text"])
    email.add_alternative(message["body_html"], subtype="html")
    if images:
        related = email.get_payload()[-1]
        for asset, png in zip(inline_assets(message), images):
            related.add_related(png, maintype="image", subtype="png", cid="<" + asset["cid"] + ">",
                                filename=asset["filename"], disposition="inline")
        related.set_param("type", "text/html")
        related.set_boundary("related-" + _hash(message["message_id"])[:40])
    email.set_boundary("offline-" + _hash(message["message_id"])[:40])
    payload = email.as_bytes()
    if len(payload) > MAX_MESSAGE_BYTES:
        raise ValueError("Encoded MIME message exceeds the total size limit.")
    return payload


def _verify_stored(row, message):
    payload = json.loads(row["message_json"])
    trace = json.loads(row["trace_json"])
    signature_config = trace['sender_configuration'].get('signature')
    if (('signature' in payload) != ('signature' in trace['sender_configuration'])
            or signature_config is not None and payload['signature']['sha256'] != signature_config['sha256']):
        raise ValueError('Included signature provenance mismatch.')
    if payload["image_mode"] == "visual":
        from app.visual_email import asset_metadata, checked_assets
        checked_assets(payload)
        manifest = trace["raster_manifest"]
        if (manifest["bundle_id"] != trace["sender_configuration"]["raster_bundle_id"]
                or _hash(_json(manifest)) != trace["sender_configuration"]["raster_manifest_sha256"]
                or manifest["assets"] != [{k: v for k, v in a.items() if k != "cid"} for a in asset_metadata(payload["assets"])]):
            raise ValueError("Included image provenance mismatch.")
    expected_request = _hash(_json({"trace": trace, "message": {k: v for k, v in payload.items() if k != "message_id"},
                                   "campaign": message["campaign"], "step": message["step"]}))
    if (hashlib.sha256(mime_bytes(payload)).hexdigest() != row["final_message_sha256"]
            or row["request_key"] != expected_request or payload["message_id"] != f"<offline-{expected_request}@{identity.load().domain}>"
            or any(row[k] != trace[k] for k in ("package_id", "package_manifest_sha256", "approval_id", "approval_record_sha256",
                "lead_revision", "content_id", "configuration_sha256", "sender_configuration_sha256"))
            or trace["lead_id"] != message["lead_id"]
            or _hash(_json(trace["sender_configuration"])) != row["sender_configuration_sha256"]
            or any(message[k] != payload[v] for k, v in (("recipient", "to"), ("subject", "subject"), ("body_text", "body_text")))
            or message["content_hash"] != _hash(message["recipient"] + "\0" + message["subject"] + "\0" + message["body_text"])):
        raise ValueError("Stored draft integrity failed.")
    return payload


def materialize_email(engine, package_id, approval_id, config, campaign="offline-preview", step=0, root=ROOT):
    """One immutable materialization per existing outbox slot; never reserve attempts."""
    from app.message_review import load_revisions, register_initial_revision
    with engine.begin() as conn:
        report, context = _inspect(engine, package_id, approval_id, config, campaign, step, root, connection=conn, lock_lead=True)
        if not report["materialization_ready"]:
            return {"state": "blocked", "created": False, "readiness": report, "emails_sent": 0}
        message, trace, request_key = _message(context, campaign, step)
        existing = conn.execute(select(outbox).where(outbox.c.lead_id == context["lead"]["id"],
            outbox.c.campaign == campaign, outbox.c.step == step).with_for_update()).mappings().one_or_none()
        if existing:
            row = conn.execute(select(email_materializations).where(email_materializations.c.outbox_id == existing["id"])).mappings().one_or_none()
            revision = None
            if row is not None:
                try:
                    current = load_revisions(conn, existing, root)[-1]
                    row, revision = current["materialization"], current["revision"]
                except (ValueError, OSError, KeyError, TypeError):
                    report["local_blockers"].append("materialized_draft_altered")
            if row is None or row["request_key"] != request_key:
                report["local_blockers"].append("outbox_slot_has_different_request")
            elif existing["state"] not in {"draft", "held"}:
                report["local_blockers"].append("outbox_already_in_delivery_ledger")
            else:
                try:
                    _verify_stored(row, existing)
                except (ValueError, KeyError, TypeError):
                    report["local_blockers"].append("materialized_draft_altered")
            if report["local_blockers"]:
                report["materialization_ready"] = False
                return {"state": "blocked", "created": False, "readiness": report, "emails_sent": 0}
            return {"state": existing["state"], "created": False, "outbox_id": existing["id"],
                    "revision_id": revision["id"], "revision_sha256": revision["revision_sha256"],
                    "final_message_sha256": row["final_message_sha256"], "readiness": report, "emails_sent": 0}
        identity = save_draft_on_connection(conn, context["lead"]["id"], message["to"], campaign, step, message["subject"], message["body_text"])
        conn.execute(outbox.update().where(outbox.c.id == identity).values(state="held"))
        digest = hashlib.sha256(mime_bytes(message)).hexdigest()
        conn.execute(email_materializations.insert().values(outbox_id=identity, version=VERSION, request_key=request_key,
            **{k: trace[k] for k in ("package_id", "package_manifest_sha256", "approval_id", "approval_record_sha256",
                "lead_revision", "content_id", "configuration_sha256", "sender_configuration_sha256")},
            final_message_sha256=digest, message_json=_json(message), trace_json=_json(trace), created_at=int(time.time())))
        original = conn.execute(select(email_materializations).where(email_materializations.c.outbox_id == identity)).mappings().one()
        slot = conn.execute(select(outbox).where(outbox.c.id == identity)).mappings().one()
        revision = register_initial_revision(conn, original, slot)
    return {"state": "held", "created": True, "outbox_id": identity, "final_message_sha256": digest,
            "revision_id": revision["id"], "revision_sha256": revision["revision_sha256"],
            "readiness": report, "emails_sent": 0}


def draft_readiness(engine, message_id, root=ROOT):
    from app.message_review import revision_view
    return revision_view(engine, message_id, root=root)


def export_draft(engine, message_id, root=ROOT):
    """Reproducible private files, no attachments. DB commit is independent of export."""
    from app.message_review import load_revisions, _directory, _files
    status = draft_readiness(engine, message_id, root)
    if not status["readiness"]["materialization_ready"]:
        raise ValueError("Draft is blocked; inspect current readiness before export. Existing files will not be overwritten.")
    with engine.connect() as conn:
        message = conn.execute(select(outbox).where(outbox.c.id == message_id)).mappings().one()
        current = load_revisions(conn, message, root)[-1]
        if current["revision"]["id"] != status["revision_id"]:
            raise ValueError("Draft changed during export; retry after inspection.")
        row = current["materialization"]
    payload = _verify_stored(row, message)
    files = _files(row)
    metadata = {"version": VERSION, "outbox_id": message_id, "final_message_sha256": row["final_message_sha256"],
                "sendable": False, "final_message_approved": False, "image_handling": status["readiness"]["image_handling"],
                "files": {name: hashlib.sha256(value).hexdigest() for name, value in files.items()}}
    directory = _directory(root, message_id, current["revision"])
    if (directory / "manifest.json").exists():
        # load_revisions verified exact files and essential manifest bindings.
        # Keep historical diagnostic metadata rather than rewriting old exports.
        pass
    else:
        if directory.exists() and any(p.is_file() for p in directory.iterdir()):
            raise ValueError("Existing export differs; it will not be overwritten.")
        directory.parent.mkdir(parents=True, exist_ok=True)
        staging = directory.parent / (".building-" + str(uuid.uuid4()))
        staging.mkdir()
        for name, value in files.items():
            (staging / name).write_bytes(value)
        (staging / "manifest.json").write_text(_json(metadata), encoding="utf-8")
        if directory.exists():
            # An initial export may have only preserved revision subdirectories.
            for file in staging.iterdir():
                file.rename(directory / file.name)
            staging.rmdir()
        else:
            staging.rename(directory)
    return str(directory.resolve())
