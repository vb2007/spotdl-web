"""drop api_keys

Revision ID: e4a8c2f6b1d3
Revises: c7e2a9d4f1b8
Create Date: 2026-12-03 12:00:00.000000

v75: spotdl's own `sdw_` API keys (v53) are replaced by vb2007.hu's `vbk_` keys, checked by the
upstream's introspection, so their table goes.

**This drops data:** every row of `api_keys` (each user's keys, labels, last-used times) is lost,
and every existing `sdw_` key stops working. Take a `pg_backup` before deploying. Users create a
new key on vb2007.hu (`/account`'s link). `downgrade()` recreates the table empty: the keys can't
come back (only their hashes were ever stored).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e4a8c2f6b1d3'
down_revision: Union[str, Sequence[str], None] = 'c7e2a9d4f1b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index(op.f('ix_api_keys_user_id'), table_name='api_keys')
    op.drop_table('api_keys')


def downgrade() -> None:
    """Downgrade schema: v53's table, as f6b2d8e4a1c9 made it, empty."""
    op.create_table(
        'api_keys',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('label', sa.Text(), nullable=False),
        sa.Column('prefix', sa.String(length=8), nullable=False),
        sa.Column('hash', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('hash'),
    )
    op.create_index(op.f('ix_api_keys_user_id'), 'api_keys', ['user_id'], unique=False)
