"""Portable schema. Timestamps are UTC Unix seconds, avoiding timezone ambiguity."""
from sqlalchemy import (MetaData, Table, Column, String, Text, Integer, BigInteger,
                        ForeignKey, ForeignKeyConstraint, UniqueConstraint, CheckConstraint, Index)

metadata = MetaData(naming_convention={
    "ix": "ix_%(table_name)s_%(column_0_name)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s"})

# Immutable campaign targeting and append-only recipient-scope evidence.
campaign_targeting = Table("campaign_targeting", metadata,
    Column("campaign", String(255), primary_key=True),
    Column("record_json", Text, nullable=False), Column("record_sha256", String(64), nullable=False),
    Column("created_at", BigInteger, nullable=False))

recipient_geography = Table("recipient_geography", metadata,
    Column("id", String(36), primary_key=True),
    Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("record_json", Text, nullable=False), Column("record_sha256", String(64), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("lead_id", "sequence"), CheckConstraint("sequence > 0", name="sequence"))

owner_test_reviews = Table("owner_test_reviews", metadata,
    Column("id", String(36), primary_key=True),
    Column("campaign", String(255), ForeignKey("campaign_targeting.campaign"), nullable=False),
    Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("record_json", Text, nullable=False), Column("record_sha256", String(64), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("campaign", "lead_id", "sequence"), CheckConstraint("sequence > 0", name="sequence"))

leads = Table("leads", metadata,
    Column("id", String(36), primary_key=True),
    Column("email", String(320), nullable=False), Column("email_key", String(320), nullable=False, unique=True),
    Column("company", String(255), nullable=False), Column("company_key", String(255), nullable=False),
    Column("contact_name", String(255), nullable=False), Column("website", Text, nullable=False),
    Column("domain", String(255), nullable=False), Column("phone", String(80), nullable=False),
    Column("phone_key", String(80), nullable=False), Column("country", String(2), nullable=False),
    Column("timezone", String(80), nullable=False), Column("industry", String(255), nullable=False),
    Column("source_url", Text, nullable=False), Column("notes", Text, nullable=False),
    Column("revision", Integer, nullable=False), Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False))
Index("ix_leads_org", leads.c.domain, leads.c.company_key)

eligibility = Table("eligibility", metadata,
    Column("lead_id", String(36), ForeignKey("leads.id"), primary_key=True),
    Column("decision", String(20), nullable=False), Column("reason", Text, nullable=False),
    Column("evidence", Text, nullable=False), Column("reviewer", String(255), nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    CheckConstraint("decision IN ('unknown','eligible','held')", name="decision"))

imports = Table("imports", metadata,
    Column("id", String(36), primary_key=True), Column("filename", Text, nullable=False),
    Column("sha256", String(64), nullable=False), Column("created_at", BigInteger, nullable=False))

import_rows = Table("import_rows", metadata,
    Column("id", String(36), primary_key=True), Column("batch_id", String(36), ForeignKey("imports.id"), nullable=False),
    Column("row_number", Integer, nullable=False), Column("lead_id", String(36), ForeignKey("leads.id")),
    Column("status", String(20), nullable=False), Column("error", Text, nullable=False),
    Column("snapshot_json", Text),
    UniqueConstraint("batch_id", "row_number"))

suppressions = Table("suppressions", metadata,
    Column("id", String(36), primary_key=True), Column("scope", String(20), nullable=False),
    Column("target", String(320), nullable=False), Column("reason", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False), UniqueConstraint("scope", "target"),
    CheckConstraint("scope IN ('email','domain')", name="scope"))

jobs = Table("jobs", metadata,
    Column("id", String(36), primary_key=True), Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("stage", String(40), nullable=False), Column("lead_revision", Integer, nullable=False),
    Column("state", String(20), nullable=False), Column("attempts", Integer, nullable=False),
    Column("max_attempts", Integer, nullable=False), Column("next_run_at", BigInteger, nullable=False),
    Column("lease_token", String(36)), Column("lease_expires_at", BigInteger),
    Column("result_json", Text), Column("error", Text), Column("created_at", BigInteger, nullable=False),
    Column("generation", Integer, nullable=False, server_default="0"),
    UniqueConstraint("lead_id", "stage", "lead_revision", "generation"),
    CheckConstraint("stage IN ('profile_preview','website_capture')", name="stage"),
    CheckConstraint("generation >= 0 AND (stage != 'profile_preview' OR generation = 0)", name="generation"),
    CheckConstraint("state IN ('pending','running','completed','failed')", name="state"))
Index("ix_jobs_queue", jobs.c.state, jobs.c.next_run_at)

capture_requests = Table("capture_requests", metadata,
    Column("job_id", String(36), ForeignKey("jobs.id"), primary_key=True),
    Column("cache_key", String(64), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("website_url", Text, nullable=False),
    Column("settings_json", Text, nullable=False),
    Column("pilot_sha256", String(64), nullable=False),
    Column("pilot_record", Integer, nullable=False),
    UniqueConstraint("cache_key", "generation"))

captures = Table("captures", metadata,
    Column("id", String(36), primary_key=True),
    Column("job_id", String(36), ForeignKey("capture_requests.job_id"), nullable=False),
    Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("lead_revision", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("status", String(24), nullable=False),
    Column("error", Text, nullable=False),
    Column("manifest_path", Text, nullable=False),
    Column("manifest_sha256", String(64), nullable=False),
    Column("network_json", Text, nullable=False),
    CheckConstraint("status IN ('success','blocked','timeout','missing_website','cookie_wall','error')", name="status"))

evidence = Table("evidence", metadata,
    Column("id", String(36), primary_key=True),
    Column("capture_id", String(36), ForeignKey("captures.id"), nullable=False),
    Column("source_url", Text, nullable=False),
    Column("final_url", Text, nullable=False),
    Column("viewport", String(12), nullable=False),
    Column("width", Integer, nullable=False), Column("height", Integer, nullable=False),
    Column("captured_at", BigInteger, nullable=False),
    Column("status", String(24), nullable=False),
    Column("http_status", Integer),
    Column("title", Text, nullable=False),
    Column("visible_text", Text, nullable=False),
    Column("text_path", Text, nullable=False), Column("text_sha256", String(64), nullable=False),
    Column("screenshot_path", Text, nullable=False), Column("screenshot_sha256", String(64), nullable=False),
    Column("error", Text, nullable=False),
    CheckConstraint("status IN ('success','blocked','timeout','cookie_wall','error')", name="status"),
    UniqueConstraint("capture_id", "source_url", "viewport"))

outbox = Table("outbox", metadata,
    Column("id", String(36), primary_key=True), Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("campaign", String(255), nullable=False), Column("step", Integer, nullable=False),
    Column("recipient", String(320), nullable=False), Column("subject", Text, nullable=False),
    Column("body_text", Text, nullable=False), Column("content_hash", String(64), nullable=False),
    Column("state", String(20), nullable=False), Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("campaign", "lead_id", "step"),
    CheckConstraint("state IN ('draft','ready','pending','accepted','failed','unknown','held')", name="state"))

attempts = Table("send_attempts", metadata,
    Column("id", String(36), primary_key=True), Column("outbox_id", String(36), ForeignKey("outbox.id"), nullable=False),
    Column("attempt_number", Integer, nullable=False), Column("state", String(20), nullable=False),
    Column("provider_reference", Text), Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("outbox_id", "attempt_number"),
    CheckConstraint("state IN ('pending','accepted','failed','unknown')", name="state"))

# Immutable addressed representations/provenance for an existing outbox message.
email_materializations = Table("email_materializations", metadata,
    Column("outbox_id", String(36), ForeignKey("outbox.id"), primary_key=True),
    Column("version", Integer, nullable=False),
    Column("request_key", String(64), nullable=False, unique=True),
    Column("package_id", String(36), nullable=False),
    Column("package_manifest_sha256", String(64), nullable=False),
    Column("approval_id", String(36), nullable=False),
    Column("approval_record_sha256", String(64), nullable=False),
    Column("lead_revision", Integer, nullable=False),
    Column("content_id", String(64), nullable=False),
    Column("configuration_sha256", String(64), nullable=False),
    Column("sender_configuration_sha256", String(64), nullable=False),
    Column("final_message_sha256", String(64), nullable=False),
    Column("message_json", Text, nullable=False),
    Column("trace_json", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    CheckConstraint("version = 1 AND lead_revision > 0", name="version"))

# Immutable versions; outbox remains the unique campaign/lead/step identity.
email_revisions = Table("email_revisions", metadata,
    Column("id", String(36), primary_key=True),
    Column("outbox_id", String(36), ForeignKey("outbox.id"), nullable=False),
    Column("number", Integer, nullable=False), Column("previous_revision_id", String(36)),
    Column("operation_key", String(64), nullable=False, unique=True),
    Column("materialization_json", Text, nullable=False), Column("slot_json", Text, nullable=False),
    Column("reviewer", String(255), nullable=False), Column("reason", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False), Column("revision_sha256", String(64), nullable=False),
    UniqueConstraint("outbox_id", "number", name="uq_email_revisions_slot_number"),
    UniqueConstraint("outbox_id", "id", name="uq_email_revisions_slot_id"),
    ForeignKeyConstraint(["outbox_id", "previous_revision_id"], ["email_revisions.outbox_id", "email_revisions.id"]),
    CheckConstraint("number > 0 AND ((number = 1 AND previous_revision_id IS NULL) OR (number > 1 AND previous_revision_id IS NOT NULL))", name="lineage"))

email_revision_heads = Table("email_revision_heads", metadata,
    Column("outbox_id", String(36), ForeignKey("outbox.id"), primary_key=True),
    Column("revision_id", String(36), nullable=False),
    ForeignKeyConstraint(["outbox_id", "revision_id"], ["email_revisions.outbox_id", "email_revisions.id"]))

final_message_reviews = Table("final_message_reviews", metadata,
    Column("id", String(36), primary_key=True),
    Column("revision_id", String(36), ForeignKey("email_revisions.id"), nullable=False),
    Column("sequence", Integer, nullable=False), Column("request_key", String(64), nullable=False, unique=True),
    Column("message_sha256", String(64), nullable=False), Column("revision_sha256", String(64), nullable=False),
    Column("eligibility_sha256", String(64), nullable=False),
    Column("decision", String(20), nullable=False), Column("reviewer", String(255), nullable=False),
    Column("notes", Text, nullable=False), Column("created_at", BigInteger, nullable=False),
    Column("previous_record_sha256", String(64)), Column("record_sha256", String(64), nullable=False),
    UniqueConstraint("revision_id", "sequence"),
    CheckConstraint("sequence > 0", name="sequence"),
    CheckConstraint("decision IN ('approved','rejected','revoked')", name="decision"))

# Simulation metadata extends the existing outbox/attempt ledger; never a live queue.
simulation_control = Table("simulation_control", metadata,
    Column("id", Integer, primary_key=True), Column("sandbox_id", String(36), nullable=False, unique=True),
    Column("label", Text, nullable=False), Column("global_limit", Integer, nullable=False),
    Column("window_seconds", Integer, nullable=False), Column("message_attempt_limit", Integer, nullable=False),
    Column("paused", Integer, nullable=False), Column("last_observed_at", BigInteger, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    CheckConstraint("id = 1 AND paused IN (0,1)", name="singleton"),
    CheckConstraint("global_limit BETWEEN 1 AND 1000 AND window_seconds BETWEEN 1 AND 86400 AND message_attempt_limit BETWEEN 1 AND 5", name="limits"))

simulation_campaigns = Table("simulation_campaigns", metadata,
    Column("campaign", String(255), primary_key=True), Column("status", String(20), nullable=False),
    Column("attempt_limit", Integer, nullable=False), Column("created_at", BigInteger, nullable=False),
    CheckConstraint("status IN ('active','paused') AND attempt_limit BETWEEN 1 AND 1000", name="settings"))

simulation_attempts = Table("simulation_attempts", metadata,
    Column("attempt_id", String(36), ForeignKey("send_attempts.id"), primary_key=True),
    Column("request_id", String(36), nullable=False, unique=True), Column("request_hash", String(64), nullable=False),
    Column("revision_id", String(36), ForeignKey("email_revisions.id"), nullable=False),
    Column("approval_id", String(36), ForeignKey("final_message_reviews.id"), nullable=False),
    Column("mime_sha256", String(64), nullable=False), Column("reserved_at", BigInteger, nullable=False),
    Column("worker_token", String(36), nullable=False), Column("provider_reference", String(255), nullable=False, unique=True),
    Column("reservation_json", Text, nullable=False), Column("reservation_sha256", String(64), nullable=False),
    Column("dispatch_started_at", BigInteger), Column("finished_at", BigInteger),
    Column("finish_reason", Text),
    Column("provider_receipt_json", Text), Column("receipt_sha256", String(64)),
    Column("conflict", Integer, nullable=False, server_default="0"),
    CheckConstraint("conflict IN (0,1)", name="conflict"))

simulation_events = Table("simulation_events", metadata,
    Column("id", String(36), primary_key=True), Column("event_key", String(255), nullable=False),
    Column("payload_json", Text, nullable=False), Column("payload_sha256", String(64), nullable=False),
    Column("kind", String(20), nullable=False), Column("observed_at", BigInteger, nullable=False),
    Column("received_at", BigInteger, nullable=False),
    Column("matched_attempt_id", String(36), ForeignKey("simulation_attempts.attempt_id")),
    Column("status", String(20), nullable=False), Column("reason", Text, nullable=False),
    UniqueConstraint("event_key", "payload_sha256", name="uq_simulation_events_key_payload"),
    CheckConstraint("kind IN ('accepted','delivered','bounce','complaint','reply','opt_out')", name="kind"),
    CheckConstraint("status IN ('matched','unmatched','conflict')", name="status"))

simulation_contact_holds = Table("simulation_contact_holds", metadata,
    Column("email_key", String(320), primary_key=True), Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("event_id", String(36), ForeignKey("simulation_events.id"), nullable=False),
    Column("reason", Text, nullable=False), Column("created_at", BigInteger, nullable=False))

simulation_reconciliations = Table("simulation_reconciliations", metadata,
    Column("id", String(36), primary_key=True),
    Column("attempt_id", String(36), ForeignKey("simulation_attempts.attempt_id"), nullable=False),
    Column("request_key", String(64), nullable=False, unique=True),
    Column("reviewer", String(255), nullable=False), Column("notes", Text, nullable=False),
    Column("decision", String(20), nullable=False), Column("evidence_json", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False))

# Gmail integration metadata; same outbox/attempt ledger, separate evidence namespace.
gmail_control = Table("gmail_control", metadata,
    Column("id", Integer, primary_key=True), Column("integration_id", String(36), nullable=False, unique=True),
    Column("config_json", Text, nullable=False), Column("config_sha256", String(64), nullable=False),
    Column("evidence_kind", String(30), nullable=False), Column("enabled", Integer, nullable=False),
    Column("paused", Integer, nullable=False), Column("review_hold", Integer, nullable=False, server_default="0"),
    Column("last_observed_at", BigInteger, nullable=False), Column("history_id", String(80)),
    Column("last_poll_at", BigInteger), Column("created_at", BigInteger, nullable=False),
    CheckConstraint("id = 1 AND enabled IN (0,1) AND paused IN (0,1) AND review_hold IN (0,1)", name="settings"),
    CheckConstraint("evidence_kind IN ('mocked-api','gmail-controlled-test')", name="evidence"))

gmail_authorizations = Table("gmail_authorizations", metadata,
    Column("id", String(36), primary_key=True), Column("revision_id", String(36), ForeignKey("email_revisions.id"), nullable=False),
    Column("sequence", Integer, nullable=False), Column("request_key", String(64), nullable=False, unique=True),
    Column("decision", String(20), nullable=False), Column("record_json", Text, nullable=False),
    Column("record_sha256", String(64), nullable=False), Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("revision_id", "sequence"),
    CheckConstraint("decision IN ('authorized','revoked') AND sequence > 0", name="decision"))

gmail_attempts = Table("gmail_attempts", metadata,
    Column("attempt_id", String(36), ForeignKey("send_attempts.id"), primary_key=True),
    Column("request_id", String(36), nullable=False, unique=True), Column("request_sha256", String(64), nullable=False),
    Column("authorization_id", String(36), ForeignKey("gmail_authorizations.id"), nullable=False),
    Column("revision_id", String(36), ForeignKey("email_revisions.id"), nullable=False),
    Column("mime_sha256", String(64), nullable=False), Column("snapshot_json", Text, nullable=False),
    Column("snapshot_sha256", String(64), nullable=False), Column("reserved_at", BigInteger, nullable=False),
    Column("started_at", BigInteger), Column("finished_at", BigInteger), Column("result", String(40)),
    Column("provider_message_id", String(128), unique=True), Column("provider_thread_id", String(128)),
    Column("evidence_json", Text), Column("evidence_sha256", String(64)))

gmail_mailbox_messages = Table("gmail_mailbox_messages", metadata,
    Column("id", String(36), primary_key=True), Column("provider_id", String(128), nullable=False),
    Column("content_sha256", String(64), nullable=False), Column("resource_json", Text, nullable=False),
    Column("matched_attempt_id", String(36), ForeignKey("gmail_attempts.attempt_id")),
    Column("classification", String(30), nullable=False), Column("reason", Text, nullable=False),
    Column("received_at", BigInteger, nullable=False),
    UniqueConstraint("provider_id", "content_sha256", name="uq_gmail_mailbox_id_content"))

gmail_contact_holds = Table("gmail_contact_holds", metadata,
    Column("email_key", String(320), primary_key=True), Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("event_id", String(36), ForeignKey("gmail_mailbox_messages.id"), nullable=False),
    Column("reason", Text, nullable=False), Column("created_at", BigInteger, nullable=False))

gmail_poll_runs = Table("gmail_poll_runs", metadata,
    Column("id", String(36), primary_key=True), Column("mode", String(20), nullable=False),
    Column("start_history_id", String(80), nullable=False), Column("page_token", Text),
    Column("state", String(20), nullable=False), Column("pages", Integer, nullable=False),
    Column("reason", Text, nullable=False), Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False))

gmail_reconciliations = Table("gmail_reconciliations", metadata,
    Column("id", String(36), primary_key=True), Column("attempt_id", String(36), ForeignKey("gmail_attempts.attempt_id"), nullable=False),
    Column("request_key", String(64), nullable=False, unique=True), Column("reviewer", String(255), nullable=False),
    Column("notes", Text, nullable=False), Column("decision", String(30), nullable=False),
    Column("evidence_json", Text, nullable=False), Column("created_at", BigInteger, nullable=False))

gmail_sent_associations = Table("gmail_sent_associations", metadata,
    Column("id", String(36), primary_key=True),
    Column("attempt_id", String(36), ForeignKey("send_attempts.id"), nullable=False, unique=True),
    Column("event_id", String(36), ForeignKey("gmail_mailbox_messages.id"), nullable=False),
    Column("sent_message_id", String(320), nullable=False, unique=True),
    Column("record_json", Text, nullable=False), Column("record_sha256", String(64), nullable=False),
    Column("created_at", BigInteger, nullable=False))

gmail_reclassifications = Table("gmail_reclassifications", metadata,
    Column("id", String(36), primary_key=True),
    Column("event_id", String(36), ForeignKey("gmail_mailbox_messages.id"), nullable=False),
    Column("sequence", Integer, nullable=False), Column("request_key", String(64), nullable=False, unique=True),
    Column("classification", String(30), nullable=False),
    Column("matched_attempt_id", String(36), ForeignKey("send_attempts.id")),
    Column("record_json", Text, nullable=False), Column("record_sha256", String(64), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("event_id", "sequence"),
    CheckConstraint("sequence > 0 AND classification IN ('ambiguous','reply','opt_out','sent')", name="classification"))

# Operator-imposed stops, separate from immutable automatic mailbox classifications.
enrollment_state = Table("enrollment_state", metadata,
    Column("id", Integer, primary_key=True), Column("record_json", Text, nullable=False),
    Column("record_sha256", String(64), nullable=False),
    CheckConstraint("id = 1", name="enrollment_singleton"))

enrollment_stops = Table("enrollment_stops", metadata,
    Column("id", String(64), primary_key=True), Column("record_json", Text, nullable=False))

# Append-only request/progress receipts in disposable mocked reconciliation copies.
gmail_recovery_steps = Table("gmail_recovery_steps", metadata,
    Column("sequence", Integer, primary_key=True), Column("record_json", Text, nullable=False),
    Column("record_sha256", String(64), nullable=False),
    CheckConstraint("sequence > 0", name="recovery_sequence"))

gmail_stop_reviews = Table("gmail_stop_reviews", metadata,
    Column("id", String(36), primary_key=True),
    Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("event_id", String(36), ForeignKey("gmail_mailbox_messages.id"), nullable=False),
    Column("sequence", Integer, nullable=False), Column("request_key", String(64), nullable=False, unique=True),
    Column("action", String(20), nullable=False), Column("record_json", Text, nullable=False),
    Column("record_sha256", String(64), nullable=False), Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("lead_id", "sequence"),
    CheckConstraint("sequence > 0 AND action IN ('hold','suppress')", name="action"))

# Campaign mailer: recipient relevance of saved mailbox events, exact batch
# approvals (expiring send scope) and an append-only control/run log.
mailer_events = Table("mailer_events", metadata,
    Column("event_id", String(36), ForeignKey("gmail_mailbox_messages.id"), primary_key=True),
    Column("kind", String(30), nullable=False), Column("attempt_id", String(36)), Column("lead_id", String(36)),
    Column("tokens_json", Text, nullable=False), Column("detail_json", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    CheckConstraint("kind IN ('own_sent','reply','opt_out','bounce','delivery_report','message')", name="mailer_event_kind"))

mailer_event_reviews = Table("mailer_event_reviews", metadata,
    Column("id", String(36), primary_key=True),
    Column("event_id", String(36), ForeignKey("mailer_events.event_id"), nullable=False),
    Column("lead_id", String(36), ForeignKey("leads.id"), nullable=False),
    Column("reviewer", String(255), nullable=False), Column("notes", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    UniqueConstraint("event_id", "lead_id", name="uq_mailer_event_review"))

mailer_approvals = Table("mailer_approvals", metadata,
    Column("authorization_id", String(36), ForeignKey("gmail_authorizations.id"), primary_key=True),
    Column("outbox_id", String(36), ForeignKey("outbox.id"), nullable=False),
    Column("batch_sha256", String(64), nullable=False), Column("reviewer", String(255), nullable=False),
    Column("record_json", Text, nullable=False), Column("record_sha256", String(64), nullable=False),
    Column("expires_at", BigInteger, nullable=False), Column("created_at", BigInteger, nullable=False))

mailer_log = Table("mailer_log", metadata,
    Column("id", String(36), primary_key=True), Column("kind", String(40), nullable=False),
    Column("detail_json", Text, nullable=False), Column("created_at", BigInteger, nullable=False))
