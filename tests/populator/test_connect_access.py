"""Tests for revoking and restoring Connect access in the populator."""

import asyncio
import unittest
from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, patch

from connect.helpers.user import UserHelpers
from connect.populator.populator import (
    ACCESS_REVOCATIONS_TABLE,
    Populator,
    has_connect_access,
)

HOSTNAME = "test.example.com"


def mxid(localpart: str) -> str:
    return f"@{localpart}:{HOSTNAME}"


def scim_user(scim_id: str, localpart: str, **fields) -> dict:
    return {
        "id": scim_id,
        "userName": f"{localpart}@example.com",
        "displayName": localpart,
        "active": True,
        "matrix_localpart": localpart,
        **fields,
    }


def build_populator(
    registered: dict[str, str] | None = None,
    deactivated: set[str] | None = None,
    locked: set[str] | None = None,
    revoked: set[str] | None = None,
) -> Populator:
    """A populator over an in-memory view of Synapse's tables.

    Args:
        registered (dict[str, str] | None): SCIM id to mxid (user_external_ids).
        deactivated (set[str] | None): Deactivated mxids.
        locked (set[str] | None): Locked mxids.
        revoked (set[str] | None): Mxids in connect.access_revocations.

    Returns:
        Populator: The populator, with Synapse handlers mocked.
    """
    hs = MagicMock()
    hs.hostname = HOSTNAME
    populator = Populator({"hs_token": "token", "idp_id": "nitroid"}, hs)

    registered = registered or {}
    locked = locked or set()
    revoked = revoked or set()

    populator.db_pool = MagicMock()
    populator.db_pool.simple_select_list = AsyncMock(
        return_value=list(registered.items())
    )
    populator.db_pool.simple_select_onecol = AsyncMock(return_value=list(revoked))
    populator.db_pool.simple_select_one_onecol = AsyncMock(
        side_effect=lambda **kwargs: (
            kwargs["keyvalues"]["user_id"]
            if kwargs["keyvalues"]["user_id"] in revoked
            else None
        )
    )
    populator.db_pool.simple_upsert = AsyncMock()
    populator.db_pool.simple_delete = AsyncMock()
    populator.store = MagicMock()
    populator.store.set_user_locked_status = AsyncMock()
    populator.store.get_user_locked_status = AsyncMock(
        side_effect=lambda user_id: user_id in locked
    )
    populator.store.get_user_by_external_id = AsyncMock(
        side_effect=lambda _idp, external_id: registered.get(external_id)
    )
    populator.client = MagicMock()
    populator.client.post_json_get_json = AsyncMock(return_value={})

    hs.get_device_handler.return_value.delete_all_devices_for_user = AsyncMock()
    hs.get_auth_handler.return_value.delete_access_tokens_for_user = AsyncMock()
    hs.get_pusherpool.return_value.delete_all_pushers_for_user = AsyncMock()
    hs.get_deactivate_account_handler.return_value.activate_account = AsyncMock()

    populator._deactivated = deactivated or set()
    return populator


class PatchedDeactivation:
    """Patches UserHelpers to read deactivation from the populator's view."""

    def __init__(self, populator: Populator):
        self.patches = [
            patch.object(
                UserHelpers,
                "get_deactivated_users",
                AsyncMock(side_effect=lambda _db_pool: set(populator._deactivated)),
            ),
            patch.object(
                UserHelpers,
                "is_user_deactivated",
                AsyncMock(
                    side_effect=lambda _store, user_id: user_id
                    in populator._deactivated
                ),
            ),
        ]

    def __enter__(self):
        for p in self.patches:
            p.start()

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


class HasConnectAccessTestSuite(unittest.TestCase):
    def test_missing_flag_means_access(self):
        self.assertTrue(has_connect_access({"id": "1"}))

    def test_true_flag_means_access(self):
        self.assertTrue(has_connect_access({"id": "1", "connect_access": True}))

    def test_false_flag_means_no_access(self):
        self.assertFalse(has_connect_access({"id": "1", "connect_access": False}))


class UsersToProvisionTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_everyone_when_no_user_carries_the_flag(self):
        populator = build_populator()
        users = [scim_user("1", "u1"), scim_user("2", "u2")]

        result = await populator.users_to_provision(users)

        self.assertEqual(result, users)

    async def test_keeps_a_user_without_access_who_has_a_live_account(self):
        populator = build_populator(registered={"1": mxid("u1")})
        suspended = scim_user("1", "u1", connect_access=False)

        with PatchedDeactivation(populator):
            result = await populator.users_to_provision([suspended])

        self.assertEqual(result, [suspended])

    async def test_drops_a_user_without_access_whose_account_is_deactivated(self):
        populator = build_populator(
            registered={"1": mxid("u1")}, deactivated={mxid("u1")}
        )
        with_access = scim_user("2", "u2", connect_access=True)
        dormant = scim_user("1", "u1", connect_access=False)

        with PatchedDeactivation(populator):
            result = await populator.users_to_provision([dormant, with_access])

        self.assertEqual(result, [with_access])

    async def test_drops_a_user_without_access_who_was_never_registered(self):
        populator = build_populator()
        never_registered = scim_user("1", "u1", connect_access=False)

        with PatchedDeactivation(populator):
            result = await populator.users_to_provision([never_registered])

        self.assertEqual(result, [])


class ApplyConnectAccessTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_revoking_ends_sessions_records_the_revocation_then_locks(self):
        populator = build_populator()
        hs = populator.hs
        order = MagicMock()
        order.attach_mock(
            hs.get_device_handler.return_value.delete_all_devices_for_user, "devices"
        )
        order.attach_mock(
            hs.get_auth_handler.return_value.delete_access_tokens_for_user, "tokens"
        )
        order.attach_mock(
            hs.get_pusherpool.return_value.delete_all_pushers_for_user, "pushers"
        )
        order.attach_mock(populator.db_pool.simple_upsert, "record")
        order.attach_mock(populator.store.set_user_locked_status, "lock")

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=False)]
            )

        self.assertEqual(
            [c[0] for c in order.mock_calls],
            ["devices", "tokens", "pushers", "record", "lock"],
        )
        self.assertEqual(
            populator.db_pool.simple_upsert.call_args.kwargs["table"],
            ACCESS_REVOCATIONS_TABLE,
        )
        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u1"), True
        )

    async def test_does_not_revoke_again_once_revoked_and_locked(self):
        populator = build_populator(locked={mxid("u1")}, revoked={mxid("u1")})

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=False)]
            )

        populator.store.set_user_locked_status.assert_not_awaited()
        populator.hs.get_device_handler.return_value.delete_all_devices_for_user.assert_not_awaited()

    async def test_retries_a_revocation_whose_lock_never_landed(self):
        populator = build_populator(revoked={mxid("u1")})

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=False)]
            )

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u1"), True
        )

    async def test_restoring_unlocks_and_clears_the_revocation(self):
        populator = build_populator(locked={mxid("u1")}, revoked={mxid("u1")})

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=True)]
            )

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u1"), False
        )
        populator.db_pool.simple_delete.assert_awaited_once()
        self.assertEqual(
            populator.db_pool.simple_delete.call_args.kwargs["keyvalues"],
            {"user_id": mxid("u1")},
        )

    async def test_a_lock_the_populator_did_not_set_is_left_alone(self):
        populator = build_populator(locked={mxid("u1")})

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=True)]
            )

        populator.store.set_user_locked_status.assert_not_awaited()

    async def test_deactivated_accounts_are_left_alone(self):
        populator = build_populator(deactivated={mxid("u1")})

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=False)]
            )

        populator.store.set_user_locked_status.assert_not_awaited()

    async def test_a_failure_for_one_user_does_not_stop_the_others(self):
        populator = build_populator()
        populator.hs.get_device_handler.return_value.delete_all_devices_for_user = (
            AsyncMock(side_effect=[RuntimeError("boom"), None])
        )

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [
                    scim_user("1", "u1", connect_access=False),
                    scim_user("2", "u2", connect_access=False),
                ]
            )

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u2"), True
        )

    async def test_skips_access_for_a_user_updated_after_the_snapshot(self):
        populator = build_populator(locked={mxid("u1")}, revoked={mxid("u1")})
        populator._single_user_update_at[mxid("u1")] = 200.0

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=False)], received_at=100.0
            )

        populator.hs.get_device_handler.return_value.delete_all_devices_for_user.assert_not_awaited()
        populator.store.set_user_locked_status.assert_not_awaited()

    async def test_applies_access_from_a_snapshot_received_after_the_last_update(self):
        populator = build_populator()
        populator._single_user_update_at[mxid("u1")] = 100.0

        with PatchedDeactivation(populator):
            await populator.apply_connect_access(
                [scim_user("1", "u1", connect_access=False)], received_at=200.0
            )

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u1"), True
        )


class RequestRoomRecheckTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_sends_every_reactivated_user_in_one_request(self):
        populator = build_populator()

        await populator.request_room_recheck(
            [scim_user("1", "u1"), scim_user("2", "u2")]
        )

        populator.client.post_json_get_json.assert_awaited_once()
        kwargs = populator.client.post_json_get_json.call_args.kwargs
        self.assertEqual(
            kwargs["uri"], "http://audiences:3000/audiences/api/reactivations"
        )
        self.assertEqual(kwargs["post_json"], {"users": ["1", "2"]})

    async def test_sends_nothing_when_nobody_was_reactivated(self):
        populator = build_populator()

        await populator.request_room_recheck([])

        populator.client.post_json_get_json.assert_not_awaited()

    async def test_a_failed_request_is_not_raised(self):
        populator = build_populator()
        populator.client.post_json_get_json = AsyncMock(side_effect=RuntimeError())

        await populator.request_room_recheck([scim_user("1", "u1")])


class PopulateAllUsersTestSuite(unittest.IsolatedAsyncioTestCase):
    def stub_steps(self, populator: Populator):
        populator.inject_localparts = AsyncMock()
        populator.populate = AsyncMock()
        populator.deactivate_users = AsyncMock()
        populator.update_display_names = AsyncMock()
        populator.register_unregistered_users = AsyncMock()
        populator.apply_connect_access = AsyncMock()

    async def test_a_suspended_user_is_kept_and_has_access_revoked(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.stub_steps(populator)
        suspended = scim_user("1", "u1", connect_access=False)

        with PatchedDeactivation(populator):
            await populator.populate_all_users([suspended], received_at=5.0)

        populator.populate.assert_awaited_once_with([suspended])
        populator.deactivate_users.assert_awaited_once_with([suspended], 5.0)
        populator.apply_connect_access.assert_awaited_once_with([suspended], 5.0)
        populator.hs.get_deactivate_account_handler.return_value.activate_account.assert_not_awaited()

    async def test_a_dormant_user_counts_as_present_but_is_not_provisioned(self):
        populator = build_populator(
            registered={"1": mxid("u1")}, deactivated={mxid("u1")}
        )
        self.stub_steps(populator)
        dormant = scim_user("1", "u1", connect_access=False)

        with PatchedDeactivation(populator):
            await populator.populate_all_users([dormant])

        populator.deactivate_users.assert_awaited_once_with([dormant], None)
        populator.populate.assert_awaited_once_with([])
        populator.register_unregistered_users.assert_awaited_once_with([])
        populator.hs.get_deactivate_account_handler.return_value.activate_account.assert_not_awaited()
        populator.client.post_json_get_json.assert_not_awaited()

    async def test_a_user_who_regains_access_is_reactivated_and_rooms_rechecked(self):
        populator = build_populator(
            registered={"1": mxid("u1")}, deactivated={mxid("u1")}
        )
        self.stub_steps(populator)
        returning = scim_user("1", "u1", connect_access=True)

        with PatchedDeactivation(populator):
            await populator.populate_all_users([returning])

        populator.hs.get_deactivate_account_handler.return_value.activate_account.assert_awaited_once_with(
            mxid("u1")
        )
        self.assertEqual(
            populator.client.post_json_get_json.call_args.kwargs["post_json"],
            {"users": ["1"]},
        )


class PopulateSingleUserTestSuite(unittest.IsolatedAsyncioTestCase):
    def stub_steps(self, populator: Populator):
        populator.inject_localparts = AsyncMock()
        populator.populate = AsyncMock()
        populator.update_display_names = AsyncMock()
        populator.register_unregistered_users = AsyncMock()
        populator._deactivate_user_by_mxid = AsyncMock()

    async def test_a_dormant_user_is_not_reactivated_by_a_profile_update(self):
        populator = build_populator(
            registered={"1": mxid("u1")}, deactivated={mxid("u1")}
        )
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(
                scim_user("1", "u1", connect_access=False)
            )

        populator.populate.assert_not_awaited()
        populator.hs.get_deactivate_account_handler.return_value.activate_account.assert_not_awaited()

    async def test_a_suspended_user_who_is_terminated_is_deactivated(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(
                scim_user("1", "u1", connect_access=False, active=False)
            )

        populator._deactivate_user_by_mxid.assert_awaited_once_with(mxid("u1"))
        populator.store.set_user_locked_status.assert_not_awaited()

    async def test_a_suspended_user_has_access_revoked(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(
                scim_user("1", "u1", connect_access=False)
            )

        populator._deactivate_user_by_mxid.assert_not_awaited()
        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u1"), True
        )

    async def test_records_when_it_acted_on_the_user(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(scim_user("1", "u1"))

        self.assertIn(mxid("u1"), populator._single_user_update_at)

    async def test_does_not_scan_tables_for_one_user(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(
                scim_user("1", "u1", connect_access=False)
            )
            deactivated_scan = UserHelpers.get_deactivated_users

        populator.db_pool.simple_select_onecol.assert_not_awaited()
        populator.db_pool.simple_select_list.assert_not_awaited()
        deactivated_scan.assert_not_awaited()

    async def test_a_reactivated_user_has_rooms_rechecked(self):
        populator = build_populator(
            registered={"1": mxid("u1")}, deactivated={mxid("u1")}
        )
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(scim_user("1", "u1"))

        populator.hs.get_deactivate_account_handler.return_value.activate_account.assert_awaited_once_with(
            mxid("u1")
        )
        populator.api.run_as_background_process.assert_called_once_with(
            "request_room_recheck",
            populator.request_room_recheck,
            [scim_user("1", "u1")],
        )

    async def test_an_active_user_who_stays_active_has_no_rooms_rechecked(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.stub_steps(populator)

        with PatchedDeactivation(populator):
            await populator.populate_single_user(scim_user("1", "u1"))

        populator.api.run_as_background_process.assert_not_called()


class StaleSnapshotAccountStateTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_deactivate_a_user_reactivated_after_the_snapshot(self):
        populator = build_populator()
        populator.db_pool.simple_select_onecol = AsyncMock(return_value=["u1", "u2"])
        populator.db_pool.runInteraction = AsyncMock()
        populator._deactivate_user_by_mxid = AsyncMock()
        populator._single_user_update_at[mxid("u1")] = 200.0

        with PatchedDeactivation(populator):
            await populator.deactivate_users([], received_at=100.0)

        populator._deactivate_user_by_mxid.assert_awaited_once_with(mxid("u2"))
        self.assertEqual(populator.db_pool.runInteraction.call_args.args[2], ["u2"])

    async def test_deactivates_a_user_updated_before_the_snapshot(self):
        populator = build_populator()
        populator.db_pool.simple_select_onecol = AsyncMock(return_value=["u1"])
        populator.db_pool.runInteraction = AsyncMock()
        populator._deactivate_user_by_mxid = AsyncMock()
        populator._single_user_update_at[mxid("u1")] = 50.0

        with PatchedDeactivation(populator):
            await populator.deactivate_users([], received_at=100.0)

        populator._deactivate_user_by_mxid.assert_awaited_once_with(mxid("u1"))

    async def test_does_not_reactivate_a_user_deactivated_after_the_snapshot(self):
        populator = build_populator(deactivated={mxid("u1")})
        populator._single_user_update_at[mxid("u1")] = 200.0

        with PatchedDeactivation(populator):
            reactivated = await populator.reactivate_users(
                [scim_user("1", "u1")], received_at=100.0
            )

        self.assertEqual(reactivated, [])
        populator.hs.get_deactivate_account_handler.return_value.activate_account.assert_not_awaited()

    async def test_full_sync_passes_its_receive_time_to_account_state_steps(self):
        populator = build_populator()
        populator.inject_localparts = AsyncMock()
        populator.populate = AsyncMock()
        populator.deactivate_users = AsyncMock()
        populator.update_display_names = AsyncMock()
        populator.register_unregistered_users = AsyncMock()
        populator.reactivate_users = AsyncMock(return_value=[])
        populator.apply_connect_access = AsyncMock()
        users = [scim_user("1", "u1")]

        await populator.populate_all_users(users, received_at=7.0)

        populator.deactivate_users.assert_awaited_once_with(users, 7.0)
        populator.reactivate_users.assert_awaited_once_with(users, 7.0)


class KeyedLock:
    """Stands in for Synapse's Linearizer under asyncio: one lock per key."""

    def __init__(self):
        self.locks = defaultdict(asyncio.Lock)

    def queue(self, key):
        return self.locks[key]


class PerUserLockTestSuite(unittest.IsolatedAsyncioTestCase):
    """Single-user provisioning and a running full sync never interleave."""

    def single_user_ready(self, populator: Populator):
        populator.inject_localparts = AsyncMock()
        populator.populate = AsyncMock()
        populator.update_display_names = AsyncMock()
        populator.register_unregistered_users = AsyncMock()
        populator._user_lock = KeyedLock()

    async def test_a_reinstatement_waits_for_a_revocation_in_progress(self):
        populator = build_populator(registered={"1": mxid("u1")})
        self.single_user_ready(populator)
        devices_deleting = asyncio.Event()
        release_devices = asyncio.Event()

        async def slow_delete(_mxid):
            devices_deleting.set()
            await release_devices.wait()

        populator.hs.get_device_handler.return_value.delete_all_devices_for_user = (
            AsyncMock(side_effect=slow_delete)
        )
        revoked = {mxid("u1")}
        populator.db_pool.simple_select_one_onecol = AsyncMock(
            side_effect=lambda **kwargs: (
                kwargs["keyvalues"]["user_id"]
                if kwargs["keyvalues"]["user_id"] in revoked
                else None
            )
        )

        with PatchedDeactivation(populator):
            full_sync = asyncio.create_task(
                populator.apply_connect_access(
                    [scim_user("1", "u1", connect_access=False)], received_at=100.0
                )
            )
            await devices_deleting.wait()
            reinstatement = asyncio.create_task(
                populator.populate_single_user(scim_user("1", "u1"))
            )
            await asyncio.sleep(0)
            release_devices.set()
            await asyncio.gather(full_sync, reinstatement)

        self.assertEqual(
            populator.store.set_user_locked_status.await_args_list,
            [
                unittest.mock.call(mxid("u1"), True),
                unittest.mock.call(mxid("u1"), False),
            ],
        )

    async def test_a_full_sync_skips_a_user_reinstated_while_it_waited(self):
        populator = build_populator(
            registered={"1": mxid("u1")},
            locked={mxid("u1")},
            revoked={mxid("u1")},
        )
        self.single_user_ready(populator)
        populating = asyncio.Event()
        release_populate = asyncio.Event()

        async def slow_populate(_users):
            populating.set()
            await release_populate.wait()

        populator.populate = AsyncMock(side_effect=slow_populate)

        with PatchedDeactivation(populator):
            reinstatement = asyncio.create_task(
                populator.populate_single_user(scim_user("1", "u1"))
            )
            await populating.wait()
            full_sync = asyncio.create_task(
                populator.apply_connect_access(
                    [scim_user("1", "u1", connect_access=False)], received_at=100.0
                )
            )
            await asyncio.sleep(0)
            release_populate.set()
            await asyncio.gather(reinstatement, full_sync)

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("u1"), False
        )
        populator.hs.get_device_handler.return_value.delete_all_devices_for_user.assert_not_awaited()

    async def test_deactivation_skips_a_user_reactivated_mid_run(self):
        populator = build_populator(registered={"1": mxid("u1"), "2": mxid("u2")})
        self.single_user_ready(populator)
        populator.db_pool.simple_select_onecol = AsyncMock(return_value=["u1", "u2"])
        populator.db_pool.runInteraction = AsyncMock()
        first_parting = asyncio.Event()
        release_parting = asyncio.Event()
        parted = []

        async def slow_deactivate(user_id):
            parted.append(user_id)
            if len(parted) == 1:
                first_parting.set()
                await release_parting.wait()

        populator._deactivate_user_by_mxid = AsyncMock(side_effect=slow_deactivate)
        populator.toggle_user_active = AsyncMock(return_value=[])

        with PatchedDeactivation(populator):
            with patch(
                "connect.populator.populator.time.monotonic", return_value=200.0
            ):
                full_sync = asyncio.create_task(
                    populator.deactivate_users([], received_at=100.0)
                )
                await first_parting.wait()
                other = "u2" if parted[0] == mxid("u1") else "u1"
                await populator.populate_single_user(scim_user(other[1:], other))
            release_parting.set()
            await full_sync

        self.assertEqual(len(parted), 1)
        self.assertNotIn(mxid(other), parted)
