"""Frozen additive operator stop audit; no existing classifications or records change."""
from alembic import op
import sqlalchemy as sa

revision = 'i20261024'
down_revision = 'h20261024'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('gmail_stop_reviews',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('lead_id', sa.String(36), sa.ForeignKey('leads.id'), nullable=False),
        sa.Column('event_id', sa.String(36), sa.ForeignKey('gmail_mailbox_messages.id'), nullable=False),
        sa.Column('sequence', sa.Integer, nullable=False),
        sa.Column('request_key', sa.String(64), nullable=False, unique=True),
        sa.Column('action', sa.String(20), nullable=False),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
        sa.UniqueConstraint('lead_id', 'sequence'),
        sa.CheckConstraint("sequence > 0 AND action IN ('hold','suppress')", name='action'))


def downgrade():
    if op.get_bind().execute(sa.text('SELECT COUNT(*) FROM gmail_stop_reviews')).scalar_one():
        raise ValueError('Operator stop audit must not be discarded.')
    op.drop_table('gmail_stop_reviews')
