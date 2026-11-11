"""Frozen additive Gmail controlled-test metadata; preserves all legacy records."""
from alembic import op
import sqlalchemy as sa

revision = "f20261023"
down_revision = "e20261023"
branch_labels = None
depends_on = None


def upgrade():
    gmail_control = op.create_table("gmail_control",
        sa.Column("id", sa.Integer, primary_key=True), sa.Column("integration_id", sa.String(36), nullable=False, unique=True),
        sa.Column("config_json", sa.Text, nullable=False), sa.Column("config_sha256", sa.String(64), nullable=False),
        sa.Column("evidence_kind", sa.String(30), nullable=False), sa.Column("enabled", sa.Integer, nullable=False),
        sa.Column("paused", sa.Integer, nullable=False), sa.Column("review_hold", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_observed_at", sa.BigInteger, nullable=False), sa.Column("history_id", sa.String(80)),
        sa.Column("last_poll_at", sa.BigInteger), sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.CheckConstraint("id = 1 AND enabled IN (0,1) AND paused IN (0,1) AND review_hold IN (0,1)", name="settings"),
        sa.CheckConstraint("evidence_kind IN ('mocked-api','gmail-controlled-test')", name="evidence"))

    gmail_authorizations = op.create_table("gmail_authorizations",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("revision_id", sa.String(36), sa.ForeignKey("email_revisions.id"), nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False), sa.Column("request_key", sa.String(64), nullable=False, unique=True),
        sa.Column("decision", sa.String(20), nullable=False), sa.Column("record_json", sa.Text, nullable=False),
        sa.Column("record_sha256", sa.String(64), nullable=False), sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("revision_id", "sequence"),
        sa.CheckConstraint("decision IN ('authorized','revoked') AND sequence > 0", name="decision"))

    gmail_attempts = op.create_table("gmail_attempts",
        sa.Column("attempt_id", sa.String(36), sa.ForeignKey("send_attempts.id"), primary_key=True),
        sa.Column("request_id", sa.String(36), nullable=False, unique=True), sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("authorization_id", sa.String(36), sa.ForeignKey("gmail_authorizations.id"), nullable=False),
        sa.Column("revision_id", sa.String(36), sa.ForeignKey("email_revisions.id"), nullable=False),
        sa.Column("mime_sha256", sa.String(64), nullable=False), sa.Column("snapshot_json", sa.Text, nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False), sa.Column("reserved_at", sa.BigInteger, nullable=False),
        sa.Column("started_at", sa.BigInteger), sa.Column("finished_at", sa.BigInteger), sa.Column("result", sa.String(40)),
        sa.Column("provider_message_id", sa.String(128), unique=True), sa.Column("provider_thread_id", sa.String(128)),
        sa.Column("evidence_json", sa.Text), sa.Column("evidence_sha256", sa.String(64)))

    gmail_mailbox_messages = op.create_table("gmail_mailbox_messages",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("provider_id", sa.String(128), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False), sa.Column("resource_json", sa.Text, nullable=False),
        sa.Column("matched_attempt_id", sa.String(36), sa.ForeignKey("gmail_attempts.attempt_id")),
        sa.Column("classification", sa.String(30), nullable=False), sa.Column("reason", sa.Text, nullable=False),
        sa.Column("received_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("provider_id", "content_sha256", name="uq_gmail_mailbox_id_content"))

    gmail_contact_holds = op.create_table("gmail_contact_holds",
        sa.Column("email_key", sa.String(320), primary_key=True), sa.Column("lead_id", sa.String(36), sa.ForeignKey("leads.id"), nullable=False),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("gmail_mailbox_messages.id"), nullable=False),
        sa.Column("reason", sa.Text, nullable=False), sa.Column("created_at", sa.BigInteger, nullable=False))

    gmail_poll_runs = op.create_table("gmail_poll_runs",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("start_history_id", sa.String(80), nullable=False), sa.Column("page_token", sa.Text),
        sa.Column("state", sa.String(20), nullable=False), sa.Column("pages", sa.Integer, nullable=False),
        sa.Column("reason", sa.Text, nullable=False), sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.BigInteger, nullable=False))

    gmail_reconciliations = op.create_table("gmail_reconciliations",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("attempt_id", sa.String(36), sa.ForeignKey("gmail_attempts.attempt_id"), nullable=False),
        sa.Column("request_key", sa.String(64), nullable=False, unique=True), sa.Column("reviewer", sa.String(255), nullable=False),
        sa.Column("notes", sa.Text, nullable=False), sa.Column("decision", sa.String(30), nullable=False),
        sa.Column("evidence_json", sa.Text, nullable=False), sa.Column("created_at", sa.BigInteger, nullable=False))


def downgrade():
    names = ['gmail_reconciliations', 'gmail_poll_runs', 'gmail_contact_holds', 'gmail_mailbox_messages', 'gmail_attempts', 'gmail_authorizations', 'gmail_control']
    conn = op.get_bind()
    if any(conn.execute(sa.text('SELECT COUNT(*) FROM "' + name + '"')).scalar_one() for name in names):
        raise ValueError("Gmail integration evidence must not be discarded by downgrade.")
    for name in names:
        op.drop_table(name)
