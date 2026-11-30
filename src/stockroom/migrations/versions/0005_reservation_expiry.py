"""Index durable reservation deadlines; preserve existing reservations."""
from alembic import op
import sqlalchemy as sa

revision = '0005_reservation_expiry'
down_revision = '0004_order_items'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('orders', sa.Column('expires_at', sa.BigInteger(), nullable=True))
    op.add_column('orders', sa.Column('expired_at', sa.BigInteger(), nullable=True))
    op.create_index('ix_orders_due', 'orders', ['status', 'expires_at', 'id'])


def downgrade():
    raise RuntimeError('Destructive downgrade is unsupported; restore a verified backup instead.')
