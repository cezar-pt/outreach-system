"""Immutable offline email materialization linked to the existing outbox.

Revision ID: c20261023
Revises: b20261022
Definitions are frozen; no imports from app.schema.
"""
from alembic import op
import sqlalchemy as sa

revision = "c20261023"
down_revision = "b20261022"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("email_materializations",
        sa.Column("outbox_id", sa.String(36), sa.ForeignKey("outbox.id"), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("package_id", sa.String(36), nullable=False),
        sa.Column("package_manifest_sha256", sa.String(64), nullable=False),
        sa.Column("approval_id", sa.String(36), nullable=False),
        sa.Column("approval_record_sha256", sa.String(64), nullable=False),
        sa.Column("lead_revision", sa.Integer(), nullable=False),
        sa.Column("content_id", sa.String(64), nullable=False),
        sa.Column("configuration_sha256", sa.String(64), nullable=False),
        sa.Column("sender_configuration_sha256", sa.String(64), nullable=False),
        sa.Column("final_message_sha256", sa.String(64), nullable=False),
        sa.Column("message_json", sa.Text(), nullable=False),
        sa.Column("trace_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("version = 1 AND lead_revision > 0", name=op.f("ck_email_materializations_version")),
        sa.UniqueConstraint("request_key", name="uq_email_materializations_request_key"))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT COUNT(*) FROM email_materializations")).scalar_one():
        raise ValueError("Archive materialized drafts explicitly before downgrade; provenance must not be discarded.")
    op.drop_table("email_materializations")
