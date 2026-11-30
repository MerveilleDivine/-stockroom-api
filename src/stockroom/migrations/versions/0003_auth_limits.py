"""Shared authentication rate-limit counters."""
import sqlalchemy as sa
from alembic import op

revision = '0003_auth_limits'
down_revision = '0002_auth'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('auth_attempts',
        sa.Column('scope', sa.String(100), primary_key=True),
        sa.Column('window_start', sa.BigInteger, primary_key=True),
        sa.Column('attempts', sa.Integer, nullable=False),
        sa.CheckConstraint('attempts > 0', name='auth_attempts_positive'))
    op.create_index('ix_auth_attempts_window_start', 'auth_attempts', ['window_start'])


def downgrade():
    op.drop_table('auth_attempts')
