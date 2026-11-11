"""Future sending ledger. These helpers NEVER transmit email or authorize sending.

Milestone E must add a final eligibility/suppression/content/quota gate around
transport submission. A pending or unknown attempt is not retryable automatically.
"""
import hashlib
import time
from sqlalchemy import select, func
from app.schema import outbox, attempts
from app.importer import uid


def save_draft(engine, lead_id, recipient, campaign, step, subject, body_text):
    with engine.begin() as conn:
        return save_draft_on_connection(conn, lead_id, recipient, campaign, step, subject, body_text)


def save_draft_on_connection(conn, lead_id, recipient, campaign, step, subject, body_text):
    """Share the existing unique campaign/lead/step slot with offline materialization."""
    if any(c in subject + recipient for c in "\r\n"):
        raise ValueError("Email headers cannot contain line breaks.")
    if step < 0:
        raise ValueError("Step cannot be negative.")
    existing = conn.execute(select(outbox).where(outbox.c.lead_id == lead_id, outbox.c.campaign == campaign,
                            outbox.c.step == step).with_for_update()).mappings().one_or_none()
    if existing:
        if any(existing[k] != value for k, value in (("recipient", recipient), ("subject", subject), ("body_text", body_text))):
            raise ValueError("The campaign/lead/step already has different content; do not silently reuse it.")
        return existing["id"]
    message_id = uid()
    conn.execute(outbox.insert().values(id=message_id, lead_id=lead_id, campaign=campaign, step=step,
                 recipient=recipient, subject=subject, body_text=body_text, state="draft", created_at=int(time.time()),
                 content_hash=hashlib.sha256((recipient + "\0" + subject + "\0" + body_text).encode()).hexdigest()))
    return message_id


def reserve_attempt(engine, message_id):
    """Ledger reservation only; no CLI exposes readiness or this operation."""
    with engine.begin() as conn:
        return reserve_attempt_on_connection(conn, message_id)


def reserve_attempt_on_connection(conn, message_id, allowed_states=("ready", "failed")):
    """Atomic ledger primitive. Callers must supply their own authorization gate."""
    message = conn.execute(select(outbox).where(outbox.c.id == message_id).with_for_update()).mappings().one()
    unresolved = conn.execute(select(attempts.c.id).where(attempts.c.outbox_id == message_id,
                              attempts.c.state.in_(["pending", "unknown", "accepted"]))).first()
    if unresolved or message["state"] not in allowed_states:
        raise ValueError("Message is not ready or has an accepted/unresolved attempt. Reconcile first.")
    from app.enrollment import refuse
    refuse(conn)
    from app import pilot_activation
    if pilot_activation.marked(conn): pilot_activation.reservation_gate(conn,message)
    number = conn.execute(select(func.count()).select_from(attempts).where(attempts.c.outbox_id == message_id)).scalar_one() + 1
    attempt_id = uid()
    conn.execute(attempts.insert().values(id=attempt_id, outbox_id=message_id, attempt_number=number,
                 state="pending", created_at=int(time.time())))
    conn.execute(outbox.update().where(outbox.c.id == message_id).values(state="pending"))
    return attempt_id


def record_outcome(engine, attempt_id, state, provider_reference=None):
    if state not in {"accepted", "failed", "unknown"}:
        raise ValueError("Invalid provider outcome.")
    with engine.begin() as conn:
        record_outcome_on_connection(conn, attempt_id, state, provider_reference)


def record_outcome_on_connection(conn, attempt_id, state, provider_reference=None):
    if state not in {"accepted", "failed", "unknown"}:
        raise ValueError("Invalid provider outcome.")
    attempt = conn.execute(select(attempts).where(attempts.c.id == attempt_id).with_for_update()).mappings().one()
    if attempt["state"] not in {"pending", "unknown"}:
        if attempt["state"] == state:
            return
        raise ValueError("A terminal outcome cannot be overwritten.")
    conn.execute(attempts.update().where(attempts.c.id == attempt_id).values(state=state, provider_reference=provider_reference))
    conn.execute(outbox.update().where(outbox.c.id == attempt["outbox_id"]).values(state=state))


class DisabledTransport:
    def send(self, *args, **kwargs):
        raise RuntimeError("Live sending is not implemented in milestone A.")
