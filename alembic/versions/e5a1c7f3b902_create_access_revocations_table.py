"""create access revocations table

One row per user whose Connect access the populator has revoked (for example a
NitroID suspension). The populator locks the account when it revokes access and
only ever unlocks accounts listed here, so a lock set for any other reason is
never cleared by provisioning. Only the main process writes it.

Revision ID: e5a1c7f3b902
Revises: d2b7e61f9a30
Create Date: 2026-11-23 16:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5a1c7f3b902"
down_revision: Union[str, None] = "d2b7e61f9a30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "access_revocations",
        sa.Column("user_id", sa.Text, primary_key=True),
        sa.Column("revoked_ms", sa.BigInteger, nullable=False),
        schema="connect",
    )


def downgrade() -> None:
    op.drop_table("access_revocations", schema="connect")
