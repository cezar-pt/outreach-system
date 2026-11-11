import json
import time
from sqlalchemy import select, and_, or_
from app.schema import jobs, leads
from app.importer import uid
from app.policy import blocked_reasons
from app.concepts import default_config


def claim(engine, lease_seconds=60, now=None, stage="profile_preview", job_ids=None):
    if lease_seconds <= 0:
        raise ValueError("Lease must be positive.")
    now = int(time.time()) if now is None else now
    with engine.begin() as conn:
        scope = [jobs.c.stage == stage]
        if job_ids is not None:
            scope.append(jobs.c.id.in_(job_ids))
        conn.execute(jobs.update().where(*scope, jobs.c.state == "running", jobs.c.lease_expires_at <= now,
                     jobs.c.attempts >= jobs.c.max_attempts).values(state="failed", lease_token=None, lease_expires_at=None, error="Lease expired after maximum attempts."))
        available = or_(and_(jobs.c.state == "pending", jobs.c.next_run_at <= now),
                        and_(jobs.c.state == "running", jobs.c.lease_expires_at <= now))
        query = select(jobs).where(*scope, available, jobs.c.attempts < jobs.c.max_attempts).order_by(jobs.c.created_at, jobs.c.id).limit(1)
        if engine.dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        row = conn.execute(query).mappings().first()
        if not row:
            return None
        token = uid()
        conn.execute(jobs.update().where(jobs.c.id == row["id"]).values(state="running", attempts=row["attempts"] + 1,
                     lease_token=token, lease_expires_at=now + lease_seconds))
        return {**row, "lease_token": token, "attempts": row["attempts"] + 1, "lease_expires_at": now + lease_seconds}


def renew(engine, job_id, token, lease_seconds=90, now=None):
    if lease_seconds <= 0:
        raise ValueError("Lease must be positive.")
    now = int(time.time()) if now is None else now
    with engine.begin() as conn:
        result = conn.execute(jobs.update().where(
            jobs.c.id == job_id, jobs.c.state == "running", jobs.c.lease_token == token,
            jobs.c.lease_expires_at > now).values(lease_expires_at=now + lease_seconds))
        return result.rowcount == 1


def finish(engine, job_id, token, result=None, error=None, now=None):
    now = int(time.time()) if now is None else now
    with engine.begin() as conn:
        row = conn.execute(select(jobs).where(jobs.c.id == job_id, jobs.c.state == "running", jobs.c.lease_token == token,
                           jobs.c.lease_expires_at > now).with_for_update()).mappings().first()
        if not row:
            return False
        values = dict(lease_token=None, lease_expires_at=None)
        if error:
            values.update(state="failed" if row["attempts"] >= row["max_attempts"] else "pending",
                          next_run_at=now + min(300, 2 ** row["attempts"]), error=str(error)[:1000])
        else:
            values.update(state="completed", result_json=json.dumps(result, ensure_ascii=False), error=None)
        conn.execute(jobs.update().where(jobs.c.id == job_id).values(**values))
        return True


def run_previews(engine, limit=20, active_countries=frozenset({"US"}), from_email=None, *, campaign=None):
    if from_email is None:
        from app import identity
        from_email = identity.load().sender_email
    processed = 0
    for _ in range(limit):
        job = claim(engine)
        if not job:
            break
        try:
            with engine.connect() as conn:
                lead = conn.execute(select(leads).where(leads.c.id == job["lead_id"])).mappings().one()
                reasons = blocked_reasons(conn, lead, active_countries, campaign=campaign)
                if lead["revision"] != job["lead_revision"]:
                    reasons.append("Obsolete input revision; a newer preview job exists.")
                result = dict(company=lead["company"], email=lead["email"], from_email=from_email,
                              subject=default_config()['subject']['template'].format(business_name=lead['company']),
                              lead_revision=lead["revision"], would_send=False, holds=reasons,
                              stage="profile_preview", website_checked=False, mockups_generated=False,
                              note="Offline import preview only. No email content, assets, or network calls generated.")
            if not finish(engine, job["id"], job["lease_token"], result=result):
                raise RuntimeError("Worker lease expired before completion.")
            processed += 1
        except Exception as exc:
            # Persist a class, not secrets or arbitrary third-party exception payloads.
            finish(engine, job["id"], job["lease_token"], error=type(exc).__name__)
    return processed
