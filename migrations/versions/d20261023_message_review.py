"""Immutable draft revisions and separate final addressed-message decisions.

Revision ID: d20261023
Revises: c20261023
Frozen definitions and backfill; no application imports.
"""
import hashlib
import json

from alembic import op
import sqlalchemy as sa

revision = "d20261023"
down_revision = "c20261023"
branch_labels = None
depends_on = None


def _json(value):
    return json.dumps(value, indent=2, ensure_ascii=True, sort_keys=True)


def upgrade():
    revisions = op.create_table("email_revisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("outbox_id", sa.String(36), sa.ForeignKey("outbox.id"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False), sa.Column("previous_revision_id", sa.String(36)),
        sa.Column("operation_key", sa.String(64), nullable=False, unique=True),
        sa.Column("materialization_json", sa.Text(), nullable=False), sa.Column("slot_json", sa.Text(), nullable=False),
        sa.Column("reviewer", sa.String(255), nullable=False), sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False), sa.Column("revision_sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint("outbox_id", "number", name="uq_email_revisions_slot_number"),
        sa.UniqueConstraint("outbox_id", "id", name="uq_email_revisions_slot_id"),
        sa.ForeignKeyConstraint(["outbox_id", "previous_revision_id"], ["email_revisions.outbox_id", "email_revisions.id"]),
        sa.CheckConstraint("number > 0 AND ((number = 1 AND previous_revision_id IS NULL) OR (number > 1 AND previous_revision_id IS NOT NULL))", name=op.f("ck_email_revisions_lineage")))
    heads = op.create_table("email_revision_heads",
        sa.Column("outbox_id", sa.String(36), sa.ForeignKey("outbox.id"), primary_key=True),
        sa.Column("revision_id", sa.String(36), nullable=False),
        sa.ForeignKeyConstraint(["outbox_id", "revision_id"], ["email_revisions.outbox_id", "email_revisions.id"]))
    op.create_table("final_message_reviews",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision_id", sa.String(36), sa.ForeignKey("email_revisions.id"), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False), sa.Column("request_key", sa.String(64), nullable=False, unique=True),
        sa.Column("message_sha256", sa.String(64), nullable=False), sa.Column("revision_sha256", sa.String(64), nullable=False),
        sa.Column("eligibility_sha256", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(20), nullable=False), sa.Column("reviewer", sa.String(255), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False), sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("previous_record_sha256", sa.String(64)), sa.Column("record_sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint("revision_id", "sequence"),
        sa.CheckConstraint("sequence > 0", name=op.f("ck_final_message_reviews_sequence")),
        sa.CheckConstraint("decision IN ('approved','rejected','revoked')", name=op.f("ck_final_message_reviews_decision")))
    conn = op.get_bind()
    # Preserve every original row and export. Legacy outbox-only rows are not adopted.
    originals = conn.execute(sa.text("SELECT * FROM email_materializations")).mappings().all()
    for original in originals:
        identity = original["outbox_id"]
        slot = dict(conn.execute(sa.text("SELECT lead_id, campaign, step FROM outbox WHERE id = :id"), {"id": identity}).mappings().one())
        record = dict(id=identity, outbox_id=identity, number=1, previous_revision_id=None,
            operation_key=hashlib.sha256(("initial:" + identity).encode()).hexdigest(),
            materialization_json=_json(dict(original)), slot_json=_json(slot), reviewer="legacy-migration",
            reason="Preserved pre-revision materialization; no final approval granted.", created_at=original["created_at"])
        record["revision_sha256"] = hashlib.sha256(_json(record).encode()).hexdigest()
        conn.execute(revisions.insert().values(**record))
        conn.execute(heads.insert().values(outbox_id=identity, revision_id=identity))


def downgrade():
    conn = op.get_bind()
    if (conn.execute(sa.text("SELECT COUNT(*) FROM email_revisions")).scalar_one()
            or conn.execute(sa.text("SELECT COUNT(*) FROM final_message_reviews")).scalar_one()):
        raise ValueError("Revision/review history must not be discarded by downgrade.")
    op.drop_table("final_message_reviews")
    op.drop_table("email_revision_heads")
    op.drop_table("email_revisions")
