"""users.upstream_unavailable_at

Revision ID: c7e2a9d4f1b8
Revises: b3f7d1a5c9e2
Create Date: 2026-12-03 12:00:00.000000

v74: when the upstream status sync last found the user's vb2007.hu account suspended or
deleted (NULL: it didn't, or it's active again, or they have signed in since). Beat's watched-job
selection skips their jobs while it is set, so an account that's gone queues no new downloads;
their watch settings survive for when it comes back.

**Only adds a nullable column, never rewrites or deletes data**: every existing row gets NULL.
`downgrade()` drops the column (the sync then just can't pause watches).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7e2a9d4f1b8'
down_revision: Union[str, Sequence[str], None] = 'b3f7d1a5c9e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('upstream_unavailable_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'upstream_unavailable_at')
