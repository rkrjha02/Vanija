"""add summary and summary_upto_message_id to conversations

Revision ID: e6b1f9a2c3d4
Revises: a1b2c3d4e5f6
Create Date: 2026-12-17 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e6b1f9a2c3d4'
down_revision: Union[str, Sequence[str], None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('conversations', sa.Column('summary', sa.Text(), nullable=True))
    op.add_column('conversations', sa.Column('summary_upto_message_id', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('conversations', 'summary_upto_message_id')
    op.drop_column('conversations', 'summary')
