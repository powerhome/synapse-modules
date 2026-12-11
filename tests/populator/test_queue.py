"""Tests for the provisioning queue: queueing entries and the worker."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from connect.populator.provisioning_store import Applied, payload_hash
from connect.populator.queue import (
    ALERT_AFTER_ATTEMPTS,
    RETRY_BASE_MS,
    ProvisioningQueue,
    is_version,
    version_or_now,
)

GRACE_MS = 120_000
RESYNC_MS = 900_000


def scim_user(scim_id: str, **fields) -> dict:
    return {
        "id": scim_id,
        "userName": f"{scim_id}@example.com",
        "displayName": scim_id,
        "active": True,
        "connect_access": True,
        **fields,
    }


class FakeClock:
    def __init__(self):
        self.now_ms = 1_000_000

    def time_msec(self) -> int:
        return self.now_ms


class FakeStore:
    """connect.provisioning_state in memory. It outlives a queue, like the table."""

    def __init__(self):
        self.rows: dict[str, Applied] = {}
        self.sync_version = 0
        self.sync_version_saves = 0
        self.loads = 0
        self.saves = 0

    async def load_all(self) -> dict[str, Applied]:
        self.loads += 1
        loaded = {
            external_id: Applied(**vars(applied))
            for external_id, applied in self.rows.items()
        }
        for applied in loaded.values():
            applied.version = max(applied.version, self.sync_version)
        return loaded

    async def save_sync_version(self, version: int, now_ms: int) -> None:
        self.sync_version_saves += 1
        self.sync_version = max(self.sync_version, version)

    async def save(self, external_id: str, applied: Applied, now_ms: int) -> None:
        self.saves += 1
        self.rows[external_id] = Applied(**vars(applied))


class QueueTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.store = FakeStore()
        self.populator = MagicMock()
        self.populator.apply_user = AsyncMock(return_value=False)
        self.populator.request_room_recheck = AsyncMock()
        self.populator.request_full_sync = AsyncMock()
        self.populator.accounts_missing_from = AsyncMock(return_value=set())
        self.queue = self.new_queue()

        alert_patch = patch("connect.populator.queue.alert")
        self.alert = alert_patch.start()
        self.addCleanup(alert_patch.stop)

    def new_queue(self) -> ProvisioningQueue:
        """A queue over the same table, as after a Synapse restart.

        Returns:
            ProvisioningQueue: A queue with nothing waiting.
        """
        hs = MagicMock()
        hs.get_clock.return_value = self.clock
        return ProvisioningQueue(
            {
                "access_loss_grace_seconds": GRACE_MS // 1000,
                "max_bulk_restrictions_floor": 2,
                "max_bulk_restrictions_fraction": 0.1,
                "full_sync_interval_seconds": RESYNC_MS // 1000,
            },
            hs,
            self.populator,
            self.store,
        )

    def applied_ids(self) -> list[str]:
        return [
            call.args[0]["id"] for call in self.populator.apply_user.await_args_list
        ]

    async def settle(self) -> int:
        """Lets everything due be applied.

        Returns:
            int: How many entries the worker processed.
        """
        return await self.queue.drain()


class PayloadHashTestSuite(unittest.TestCase):
    def test_the_hash_ignores_key_order(self):
        self.assertEqual(
            payload_hash({"id": "a", "active": True}),
            payload_hash({"active": True, "id": "a"}),
        )

    def test_any_changed_field_changes_the_hash(self):
        self.assertNotEqual(
            payload_hash(scim_user("a")), payload_hash(scim_user("a", displayName="B"))
        )


class VersionTestSuite(unittest.TestCase):
    def test_a_version_is_a_positive_int(self):
        self.assertTrue(is_version(5))
        self.assertFalse(is_version(0))
        self.assertFalse(is_version(True))
        self.assertFalse(is_version("5"))
        self.assertFalse(is_version(None))

    def test_a_missing_version_becomes_the_arrival_time(self):
        self.assertEqual(version_or_now(7), 7)
        self.assertGreater(version_or_now(None), 10 ** 18)


class SingleUserTestSuite(QueueTestCase):
    async def test_a_new_user_is_queued_and_applied(self):
        await self.queue.enqueue_single_user(scim_user("a"), 10)

        self.assertIn("a", self.queue.pending)
        self.assertEqual(self.store.rows, {})
        self.assertEqual(await self.settle(), 1)
        self.assertEqual(self.applied_ids(), ["a"])
        self.assertEqual(self.queue.pending, {})
        self.assertEqual(
            self.store.rows["a"],
            Applied(
                version=10,
                payload_hash=payload_hash(scim_user("a")),
                active=True,
                connect_access=True,
            ),
        )

    async def test_a_newer_version_replaces_the_queued_one(self):
        await self.queue.enqueue_single_user(scim_user("a", displayName="Old"), 10)
        await self.queue.enqueue_single_user(scim_user("a", displayName="New"), 20)

        await self.settle()

        self.populator.apply_user.assert_awaited_once()
        self.assertEqual(
            self.populator.apply_user.await_args.args[0]["displayName"], "New"
        )

    async def test_an_older_version_arriving_late_is_ignored(self):
        await self.queue.enqueue_single_user(scim_user("a", displayName="New"), 20)
        await self.settle()

        await self.queue.enqueue_single_user(scim_user("a", displayName="Old"), 10)

        self.assertEqual(await self.settle(), 0)
        self.assertEqual(
            self.store.rows["a"].payload_hash,
            payload_hash(scim_user("a", displayName="New")),
        )

    async def test_the_same_payload_again_is_not_queued_and_writes_nothing(self):
        await self.queue.enqueue_single_user(scim_user("a"), 10)
        await self.settle()

        await self.queue.enqueue_single_user(scim_user("a"), 20)

        self.assertEqual(await self.settle(), 0)
        self.assertEqual(self.store.saves, 1)

    async def test_the_same_payload_again_still_makes_older_data_stale(self):
        await self.queue.enqueue_single_user(scim_user("a"), 10)
        await self.settle()
        await self.queue.enqueue_single_user(scim_user("a"), 30)

        await self.queue.enqueue_single_user(scim_user("a", displayName="Old"), 20)

        self.assertEqual(await self.settle(), 0)

    async def test_a_deactivation_is_applied_without_delay(self):
        await self.queue.enqueue_single_user(scim_user("a", active=False), 10)

        self.assertEqual(await self.settle(), 1)

    async def test_a_payload_without_a_version_is_still_applied(self):
        await self.queue.enqueue_single_user(scim_user("a"))

        self.assertEqual(await self.settle(), 1)


class OrderingTestSuite(QueueTestCase):
    """Single-user provisioning and the full sync order by data freshness."""

    async def test_a_stale_full_sync_does_not_undo_a_newer_single_user_update(self):
        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.settle()
        await self.queue.enqueue_single_user(scim_user("a", active=False), 30)
        await self.settle()

        # Read before the single-user update, delivered after it.
        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.assertEqual(await self.settle(), 0)
        self.assertFalse(self.store.rows["a"].active)

    async def test_a_newer_full_sync_replaces_an_older_single_user_update(self):
        await self.queue.enqueue_single_user(scim_user("a", displayName="Old"), 10)
        await self.queue.enqueue_full_sync([scim_user("a", displayName="New")], 20)

        await self.settle()

        self.assertEqual(
            self.populator.apply_user.await_args.args[0]["displayName"], "New"
        )


class FullSyncTestSuite(QueueTestCase):
    async def test_only_changed_users_are_queued(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

        await self.queue.enqueue_full_sync(
            [scim_user("a"), scim_user("b", displayName="Renamed")], 20
        )
        await self.settle()

        self.assertEqual(self.applied_ids(), ["b"])

    async def test_a_user_missing_from_the_sync_is_left_alone(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.assertEqual(await self.settle(), 0)
        self.assertTrue(self.store.rows["b"].active)

    async def test_many_syncs_missing_a_user_never_touch_them(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

        for version in range(20, 80, 10):
            await self.queue.enqueue_full_sync([scim_user("a")], version)
            await self.settle()

        self.populator.apply_user.assert_not_awaited()

    async def test_live_accounts_missing_from_the_sync_are_reported_once(self):
        self.populator.accounts_missing_from.return_value = {"ub"}

        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.args[1], "absent-users")

    def covered_ids(self) -> set[str]:
        # The users the last absence check counted as mentioned.
        users = self.populator.accounts_missing_from.await_args.args[0]
        return {user["id"] for user in users}

    async def test_a_user_newer_than_the_sync_is_not_reported_missing(self):
        # A new hire's own update lands before a full sync that read its data
        # before the hire existed in CPG.
        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.queue.enqueue_single_user(scim_user("hire"), 30)
        await self.settle()

        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.assertEqual(self.covered_ids(), {"a", "hire"})

    async def test_a_user_still_waiting_and_newer_than_the_sync_is_covered(self):
        await self.queue.enqueue_single_user(scim_user("hire"), 30)

        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.assertEqual(self.covered_ids(), {"a", "hire"})

    async def test_a_user_older_than_the_sync_can_be_reported_missing(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()

        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.assertEqual(self.covered_ids(), {"a"})

    async def test_a_user_missed_by_a_later_sync_is_reported(self):
        await self.queue.enqueue_single_user(scim_user("hire"), 30)
        await self.settle()

        await self.queue.enqueue_full_sync([scim_user("a")], 40)

        self.assertEqual(self.covered_ids(), {"a"})

    async def test_an_explicit_deactivation_in_a_sync_is_applied(self):
        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

        await self.queue.enqueue_full_sync([scim_user("a", active=False)], 20)
        await self.settle()

        self.assertEqual(self.applied_ids(), ["a"])


class AccessLossGraceTestSuite(QueueTestCase):
    async def lose_access(self, version: int):
        await self.queue.enqueue_full_sync(
            [scim_user("a", connect_access=False), scim_user("b")], version
        )

    async def asyncSetUp(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

    async def test_losing_access_waits_out_the_grace_period(self):
        await self.lose_access(20)

        self.assertEqual(await self.settle(), 0)

        self.clock.now_ms += GRACE_MS
        self.assertEqual(await self.settle(), 1)
        self.assertFalse(self.populator.apply_user.await_args.args[0]["connect_access"])

    async def test_access_restored_within_the_grace_period_never_reaches_synapse(self):
        await self.lose_access(20)
        self.clock.now_ms += GRACE_MS // 2
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 30)

        self.clock.now_ms += GRACE_MS
        await self.settle()

        self.populator.apply_user.assert_not_awaited()
        self.assertEqual(self.queue.pending, {})
        self.assertTrue(self.store.rows["a"].connect_access)

    async def test_repeated_syncs_do_not_extend_the_grace_period(self):
        await self.lose_access(20)
        self.clock.now_ms += GRACE_MS // 2
        await self.queue.enqueue_full_sync(
            [
                scim_user("a", connect_access=False, displayName="Renamed"),
                scim_user("b"),
            ],
            30,
        )

        self.clock.now_ms += GRACE_MS // 2
        self.assertEqual(await self.settle(), 1)

    async def test_losing_access_through_single_user_provisioning_also_waits(self):
        await self.queue.enqueue_single_user(scim_user("a", connect_access=False), 20)

        self.assertEqual(await self.settle(), 0)

    async def test_a_delayed_entry_becomes_due_without_new_input(self):
        await self.lose_access(20)
        await self.settle()

        self.clock.now_ms += GRACE_MS - 1
        self.assertEqual(await self.settle(), 0)
        self.clock.now_ms += 1
        self.assertEqual(await self.settle(), 1)


class PriorityTestSuite(QueueTestCase):
    async def test_a_deactivation_goes_ahead_of_earlier_entries(self):
        await self.queue.enqueue_single_user(scim_user("new-1"), 10)
        self.clock.now_ms += 1
        await self.queue.enqueue_single_user(scim_user("new-2"), 20)
        self.clock.now_ms += 1
        await self.queue.enqueue_single_user(scim_user("leaver", active=False), 30)

        await self.settle()

        self.assertEqual(self.applied_ids(), ["leaver", "new-1", "new-2"])

    async def test_a_suspension_goes_first_once_its_grace_period_has_passed(self):
        await self.queue.enqueue_single_user(
            scim_user("suspended", connect_access=False), 10
        )
        self.clock.now_ms += GRACE_MS
        await self.queue.enqueue_single_user(scim_user("new-1"), 20)

        await self.settle()

        self.assertEqual(self.applied_ids(), ["suspended", "new-1"])

    async def test_a_suspension_still_in_its_grace_period_does_not_block_others(self):
        await self.queue.enqueue_single_user(
            scim_user("suspended", connect_access=False), 10
        )
        await self.queue.enqueue_single_user(scim_user("new-1"), 20)

        await self.settle()

        self.assertEqual(self.applied_ids(), ["new-1"])


class BulkGuardTestSuite(QueueTestCase):
    """The limit in these tests is max(2, 10% of the sync) = 2."""

    async def asyncSetUp(self):
        self.users = [scim_user(f"u{i}") for i in range(6)]
        await self.queue.enqueue_full_sync(self.users, 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

    async def test_restrictions_within_the_limit_are_queued(self):
        users = [scim_user("u0", active=False), scim_user("u1", active=False)]

        await self.queue.enqueue_full_sync(users + self.users[2:], 20)

        self.assertEqual(await self.settle(), 2)
        self.alert.assert_not_called()

    async def test_too_many_new_restrictions_are_held_and_reported(self):
        users = [scim_user(f"u{i}", active=False) for i in range(3)]

        await self.queue.enqueue_full_sync(users + self.users[3:], 20)

        self.assertEqual(await self.settle(), 0)
        self.assertTrue(all(self.queue.pending[f"u{i}"].held for i in range(3)))
        self.assertTrue(all(self.store.rows[f"u{i}"].active for i in range(3)))
        self.assertEqual(self.alert.call_args.args[1], "bulk-guard")

    async def test_accounts_from_before_the_queue_existed_are_guarded(self):
        # What the migration seeds for every active profile: version 0, no hash.
        self.store.rows = {
            f"old{i}": Applied(
                version=0, payload_hash="", active=True, connect_access=True
            )
            for i in range(6)
        }
        self.queue = self.new_queue()
        users = [scim_user(f"old{i}", active=False) for i in range(6)]

        await self.queue.enqueue_full_sync(users, 20)

        self.assertEqual(await self.settle(), 0)
        self.assertTrue(all(self.queue.pending[f"old{i}"].held for i in range(6)))
        self.assertEqual(self.alert.call_args.args[1], "bulk-guard")

    async def test_seeded_accounts_are_applied_by_their_first_sync(self):
        self.store.rows = {
            "old": Applied(version=0, payload_hash="", active=True, connect_access=True)
        }
        self.queue = self.new_queue()

        await self.queue.enqueue_full_sync([scim_user("old")], 20)

        self.assertEqual(await self.settle(), 1)
        self.assertEqual(self.store.rows["old"].version, 20)
        self.alert.assert_not_called()

    async def test_users_never_seen_before_are_not_counted(self):
        users = [scim_user(f"new{i}", active=False) for i in range(6)]

        await self.queue.enqueue_full_sync(users + self.users, 20)

        self.assertEqual(await self.settle(), 6)
        self.alert.assert_not_called()

    async def test_other_changes_in_a_held_sync_still_apply(self):
        users = [scim_user(f"u{i}", active=False) for i in range(3)]
        renamed = scim_user("u3", displayName="Renamed")

        await self.queue.enqueue_full_sync(users + [renamed] + self.users[4:], 20)
        await self.settle()

        self.assertEqual(self.applied_ids(), ["u3"])

    async def test_a_held_entry_is_released_by_a_newer_payload(self):
        users = [scim_user(f"u{i}", active=False) for i in range(3)]
        await self.queue.enqueue_full_sync(users + self.users[3:], 20)

        await self.queue.enqueue_full_sync(self.users, 30)
        await self.settle()

        self.populator.apply_user.assert_not_awaited()
        self.assertEqual(self.queue.pending, {})

    async def test_users_seen_for_the_first_time_do_not_count(self):
        newcomers = [scim_user(f"n{i}", active=False) for i in range(5)]

        await self.queue.enqueue_full_sync(self.users + newcomers, 20)

        self.assertEqual(await self.settle(), 5)
        self.alert.assert_not_called()


class WorkerTestSuite(QueueTestCase):
    async def test_a_failing_user_does_not_block_the_next(self):
        async def fail_for_bad(user):
            if user["id"] == "bad":
                raise RuntimeError("boom")
            return False

        self.populator.apply_user.side_effect = fail_for_bad
        await self.queue.enqueue_single_user(scim_user("bad"), 10)
        self.clock.now_ms += 1
        await self.queue.enqueue_single_user(scim_user("good"), 20)

        await self.settle()

        self.assertIn("good", self.store.rows)
        self.assertNotIn("bad", self.store.rows)
        self.assertEqual(self.queue.pending["bad"].attempts, 1)

    async def test_a_failed_entry_is_retried_after_a_wait(self):
        self.populator.apply_user.side_effect = RuntimeError("boom")
        await self.queue.enqueue_single_user(scim_user("a"), 10)
        await self.settle()

        self.populator.apply_user.side_effect = None
        self.assertEqual(await self.settle(), 0)
        self.clock.now_ms += RETRY_BASE_MS
        self.assertEqual(await self.settle(), 1)
        self.assertIn("a", self.store.rows)

    async def test_an_entry_that_keeps_failing_is_reported_once(self):
        self.populator.apply_user.side_effect = RuntimeError("boom")
        await self.queue.enqueue_single_user(scim_user("a"), 10)

        for _ in range(ALERT_AFTER_ATTEMPTS + 2):
            await self.settle()
            self.clock.now_ms += 2 * 60 * 60 * 1000

        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.args[1], "entry-failing")

    async def test_a_version_arriving_mid_apply_stays_pending_and_is_applied_next(self):
        async def replace_while_applying(user):
            if user["displayName"] == "Old":
                await self.queue.enqueue_single_user(
                    scim_user("a", displayName="New"), 20
                )
            return False

        self.populator.apply_user.side_effect = replace_while_applying
        await self.queue.enqueue_single_user(scim_user("a", displayName="Old"), 10)

        await self.settle()

        applied = [
            call.args[0]["displayName"]
            for call in self.populator.apply_user.await_args_list
        ]
        self.assertEqual(applied, ["Old", "New"])
        self.assertEqual(self.queue.pending, {})
        self.assertEqual(self.store.rows["a"].version, 20)
        self.assertEqual(
            self.store.rows["a"].payload_hash,
            payload_hash(scim_user("a", displayName="New")),
        )

    async def test_reactivated_users_get_one_room_recheck_for_the_batch(self):
        self.populator.apply_user.return_value = True
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)

        await self.settle()

        self.populator.request_room_recheck.assert_awaited_once()
        rechecked = self.populator.request_room_recheck.await_args.args[0]
        self.assertCountEqual([user["id"] for user in rechecked], ["a", "b"])

    async def test_the_same_payload_arriving_mid_apply_is_not_applied_twice(self):
        async def resend_while_applying(user):
            await self.queue.enqueue_single_user(scim_user("a"), 20)
            return False

        self.populator.apply_user.side_effect = resend_while_applying
        await self.queue.enqueue_single_user(scim_user("a"), 10)

        self.assertEqual(await self.settle(), 1)
        self.assertEqual(self.queue.pending, {})

    async def test_a_failed_write_of_the_applied_state_is_retried(self):
        self.store.save = AsyncMock(side_effect=RuntimeError("db down"))
        await self.queue.enqueue_single_user(scim_user("a"), 10)

        await self.settle()

        self.assertEqual(self.queue.pending["a"].attempts, 1)

    async def test_a_sync_that_changes_nothing_never_touches_the_table(self):
        users = [scim_user("a"), scim_user("b")]
        await self.queue.enqueue_full_sync(users, 10)
        await self.settle()
        loads, saves = self.store.loads, self.store.saves

        for version in (20, 30, 40):
            await self.queue.enqueue_full_sync(users, version)
            await self.settle()

        self.assertEqual((self.store.loads, self.store.saves), (loads, saves))


class RestartTestSuite(QueueTestCase):
    """What is waiting lives in memory; what was applied is in the table."""

    async def test_what_was_waiting_is_lost(self):
        await self.queue.enqueue_single_user(scim_user("a"), 10)

        self.queue = self.new_queue()

        self.assertEqual(await self.settle(), 0)
        self.populator.apply_user.assert_not_awaited()

    async def test_the_next_full_sync_queues_what_was_lost(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()
        await self.queue.enqueue_single_user(scim_user("b", displayName="Renamed"), 20)
        self.populator.apply_user.reset_mock()

        self.queue = self.new_queue()
        await self.queue.enqueue_full_sync(
            [scim_user("a"), scim_user("b", displayName="Renamed")], 30
        )
        await self.settle()

        self.assertEqual(self.applied_ids(), ["b"])

    async def test_unchanged_users_are_not_applied_again(self):
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 10)
        await self.settle()
        self.populator.apply_user.reset_mock()

        self.queue = self.new_queue()
        await self.queue.enqueue_full_sync([scim_user("a"), scim_user("b")], 20)

        self.assertEqual(await self.settle(), 0)

    async def test_data_older_than_what_was_applied_is_still_ignored(self):
        await self.queue.enqueue_single_user(scim_user("a", displayName="New"), 20)
        await self.settle()
        self.populator.apply_user.reset_mock()

        self.queue = self.new_queue()
        await self.queue.enqueue_single_user(scim_user("a", displayName="Old"), 10)

        self.assertEqual(await self.settle(), 0)

    async def test_data_older_than_an_unchanged_sync_is_still_ignored(self):
        # The sync at 20 changed nothing, so the user's row still says 10.
        await self.queue.enqueue_single_user(scim_user("a"), 10)
        await self.settle()
        await self.queue.enqueue_full_sync([scim_user("a")], 20)
        self.assertEqual(self.store.rows["a"].version, 10)
        self.populator.apply_user.reset_mock()

        self.queue = self.new_queue()
        await self.queue.enqueue_single_user(scim_user("a", active=False), 15)

        self.assertEqual(await self.settle(), 0)
        self.populator.apply_user.assert_not_awaited()

    async def test_data_newer_than_the_last_sync_is_applied(self):
        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.settle()
        await self.queue.enqueue_full_sync([scim_user("a")], 20)
        self.populator.apply_user.reset_mock()

        self.queue = self.new_queue()
        await self.queue.enqueue_single_user(scim_user("a", active=False), 25)

        self.assertEqual(await self.settle(), 1)

    async def test_each_full_sync_records_its_version_once(self):
        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.queue.enqueue_full_sync([scim_user("a")], 20)

        self.assertEqual(self.store.sync_version, 20)
        self.assertEqual(self.store.sync_version_saves, 2)

    async def test_an_older_full_sync_does_not_record_its_version(self):
        await self.queue.enqueue_full_sync([scim_user("a")], 20)
        await self.queue.enqueue_full_sync([scim_user("a")], 10)

        self.assertEqual(self.store.sync_version, 20)
        self.assertEqual(self.store.sync_version_saves, 1)

    async def test_a_lost_access_loss_gets_a_fresh_grace_period(self):
        await self.queue.enqueue_full_sync([scim_user("a")], 10)
        await self.settle()
        await self.queue.enqueue_single_user(scim_user("a", connect_access=False), 20)
        self.clock.now_ms += GRACE_MS - 1
        self.populator.apply_user.reset_mock()

        self.queue = self.new_queue()
        await self.queue.enqueue_full_sync([scim_user("a", connect_access=False)], 30)

        self.assertEqual(await self.settle(), 0)
        self.clock.now_ms += GRACE_MS
        self.assertEqual(await self.settle(), 1)


class PeriodicFullSyncTestSuite(QueueTestCase):
    async def test_asks_cpg_for_a_full_sync_once_per_interval(self):
        await self.queue._resync_if_due()
        self.populator.request_full_sync.assert_not_awaited()

        self.clock.now_ms += RESYNC_MS
        await self.queue._resync_if_due()
        await self.queue._resync_if_due()

        self.populator.request_full_sync.assert_awaited_once()

    async def test_an_interval_of_zero_turns_it_off(self):
        self.queue.resync_ms = 0
        self.clock.now_ms += 10 * RESYNC_MS

        await self.queue._resync_if_due()

        self.populator.request_full_sync.assert_not_awaited()
