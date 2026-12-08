"""add export release review

Review columns on sharing_export_records (requests held for staff release),
the requester's identity key (user_key, indexed: every per-user lookup) and
the time a record entered its state (state_changed_at), and
sharing_export_actions (staff actions, links issued after release,
expiries).

Revision ID: 4d2b8e1c7a90
Revises: 9c1e2f7a4b6d
Create Date: 2026-12-08 20:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "4d2b8e1c7a90"
down_revision = "9c1e2f7a4b6d"
branch_labels = None
depends_on = None

COLUMNS = (
    ("project_number", sa.String()),
    ("check_summary", sa.String()),
    ("hold_expires_at", sa.DateTime(timezone=True)),
    ("reviewed_at", sa.DateTime(timezone=True)),
    ("reviewed_by", sa.String()),
    ("deny_reason", sa.String()),
    ("review_note", sa.String()),
    ("deny_note", sa.String()),
    ("user_key", sa.String()),
    ("state_changed_at", sa.DateTime(timezone=True)),
)


def upgrade():
    for name, column_type in COLUMNS:
        op.add_column(
            "sharing_export_records", sa.Column(name, column_type, nullable=True)
        )
    op.create_index(
        "ix_sharing_export_records_decision",
        "sharing_export_records",
        ["decision"],
    )
    op.create_index(
        "ix_sharing_export_records_user_key",
        "sharing_export_records",
        ["user_key"],
    )
    op.create_table(
        "sharing_export_actions",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("export_id", sa.UUID(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("deny_reason", sa.String(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
    )
    op.create_index(
        "ix_sharing_export_actions_export_id",
        "sharing_export_actions",
        ["export_id"],
    )


def downgrade():
    op.drop_index(
        "ix_sharing_export_actions_export_id", table_name="sharing_export_actions"
    )
    op.drop_table("sharing_export_actions")
    op.drop_index(
        "ix_sharing_export_records_user_key", table_name="sharing_export_records"
    )
    op.drop_index(
        "ix_sharing_export_records_decision", table_name="sharing_export_records"
    )
    for name, _ in reversed(COLUMNS):
        op.drop_column("sharing_export_records", name)
