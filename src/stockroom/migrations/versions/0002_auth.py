"""Account ownership and revocable access sessions."""
from alembic import op
import sqlalchemy as sa

revision = "0002_auth"
down_revision = "0001_inventory"
branch_labels = None
depends_on = None
LEGACY_OWNER = "00000000-0000-0000-0000-000000000001"


def upgrade():
    op.create_table("users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean, nullable=False),
        sa.CheckConstraint("role IN ('admin', 'customer')", name="user_role_valid"))
    op.create_table("access_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False))
    op.create_index("ix_access_sessions_user_id", "access_sessions", ["user_id"])
    op.create_index("ix_access_sessions_expires_at", "access_sessions", ["expires_at"])
    op.add_column("orders", sa.Column("owner_id", sa.String(36), nullable=True))
    conn = op.get_bind()
    if conn.scalar(sa.text("SELECT COUNT(*) FROM orders")):
        # Unowned historical orders are accessible only to administrators.
        conn.execute(sa.text("INSERT INTO users (id,email,password_hash,role,active) VALUES (:id,:email,:hash,:role,:active)"),
                     {"id": LEGACY_OWNER, "email": "legacy-orders@invalid.invalid", "hash": "disabled", "role": "customer", "active": False})
        conn.execute(sa.text("UPDATE orders SET owner_id=:id"), {"id": LEGACY_OWNER})
    with op.batch_alter_table("orders") as batch:
        batch.alter_column("owner_id", existing_type=sa.String(36), nullable=False)
        batch.drop_constraint("order_key_unique", type_="unique")
        batch.create_foreign_key("fk_orders_owner_id_users", "users", ["owner_id"], ["id"])
        batch.create_unique_constraint("order_owner_key_unique", ["owner_id", "idempotency_key"])
        batch.create_index("ix_orders_owner_id", ["owner_id"])


def downgrade():
    raise RuntimeError("Ownership downgrade is unsupported; restore a verified backup instead.")
