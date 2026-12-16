"""Module for the MentionInviteChecker class."""

import logging
from typing import Any, Awaitable, Callable, Optional, Union

from prometheus_client import Counter, Histogram
from synapse.api.errors import SynapseError
from synapse.event_auth import validate_event_for_room_version
from synapse.events import EventBase
from synapse.module_api import NOT_SPAM, ModuleApi
from synapse.module_api.errors import Codes
from synapse.types import StateMap, UserID, create_requester

from ..audiences.audiences_membership_handler import AudiencesMembershipHandler
from ..audiences.errors import CannotAddError
from ..helpers.mentions import is_from_device, is_original_message, mentioned_user_ids
from ..helpers.request_context import log_event
from .deadline import with_deadline
from .eligibility import Eligibility

logger = logging.getLogger(__name__)

# The documented way to reject is to return a standard code; clients tell the two
# apart by it. Both are borrowed from restricted-room joins, which a message send
# never goes through.
PERMANENT = Codes.UNABLE_TO_GRANT_JOIN
TEMPORARY = Codes.UNABLE_AUTHORISE_JOIN

MAX_ADDED_PER_MESSAGE = 20

# Below the shortest client limit, the CCL's 10 s for a send outside a timeline.
DEADLINE_SECONDS = 6.0

HISTORY_HIDDEN_FROM_NEW_MEMBERS = ("joined", "invited")

outcomes = Counter(
    "connect_mention_invites_total",
    "Messages that mention people who aren't in their public room",
    ["outcome"],
)
durations = Histogram(
    "connect_mention_invites_seconds",
    "How long a send waited for the people it mentions to be added",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 6, 8),
)

Verdict = Union[str, Codes]


