"""Reads the mentions of a message."""

from synapse.events import EventBase
from synapse.types import UserID


def is_original_message(event: EventBase) -> bool:
    if event.type != "m.room.message" or event.is_state():
        return False

    relates_to = event.content.get("m.relates_to") or {}
    return relates_to.get("rel_type") != "m.replace"


def is_from_device(event: EventBase) -> bool:
    # Bridged messages are sent by an appservice, so they carry no device.
    # Absent rather than None when unset, as Synapse reads it too.
    return getattr(event.internal_metadata, "device_id", None) is not None


def mentioned_user_ids(event: EventBase) -> list[str]:
    mentions = event.content.get("m.mentions")
    user_ids = mentions.get("user_ids") if isinstance(mentions, dict) else None
    if not isinstance(user_ids, list):
        return []
    # Client-controlled: drop anything that isn't a user id here, so one
    # malformed entry can't fail the add for the rest.
    return [
        user_id
        for user_id in dict.fromkeys(u for u in user_ids if isinstance(u, str))
        if UserID.is_valid(user_id)
    ]
