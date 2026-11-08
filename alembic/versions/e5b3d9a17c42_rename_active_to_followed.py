"""rename active to followed, drop inactive_date

Revision ID: e5b3d9a17c42
Revises: a1c4f7e28b90
Create Date: 2026-11-07 10:00:00.000000

"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "e5b3d9a17c42"
down_revision = "a1c4f7e28b90"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("reddit_object") as batch_op:
        batch_op.alter_column("active", new_column_name="followed")
        batch_op.drop_column("inactive_date")
    # Subreddit rows kept the old default True; they are never followed.
    op.execute("UPDATE reddit_object SET followed = 0 WHERE object_type = 'SUBREDDIT'")


def downgrade():
    with op.batch_alter_table("reddit_object") as batch_op:
        batch_op.alter_column("followed", new_column_name="active")
        batch_op.add_column(sa.Column("inactive_date", sa.DateTime(), nullable=True))
    op.execute("UPDATE reddit_object SET active = 1 WHERE object_type = 'SUBREDDIT'")
