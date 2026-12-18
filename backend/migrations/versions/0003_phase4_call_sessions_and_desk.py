"""Phase 4 call_sessions table and handoff_tickets desk columns.

Revision ID: 0003_phase4_call_sessions_and_desk
Revises: 0002_phase3_backend_tables
Create Date: 2026-12-18 13:55:00+00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_phase4_calls_and_desk"
down_revision: Union[str, Sequence[str], None] = "0002_phase3_backend_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "call_sessions",
        sa.Column("id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=32), server_default="active", nullable=False),
        sa.Column("otp_status", sa.String(length=32), server_default="not_started", nullable=False),
        sa.Column(
            "last_node",
            sa.String(length=64),
            server_default="greet_and_identify",
            nullable=False,
        ),
        sa.Column("caller_reason", sa.Text(), nullable=True),
        sa.Column(
            "transcript",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "outcome IN ('active', 'resolved', 'escalated_to_human', 'dropped')",
            name="ck_call_sessions_valid_outcome",
        ),
        sa.CheckConstraint(
            "otp_status IN ('not_started', 'pending', 'verified', 'failed_lockout', 'account_locked')",
            name="ck_call_sessions_valid_otp_status",
        ),
    )
    op.create_index("ix_call_sessions_customer_id", "call_sessions", ["customer_id"])
    op.create_index("ix_call_sessions_outcome", "call_sessions", ["outcome"])

    op.add_column(
        "handoff_tickets",
        sa.Column(
            "call_session_id",
            sa.String(length=128),
            sa.ForeignKey("call_sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "handoff_tickets",
        sa.Column("customer_name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "handoff_tickets",
        sa.Column("masked_phone", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "handoff_tickets",
        sa.Column("otp_status", sa.String(length=32), server_default="not_started", nullable=False),
    )
    op.add_column(
        "handoff_tickets",
        sa.Column(
            "summary_bullets",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "handoff_tickets",
        sa.Column(
            "transcript_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_index(
        "uq_handoff_tickets_call_session_id",
        "handoff_tickets",
        ["call_session_id"],
        unique=True,
        postgresql_where=sa.text("call_session_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_handoff_tickets_call_session_id", table_name="handoff_tickets")
    op.drop_column("handoff_tickets", "transcript_snapshot")
    op.drop_column("handoff_tickets", "summary_bullets")
    op.drop_column("handoff_tickets", "otp_status")
    op.drop_column("handoff_tickets", "masked_phone")
    op.drop_column("handoff_tickets", "customer_name")
    op.drop_column("handoff_tickets", "call_session_id")
    op.drop_index("ix_call_sessions_outcome", table_name="call_sessions")
    op.drop_index("ix_call_sessions_customer_id", table_name="call_sessions")
    op.drop_table("call_sessions")
