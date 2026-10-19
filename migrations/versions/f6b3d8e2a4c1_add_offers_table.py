"""add offers table (trial-ending offers and general promos)

Revision ID: f6b3d8e2a4c1
Revises: e5a2c7d9b1f3
Create Date: 2026-10-19

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'f6b3d8e2a4c1'
down_revision = 'e5a2c7d9b1f3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'offers',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('kind', sa.String(length=20), nullable=False, server_default='trial'),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('is_enabled', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('headline', sa.String(length=120), nullable=False),
        sa.Column('body', sa.String(length=500), nullable=True),
        sa.Column('plan_id', sa.String(length=50), nullable=True),
        sa.Column('original_price_usd', sa.Numeric(8, 2), nullable=True),
        sa.Column('offer_price_usd', sa.Numeric(8, 2), nullable=True),
        sa.Column('price_period_label', sa.String(length=40), nullable=True),
        sa.Column('show_hours_before_end', sa.Integer(), nullable=False, server_default='48'),
        sa.Column('audience', sa.String(length=20), nullable=False, server_default='free'),
        sa.Column('repeat_days', sa.Integer(), nullable=True),
        sa.Column('cta_label', sa.String(length=40), nullable=True),
        sa.Column('cta_url', sa.String(length=500), nullable=True),
        sa.Column('apple_product_id', sa.String(length=128), nullable=True),
        sa.Column('apple_offer_id', sa.String(length=128), nullable=True),
        sa.Column('google_product_id', sa.String(length=128), nullable=True),
        sa.Column('google_offer_id', sa.String(length=128), nullable=True),
        sa.Column('starts_at', sa.DateTime(), nullable=True),
        sa.Column('ends_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_offers_kind_enabled', 'offers', ['kind', 'is_enabled'])


def downgrade():
    op.drop_index('ix_offers_kind_enabled', table_name='offers')
    op.drop_table('offers')