class MentionInviteChecker:
    """
    Adds the people a member mentions in a public room before the message is saved.

    Synapse decides who to notify once, when it saves a message, and only among
    the people already joined. Adding someone afterwards means the mention that
    adds them never notifies them (JEDI-955, ADR 0002). If they can't all be
    added, the message is rejected instead of saved.

    Messages without a device are left alone: the bridge sends V2's as an
    appservice, and V2 adds the people it mentions with its own republish
    (JEDI-1130).

    The message is already built when this runs, so the join and the message are
    siblings in the event graph. Push rules use the room's current members, so
    the person is notified; what reads state at the message doesn't see them
    until the room's next event.
    """

    def __init__(
        self,
        api: ModuleApi,
        config: dict[str, Any],
        audiences: Optional[AudiencesMembershipHandler] = None,
        eligibility: Optional[Eligibility] = None,
        deadline: Optional[Callable[..., Awaitable[None]]] = None,
    ):
        self.api = api
        self.hs = api._hs
        self.clock = self.hs.get_clock()
        self.bot_user_ids = set(config["bot_user_ids"])
        self.audiences = audiences or AudiencesMembershipHandler(
            self.hs, config["hs_token"], f"oidc-{config['idp_id']}"
        )
        self.eligibility = eligibility or Eligibility(api)
        self.deadline = deadline or with_deadline

    async def check_event_for_spam(self, event: EventBase) -> Verdict:
        # Anything but a Codes value would reach the client as a 500, which its
        # SDK retries by itself, repeating the held send.
        try:
            return await self._check(event)
        except Exception:
            logger.exception("Could not check the mentions of %s", event.event_id)
            outcomes.labels("error").inc()
            return TEMPORARY

    async def _check(self, event: EventBase) -> Verdict:
        mentioned = self._mentioned(event)
        if not mentioned:
            return NOT_SPAM

        state = await self._room_state(event, mentioned)
        if (
            not self._is_public(state)
            or self._membership(state, event.sender) != "join"
        ):
            return NOT_SPAM

        missing = [u for u in mentioned if self._membership(state, u) != "join"]
        if not missing:
            return NOT_SPAM

        # Both run after this, so without them a message that is about to be
        # rejected would still add people.
        if not await self._would_be_accepted(event):
            return NOT_SPAM

        return await self._add_or_reject(event, state, missing)

    def _mentioned(self, event: EventBase) -> list[str]:
        if not self.api.is_mine(event.sender):
            return []

        if not is_original_message(event) or not is_from_device(event):
            return []

        return [
            user_id
            for user_id in mentioned_user_ids(event)
            if user_id != event.sender and user_id not in self.bot_user_ids
        ]

    async def _room_state(
        self, event: EventBase, mentioned: list[str]
    ) -> StateMap[EventBase]:
        members = [("m.room.member", user_id) for user_id in [event.sender, *mentioned]]
        return await self.api.get_room_state(
            event.room_id,
            [("m.room.join_rules", ""), ("m.room.history_visibility", ""), *members],
        )

    async def _would_be_accepted(self, event: EventBase) -> bool:
        try:
            validate_event_for_room_version(event)
            auth_handler = self.hs.get_event_auth_handler()
            await auth_handler.check_auth_rules_from_context(event)
        except SynapseError:
            return False
        return True

    async def _add_or_reject(
        self, event: EventBase, state: StateMap[EventBase], missing: list[str]
    ) -> Verdict:
        started = self.clock.time()
        give_up_at = started + DEADLINE_SECONDS
        verdict: Verdict = NOT_SPAM
        outcome, reason = "added", ""
        try:
            await self.deadline(
                self.hs.get_reactor(),
                DEADLINE_SECONDS,
                lambda: self._add(event.room_id, state, missing, give_up_at),
            )
        except CannotAddError as e:
            verdict, outcome, reason = PERMANENT, "rejected_permanent", str(e)
        except Exception as e:
            verdict, outcome, reason = TEMPORARY, "rejected_temporary", repr(e)

        elapsed = self.clock.time() - started
        outcomes.labels(outcome).inc()
        durations.observe(elapsed)
        log_event(
            logger,
            "Mention of people outside a public room",
            level=logging.INFO if outcome == "added" else logging.WARNING,
            room_id=event.room_id,
            sender=event.sender,
            users=missing,
            outcome=outcome,
            reason=reason,
            duration_ms=round(elapsed * 1000),
        )
        if outcome == "added":
            self._warn_if_unreadable(event.room_id, state)
        return verdict

    async def _add(
        self,
        room_id: str,
        state: StateMap[EventBase],
        user_ids: list[str],
        give_up_at: float,
    ) -> None:
        if len(user_ids) > MAX_ADDED_PER_MESSAGE:
            raise CannotAddError(f"{len(user_ids)} people to add")

        banned = [u for u in user_ids if self._membership(state, u) == "ban"]
        if banned:
            raise CannotAddError(f"banned from the room: {banned}")

        await self.eligibility.verify(user_ids)

        # CPG first: a join it doesn't know about is undone by its next evaluation.
        users = [UserID.from_string(user_id) for user_id in user_ids]
        await self.audiences.add_all_or_none(room_id, users)

        for user in users:
            # Past the deadline the message was already rejected.
            if self.clock.time() >= give_up_at:
                raise TimeoutError("no time left to join everyone")
            await self._join(room_id, user)

    async def _join(self, room_id: str, user: UserID) -> None:
        # Joined directly rather than invited: auto-accept would answer an invite
        # with a second join, which could land after the message and hide it from
        # the unread count. Not rate limited, as the sender already was.
        await self.hs.get_room_member_handler().update_membership(
            requester=create_requester(user),
            target=user,
            room_id=room_id,
            action="join",
            ratelimit=False,
        )

    def _warn_if_unreadable(self, room_id: str, state: StateMap[EventBase]) -> None:
        event = state.get(("m.room.history_visibility", ""))
        visibility = event.content.get("history_visibility") if event else None
        if visibility in HISTORY_HIDDEN_FROM_NEW_MEMBERS:
            logger.warning(
                "%s has %s history: the people just added can't read the message "
                "that mentions them, and aren't notified of it",
                room_id,
                visibility,
            )

    @staticmethod
    def _is_public(state: StateMap[EventBase]) -> bool:
        event = state.get(("m.room.join_rules", ""))
        return event is not None and event.content.get("join_rule") == "public"

    @staticmethod
    def _membership(state: StateMap[EventBase], user_id: str) -> Optional[str]:
        event = state.get(("m.room.member", user_id))
        return event.membership if event is not None else None
