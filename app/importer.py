import csv
import hashlib
import io
import json
import time
import uuid
from collections import Counter
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.schema import leads, eligibility, imports, import_rows, jobs, outbox
from app.normalize import normalize_row
from app import personalization, recommendations

ALIASES = {"name": "contact_name", "website url": "website", "website_url": "website",
           "source url": "source_url", "observations": "notes", "business name": "company",
           "suggested packages": "suggested_packages", "mockup type": "mockup_type", "opening line": "opening_line"}
FIELDS = {"company", "contact_name", "email", "website", "country", "timezone", "industry", "source_url", "notes", "phone",
          "suggested_packages", "mockup_type", "city", "state", "opening_line"}
# Optional recommendations (app/recommendations.py): versioned in the import snapshot, not contact fields.
RECOMMENDATION_FIELDS = {"suggested_packages", "mockup_type"}
# Optional curated personalization for template emails (app/personalization.py), versioned the same way.
PERSONALIZATION_FIELDS = {"city", "state", "opening_line"}


def uid():
    return str(uuid.uuid4())


def read_csv(path, delimiter=","):
    """(raw bytes, DictReader) of a CSV file within the batch limit (shared by the import and its preview)."""
    path = Path(path)
    if path.stat().st_size > 50 * 1024 * 1024:
        raise ValueError("CSV exceeds the 50 MiB batch limit. Split it into smaller files.")
    raw = path.read_bytes()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter=delimiter)
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("CSV requires unique header names.")
    return raw, reader


def recognize_columns(fieldnames, mapping=None, require=True):
    """{source header: field} by the importer's rule: an explicit mapping first, then the known aliases, then the
    header itself. require=False returns the recognized columns even when company or email is missing."""
    mapping = mapping or {}
    unknown_headers = set(mapping) - set(fieldnames)
    if unknown_headers or any(value not in FIELDS for value in mapping.values()):
        raise ValueError("Column mapping contains unknown source headers or destination fields.")
    column_map = {}
    for header in fieldnames:
        normalized = header.strip().lower()
        destination = mapping.get(header, ALIASES.get(normalized, normalized))
        if destination in FIELDS:
            if destination in column_map.values():
                raise ValueError(f"More than one column maps to {destination}.")
            column_map[header] = destination
    if require and not {"company", "email"}.issubset(column_map.values()):
        raise ValueError("CSV needs company and email columns, or an explicit mapping.")
    return column_map


def parse_row(original, column_map):
    """One CSV row -> (normalized contact fields, recommendation, curated personalization) exactly as the import
    reads it; raises ValueError with the row's problem."""
    if None in original or any(value is None for value in original.values()):
        raise ValueError("Row has a different number of fields from the header.")
    mapped = {column_map[k]: v for k, v in original.items() if k in column_map}
    recommendation = recommendations.from_row(mapped)
    curated = personalization.parse_curated(mapped)
    data = normalize_row({k: v for k, v in mapped.items() if k not in RECOMMENDATION_FIELDS | PERSONALIZATION_FIELDS})
    return data, recommendation, curated


def import_csv(engine, filename, mapping=None, delimiter=","):
    path = Path(filename)
    raw, reader = read_csv(path, delimiter)
    column_map = recognize_columns(reader.fieldnames, mapping)
    now, batch = int(time.time()), uid()
    counts = Counter()
    with engine.begin() as conn:
        conn.execute(imports.insert().values(id=batch, filename=path.name, sha256=hashlib.sha256(raw).hexdigest(), created_at=now))
        for number, original in enumerate(reader, start=2):
            lead_id, status, error, data = None, "error", "", None
            try:
                data, recommendation, curated = parse_row(original, column_map)
                with conn.begin_nested():
                    old = conn.execute(select(leads).where(leads.c.email_key == data["email_key"]).with_for_update()).mappings().first()
                    if old:
                        lead_id = old["id"]
                        # Never erase existing information with empty CSV cells.
                        changes = {key: val for key, val in data.items() if val and old[key] != val}
                        revision = old["revision"] + bool(changes)
                        status = "updated" if changes else "duplicate"
                        if changes:
                            conn.execute(leads.update().where(leads.c.id == lead_id).values(**changes, revision=revision, updated_at=now))
                            # The contact record (a do-not-contact hold or a genuine permission record) belongs to
                            # the address and is never erased by an import; the new revision makes prepared
                            # messages stale, so unsent ones are held.
                            conn.execute(outbox.update().where(outbox.c.lead_id == lead_id, outbox.c.state.in_(["draft", "ready"])).values(state="held"))
                    else:
                        lead_id, revision, status = uid(), 1, "inserted"
                        conn.execute(leads.insert().values(id=lead_id, **data, revision=revision, created_at=now, updated_at=now))
                        conn.execute(eligibility.insert().values(lead_id=lead_id, decision="unknown", reason="Not assessed.", evidence="", reviewer="", updated_at=now))
                    if recommendation is not None:
                        # A changed recommendation is recorded with this import (no new contact revision, no
                        # eligibility reset); blank parts keep the earlier values.
                        previous = recommendations.current(conn, lead_id)
                        merged = recommendations.merge(previous and {k: previous[k] for k in recommendation}, recommendation)
                        if previous is None or any(previous.get(k) != merged[k] for k in merged):
                            data = {**data, "recommendation": merged}
                            status = "updated" if status == "duplicate" else status
                    if curated is not None:
                        # Curated personalization (city, state, opening_line): recorded with this import like the
                        # recommendation (no new contact revision); blank cells keep the earlier values.
                        previous = personalization.curated(conn, lead_id)
                        merged = personalization.merge(previous, curated)
                        if merged != previous:
                            data = {**data, "personalization": merged}
                            status = "updated" if status == "duplicate" else status
                    existing_job = conn.execute(select(jobs.c.id).where(jobs.c.lead_id == lead_id, jobs.c.stage == "profile_preview", jobs.c.lead_revision == revision)).first()
                    if not existing_job:
                        conn.execute(jobs.insert().values(id=uid(), lead_id=lead_id, stage="profile_preview", lead_revision=revision,
                                     state="pending", attempts=0, max_attempts=3, next_run_at=now, created_at=now))
            except ValueError as exc:
                lead_id, status, error = None, "error", str(exc)
            except IntegrityError:
                lead_id, status, error = None, "error", "Concurrent conflicting import. Reimport this row after the other importer finishes."
            counts[status] += 1
            conn.execute(import_rows.insert().values(id=uid(), batch_id=batch, row_number=number, lead_id=lead_id, status=status, error=error,
                         snapshot_json=json.dumps(data, ensure_ascii=False) if lead_id else None))
    return {"batch_id": batch, "rows": sum(counts.values()), **{k: counts[k] for k in ["inserted", "updated", "duplicate", "error"]}}
