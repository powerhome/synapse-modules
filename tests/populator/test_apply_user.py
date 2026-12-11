"""Tests for applying one user's state to Synapse."""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from twisted.python.failure import Failure
from twisted.web.client import ResponseDone

from connect.helpers.user import UserHelpers
from connect.populator.populator import (
    ACCESS_REVOCATIONS_TABLE,
    CONNECT_PROFILES_TABLE,
    LIVE_ACCOUNTS_SQL,
    Populator,
    has_connect_access,
    is_active,
)

HOSTNAME = "test.example.com"


def mxid(localpart: str) -> str:
    return f"@{localpart}:{HOSTNAME}"


def scim_user(scim_id: str, **fields) -> dict:
    return {
        "id": scim_id,
        "userName": f"{scim_id}@example.com",
        "displayName": f"User {scim_id}",
        "active": True,
        "connect_access": True,
        **fields,
    }


class ApplyUserTestCase(unittest.IsolatedAsyncioTestCase):
    """A populator over an in-memory view of Synapse's tables."""

    def build(
        self,
        registered: dict[str, str] | None = None,
        existing: set[str] | None = None,
        deactivated: set[str] | None = None,
        locked: set[str] | None = None,
        revoked: set[str] | None = None,
        display_names: dict[str, str] | None = None,
        active_profiles: list[str] | None = None,
        parting: set[str] | None = None,
    ) -> Populator:
        """Builds the populator and the Synapse state it sees.

        Args:
            registered (dict[str, str] | None): SCIM id to mxid (user_external_ids).
            existing (set[str] | None): Mxids that exist without an external id.
            deactivated (set[str] | None): Deactivated mxids.
            locked (set[str] | None): Locked mxids.
            revoked (set[str] | None): Mxids in connect.access_revocations.
            display_names (dict[str, str] | None): Localpart to display name.
            active_profiles (list[str] | None): Localparts with an active profile.
            parting (set[str] | None): Mxids queued for parting from rooms.

        Returns:
            Populator: The populator, with Synapse handlers mocked.
        """
        self.registered = dict(registered or {})
        self.deactivated = set(deactivated or set())
        parting = parting or set()
        existing = existing or set()
        locked = locked or set()
        revoked = revoked or set()
        display_names = display_names or {}

        hs = MagicMock()
        hs.hostname = HOSTNAME
        populator = Populator({"hs_token": "token", "idp_id": "nitroid"}, hs)

        def select_one(**kwargs):
            key = kwargs["keyvalues"]["user_id"]
            if kwargs["table"] == ACCESS_REVOCATIONS_TABLE:
                return key if key in revoked else None
            return display_names.get(key)

        populator.db_pool = MagicMock()
        populator.db_pool.simple_select_one_onecol = AsyncMock(side_effect=select_one)
        populator.db_pool.simple_select_onecol = AsyncMock(
            return_value=list(active_profiles or [])
        )
        populator.db_pool.simple_select_list = AsyncMock(
            return_value=list(self.registered.items())
        )
        populator.db_pool.simple_upsert = AsyncMock()
        populator.db_pool.simple_delete = AsyncMock()
        # Live IdP-linked accounts: registered and not deactivated.
        populator.db_pool.execute = AsyncMock(
            side_effect=lambda *_args: [
                (user_id,)
                for user_id in self.registered.values()
                if user_id not in self.deactivated
            ]
        )

        populator.store = MagicMock()
        populator.store.get_user_by_external_id = AsyncMock(
            side_effect=lambda _idp, external_id: self.registered.get(external_id)
        )
        populator.store.get_user_by_id = AsyncMock(
            side_effect=lambda user_id: user_id if user_id in existing else None
        )
        populator.store.record_user_external_id = AsyncMock()
        populator.store.set_user_locked_status = AsyncMock()
        populator.store.get_user_locked_status = AsyncMock(
            side_effect=lambda user_id: user_id in locked
        )

        populator.api = MagicMock()
        populator.api.set_displayname = AsyncMock()
        populator.client = MagicMock()
        populator.client.post_json_get_json = AsyncMock(return_value={})

        hs.get_registration_handler.return_value.register_user = AsyncMock(
            side_effect=lambda localpart, default_display_name: mxid(localpart)
        )
        accounts = hs.get_deactivate_account_handler.return_value
        accounts.activate_account = AsyncMock()
        accounts.deactivate_account = AsyncMock()
        hs.get_device_handler.return_value.delete_all_devices_for_user = AsyncMock()
        hs.get_auth_handler.return_value.delete_access_tokens_for_user = AsyncMock()
        hs.get_pusherpool.return_value.delete_all_pushers_for_user = AsyncMock()

        for target in (
            patch.object(
                UserHelpers,
                "is_user_deactivated",
                AsyncMock(
                    side_effect=lambda _store, user: user in self.deactivated | parting
                ),
            ),
            patch.object(
                UserHelpers,
                "is_account_deactivated",
                AsyncMock(side_effect=lambda _store, user: user in self.deactivated),
            ),
            patch("connect.populator.populator.AudiencesBot"),
            patch("connect.populator.populator.create_requester"),
        ):
            target.start()
            self.addCleanup(target.stop)

        self.accounts = accounts
        self.hs = hs
        return populator

    def profile_writes(self, populator: Populator) -> list[dict]:
        return [
            call.kwargs
            for call in populator.db_pool.simple_upsert.await_args_list
            if call.kwargs["table"] == CONNECT_PROFILES_TABLE
        ]

    def assert_untouched(self, populator: Populator):
        populator.db_pool.simple_upsert.assert_not_awaited()
        self.hs.get_registration_handler.return_value.register_user.assert_not_awaited()
        self.accounts.activate_account.assert_not_awaited()
        self.accounts.deactivate_account.assert_not_awaited()
        populator.store.set_user_locked_status.assert_not_awaited()


