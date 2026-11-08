"""replace download_enabled with download_state

Revision ID: c7d2a4e91f36
Revises: e5b3d9a17c42
Create Date: 2026-11-07 12:00:00.000000

"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "c7d2a4e91f36"
down_revision = "e5b3d9a17c42"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("reddit_object") as batch_op:
        batch_op.add_column(
            sa.Column(
                "download_state",
                sa.Enum(
                    "ACTIVE",
                    "MANUAL_ONLY",
                    "DISABLED",
                    "INVALID",
                    name="userdownloadstate",
                ),
                nullable=True,
            )
        )
    op.execute("UPDATE reddit_object SET download_state = 'ACTIVE'")
    op.execute(
        "UPDATE reddit_object SET download_state = 'DISABLED' "
        "WHERE download_enabled = 0"
    )
    with op.batch_alter_table("reddit_object") as batch_op:
        batch_op.drop_column("download_enabled")


def downgrade():
    with op.batch_alter_table("reddit_object") as batch_op:
        batch_op.add_column(sa.Column("download_enabled", sa.Boolean(), nullable=True))
    op.execute("UPDATE reddit_object SET download_enabled = 1")
    op.execute(
        "UPDATE reddit_object SET download_enabled = 0 "
        "WHERE download_state = 'DISABLED'"
    )
    with op.batch_alter_table("reddit_object") as batch_op:
        batch_op.drop_column("download_state")
