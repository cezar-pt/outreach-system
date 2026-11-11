"""Frozen additive Sent identity associations and append-only reclassification audit."""
from alembic import op
import sqlalchemy as sa

revision = "g20261023"
down_revision = "f20261023"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("gmail_sent_associations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("attempt_id", sa.String(36), sa.ForeignKey("send_attempts.id"), nullable=False, unique=True),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("gmail_mailbox_messages.id"), nullable=False),
        sa.Column("sent_message_id", sa.String(320), nullable=False, unique=True),
        sa.Column("record_json", sa.Text, nullable=False), sa.Column("record_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False))
    op.create_table("gmail_reclassifications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("gmail_mailbox_messages.id"), nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False), sa.Column("request_key", sa.String(64), nullable=False, unique=True),
        sa.Column("classification", sa.String(30), nullable=False),
        sa.Column("matched_attempt_id", sa.String(36), sa.ForeignKey("send_attempts.id")),
        sa.Column("record_json", sa.Text, nullable=False), sa.Column("record_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("event_id", "sequence"),
        sa.CheckConstraint("sequence > 0 AND classification IN ('ambiguous','reply','opt_out','sent')", name="classification"))


def downgrade():
    conn = op.get_bind()
    for name in ("gmail_reclassifications", "gmail_sent_associations"):
        if conn.execute(sa.text('SELECT COUNT(*) FROM "' + name + '"')).scalar_one():
            raise ValueError("Gmail identity/classification audit must not be discarded.")
    op.drop_table("gmail_reclassifications")
    op.drop_table("gmail_sent_associations")