class FlagsTestSuite(unittest.TestCase):
    def test_missing_access_flag_means_access(self):
        self.assertTrue(has_connect_access({"id": "1"}))

    def test_false_access_flag_means_no_access(self):
        self.assertFalse(has_connect_access({"id": "1", "connect_access": False}))

    def test_only_an_explicit_true_is_active(self):
        self.assertTrue(is_active({"active": True}))
        self.assertFalse(is_active({"active": False}))
        self.assertFalse(is_active({}))


class ActiveWithAccessTestSuite(ApplyUserTestCase):
    async def test_a_new_user_is_registered_and_linked(self):
        populator = self.build()

        reactivated = await populator.apply_user(scim_user("1"))

        self.assertFalse(reactivated)
        register = self.hs.get_registration_handler.return_value.register_user
        register.assert_awaited_once_with(localpart="u1", default_display_name="User 1")
        populator.store.record_user_external_id.assert_awaited_once_with(
            auth_provider="oidc-nitroid", external_id="1", user_id=mxid("u1")
        )

    async def test_an_account_that_already_has_the_localpart_is_linked(self):
        populator = self.build(existing={mxid("u1")})

        await populator.apply_user(scim_user("1"))

        self.hs.get_registration_handler.return_value.register_user.assert_not_awaited()
        populator.store.record_user_external_id.assert_awaited_once()

    async def test_the_profile_is_written_with_the_localpart(self):
        populator = self.build(registered={"1": mxid("jane")})

        await populator.apply_user(scim_user("1"))

        (write,) = self.profile_writes(populator)
        self.assertEqual(write["keyvalues"], {"user_id": "jane"})
        self.assertTrue(write["values"]["active"])
        self.assertEqual(
            json.loads(write["values"]["data"])["matrix_localpart"], "jane"
        )

    async def test_a_changed_display_name_is_updated(self):
        populator = self.build(
            registered={"1": mxid("jane")}, display_names={"jane": "Old Name"}
        )

        await populator.apply_user(scim_user("1", displayName="New Name"))

        populator.api.set_displayname.assert_awaited_once()
        self.assertEqual(populator.api.set_displayname.await_args.args[1], "New Name")

    async def test_an_unchanged_display_name_is_left_alone(self):
        populator = self.build(
            registered={"1": mxid("jane")}, display_names={"jane": "User 1"}
        )

        await populator.apply_user(scim_user("1"))

        populator.api.set_displayname.assert_not_awaited()

    async def test_a_deactivated_account_is_reactivated(self):
        populator = self.build(
            registered={"1": mxid("jane")}, deactivated={mxid("jane")}
        )

        reactivated = await populator.apply_user(scim_user("1"))

        self.assertTrue(reactivated)
        self.accounts.activate_account.assert_awaited_once_with(mxid("jane"))

    async def test_a_live_account_is_neither_reactivated_nor_locked(self):
        populator = self.build(registered={"1": mxid("jane")})

        reactivated = await populator.apply_user(scim_user("1"))

        self.assertFalse(reactivated)
        self.accounts.activate_account.assert_not_awaited()
        populator.store.set_user_locked_status.assert_not_awaited()

    async def test_regaining_access_unlocks_and_clears_the_revocation(self):
        populator = self.build(
            registered={"1": mxid("jane")},
            locked={mxid("jane")},
            revoked={mxid("jane")},
        )

        await populator.apply_user(scim_user("1"))

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("jane"), False
        )
        populator.db_pool.simple_delete.assert_awaited_once()

    async def test_a_lock_the_populator_did_not_set_is_left_alone(self):
        populator = self.build(registered={"1": mxid("jane")}, locked={mxid("jane")})

        await populator.apply_user(scim_user("1"))

        populator.store.set_user_locked_status.assert_not_awaited()


