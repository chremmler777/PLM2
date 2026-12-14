"""166: a LOP line is blocking or not blocking.

Blocking = the open point holds the next status step (of the project or a
tool). The Project Manager (or an admin) sets it; a new line is not
blocking. Pinned PDB topics show what PDB says (placeholder / committed to
a date / blocking); the column keeps the value seen at pin time.

Revision 165 is taken by the equipment rework (sandbox/next, not on prod);
this one follows 164 directly, so the two need a merge revision when the
equipment rework goes to prod.

Revision ID: 166
Revises: 164
"""
import sqlalchemy as sa
from alembic import op

revision = "166"
down_revision = "164"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("lop_lines", sa.Column("blocking", sa.Boolean(), nullable=False,
                                         server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("lop_lines", "blocking")
