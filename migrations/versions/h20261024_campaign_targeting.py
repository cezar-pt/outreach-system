"""Frozen additive campaign targeting, geography evidence and owner-test reviews."""
from alembic import op
import sqlalchemy as sa

revision = 'h20261024'
down_revision = 'g20261023'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('campaign_targeting',
        sa.Column('campaign', sa.String(255), primary_key=True),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False))
    op.create_table('recipient_geography',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('lead_id', sa.String(36), sa.ForeignKey('leads.id'), nullable=False),
        sa.Column('sequence', sa.Integer, nullable=False),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
        sa.UniqueConstraint('lead_id', 'sequence'), sa.CheckConstraint('sequence > 0', name='sequence'))
    op.create_table('owner_test_reviews',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('campaign', sa.String(255), sa.ForeignKey('campaign_targeting.campaign'), nullable=False),
        sa.Column('lead_id', sa.String(36), sa.ForeignKey('leads.id'), nullable=False),
        sa.Column('sequence', sa.Integer, nullable=False),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
        sa.UniqueConstraint('campaign', 'lead_id', 'sequence'), sa.CheckConstraint('sequence > 0', name='sequence'))


def downgrade():
    conn = op.get_bind()
    for name in ('owner_test_reviews', 'recipient_geography', 'campaign_targeting'):
        if conn.execute(sa.text('SELECT COUNT(*) FROM "' + name + '"')).scalar_one():
            raise ValueError('Campaign/recipient audit must not be discarded.')
    for name in ('owner_test_reviews', 'recipient_geography', 'campaign_targeting'):
        op.drop_table(name)
