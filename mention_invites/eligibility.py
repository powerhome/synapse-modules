"""Decides whether people can be added to a room, before any of them is."""

from typing import Collection

from synapse.module_api import ModuleApi

from ..audiences.errors import CannotAddError
from ..helpers.user import UserHelpers


class Eligibility:
    """Rules out people whose account couldn't join a room."""

    def __init__(self, api: ModuleApi):
        self.api = api
        self.store = api._hs.get_datastores().main

    async def verify(self, user_ids: Collection[str]) -> None:
        """Check that every one of these accounts can join a room.

        Args:
            user_ids: The users a message is about to add.

        Raises:
            CannotAddError: If any is remote, unknown, deactivated, locked or suspended.
        """
        usable = await self._usable(user_ids)
        unusable = [user_id for user_id in user_ids if user_id not in usable]
        if unusable:
            raise CannotAddError(f"accounts that can't join: {unusable}")

    async def _usable(self, user_ids: Collection[str]) -> set[str]:
        db_pool = self.store.db_pool
        rows = await db_pool.simple_select_many_batch(
            table="users",
            column="name",
            iterable=[user_id for user_id in user_ids if self.api.is_mine(user_id)],
            retcols=("name", "locked", "suspended"),
            desc="mention_invites_usable_accounts",
        )
        usable = {name for name, locked, suspended in rows if not (locked or suspended)}
        return usable - await UserHelpers.get_deactivated_among(db_pool, usable)
