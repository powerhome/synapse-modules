"""Tests for AudiencesMembershipHandler."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import HttpResponseException, SynapseError
from synapse.types import UserID

from connect.audiences.audiences_membership_handler import AudiencesMembershipHandler
from connect.audiences.errors import CannotAddError

ROOM = "!room:localhost"
ALICE = UserID.from_string("@alice:localhost")
BOB = UserID.from_string("@bob:localhost")
MODULE = "connect.audiences.audiences_membership_handler"


class HandlerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hs = MagicMock()
        db_pool = self.hs.get_datastores.return_value.main.db_pool
        self.identities = [(ALICE.to_string(), "a-sub"), (BOB.to_string(), "b-sub")]

        async def select(_table, iterable, **_kwargs):
            return [row for row in self.identities if row[0] in iterable]

        db_pool.simple_select_many_batch = AsyncMock(side_effect=select)
        self.put = self.hs.get_simple_http_client.return_value.put_json = AsyncMock(
            return_value={"count": 1}
        )
        archive = patch(f"{MODULE}.ArchiveRoomStore").start()
        self.is_archived = archive.return_value.is_archived = AsyncMock(
            return_value=False
        )
        people = patch(f"{MODULE}.PeopleConversationStore").start()
        self.is_people = people.return_value.is_people_conversation = AsyncMock(
            return_value=False
        )
        self.addCleanup(patch.stopall)
        self.handler = AudiencesMembershipHandler(self.hs, "hs_token", "oidc-nitro")

    def body(self):
        return self.put.await_args.kwargs["json_body"]


class AddAllOrNoneTestSuite(HandlerTestCase):
    async def test_asks_cpg_to_be_strict(self):
        await self.handler.add_all_or_none(ROOM, [ALICE, BOB])

        body = self.body()
        self.assertEqual(sorted(body.pop("user_subs")), ["a-sub", "b-sub"])
        self.assertEqual(
            body, {"room_mxid": ROOM, "membership_action": "invite", "strict": True}
        )

    async def assert_refused_without_asking_cpg(self, *users):
        with self.assertRaises(CannotAddError):
            await self.handler.add_all_or_none(ROOM, list(users))

        self.put.assert_not_awaited()

    async def test_refuses_an_archived_room(self):
        self.is_archived.return_value = True

        await self.assert_refused_without_asking_cpg(ALICE)

    async def test_refuses_a_people_conversation(self):
        self.is_people.return_value = True

        await self.assert_refused_without_asking_cpg(ALICE)

    async def test_refuses_everyone_if_one_has_no_identity(self):
        self.identities = [(ALICE.to_string(), "a-sub")]

        await self.assert_refused_without_asking_cpg(ALICE, BOB)

    async def test_a_422_means_cpg_would_not_keep_them(self):
        self.put.side_effect = HttpResponseException(422, "no", b"")

        with self.assertRaises(CannotAddError):
            await self.handler.add_all_or_none(ROOM, [ALICE])

    async def test_any_other_error_is_not_a_refusal(self):
        for error in (
            HttpResponseException(500, "oops", b""),
            HttpResponseException(404, "gone", b""),
            ConnectionError("down"),
        ):
            self.put.side_effect = error

            with self.assertRaises(type(error)):
                await self.handler.add_all_or_none(ROOM, [ALICE])


class UpdateTestSuite(HandlerTestCase):
    """The lenient path other callers rely on is unchanged."""

    async def test_is_not_strict(self):
        await self.handler.update(ROOM, [ALICE], "invite")

        self.assertEqual(
            self.body(),
            {"room_mxid": ROOM, "user_subs": ["a-sub"], "membership_action": "invite"},
        )

    async def test_returns_what_cpg_answers(self):
        self.assertEqual(
            await self.handler.update(ROOM, [ALICE], "leave"), {"count": 1}
        )

    async def test_skips_users_without_an_identity(self):
        self.identities = [(ALICE.to_string(), "a-sub")]

        await self.handler.update(ROOM, [ALICE, BOB], "invite")

        self.assertEqual(self.body()["user_subs"], ["a-sub"])

    async def test_sends_every_identity_of_a_user(self):
        self.identities = [(ALICE.to_string(), "a-sub"), (ALICE.to_string(), "old-sub")]

        await self.handler.update(ROOM, [ALICE], "invite")

        self.assertEqual(sorted(self.body()["user_subs"]), ["a-sub", "old-sub"])

    async def test_asks_nothing_when_there_is_nobody_or_the_room_is_archived(self):
        self.assertEqual(await self.handler.update(ROOM, [], "invite"), {})
        self.is_archived.return_value = True
        self.assertEqual(await self.handler.update(ROOM, [ALICE], "invite"), {})

        self.put.assert_not_awaited()

    async def test_turns_a_cpg_error_into_a_synapse_error(self):
        self.put.side_effect = HttpResponseException(500, "oops", b"")

        with self.assertRaises(SynapseError):
            await self.handler.update(ROOM, [ALICE], "invite")