class ActiveWithoutAccessTestSuite(ApplyUserTestCase):
    async def test_a_live_account_has_sessions_ended_then_is_locked(self):
        populator = self.build(registered={"1": mxid("jane")})
        order = MagicMock()
        order.attach_mock(
            self.hs.get_device_handler.return_value.delete_all_devices_for_user,
            "devices",
        )
        order.attach_mock(
            self.hs.get_auth_handler.return_value.delete_access_tokens_for_user,
            "tokens",
        )
        order.attach_mock(
            self.hs.get_pusherpool.return_value.delete_all_pushers_for_user, "pushers"
        )
        order.attach_mock(populator.store.set_user_locked_status, "lock")

        await populator.apply_user(scim_user("1", connect_access=False))

        self.assertEqual(
            [c[0] for c in order.mock_calls], ["devices", "tokens", "pushers", "lock"]
        )
        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("jane"), True
        )
        self.accounts.deactivate_account.assert_not_awaited()

    async def test_the_revocation_is_recorded_before_the_lock(self):
        populator = self.build(registered={"1": mxid("jane")})
        order = MagicMock()
        order.attach_mock(populator.db_pool.simple_upsert, "upsert")
        order.attach_mock(populator.store.set_user_locked_status, "lock")

        await populator.apply_user(scim_user("1", connect_access=False))

        steps = [
            call[2].get("table", "lock") if call[0] == "upsert" else "lock"
            for call in order.mock_calls
        ]
        self.assertEqual(steps[-2:], [ACCESS_REVOCATIONS_TABLE, "lock"])

    async def test_an_account_already_revoked_and_locked_is_not_revoked_again(self):
        populator = self.build(
            registered={"1": mxid("jane")},
            locked={mxid("jane")},
            revoked={mxid("jane")},
        )

        await populator.apply_user(scim_user("1", connect_access=False))

        populator.store.set_user_locked_status.assert_not_awaited()

    async def test_a_revocation_whose_lock_never_landed_is_finished(self):
        populator = self.build(registered={"1": mxid("jane")}, revoked={mxid("jane")})

        await populator.apply_user(scim_user("1", connect_access=False))

        populator.store.set_user_locked_status.assert_awaited_once_with(
            mxid("jane"), True
        )

    async def test_a_user_never_registered_is_left_alone(self):
        populator = self.build()

        reactivated = await populator.apply_user(scim_user("1", connect_access=False))

        self.assertFalse(reactivated)
        self.assert_untouched(populator)

    async def test_a_deactivated_account_stays_deactivated(self):
        populator = self.build(
            registered={"1": mxid("jane")}, deactivated={mxid("jane")}
        )

        await populator.apply_user(scim_user("1", connect_access=False))

        self.assert_untouched(populator)

    async def test_a_failure_is_raised_so_the_queue_retries(self):
        populator = self.build(registered={"1": mxid("jane")})
        populator.store.set_user_locked_status.side_effect = RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            await populator.apply_user(scim_user("1", connect_access=False))


