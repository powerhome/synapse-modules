"""Tests for MentionInviteChecker: mentioned people join before the message is saved."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import AuthError, EventSizeError, SynapseError
from synapse.events import make_event_from_dict
from synapse.module_api import NOT_SPAM

from connect.audiences.errors import CannotAddError
from connect.mention_invites.checker import (
    MAX_ADDED_PER_MESSAGE,
    PERMANENT,
    TEMPORARY,
    MentionInviteChecker,
)

ROOM = "!room:localhost"
SENDER = "@sender:localhost"
OUTSIDER = "@outsider:localhost"
SECOND_OUTSIDER = "@second_outsider:localhost"
MEMBER = "@member:localhost"
INVITEE = "@invitee:localhost"
BANNED = "@banned:localhost"
BOT = "@connect_bot:localhost"

CONFIG = {
    "hs_token": "hs_token",
    "idp_id": "nitro",
    "bot_user_ids": [BOT, "@audiences_bot:localhost"],
}


async def asyncio_deadline(_reactor, seconds, work):
    return await asyncio.wait_for(asyncio.shield(work()), seconds)


def message(content, sender=SENDER, device_id="DEVICE", event_type="m.room.message"):
    return make_event_from_dict(
        {
            "type": event_type,
            "room_id": ROOM,
            "sender": sender,
            "content": content,
            "event_id": "$message",
            "origin_server_ts": 0,
        },
        internal_metadata_dict={"device_id": device_id} if device_id else {},
    )


def mentioning(*user_ids):
    return {
        "msgtype": "m.text",
        "body": "hello",
        "m.mentions": {"user_ids": list(user_ids)},
    }


def state_event(event_type, state_key, content):
    return make_event_from_dict(
        {
            "type": event_type,
            "state_key": state_key,
            "room_id": ROOM,
            "sender": SENDER,
            "content": content,
            "event_id": f"${event_type}:{state_key}",
            "origin_server_ts": 0,
        },
    )


class Room:
    """A checker in front of one room, recording what it does in order."""

    def __init__(self, join_rule="public", visibility="world_readable", members=None):
        self.memberships = {
            SENDER: "join",
            MEMBER: "join",
            INVITEE: "invite",
            BANNED: "ban",
        } | (members or {})
        self.join_rule = join_rule
        self.visibility = visibility
        self.steps = []
        self.now = 100.0

        self.api = MagicMock()
        self.api.is_mine.side_effect = lambda user_id: user_id.endswith(":localhost")
        self.api.get_room_state = AsyncMock(side_effect=self._state)
        hs = self.api._hs
        hs.get_clock.return_value.time.side_effect = lambda: self.now
        self.auth = hs.get_event_auth_handler.return_value
        self.auth.check_auth_rules_from_context = AsyncMock()
        self.members_handler = hs.get_room_member_handler.return_value
        self.members_handler.update_membership = AsyncMock(side_effect=self._join)

        self.eligibility = MagicMock()
        self.eligibility.verify = AsyncMock(
            side_effect=lambda users: self.steps.append(("verify", list(users)))
        )
        self.audiences = MagicMock()
        self.audiences.add_all_or_none = AsyncMock(
            side_effect=lambda room, users: self.steps.append(
                ("cpg", [user.to_string() for user in users])
            )
        )
        patcher = patch(
            "connect.mention_invites.checker.validate_event_for_room_version"
        )
        self.validate = patcher.start()
        self.stop = patcher.stop
        self.checker = MentionInviteChecker(
            self.api, CONFIG, self.audiences, self.eligibility, asyncio_deadline
        )

    async def _state(self, _room_id, wanted):
        state = {
            ("m.room.join_rules", ""): {"join_rule": self.join_rule},
            ("m.room.history_visibility", ""): {"history_visibility": self.visibility},
        }
        for user_id, membership in self.memberships.items():
            state[("m.room.member", user_id)] = {"membership": membership}
        # Only what was asked for, as Synapse does.
        return {key: state_event(*key, state[key]) for key in wanted if key in state}

    async def _join(self, requester, target, room_id, action, ratelimit):
        assert requester.user == target and action == "join" and not ratelimit
        self.steps.append(("join", target.to_string()))

    async def check(self, content, **kwargs):
        return await self.checker.check_event_for_spam(message(content, **kwargs))

    @property
    def joined(self):
        return [detail for step, detail in self.steps if step == "join"]


class RoomTestCase(unittest.IsolatedAsyncioTestCase):
    """Builds rooms and undoes their patches."""

    def room(self, **kwargs):
        room = Room(**kwargs)
        self.addCleanup(room.stop)
        return room

    def assert_nobody_added(self, room):
        self.assertEqual(room.joined, [])
        room.audiences.add_all_or_none.assert_not_awaited()


class AddTestSuite(RoomTestCase):
    """A member's mention adds the non-members, then lets the message through."""

    async def test_adds_a_non_member_and_allows_the_message(self):
        room = self.room()

        self.assertEqual(await room.check(mentioning(OUTSIDER)), NOT_SPAM)

        self.assertEqual(room.joined, [OUTSIDER])

    async def test_verifies_then_tells_cpg_then_joins(self):
        room = self.room()

        await room.check(mentioning(OUTSIDER, SECOND_OUTSIDER))

        both = [OUTSIDER, SECOND_OUTSIDER]
        self.assertEqual(
            room.steps,
            [
                ("verify", both),
                ("cpg", both),
                ("join", OUTSIDER),
                ("join", SECOND_OUTSIDER),
            ],
        )

    async def test_adds_someone_invited_but_not_joined(self):
        # They aren't notified either until they join.
        room = self.room()

        await room.check(mentioning(INVITEE))

        self.assertEqual(room.joined, [INVITEE])

    async def test_adds_back_someone_who_left(self):
        room = self.room(members={OUTSIDER: "leave"})

        await room.check(mentioning(OUTSIDER))

        self.assertEqual(room.joined, [OUTSIDER])

    async def test_adds_only_the_non_members(self):
        room = self.room()

        await room.check(mentioning(MEMBER, OUTSIDER, SENDER, BOT, OUTSIDER))

        self.assertEqual(room.joined, [OUTSIDER])

    async def test_a_malformed_mention_does_not_block_the_valid_ones(self):
        room = self.room()

        await room.check(mentioning("not-a-user-id", 7, ["x"], OUTSIDER))

        self.assertEqual(room.joined, [OUTSIDER])

    async def test_adds_as_many_as_the_cap_allows(self):
        room = self.room()
        users = [f"@u{i}:localhost" for i in range(MAX_ADDED_PER_MESSAGE)]

        self.assertEqual(await room.check(mentioning(*users)), NOT_SPAM)

        self.assertEqual(room.joined, users)

    async def test_members_do_not_count_towards_the_cap(self):
        users = [f"@u{i}:localhost" for i in range(MAX_ADDED_PER_MESSAGE + 5)]
        room = self.room(members=dict.fromkeys(users, "join"))

        self.assertEqual(await room.check(mentioning(*users, OUTSIDER)), NOT_SPAM)

        self.assertEqual(room.joined, [OUTSIDER])

    async def test_warns_when_the_history_hides_the_message_from_them(self):
        for visibility in ("joined", "invited"):
            room = self.room(visibility=visibility)

            with self.assertLogs("connect.mention_invites.checker", "WARNING") as logs:
                self.assertEqual(await room.check(mentioning(OUTSIDER)), NOT_SPAM)

            self.assertIn("can't read the message", logs.output[0])


