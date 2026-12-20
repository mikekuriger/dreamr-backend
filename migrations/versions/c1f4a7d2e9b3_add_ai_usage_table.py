"""add ai_usage table (token counts and cost per OpenAI call)

Revision ID: c1f4a7d2e9b3
Revises: b7d4e9a1c2f6
Create Date: 2026-12-19

Mirrors ai_costs.define_table().
"""
from alembic import op
import sqlalchemy as sa


revision = 'c1f4a7d2e9b3'
down_revision = 'b7d4e9a1c2f6'
branch_labels = None
depends_on = None


def upgrade():
    def count(name):
        return sa.Column(name, sa.Integer(), nullable=False, server_default='0')

    op.create_table(
        'ai_usage',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('purpose', sa.String(length=32), nullable=False),
        sa.Column('model', sa.String(length=128), nullable=False),
        sa.Column('reasoning_effort', sa.String(length=16), nullable=True),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('dream_id', sa.Integer(), nullable=True),
        count('input_tokens'),
        count('cached_tokens'),
        count('cache_write_tokens'),
        count('image_input_tokens'),
        count('output_tokens'),
        count('reasoning_tokens'),
        sa.Column('cost_usd', sa.Float(precision=53), nullable=True),
    )
    op.create_index('ix_ai_usage_created', 'ai_usage', ['created_at'])
    op.create_index('ix_ai_usage_dream', 'ai_usage', ['dream_id'])


def downgrade():
    op.drop_index('ix_ai_usage_dream', table_name='ai_usage')
    op.drop_index('ix_ai_usage_created', table_name='ai_usage')
    op.drop_table('ai_usage')
