"""Store the Paystack-verified dedicated account name."""

from alembic import op
import sqlalchemy as sa


revision = "b63a90fbd982"
down_revision = "e4176c2b051a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("paystack_virtual_accounts", sa.Column("account_name", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("paystack_virtual_accounts", "account_name")
