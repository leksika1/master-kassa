"""Initial core schema"""

from alembic import op
import sqlalchemy as sa

revision = '20261205_core'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'audit_log',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=True),
        sa.Column('tool', sa.String(length=40), nullable=False),
        sa.Column('allowed', sa.Boolean(), nullable=False),
        sa.Column('reason', sa.String(length=80), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_audit_log_work_order_id'), 'audit_log', ['work_order_id'], unique=False)
    op.create_table(
        'businesses',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('key', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('codifier_file', sa.String(length=500), nullable=False),
        sa.Column('tax_system_code', sa.Integer(), nullable=False),
        sa.Column('default_limit', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('owner_tg_ids', sa.JSON(), nullable=False),
        sa.Column('master_tg_ids', sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key'),
    )
    op.create_table(
        'clients',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('business_id', sa.Integer(), nullable=False),
        sa.Column('tg_id', sa.BigInteger(), nullable=True),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('phone', sa.String(length=20), nullable=True),
        sa.Column('email', sa.String(length=254), nullable=True),
        sa.ForeignKeyConstraint(['business_id'], ['businesses.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_clients_business_id'), 'clients', ['business_id'], unique=False)
    op.create_index(op.f('ix_clients_tg_id'), 'clients', ['tg_id'], unique=False)
    op.create_table(
        'assets',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('description', sa.String(length=500), nullable=False),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'saved_payment_methods',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('payment_method_id', sa.String(length=128), nullable=False),
        sa.Column('last4', sa.String(length=4), nullable=True),
        sa.Column('title', sa.String(length=128), nullable=True),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('client_id'),
    )
    op.create_table(
        'work_orders',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('business_id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('asset_id', sa.Integer(), nullable=False),
        sa.Column('master_tg_id', sa.BigInteger(), nullable=False),
        sa.Column('order_token', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('tax_system_code', sa.Integer(), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('draft_has_unmatched', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('diagnostics_done_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('done_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('voice_received_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('voice_link_logged_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['asset_id'], ['assets.id']),
        sa.ForeignKeyConstraint(['business_id'], ['businesses.id']),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('order_token'),
    )
    op.create_index(op.f('ix_work_orders_business_id'), 'work_orders', ['business_id'], unique=False)
    op.create_index(op.f('ix_work_orders_master_tg_id'), 'work_orders', ['master_tg_id'], unique=False)
    op.create_table(
        'approvals',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('type', sa.String(length=32), nullable=False),
        sa.Column('purpose', sa.String(length=16), nullable=False),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('actor_tg_id', sa.BigInteger(), nullable=False),
        sa.Column('tg_message_id', sa.BigInteger(), nullable=False),
        sa.Column('event_key', sa.String(length=100), nullable=False),
        sa.Column('raw_text', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('valid_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('details', sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('work_order_id', 'type', 'event_key'),
    )
    op.create_index(op.f('ix_approvals_work_order_id'), 'approvals', ['work_order_id'], unique=False)
    op.create_table(
        'notifications',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('key', sa.String(length=140), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('recipient', sa.BigInteger(), nullable=False),
        sa.Column('kind', sa.String(length=32), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('delivered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key'),
    )
    op.create_index(op.f('ix_notifications_delivered_at'), 'notifications', ['delivered_at'], unique=False)
    op.create_table(
        'client_limits',
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('consent_id', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('unlimited', sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(['consent_id'], ['approvals.id']),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id']),
        sa.PrimaryKeyConstraint('work_order_id'),
        sa.UniqueConstraint('consent_id'),
    )
    op.create_table(
        'estimate_lines',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('approval_id', sa.Integer(), nullable=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(length=32), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('quantity', sa.Numeric(precision=8, scale=3), nullable=False),
        sa.Column('unit', sa.String(length=16), nullable=False),
        sa.Column('unit_price', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('total', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('vat_code', sa.Integer(), nullable=False),
        sa.Column('payment_subject', sa.String(length=16), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(['approval_id'], ['approvals.id']),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_estimate_lines_work_order_id'), 'estimate_lines', ['work_order_id'], unique=False)
    op.create_table(
        'payment_ops',
        sa.Column('payment_id', sa.String(length=128), nullable=True),
        sa.Column('invoice_id', sa.String(length=128), nullable=True),
        sa.Column('master_approval_id', sa.Integer(), nullable=False),
        sa.Column('limit_consent_id', sa.Integer(), nullable=True),
        sa.Column('mode', sa.String(length=16), nullable=False),
        sa.Column('reconciled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('reminded_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('purpose', sa.String(length=16), nullable=False),
        sa.Column('approval_id', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('idempotency_key', sa.String(length=36), nullable=False),
        sa.Column('receipt_status', sa.String(length=24), nullable=True),
        sa.Column('receipt', sa.JSON(), nullable=False),
        sa.Column('result', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['approval_id'], ['approvals.id']),
        sa.ForeignKeyConstraint(['limit_consent_id'], ['approvals.id']),
        sa.ForeignKeyConstraint(['master_approval_id'], ['approvals.id']),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('idempotency_key'),
        sa.UniqueConstraint('invoice_id'),
        sa.UniqueConstraint('payment_id'),
        sa.UniqueConstraint('work_order_id', 'purpose', 'approval_id'),
    )
    op.create_index(op.f('ix_payment_ops_status'), 'payment_ops', ['status'], unique=False)
    op.create_index(op.f('ix_payment_ops_work_order_id'), 'payment_ops', ['work_order_id'], unique=False)
    op.create_table(
        'refund_ops',
        sa.Column('payment_op_id', sa.Integer(), nullable=False),
        sa.Column('refund_id', sa.String(length=128), nullable=True),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('purpose', sa.String(length=16), nullable=False),
        sa.Column('approval_id', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('idempotency_key', sa.String(length=36), nullable=False),
        sa.Column('receipt_status', sa.String(length=24), nullable=True),
        sa.Column('receipt', sa.JSON(), nullable=False),
        sa.Column('result', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['approval_id'], ['approvals.id']),
        sa.ForeignKeyConstraint(['payment_op_id'], ['payment_ops.id']),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('idempotency_key'),
        sa.UniqueConstraint('refund_id'),
        sa.UniqueConstraint('work_order_id', 'purpose', 'approval_id'),
    )
    op.create_index(op.f('ix_refund_ops_payment_op_id'), 'refund_ops', ['payment_op_id'], unique=False)
    op.create_index(op.f('ix_refund_ops_status'), 'refund_ops', ['status'], unique=False)
    op.create_index(op.f('ix_refund_ops_work_order_id'), 'refund_ops', ['work_order_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_refund_ops_work_order_id'), table_name='refund_ops')
    op.drop_index(op.f('ix_refund_ops_status'), table_name='refund_ops')
    op.drop_index(op.f('ix_refund_ops_payment_op_id'), table_name='refund_ops')
    op.drop_table('refund_ops')
    op.drop_index(op.f('ix_payment_ops_work_order_id'), table_name='payment_ops')
    op.drop_index(op.f('ix_payment_ops_status'), table_name='payment_ops')
    op.drop_table('payment_ops')
    op.drop_index(op.f('ix_estimate_lines_work_order_id'), table_name='estimate_lines')
    op.drop_table('estimate_lines')
    op.drop_table('client_limits')
    op.drop_index(op.f('ix_notifications_delivered_at'), table_name='notifications')
    op.drop_table('notifications')
    op.drop_index(op.f('ix_approvals_work_order_id'), table_name='approvals')
    op.drop_table('approvals')
    op.drop_index(op.f('ix_work_orders_master_tg_id'), table_name='work_orders')
    op.drop_index(op.f('ix_work_orders_business_id'), table_name='work_orders')
    op.drop_table('work_orders')
    op.drop_table('saved_payment_methods')
    op.drop_table('assets')
    op.drop_index(op.f('ix_clients_tg_id'), table_name='clients')
    op.drop_index(op.f('ix_clients_business_id'), table_name='clients')
    op.drop_table('clients')
    op.drop_table('businesses')
    op.drop_index(op.f('ix_audit_log_work_order_id'), table_name='audit_log')
    op.drop_table('audit_log')
