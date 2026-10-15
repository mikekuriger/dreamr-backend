"""add appearance to users

Revision ID: e5a2c7d9b1f3
Revises: d4f8e91a2b7c
Create Date: 2026-10-15

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'e5a2c7d9b1f3'
down_revision = 'd4f8e91a2b7c'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('appearance', sa.String(length=300), nullable=True))


def downgrade():
    op.drop_column('users', 'appearance')
