"""reconcile catalogue and payment migration histories

Revision ID: 9da4dedff7aa
Revises: b7c4e1d9a602, c1d4a8b7e2f9
Create Date: 2026-12-24 00:52:20.418761

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9da4dedff7aa'
down_revision: Union[str, Sequence[str], None] = ('b7c4e1d9a602', 'c1d4a8b7e2f9')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
