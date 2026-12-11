"""Tests for the people conversations module's createRoom hooks."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import StoreError
from synapse.types import UserID

from connect.people_conversations import Module

CREATOR = "@me:powerhrg.com"
BOB = "@bob:powerhrg.com"
CAROL = "@carol:powerhrg.com"
ROOM_ID = "!group:powerhrg.com"


def make_module():
    module = Module.__new__(Module)
    module.db_pool = MagicMock()
    module.store = MagicMock()
    module.store.store_draft_people_conversation = AsyncMock()
    module.store.delete_draft_people_conversation = AsyncMock()
    module.store.set_people_conversation_id = AsyncMock()
    module.account_data_handler = MagicMock()
    module.account_data_handler.append_m_direct_account_data_for_user = AsyncMock()
    return module


@patch(
    "connect.people_conversations.UserHelpers.get_deactivated_users",
    AsyncMock(return_value=set()),
)
class BeforeCreateRoomTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_a_creator_named_among_the_invitees_is_not_invited(self):
        module = make_module()
        config = {"is_direct": True, "invite": [BOB, CAROL, CREATOR]}

        await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(config["invite"], [BOB, CAROL])
        module.store.store_draft_people_conversation.assert_awaited_once_with(
            CREATOR, BOB, [CREATOR, BOB, CAROL]
        )

    async def test_a_creator_named_first_leaves_the_next_person_as_the_dm_partner(self):
        module = make_module()
        config = {"is_direct": True, "invite": [CREATOR, BOB]}

        await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(config["invite"], [BOB])
        module.store.store_draft_people_conversation.assert_awaited_once_with(
            CREATOR, BOB, [CREATOR, BOB]
        )

    async def test_a_person_named_twice_is_invited_once(self):
        module = make_module()
        config = {"is_direct": True, "invite": [BOB, BOB, CAROL]}

        await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(config["invite"], [BOB, CAROL])
        module.store.store_draft_people_conversation.assert_awaited_once_with(
            CREATOR, BOB, [CREATOR, BOB, CAROL]
        )

    async def test_a_conversation_naming_only_its_creator_is_refused(self):
        module = make_module()
        config = {"is_direct": True, "invite": [CREATOR]}

        with self.assertRaises(StoreError) as refused:
            await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(refused.exception.code, 400)
        module.store.store_draft_people_conversation.assert_not_awaited()

    async def test_a_conversation_naming_its_creator_twice_is_refused(self):
        module = make_module()
        config = {"is_direct": True, "invite": [CREATOR, CREATOR]}

        with self.assertRaises(StoreError) as refused:
            await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(refused.exception.code, 400)
        module.store.store_draft_people_conversation.assert_not_awaited()

    async def test_a_direct_room_inviting_no_one_is_left_as_it_was(self):
        module = make_module()
        config = {"is_direct": True}

        await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(config, {"is_direct": True})
        module.store.store_draft_people_conversation.assert_not_awaited()

    async def test_a_room_that_is_not_direct_keeps_its_invite_list(self):
        module = make_module()
        config = {"invite": [BOB, CREATOR]}

        await module.before_create_room(UserID.from_string(CREATOR), config)

        self.assertEqual(config["invite"], [BOB, CREATOR])
        module.store.store_draft_people_conversation.assert_not_awaited()


@patch(
    "connect.people_conversations.UserHelpers.get_deactivated_users",
    AsyncMock(return_value=set()),
)
class AfterCreateRoomTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_a_creator_named_among_the_invitees_is_recorded_once(self):
        module = make_module()
        creator = UserID.from_string(CREATOR)
        config = {"is_direct": True, "invite": [CREATOR, BOB, CAROL]}
        await module.before_create_room(creator, config)

        await module.after_create_room(creator, ROOM_ID, config)

        module.store.set_people_conversation_id.assert_awaited_once_with(
            [CREATOR, BOB, CAROL], ROOM_ID
        )
        module.account_data_handler.append_m_direct_account_data_for_user.assert_awaited_once_with(
            CREATOR, BOB, ROOM_ID
        )
