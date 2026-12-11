"""add AI monitoring tables (call log, alert state, model watch)

Revision ID: b7d4e9a1c2f6
Revises: a8c2e7f1d3b9
Create Date: 2026-12-10

Mirrors ai_monitor.define_tables(). Seeds gpt-4o's retirement date so the
countdown works from day one if that model is still in use.
"""
from datetime import date, datetime

from alembic import op
import sqlalchemy as sa


revision = 'b7d4e9a1c2f6'
down_revision = 'a8c2e7f1d3b9'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ai_call_log',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('use', sa.String(length=32), nullable=False),
        sa.Column('model', sa.String(length=128), nullable=False),
        sa.Column('ok', sa.Boolean(), nullable=False),
        sa.Column('latency_ms', sa.Integer(), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('error_type', sa.String(length=32), nullable=True),
        sa.Column('error_code', sa.String(length=64), nullable=True),
        sa.Column('error_message', sa.String(length=500), nullable=True),
    )
    op.create_index('ix_ai_call_log_model_created', 'ai_call_log', ['model', 'created_at'])
    op.create_index('ix_ai_call_log_created', 'ai_call_log', ['created_at'])

    op.create_table(
        'ai_alert_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('key', sa.String(length=160), nullable=False),
        sa.Column('open_key', sa.String(length=160), nullable=True),
        sa.Column('opened_at', sa.DateTime(), nullable=False),
        sa.Column('last_sent_at', sa.DateTime(), nullable=False),
        sa.Column('sent_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
        sa.Column('detail', sa.String(length=500), nullable=True),
        sa.UniqueConstraint('open_key'),
    )
    op.create_index('ix_ai_alert_state_key', 'ai_alert_state', ['key'])

    watch = op.create_table(
        'ai_model_watch',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('model_id', sa.String(length=128), nullable=False),
        sa.Column('first_seen_at', sa.DateTime(), nullable=False),
        sa.Column('retires_on', sa.Date(), nullable=True),
        sa.Column('source', sa.String(length=16), nullable=False, server_default='listed'),
        sa.Column('notes', sa.String(length=500), nullable=True),
        sa.Column('acknowledged', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('deprecation_listed', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('last_milestone_sent', sa.Integer(), nullable=True),
        sa.UniqueConstraint('model_id'),
    )
    op.bulk_insert(watch, [{
        'model_id': 'gpt-4o',
        'first_seen_at': datetime.utcnow(),
        'retires_on': date(2027, 1, 14),
        'source': 'seed',
        'acknowledged': True,
        'deprecation_listed': False,
    }])


def downgrade():
    op.drop_table('ai_model_watch')
    op.drop_index('ix_ai_alert_state_key', table_name='ai_alert_state')
    op.drop_table('ai_alert_state')
    op.drop_index('ix_ai_call_log_created', table_name='ai_call_log')
    op.drop_index('ix_ai_call_log_model_created', table_name='ai_call_log')
    op.drop_table('ai_call_log')
