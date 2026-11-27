"""Add customer.color (user-chosen chart color).

Revision ID: c8d9e0f1a2b4
Revises: 72237421839f
Create Date: 2026-11-27

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c8d9e0f1a2b4'
down_revision: Union[str, Sequence[str], None] = '72237421839f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('customer', sa.Column('color', sa.String(length=7), nullable=True))


def downgrade() -> None:
    op.drop_column('customer', 'color')
