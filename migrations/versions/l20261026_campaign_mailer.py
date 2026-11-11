"""Frozen additive campaign-mailer records: event relevance, batch approvals, control log."""
from alembic import op
import sqlalchemy as sa

revision = 'l20261026'
down_revision = 'k20261024'
branch_labels = None
depends_on = None

TABLES = ('mailer_log', 'mailer_approvals', 'mailer_event_reviews', 'mailer_events')


def upgrade():
    op.create_table('mailer_events',
        sa.Column('event_id', sa.String(36), sa.ForeignKey('gmail_mailbox_messages.id'), primary_key=True),
        sa.Column('kind', sa.String(30), nullable=False),
        sa.Column('attempt_id', sa.String(36)),
        sa.Column('lead_id', sa.String(36)),
        sa.Column('tokens_json', sa.Text, nullable=False),
        sa.Column('detail_json', sa.Text, nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
        sa.CheckConstraint("kind IN ('own_sent','reply','opt_out','bounce','delivery_report','message')", name='mailer_event_kind'))
    op.create_table('mailer_event_reviews',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('event_id', sa.String(36), sa.ForeignKey('mailer_events.event_id'), nullable=False),
        sa.Column('lead_id', sa.String(36), sa.ForeignKey('leads.id'), nullable=False),
        sa.Column('reviewer', sa.String(255), nullable=False),
        sa.Column('notes', sa.Text, nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
        sa.UniqueConstraint('event_id', 'lead_id', name='uq_mailer_event_review'))
    op.create_table('mailer_approvals',
        sa.Column('authorization_id', sa.String(36), sa.ForeignKey('gmail_authorizations.id'), primary_key=True),
        sa.Column('outbox_id', sa.String(36), sa.ForeignKey('outbox.id'), nullable=False),
        sa.Column('batch_sha256', sa.String(64), nullable=False),
        sa.Column('reviewer', sa.String(255), nullable=False),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.Column('expires_at', sa.BigInteger, nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False))
    op.create_table('mailer_log',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('kind', sa.String(40), nullable=False),
        sa.Column('detail_json', sa.Text, nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False))


def downgrade():
    bind = op.get_bind()
    if any(bind.execute(sa.text(f'SELECT COUNT(*) FROM {name}')).scalar_one() for name in TABLES):
        raise ValueError('Mailer approvals, event relevance and control history must not be discarded.')
    for name in TABLES:
        op.drop_table(name)
