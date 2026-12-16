"""Room encryption module.

Connect has no end-to-end encryption, so no Connect client can read an
m.room.encrypted message: it never shows for anyone, while the room still bolds
and notifies. This module keeps rooms from becoming encrypted and refuses
encrypted messages, so a sender gets an error instead (JEDI-1167).

- An m.room.encryption state event is refused, whoever sends it.
- An m.room.encrypted event is refused in every room, including rooms that
  already hold an m.room.encryption event (they can't be removed).
- A /createRoom request asking for encryption in its initial_state succeeds,
  without the encryption event.

Known gap: a room upgrade copies m.room.encryption from the old room into the
new one and calls neither hook below. It takes a hand-made request on a room
that is already encrypted, and encrypted sends into the new room are still
refused. See docs/jedi-1167-refuse-room-encryption-plan.md.
"""

import logging
from typing import Literal, Optional, Union

from synapse.api.constants import EventTypes
from synapse.api.errors import Codes
from synapse.events import EventBase
from synapse.module_api import NOT_SPAM, ModuleApi
from synapse.types import JsonDict, Requester, UserID

from ..base_config import BaseConfig
from ..monkey_patches import after_create_room_callbacks

logger = logging.getLogger(__name__)

RULE_ENCRYPTION_STATE = "encryption_state"
RULE_ENCRYPTED_EVENT = "encrypted_event"
RULE_CREATE_ROOM_INITIAL_STATE = "create_room_initial_state"

# Set on a /createRoom request when on_create_room drops encryption from it. The
# room id doesn't exist yet at that point, so after_create_room pops the marker
# and logs the refusal with the new room id. Synapse ignores keys it doesn't know.
DROPPED_ENCRYPTION_MARKER = "com.powerhrg.connect.dropped_room_encryption"


class Config(BaseConfig):
    """Configuration for the room encryption module; it has no settings."""


class Module:
    """A module that keeps rooms unencrypted and refuses encrypted messages."""

    def __init__(self, config: Optional[dict], api: ModuleApi):
        Config.model_validate(config or {})

        # Every process registers: /send, /state and /createRoom can all be served
        # by workers, and these callbacks only act on the process handling the request.
        api.register_spam_checker_callbacks(
            check_event_for_spam=self.check_event_for_spam
        )
        api.register_third_party_rules_callbacks(on_create_room=self.on_create_room)
        after_create_room_callbacks.append(self.after_create_room)

    async def check_event_for_spam(
        self, event: EventBase
    ) -> Union[Literal["NOT_SPAM"], Codes]:
        # Only the event type decides, so this costs no database work and applies
        # the same in rooms with and without an m.room.encryption event. Synapse
        # turns Codes.FORBIDDEN into a 403 M_FORBIDDEN before storing anything.
        if event.type == EventTypes.RoomEncryption:
            rule = RULE_ENCRYPTION_STATE
        elif event.type == EventTypes.Encrypted:
            rule = RULE_ENCRYPTED_EVENT
        else:
            return NOT_SPAM

        _log_refusal(rule, event.room_id, event.sender)
        return Codes.FORBIDDEN

    async def on_create_room(
        self,
        requester: Requester,
        request_content: JsonDict,
        is_requester_admin: bool,
    ) -> None:
        # Synapse re-raises whatever this callback raises and fails the room
        # creation. Creating a room must never fail because of this module.
        try:
            _drop_encryption_from_initial_state(requester, request_content)
        except Exception:
            logger.exception("Could not check a createRoom request for encryption")

    async def after_create_room(
        self, user_id: UserID, room_id: str, config: JsonDict
    ) -> None:
        # Raising here would turn a room that was created into a failed request.
        try:
            if config.pop(DROPPED_ENCRYPTION_MARKER, None):
                _log_refusal(
                    RULE_CREATE_ROOM_INITIAL_STATE, room_id, user_id.to_string()
                )
        except Exception:
            logger.exception("Could not log the encryption dropped from %s", room_id)


def _drop_encryption_from_initial_state(
    requester: Requester, request_content: JsonDict
) -> None:
    initial_state = request_content.get("initial_state")
    if not isinstance(initial_state, list):
        return

    kept = [
        entry
        for entry in initial_state
        if not (
            isinstance(entry, dict) and entry.get("type") == EventTypes.RoomEncryption
        )
    ]
    if len(kept) == len(initial_state):
        return

    request_content["initial_state"] = kept
    request_content[DROPPED_ENCRYPTION_MARKER] = True
    logger.info(
        "Dropping m.room.encryption from the createRoom initial_state of %s; "
        "the refusal is logged with the room id once the room exists",
        requester.user,
    )


def _log_refusal(rule: str, room_id: str, sender: str) -> None:
    # One greppable WARNING per refusal, to find the clients and rooms that still
    # try to encrypt.
    logger.warning(
        "Refused room encryption: rule=%s room_id=%s sender=%s",
        rule,
        room_id,
        sender,
    )
