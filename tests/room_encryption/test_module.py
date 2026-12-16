"""Tests for the room encryption module."""

import unittest
from unittest.mock import MagicMock, Mock, patch

from synapse.api.constants import EventTypes
from synapse.api.errors import Codes
from synapse.module_api import NOT_SPAM
from synapse.types import UserID

from connect.room_encryption import (
    DROPPED_ENCRYPTION_MARKER,
    RULE_CREATE_ROOM_INITIAL_STATE,
    RULE_ENCRYPTED_EVENT,
    RULE_ENCRYPTION_STATE,
    Module,
)

LOGGER = "connect.room_encryption"

ROOM_ID = "!room:localhost"
NEW_ROOM_ID = "!new:localhost"
USER_ID = "@user:localhost"
ROOM_ADMIN_ID = "@room_admin:localhost"
SERVER_ADMIN_ID = "@server_admin:localhost"
CONNECT_BOT_ID = "@connect_bot:localhost"
AUDIENCES_BOT_ID = "@audiences_bot:localhost"
BRIDGE_PUPPET_ID = (
    "@Q2F7tTr2VmFKRSxvYomBUv6a7d8DmEjWcfSbF6x9zcfNB2cJQc8fAKxAYHQBsUtD:localhost"
)

# The spam check doesn't know about power levels or bots: nobody may send these.
SENDERS = [
    USER_ID,
    ROOM_ADMIN_ID,
    SERVER_ADMIN_ID,
    CONNECT_BOT_ID,
    AUDIENCES_BOT_ID,
    BRIDGE_PUPPET_ID,
]

ENCRYPTION_CONTENT = {"algorithm": "m.megolm.v1.aes-sha2"}


def mock_event(event_type: str, sender: str = USER_ID, state_key=None, content=None):
    event = Mock()
    event.type = event_type
    event.room_id = ROOM_ID
    event.sender = sender
    event.state_key = state_key
    event.content = content or {}
    return event


def mock_requester(user_id: str = USER_ID):
    requester = Mock()
    requester.user = UserID.from_string(user_id)
    return requester


def create_room_request(*initial_state):
    return {
        "name": "A room",
        "preset": "private_chat",
        "initial_state": list(initial_state),
    }


ENCRYPTION_ENTRY = {
    "type": "m.room.encryption",
    "state_key": "",
    "content": ENCRYPTION_CONTENT,
}
NAME_ENTRY = {"type": "m.room.name", "state_key": "", "content": {"name": "A room"}}
TOPIC_ENTRY = {"type": "m.room.topic", "content": {"topic": "Things"}}

# Everything Connect clients, bots and bridges send must keep working (AC 5).
ALLOWED_EVENTS = {
    "message": mock_event(
        EventTypes.Message, content={"msgtype": "m.text", "body": "hi"}
    ),
    "edit": mock_event(
        EventTypes.Message,
        content={
            "msgtype": "m.text",
            "body": "* hi",
            "m.new_content": {"msgtype": "m.text", "body": "hi"},
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"},
        },
    ),
    "reaction": mock_event(EventTypes.Reaction),
    "redaction": mock_event(EventTypes.Redaction),
    "name": mock_event(EventTypes.Name, state_key=""),
    "topic": mock_event(EventTypes.Topic, state_key=""),
    "avatar": mock_event(EventTypes.RoomAvatar, state_key=""),
    "member": mock_event(EventTypes.Member, state_key=USER_ID),
    "power levels": mock_event(EventTypes.PowerLevels, state_key=""),
    # Power levels that name the encryption event are still just power levels.
    "power levels naming encryption": mock_event(
        EventTypes.PowerLevels,
        state_key="",
        content={"events": {"m.room.encryption": 100}},
    ),
    "join rules": mock_event(EventTypes.JoinRules, state_key=""),
    "history visibility": mock_event(EventTypes.RoomHistoryVisibility, state_key=""),
    "tombstone": mock_event(EventTypes.Tombstone, state_key=""),
    "room created": mock_event("com.powerhrg.room.created", state_key=""),
    "broadcast updated": mock_event("com.powerhrg.broadcast.updated", state_key=""),
    "room unbridged": mock_event("com.powerhrg.room.unbridged", state_key=""),
    "notification preference": mock_event(
        "com.powerhrg.connect.notification_preference", state_key=USER_ID
    ),
}


class ModuleTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Module appends to a process-wide list; keep each test's own.
        self.after_create_room_callbacks = []
        patcher = patch(
            "connect.room_encryption.after_create_room_callbacks",
            self.after_create_room_callbacks,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.api = MagicMock()
        self.api.worker_name = None
        self.module = Module({}, self.api)


class RegistrationTestSuite(ModuleTestCase):
    def test_registers_the_spam_check(self):
        self.api.register_spam_checker_callbacks.assert_called_once_with(
            check_event_for_spam=self.module.check_event_for_spam
        )

    def test_registers_on_create_room(self):
        self.api.register_third_party_rules_callbacks.assert_called_once_with(
            on_create_room=self.module.on_create_room
        )

    def test_registers_after_create_room(self):
        self.assertEqual(
            self.after_create_room_callbacks, [self.module.after_create_room]
        )

    def test_registers_on_workers_too(self):
        api = MagicMock()
        api.worker_name = "event_creator1"

        Module({}, api)

        api.register_spam_checker_callbacks.assert_called_once()
        api.register_third_party_rules_callbacks.assert_called_once()

    def test_loads_without_a_config(self):
        Module(None, MagicMock())


class EncryptionStateTestSuite(ModuleTestCase):
    """AC 1: no one can give an existing room an encryption event."""

    async def test_refuses_m_room_encryption_from_any_sender(self):
        for sender in SENDERS:
            for state_key in ["", "anything"]:
                with self.subTest(sender=sender, state_key=state_key):
                    event = mock_event(
                        EventTypes.RoomEncryption,
                        sender=sender,
                        state_key=state_key,
                        content=ENCRYPTION_CONTENT,
                    )

                    with self.assertLogs(LOGGER, level="WARNING") as logs:
                        result = await self.module.check_event_for_spam(event)

                    self.assertEqual(result, Codes.FORBIDDEN)
                    self.assertEqual(
                        logs.output,
                        [
                            f"WARNING:{LOGGER}:Refused room encryption: "
                            f"rule={RULE_ENCRYPTION_STATE} room_id={ROOM_ID} "
                            f"sender={sender}"
                        ],
                    )

    async def test_refuses_m_room_encryption_whatever_its_content(self):
        for content in [ENCRYPTION_CONTENT, {}, {"algorithm": "anything"}]:
            with self.subTest(content=content):
                event = mock_event(
                    EventTypes.RoomEncryption, state_key="", content=content
                )

                with self.assertLogs(LOGGER, level="WARNING"):
                    result = await self.module.check_event_for_spam(event)

                self.assertEqual(result, Codes.FORBIDDEN)


class EncryptedEventTestSuite(ModuleTestCase):
    """AC 3: no encrypted message is accepted, in any room."""

    async def test_refuses_m_room_encrypted_from_any_sender(self):
        for sender in SENDERS:
            with self.subTest(sender=sender):
                event = mock_event(
                    EventTypes.Encrypted,
                    sender=sender,
                    content={"algorithm": "m.megolm.v1.aes-sha2", "ciphertext": "x"},
                )

                with self.assertLogs(LOGGER, level="WARNING") as logs:
                    result = await self.module.check_event_for_spam(event)

                self.assertEqual(result, Codes.FORBIDDEN)
                self.assertEqual(
                    logs.output,
                    [
                        f"WARNING:{LOGGER}:Refused room encryption: "
                        f"rule={RULE_ENCRYPTED_EVENT} room_id={ROOM_ID} "
                        f"sender={sender}"
                    ],
                )

    async def test_refuses_without_looking_at_the_room(self):
        # The refusal can't depend on whether the room already holds an
        # m.room.encryption event: the module never reads room state.
        with self.assertLogs(LOGGER, level="WARNING"):
            await self.module.check_event_for_spam(mock_event(EventTypes.Encrypted))

        # Only the two registrations from Module.__init__: no store, no API reads.
        self.assertEqual(
            [name for name, _args, _kwargs in self.api.method_calls],
            ["register_spam_checker_callbacks", "register_third_party_rules_callbacks"],
        )


class AllowedEventsTestSuite(ModuleTestCase):
    """AC 5: nothing else is refused."""

    async def test_allows_everything_else(self):
        for name, event in ALLOWED_EVENTS.items():
            with self.subTest(event=name):
                with self.assertNoLogs(LOGGER, level="WARNING"):
                    result = await self.module.check_event_for_spam(event)

                self.assertEqual(result, NOT_SPAM)


class CreateRoomTestSuite(ModuleTestCase):
    """AC 2: a room asked for with encryption is created without it."""

    async def test_drops_encryption_from_initial_state(self):
        request = create_room_request(NAME_ENTRY, ENCRYPTION_ENTRY, TOPIC_ENTRY)

        with self.assertNoLogs(LOGGER, level="WARNING"):
            await self.module.on_create_room(mock_requester(), request, False)

        self.assertEqual(request["initial_state"], [NAME_ENTRY, TOPIC_ENTRY])
        self.assertIs(request[DROPPED_ENCRYPTION_MARKER], True)
        self.assertEqual(request["name"], "A room")
        self.assertEqual(request["preset"], "private_chat")

    async def test_drops_every_encryption_entry(self):
        other_key = {**ENCRYPTION_ENTRY, "state_key": "anything"}
        request = create_room_request(ENCRYPTION_ENTRY, other_key)

        await self.module.on_create_room(mock_requester(), request, True)

        self.assertEqual(request["initial_state"], [])

    async def test_leaves_a_request_without_encryption_alone(self):
        for request in [
            {"name": "A room"},
            create_room_request(),
            create_room_request(NAME_ENTRY, TOPIC_ENTRY),
        ]:
            with self.subTest(request=request):
                expected = {
                    k: list(v) if isinstance(v, list) else v for k, v in request.items()
                }

                await self.module.on_create_room(mock_requester(), request, False)

                self.assertEqual(request, expected)

    async def test_leaves_malformed_initial_state_for_synapse(self):
        for initial_state in [None, "m.room.encryption", {"type": "m.room.encryption"}]:
            with self.subTest(initial_state=initial_state):
                request = {"initial_state": initial_state}

                await self.module.on_create_room(mock_requester(), request, False)

                self.assertEqual(request, {"initial_state": initial_state})

    async def test_skips_malformed_entries(self):
        request = create_room_request(
            "m.room.encryption", {"content": {}}, ENCRYPTION_ENTRY
        )

        await self.module.on_create_room(mock_requester(), request, False)

        self.assertEqual(
            request["initial_state"], ["m.room.encryption", {"content": {}}]
        )

    async def test_never_fails_the_room_creation(self):
        request = MagicMock()
        request.get.side_effect = RuntimeError("boom")

        with self.assertLogs(LOGGER, level="ERROR") as logs:
            await self.module.on_create_room(mock_requester(), request, False)

        self.assertIn(
            "Could not check a createRoom request for encryption", logs.output[0]
        )


class AfterCreateRoomTestSuite(ModuleTestCase):
    """AC 4: the dropped encryption is logged with the new room's id."""

    async def test_logs_the_refusal_with_the_room_id(self):
        request = create_room_request(ENCRYPTION_ENTRY)
        await self.module.on_create_room(mock_requester(), request, False)

        with self.assertLogs(LOGGER, level="WARNING") as logs:
            await self.module.after_create_room(
                UserID.from_string(USER_ID), NEW_ROOM_ID, request
            )

        self.assertEqual(
            logs.output,
            [
                f"WARNING:{LOGGER}:Refused room encryption: "
                f"rule={RULE_CREATE_ROOM_INITIAL_STATE} room_id={NEW_ROOM_ID} "
                f"sender={USER_ID}"
            ],
        )
        self.assertNotIn(DROPPED_ENCRYPTION_MARKER, request)

    async def test_logs_nothing_when_nothing_was_dropped(self):
        with self.assertNoLogs(LOGGER, level="WARNING"):
            await self.module.after_create_room(
                UserID.from_string(USER_ID),
                NEW_ROOM_ID,
                create_room_request(NAME_ENTRY),
            )

    async def test_never_fails_the_room_creation(self):
        with self.assertLogs(LOGGER, level="ERROR"):
            await self.module.after_create_room(
                UserID.from_string(USER_ID), NEW_ROOM_ID, None
            )


if __name__ == "__main__":
    unittest.main()
