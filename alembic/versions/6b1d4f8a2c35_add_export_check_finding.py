"""add export check finding

What the content checks did with the file, on sharing_export_records: the
mode they ran in (check_mode), their outcome as a stable code
(check_finding) and what they said about it (check_detail). New nullable
columns only: an older pod ignores them, and the columns stay empty until a
pod that writes them runs. Reversible (the columns are dropped).

Revision ID: 6b1d4f8a2c35
Revises: 4d2b8e1c7a90
Create Date: 2026-12-09 04:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "6b1d4f8a2c35"
down_revision = "4d2b8e1c7a90"
branch_labels = None
depends_on = None

COLUMNS = (
    ("check_mode", sa.String()),
    ("check_finding", sa.String()),
    ("check_detail", sa.String()),
)


def upgrade():
    for name, column_type in COLUMNS:
        op.add_column(
            "sharing_export_records", sa.Column(name, column_type, nullable=True)
        )


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column("sharing_export_records", name)
