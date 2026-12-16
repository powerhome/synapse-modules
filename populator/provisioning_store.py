"""Storage for connect.provisioning_state: what was applied to each user."""

import hashlib
import json
from dataclasses import dataclass

from synapse.storage.database import DatabasePool, LoggingTransaction
from synapse.types import JsonDict

TABLE = "connect.provisioning_state"
SYNC_VERSION_TABLE = "connect.provisioning_sync_version"

# Keeps the newest version whichever order two syncs are recorded in.
SAVE_SYNC_VERSION_SQL = """
    INSERT INTO connect.provisioning_sync_version (id, version, updated_ms)
    VALUES (1, ?, ?)
    ON CONFLICT (id) DO UPDATE
        SET version = GREATEST(connect.provisioning_sync_version.version,
                               EXCLUDED.version),
            updated_ms = EXCLUDED.updated_ms
"""


def payload_hash(user: JsonDict) -> str:
    """A stable hash of a user payload, to tell whether it changed.

    Args:
        user (JsonDict): A SCIM user from CPG.

    Returns:
        str: The SHA-256 of the payload, independent of key order.
    """
    canonical = json.dumps(user, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class Applied:
    """The last payload applied to one user.

    In memory the version is also raised when the same payload is seen again
    at a newer version, so older data arriving later is still ignored.

    Attributes:
        version: The version CPG stamped on the payload.
        payload_hash: The payload's hash.
        active: The payload's ``active`` flag.
        connect_access: The payload's ``connect_access`` flag.
    """

    version: int
    payload_hash: str
    active: bool
    connect_access: bool

    @property
    def restricts(self) -> bool:
        return not self.active or not self.connect_access


class ProvisioningStore:
    """Reads and writes connect.provisioning_state.

    Read once when the queue starts and written once per applied user, plus
    one row per full sync (its version), so a full sync that changes nothing
    costs a single write.
    """

    def __init__(self, db_pool: DatabasePool):
        self.db_pool = db_pool

    async def load_all(self) -> dict[str, Applied]:
        """What was applied to every user, as the queue should see it.

        A payload that changes nothing raises a user's version only in the
        queue's memory. Every user in the table was covered by the newest full
        sync or changed after it, so no version is reported below that sync's:
        an older payload arriving after a restart is still stale.

        Returns:
            dict[str, Applied]: The applied state, by SCIM id.
        """
        sync_version = await self.db_pool.simple_select_one_onecol(
            table=SYNC_VERSION_TABLE,
            keyvalues={"id": 1},
            retcol="version",
            allow_none=True,
            desc="provisioning_sync_version_load",
        )
        floor = int(sync_version or 0)
        rows = await self.db_pool.simple_select_list(
            table=TABLE,
            keyvalues=None,
            retcols=(
                "external_id",
                "version",
                "payload_hash",
                "active",
                "connect_access",
            ),
            desc="provisioning_state_load_all",
        )
        return {
            external_id: Applied(
                version=max(int(version), floor),
                payload_hash=hashed,
                active=bool(active),
                connect_access=bool(connect_access),
            )
            for external_id, version, hashed, active, connect_access in rows
        }

    async def save(self, external_id: str, applied: Applied, now_ms: int) -> None:
        """Records what was just applied to a user.

        Args:
            external_id (str): The user's SCIM id.
            applied (Applied): What was applied.
            now_ms (int): The current time.
        """
        await self.db_pool.simple_upsert(
            table=TABLE,
            keyvalues={"external_id": external_id},
            values={
                "version": applied.version,
                "payload_hash": applied.payload_hash,
                "active": applied.active,
                "connect_access": applied.connect_access,
                "updated_ms": now_ms,
            },
            desc="provisioning_state_save",
        )

    async def save_sync_version(self, version: int, now_ms: int) -> None:
        """Records the version of a full sync that was just received.

        Args:
            version (int): The full sync's version.
            now_ms (int): The current time.
        """
        # Not db_pool.execute: that fetches rows, and this statement has none.
        def save(txn: LoggingTransaction) -> None:
            txn.execute(SAVE_SYNC_VERSION_SQL, (version, now_ms))

        await self.db_pool.runInteraction("provisioning_sync_version_save", save)
