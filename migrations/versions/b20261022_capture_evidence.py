"""Capture requests, immutable evidence and explicit capture job generations.

Revision ID: b20261022
Revises: f7743d991391
Definitions in this revision are frozen; no imports from app.schema.
"""
from alembic import op
import sqlalchemy as sa

revision = "b20261022"
down_revision = "f7743d991391"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("generation", sa.Integer(), nullable=False, server_default="0"))
        batch.drop_constraint(op.f("ck_jobs_stage"), type_="check")
        batch.create_check_constraint(op.f("ck_jobs_stage"), "stage IN ('profile_preview','website_capture')")
        batch.create_check_constraint(op.f("ck_jobs_generation"), "generation >= 0 AND (stage != 'profile_preview' OR generation = 0)")
        batch.drop_constraint(op.f("uq_jobs_lead_id"), type_="unique")
        batch.create_unique_constraint(op.f("uq_jobs_lead_id"), ["lead_id", "stage", "lead_revision", "generation"])
    op.create_table("capture_requests",
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id"), primary_key=True),
        sa.Column("cache_key", sa.String(64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("website_url", sa.Text(), nullable=False),
        sa.Column("settings_json", sa.Text(), nullable=False),
        sa.Column("pilot_sha256", sa.String(64), nullable=False),
        sa.Column("pilot_record", sa.Integer(), nullable=False),
        sa.UniqueConstraint("cache_key", "generation", name="uq_capture_requests_cache_key"))
    op.create_table("captures",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("capture_requests.job_id"), nullable=False),
        sa.Column("lead_id", sa.String(36), sa.ForeignKey("leads.id"), nullable=False),
        sa.Column("lead_revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("manifest_path", sa.Text(), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("network_json", sa.Text(), nullable=False),
        sa.CheckConstraint("status IN ('success','blocked','timeout','missing_website','cookie_wall','error')", name=op.f("ck_captures_status")))
    op.create_table("evidence",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("capture_id", sa.String(36), sa.ForeignKey("captures.id"), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False), sa.Column("final_url", sa.Text(), nullable=False),
        sa.Column("viewport", sa.String(12), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False), sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("http_status", sa.Integer()),
        sa.Column("title", sa.Text(), nullable=False), sa.Column("visible_text", sa.Text(), nullable=False),
        sa.Column("text_path", sa.Text(), nullable=False), sa.Column("text_sha256", sa.String(64), nullable=False),
        sa.Column("screenshot_path", sa.Text(), nullable=False), sa.Column("screenshot_sha256", sa.String(64), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.CheckConstraint("status IN ('success','blocked','timeout','cookie_wall','error')", name=op.f("ck_evidence_status")),
        sa.UniqueConstraint("capture_id", "source_url", "viewport", name="uq_evidence_capture_id"))


def downgrade():
    # Do not silently erase captures or public evidence on downgrade.
    bind = op.get_bind()
    for table in ("evidence", "captures", "capture_requests"):
        if bind.execute(sa.text("SELECT COUNT(*) FROM " + table)).scalar_one():
            raise ValueError("Export and explicitly archive capture data before downgrade.")
    op.drop_table("evidence")
    op.drop_table("captures")
    op.drop_table("capture_requests")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint(op.f("ck_jobs_generation"), type_="check")
        batch.drop_constraint(op.f("ck_jobs_stage"), type_="check")
        batch.create_check_constraint(op.f("ck_jobs_stage"), "stage = 'profile_preview'")
        batch.drop_constraint(op.f("uq_jobs_lead_id"), type_="unique")
        batch.create_unique_constraint(op.f("uq_jobs_lead_id"), ["lead_id", "stage", "lead_revision"])
        batch.drop_column("generation")
