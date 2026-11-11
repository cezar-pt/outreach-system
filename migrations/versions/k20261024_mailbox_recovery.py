"""Frozen additive offline mailbox recovery receipts; historical rows stay intact."""
from alembic import op
import sqlalchemy as sa

revision = 'k20261024'
down_revision = 'j20261024'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('gmail_recovery_steps',
        sa.Column('sequence', sa.Integer, primary_key=True),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.CheckConstraint('sequence > 0', name='recovery_sequence'))


def downgrade():
    if op.get_bind().execute(sa.text('SELECT COUNT(*) FROM gmail_recovery_steps')).scalar_one():
        raise ValueError('Mailbox recovery evidence must not be discarded.')
    op.drop_table('gmail_recovery_steps')
