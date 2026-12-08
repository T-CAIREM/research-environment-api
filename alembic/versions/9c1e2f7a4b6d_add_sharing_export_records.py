"""add sharing_export_records

One row per model-file export request (allowed, reissued or refused); also the
source of the export limits.

Revision ID: 9c1e2f7a4b6d
Revises: f70b6b5a89ae
Create Date: 2026-12-08 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "9c1e2f7a4b6d"
down_revision = "f70b6b5a89ae"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sharing_export_records",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("user_email", sa.String(), nullable=False),
        sa.Column("caller", sa.String(), nullable=True),
        sa.Column("bucket_name", sa.String(), nullable=False),
        sa.Column("object_name", sa.String(), nullable=False),
        sa.Column("object_generation", sa.BigInteger(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("crc32c", sa.String(), nullable=True),
        sa.Column("md5_hash", sa.String(), nullable=True),
        sa.Column("content_type", sa.String(), nullable=True),
        sa.Column("extension", sa.String(), nullable=True),
        sa.Column("format", sa.String(), nullable=True),
        sa.Column("user_role", sa.String(), nullable=True),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("detail", sa.String(), nullable=True),
        sa.Column("content_check", sa.String(), nullable=True),
        sa.Column("export_bucket", sa.String(), nullable=True),
        sa.Column("export_object", sa.String(), nullable=True),
        sa.Column("export_generation", sa.BigInteger(), nullable=True),
        sa.Column("link_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_sharing_export_records_user_email",
        "sharing_export_records",
        ["user_email"],
    )
    op.create_index(
        "ix_sharing_export_records_created_at",
        "sharing_export_records",
        ["created_at"],
    )


def downgrade():
    op.drop_index(
        "ix_sharing_export_records_created_at", table_name="sharing_export_records"
    )
    op.drop_index(
        "ix_sharing_export_records_user_email", table_name="sharing_export_records"
    )
    op.drop_table("sharing_export_records")
