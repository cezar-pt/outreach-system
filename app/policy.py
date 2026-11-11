import time
from sqlalchemy import select, or_, inspect
from app.schema import leads, eligibility, suppressions, outbox, simulation_contact_holds, gmail_contact_holds
from app.importer import uid
from app.normalize import email_address, public_url, text
from app.campaigns import targeting_context
from app.paths import ROOT


EMAIL_MISSING = "Email address missing: add the contact's email address to contact this business."
EMAIL_INVALID = "Email address invalid: correct the contact's email address to contact this business."


def contact_standing(lead, decision):
    """The default contact rule, shared by every gate (automatic check, readiness, approval, send) and every display.

    A nonempty, syntactically valid email address is enough: no separate assessment is required, and an "unknown"
    (never individually assessed) record does not block. The authorization to contact is the operator's campaign
    authorization, not the address: this records no consent and labels nobody as having consented. A recorded "held"
    decision is a genuine do-not-contact decision and always blocks; a recorded "eligible" decision is kept as the
    genuine permission record it is. Suppressions, reply/opt-out/bounce holds, targeting, duplicate contact and limits
    are separate checks (blocked_reasons and the mailer).
    """
    decision = dict(decision) if decision else {"decision": "unknown", "reason": "", "evidence": "", "reviewer": ""}
    raw = (lead.get("email") or "").strip()
    blocker = None
    if not raw:
        blocker = EMAIL_MISSING
    else:
        try:
            _, key = email_address(raw)
        except ValueError:
            blocker = EMAIL_INVALID
        else:
            if lead.get("email_key") and key != lead["email_key"]:
                blocker = EMAIL_INVALID
    if decision["decision"] == "held":
        # Recorded do-not-contact decisions keep their historical wording (and audit codes).
        blocker = "Eligibility held: " + decision["reason"]
    state = ("do_not_contact" if decision["decision"] == "held" else "email_problem" if blocker else
             "permission_recorded" if decision["decision"] == "eligible" else "valid_email")
    label = {"do_not_contact": "Do not contact", "email_problem": "Email address problem",
             "permission_recorded": "Permission recorded", "valid_email": "Valid email address"}[state]
    detail = (blocker if blocker else decision["reason"] if state == "permission_recorded" else
              "No separate assessment needed: contacted only in a campaign you authorize.")
    return {"contactable": blocker is None, "state": state, "label": label, "detail": detail, "blocker": blocker,
            "decision": decision["decision"]}


def blocked_reasons(conn, lead, active_countries=frozenset({"US"}), *, campaign=None,
                    package_id=None, package_manifest_sha256=None, sender_configuration_sha256=None, root=ROOT):
    from app.enrollment import reasons as enrollment_reasons
    reasons = enrollment_reasons(conn, lead)
    targets = [suppressions.c.scope == "email", suppressions.c.target == lead["email_key"]]
    recipient_domain = lead["email_key"].rsplit("@", 1)[1]
    from sqlalchemy import and_
    suppressed = conn.execute(select(suppressions.c.reason).where(or_(
        and_(*targets), and_(suppressions.c.scope == "domain", suppressions.c.target.in_([lead["domain"], recipient_domain]))))).scalars().all()
    reasons.extend("Suppressed: " + reason for reason in suppressed)
    try:
        targeting = targeting_context(conn,lead,campaign,active_countries,package_id,
                                      package_manifest_sha256,sender_configuration_sha256,root)
    except ValueError as exc:
        if not enrollment_reasons(conn, lead):
            raise
        # Historical owner-test reviews retain their original config/path pins.
        # Report their refusal without repinning or dropping other contact stops.
        targeting = {'owner_test': None, 'blockers': ['Enrolled campaign targeting blocked: ' + str(exc)]}
    reasons.extend(targeting['blockers'])
    decision = conn.execute(select(eligibility).where(eligibility.c.lead_id == lead["id"])).mappings().one_or_none()
    standing = contact_standing(lead, decision)
    if standing["blocker"]:
        reasons.append(standing["blocker"])
    if inspect(conn).has_table("simulation_contact_holds"):
        held = conn.execute(select(simulation_contact_holds.c.reason).where(
            simulation_contact_holds.c.email_key == lead["email_key"])).scalar_one_or_none()
        if held:
            reasons.append("Reply hold: " + held)
    if inspect(conn).has_table("gmail_contact_holds"):
        held = conn.execute(select(gmail_contact_holds.c.reason).where(
            gmail_contact_holds.c.email_key == lead["email_key"])).scalar_one_or_none()
        if held:
            reasons.append("Reply hold: " + held)
    return reasons


def suppress(engine, target, reason, scope="email"):
    with engine.begin() as conn:
        suppress_on_connection(conn, target, reason, scope)


def suppress_on_connection(conn, target, reason, scope="email"):
    reason = text(reason, 2000)
    if not reason:
        raise ValueError("A suppression reason is required.")
    if scope == "email":
        _, target = email_address(target)
    elif scope == "domain":
        _, target = public_url(target)
        if not target:
            raise ValueError("A domain is required.")
    else:
        raise ValueError("Scope must be email or domain.")
    condition = (leads.c.email_key == target if scope == "email" else
                 or_(leads.c.domain == target, leads.c.email_key.like("%@" + target)))
    # Serialize committed contact changes with the coordinator's lead/outbox locks.
    conn.execute(select(leads.c.id).where(condition).order_by(leads.c.id).with_for_update()).all()
    old = conn.execute(select(suppressions.c.id).where(suppressions.c.scope == scope, suppressions.c.target == target)).scalar_one_or_none()
    if old:
        conn.execute(suppressions.update().where(suppressions.c.id == old).values(reason=reason))
    else:
        conn.execute(suppressions.insert().values(id=uid(), scope=scope, target=target, reason=reason, created_at=int(time.time())))
    # Existing mail records are held. Global suppression also covers future imports.
    matching = select(leads.c.id).where(condition)
    conn.execute(outbox.update().where(outbox.c.lead_id.in_(matching), outbox.c.state.in_(["draft", "ready"])).values(state="held"))


def record_eligibility(engine, email, decision, reason, evidence, reviewer):
    if decision not in {"eligible", "held"}:
        raise ValueError("Decision must be eligible or held.")
    if not all(text(x, 10000) for x in [reason, evidence, reviewer]):
        raise ValueError("Reason, evidence, and reviewer are required. This is an audit record, not legal advice.")
    reviewer = text(reviewer, 255)
    _, key = email_address(email)
    with engine.begin() as conn:
        lead_id = conn.execute(select(leads.c.id).where(leads.c.email_key == key).with_for_update()).scalar_one_or_none()
        if not lead_id:
            raise ValueError("Import the lead before recording eligibility.")
        conn.execute(eligibility.update().where(eligibility.c.lead_id == lead_id).values(
            decision=decision, reason=reason, evidence=evidence, reviewer=reviewer, updated_at=int(time.time())))
        if decision == "held":
            conn.execute(outbox.update().where(outbox.c.lead_id == lead_id, outbox.c.state.in_(["draft", "ready"])).values(state="held"))
