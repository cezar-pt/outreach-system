"""Simulated delivery metadata/events extending the existing attempt ledger.

Revision ID: e20261023
Revises: d20261023
Frozen additive definitions. No application imports or operational backfill.
"""
from alembic import op
import sqlalchemy as sa

revision = "e20261023"
down_revision = "d20261023"
branch_labels = None
depends_on = None


def upgrade():
    simulation_control = op.create_table("simulation_control",
        sa.Column("id", sa.Integer, primary_key=True), sa.Column("sandbox_id", sa.String(36), nullable=False, unique=True),
        sa.Column("label", sa.Text, nullable=False), sa.Column("global_limit", sa.Integer, nullable=False),
        sa.Column("window_seconds", sa.Integer, nullable=False), sa.Column("message_attempt_limit", sa.Integer, nullable=False),
        sa.Column("paused", sa.Integer, nullable=False), sa.Column("last_observed_at", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.CheckConstraint("id = 1 AND paused IN (0,1)", name="singleton"),
        sa.CheckConstraint("global_limit BETWEEN 1 AND 1000 AND window_seconds BETWEEN 1 AND 86400 AND message_attempt_limit BETWEEN 1 AND 5", name="limits"))

    simulation_campaigns = op.create_table("simulation_campaigns",
        sa.Column("campaign", sa.String(255), primary_key=True), sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempt_limit", sa.Integer, nullable=False), sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.CheckConstraint("status IN ('active','paused') AND attempt_limit BETWEEN 1 AND 1000", name="settings"))

    simulation_attempts = op.create_table("simulation_attempts",
        sa.Column("attempt_id", sa.String(36), sa.ForeignKey("send_attempts.id"), primary_key=True),
        sa.Column("request_id", sa.String(36), nullable=False, unique=True), sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("revision_id", sa.String(36), sa.ForeignKey("email_revisions.id"), nullable=False),
        sa.Column("approval_id", sa.String(36), sa.ForeignKey("final_message_reviews.id"), nullable=False),
        sa.Column("mime_sha256", sa.String(64), nullable=False), sa.Column("reserved_at", sa.BigInteger, nullable=False),
        sa.Column("worker_token", sa.String(36), nullable=False), sa.Column("provider_reference", sa.String(255), nullable=False, unique=True),
        sa.Column("reservation_json", sa.Text, nullable=False), sa.Column("reservation_sha256", sa.String(64), nullable=False),
        sa.Column("dispatch_started_at", sa.BigInteger), sa.Column("finished_at", sa.BigInteger),
        sa.Column("finish_reason", sa.Text),
        sa.Column("provider_receipt_json", sa.Text), sa.Column("receipt_sha256", sa.String(64)),
        sa.Column("conflict", sa.Integer, nullable=False, server_default="0"),
        sa.CheckConstraint("conflict IN (0,1)", name="conflict"))

    simulation_events = op.create_table("simulation_events",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("event_key", sa.String(255), nullable=False),
        sa.Column("payload_json", sa.Text, nullable=False), sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False), sa.Column("observed_at", sa.BigInteger, nullable=False),
        sa.Column("received_at", sa.BigInteger, nullable=False),
        sa.Column("matched_attempt_id", sa.String(36), sa.ForeignKey("simulation_attempts.attempt_id")),
        sa.Column("status", sa.String(20), nullable=False), sa.Column("reason", sa.Text, nullable=False),
        sa.UniqueConstraint("event_key", "payload_sha256", name="uq_simulation_events_key_payload"),
        sa.CheckConstraint("kind IN ('accepted','delivered','bounce','complaint','reply','opt_out')", name="kind"),
        sa.CheckConstraint("status IN ('matched','unmatched','conflict')", name="status"))

    simulation_contact_holds = op.create_table("simulation_contact_holds",
        sa.Column("email_key", sa.String(320), primary_key=True), sa.Column("lead_id", sa.String(36), sa.ForeignKey("leads.id"), nullable=False),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("simulation_events.id"), nullable=False),
        sa.Column("reason", sa.Text, nullable=False), sa.Column("created_at", sa.BigInteger, nullable=False))

    simulation_reconciliations = op.create_table("simulation_reconciliations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("attempt_id", sa.String(36), sa.ForeignKey("simulation_attempts.attempt_id"), nullable=False),
        sa.Column("request_key", sa.String(64), nullable=False, unique=True),
        sa.Column("reviewer", sa.String(255), nullable=False), sa.Column("notes", sa.Text, nullable=False),
        sa.Column("decision", sa.String(20), nullable=False), sa.Column("evidence_json", sa.Text, nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False))

def downgrade():
    names = ["simulation_reconciliations", "simulation_contact_holds", "simulation_events",
             "simulation_attempts", "simulation_campaigns", "simulation_control"]
    conn = op.get_bind()
    if any(conn.execute(sa.text('SELECT COUNT(*) FROM "' + name + '"')).scalar_one() for name in names):
        raise ValueError("Simulation history/configuration must not be discarded by downgrade.")
    for name in names:
        op.drop_table(name)
