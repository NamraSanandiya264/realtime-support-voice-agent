"""Phase 3 tables, pgvector extension, and orders columns.

Revision ID: 0002_phase3_backend_tables
Revises: 0001_baseline_phase2_schema
Create Date: 2026-12-17 16:16:00+00:00
"""

from typing import Sequence, Union

import pgvector.sqlalchemy
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_phase3_backend_tables"
down_revision: Union[str, Sequence[str], None] = "0001_baseline_phase2_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # Extend orders cleanly while preserving existing Phase 2 data
    op.add_column(
        "orders",
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
    )
    op.add_column(
        "orders",
        sa.Column("payment_status", sa.String(length=32), server_default="paid", nullable=False),
    )
    op.add_column(
        "orders",
        sa.Column("payment_method", sa.String(length=64), server_default="upi", nullable=False),
    )
    op.add_column(
        "orders",
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "orders",
        sa.Column("cancellation_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "orders",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.add_column(
        "orders",
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
    )
    op.alter_column(
        "orders",
        "total_amount",
        existing_type=sa.Numeric(),
        type_=sa.Numeric(precision=12, scale=2),
        existing_nullable=False,
    )
    op.create_check_constraint("ck_orders_positive_amount", "orders", "total_amount > 0")
    op.create_check_constraint(
        "ck_orders_valid_payment_status",
        "orders",
        "payment_status IN ('pending', 'paid', 'failed', 'refunded', 'partially_refunded', 'cod_pending', 'cod_paid')",
    )

    op.create_table(
        "returns",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("return_reference", sa.String(length=32), nullable=False, unique=True),
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "order_id",
            sa.String(length=32),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("pickup_reference", sa.String(length=64), nullable=True),
        sa.Column("pickup_scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("picked_up_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("inspection_status", sa.String(length=32), nullable=True),
        sa.Column("inspection_notes", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False, unique=True),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('REQUESTED', 'PICKUP_SCHEDULED', 'PICKED_UP', 'RECEIVED', "
            "'INSPECTED', 'APPROVED', 'REFUND_INITIATED', 'COMPLETED', 'REJECTED', "
            "'CANCELLED', 'PICKUP_FAILED', 'MANUAL_REVIEW')",
            name="ck_returns_valid_status",
        ),
    )
    op.create_index("ix_returns_return_reference", "returns", ["return_reference"])
    op.create_index("ix_returns_customer_id", "returns", ["customer_id"])
    op.create_index("ix_returns_order_id", "returns", ["order_id"])
    op.create_index("ix_returns_status", "returns", ["status"])
    op.create_index(
        "uq_returns_one_active_per_order",
        "returns",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('COMPLETED', 'REJECTED', 'CANCELLED')"),
    )

    op.create_table(
        "refunds",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("refund_reference", sa.String(length=32), nullable=False, unique=True),
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "order_id",
            sa.String(length=32),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "return_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("returns.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("payment_reference", sa.String(length=64), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False, unique=True),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expected_completion_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0", name="ck_refunds_positive_amount"),
        sa.CheckConstraint(
            "status IN ('REQUESTED', 'APPROVED', 'PROCESSING', 'COMPLETED', "
            "'PENDING_REVIEW', 'REJECTED', 'FAILED', 'CANCELLED')",
            name="ck_refunds_valid_status",
        ),
    )
    op.create_index("ix_refunds_refund_reference", "refunds", ["refund_reference"])
    op.create_index("ix_refunds_customer_id", "refunds", ["customer_id"])
    op.create_index("ix_refunds_order_id", "refunds", ["order_id"])
    op.create_index("ix_refunds_return_id", "refunds", ["return_id"])
    op.create_index("ix_refunds_status", "refunds", ["status"])
    op.create_index(
        "uq_refunds_one_active_per_order",
        "refunds",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('REQUESTED', 'APPROVED', 'PROCESSING', 'PENDING_REVIEW')"),
    )

    op.create_table(
        "policy_documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("policy_key", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column("source_path", sa.String(length=512), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("policy_key", "version", name="uq_policy_documents_key_version"),
    )
    op.create_index("ix_policy_documents_policy_key", "policy_documents", ["policy_key"])
    op.create_index("ix_policy_documents_category", "policy_documents", ["category"])
    op.create_index("ix_policy_documents_is_active", "policy_documents", ["is_active"])

    op.create_table(
        "policy_chunks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("policy_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("heading", sa.String(length=255), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", pgvector.sqlalchemy.Vector(dim=384), nullable=False),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("document_id", "chunk_index", name="uq_policy_chunks_doc_idx"),
    )
    op.create_index("ix_policy_chunks_document_id", "policy_chunks", ["document_id"])
    op.create_index(
        "ix_policy_chunks_embedding_hnsw",
        "policy_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )

    op.create_table(
        "handoff_tickets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("ticket_reference", sa.String(length=32), nullable=False, unique=True),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "order_id",
            sa.String(length=32),
            sa.ForeignKey("orders.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column(
            "attempted_actions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("priority", sa.String(length=16), server_default="normal", nullable=False),
        sa.Column("status", sa.String(length=32), server_default="OPEN", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "priority IN ('low', 'normal', 'high', 'urgent')",
            name="ck_handoff_tickets_valid_priority",
        ),
        sa.CheckConstraint(
            "status IN ('OPEN', 'ASSIGNED', 'RESOLVED', 'CLOSED')",
            name="ck_handoff_tickets_valid_status",
        ),
    )
    op.create_index("ix_handoff_tickets_ticket_reference", "handoff_tickets", ["ticket_reference"])
    op.create_index("ix_handoff_tickets_session_id", "handoff_tickets", ["session_id"])
    op.create_index("ix_handoff_tickets_customer_id", "handoff_tickets", ["customer_id"])
    op.create_index("ix_handoff_tickets_order_id", "handoff_tickets", ["order_id"])
    op.create_index("ix_handoff_tickets_status", "handoff_tickets", ["status"])

    op.create_table(
        "audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("previous_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("new_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("policy_version", sa.String(length=32), nullable=True),
        sa.Column(
            "timestamp",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_audit_logs_session_id", "audit_logs", ["session_id"])
    op.create_index("ix_audit_logs_customer_id", "audit_logs", ["customer_id"])
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"])
    op.create_index("ix_audit_logs_resource_type", "audit_logs", ["resource_type"])
    op.create_index("ix_audit_logs_resource_id", "audit_logs", ["resource_id"])
    op.create_index("ix_audit_logs_timestamp", "audit_logs", ["timestamp"])


def downgrade() -> None:
    op.drop_table("audit_logs")
    op.drop_table("handoff_tickets")
    op.drop_table("policy_chunks")
    op.drop_table("policy_documents")
    op.drop_table("refunds")
    op.drop_table("returns")

    op.drop_constraint("ck_orders_valid_payment_status", "orders", type_="check")
    op.drop_constraint("ck_orders_positive_amount", "orders", type_="check")
    op.alter_column(
        "orders",
        "total_amount",
        existing_type=sa.Numeric(precision=12, scale=2),
        type_=sa.Numeric(),
        existing_nullable=False,
    )
    op.drop_column("orders", "version")
    op.drop_column("orders", "updated_at")
    op.drop_column("orders", "cancellation_reason")
    op.drop_column("orders", "cancelled_at")
    op.drop_column("orders", "payment_method")
    op.drop_column("orders", "payment_status")
    op.drop_column("orders", "currency")
