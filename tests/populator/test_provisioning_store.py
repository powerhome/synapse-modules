"""Tests for reading and writing connect.provisioning_state."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from connect.populator.provisioning_store import (
    SAVE_SYNC_VERSION_SQL,
    Applied,
    ProvisioningStore,
)


class ProvisioningStoreTestSuite(unittest.IsolatedAsyncioTestCase):
    def build(self, rows, sync_version) -> ProvisioningStore:
        db_pool = MagicMock()
        db_pool.simple_select_list = AsyncMock(return_value=rows)
        db_pool.simple_select_one_onecol = AsyncMock(return_value=sync_version)
        return ProvisioningStore(db_pool)

    async def test_loads_what_was_applied_by_scim_id(self):
        store = self.build([("a", 30, "hash-a", True, False)], sync_version=None)

        self.assertEqual(
            await store.load_all(),
            {
                "a": Applied(
                    version=30, payload_hash="hash-a", active=True, connect_access=False
                )
            },
        )

    async def test_no_version_is_loaded_below_the_last_full_sync(self):
        rows = [
            ("old", 10, "hash-old", True, True),
            ("new", 30, "hash-new", True, True),
        ]
        store = self.build(rows, sync_version=20)

        loaded = await store.load_all()

        self.assertEqual(loaded["old"].version, 20)
        self.assertEqual(loaded["new"].version, 30)

    async def test_records_a_full_sync_version_keeping_the_newest(self):
        store = self.build([], sync_version=None)
        txn = MagicMock()

        async def run_interaction(desc, func):
            return func(txn)

        store.db_pool.runInteraction = run_interaction

        await store.save_sync_version(20, 1_000)

        txn.execute.assert_called_once_with(SAVE_SYNC_VERSION_SQL, (20, 1_000))
        # The statement returns no rows; fetching them is an error in Postgres.
        txn.fetchall.assert_not_called()
        self.assertIn("GREATEST", SAVE_SYNC_VERSION_SQL)
