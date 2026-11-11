"""Frozen additive disposable enrollment state; no historical records are rewritten."""
from alembic import op
import sqlalchemy as sa

revision = 'j20261024'
down_revision = 'i20261024'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('enrollment_state',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('record_json', sa.Text, nullable=False),
        sa.Column('record_sha256', sa.String(64), nullable=False),
        sa.CheckConstraint('id = 1', name='enrollment_singleton'))
    op.create_table('enrollment_stops',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('record_json', sa.Text, nullable=False))


def downgrade():
    for name in ('enrollment_state', 'enrollment_stops'):
        if op.get_bind().execute(sa.text('SELECT COUNT(*) FROM ' + name)).scalar_one():
            raise ValueError('Enrollment provenance and coverage requirements must not be discarded.')
    op.drop_table('enrollment_stops')
    op.drop_table('enrollment_state')