class InactiveTestSuite(ApplyUserTestCase):
    async def test_a_live_account_is_deactivated_and_its_profile_marked_inactive(self):
        populator = self.build(registered={"1": mxid("jane")})

        reactivated = await populator.apply_user(scim_user("1", active=False))

        self.assertFalse(reactivated)
        self.accounts.deactivate_account.assert_awaited_once()
        self.assertEqual(
            self.accounts.deactivate_account.await_args.args[0], mxid("jane")
        )
        (write,) = self.profile_writes(populator)
        self.assertFalse(write["values"]["active"])

    async def test_a_suspended_user_who_is_terminated_is_deactivated(self):
        populator = self.build(
            registered={"1": mxid("jane")},
            locked={mxid("jane")},
            revoked={mxid("jane")},
        )

        await populator.apply_user(scim_user("1", active=False, connect_access=False))

        self.accounts.deactivate_account.assert_awaited_once()

    async def test_an_account_already_deactivated_is_not_deactivated_again(self):
        populator = self.build(
            registered={"1": mxid("jane")}, deactivated={mxid("jane")}
        )

        await populator.apply_user(scim_user("1", active=False))

        self.accounts.deactivate_account.assert_not_awaited()

    async def test_a_reactivated_account_still_queued_for_parting_is_deactivated(self):
        populator = self.build(registered={"1": mxid("jane")}, parting={mxid("jane")})

        await populator.apply_user(scim_user("1", active=False))

        self.accounts.deactivate_account.assert_awaited_once()

    async def test_a_user_never_registered_is_left_alone_and_never_registered(self):
        populator = self.build()

        await populator.apply_user(scim_user("1", active=False))

        self.assert_untouched(populator)

    async def test_a_missing_active_flag_counts_as_inactive(self):
        populator = self.build(registered={"1": mxid("jane")})
        user = scim_user("1")
        del user["active"]

        await populator.apply_user(user)

        self.accounts.deactivate_account.assert_awaited_once()

    async def test_a_failed_deactivation_is_raised_so_the_queue_retries(self):
        populator = self.build(registered={"1": mxid("jane")})
        self.accounts.deactivate_account.side_effect = RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            await populator.apply_user(scim_user("1", active=False))


class AccountsMissingTestSuite(ApplyUserTestCase):
    async def test_lists_active_profiles_the_users_do_not_cover(self):
        populator = self.build(
            registered={"1": mxid("jane"), "2": mxid("omar")},
            active_profiles=["jane", "omar", "u3"],
        )

        missing = await populator.accounts_missing_from([scim_user("1")])

        self.assertEqual(missing, {"omar", "u3"})

    async def test_an_unregistered_user_covers_its_default_localpart(self):
        populator = self.build(active_profiles=["u3"])

        missing = await populator.accounts_missing_from([scim_user("3")])

        self.assertEqual(missing, set())

    async def test_lists_a_live_account_behind_an_inactive_profile(self):
        populator = self.build(registered={"1": mxid("jane"), "2": mxid("omar")})

        missing = await populator.accounts_missing_from([scim_user("1")])

        self.assertEqual(missing, {"omar"})

    async def test_leaves_out_a_deactivated_account(self):
        populator = self.build(
            registered={"1": mxid("jane"), "2": mxid("omar")},
            deactivated={mxid("omar")},
        )

        missing = await populator.accounts_missing_from([scim_user("1")])

        self.assertEqual(missing, set())

    async def test_reads_live_accounts_linked_to_the_idp_only(self):
        populator = self.build()

        await populator.accounts_missing_from([])

        query, idp_id = populator.db_pool.execute.await_args.args[1:]
        self.assertEqual(query, LIVE_ACCOUNTS_SQL)
        self.assertIn("e.auth_provider = ?", query)
        self.assertIn("u.deactivated = 0", query)
        self.assertEqual(idp_id, "oidc-nitroid")


