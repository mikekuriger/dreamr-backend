"""rename trial_offers to offers; add promo columns

trial_offers (f6b3d8e2a4c1) becomes the general offers table holding both
trial-ending offers and general promos (see Offer in app.py).

Revision ID: a8c2e7f1d3b9
Revises: f6b3d8e2a4c1
Create Date: 2026-10-19

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'a8c2e7f1d3b9'
down_revision = 'f6b3d8e2a4c1'
branch_labels = None
depends_on = None


def upgrade():
    op.rename_table('trial_offers', 'offers')
    op.add_column('offers', sa.Column('kind', sa.String(length=20), nullable=False, server_default='trial'))
    op.add_column('offers', sa.Column('audience', sa.String(length=20), nullable=False, server_default='free'))
    op.add_column('offers', sa.Column('repeat_days', sa.Integer(), nullable=True))
    op.add_column('offers', sa.Column('cta_label', sa.String(length=40), nullable=True))
    op.add_column('offers', sa.Column('cta_url', sa.String(length=500), nullable=True))
    op.create_index('ix_offers_kind_enabled', 'offers', ['kind', 'is_enabled'])


def downgrade():
    op.drop_index('ix_offers_kind_enabled', table_name='offers')
    op.drop_column('offers', 'cta_url')
    op.drop_column('offers', 'cta_label')
    op.drop_column('offers', 'repeat_days')
    op.drop_column('offers', 'audience')
    op.drop_column('offers', 'kind')
    op.rename_table('offers', 'trial_offers')
