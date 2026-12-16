"""seed provisioning state and record the full sync version

Two things the provisioning queue needs to know that connect.provisioning_state
alone does not tell it.

Which accounts were live before the queue first ran. The bulk guard holds a
full sync that newly deactivates or suspends too many users, and "newly" is
judged against this table. Empty, it would let the first full sync after the
deploy restrict any number of accounts. Every active profile is seeded with
version 0 and an empty hash: the first sync still applies each of them (no
real payload has that hash or a version that low), but against a baseline.

The newest full sync version received. A payload that changes nothing only
raises the user's version in memory, so after a restart the table alone would
accept an older payload that arrives late. The queue records each full sync's
version here (one row, one write per sync) and never trusts a row's version
below it.

Revision ID: b9d2f4a6c1e8
Revises: a7c3e9d2f1b4
Create Date: 2026-12-07 18:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b9d2f4a6c1e8"
down_revision: Union[str, None] = "a7c3e9d2f1b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "provisioning_sync_version",
        # Always 1: the table holds a single row.
        sa.Column("id", sa.SmallInteger, primary_key=True),
        # The newest full sync version received.
        sa.Column("version", sa.BigInteger, nullable=False),
        sa.Column("updated_ms", sa.BigInteger, nullable=False),
        sa.CheckConstraint("id = 1", name="provisioning_sync_version_single_row"),
        schema="connect",
    )

    # connect.access_revocations holds mxids, connect.profiles localparts. An
    # account the populator locked is seeded as having no access.
    op.execute(
        """
        INSERT INTO connect.provisioning_state
            (external_id, version, payload_hash, active, connect_access, updated_ms)
        SELECT DISTINCT ON (p.data->>'id')
            p.data->>'id',
            0,
            '',
            TRUE,
            NOT EXISTS (
                SELECT 1
                FROM connect.access_revocations r
                WHERE split_part(r.user_id, ':', 1) = '@' || p.user_id
            ),
            (EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::bigint
        FROM connect.profiles p
        WHERE p.active AND p.data->>'id' IS NOT NULL
        ORDER BY p.data->>'id', p.user_id
        ON CONFLICT (external_id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM connect.provisioning_state WHERE version = 0 AND payload_hash = ''"
    )
    op.drop_table("provisioning_sync_version", schema="connect")