class RequestRoomRecheckTestSuite(ApplyUserTestCase):
    async def test_sends_every_reactivated_user_in_one_request(self):
        populator = self.build()

        await populator.request_room_recheck([scim_user("1"), scim_user("2")])

        populator.client.post_json_get_json.assert_awaited_once()
        self.assertEqual(
            populator.client.post_json_get_json.await_args.kwargs["post_json"],
            {"users": ["1", "2"]},
        )

    async def test_sends_nothing_when_nobody_was_reactivated(self):
        populator = self.build()

        await populator.request_room_recheck([])

        populator.client.post_json_get_json.assert_not_awaited()

    async def test_a_failed_request_is_not_raised(self):
        populator = self.build()
        populator.client.post_json_get_json.side_effect = RuntimeError("boom")

        await populator.request_room_recheck([scim_user("1")])


class FakeResponse:
    """A response as the HTTP client's ``request`` returns it."""

    def __init__(self, code: int, phrase: bytes, body: bytes = b""):
        self.code = code
        self.phrase = phrase
        self.body = body

    def deliverBody(self, protocol):  # noqa: N802
        if self.body:
            protocol.dataReceived(self.body)
        protocol.connectionLost(Failure(ResponseDone()))


class RequestFullSyncTestSuite(ApplyUserTestCase):
    def build_with_response(self, response) -> Populator:
        populator = self.build()
        populator.client.request = AsyncMock(return_value=response)
        log_patch = patch("connect.populator.populator.log_event")
        self.log_event = log_patch.start()
        self.addCleanup(log_patch.stop)
        return populator

    def logged(self) -> list[str]:
        return [call.args[1] for call in self.log_event.call_args_list]

    async def test_asks_cpg_for_a_full_sync(self):
        # What CPG answers: 202 with no body.
        populator = self.build_with_response(FakeResponse(202, b"Accepted"))

        await populator.request_full_sync()

        populator.client.request.assert_awaited_once()
        request = populator.client.request.await_args
        self.assertEqual(
            request.args,
            ("POST", "http://audiences:3000/audiences/api/clients/sync"),
        )
        self.assertEqual(
            request.kwargs["headers"].getRawHeaders("Authorization"), ["Bearer token"]
        )
        self.assertEqual(self.logged(), ["Requested full sync from CPG"])

    async def test_an_answer_with_a_body_is_also_a_success(self):
        populator = self.build_with_response(FakeResponse(202, b"Accepted", b"queued"))

        await populator.request_full_sync()

        self.assertEqual(self.logged(), ["Requested full sync from CPG"])

    async def test_an_error_status_is_logged_as_a_failure(self):
        populator = self.build_with_response(FakeResponse(404, b"Not Found"))

        await populator.request_full_sync()

        self.assertEqual(self.logged(), ["Could not request full sync from CPG"])
        self.assertIn("404", self.log_event.call_args.kwargs["error"])

    async def test_a_failed_request_is_not_raised(self):
        populator = self.build_with_response(None)
        populator.client.request.side_effect = RuntimeError("boom")

        await populator.request_full_sync()

        self.assertEqual(self.logged(), ["Could not request full sync from CPG"])
