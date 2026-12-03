"""Normalize order lines and establish inventory movement history."""
from time import time

from alembic import op
import sqlalchemy as sa

revision = "0004_order_items"
down_revision = "0003_auth_limits"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    op.add_column("products", sa.Column("reserved_stock", sa.Integer, nullable=False, server_default="0"))
    conn.execute(sa.text("""UPDATE products SET reserved_stock = COALESCE(
        (SELECT SUM(quantity) FROM orders WHERE orders.sku = products.sku AND status = 'reserved'), 0)"""))
    # Stage old lines without foreign keys before rebuilding the orders table.
    op.create_table("order_items_stage",
        sa.Column("order_id", sa.String(36), primary_key=True),
        sa.Column("sku", sa.String(64), nullable=False),
        sa.Column("quantity", sa.Integer, nullable=False))
    conn.execute(sa.text("INSERT INTO order_items_stage SELECT id, sku, quantity FROM orders"))
    with op.batch_alter_table("orders") as batch:
        batch.drop_index("ix_orders_sku")
        batch.drop_constraint("quantity_positive", type_="check")
        batch.drop_column("sku")
        batch.drop_column("quantity")
    # Orders no longer reference products, so rebuilding products is safe.
    with op.batch_alter_table("products") as batch:
        batch.alter_column("reserved_stock", existing_type=sa.Integer, server_default=None)
        batch.create_check_constraint("stock_capacity", "reserved_stock >= 0 AND stock + reserved_stock <= 1000000")
    op.create_table("order_items",
        sa.Column("order_id", sa.String(36), sa.ForeignKey("orders.id"), primary_key=True),
        sa.Column("sku", sa.String(64), sa.ForeignKey("products.sku"), primary_key=True),
        sa.Column("quantity", sa.Integer, nullable=False),
        sa.CheckConstraint("quantity > 0 AND quantity <= 1000000", name="item_quantity_valid"))
    conn.execute(sa.text("INSERT INTO order_items SELECT order_id, sku, quantity FROM order_items_stage"))
    op.drop_table("order_items_stage")
    op.create_table("inventory_movements",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("sku", sa.String(64), sa.ForeignKey("products.sku"), nullable=False),
        sa.Column("order_id", sa.String(36), sa.ForeignKey("orders.id")),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("delta", sa.Integer, nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("request_key", sa.String(128)),
        sa.UniqueConstraint("sku", "request_key", name="movement_request_unique"),
        sa.CheckConstraint("(kind = 'opening' AND delta >= 0 AND order_id IS NULL AND request_key IS NULL) OR (kind = 'restock' AND delta > 0 AND order_id IS NULL AND request_key IS NOT NULL) OR (kind = 'cancel' AND delta > 0 AND order_id IS NOT NULL AND request_key IS NULL) OR (kind = 'reserve' AND delta < 0 AND order_id IS NOT NULL AND request_key IS NULL)", name="movement_valid"))
    op.create_index("ix_movements_sku_id", "inventory_movements", ["sku", "id"])
    conn.execute(sa.text("INSERT INTO inventory_movements (sku, kind, delta, created_at) SELECT sku, 'opening', stock, :now FROM products"), {"now": int(time())})


def downgrade():
    raise RuntimeError("Destructive downgrade is unsupported; restore a verified backup instead.")
