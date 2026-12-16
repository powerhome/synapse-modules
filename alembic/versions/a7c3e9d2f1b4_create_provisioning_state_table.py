"""create provisioning state table

One row per user the populator has applied: the version and a hash of the
payload it applied, and the two flags that payload carried. The populator
compares incoming payloads against it, so an unchanged user costs nothing and
an older payload arriving late is ignored, across restarts too.

It is written only after a user is applied. What is still waiting to be
applied lives in the main process's memory (see connect/populator/queue.py);
the applied document itself is in connect.profiles. Only the main process
writes it.

Revision ID: a7c3e9d2f1b4
Revises: e5a1c7f3b902
Create Date: 2026-12-03 15:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e9d2f1b4"
down_revision: Union[str, None] = "e5a1c7f3b902"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "provisioning_state",
        # The user's SCIM id.
        sa.Column("external_id", sa.Text, primary_key=True),
        # The version CPG stamped on the applied payload.
        sa.Column("version", sa.BigInteger, nullable=False),
        # SHA-256 of the applied payload.
        sa.Column("payload_hash", sa.Text, nullable=False),
        # The flags the applied payload carried.
        sa.Column("active", sa.Boolean, nullable=False),
        sa.Column("connect_access", sa.Boolean, nullable=False),
        sa.Column("updated_ms", sa.BigInteger, nullable=False),
        schema="connect",
    )


def downgrade() -> None:
    op.drop_table("provisioning_state", schema="connect")