class NoAddTestSuite(RoomTestCase):
    """Everything else goes through untouched."""

    async def assert_untouched(self, room, content, lookup=False, **kwargs):
        self.assertEqual(await room.check(content, **kwargs), NOT_SPAM)

        self.assert_nobody_added(room)
        self.assertEqual(room.api.get_room_state.await_count, 1 if lookup else 0)

    async def test_a_message_without_mentions_looks_nothing_up(self):
        await self.assert_untouched(self.room(), {"msgtype": "m.text", "body": "hello"})

    async def test_an_at_room_mention_looks_nothing_up(self):
        content = {"msgtype": "m.text", "body": "@room", "m.mentions": {"room": True}}

        await self.assert_untouched(self.room(), content)

    async def test_malformed_mentions_look_nothing_up(self):
        for mentions in (None, [], "x", {"user_ids": "x"}, {"user_ids": {"a": 1}}):
            content = {"msgtype": "m.text", "body": "hi", "m.mentions": mentions}

            await self.assert_untouched(self.room(), content)

    async def test_mentioning_only_yourself_and_bots_looks_nothing_up(self):
        await self.assert_untouched(self.room(), mentioning(SENDER, BOT))

    async def test_a_message_from_v2_is_untouched(self):
        # The bridge sends as an appservice, so its events carry no device. V2
        # adds the people it mentions with its own republish (JEDI-1130).
        await self.assert_untouched(self.room(), mentioning(OUTSIDER), device_id=None)

    async def test_a_remote_sender_is_ignored(self):
        await self.assert_untouched(
            self.room(), mentioning(OUTSIDER), sender="@someone:elsewhere"
        )

    async def test_an_edit(self):
        content = mentioning(OUTSIDER) | {
            "m.new_content": mentioning(OUTSIDER),
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"},
        }

        await self.assert_untouched(self.room(), content)

    async def test_another_event_type(self):
        await self.assert_untouched(
            self.room(), mentioning(OUTSIDER), event_type="m.reaction"
        )

    async def test_mentioning_only_members(self):
        await self.assert_untouched(self.room(), mentioning(MEMBER), lookup=True)

    async def test_a_private_room(self):
        room = self.room(join_rule="invite")

        await self.assert_untouched(room, mentioning(OUTSIDER), lookup=True)

    async def test_a_sender_who_is_not_joined(self):
        room = self.room(members={SENDER: "leave"})

        await self.assert_untouched(room, mentioning(OUTSIDER), lookup=True)

    async def test_a_message_the_auth_rules_would_reject(self):
        # Synapse gives its own error afterwards; nobody may be added for it.
        room = self.room()
        room.auth.check_auth_rules_from_context.side_effect = AuthError(403, "no")

        await self.assert_untouched(room, mentioning(OUTSIDER), lookup=True)

    async def test_a_message_that_is_too_large(self):
        room = self.room()
        room.validate.side_effect = EventSizeError("too big", unpersistable=True)

        await self.assert_untouched(room, mentioning(OUTSIDER), lookup=True)


class RejectionTestSuite(RoomTestCase):
    """A message that can't add everyone it mentions isn't saved."""

    async def test_someone_ineligible_blocks_it_and_adds_nobody(self):
        room = self.room()
        room.eligibility.verify.side_effect = CannotAddError("deactivated")

        verdict = await room.check(mentioning(OUTSIDER, SECOND_OUTSIDER))

        self.assertEqual(verdict, PERMANENT)
        self.assert_nobody_added(room)

    async def test_someone_banned_blocks_it_and_adds_nobody(self):
        room = self.room()

        self.assertEqual(await room.check(mentioning(OUTSIDER, BANNED)), PERMANENT)

        self.assert_nobody_added(room)

    async def test_more_people_than_the_cap_blocks_it_and_adds_nobody(self):
        room = self.room()
        users = [f"@u{i}:localhost" for i in range(MAX_ADDED_PER_MESSAGE + 1)]

        self.assertEqual(await room.check(mentioning(*users)), PERMANENT)

        self.assert_nobody_added(room)
        room.eligibility.verify.assert_not_awaited()

    async def test_someone_cpg_would_not_keep_blocks_it(self):
        room = self.room()
        room.audiences.add_all_or_none.side_effect = CannotAddError("outside scope")

        self.assertEqual(await room.check(mentioning(OUTSIDER)), PERMANENT)

        self.assertEqual(room.joined, [])

    async def test_a_cpg_failure_is_temporary_and_joins_nobody(self):
        for error in (ConnectionError("down"), SynapseError(502, "bad gateway")):
            room = self.room()
            room.audiences.add_all_or_none.side_effect = error

            self.assertEqual(await room.check(mentioning(OUTSIDER)), TEMPORARY)

            self.assertEqual(room.joined, [])

    async def test_a_failed_join_is_temporary(self):
        room = self.room()
        room.members_handler.update_membership.side_effect = AuthError(403, "no")

        self.assertEqual(await room.check(mentioning(OUTSIDER)), TEMPORARY)

    async def test_running_out_of_time_is_temporary(self):
        room = self.room()

        async def never(*_args):
            await asyncio.sleep(60)

        room.audiences.add_all_or_none.side_effect = never

        with patch("connect.mention_invites.checker.DEADLINE_SECONDS", 0.01):
            self.assertEqual(await room.check(mentioning(OUTSIDER)), TEMPORARY)

        self.assertEqual(room.joined, [])

    async def test_joins_nobody_else_once_the_message_was_rejected_for_time(self):
        room = self.room()

        async def slow_join(target, **_kwargs):
            room.steps.append(("join", target.to_string()))
            room.now += 7

        room.members_handler.update_membership.side_effect = slow_join

        verdict = await room.check(mentioning(OUTSIDER, SECOND_OUTSIDER))

        self.assertEqual(verdict, TEMPORARY)
        self.assertEqual(room.joined, [OUTSIDER])

    async def test_an_unexpected_error_is_temporary_rather_than_a_500(self):
        room = self.room()
        room.api.get_room_state.side_effect = RuntimeError("boom")

        with self.assertLogs("connect.mention_invites.checker", "ERROR"):
            self.assertEqual(await room.check(mentioning(OUTSIDER)), TEMPORARY)

        self.assert_nobody_added(room)

    async def test_the_codes_are_the_ones_clients_look_for(self):
        self.assertEqual(PERMANENT.value, "M_UNABLE_TO_GRANT_JOIN")
        self.assertEqual(TEMPORARY.value, "M_UNABLE_TO_AUTHORISE_JOIN")
